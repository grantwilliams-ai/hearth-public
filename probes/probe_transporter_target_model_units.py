#!/usr/bin/env python3
"""Probe — Threshold target-model wave (hermetic units).

The wave: a station-level TARGET MODEL choice at the Threshold, so a being's
20-50 imported turns ride fully live at first wake instead of being budget-
demoted against the 32K local donor window. Three consumers, three blocks:

T-block — the station setting itself (stations/<being>/target_model.json;
light save shape like the pin editor, HR-010 step-registry serialized):
  T01 GET with no setting -> null (is_api null)
  T02 PUT a local allow-listed handle -> ok, is_api False, file persisted,
      GET round-trips, station status carries it
  T03 PUT an API allow-listed handle -> ok, is_api True
  T04 PUT a junk-shaped handle -> 400, nothing saved
  T05 PUT a well-shaped but non-allow-listed handle -> 400, nothing saved
  T06 allow-list unavailable (unreadable model_options) -> 503, nothing saved
      (fail-closed for a config WRITE; contrast manage_router's read-side
      null verdict)
  T07 DELETE removes; second DELETE reports removed False; GET null again
  T08 HR-010: PUT refuses 409 while another station step is mid-flight
  T09 corrupt target_model.json on disk -> GET tolerant null; PUT overwrites
  T10 leakage floor: no raw ids in any target-model response
  (M3, 2026-10-08 — an optional window for the model to live on)
  T11 PUT {handle, window} saves it beside the handle; GET + PUT carry it
  T12 PUT {handle} alone clears it; the answers keep their pre-window shape
  T13 a window under 4,096 (or a bare true) -> 400, nothing saved
  (2026-10-09 — the preview behind the console's "Window (tokens)" field:
  GET …/target-model?handle=H[&window=W] answers what that choice would
  arrive as, in the plan's own numbers and words, and writes nothing)
  T14 no window: the derived window is the arrival window (GPT-4o 96,000);
      the saved fields ride beside the preview under the read's own keys
  T15 GPT-4o at 110,000 arrives at 110,000, nothing to warn about
  T16 GPT-4o at 118,000: the server's own overrun warning, word for word
  T17 above the model's maximum: the plan's 'arrives as' note + the overrun
  T18 under the reply floor: accepted, arrives as the floor, the note says so
  T19 under the 4,096 minimum: the refusal is the PUT's own sentence; the
      derived window is still told; no arrival window is claimed
  T20 a model the PUT would refuse (off the list, junk-shaped, the list
      unreadable): the PUT's own sentence, no window claimed
  T21 a preview needs no station and makes none; the plain read still 404s;
      a bad name 400; a window with no handle 400
  T22 a preview writes nothing and reports the saved choice unchanged
  T23 registry unreadable / no client: an API or llama.cpp window is not
      guessed and the answer says why; an Ollama model still gets 32,768
  T24 llama.cpp (249,000; holds 200,000; caps 300,000) and a small API model
      whose derived window already carries the overrun warning
  T25 the donor's own Ollama model, saved 65,536: 32,768 with the plan's own
      note — the emit plan agrees on both
  T26 leakage floor: no raw ids in any preview answer

H-block — the real handle grammar (T1, 2026-10-08). HANDLE_RE refused every
handle with a hyphenated provider or a second slash — all the openai-proxy/*
llama.cpp bodies, every openrouter/<vendor>/<model> and every ollama/hf.co/...
tag — so the Threshold could not save them as a target, a pin or a parse
fallback, and a hand-planted target read back as None:
  H01 PUT target-model accepts openai-proxy/qwen3.5-27b (is_api False),
      openrouter/anthropic/claude-sonnet-5 (is_api True) and
      ollama/hf.co/bartowski/Qwen2.5-32B-Instruct-GGUF:Q4_K_M; GET round-trips
  H02 the grammar still refuses — 400 with the GRAMMAR's reason (not the
      roster's), nothing saved: empty segment, leading / trailing slash, '..'
      anywhere, a '.' segment, whitespace-only, a whitespace-only segment
  H03 a well-shaped handle NOT on the curated list -> 400 (the roster gate
      stands), nothing saved
  H04 a hand-planted target_model.json carrying a llama.cpp handle reads back
      (GET + station status), not as None
  H05 handle-map PUT (pins) accepts openai-proxy/*, refuses '..'
  H06 parse: an openai-proxy/* fallback_handle and a handle_map.json carrying
      openrouter/a/b + ollama/hf.co handles pass the grammar and reach the
      frontend argv (never the 400 / 422 grammar refusals)
  H07 every handle on the REAL curated roster (repo model_options.json)
      passes the grammar — a roster entry the Threshold cannot save is the T1
      class of bug

E-block — emit sizes the live tail for the target (router computes the
--max-live-window-tokens override; the PROVEN backend engine stays
byte-identical):
  E01 no target -> argv carries NO --max-live-window-tokens (donor-window
      budget, today's behavior byte-identical) and the plan says so
  E02 API target -> argv carries the ceiling-based budget
      int(LIVE_BUDGET_FRACTION x GENEROUS_WINDOW_CEILING) = 100000 and the
      emitted .af's live tail keeps ALL turns the 32K donor budget would
      have demoted (the fear, closed)
  E03 LOCAL target -> no override (a local target still lives at 32K; the
      donor-window budget is the honest shape)
  E04 the emit plan + durable emit report both record the target and the
      planned budget
  E05 target set but vanished from the allow-list by emit time -> treated as
      no-target (donor budget) + a loud plan warning, never a crash
  (2026-10-08, M1/T3/T10: the budget is 0.5 x the window the target will
  REALLY hold — model_swap.planned_window, the plan-time twin of the apply —
  read from the live registry through the injected client)
  E06 T3: GPT-4o (128,000 max) -> 0.5 x 96,000 = 48,000, never the 100,000
      constant that overran its real window
  E07 M1: a llama.cpp target -> 0.5 x 249,000 = 124,500; all 20 turns live
  E08 registry unreadable -> donor budget + loud warning, emit still lands
  E10 (fix round 6, Grok post-landing finding 2) the curated list cannot be
      read at emit: donor budget, the emit lands, and the warning says the
      list could not be read — never "no longer on the curated model list"
  E09 T10: where the apply's reply-allowance floor binds, the budget follows
      the floored window (0.5 x 18,000)

M-block — move-in applies the target via the proven WBC sequence (swap ->
window -> manifest runtime.model), after the verify table, before the
restore point; keep-arrival on failure (Grant's ratified rule):
  M01 no target -> zero swap calls, response model block says requested None,
      verdict unchanged (today's behavior byte-identical)
  M02 API target -> two_step_model_swap called with the target, clamp_window
      window written via full-dict llm_config update, manifest gains
      runtime.model, restore point runs AFTER the apply, verdict pass
  M03 LOCAL target -> local_target_window reduce-only path, no clamp_window
  M04 swap raises -> arrival KEPT (agent not deleted, home + manifest stay),
      verdict fail with model-apply-failed, reason carries a ref token,
      manifest carries NO runtime.model
  M05 window-set raises after a good swap -> arrival kept, model recorded,
      verdict fail model-apply-failed (window is part of the promise)
  M06 verdict_reason ordering pinned:
      import-checks-failed+equip-failed+model-apply-failed+restore-point-failed
  M07 movein PLAN fit readout: live-tail estimate vs the target window ->
      fits True for the API target, False for no-target (32K donor) on an
      over-budget fixture; no-crash when the registry is unreadable
  M08 leakage floor: no agent id / live message ids in the model block or
      fit readout
  M09 a llama.cpp target end to end (T-OPEN-3, hermetic): plan + apply land
      249,000, all 20 turns ride live, runtime.model recorded
  M10 T3+T10 with the REAL clamp: plan window == apply window == 2 x emit
      budget (GPT-4o 96,000; a floored 18,000)
  M11 a warm-start emitted for a different window than the target now gets
      is flagged at the move-in plan (re-emit)
  (M3, 2026-10-08 — the saved window, with the REAL clamp arithmetic)
  M12 a saved window shapes the emit (0.5 x 110,000) and the plan (110,000,
      window_source 'saved'); without one the plan says 'derived' 96,000
  M13 the apply passes it to clamp_window, the being holds it, and the
      arrival manifest remembers it per model ({gpt-4o: 110000})
  M14 no saved window: the arrival manifest has no context_window key
  M15 GPT-4o at 118,000: the plan warns (window + reply allowance over the
      model max, numbers named); 110,000 does not; never a refusal
  M16 llama.cpp + 200,000 (under the 249,000 ceiling): plan, emit, apply and
      the arrival manifest agree
  (fix round 1, Codex finding 2 — the plan starts from the donor's model and
  window, exactly as move-in applies)
  M17 the SAME Ollama model as the donor, saved 65,536 over its 32,768:
      plan, emit and apply agree on 32,768; the plan says why
  M18 another Ollama model, saved 65,536: plan, emit and apply agree on its
      40,960 default (never its arch max)
  (fix round 2, Codex confirming pass #1)
  M19 a donor ALREADY on the API target with its own 4,096 reply allowance,
      saved 8,192: plan, emit and the REAL two-step swap + window step agree
      on 8,000 (the swap keeps the donor's allowance)
  (fix round 3, Grok's manual review)
  M20 a station target that passes the grammar but is not on the curated
      list: the plan says "local default", and the apply agrees — no swap,
      no context_window recorded, the being stays on its imported model
  (Grok 2: `applied` means SETTLED; the step is the shared post-swap step,
  with J3's settlement marker written before the swap)
  M21 the registry answers at emit, not at the apply: applied false,
      window-failed (RegistryUnavailable), no window invented, the
      settlement owed for the target (runtime.model_pending), verdict fail
  M22 the window write fails after a good swap: the marker was in the
      manifest before the swap; the being is on the target at the swap's
      window; the REAL same-model WBC /model/apply then lands the saved
      window and clears the marker (it answered 400 no-op before)
  M23 a fully settled arrival carries no marker and records its model
  M24 a llama.cpp arrival whose card temperature does not stick: the
      window lands, but applied false (temperature-failed), settlement owed
  (fix round 4, Codex confirm 3 finding 2 — the remedy WHILE the failure
  persists: the WBC same-model apply answers by the settlement)
  M21b registry still down: 500, applied false, window-failed
      (RegistryUnavailable), marker kept; back up: 200 at 96,000, cleared
  M22b window write still failing: 500, applied false, window-failed
      (RuntimeError), marker kept, window still 128,000 (M22 then succeeds)
  M24b temperature still not sticking: 500, applied false,
      temperature-failed (NotApplied), marker kept; then 200, 0.7, cleared
  M24c the WBC card's own adapter (runModelApply, under node) takes its
      retry path for the unsettled answer and succeeds only once settled
  (fix round 5, Codex confirm 4 finding 1 — a registry that ANSWERS but
  cannot decide the API window)
  M25 no row for the target: the arrival is not applied (window-failed
      (RegistryRowMissing)) and stays owed at the swap's 128,000; the WBC
      retry is a 500 while it lasts; with the row back the identical request
      applies the saved 110,000 and clears the marker
  M26 the same with a row whose maximum is 0 (RegistryWindowInvalid)
  (fix round 5, Codex confirm 4 finding 2 — the record-only exception, as
  the card and the runbook describe it)
  M27 the model record cannot be written: the arrival is manifest-failed
      and owed; the same-model WBC apply while it persists answers 200
      "Model changed." with manifest_recorded false + the warning and the
      marker kept (the card's adapter shows the flag false); once the record
      works, the identical request records it and clears the marker
  (fix round 6, Grok post-landing finding 2)
  M28 the curated list cannot be read at plan and apply: the plan says so
      (no "no longer on the curated list", no re-emit advice); the apply
      swaps nothing, keeps the arrival, the target and its saved window on
      record, and the verdict is model-apply-failed with swap-failed
      (ModelListUnreadable) — never a pass with nothing requested
  (fix round 7, Codex confirm 6 finding 1)
  M28b the same with a donor ALREADY on the target (GPT-4o 128,000 -> saved
      110,000; Ollama 40,960 -> saved 24,576): the settlement is recorded as
      owed; the WBC refuses while the list is unreadable (422); once it
      reads, the same-model apply (a fresh router over the persisted
      manifest) lands the saved window and clears the marker
  M28c the marker write fails too: the reason names it (type only) and the
      arrival is kept — never a rollback
  (fix round 8, Codex confirm 7 finding 1)
  M28d while the list is STILL unreadable, the real Session model stage
      (run_session.two_step_model_swap) and the real day model stage
      (day_runtime.run_day, stopped after it) act on the marker: no window
      rule guessed (GPT-4o 128,000 no override; 96,000 under a saved
      110,000), the settlement still owed (ModelListUnreadable named, marker
      kept); once the list reads the WBC lands 96,000 / 110,000 and clears it
  (fix round 9, Codex confirm 8 finding 1)
  M28e the list READS but does not name GPT-4o (only other models; a
      malformed api group beside a valid local one): a Session and a day,
      each from a fresh arrival marker, take no local rule — ModelNotListed
      named, window unchanged, marker kept; with the full list back the WBC
      lands 96,000 / 110,000, keeps 1,024 and clears it
  (2026-10-09 — the console's window field)
  M29 the window preview is the move-in plan's twin in the seven saved-window
      cases above (M12 saved + derived, M15, M16, M17, M18, M19): one arrival
      window (preview = plan = emit) and the plan's own window warnings

Run:  .venv/bin/python probes/probe_transporter_target_model_units.py
"""

from __future__ import annotations

import contextlib
import json
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
TRANSPORTER = REPO / "transporter"
sys.path.insert(0, str(TRANSPORTER))
sys.path.insert(0, str(REPO / "scripts"))

import transporter_router  # noqa: E402

# Blocks in view, item 1 (2026-09-30): move-in now holds the being's turn lease.
# Keep every lease file this suite's move-ins create out of the real
# /mnt/vault/orchestra/leases (a temp dir, removed at exit).
transporter_router._ensure_scripts_path()
import turn_lease as _turn_lease  # noqa: E402
import atexit as _atexit  # noqa: E402
import shutil as _shutil  # noqa: E402
_turn_lease.LEASES_DIR = Path(tempfile.mkdtemp(prefix="hearth-test-leases-"))
_atexit.register(_shutil.rmtree, _turn_lease.LEASES_DIR, True)
# Every lease acquisition also asks the Hearth's turn store whether a turn is
# unresolved (OCT-02). Outside the offline runner (which sets it) that store
# defaults to the LIVE receipt store — point it into the same tempdir, so a
# direct run of this probe never opens it (fix round 8).
import os as _os  # noqa: E402
_os.environ.setdefault("HEARTH_TURN_STORE",
                       str(_turn_lease.LEASES_DIR / "turns.sqlite3"))
import station as station_mod  # noqa: E402
import model_swap  # noqa: E402
import backend_af  # noqa: E402

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

_results: list[tuple[str, bool, str]] = []

LOCAL_HANDLE = "ollama/mistral-small:24b"
API_HANDLE = "anthropic/claude-sonnet-4-6"
ALLOWED = {LOCAL_HANDLE, API_HANDLE}
SECRET_TURN = "SECRET-CORPUS-the-beings-private-words-must-never-surface"


def _record(case: str, ok: bool, detail: str = "") -> None:
    _results.append((case, ok, detail))
    mark = "PASS" if ok else "FAIL"
    line = f"  [{mark}] {case}"
    if detail and not ok:
        line += f" — {detail}"
    print(line)


# ── shared app/station scaffolding ──────────────────────────────────────────
def make_app(holder: dict):
    app = FastAPI()
    app.include_router(
        transporter_router.create_transporter_router(
            get_client=lambda: holder.get("client")),
        prefix="/api/transporter")
    return TestClient(app)


def station_for(stations_root: Path, being: str) -> Path:
    root = stations_root / being
    for sub in ("out", "intermediate", "reports", "donor", "blocks", "source"):
        (root / sub).mkdir(parents=True, exist_ok=True)
    return root


# ── fixtures (mirror probe_transporter_movein_units conventions) ────────────
BASE_TS = datetime.fromisoformat("2026-05-01T10:00:00+00:00")
N_TURNS = 24
WINDOW = 20
TURN_CHARS = 4000            # every turn ~1000 est tokens
DONOR_CTX_WINDOW = 32768     # the real local default — budget 4096 tok


def build_intermediate(being: str) -> dict:
    turns = []
    for i in range(N_TURNS):
        role = "user" if i % 2 == 0 else "assistant"
        iso = datetime.fromtimestamp(BASE_TS.timestamp() + 60 * i,
                                     tz=BASE_TS.tzinfo).isoformat()
        text = f"turn {i} " + "x" * (TURN_CHARS - 10)
        if i == 3:
            text = SECRET_TURN + " " + text
        turns.append({"role": role, "text": text, "ts": iso,
                      "source_conv": "probe-conv",
                      "source_model": ("ollama/qwen3:32b"
                                       if role == "assistant" else None)})
    return {
        "being": being,
        "source": {"provider": "openwebui", "export": "synthetic-target",
                   "extracted_at": "2026-07-18T00:00:00+00:00"},
        "memory_blocks": {"persona": "probe persona", "human": "",
                          "self_state": "", "threads": ""},
        "turns": turns,
        "window_policy": {"recent_in_context": WINDOW,
                          "remainder": "present-not-in-context"},
    }


def build_donor(llm: dict | None = None) -> dict:
    def msg(n: int, role: str, text: str, ts: str) -> dict:
        return {
            "id": f"message-{n}",
            "content": [{"type": "text", "text": text, "signature": None}],
            "created_at": ts, "role": role,
            "model": "ollama/qwen3:32b" if role == "assistant" else None,
            "otid": f"otid-{n}", "name": None, "sender_id": None,
            "group_id": None, "batch_item_id": None, "tool_call_id": None,
            "tool_calls": None, "approval_request_id": None, "approve": None,
            "denial_reason": None, "tool_returns": [], "approvals": [],
            "type": "message",
        }
    msgs = [msg(0, "system", "donor system prompt",
                "2026-06-12T00:00:00+00:00")]
    blocks = [{"label": lab, "value": f"placeholder {lab}", "limit": lim}
              for lab, lim in (("persona", 2000), ("human", 2000),
                               ("self_state", 3000), ("threads", 4000))]
    return {"agents": [{
        "name": "donor", "messages": msgs,
        "in_context_message_ids": [m["id"] for m in msgs],
        # The donor runs on the local default, as a real fresh provision does
        # (its handle tells the plan what the arrival starts on); a case may
        # give it another llm_config (fix round 2: a same-handle API donor).
        "llm_config": (dict(llm) if llm else
                       {"handle": LOCAL_HANDLE,
                        "context_window": DONOR_CTX_WINDOW}),
        "blocks": blocks,
    }], "blocks": blocks}


def plant_rehearsal(root: Path) -> Path:
    """T2 (2026-10-08): move-in crosses only a warm-start a rehearsal PASSED
    on. A rehearse report as the rehearse route writes it — the verdict and
    the CURRENT warm-start's sha256, nothing else. Call after the emit."""
    import hashlib
    af = next((root / "out").glob("*-warmstart.af"))
    sha = hashlib.sha256(af.read_bytes()).hexdigest()
    rep = root / "reports" / f"rehearse-fixture-{sha[:12]}.json"
    rep.write_text(json.dumps({"ok": True, "step": "rehearse",
                               "verdict": "pass", "warmstart_sha256": sha}),
                   encoding="utf-8")
    return rep


def seed_station(stations_root: Path, being: str,
                 donor_llm: dict | None = None) -> Path:
    """Station with a valid intermediate + donor, ready to emit."""
    root = station_for(stations_root, being)
    inter = build_intermediate(being)
    (root / "intermediate" / "intermediate.json").write_text(
        json.dumps(inter), encoding="utf-8")
    # K-S8: the donor's system line names the being, as the donor step stamps
    # it; the emit carries it into the warm-start and the move-in checks it.
    donor = build_donor(donor_llm)
    donor["agents"][0]["system"] = f"You are {being}, a being in the Hearth."
    (root / "donor" / f"{being}-donor.af").write_text(
        json.dumps(donor), encoding="utf-8")
    return root


GPT4O_HANDLE = "openai/gpt-4o-2024-11-20"
SMALL_API_HANDLE = "openai/small-window-model"   # synthetic: the floor binds
LLAMACPP_TARGET = "openai-proxy/qwen3.5-27b"
OLLAMA_OTHER = "ollama/qwen3:32b"   # another Ollama model (fix round 1)
# Grammar-valid (T1) but on no curated list — never saved through the PUT;
# a hand-planted or since-pruned station target (fix round 3, Grok 1).
OFF_LIST_HANDLE = "openai-proxy/not-on-the-roster"

# The live registry rows a plan reads: (max_context_window, max_tokens
# [, default]) — the default (the row's context_window) is the window Letta
# gives a being swapped onto the handle; absent = the max.
# The one qualifying sentence that rides after a reply warning built on the
# registry's allowance before any donor facts exist (fix round 1).
REGISTRY_ALLOWANCE_NOTE = (
    "That reply allowance is the model registry's, assumed until the donor "
    "is prepared; the being's own may differ.")
REGISTRY = {
    API_HANDLE: (1_000_000, 64_000),      # clamp -> the 200,000 ceiling
    GPT4O_HANDLE: (128_000, 16_384),      # 0.75 x 128,000 -> 96,000
    SMALL_API_HANDLE: (20_000, 16_384),   # 15,000 < floor 18,432 -> 18,000
    LLAMACPP_TARGET: (262_144, 8_192),    # 262,144 - 12,288 -> 249,000
    LOCAL_HANDLE: (128_000, 8_192),       # the donor's own Ollama model
    OLLAMA_OTHER: (128_000, 8_192, 40_960),
}


def registry_rows(entries: dict) -> list:
    return [SimpleNamespace(handle=h, model=h, max_context_window=r[0],
                            context_window=(r[2] if len(r) > 2 else r[0]),
                            max_tokens=r[1])
            for h, r in entries.items()]


class RegistryClient:
    """The one Letta surface an emit plan reads: the live model registry
    (client.models.list()). broken=True models Letta being unreachable."""

    def __init__(self, entries: dict | None = None, broken: bool = False):
        self.entries = REGISTRY if entries is None else entries
        self.broken = broken
        self.models = SimpleNamespace(list=self._list)

    def _list(self):
        if self.broken:
            raise ConnectionError("registry unreachable")
        return registry_rows(self.entries)


def _opts_file(td: Path) -> Path:
    p = td / "model_options.json"
    p.write_text(json.dumps({
        "api_models": [{"label": "Sonnet", "value": API_HANDLE},
                       {"label": "GPT-4o", "value": GPT4O_HANDLE},
                       {"label": "Small", "value": SMALL_API_HANDLE}],
        "local_models": [{"label": "Mistral", "value": LOCAL_HANDLE},
                         {"label": "Qwen3.5-27B", "value": LLAMACPP_TARGET},
                         {"label": "Qwen3 32B", "value": OLLAMA_OTHER}],
    }), encoding="utf-8")
    return p


# ── the WBC card's model-apply adapter, driven under node (fix round 4) ─────
WBC_PAGE = REPO / "being-manager.html"


def _js_block(src: str, marker: str) -> str:
    """One function's source from the page: `marker` to its closing brace
    (brace-balanced; the functions read here hold no string with a lone
    brace)."""
    i = src.index(marker)
    j = src.index("{", i)
    depth = 0
    for k in range(j, len(src)):
        if src[k] == "{":
            depth += 1
        elif src[k] == "}":
            depth -= 1
            if depth == 0:
                return src[i:k + 1]
    raise ValueError(f"unbalanced function: {marker}")


_MODEL_UI_HARNESS = r"""
const HEARTH_API = '';
/*PAGE*/
(async function () {
  var cases = JSON.parse(require('fs').readFileSync(process.argv[2], 'utf8'));
  var out = {};
  for (var k of Object.keys(cases)) {
    var resp = cases[k];
    globalThis.fetch = async function () {
      return { ok: resp.status >= 200 && resp.status < 300,
               json: async function () { return resp.body; } };
    };
    var res = await runModelApply('a-being', 'MODEL a-being', 'a/model');
    out[k] = { ok: res.ok, message: res.message || null,
               manifest_recorded: res.result ? res.result.manifest_recorded
                                             : null };
  }
  console.log(JSON.stringify(out));
})();
"""


def _model_apply_ui(responses: dict):
    """Feed real WBC /model/apply answers ({case: (status, body)}) to the
    page's own response adapter (runModelApply) under node: {case: {ok,
    message}}; None when node is absent (dev-only, not a declared
    dependency); {"_error": ...} when the harness fails. Also reports
    whether doModelApply's failure branch re-offers Apply and keeps the
    chosen target (its retry path)."""
    page = WBC_PAGE.read_text(encoding="utf-8")
    do_src = _js_block(page, "async function doModelApply(")
    fail_branch = do_src[do_src.rindex("} else {"):]
    retry_path = ("makeModelApplyButton(confirmArea)" in fail_branch
                  and "modelTarget = null" not in fail_branch)
    node = shutil.which("node")
    if not node:
        return None
    work = Path(tempfile.mkdtemp(prefix="hearth-model-ui-"))
    try:
        (work / "cases.json").write_text(json.dumps(
            {k: {"status": s, "body": b} for k, (s, b) in responses.items()}),
            encoding="utf-8")
        script = work / "model_ui.js"
        script.write_text(_MODEL_UI_HARNESS.replace(
            "/*PAGE*/", _js_block(page, "async function runModelApply(")),
            encoding="utf-8")
        proc = subprocess.run([node, str(script), str(work / "cases.json")],
                              capture_output=True, text=True, timeout=60)
        if proc.returncode != 0:
            return {"_error": proc.stderr.strip()[-400:]}
        out = json.loads(proc.stdout.strip().splitlines()[-1])
        out["_failure_is_retry_path"] = retry_path
        return out
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ── T-block — the station setting ────────────────────────────────────────────
def run_t_block(tmp: Path) -> None:
    stations_root = tmp / "stations"
    tc = make_app({})
    P = "/api/transporter"
    being = "target-t"

    saved_router_root = transporter_router.STATIONS_ROOT
    saved_station_root = station_mod.STATIONS_ROOT
    try:
        transporter_router.STATIONS_ROOT = stations_root
        station_mod.STATIONS_ROOT = stations_root
        root = station_for(stations_root, being)

        with mock.patch.object(model_swap, "_MODEL_OPTIONS_PATH",
                               _opts_file(tmp)):
            r = tc.get(f"{P}/stations/{being}/target-model")
            _record("T01 GET with no setting -> null",
                    r.status_code == 200
                    and r.json() == {"target_model": None, "is_api": None},
                    r.text)

            r = tc.put(f"{P}/stations/{being}/target-model",
                       json={"handle": LOCAL_HANDLE})
            j = r.json() if r.status_code == 200 else {}
            rb = tc.get(f"{P}/stations/{being}/target-model").json()
            st = tc.get(f"{P}/stations/{being}").json()
            _record("T02 PUT local handle: ok, is_api False, persisted, "
                    "status carries it",
                    r.status_code == 200 and j.get("ok") is True
                    and j.get("is_api") is False
                    and (root / "target_model.json").is_file()
                    and rb == {"target_model": LOCAL_HANDLE, "is_api": False}
                    and st.get("target_model") == LOCAL_HANDLE,
                    f"put={r.text[:120]} rb={rb} st_target="
                    f"{st.get('target_model')}")

            r = tc.put(f"{P}/stations/{being}/target-model",
                       json={"handle": API_HANDLE})
            rb = tc.get(f"{P}/stations/{being}/target-model").json()
            _record("T03 PUT API handle: ok, is_api True",
                    r.status_code == 200 and r.json().get("is_api") is True
                    and rb == {"target_model": API_HANDLE, "is_api": True},
                    f"put={r.text[:120]} rb={rb}")

            before = (root / "target_model.json").read_text(encoding="utf-8")
            r = tc.put(f"{P}/stations/{being}/target-model",
                       json={"handle": "no-slash-junk"})
            _record("T04 junk-shaped handle -> 400, nothing saved",
                    r.status_code == 400
                    and (root / "target_model.json")
                    .read_text(encoding="utf-8") == before,
                    r.text[:120])

            r = tc.put(f"{P}/stations/{being}/target-model",
                       json={"handle": "openai/not-on-roster"})
            _record("T05 well-shaped but non-allow-listed -> 400, "
                    "nothing saved",
                    r.status_code == 400
                    and (root / "target_model.json")
                    .read_text(encoding="utf-8") == before,
                    r.text[:120])

        with mock.patch.object(model_swap, "_MODEL_OPTIONS_PATH",
                               tmp / "absent.json"):
            r = tc.put(f"{P}/stations/{being}/target-model",
                       json={"handle": API_HANDLE})
            _record("T06 allow-list unavailable -> 503, nothing saved",
                    r.status_code == 503
                    and (root / "target_model.json")
                    .read_text(encoding="utf-8") == before,
                    r.text[:120])

        with mock.patch.object(model_swap, "_MODEL_OPTIONS_PATH",
                               _opts_file(tmp)):
            r1 = tc.delete(f"{P}/stations/{being}/target-model")
            r2 = tc.delete(f"{P}/stations/{being}/target-model")
            rb = tc.get(f"{P}/stations/{being}/target-model").json()
            _record("T07 DELETE removes; second DELETE removed=False; "
                    "GET null",
                    r1.json().get("removed") is True
                    and r2.json().get("removed") is False
                    and rb == {"target_model": None, "is_api": None}
                    and not (root / "target_model.json").exists(),
                    f"r1={r1.text[:80]} r2={r2.text[:80]}")

            with transporter_router._station_step(being, "emit"):
                r = tc.put(f"{P}/stations/{being}/target-model",
                           json={"handle": API_HANDLE})
            _record("T08 HR-010: PUT refuses 409 mid-step",
                    r.status_code == 409 and "an emit" in r.text,
                    r.text[:120])

            (root / "target_model.json").write_text("{corrupt",
                                                    encoding="utf-8")
            rb = tc.get(f"{P}/stations/{being}/target-model").json()
            r = tc.put(f"{P}/stations/{being}/target-model",
                       json={"handle": API_HANDLE})
            rb2 = tc.get(f"{P}/stations/{being}/target-model").json()
            _record("T09 corrupt file tolerated (GET null) + PUT overwrites",
                    rb == {"target_model": None, "is_api": None}
                    and r.status_code == 200
                    and rb2 == {"target_model": API_HANDLE, "is_api": True},
                    f"rb={rb} rb2={rb2}")

            dumped = "".join([r.text, r1.text, r2.text, json.dumps(rb2)])
            _record("T10 leakage floor: no raw ids in target responses",
                    "agent-" not in dumped and "block-" not in dumped
                    and "live-" not in dumped,
                    "clean")

            # M3 (2026-10-08): an optional window for the model to live on.
            tm = root / "target_model.json"
            r = tc.put(f"{P}/stations/{being}/target-model",
                       json={"handle": API_HANDLE, "window": 110_000})
            saved = json.loads(tm.read_text(encoding="utf-8"))
            rb = tc.get(f"{P}/stations/{being}/target-model").json()
            _record("T11 PUT {handle, window} saves the window beside the "
                    "handle; GET and the PUT answer carry it",
                    r.status_code == 200 and r.json().get("window") == 110_000
                    and saved.get("window") == 110_000
                    and saved.get("handle") == API_HANDLE
                    and rb == {"target_model": API_HANDLE, "is_api": True,
                               "window": 110_000},
                    f"put={r.text[:120]} saved={saved} rb={rb}")

            r = tc.put(f"{P}/stations/{being}/target-model",
                       json={"handle": API_HANDLE})
            saved = json.loads(tm.read_text(encoding="utf-8"))
            rb = tc.get(f"{P}/stations/{being}/target-model").json()
            _record("T12 PUT {handle} alone clears the window; the answers "
                    "keep their pre-window shape exactly",
                    r.status_code == 200 and "window" not in saved
                    and "window" not in r.json()
                    and rb == {"target_model": API_HANDLE, "is_api": True},
                    f"saved={saved} rb={rb} put={r.text[:120]}")

            before = tm.read_text(encoding="utf-8")
            bad = []
            for w in (0, -1, 4_095, True):
                r = tc.put(f"{P}/stations/{being}/target-model",
                           json={"handle": API_HANDLE, "window": w})
                if r.status_code != 400 or tm.read_text(
                        encoding="utf-8") != before:
                    bad.append((w, r.status_code, r.text[:80]))
            _record("T13 a window under 4,096 (or a bare true) -> 400, nothing "
                    "saved", not bad, f"accepted: {bad}")

            # ── 2026-10-09: the preview behind the console's "Window
            #    (tokens)" field. GET …/target-model?handle=H[&window=W]
            #    answers what H (at W) would arrive as — the derived window,
            #    the arrival window, the PUT's own refusal and the plan's own
            #    warnings — and writes nothing. Without `handle` the GET is
            #    byte-for-byte the read T01–T12 pin.
            URL = f"{P}/stations/{being}/target-model"
            holder = {"client": RegistryClient()}
            tcp = make_app(holder)

            def preview(handle, window=None, station=being, app=None):
                params = {"handle": handle}
                if window is not None:
                    params["window"] = window
                # These numerical API contracts establish donor independence
                # through a fixed reply overlay. Missing-donor / same-handle
                # floors without an overlay are covered by the page probe's
                # direct real-handler C01 regression.
                fixed_reply = REGISTRY[handle][1] if handle in (
                    API_HANDLE, GPT4O_HANDLE, SMALL_API_HANDLE) else None
                with mock.patch.object(model_swap, "corrected_max_output",
                                       return_value=fixed_reply):
                    r = (app or tcp).get(
                        f"{P}/stations/{station}/target-model", params=params)
                body = r.json() if r.status_code == 200 else {}
                return r, (body.get("preview") if isinstance(body, dict)
                           else None) or {}

            def put_detail(handle, window=None, app=None):
                """What the PUT itself answers for this choice on a scratch
                station: (status, detail) — the words the preview must
                repeat. The scratch station's file is removed again."""
                scratch = station_for(stations_root, "target-t-scratch")
                body = {"handle": handle}
                if window is not None:
                    body["window"] = window
                r = (app or tcp).put(
                    f"{P}/stations/target-t-scratch/target-model", json=body)
                (scratch / "target_model.json").unlink(missing_ok=True)
                return r.status_code, (r.json().get("detail")
                                       if r.status_code != 200 else None)

            tm.unlink(missing_ok=True)
            plain_before = tcp.get(URL).json()
            r, pv = preview(GPT4O_HANDLE)
            _record("T14 preview, no window: the derived window IS the arrival "
                    "window (GPT-4o 96,000), kind api, no refusal, no warning; "
                    "the saved fields ride beside it",
                    r.status_code == 200
                    and pv == {"handle": GPT4O_HANDLE, "window": None,
                               "window_min": 4096, "refusal": None,
                               "kind": "api", "derived_window": 96_000,
                               "arrival_window": 96_000, "warnings": [],
                               "provisional": False, "provisional_reason": None}
                    and {k: v for k, v in r.json().items() if k != "preview"}
                    == plain_before == {"target_model": None, "is_api": None},
                    f"status={r.status_code} body={r.text[:300]}")

            r, pv = preview(GPT4O_HANDLE, 110_000)
            _record("T15 preview GPT-4o at 110,000: arrives at 110,000, derived "
                    "96,000, nothing to warn about",
                    pv.get("arrival_window") == 110_000
                    and pv.get("derived_window") == 96_000
                    and pv.get("window") == 110_000
                    and pv.get("refusal") is None and pv.get("warnings") == [],
                    f"preview={pv}")

            r, pv = preview(GPT4O_HANDLE, 118_000)
            over = model_swap.window_overrun_warning(
                GPT4O_HANDLE, 118_000, 16_384, 128_000)
            _record("T16 preview GPT-4o at 118,000: the server's own overrun "
                    "warning, word for word (118,000 + 16,384 = 134,384 over "
                    "128,000; 111,616 keeps the reply) — a warning, never a "
                    "refusal",
                    pv.get("arrival_window") == 118_000
                    and pv.get("refusal") is None
                    and bool(over) and pv.get("warnings") == [over]
                    and all(s in over for s in ("118,000", "16,384", "134,384",
                                                "128,000", "111,616")),
                    f"preview={pv}")

            r, pv = preview(GPT4O_HANDLE, 150_000)
            over = model_swap.window_overrun_warning(
                GPT4O_HANDLE, 128_000, 16_384, 128_000)
            _record("T17 preview above the model's maximum (150,000): arrives "
                    "as 128,000; the plan's own 'arrives as' note, then the "
                    "overrun warning for the window it lands on",
                    pv.get("arrival_window") == 128_000
                    and pv.get("refusal") is None
                    and pv.get("warnings") == [
                        f"the saved window 150,000 arrives as 128,000 on "
                        f"{GPT4O_HANDLE} (the model's own limits set it)",
                        over],
                    f"preview={pv}")

            r, pv = preview(GPT4O_HANDLE, 5_000)
            _record("T18 preview under the reply floor (5,000): accepted, but it "
                    "arrives as 18,000 and the note says so",
                    pv.get("arrival_window") == 18_000
                    and pv.get("refusal") is None
                    and pv.get("warnings") == [
                        f"the saved window 5,000 arrives as 18,000 on "
                        f"{GPT4O_HANDLE} (the model's own limits set it)"],
                    f"preview={pv}")

            bad = []
            for w in (4_095, 1, 0, -7):
                r, pv = preview(GPT4O_HANDLE, w)
                status, detail = put_detail(GPT4O_HANDLE, w)
                if not (r.status_code == 200 and status == 400 and detail
                        and pv.get("refusal") == detail
                        and "4,096" in detail
                        and pv.get("derived_window") == 96_000
                        and pv.get("arrival_window") is None
                        and pv.get("warnings") == []):
                    bad.append((w, r.status_code, status, detail, pv))
            _record("T19 preview under the 4,096 minimum: the refusal is the "
                    "PUT's own sentence; the derived window is still told; no "
                    "arrival window is claimed",
                    not bad, f"bad={bad}")

            bad = []
            for label, h, w in (("not on the list", "openai/not-on-roster", None),
                                ("not on the list, with a window",
                                 "openai/not-on-roster", 110_000),
                                ("junk-shaped", "no-slash-junk", None)):
                r, pv = preview(h, w)
                status, detail = put_detail(h, w)
                if not (r.status_code == 200 and status == 400 and detail
                        and pv.get("refusal") == detail
                        and pv.get("derived_window") is None
                        and pv.get("arrival_window") is None
                        and pv.get("kind") is None):
                    bad.append((label, r.status_code, status, detail, pv))
            with mock.patch.object(model_swap, "_MODEL_OPTIONS_PATH",
                                   tmp / "absent.json"):
                r, pv = preview(GPT4O_HANDLE, 110_000)
                status, detail = put_detail(GPT4O_HANDLE, 110_000)
                if not (r.status_code == 200 and status == 503 and detail
                        and pv.get("refusal") == detail
                        and pv.get("derived_window") is None):
                    bad.append(("list unreadable", r.status_code, status,
                                detail, pv))
            _record("T20 preview of a choice the PUT would refuse (off the "
                    "list, junk-shaped, the list unreadable): the PUT's own "
                    "sentence, and no window is claimed",
                    not bad, f"bad={bad}")

            r_none, pv_none = preview(GPT4O_HANDLE, 110_000,
                                      station="not-made-yet")
            r_plain = tcp.get(f"{P}/stations/not-made-yet/target-model")
            r_badname, _ = preview(GPT4O_HANDLE, station="Bad_Name")
            r_orphan = tcp.get(URL, params={"window": 110_000})
            _record("T21 a preview needs no station (the one card previews "
                    "before it creates one) and makes none; the plain read "
                    "still answers 404; a bad name 400; a window with no "
                    "handle 400",
                    r_none.status_code == 200
                    and pv_none.get("arrival_window") == 110_000
                    and pv_none.get("derived_window") == 96_000
                    and r_none.json().get("target_model") is None
                    and r_none.json().get("is_api") is None
                    and not (stations_root / "not-made-yet").exists()
                    and r_plain.status_code == 404
                    and r_badname.status_code == 400
                    and r_orphan.status_code == 400,
                    f"none={r_none.status_code} {pv_none} plain="
                    f"{r_plain.status_code} badname={r_badname.status_code} "
                    f"orphan={r_orphan.status_code}")

            for h, expected, provisional in ((GPT4O_HANDLE, 96_000, False),
                                              (LLAMACPP_TARGET, 249_000, False),
                                              (LOCAL_HANDLE, None, True)):
                _, early = preview(h, station="not-made-yet")
                _record(f"Q04 before station: {h} numbers only when donor independent",
                        early.get("derived_window") == expected
                        and early.get("arrival_window") == expected
                        and early.get("provisional") is provisional
                        and not (stations_root / "not-made-yet").exists(), str(early))
            with mock.patch.object(model_swap, "corrected_max_output", return_value=None):
                # C_T2: the registry default is not an upper bound on a
                # same-handle donor's retained reply allowance. Check both
                # window numbers, including a donor that raises the derived one.
                original_glob = Path.glob
                donor_facts = {"value": None}

                def synthetic_donor_glob(path, pattern):
                    if pattern == "*.af":
                        return iter([tmp / "synthetic-donor"]
                                    if donor_facts["value"] else [])
                    return original_glob(path, pattern)

                with mock.patch.object(Path, "glob", synthetic_donor_glob), \
                     mock.patch.object(transporter_router, "_af_llm",
                                       side_effect=lambda _: donor_facts["value"]):
                    for registry_reply, donor_reply, requested, derived, arrival in (
                            (8_192, 16_384, 12_000, 96_000, 18_000),
                            (16_384, 32_768, 24_000, 96_000, 34_000),
                            (8_192, 98_304, 110_000, 100_000, 110_000)):
                        holder["client"] = RegistryClient({
                            **REGISTRY, GPT4O_HANDLE: (128_000, registry_reply)})
                        params = {"handle": GPT4O_HANDLE, "window": requested}
                        donor_facts["value"] = None
                        early = tcp.get(
                            f"{P}/stations/not-made-yet/target-model",
                            params=params).json()["preview"]
                        donor_facts["value"] = (GPT4O_HANDLE, 96_000, None)
                        missing_reply = tcp.get(
                            f"{P}/stations/not-made-yet/target-model",
                            params=params).json()["preview"]
                        donor_facts["value"] = (GPT4O_HANDLE, 96_000, donor_reply)
                        prepared = tcp.get(
                            f"{P}/stations/not-made-yet/target-model",
                            params=params).json()["preview"]
                        _record(f"Q09 donor reply {donor_reply} exceeds registry "
                                f"{registry_reply}: no early numbers; prepared "
                                f"derived {derived}, arrival {arrival}",
                                all(pv.get("provisional") is True
                                    and pv.get("derived_window") is None
                                    and pv.get("arrival_window") is None
                                    and pv.get("provisional_reason")
                                    == "An estimate until the station is prepared."
                                    for pv in (early, missing_reply))
                                and prepared.get("provisional") is False
                                and prepared.get("derived_window") == derived
                                and prepared.get("arrival_window") == arrival
                                and not (stations_root / "not-made-yet").exists(),
                                f"early={early} missing_reply={missing_reply} "
                                f"prepared={prepared}")
                    holder["client"] = RegistryClient()
                for w in (None, 110_000, 118_000, 4096):
                    params = {"handle": GPT4O_HANDLE}
                    if w is not None:
                        params["window"] = w
                    early = tcp.get(f"{P}/stations/not-made-yet/target-model", params=params).json()["preview"]
                    _record(f"Q08 hosted before station, no fixed reply overlay, window {w}",
                            early.get("arrival_window") is None
                            and early.get("derived_window") is None
                            and early.get("provisional") is True
                            and early.get("warnings") == [], str(early))
                # A same-handle donor whose own allowance differs (8,192, so
                # 118,000 + 8,192 fits the 128,000) removes the warning, and
                # the window itself does not move.
                seed_station(stations_root, "q08-donor", donor_llm={
                    "handle": GPT4O_HANDLE, "context_window": 96_000,
                    "max_tokens": 8_192, "max_reasoning_tokens": 1024})
                donor_pv = tcp.get(
                    f"{P}/stations/q08-donor/target-model",
                    params={"handle": GPT4O_HANDLE, "window": 118_000}
                ).json()["preview"]
                _record("Q08 same-handle donor with its own reply allowance (8,192): "
                        "same window, no warning, no registry-allowance note",
                        donor_pv.get("arrival_window") == 118_000
                        and donor_pv.get("provisional") is False
                        and donor_pv.get("warnings") == [], str(donor_pv))
            put = tcp.put(URL, json={"handle": GPT4O_HANDLE, "summarizer": API_HANDLE})
            _record("Q05 summarizer field is saved; omission removes it without changing legacy response",
                    put.status_code == 200 and put.json().get("summarizer") == API_HANDLE)
            before_bad = tm.read_bytes()
            bad = tcp.put(URL, json={"handle": GPT4O_HANDLE, "summarizer": "openai/not-listed"})
            _record("Q06 invalid summarizer refuses without changing saved bytes",
                    bad.status_code == 400 and tm.read_bytes() == before_bad)
            tcp.put(URL, json={"handle": GPT4O_HANDLE, "window": 110_000})
            _record("Q07 default response and station contain no summarizer field",
                    "summarizer" not in tcp.get(URL).json()
                    and "summarizer" not in json.loads(tm.read_text()))
            before = tm.read_bytes()
            seen = []
            for h, w in ((API_HANDLE, None), (GPT4O_HANDLE, 118_000),
                         (GPT4O_HANDLE, 1), ("openai/not-on-roster", None),
                         (LLAMACPP_TARGET, 200_000)):
                r, pv = preview(h, w)
                seen.append({k: v for k, v in r.json().items()
                             if k != "preview"})
            _record("T22 a preview writes nothing and reports the SAVED choice "
                    "beside it, unchanged (GPT-4o at 110,000), whatever is "
                    "previewed",
                    tm.read_bytes() == before
                    and all(s == {"target_model": GPT4O_HANDLE, "is_api": True,
                                  "window": 110_000} for s in seen)
                    and tcp.get(URL).json()
                    == {"target_model": GPT4O_HANDLE, "is_api": True,
                        "window": 110_000},
                    f"seen={seen}")

            bad = []
            for label, app in (("registry unreachable",
                                make_app({"client": RegistryClient(broken=True)})),
                               ("no client injected", tc)):
                r, pv = preview(GPT4O_HANDLE, 110_000, app=app)
                r2, pv2 = preview(LLAMACPP_TARGET, app=app)
                r3, pv3 = preview(OLLAMA_OTHER, app=app)
                if not (r.status_code == 200
                        and pv.get("derived_window") is None
                        and pv.get("arrival_window") is None
                        and pv.get("refusal") is None
                        and len(pv.get("warnings") or []) == 1
                        and "model registry" in pv["warnings"][0]
                        and GPT4O_HANDLE in pv["warnings"][0]
                        and pv2.get("derived_window") is None
                        and len(pv2.get("warnings") or []) == 1
                        and pv3.get("derived_window") is None
                        and pv3.get("arrival_window") is None
                        and pv3.get("provisional") is True
                        and pv3.get("provisional_reason")
                        == "An estimate until the station is prepared."
                        and pv3.get("warnings") == []):
                    bad.append((label, pv, pv2, pv3))
            _record("T23 the registry cannot be read (Letta unreachable, or no "
                    "client): an API or llama.cpp window is not guessed and "
                    "the answer says why; an Ollama model without a donor "
                    "claims no window and says it is provisional",
                    not bad, f"bad={bad}")

            _, pv_d = preview(LLAMACPP_TARGET)
            _, pv_u = preview(LLAMACPP_TARGET, 200_000)
            _, pv_o = preview(LLAMACPP_TARGET, 300_000)
            _, pv_s = preview(SMALL_API_HANDLE)
            over = model_swap.window_overrun_warning(
                SMALL_API_HANDLE, 18_000, 16_384, 20_000)
            _record("T24 the other kinds: llama.cpp derives 249,000 (kind "
                    "llamacpp), holds 200,000, caps 300,000 at 249,000 with the "
                    "note; a small API model's DERIVED window carries the "
                    "overrun warning too (the plan would say it)",
                    pv_d.get("derived_window") == 249_000
                    and pv_d.get("kind") == "llamacpp"
                    and pv_u.get("arrival_window") == 200_000
                    and pv_u.get("warnings") == []
                    and pv_o.get("arrival_window") == 249_000
                    and len(pv_o.get("warnings") or []) == 1
                    and "300,000 arrives as 249,000" in pv_o["warnings"][0]
                    and pv_s.get("derived_window") == 18_000
                    and bool(over) and pv_s.get("warnings") == [over],
                    f"derived={pv_d} under={pv_u} over={pv_o} small={pv_s}")

            # The donor decides a same-model arrival (fix round 1, Codex
            # finding 2): the preview reads it exactly as the emit plan does.
            seed_station(stations_root, "target-t-donor")
            r, pv_same = preview(LOCAL_HANDLE, 65_536, station="target-t-donor")
            tcp.put(f"{P}/stations/target-t-donor/target-model",
                    json={"handle": LOCAL_HANDLE, "window": 65_536})
            eplan = tcp.post(f"{P}/stations/target-t-donor/emit/plan",
                             json={}).json()
            _, pv_other = preview(OLLAMA_OTHER, 65_536,
                                  station="target-t-donor")
            _record("T25 the donor's own model, saved 65,536 over its 32,768: "
                    "the preview says 32,768 with the plan's own Ollama note, "
                    "and the emit plan agrees (window and note); another "
                    "Ollama model lands on its 40,960",
                    pv_same.get("arrival_window") == 32_768
                    and pv_same.get("kind") == "local"
                    and len(pv_same.get("warnings") or []) == 1
                    and "65,536 arrives as 32,768" in pv_same["warnings"][0]
                    and "only be lowered" in pv_same["warnings"][0]
                    and eplan.get("target_window") == 32_768
                    and pv_same["warnings"][0] in (eplan.get("warnings") or [])
                    and pv_other.get("arrival_window") == 40_960,
                    f"same={pv_same} emit_window={eplan.get('target_window')} "
                    f"emit_warnings={eplan.get('warnings')} other={pv_other}")

            dumped = json.dumps([pv, pv_none, pv_same, pv_o, seen])
            _record("T26 leakage floor: no raw ids in any preview answer",
                    "agent-" not in dumped and "block-" not in dumped
                    and "live-" not in dumped and "message-" not in dumped,
                    "clean")
    finally:
        transporter_router.STATIONS_ROOT = saved_router_root
        station_mod.STATIONS_ROOT = saved_station_root


# ── H-block — the real handle grammar (T1) ──────────────────────────────────
LLAMACPP_HANDLE = "openai-proxy/qwen3.5-27b"
OPENROUTER_HANDLE = "openrouter/anthropic/claude-sonnet-5"
HF_HANDLE = "ollama/hf.co/bartowski/Qwen2.5-32B-Instruct-GGUF:Q4_K_M"
GRAMMAR_REASON = "provider/model handle"     # the grammar's own 400 wording


def _grammar_opts_file(td: Path) -> Path:
    p = td / "model_options_grammar.json"
    p.write_text(json.dumps({
        "api_models": [{"label": "Sonnet", "value": API_HANDLE},
                       {"label": "Sonnet 5 (OR)", "value": OPENROUTER_HANDLE}],
        "local_models": [{"label": "Mistral", "value": LOCAL_HANDLE},
                         {"label": "Qwen 2.5 (hf)", "value": HF_HANDLE},
                         {"label": "Qwen3.5-27B", "value": LLAMACPP_HANDLE}],
    }), encoding="utf-8")
    return p


def run_h_block(tmp: Path) -> None:
    stations_root = tmp / "stations"
    tc = make_app({})
    P = "/api/transporter"
    being = "target-h"

    saved_router_root = transporter_router.STATIONS_ROOT
    saved_station_root = station_mod.STATIONS_ROOT
    saved_run = transporter_router._run
    try:
        transporter_router.STATIONS_ROOT = stations_root
        station_mod.STATIONS_ROOT = stations_root
        root = station_for(stations_root, being)
        tm = root / "target_model.json"

        with mock.patch.object(model_swap, "_MODEL_OPTIONS_PATH",
                               _grammar_opts_file(tmp)):
            got = {}
            for h, want_api in ((LLAMACPP_HANDLE, False),
                                (OPENROUTER_HANDLE, True),
                                (HF_HANDLE, False)):
                r = tc.put(f"{P}/stations/{being}/target-model",
                           json={"handle": h})
                rb = tc.get(f"{P}/stations/{being}/target-model").json()
                got[h] = (r.status_code, r.text[:90], rb)
            _record("H01 PUT accepts openai-proxy/*, openrouter/a/b and "
                    "ollama/hf.co/... handles; GET round-trips",
                    all(got[h][0] == 200
                        and got[h][2] == {"target_model": h, "is_api": a}
                        for h, a in ((LLAMACPP_HANDLE, False),
                                     (OPENROUTER_HANDLE, True),
                                     (HF_HANDLE, False))),
                    f"got={got}")

            # Grammar refusals: each must be the GRAMMAR's 400 (not the
            # roster's), and must leave the saved file byte-unchanged.
            before = tm.read_text(encoding="utf-8") if tm.is_file() else None
            junk = ["openai-proxy/", "/qwen3.5-27b",
                    "/openai-proxy/qwen3.5-27b",
                    "openrouter//claude-sonnet-5", "openrouter/anthropic/",
                    "openrouter/../anthropic/claude-sonnet-5",
                    "openai-proxy/..", "openai/..", "openai/.", "   ",
                    "openrouter/ /claude-sonnet-5"]
            bad = []
            for h in junk:
                r = tc.put(f"{P}/stations/{being}/target-model",
                           json={"handle": h})
                now = tm.read_text(encoding="utf-8") if tm.is_file() else None
                if not (r.status_code == 400 and GRAMMAR_REASON in r.text
                        and now == before):
                    bad.append((h, r.status_code, r.text[:80]))
            _record("H02 the grammar still refuses empty / leading / trailing "
                    "segments, '..', '.', whitespace-only — its own 400, "
                    "nothing saved",
                    not bad, f"not refused by the grammar: {bad}")

            r = tc.put(f"{P}/stations/{being}/target-model",
                       json={"handle": "openai-proxy/not-on-roster"})
            now = tm.read_text(encoding="utf-8") if tm.is_file() else None
            _record("H03 well-shaped but off the curated list -> 400 (roster "
                    "gate stands), nothing saved",
                    r.status_code == 400 and "curated" in r.text
                    and now == before,
                    r.text[:120])

            tm.write_text(json.dumps({"handle": LLAMACPP_HANDLE,
                                      "set_at": "2026-10-08T00:00:00+00:00"}),
                          encoding="utf-8")
            rb = tc.get(f"{P}/stations/{being}/target-model").json()
            st = tc.get(f"{P}/stations/{being}").json()
            _record("H04 hand-planted llama.cpp target reads back (GET + "
                    "station status), not None",
                    rb == {"target_model": LLAMACPP_HANDLE, "is_api": False}
                    and st.get("target_model") == LLAMACPP_HANDLE,
                    f"rb={rb} status_target={st.get('target_model')}")

            r_ok = tc.put(f"{P}/stations/{being}/handle-map",
                          json={"owui_id": "qwen-local",
                                "handle": LLAMACPP_HANDLE})
            r_bad = tc.put(f"{P}/stations/{being}/handle-map",
                           json={"owui_id": "qwen-local",
                                 "handle": "openai-proxy/.."})
            pins = json.loads((root / "handle_map.json")
                              .read_text(encoding="utf-8")) \
                if (root / "handle_map.json").is_file() else {}
            _record("H05 pins: openai-proxy/* accepted, '..' refused",
                    r_ok.status_code == 200 and r_bad.status_code == 400
                    and pins == {"qwen-local": LLAMACPP_HANDLE},
                    f"ok={r_ok.status_code} {r_ok.text[:80]} "
                    f"bad={r_bad.status_code} pins={pins}")

            # Parse: stub the frontend run (capture argv, refuse rc 1) so the
            # route's own grammar checks are what this exercises.
            captured: list[list[str]] = []

            def stub_run(argv):
                captured.append([str(a) for a in argv])
                return 1, "stub frontend refused"

            transporter_router._run = stub_run
            (root / "source" / "export.json").write_text("[]",
                                                         encoding="utf-8")
            (root / "handle_map.json").write_text(json.dumps(
                {"claude-pipe": OPENROUTER_HANDLE, "qwen-hf": HF_HANDLE,
                 "qwen-local": LLAMACPP_HANDLE}), encoding="utf-8")
            r = tc.post(f"{P}/stations/{being}/parse",
                        json={"source_file": "export.json",
                              "provider": "openwebui",
                              "fallback_handle": LLAMACPP_HANDLE})
            argv = captured[-1] if captured else []
            fb_ok = ("--fallback-handle" in argv and argv[
                argv.index("--fallback-handle") + 1] == LLAMACPP_HANDLE)
            _record("H06 parse: openai-proxy/* fallback + openrouter/hf.co "
                    "pins pass the grammar and reach the frontend argv",
                    r.status_code == 422 and "parse failed" in r.text
                    and fb_ok and "--handle-map" in argv,
                    f"status={r.status_code} {r.text[:120]} argv_has_fb="
                    f"{fb_ok} has_map={'--handle-map' in argv}")

        roster = sorted(model_swap.allowed_model_values())
        refused = [h for h in roster
                   if not transporter_router.HANDLE_RE.match(h)]
        _record("H07 every handle on the REAL curated roster passes the "
                "grammar",
                roster and not refused,
                f"{len(refused)}/{len(roster)} refused: {refused[:6]}")
    finally:
        transporter_router.STATIONS_ROOT = saved_router_root
        station_mod.STATIONS_ROOT = saved_station_root
        transporter_router._run = saved_run


# ── E-block — emit sizes the live tail for the target ───────────────────────
# Fixture arithmetic (window 20, every turn ~999 est tokens):
#   no target  -> donor budget 0.5x32768 = 16384 -> 16 live turns (4 demoted)
#   API target -> ceiling budget 0.5x200000 = 100000 -> all 20 live
CEILING_BUDGET = int(backend_af.LIVE_BUDGET_FRACTION
                     * model_swap.GENEROUS_WINDOW_CEILING)


def run_e_block(tmp: Path) -> None:
    stations_root = tmp / "stations"
    # The emit plan reads the window the target will hold from the LIVE
    # registry (2026-10-08, M1/T3) — the injected client is that registry.
    holder: dict = {"client": RegistryClient()}
    tc = make_app(holder)
    P = "/api/transporter"

    captured: list[list[str]] = []
    real_run = transporter_router._run

    def spy_run(argv):
        captured.append([str(a) for a in argv])
        return real_run(argv)

    saved_router_root = transporter_router.STATIONS_ROOT
    saved_station_root = station_mod.STATIONS_ROOT
    saved_run = transporter_router._run
    try:
        transporter_router.STATIONS_ROOT = stations_root
        station_mod.STATIONS_ROOT = stations_root
        transporter_router._run = spy_run

        def emit_being(being: str) -> tuple[dict, dict, list[str]]:
            """PUT-free emit driver: plan, apply, return (plan, apply, argv)."""
            captured.clear()
            plan = tc.post(f"{P}/stations/{being}/emit/plan", json={}).json()
            r = tc.post(f"{P}/stations/{being}/emit/apply",
                        json={"confirm_phrase": f"EMIT {being}"})
            if r.status_code != 200:
                raise AssertionError(f"emit failed: {r.text[:300]}")
            return plan, r.json(), (captured[0] if captured else [])

        def live_count(being: str) -> int:
            af = (stations_root / being / "out"
                  / f"{being}-warmstart.af")
            agent = json.loads(af.read_text(encoding="utf-8"))["agents"][0]
            return len(agent["in_context_message_ids"])

        with mock.patch.object(model_swap, "_MODEL_OPTIONS_PATH",
                               _opts_file(tmp)):
            # E01 — no target: no override flag, donor-window budget.
            being = "target-e-none"
            seed_station(stations_root, being)
            plan, rep, argv = emit_being(being)
            _record("E01 no target: no --max-live-window-tokens, donor "
                    "budget shapes (16 live + system)",
                    "--max-live-window-tokens" not in argv
                    and "--max-live-turn-chars" not in argv
                    and plan["live_turn_char_cap"] == 8000
                    and plan["target_model"] is None
                    and plan["live_budget_tokens"] is None
                    and live_count(being) == 17,
                    f"argv_tail={argv[-4:]} live={live_count(being)} "
                    f"basis={plan['live_budget_basis']}")

            # E02 — API target: ceiling budget flag; ALL window turns live.
            being = "target-e-api"
            seed_station(stations_root, being)
            tc.put(f"{P}/stations/{being}/target-model",
                   json={"handle": API_HANDLE})
            plan, rep, argv = emit_being(being)
            flag_ok = False
            if "--max-live-window-tokens" in argv:
                flag_ok = (argv[argv.index("--max-live-window-tokens") + 1]
                           == str(CEILING_BUDGET))
            # Review fix (Grok W1a #2): the per-turn cap rides with the
            # budget, scaled to it, and the emit record keeps the number.
            cap_ok = ("--max-live-turn-chars" in argv
                      and argv[argv.index("--max-live-turn-chars") + 1]
                      == str(CEILING_BUDGET)
                      and plan["live_turn_char_cap"] == CEILING_BUDGET
                      and rep["live_turn_char_cap"] == CEILING_BUDGET
                      and CEILING_BUDGET > 8000)
            _record("E02b API target: the long-turn cap is passed scaled to "
                    "the live budget and recorded in the emit report",
                    cap_ok, f"argv_tail={argv[-4:]} "
                    f"plan_cap={plan.get('live_turn_char_cap')}")
            _record("E02 API target: ceiling budget passed; all 20 turns "
                    "ride live (the 32K demotion fear, closed)",
                    flag_ok and plan["live_budget_tokens"] == CEILING_BUDGET
                    and live_count(being) == 21,
                    f"flag_ok={flag_ok} live={live_count(being)} "
                    f"plan_budget={plan.get('live_budget_tokens')}")

            # E03 — LOCAL target: donor budget stands (a local target still
            # lives at the 32K default).
            being = "target-e-local"
            seed_station(stations_root, being)
            tc.put(f"{P}/stations/{being}/target-model",
                   json={"handle": LOCAL_HANDLE})
            plan, rep, argv = emit_being(being)
            _record("E03 local target: no override (donor budget, 16 live)",
                    "--max-live-window-tokens" not in argv
                    and "--max-live-turn-chars" not in argv
                    and plan["live_budget_tokens"] is None
                    and "local target" in plan["live_budget_basis"]
                    and live_count(being) == 17,
                    f"basis={plan['live_budget_basis']} "
                    f"live={live_count(being)}")

            # E04 — plan + durable emit report both record the target story.
            rep_dir = stations_root / "target-e-api" / "reports"
            emit_reports = sorted(rep_dir.glob("emit-*.json"))
            rep_doc = json.loads(emit_reports[-1].read_text(encoding="utf-8"))
            _record("E04 emit report records target + budget durably",
                    rep_doc.get("target_model") == API_HANDLE
                    and rep_doc.get("live_budget_tokens") == CEILING_BUDGET
                    and isinstance(rep_doc.get("live_budget_basis"), str),
                    f"report={ {k: rep_doc.get(k) for k in ('target_model', 'live_budget_tokens')} }")

            # E05 — target fell off the curated list after being saved:
            # fail-open to the donor budget + loud plan warning, no crash.
            being = "target-e-ghost"
            root = seed_station(stations_root, being)
            (root / "target_model.json").write_text(
                json.dumps({"handle": "openai/ghost-model"}),
                encoding="utf-8")
            plan, rep, argv = emit_being(being)
            _record("E05 off-roster target: donor budget + loud warning, "
                    "emit still lands",
                    "--max-live-window-tokens" not in argv
                    and plan["live_budget_tokens"] is None
                    and any("no longer on the curated model list" in w
                            for w in plan["warnings"])
                    and live_count(being) == 17,
                    f"warnings={plan['warnings']}")

            def flag_of(argv: list[str]):
                if "--max-live-window-tokens" not in argv:
                    return None
                return int(argv[argv.index("--max-live-window-tokens") + 1])

            # E06 — T3: GPT-4o arrives at clamp_window = 96,000, so the live
            # tail is sized for HALF of that, never the 100,000 constant
            # (which is over the window the being will actually hold).
            being = "target-e-gpt4o"
            seed_station(stations_root, being)
            tc.put(f"{P}/stations/{being}/target-model",
                   json={"handle": GPT4O_HANDLE})
            plan, rep, argv = emit_being(being)
            _record("E06 T3: GPT-4o target -> budget 0.5 x its 96,000 "
                    "arrival window (48,000), not the 100,000 constant",
                    flag_of(argv) == 48_000
                    and plan["live_budget_tokens"] == 48_000
                    and "96000" in plan["live_budget_basis"].replace(",", ""),
                    f"flag={flag_of(argv)} plan={plan.get('live_budget_tokens')}"
                    f" basis={plan.get('live_budget_basis')}")

            # E07 — M1: a llama.cpp target arrives at served - 12,288 =
            # 249,000; its live tail is sized for that, so all 20 ride live
            # (the old code kept the 32K donor budget: 16 live).
            being = "target-e-llamacpp"
            seed_station(stations_root, being)
            tc.put(f"{P}/stations/{being}/target-model",
                   json={"handle": LLAMACPP_TARGET})
            plan, rep, argv = emit_being(being)
            _record("E07 M1: llama.cpp target -> budget 0.5 x 249,000 "
                    "(124,500); all 20 window turns ride live",
                    flag_of(argv) == 124_500
                    and plan["live_budget_tokens"] == 124_500
                    and live_count(being) == 21,
                    f"flag={flag_of(argv)} live={live_count(being)} "
                    f"basis={plan.get('live_budget_basis')}")

            # E08 — registry unreadable (Letta down at emit time): the
            # target's window is UNKNOWN, so emit under the donor budget —
            # never a guessed constant that may overrun the real window —
            # and say so loudly. The emit still lands.
            being = "target-e-noreg"
            seed_station(stations_root, being)
            tc.put(f"{P}/stations/{being}/target-model",
                   json={"handle": GPT4O_HANDLE})
            holder["client"] = RegistryClient(broken=True)
            try:
                plan, rep, argv = emit_being(being)
            finally:
                holder["client"] = RegistryClient()
            _record("E08 registry unreadable: donor budget + loud warning, "
                    "emit still lands",
                    flag_of(argv) is None
                    and plan["live_budget_tokens"] is None
                    and any("registry" in w for w in plan["warnings"])
                    and live_count(being) == 17,
                    f"flag={flag_of(argv)} warnings={plan.get('warnings')}")

            # E09 — T10 at emit: where the apply's reply-allowance floor
            # binds (16,384 + 2,048 over 0.75 x 20,000), the budget follows
            # the floored window the apply will write (18,000 -> 9,000).
            being = "target-e-floor"
            seed_station(stations_root, being)
            tc.put(f"{P}/stations/{being}/target-model",
                   json={"handle": SMALL_API_HANDLE})
            plan, rep, argv = emit_being(being)
            _record("E09 T10: budget follows the apply's floored window "
                    "(0.5 x 18,000 = 9,000)",
                    flag_of(argv) == 9_000
                    and plan["live_budget_tokens"] == 9_000,
                    f"flag={flag_of(argv)} plan={plan.get('live_budget_tokens')}")

            # E10 — fix round 6 (Grok post-landing, finding 2): the curated
            # list cannot be read at emit time (an empty
            # allowed_model_values() is "cannot validate"): the emit still
            # lands under the donor budget, but it says the list could not
            # be read — never that the target "is no longer on the curated
            # model list" (which would send the Steward to re-save a target
            # that is fine).
            being = "target-e-list-unreadable"
            seed_station(stations_root, being)
            tc.put(f"{P}/stations/{being}/target-model",
                   json={"handle": GPT4O_HANDLE})
            with mock.patch.object(model_swap, "_MODEL_OPTIONS_PATH",
                                   tmp / "no-such-model-options.json"):
                plan, rep, argv = emit_being(being)
            _record("E10 an unreadable model list at emit: donor budget, "
                    "the emit lands, and the warning says the list could not "
                    "be read (not 'no longer on the curated model list')",
                    "--max-live-window-tokens" not in argv
                    and plan["live_budget_tokens"] is None
                    and any("could not be read" in w
                            for w in plan["warnings"])
                    and not any("no longer on the curated" in w
                                for w in plan["warnings"])
                    and live_count(being) == 17,
                    f"warnings={plan['warnings']} "
                    f"basis={plan.get('live_budget_basis')}")
    finally:
        transporter_router.STATIONS_ROOT = saved_router_root
        station_mod.STATIONS_ROOT = saved_station_root
        transporter_router._run = saved_run


# ── M-block — move-in applies the target model ──────────────────────────────
GOOD_ROWS = [
    {"key": "journal", "status": "attached"},
    {"key": "chamber", "status": "already_attached"},
    {"key": "lattice", "status": "deferred"},
    {"key": "stop_session", "status": "attached"},
    {"key": "request_hands", "status": "attached"},
]


class _Llm:
    def __init__(self, handle: str, ctx: int, max_tokens: int = 8192):
        self.handle = handle
        self.model = handle
        self.context_window = ctx
        self.max_tokens = max_tokens
        self.max_reasoning_tokens = 1024
        self.enable_reasoner = False    # read by a Session's model stage
        # Already True, so the move-in's step 6a (parallel_tool_calls on) is a
        # no-op here and these cases keep their own write counts; the
        # born-False arrival is probe_parallel_tool_calls_units.py's M block.
        self.parallel_tool_calls = True
        # Letta's LLMConfig default; a llama.cpp body's card temperature is
        # written over it and read back (fix round 3: the shared post-swap
        # step verifies the write, so the mock keeps it).
        self.temperature = 1.0

    def model_dump(self):
        return {"handle": self.handle, "model": self.model,
                "context_window": self.context_window,
                "max_tokens": self.max_tokens,
                "max_reasoning_tokens": self.max_reasoning_tokens,
                "enable_reasoner": self.enable_reasoner,
                "temperature": self.temperature}


class MoveInMock:
    """The agent surface movein_apply touches, seeded from the emitted .af
    (probe_transporter_movein_units.MockLive conventions), plus the llm_config
    surface the model step reads/writes."""

    _TYPE = {"system": "system_message", "user": "user_message",
             "assistant": "assistant_message"}

    def __init__(self, af_path: Path, registry: dict | None = None):
        self.registry = REGISTRY if registry is None else registry
        self.models = SimpleNamespace(
            list=lambda: registry_rows(self.registry))
        doc = json.loads(af_path.read_text(encoding="utf-8"))
        agent = doc["agents"][0]
        # import_file keeps the .af's agent-level system line (the verify
        # step compares it); K-S8 made fixtures carry one.
        self.system = agent.get("system")
        # ...and its memory blocks (O1-04: the verify table's blocks row).
        _rows = doc.get("blocks") or agent.get("blocks") or []
        self._blocks = [SimpleNamespace(id=f"blk-{i}", label=b.get("label"),
                                        value=b.get("value"))
                        for i, b in enumerate(_rows)]
        self._msgs = []
        id_map = {}
        for n, m in enumerate(agent["messages"]):
            live_id = f"live-{n}"
            id_map[m["id"]] = live_id
            self._msgs.append(SimpleNamespace(
                id=live_id,
                message_type=self._TYPE[m["role"]],
                date=datetime.fromisoformat(m["created_at"])))
        self.message_ids = [id_map[i]
                            for i in agent["in_context_message_ids"]]
        # The imported agent starts on the .af's own llm_config (the donor's,
        # carried verbatim), as import_file lands it.
        cfg = agent.get("llm_config") or {}
        self.llm = _Llm(cfg.get("handle") or LOCAL_HANDLE,
                        cfg.get("context_window") or 32768,
                        cfg.get("max_tokens") or 8192)
        self.compaction = {"model": "synthetic/default", "clip_chars": 2000,
                           "prompt": "synthetic private prompt"}
        self.compaction_writes = []
        self.fail_compaction = False
        self.drop_compaction = False
        self.renamed = None
        self.deleted: list = []
        self.llm_writes: list[dict] = []
        self.fail_llm_write = False
        self.drop_temperature = False   # a temperature write that never sticks
        self.agents = SimpleNamespace(
            messages=SimpleNamespace(list=self._list),
            retrieve=self._retrieve,
            import_file=lambda file=None, append_copy_suffix=None, name=None, timeout=None:
                SimpleNamespace(agent_ids=["mock-aid"]),
            update=self._update,
            list=lambda name=None, limit=None: [],
            delete=lambda agent_id=None: self.deleted.append(agent_id),
            tools=SimpleNamespace(
                list=lambda agent_id=None, limit=None: [
                    SimpleNamespace(name=f"tool-{i}") for i in range(7)]),
            blocks=SimpleNamespace(list=lambda agent_id=None: list(self._blocks)),
        )

    def _list(self, agent_id=None, limit=500, after=None, order=None):
        # LIVE_A_PROOF.md §A / live/diag_page.py; full evidence path in fixture.
        from letta_message_paging import message_page
        return message_page(self._msgs, limit=limit, after=after, order=order)

    def _retrieve(self, agent_id=None):
        return SimpleNamespace(name=self.renamed, system=self.system,
                               message_ids=list(self.message_ids),
                               llm_config=self.llm, compaction_settings=dict(self.compaction))

    def _update(self, agent_id=None, name=None, model=None, llm_config=None,
                compaction_settings=None):
        if compaction_settings is not None:
            if self.fail_compaction:
                raise RuntimeError("synthetic private exception must not leak")
            self.compaction_writes.append(dict(compaction_settings))
            if not self.drop_compaction:
                self.compaction.update(compaction_settings)
        if name is not None:
            self.renamed = name
        if llm_config is not None:
            if self.fail_llm_write:
                raise RuntimeError("window write boom")
            self.llm_writes.append(dict(llm_config))
            if "context_window" in llm_config:
                self.llm.context_window = llm_config["context_window"]
            if "max_tokens" in llm_config:
                self.llm.max_tokens = llm_config["max_tokens"]
            # Fix round 8 (Codex confirm 7's note): reasoning-budget writes
            # land too, so an "unchanged budget" check is a real one.
            if "max_reasoning_tokens" in llm_config:
                self.llm.max_reasoning_tokens = llm_config[
                    "max_reasoning_tokens"]
            if "temperature" in llm_config and not self.drop_temperature:
                self.llm.temperature = llm_config["temperature"]
            if llm_config.get("handle"):
                self.llm.handle = llm_config["handle"]

    def drop_ctx(self, live_id: str) -> None:
        self.message_ids = [m for m in self.message_ids if m != live_id]


def run_m_block(tmp: Path) -> None:
    import yaml  # noqa: F401 — manifest read-back
    import being_config
    import tool_manager
    import provisioner

    stations_root = tmp / "stations"
    beings_root = tmp / "beings"
    beings_root.mkdir(parents=True, exist_ok=True)

    holder: dict = {}
    tc = make_app(holder)
    P = "/api/transporter"

    knobs = {"rc_caps": 0, "snap_rc": 0, "swap_raise": False,
             "clamp": 200000,
             # the swap is acknowledged but the model does not change (M29)
             "swap_takes": True,
             # the swap lands but its reasoning budget reads back zero (M30)
             "mrt_lost": False}
    order: list[str] = []

    def fake_ensure(client, agent_id, name, ident, *, created_tool_ids=None):
        return {"status": "ok", "name": name,
                "results": [dict(r) for r in GOOD_ROWS]}

    def fake_run_script(argv, *, with_stderr=False, pass_fds=()):
        s = " ".join(str(a) for a in argv)
        if "apply_capabilities" in s:
            return (knobs["rc_caps"], "")
        if "export_af_snapshot" in s:
            order.append("restore-export")
            fresh = tmp / "fresh-export.af"
            fresh.write_text("{}", encoding="utf-8")
            return (0, f"output: {fresh}\n", "")
        if "snapshot_create" in s:
            if knobs["snap_rc"]:
                return (knobs["snap_rc"], "", "")
            return (0, "snapshot_id: snap-0001\ndirectory: dir\n"
                       "verification: ok\n", "")
        raise AssertionError(f"unexpected script call: {s}")

    def fake_two_step(client, agent_id, target, **kw):
        order.append("swap")
        if knobs["swap_raise"]:
            raise RuntimeError("provider key missing")
        llm = holder["client"].llm
        if llm.handle == target:
            # The real two-step swap is a no-op on the handle it is already on
            # — the window is untouched (fix round 1, Codex finding 2).
            return {"before": target, "after": target, "mrt_preserved": True}
        if not knobs["swap_takes"]:
            # Letta acknowledged the swap; the being is still on the donor's
            # model (nothing re-derived).
            return {"before": LOCAL_HANDLE, "after": target,
                    "mrt_preserved": True}
        llm.handle = target
        # Letta's naked swap re-derives the window (the handle's default —
        # the registry row's context_window) and the reply allowance.
        row = holder["client"].registry.get(target)
        if row:
            llm.context_window = row[2] if len(row) > 2 else row[0]
            llm.max_tokens = row[1]
        if knobs["mrt_lost"]:
            # The naked swap zeroed the budget and the restore did not stick.
            llm.max_reasoning_tokens = 0
            return {"before": LOCAL_HANDLE, "after": target,
                    "mrt_preserved": False}
        return {"before": LOCAL_HANDLE, "after": target,
                "mrt_preserved": True}

    def fake_clamp(client, handle, override=None, current_max_tokens=None):
        return knobs["clamp"]

    def prep(being: str, target: str | None, emit_after_target: bool = True,
             emit_registry: "RegistryClient | None" = None,
             window: int | None = None, donor_llm: dict | None = None):
        """Station + (optional target, optional window) + emit + mock client,
        ready to apply. The emit reads the live registry (M1/T3), so it runs
        against a registry client; the move-in then runs against the agent
        mock."""
        holder["client"] = emit_registry or RegistryClient()
        seed_station(stations_root, being, donor_llm)
        if target and emit_after_target:
            body = {"handle": target}
            if window is not None:
                body["window"] = window
            r = tc.put(f"{P}/stations/{being}/target-model", json=body)
            assert r.status_code == 200, r.text
        plan = tc.post(f"{P}/stations/{being}/emit/plan", json={}).json()
        r = tc.post(f"{P}/stations/{being}/emit/apply",
                    json={"confirm_phrase": f"EMIT {being}"})
        assert r.status_code == 200, r.text
        if target and not emit_after_target:
            r = tc.put(f"{P}/stations/{being}/target-model",
                       json={"handle": target})
            assert r.status_code == 200, r.text
        plant_rehearsal(stations_root / being)   # T2: a rehearsed warm-start
        mock = MoveInMock(stations_root / being / "out"
                          / f"{being}-warmstart.af")
        holder["client"] = mock
        return mock

    def apply_movein(being: str):
        order.clear()
        return tc.post(f"{P}/stations/{being}/movein/apply",
                       json={"confirm_phrase": f"MOVE IN {being}"})

    def manifest_runtime_model(being: str):
        p = beings_root / f"{being}.yaml"
        if not p.is_file():
            return "ABSENT"
        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        return (data.get("runtime") or {}).get("model")

    def manifest_pending(being: str):
        """The settlement-owed marker's handle (runtime.model_pending, read
        with J3's model_swap.pending_settlement), else None."""
        p = beings_root / f"{being}.yaml"
        if not p.is_file():
            return "ABSENT"
        return model_swap.pending_settlement(
            yaml.safe_load(p.read_text(encoding="utf-8")) or {})

    @contextlib.contextmanager
    def wbc_over(client):
        """The Well-Being Center's REAL routes over the arrival — the agent
        mock the move-in used and the manifest it wrote — with only the
        snapshot gate and the curated list stubbed (fix round 3, Grok 2: the
        same-model apply the card names as the remedy)."""
        import manage_router
        with mock.patch.object(manage_router, "_snapshot_gate",
                               lambda name, kind, supplied, p_root:
                               ("snap-1", None)), \
                mock.patch.object(manage_router, "_load_model_allowlist",
                                  model_swap.allowed_model_values):
            router = manage_router.create_manage_router(
                client=client, beings_root=beings_root,
                probes_root=tmp / "probes", backups_root=tmp / "backups")
            app = FastAPI()
            app.include_router(router, prefix="/api/manage")
            yield TestClient(app)

    def wbc_same_model(wtc, being: str, handle: str):
        """The Steward's remedy: the WBC /model/apply on the SAME model, with
        the real two-step swap (a no-op on the handle the being is on).
        Returns (status, body)."""
        model_swap.two_step_model_swap = saved["two_step"]
        try:
            r = wtc.post(f"/api/manage/agents/{being}/model/apply",
                         json={"confirm_name": being,
                               "confirm_phrase": f"MODEL {being}",
                               "model": handle})
        finally:
            model_swap.two_step_model_swap = fake_two_step
        body = (r.json() if r.headers.get("content-type", "")
                .startswith("application/json") else {})
        return r.status_code, body

    saved = {
        "router_root": transporter_router.STATIONS_ROOT,
        "station_root": station_mod.STATIONS_ROOT,
        "beings_root": being_config.BEINGS_ROOT,
        "ensure": tool_manager.ensure_standard,
        "attach": provisioner._attach_custom_group,
        "run_script": transporter_router._run_script,
        "two_step": model_swap.two_step_model_swap,
        "clamp": model_swap.clamp_window,
    }
    try:
        transporter_router.STATIONS_ROOT = stations_root
        station_mod.STATIONS_ROOT = stations_root
        being_config.BEINGS_ROOT = beings_root
        tool_manager.ensure_standard = fake_ensure
        provisioner._attach_custom_group = lambda *a, **k: None
        transporter_router._run_script = fake_run_script
        model_swap.two_step_model_swap = fake_two_step
        model_swap.clamp_window = fake_clamp

        with mock.patch.object(model_swap, "_MODEL_OPTIONS_PATH",
                               _opts_file(tmp)):
            # M01 — no target: byte-identical pre-wave behavior.
            being = "m-none"
            mk = prep(being, None)
            j = apply_movein(being).json()
            _record("M01 no target: zero swaps, requested None, verdict pass",
                    "swap" not in order and j["verdict"] == "pass"
                    and j["model"] == {"requested": None, "applied": False,
                                       "window_after": None,
                                       "mrt_preserved": None, "reason": None}
                    and not mk.llm_writes and not mk.compaction_writes
                    and "summarizer" not in j
                    and mk.compaction["model"] == "synthetic/default"
                    and manifest_runtime_model(being) is None,
                    f"model={j.get('model')} order={order}")

            # Q: optional summarizer, after model settlement, before restore.
            for case, failure in (("chosen", None), ("write", "raise"),
                                  ("readback", "drop"), ("local-default", None)):
                being = "m-summary-" + case
                mk = prep(being, None if case == "local-default" else API_HANDLE)
                original = dict(mk.compaction)
                body = {"handle": None if case == "local-default" else API_HANDLE,
                        "summarizer": API_HANDLE}
                put = tc.put(f"{P}/stations/{being}/target-model", json=body)
                stored = tc.get(f"{P}/stations/{being}/target-model").json()
                plan = tc.post(f"{P}/stations/{being}/movein/plan", json={}).json()
                _record(f"Q01 {case}: summarizer saved and shown in plan",
                        put.status_code == 200 and stored.get("summarizer") == API_HANDLE
                        and plan.get("summarizer") == API_HANDLE,
                        f"put={put.status_code} saved={stored.get('summarizer')} plan={plan.get('summarizer')}")
                mk.fail_compaction = failure == "raise"
                mk.drop_compaction = failure == "drop"
                original_run = transporter_router._run_script
                def check_restore(argv, *a, **kw):
                    if "export_af_snapshot" in " ".join(map(str, argv)) and failure is None:
                        assert mk.compaction["model"] == API_HANDLE, "summarizer must be set before restore"
                    return original_run(argv, *a, **kw)
                with mock.patch.object(transporter_router, "_run_script", check_restore):
                    j = apply_movein(being).json()
                summary = j.get("summarizer", {})
                _record(f"Q02 {case}: chosen summarizer applied and read back; failure keeps arrival",
                        summary.get("requested") == API_HANDLE
                        and summary.get("applied") is (failure is None)
                        and not mk.deleted and (beings_root / f"{being}.yaml").exists()
                        and ((j["verdict"] == "pass" and summary.get("model_after") == API_HANDLE
                              and mk.compaction_writes == [{"model": API_HANDLE}]
                              and mk.compaction == {**original, "model": API_HANDLE}) if failure is None
                             else ("summarizer-apply-failed" in (j.get("verdict_reason") or "")
                                   and "Well-Being Center" in summary.get("reason", "")
                                   and "synthetic private exception" not in json.dumps(j))),
                        f"summary={summary} verdict={j.get('verdict_reason')}")
            # M02 — API target: swap → window → manifest → restore point.
            being = "m-api"
            mk = prep(being, API_HANDLE)
            j = apply_movein(being).json()
            _record("M02 API target: swap+window+manifest land; restore "
                    "point AFTER apply; verdict pass",
                    j["verdict"] == "pass"
                    and j["model"]["requested"] == API_HANDLE
                    and j["model"]["applied"] is True
                    and j["model"]["window_after"] == 200000
                    and mk.llm_writes
                    and mk.llm_writes[-1]["context_window"] == 200000
                    and mk.llm.handle == API_HANDLE
                    and manifest_runtime_model(being) == API_HANDLE
                    and "swap" in order and "restore-export" in order
                    and order.index("swap") < order.index("restore-export"),
                    f"model={j.get('model')} order={order} "
                    f"manifest={manifest_runtime_model(being)}")

            # M03 — LOCAL target: reduce-only path; already at 32768 → no
            # window write, still applied + recorded.
            being = "m-local"
            mk = prep(being, LOCAL_HANDLE)
            j = apply_movein(being).json()
            _record("M03 local target: no clamp write (already 32K), "
                    "applied + manifest recorded",
                    j["verdict"] == "pass"
                    and j["model"]["applied"] is True
                    and j["model"]["window_after"] == 32768
                    and not any("context_window" in w and
                                w.get("context_window") != 32768
                                for w in mk.llm_writes)
                    and manifest_runtime_model(being) == LOCAL_HANDLE,
                    f"model={j.get('model')} writes={mk.llm_writes}")

            # M04 — swap raises: arrival KEPT, loud verdict, no manifest
            # runtime.model.
            being = "m-swapfail"
            knobs["swap_raise"] = True
            mk = prep(being, API_HANDLE)
            j = apply_movein(being).json()
            _record("M04 swap failure: arrival kept, model-apply-failed, "
                    "ref token, no runtime.model",
                    j["verdict"] == "fail"
                    and j["verdict_reason"] == "model-apply-failed"
                    and j["model"]["applied"] is False
                    and str(j["model"]["reason"]).startswith(
                        "swap-failed (RuntimeError) [ref ")
                    and not mk.deleted
                    and (beings_root / f"{being}.yaml").is_file()
                    and (beings_root / being).is_dir()
                    and manifest_runtime_model(being) is None
                    and j["restore_point"]["written"] is True,
                    f"reason={j.get('verdict_reason')} "
                    f"model={j.get('model')} deleted={mk.deleted}")
            knobs["swap_raise"] = False

            # M05 — window write raises after a good swap: kept, loud,
            # stage says window.
            being = "m-winfail"
            mk = prep(being, API_HANDLE)
            mk.fail_llm_write = True
            j = apply_movein(being).json()
            _record("M05 window-set failure after good swap: kept, "
                    "model-apply-failed at the window stage",
                    j["verdict"] == "fail"
                    and j["verdict_reason"] == "model-apply-failed"
                    and str(j["model"]["reason"]).startswith(
                        "window-failed (RuntimeError) [ref ")
                    and not mk.deleted
                    and (beings_root / f"{being}.yaml").is_file(),
                    f"model={j.get('model')}")

            # M06 — all four reasons join in the pinned order.
            being = "m-quad"
            knobs.update(rc_caps=1, snap_rc=1, swap_raise=True)
            mk = prep(being, API_HANDLE)
            # live-24 = the newest authored turn (message-0 is the system
            # head) — guaranteed in the live tail under the API budget.
            mk.drop_ctx("live-24")
            j = apply_movein(being).json()
            _record("M06 four reasons join in pinned order",
                    j["verdict_reason"] == "import-checks-failed+"
                    "equip-failed+model-apply-failed+restore-point-failed",
                    f"reason={j.get('verdict_reason')}")
            knobs.update(rc_caps=0, snap_rc=0, swap_raise=False)

            # M07 — plan fit readout.
            being = "m-fit"
            mk = prep(being, API_HANDLE)
            plan = tc.post(f"{P}/stations/{being}/movein/plan").json()
            fit_api = plan.get("fit") or {}
            ok_api = (plan.get("target_model") == API_HANDLE
                      and fit_api.get("window_after") == 200000
                      and fit_api.get("fits") is True
                      and fit_api.get("live_messages") == 21)
            tc.delete(f"{P}/stations/{being}/target-model")
            plan2 = tc.post(f"{P}/stations/{being}/movein/plan").json()
            fit_local = plan2.get("fit") or {}
            ok_local = (plan2.get("target_model") is None
                        and fit_local.get("window_after") == 32768
                        and fit_local.get("fits") is False
                        and any("NOT comfortably fit" in w
                                for w in plan2.get("warnings", []))
                        and any("re-emit" in w
                                for w in plan2.get("warnings", [])))
            knobs["clamp"] = None
            tc.put(f"{P}/stations/{being}/target-model",
                   json={"handle": API_HANDLE})
            plan3 = tc.post(f"{P}/stations/{being}/movein/plan").json()
            fit_unk = plan3.get("fit") or {}
            ok_unk = fit_unk.get("fits") is None and \
                fit_unk.get("window_after") is None
            knobs["clamp"] = 200000
            _record("M07 plan fit: API fits True / no-target fits False "
                    "with warnings / unknown registry honest None",
                    ok_api and ok_local and ok_unk,
                    f"api={fit_api} local={fit_local} unk={fit_unk} "
                    f"warn2={plan2.get('warnings')}")

            # M08 — leakage floor across the M responses.
            dumped = json.dumps(j) + json.dumps(plan) + json.dumps(plan2)
            _record("M08 leakage floor: no live ids / agent ids in model "
                    "block or fit readout",
                    "mock-aid" not in dumped and "live-" not in dumped
                    and SECRET_TURN not in dumped,
                    "clean")

            # M09 — a llama.cpp target end to end (T-OPEN-3, hermetic): the
            # plan and the apply both land the served window minus reply
            # headroom, and the emit sized the live tail for it.
            being = "m-llamacpp"
            mk = prep(being, LLAMACPP_TARGET)
            lplan = tc.post(f"{P}/stations/{being}/movein/plan").json()
            lfit = lplan.get("fit") or {}
            lj = apply_movein(being).json()
            _record("M09 llama.cpp target: plan + apply land 249,000; all 20 "
                    "turns ride live; runtime.model recorded; verdict pass",
                    lplan.get("target_model") == LLAMACPP_TARGET
                    and lfit.get("window_after") == 249_000
                    and lfit.get("fits") is True
                    and lfit.get("live_messages") == 21
                    and lj["verdict"] == "pass"
                    and lj["model"]["applied"] is True
                    and lj["model"]["window_after"] == 249_000
                    and any(w.get("context_window") == 249_000
                            for w in mk.llm_writes)
                    and manifest_runtime_model(being) == LLAMACPP_TARGET,
                    f"fit={lfit} model={lj.get('model')} "
                    f"verdict={lj.get('verdict_reason')}")

            # M10 — T3 + T10: with the REAL clamp arithmetic, the plan's
            # window, the emit's budget and the apply's write agree — for
            # GPT-4o (96,000) and where the reply-allowance floor binds
            # (18,000; the old plan said 15,000 and the old emit 100,000).
            model_swap.clamp_window = saved["clamp"]
            rows: dict = {}
            try:
                for being, target in (("m-gpt4o", GPT4O_HANDLE),
                                      ("m-floor", SMALL_API_HANDLE)):
                    mk = prep(being, target)
                    cplan = tc.post(f"{P}/stations/{being}/movein/plan").json()
                    erep = json.loads(sorted(
                        (stations_root / being / "reports")
                        .glob("emit-*.json"))[-1].read_text(encoding="utf-8"))
                    cj = apply_movein(being).json()
                    rows[target] = ((cplan.get("fit") or {})
                                    .get("window_after"),
                                    erep.get("live_budget_tokens"),
                                    cj["model"]["window_after"])
            finally:
                model_swap.clamp_window = fake_clamp
            _record("M10 T3+T10: plan window == apply window == 2 x emit "
                    "budget (GPT-4o 96,000; floored 18,000)",
                    rows.get(GPT4O_HANDLE) == (96_000, 48_000, 96_000)
                    and rows.get(SMALL_API_HANDLE) == (18_000, 9_000, 18_000),
                    f"(plan, emit budget, apply)={rows}")

            # M11 — a warm-start emitted while the registry was unreadable
            # (donor budget) is flagged at the move-in plan once the target's
            # real window is known: re-emit so the history is sized for it.
            being = "m-stale-budget"
            mk = prep(being, LLAMACPP_TARGET,
                      emit_registry=RegistryClient(broken=True))
            splan = tc.post(f"{P}/stations/{being}/movein/plan").json()
            _record("M11 plan flags a warm-start sized for a different window "
                    "than the target now gets (re-emit)",
                    any("re-emit" in w and "249000" in w.replace(",", "")
                        for w in splan.get("warnings", [])),
                    f"warnings={splan.get('warnings')}")

            # ── M3 (2026-10-08): the window to live at, chosen at the
            #    Threshold. REAL clamp arithmetic for these cases.
            def latest_emit(being: str) -> dict:
                return json.loads(sorted(
                    (stations_root / being / "reports").glob("emit-*.json"))
                    [-1].read_text(encoding="utf-8"))

            def arrival_cw(being: str):
                p = beings_root / f"{being}.yaml"
                data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
                return data.get("context_window", "ABSENT")

            def overruns(plan: dict) -> list:
                return [w for w in plan.get("warnings", [])
                        if "reply allowance" in w]

            model_swap.clamp_window = saved["clamp"]
            clamp_seen: list = []
            real_clamp = saved["clamp"]

            def rec_clamp(client, handle, override=None,
                          current_max_tokens=None):
                clamp_seen.append((handle, override))
                return real_clamp(client, handle, override,
                                  current_max_tokens)

            model_swap.clamp_window = rec_clamp
            # M29 (2026-10-09) — the console's window field asks the server
            # what a choice would arrive as (GET …/target-model?handle=&
            # window=). That preview must be the move-in plan's twin: asked
            # right after each plan below, for the same station and choice.
            twins: list = []

            def twin(label, being, handle, window, plan):
                params = {"handle": handle}
                if window is not None:
                    params["window"] = window
                r = tc.get(f"{P}/stations/{being}/target-model", params=params)
                pv = ((r.json().get("preview") or {})
                      if r.status_code == 200 else {})
                twins.append({
                    "case": label,
                    "preview_window": pv.get("arrival_window", "ABSENT"),
                    "plan_window": (plan.get("fit") or {}).get("window_after"),
                    "emit_window": latest_emit(being).get("target_window"),
                    "preview_warnings": pv.get("warnings"),
                    "unshared": [w for w in (pv.get("warnings") or [])
                                 if w not in (plan.get("warnings") or [])],
                    "plan_window_warnings": [
                        w for w in (plan.get("warnings") or [])
                        if "arrives as" in w or "reply allowance" in w],
                })

            try:
                # M12 — the emit and the plan both use the saved window.
                # (Each station is planned AND applied before the next is
                # prepared: prep() swaps the shared agent mock.)
                being = "m-win-saved"
                mk = prep(being, GPT4O_HANDLE, window=110_000)
                wplan = tc.post(f"{P}/stations/{being}/movein/plan").json()
                twin("GPT-4o saved 110,000", being, GPT4O_HANDLE, 110_000,
                     wplan)
                erep = latest_emit(being)
                clamp_seen.clear()
                wj = apply_movein(being).json()
                saved_clamps = list(clamp_seen)
                being2 = "m-win-derived"
                prep(being2, GPT4O_HANDLE)
                dplan = tc.post(f"{P}/stations/{being2}/movein/plan").json()
                twin("GPT-4o derived", being2, GPT4O_HANDLE, None, dplan)
                dj = apply_movein(being2).json()
                _record("M12 a saved window shapes the emit (0.5 x 110,000) "
                        "and the plan (window 110,000, 'saved'); none -> "
                        "'derived' 96,000",
                        erep.get("live_budget_tokens") == 55_000
                        and (wplan.get("fit") or {}).get("window_after")
                        == 110_000
                        and wplan.get("window_source") == "saved"
                        and (dplan.get("fit") or {}).get("window_after")
                        == 96_000
                        and dplan.get("window_source") == "derived",
                        f"emit={erep.get('live_budget_tokens')} plan="
                        f"{(wplan.get('fit') or {}).get('window_after')}/"
                        f"{wplan.get('window_source')} derived="
                        f"{(dplan.get('fit') or {}).get('window_after')}/"
                        f"{dplan.get('window_source')}")

                # M13 — the apply lands it and the arrival remembers it.
                _record("M13 apply: clamp gets the saved 110,000, the being "
                        "holds it, and its manifest remembers it for GPT-4o",
                        wj["verdict"] == "pass"
                        and (GPT4O_HANDLE, 110_000) in saved_clamps
                        and wj["model"]["window_after"] == 110_000
                        and wj["model"].get("window_requested") == 110_000
                        and arrival_cw("m-win-saved")
                        == {GPT4O_HANDLE: 110_000},
                        f"clamp={saved_clamps} model={wj.get('model')} "
                        f"manifest_cw={arrival_cw('m-win-saved')!r}")

                # M14 — no window: the arrival manifest is as before.
                _record("M14 no saved window: the arrival manifest carries no "
                        "context_window key (as before)",
                        dj["verdict"] == "pass"
                        and dj["model"]["window_after"] == 96_000
                        and "window_requested" not in dj["model"]
                        and arrival_cw(being2) == "ABSENT",
                        f"model={dj.get('model')} cw={arrival_cw(being2)!r}")

                # M15 — the plan-time overrun warning (never a refusal).
                prep("m-win-over", GPT4O_HANDLE, window=118_000)
                oplan = tc.post(f"{P}/stations/m-win-over/movein/plan").json()
                twin("GPT-4o saved 118,000", "m-win-over", GPT4O_HANDLE,
                     118_000, oplan)
                ow = " ".join(overruns(oplan))
                # (This fixture's donor carries no agent-level system head, so
                # its plans are never "ready" for that unrelated reason — the
                # claim here is that the overrun is a WARNING, not a problem.)
                _record("M15 GPT-4o at 118,000: the plan warns, naming 118,000 "
                        "+ 16,384 = 134,384 over 128,000 (keep 111,616); "
                        "110,000 does not; never a refusal",
                        all(s in ow for s in ("118,000", "16,384", "134,384",
                                              "128,000", "111,616"))
                        and not overruns(wplan)
                        and not any("reply allowance" in p
                                    for p in oplan.get("problems", [])),
                        f"warnings={oplan.get('warnings')} problems="
                        f"{oplan.get('problems')} w110={overruns(wplan)}")

                # M16 — a llama.cpp body under its ceiling: 200,000 holds.
                being = "m-win-lcpp"
                mk = prep(being, LLAMACPP_TARGET, window=200_000)
                lp = tc.post(f"{P}/stations/{being}/movein/plan").json()
                twin("llama.cpp saved 200,000", being, LLAMACPP_TARGET,
                     200_000, lp)
                lerep = latest_emit(being)
                lj2 = apply_movein(being).json()
                _record("M16 llama.cpp + saved 200,000 (under the 249,000 "
                        "ceiling): plan, emit (100,000), apply and the "
                        "arrival manifest agree",
                        (lp.get("fit") or {}).get("window_after") == 200_000
                        and lerep.get("live_budget_tokens") == 100_000
                        and lj2["model"]["window_after"] == 200_000
                        and arrival_cw(being) == {LLAMACPP_TARGET: 200_000},
                        f"plan={(lp.get('fit') or {}).get('window_after')} "
                        f"emit={lerep.get('live_budget_tokens')} "
                        f"apply={lj2.get('model')} "
                        f"cw={arrival_cw(being)!r}")

                # M17 — fix round 1 (Codex finding 2): a saved window on the
                # SAME Ollama model the donor runs on, above the donor's
                # 32,768. The swap is a no-op and Ollama is reduce-only, so the
                # being arrives at 32,768 — plan, emit and apply must all say
                # so, and the plan must say the saved window cannot take effect.
                being = "m-ollama-same"
                prep(being, LOCAL_HANDLE, window=65_536)
                sp = tc.post(f"{P}/stations/{being}/movein/plan").json()
                twin("the donor's own Ollama model, saved 65,536", being,
                     LOCAL_HANDLE, 65_536, sp)
                se = latest_emit(being)
                sj = apply_movein(being).json()
                _record("M17 same Ollama model, saved 65,536 over the donor's "
                        "32,768: plan, emit (16,384) and apply agree on "
                        "32,768, and the plan says the saved window cannot "
                        "take effect",
                        (sp.get("fit") or {}).get("window_after") == 32_768
                        and se.get("live_budget_tokens") == 16_384
                        and sj["model"]["window_after"] == 32_768
                        and any("65,536" in w and "32,768" in w
                                for w in sp.get("warnings", [])),
                        f"plan={(sp.get('fit') or {}).get('window_after')} "
                        f"emit={se.get('live_budget_tokens')} "
                        f"apply={sj.get('model', {}).get('window_after')} "
                        f"warnings={sp.get('warnings')}")

                # M18 — another Ollama model: it starts at ITS default
                # (40,960), never its 128,000 arch max; reduce-only after that.
                being = "m-ollama-other"
                prep(being, OLLAMA_OTHER, window=65_536)
                opl = tc.post(f"{P}/stations/{being}/movein/plan").json()
                twin("another Ollama model, saved 65,536", being, OLLAMA_OTHER,
                     65_536, opl)
                oe = latest_emit(being)
                oj = apply_movein(being).json()
                _record("M18 another Ollama model, saved 65,536: plan, emit "
                        "(20,480) and apply agree on its 40,960 default",
                        (opl.get("fit") or {}).get("window_after") == 40_960
                        and oe.get("live_budget_tokens") == 20_480
                        and oj["model"]["window_after"] == 40_960,
                        f"plan={(opl.get('fit') or {}).get('window_after')} "
                        f"emit={oe.get('live_budget_tokens')} "
                        f"apply={oj.get('model', {}).get('window_after')}")

                # M19 — fix round 2 (Codex confirming pass #1): a donor that
                # is ALREADY on the API target, with its own reply allowance
                # (4,096 — not the registry's 16,384). The REAL two-step swap
                # is a no-op there, so the being keeps 4,096 and the apply's
                # clamp floors at 6,144: a saved 8,192 lands as 8,000. The
                # plan and the emit must predict exactly that.
                being = "m-api-same"
                mk = prep(being, GPT4O_HANDLE, window=8_192, donor_llm={
                    "handle": GPT4O_HANDLE, "context_window": 96_000,
                    "max_tokens": 4_096, "max_reasoning_tokens": 1024})
                model_swap.two_step_model_swap = saved["two_step"]
                try:
                    ap = tc.post(f"{P}/stations/{being}/movein/plan").json()
                    twin("a donor already on GPT-4o with a 4,096 reply "
                         "allowance, saved 8,192", being, GPT4O_HANDLE, 8_192,
                         ap)
                    ae = latest_emit(being)
                    aj = apply_movein(being).json()
                finally:
                    model_swap.two_step_model_swap = fake_two_step
                awrites = [w.get("context_window") for w in mk.llm_writes]
                _record("M19 same-handle API donor with its own 4,096 reply "
                        "allowance, saved 8,192: plan, emit (4,000) and the "
                        "REAL swap + window step agree on 8,000",
                        (ap.get("fit") or {}).get("window_after") == 8_000
                        and ae.get("live_budget_tokens") == 4_000
                        and aj["model"]["window_after"] == 8_000
                        and awrites == [8_000],
                        f"plan={(ap.get('fit') or {}).get('window_after')} "
                        f"emit={ae.get('live_budget_tokens')} "
                        f"apply={aj.get('model', {}).get('window_after')} "
                        f"llm_writes={awrites}")

                # M29 — the preview behind the console's window field agreed
                # with the move-in plan in every case above: the same arrival
                # window (and the emit's), and the plan's own window warnings
                # — nothing the plan does not say, nothing it says left out.
                want = {"GPT-4o saved 110,000": 110_000,
                        "GPT-4o derived": 96_000,
                        "GPT-4o saved 118,000": 118_000,
                        "llama.cpp saved 200,000": 200_000,
                        "the donor's own Ollama model, saved 65,536": 32_768,
                        "another Ollama model, saved 65,536": 40_960,
                        "a donor already on GPT-4o with a 4,096 reply "
                        "allowance, saved 8,192": 8_000}
                off = [t for t in twins
                       if not (t["preview_window"] == t["plan_window"]
                               == t["emit_window"] == want.get(t["case"])
                               and t["unshared"] == []
                               and t["preview_warnings"]
                               == t["plan_window_warnings"])]
                _record("M29 the window preview is the move-in plan's twin in "
                        "all seven saved-window cases: one arrival window "
                        "(preview = plan = emit) and the plan's own window "
                        "warnings, word for word",
                        len(twins) == 7 and not off
                        # (not vacuous: several cases do carry a warning)
                        and sum(1 for t in twins if t["preview_warnings"]) >= 3,
                        f"cases={len(twins)} off={off}")

                # M20 — fix round 3 (Grok 1): a station target that passes the
                # handle grammar but is NOT on the curated list (planted by
                # hand, or pruned from model_options.json after it was saved
                # — T1 made such handles readable). The plan says the arrival
                # lands on the local default; the apply must agree: no swap,
                # and no window recorded for the off-list handle.
                being = "m-off-list"
                mk = prep(being, None)
                (stations_root / being / "target_model.json").write_text(
                    json.dumps({"handle": OFF_LIST_HANDLE,
                                "window": 200_000}), encoding="utf-8")
                xp = tc.post(f"{P}/stations/{being}/movein/plan").json()
                xj = apply_movein(being).json()
                _record("M20 an off-list target (grammar-valid, not on the "
                        "curated list): the plan says local default and the "
                        "apply agrees — no swap, no window recorded, the "
                        "being stays on the model it was imported on",
                        xp.get("target_model") is None
                        and any("local default" in w
                                for w in xp.get("warnings", []))
                        and (xp.get("fit") or {}).get("window_after")
                        == 32_768
                        and "swap" not in order
                        and xj["model"]["requested"] is None
                        and xj["verdict"] == "pass"
                        and mk.llm.handle == LOCAL_HANDLE
                        and mk.llm.context_window == 32_768
                        and arrival_cw(being) == "ABSENT"
                        and manifest_runtime_model(being) is None,
                        f"plan_target={xp.get('target_model')} "
                        f"plan_window={(xp.get('fit') or {}).get('window_after')} "
                        f"order={order} model={xj.get('model')} "
                        f"verdict={xj.get('verdict_reason')} "
                        f"handle={mk.llm.handle} cw={arrival_cw(being)!r}")

                # M21 — fix round 3 (Grok 2): the model registry answers at
                # emit (the live tail is sized for GPT-4o's 96,000) but not at
                # the apply. The window cannot be decided there: never called
                # applied, no window invented, and the settlement left owed
                # for the target so a same-model apply can finish it.
                being = "m-reg-down"
                mk = prep(being, GPT4O_HANDLE)

                def _registry_down():
                    raise ConnectionError("registry unreachable")

                mk.models = SimpleNamespace(list=_registry_down)
                rj = apply_movein(being).json()
                _record("M21 registry readable at emit, unreadable at the "
                        "apply: applied false, window-failed "
                        "(RegistryUnavailable), no window written, the "
                        "settlement owed for the target, verdict fail",
                        latest_emit(being).get("live_budget_tokens") == 48_000
                        and rj["verdict"] == "fail"
                        and rj["verdict_reason"] == "model-apply-failed"
                        and rj["model"]["applied"] is False
                        and str(rj["model"]["reason"]).startswith(
                            "window-failed (RegistryUnavailable) [ref ")
                        and not any("context_window" in w
                                    for w in mk.llm_writes)
                        and manifest_pending(being) == GPT4O_HANDLE,
                        f"emit={latest_emit(being).get('live_budget_tokens')} "
                        f"model={rj.get('model')} "
                        f"verdict={rj.get('verdict_reason')} "
                        f"writes={mk.llm_writes} "
                        f"pending={manifest_pending(being)!r}")

                # M21b — fix round 4 (Codex confirm 3, finding 2): the remedy
                # WHILE the outage persists, then after it ends. The WBC
                # same-model apply must not call an unfinished settlement a
                # success: it names the part (the Threshold's vocabulary),
                # applied false, the marker kept — and once the registry
                # answers, the same apply lands the planned 96,000 and clears
                # the marker.
                with wbc_over(mk) as wtc:
                    st1, b1 = wbc_same_model(wtc, being, GPT4O_HANDLE)
                    pend1 = manifest_pending(being)
                    mk.models = SimpleNamespace(
                        list=lambda: registry_rows(mk.registry))
                    st2, b2 = wbc_same_model(wtc, being, GPT4O_HANDLE)
                _record("M21b the same-model WBC apply while the registry is "
                        "still down: not a success — 500, applied false, "
                        "window-failed (RegistryUnavailable), marker kept; "
                        "once it answers, 200 at the planned 96,000 and the "
                        "marker cleared",
                        st1 == 500 and b1.get("applied") is False
                        and b1.get("settlement_owed") is True
                        and str(b1.get("reason")).startswith(
                            "window-failed (RegistryUnavailable)")
                        and pend1 == GPT4O_HANDLE
                        and st2 == 200 and b2.get("applied") is True
                        and b2.get("context_window_after") == 96_000
                        and manifest_pending(being) is None,
                        f"first={st1} {b1!r} pending={pend1!r} "
                        f"second={st2} {b2!r} "
                        f"after={manifest_pending(being)!r}")

                # M22 — fix round 3 (Grok 2): the window write fails AFTER a
                # good swap. The being is already ON the target, at the
                # window the naked swap left (GPT-4o's 128,000 — not the
                # saved 110,000 the plan and the emit used). The settlement
                # marker went into the manifest BEFORE the swap's first write
                # and stays owed, so the remedy the card names — apply the
                # SAME model again in the Well-Being Center — really runs (it
                # answered 400 "no-op" before) and lands the saved 110,000.
                being = "m-win-repair"
                mk = prep(being, GPT4O_HANDLE, window=110_000)
                rplan = tc.post(f"{P}/stations/{being}/movein/plan").json()
                pend_at_swap: list = []

                def marking_swap(client, agent_id, target, **kw):
                    pend_at_swap.append(manifest_pending(being))
                    return fake_two_step(client, agent_id, target)

                model_swap.two_step_model_swap = marking_swap
                mk.fail_llm_write = True
                try:
                    fj = apply_movein(being).json()
                finally:
                    mk.fail_llm_write = False
                    model_swap.two_step_model_swap = fake_two_step
                after_fail = (mk.llm.handle, mk.llm.context_window,
                              manifest_pending(being))
                with wbc_over(mk) as wtc:
                    # The card's Model tab offers Apply only when the plan
                    # says eligible — the same gate, read first.
                    wp = wtc.get(f"/api/manage/agents/{being}/model/plan",
                                 params={"model": GPT4O_HANDLE}).json()
                    # Fix round 4 (Codex confirm 3, finding 2): the remedy
                    # while the window write still fails — then once it
                    # works again.
                    mk.fail_llm_write = True
                    try:
                        st_f, b_f = wbc_same_model(wtc, being, GPT4O_HANDLE)
                    finally:
                        mk.fail_llm_write = False
                    pend_f = manifest_pending(being)
                    cw_f = mk.llm.context_window
                    st_ok, wbody = wbc_same_model(wtc, being, GPT4O_HANDLE)
                _record("M22b the same-model WBC apply while the window write "
                        "still fails: not a success — 500, applied false, "
                        "window-failed (RuntimeError), the marker kept, the "
                        "window still the swap's 128,000",
                        st_f == 500 and b_f.get("applied") is False
                        and b_f.get("settlement_owed") is True
                        and str(b_f.get("reason")).startswith(
                            "window-failed (RuntimeError)")
                        and pend_f == GPT4O_HANDLE and cw_f == 128_000,
                        f"{st_f} {b_f!r} pending={pend_f!r} cw={cw_f}")
                _record("M22 the window write fails after a good swap: "
                        "applied false, window-failed, the being on the "
                        "target at the swap's 128,000 with the settlement "
                        "owed (marked before the swap); the same-model WBC "
                        "apply then lands the planned 110,000 and settles it",
                        (rplan.get("fit") or {}).get("window_after")
                        == 110_000
                        and fj["verdict"] == "fail"
                        and fj["model"]["applied"] is False
                        and str(fj["model"]["reason"]).startswith(
                            "window-failed (RuntimeError) [ref ")
                        and pend_at_swap == [GPT4O_HANDLE]
                        and after_fail == (GPT4O_HANDLE, 128_000,
                                           GPT4O_HANDLE)
                        and wp.get("eligible_for_live_apply") is True
                        and st_ok == 200
                        and wbody.get("context_window_after") == 110_000
                        and mk.llm.context_window == 110_000
                        and manifest_pending(being) is None
                        and manifest_runtime_model(being) == GPT4O_HANDLE,
                        f"plan={(rplan.get('fit') or {}).get('window_after')} "
                        f"model={fj.get('model')} at_swap={pend_at_swap} "
                        f"after_fail={after_fail} "
                        f"plan_eligible={wp.get('eligible_for_live_apply')} "
                        f"{wp.get('blocking_reasons')} wbc={st_ok} "
                        f"{str(wbody)[:160]!r} cw={mk.llm.context_window} "
                        f"pending={manifest_pending(being)!r}")

                # M23 — the marker's other half: an arrival that settled
                # fully carries none (the record that names the model clears
                # it in the same write).
                settled_beings = ("m-api", "m-llamacpp", "m-win-saved",
                                  "m-api-same")
                _record("M23 a fully settled arrival carries no settlement "
                        "marker (API, llama.cpp, a saved window, a "
                        "same-handle donor) and records its model",
                        all(manifest_pending(b) is None
                            for b in settled_beings)
                        and all(manifest_runtime_model(b)
                                not in (None, "ABSENT")
                                for b in settled_beings),
                        f"{[(b, manifest_pending(b)) for b in settled_beings]}")

                # M24 — "applied" means fully settled: a llama.cpp arrival
                # whose card temperature does not stick (the post-swap step
                # reads it back) lands its window but is not applied; the
                # settlement stays owed, so a same-model apply finishes it.
                being = "m-temp-drop"
                mk = prep(being, LLAMACPP_TARGET)
                mk.drop_temperature = True
                tj = apply_movein(being).json()
                _record("M24 a llama.cpp arrival whose card temperature does "
                        "not stick: the 249,000 window lands, but applied "
                        "false, temperature-failed (NotApplied), the "
                        "settlement owed",
                        tj["verdict"] == "fail"
                        and tj["model"]["applied"] is False
                        and tj["model"]["window_after"] == 249_000
                        and str(tj["model"]["reason"]).startswith(
                            "temperature-failed (NotApplied) [ref ")
                        and manifest_pending(being) == LLAMACPP_TARGET,
                        f"model={tj.get('model')} "
                        f"pending={manifest_pending(being)!r}")

                # M24b — fix round 4 (Codex confirm 3, finding 2): the remedy
                # for a temperature that does not stick, WHILE it still does
                # not, then once it does. CONTEXT cannot finish this one (it
                # sets no temperature and clears no marker); only the
                # same-model apply can, and it must not call the failure a
                # success.
                with wbc_over(mk) as wtc:
                    st1, b1 = wbc_same_model(wtc, being, LLAMACPP_TARGET)
                    pend1, temp1 = manifest_pending(being), mk.llm.temperature
                    mk.drop_temperature = False
                    st2, b2 = wbc_same_model(wtc, being, LLAMACPP_TARGET)
                _record("M24b the same-model WBC apply while the card "
                        "temperature still does not stick: not a success — "
                        "500, applied false, temperature-failed "
                        "(NotApplied), marker kept, temperature still 1.0; "
                        "once it sticks, 200, temperature 0.7, marker cleared",
                        st1 == 500 and b1.get("applied") is False
                        and b1.get("settlement_owed") is True
                        and str(b1.get("reason")).startswith(
                            "temperature-failed (NotApplied)")
                        and pend1 == LLAMACPP_TARGET and temp1 == 1.0
                        and st2 == 200 and b2.get("applied") is True
                        and mk.llm.temperature == 0.7
                        and manifest_pending(being) is None,
                        f"first={st1} {b1!r} pending={pend1!r} temp={temp1} "
                        f"second={st2} {b2!r} temp={mk.llm.temperature} "
                        f"after={manifest_pending(being)!r}")

                # M24c — the WBC card on those two real answers: the page's
                # own adapter (runModelApply, under node) takes the failure
                # path for the unsettled one — the server's sentence naming
                # temperature-failed, never "Model changed" — and doModelApply's
                # failure branch re-offers Apply with the target kept (the
                # retry path); the settled answer is the success.
                ui = _model_apply_ui({"unsettled": (st1, b1),
                                      "settled": (st2, b2)})
                if ui is None:
                    print("  SKIP  M24c the card's adapter — no `node` on "
                          "PATH (dev-only; the backend checks above ran)")
                elif "_error" in ui:
                    _record("M24c the card's adapter harness ran", False,
                            ui["_error"])
                else:
                    un, ok = ui.get("unsettled") or {}, ui.get("settled") or {}
                    _record("M24c the WBC card stays on its retry path for the "
                            "unsettled answer (its message names "
                            "temperature-failed; Apply re-offered, target "
                            "kept) and shows success only once it settled",
                            un.get("ok") is False
                            and "temperature-failed (NotApplied)"
                            in str(un.get("message"))
                            and "Model changed" not in str(un.get("message"))
                            and ui.get("_failure_is_retry_path") is True
                            and ok.get("ok") is True,
                            f"ui={ui!r}")

                # M25/M26 — fix round 5 (Codex confirm 4, finding 1): the
                # registry ANSWERS but cannot decide the window — no row for
                # the target (M25), or a row whose maximum is not a positive
                # int (M26; provider registrations changing between the swap
                # and the settling). Never "settled" with the swap's raw
                # window left and the saved 110,000 unapplied: the arrival is
                # not applied and stays owed; the same-model WBC apply says so
                # while the registry still cannot decide it; once the row is
                # back, the identical request applies the saved 110,000 and
                # clears the marker.
                for tag, why, broken in (
                        ("M25", "RegistryRowMissing",
                         lambda reg: {h: r for h, r in reg.items()
                                      if h != GPT4O_HANDLE}),
                        ("M26", "RegistryWindowInvalid",
                         lambda reg: {**reg,
                                      GPT4O_HANDLE: (0, 16_384, 128_000)})):
                    being = f"m-{why.lower()}"
                    mk = prep(being, GPT4O_HANDLE, window=110_000)
                    bad_rows = registry_rows(broken(mk.registry))
                    mk.models = SimpleNamespace(list=lambda rows=bad_rows:
                                                list(rows))
                    aj = apply_movein(being).json()
                    pend_a, cw_a = manifest_pending(being), mk.llm.context_window
                    with wbc_over(mk) as wtc:
                        st1, b1 = wbc_same_model(wtc, being, GPT4O_HANDLE)
                        pend1 = manifest_pending(being)
                        cw1 = mk.llm.context_window
                        mk.models = SimpleNamespace(
                            list=lambda m=mk: registry_rows(m.registry))
                        st2, b2 = wbc_same_model(wtc, being, GPT4O_HANDLE)
                    _record(f"{tag} the registry answers without a usable "
                            f"row ({why}): the arrival is not applied "
                            f"(window-failed ({why})) and stays owed at the "
                            "swap's 128,000; the same-model WBC apply says so "
                            "(500) while it lasts; with the row back the "
                            "identical request applies the saved 110,000 and "
                            "clears the marker",
                            aj["verdict"] == "fail"
                            and aj["model"]["applied"] is False
                            and str(aj["model"]["reason"]).startswith(
                                f"window-failed ({why}) [ref ")
                            and pend_a == GPT4O_HANDLE and cw_a == 128_000
                            and st1 == 500 and b1.get("applied") is False
                            and str(b1.get("reason")).startswith(
                                f"window-failed ({why})")
                            and pend1 == GPT4O_HANDLE and cw1 == 128_000
                            and st2 == 200
                            and b2.get("context_window_after") == 110_000
                            and mk.llm.context_window == 110_000
                            and manifest_pending(being) is None,
                            f"arrival={aj.get('model')} pending={pend_a!r} "
                            f"cw={cw_a} first={st1} {b1!r} "
                            f"pending1={pend1!r} cw1={cw1} second={st2} "
                            f"{b2!r} cw={mk.llm.context_window} "
                            f"after={manifest_pending(being)!r}")

                # M27 — fix round 5 (Codex confirm 4, finding 2): the
                # record-only exception, end to end, as the card and the
                # runbook now describe it. The model record cannot be written
                # (the window settles): the arrival is manifest-failed and
                # owed; the same-model WBC apply WHILE the record still fails
                # is the documented partial success — 200, applied, "Model
                # changed.", manifest_recorded false + the warning, the marker
                # still set — and the card's own adapter shows "Manifest
                # recorded: no" (its flag false); once the record can be
                # written, the identical request records it and clears the
                # marker.
                being = "m-record-only"
                mk = prep(being, GPT4O_HANDLE, window=110_000)
                real_record = model_swap.record_runtime_model

                def _record_fails(*a, **k):
                    raise OSError("synthetic manifest write failure")

                model_swap.record_runtime_model = _record_fails
                try:
                    aj = apply_movein(being).json()
                    pend_a = manifest_pending(being)
                    with wbc_over(mk) as wtc:
                        st1, b1 = wbc_same_model(wtc, being, GPT4O_HANDLE)
                        pend1 = manifest_pending(being)
                        model_swap.record_runtime_model = real_record
                        st2, b2 = wbc_same_model(wtc, being, GPT4O_HANDLE)
                finally:
                    model_swap.record_runtime_model = real_record
                ui = _model_apply_ui({"record_only": (st1, b1)})
                ui_ok = (ui is None or ("_error" not in ui
                         and (ui.get("record_only") or {}).get("ok") is True
                         and (ui.get("record_only") or {})
                         .get("manifest_recorded") is False))
                if ui is None:
                    print("  SKIP  M27's card-adapter leg — no `node` on PATH "
                          "(dev-only; the backend legs ran)")
                _record("M27 a record that alone cannot be written: the "
                        "arrival is manifest-failed and owed; the same-model "
                        "WBC apply while it persists is the documented "
                        "partial success (200, 'Model changed.', "
                        "manifest_recorded false + the warning, marker still "
                        "set; the card shows 'Manifest recorded: no'); once "
                        "the record works, the identical request records it "
                        "and clears the marker",
                        aj["model"]["applied"] is False
                        and str(aj["model"]["reason"]).startswith(
                            "manifest-failed (OSError) [ref ")
                        and aj["model"]["window_after"] == 110_000
                        and pend_a == GPT4O_HANDLE
                        and st1 == 200 and b1.get("applied") is True
                        and b1.get("manifest_recorded") is False
                        and "manifest could not record" in str(
                            b1.get("warning"))
                        and pend1 == GPT4O_HANDLE and ui_ok
                        and st2 == 200 and b2.get("manifest_recorded") is True
                        and manifest_pending(being) is None
                        and manifest_runtime_model(being) == GPT4O_HANDLE,
                        f"arrival={aj.get('model')} pending={pend_a!r} "
                        f"first={st1} {b1!r} pending1={pend1!r} ui={ui!r} "
                        f"second={st2} {b2!r} "
                        f"after={manifest_pending(being)!r}")

                # M29 — integration review I1 (second half): the swap is
                # acknowledged but the arrival is still on the model it was
                # imported on. The shared step used to dress that model in the
                # target's window and record the target as the being's model
                # ("applied: true"). Now it settles nothing: the reason is the
                # swap stage's own — the model change did not finish — the
                # arrival is kept, the target is not recorded, and the
                # settlement marker written before the swap stays owed.
                being = "m-swap-no-take"
                mk = prep(being, GPT4O_HANDLE, window=110_000)
                donor_handle, donor_window = (mk.llm.handle,
                                              mk.llm.context_window)
                knobs["swap_takes"] = False
                swap_words = []
                try:
                    with mock.patch.object(transporter_router.logger, "warning",
                                           lambda fmt, *args: swap_words.append(fmt % args)):
                        hj = apply_movein(being).json()
                finally:
                    knobs["swap_takes"] = True
                _record("M29-fix swap mismatch says arrival kept, not on target, retry same model",
                        any("arrival is KEPT" in line and "not on the target" in line
                            and "SAME model" in line and "first conversation" in line
                            and "already changed" not in line for line in swap_words),
                        repr(swap_words))
                _record("M29 a swap that did not take: applied false, "
                        "swap-failed (HandleMismatch), nothing of the "
                        "target's written onto the donor's model, the "
                        "target not recorded, the settlement owed, the "
                        "arrival kept",
                        hj["verdict"] == "fail"
                        and hj["verdict_reason"] == "model-apply-failed"
                        and hj["model"]["applied"] is False
                        and str(hj["model"]["reason"]).startswith(
                            "swap-failed (HandleMismatch) [ref ")
                        and not mk.llm_writes
                        and (mk.llm.handle, mk.llm.context_window)
                        == (donor_handle, donor_window)
                        and donor_handle != GPT4O_HANDLE
                        and manifest_runtime_model(being) is None
                        and manifest_pending(being) == GPT4O_HANDLE
                        and not mk.deleted
                        and hj["restore_point"]["written"] is True,
                        f"reason={hj.get('verdict_reason')} "
                        f"model={hj.get('model')} writes={mk.llm_writes} "
                        f"llm=({mk.llm.handle}, {mk.llm.context_window}) "
                        f"runtime_model={manifest_runtime_model(being)!r} "
                        f"pending={manifest_pending(being)!r}")

                # M30 — integration review I7: the swap lands and the window
                # settles, but the reasoning budget the swap restored reads
                # back zero (mrt_preserved false). The step never heard of
                # that result: `applied` read true and the marker was cleared,
                # so nothing ever finished it. Now: reasoning-failed, the
                # arrival kept with its model and window, the settlement
                # owed — and the documented remedy works: the SAME model
                # applied in the Well-Being Center restores the budget (the
                # real swap's own repair), settles and clears the marker.
                being = "m-mrt-lost"
                mk = prep(being, GPT4O_HANDLE, window=110_000)
                knobs["mrt_lost"] = True
                try:
                    rj = apply_movein(being).json()
                finally:
                    knobs["mrt_lost"] = False
                pend_r = manifest_pending(being)
                state_r = (mk.llm.handle, mk.llm.context_window,
                           mk.llm.max_reasoning_tokens)
                with wbc_over(mk) as wtc:
                    st_r, b_r = wbc_same_model(wtc, being, GPT4O_HANDLE)
                _record("M30 a reasoning budget that did not stick: applied "
                        "false, reasoning-failed (NotApplied), mrt_preserved "
                        "false — the arrival kept on its model at the saved "
                        "110,000, the model recorded, the settlement owed",
                        rj["verdict"] == "fail"
                        and rj["verdict_reason"] == "model-apply-failed"
                        and rj["model"]["applied"] is False
                        and rj["model"]["mrt_preserved"] is False
                        and str(rj["model"]["reason"]).startswith(
                            "reasoning-failed (NotApplied) [ref ")
                        and rj["model"]["window_after"] == 110_000
                        and state_r == (GPT4O_HANDLE, 110_000, 0)
                        and pend_r == GPT4O_HANDLE and not mk.deleted,
                        f"model={rj.get('model')} state={state_r} "
                        f"pending={pend_r!r}")
                _record("M30b the same-model WBC apply finishes it: 200, the "
                        "budget restored (1,024), the marker cleared",
                        st_r == 200 and b_r.get("applied") is True
                        and b_r.get("max_reasoning_tokens_preserved") is True
                        and mk.llm.max_reasoning_tokens == 1024
                        and manifest_pending(being) is None
                        and manifest_runtime_model(being) == GPT4O_HANDLE,
                        f"wbc={st_r} {b_r!r} "
                        f"mrt={mk.llm.max_reasoning_tokens} "
                        f"pending={manifest_pending(being)!r}")

                # M28 — fix round 6 (Grok post-landing, finding 2): the
                # curated model list cannot be read (model_options.json
                # unreadable or mid-replace). allowed_model_values() is then
                # EMPTY, which its own contract says is "cannot validate",
                # never "not allowed". The plan says the list could not be
                # read (never "no longer on the curated model list", and no
                # re-emit advice for a target that did not change); the
                # apply leaves the model step unapplied with that reason —
                # nothing swapped, the arrival kept, the target and its saved
                # window still on record — so the verdict is fail
                # (model-apply-failed), never a pass with nothing requested.
                being = "m-list-unreadable"
                mk = prep(being, GPT4O_HANDLE, window=110_000)
                with mock.patch.object(model_swap, "_MODEL_OPTIONS_PATH",
                                       tmp / "no-such-model-options.json"):
                    up = tc.post(f"{P}/stations/{being}/movein/plan").json()
                    uj = apply_movein(being).json()
                uw = up.get("warnings", [])
                _record("M28 an unreadable model list is not 'off the list': "
                        "the plan says it could not be read; the apply swaps "
                        "nothing, keeps the arrival and the target on record, "
                        "and the verdict is model-apply-failed with "
                        "swap-failed (ModelListUnreadable)",
                        any("could not be read" in w for w in uw)
                        and not any("no longer on the curated" in w
                                    for w in uw)
                        and not any("emitted under target" in w for w in uw)
                        and up.get("target_model") is None
                        and "swap" not in order
                        and uj["model"]["requested"] == GPT4O_HANDLE
                        and uj["model"]["applied"] is False
                        and str(uj["model"]["reason"]).startswith(
                            "swap-failed (ModelListUnreadable) [ref ")
                        and uj["verdict"] == "fail"
                        and "model-apply-failed" in str(uj["verdict_reason"])
                        and not mk.deleted
                        and (beings_root / f"{being}.yaml").is_file()
                        and mk.llm.handle == LOCAL_HANDLE
                        and arrival_cw(being) == {GPT4O_HANDLE: 110_000},
                        f"plan_target={up.get('target_model')} warnings={uw} "
                        f"order={order} model={uj.get('model')} "
                        f"verdict={uj.get('verdict')}/"
                        f"{uj.get('verdict_reason')} handle={mk.llm.handle} "
                        f"cw={arrival_cw(being)!r}")

                # M28b — fix round 7 (Codex confirm 6, finding 1): the same
                # unreadable list, but the donor ALREADY runs on the target
                # (a supported same-model donor, as M19), with a nonzero
                # reasoning budget and an output cap that needs no
                # correction. Nothing is swapped, yet the arrival still owes
                # its saved window: the settlement must be recorded as owed
                # for the target, or the runbook's remedy — apply that model
                # in the Well-Being Center once the list reads — is a healthy
                # "no-op" 400 forever. While the list stays unreadable the
                # WBC still refuses to validate (422); once it reads, a FRESH
                # WBC instance (the Hearth restarted, reading the persisted
                # manifest) settles the saved window and clears the marker.
                # GPT-4o (128,000 -> saved 110,000) and an Ollama body
                # (40,960 -> saved 24,576).
                for tag, handle, cw0, mt0, saved_w in (
                        ("GPT-4o", GPT4O_HANDLE, 128_000, 16_384, 110_000),
                        ("Ollama", OLLAMA_OTHER, 40_960, 8_192, 24_576)):
                    being = f"m-list-same-{tag.lower()}"
                    mk = prep(being, handle, window=saved_w, donor_llm={
                        "handle": handle, "context_window": cw0,
                        "max_tokens": mt0, "max_reasoning_tokens": 1024})
                    with mock.patch.object(model_swap, "_MODEL_OPTIONS_PATH",
                                           tmp / "no-such-model-options.json"):
                        sj = apply_movein(being).json()
                        pend_a = manifest_pending(being)
                        cw_a = mk.llm.context_window
                        with wbc_over(mk) as wtc:
                            st0, b0 = wbc_same_model(wtc, being, handle)
                    # The list reads again; the persisted manifest is what a
                    # fresh router (a restarted Hearth) reads.
                    pend_disk = manifest_pending(being)
                    with wbc_over(mk) as wtc:
                        st1, b1 = wbc_same_model(wtc, being, handle)
                    _record(f"M28b {tag}: a same-model donor with the list "
                            "unreadable at arrival — nothing swapped, the "
                            "settlement recorded as owed for the target; the "
                            "WBC refuses while the list is unreadable, and "
                            "once it reads the same-model apply (fresh "
                            f"router, persisted manifest) lands the saved "
                            f"{saved_w:,} and clears the marker",
                            "swap" not in order
                            and sj["model"]["applied"] is False
                            and str(sj["model"]["reason"]).startswith(
                                "swap-failed (ModelListUnreadable) [ref ")
                            and sj["verdict"] == "fail"
                            and pend_a == handle and cw_a == cw0
                            and st0 == 422 and pend_disk == handle
                            and st1 == 200 and b1.get("applied") is True
                            and b1.get("context_window_after") == saved_w
                            and mk.llm.context_window == saved_w
                            and mk.llm.max_reasoning_tokens == 1024
                            and manifest_pending(being) is None,
                            f"arrival={sj.get('model')} pending={pend_a!r} "
                            f"cw={cw_a} unreadable_wbc={st0} {b0!r} "
                            f"pending_disk={pend_disk!r} recovered={st1} "
                            f"{b1!r} cw={mk.llm.context_window} "
                            f"after={manifest_pending(being)!r}")

                # M28c — and when that marker cannot be written, the failure
                # is named in the reason (type only) and the arrival is KEPT:
                # it never escapes into the move-in's rollback.
                being = "m-list-marker-fails"
                mk = prep(being, GPT4O_HANDLE, window=110_000, donor_llm={
                    "handle": GPT4O_HANDLE, "context_window": 128_000,
                    "max_tokens": 16_384, "max_reasoning_tokens": 1024})

                def _marker_fails(*a, **k):
                    raise OSError("synthetic marker write failure")

                with mock.patch.object(model_swap, "_MODEL_OPTIONS_PATH",
                                       tmp / "no-such-model-options.json"), \
                        mock.patch.object(model_swap,
                                          "mark_settlement_pending",
                                          _marker_fails):
                    cj = apply_movein(being).json()
                _record("M28c the marker write fails too: the reason names it "
                        "(swap-failed (ModelListUnreadable; marker OSError)), "
                        "the arrival is kept, the verdict model-apply-failed",
                        str(cj["model"]["reason"]).startswith(
                            "swap-failed (ModelListUnreadable; marker "
                            "OSError) [ref ")
                        and "synthetic" not in json.dumps(cj)
                        and cj["verdict"] == "fail"
                        and "model-apply-failed" in str(cj["verdict_reason"])
                        and not mk.deleted
                        and (beings_root / f"{being}.yaml").is_file()
                        and manifest_pending(being) is None,
                        f"model={cj.get('model')} verdict={cj.get('verdict')}/"
                        f"{cj.get('verdict_reason')} deleted={mk.deleted}")

                # M28d — fix round 8 (Codex confirm 7, finding 1): the OTHER
                # channels that act on the marker — a Session and an Orchestra
                # day already on the model — run WHILE the list is still
                # unreadable. The shared post-swap step must not guess the
                # window rule (an unreadable list used to read as "local":
                # 128,000 -> 32,768 with no override, a saved 110,000 over
                # 96,000 declined as reduce-only) and must keep the marker, so
                # the WBC can still finish the settlement once the list reads.
                # The real run_session.two_step_model_swap and the real
                # day_runtime.run_day model stage (stopped right after it, as
                # J3's X-section does) over the arrival's mock and manifest.
                import day_runtime as dr
                import orchestra_common as oc
                import run_session as rs

                class _DayStageDone(Exception):
                    pass

                def day_model_stage(client, being: str, handle: str):
                    lines: list[str] = []
                    with mock.patch.object(oc, "LEASES_DIR",
                                           _turn_lease.LEASES_DIR), \
                            mock.patch.object(dr, "_runlog",
                                              lambda b, d, r, m:
                                              lines.append(m)), \
                            mock.patch.object(dr, "_install_signal_handlers",
                                              lambda: None), \
                            mock.patch.object(
                                dr, "_almanac_line",
                                lambda *a, **k: (_ for _ in ()).throw(
                                    _DayStageDone())):
                        dr._STOP["requested"] = False
                        try:
                            res = dr.run_day(client, being, {"model": handle},
                                             "2026-10-09",
                                             beings_root=beings_root,
                                             dry_run=False)
                        except _DayStageDone:
                            res = "past-model-stage"
                    return res, lines

                def _autonomy(data):
                    caps = data.get("capabilities")
                    caps = dict(caps) if isinstance(caps, dict) else {}
                    caps["autonomy"] = True
                    data["capabilities"] = caps

                for tag, cw0, saved_w, expect in (
                        ("no override", 128_000, None, 96_000),
                        ("saved 110,000 over 96,000", 96_000, 110_000,
                         110_000)):
                    being = ("m-list-chan-derived" if saved_w is None
                             else "m-list-chan-saved")
                    mk = prep(being, GPT4O_HANDLE, window=saved_w, donor_llm={
                        "handle": GPT4O_HANDLE, "context_window": cw0,
                        "max_tokens": 16_384, "max_reasoning_tokens": 1024})
                    with mock.patch.object(model_swap, "_MODEL_OPTIONS_PATH",
                                           tmp / "no-such-model-options.json"):
                        aj = apply_movein(being).json()
                        being_config.mutate_manifest(being, _autonomy,
                                                     root=beings_root)
                        s_res = rs.two_step_model_swap(mk, "mock-aid",
                                                       GPT4O_HANDLE, False,
                                                       being=being)
                        cw_s, pend_s = (mk.llm.context_window,
                                        manifest_pending(being))
                        d_res, d_lines = day_model_stage(mk, being,
                                                         GPT4O_HANDLE)
                        cw_d, pend_d = (mk.llm.context_window,
                                        manifest_pending(being))
                    with wbc_over(mk) as wtc:
                        st, b = wbc_same_model(wtc, being, GPT4O_HANDLE)
                    d_line = next((m for m in d_lines
                                   if m.startswith("model:")), "")
                    _record(f"M28d ({tag}) a Session and an Orchestra day on "
                            "the same model while the list is still "
                            "unreadable: no window rule guessed (stays "
                            f"{cw0:,}), the settlement still owed "
                            "(ModelListUnreadable named, marker kept); once "
                            f"the list reads the WBC lands {expect:,} and "
                            "clears the marker, reasoning budget kept",
                            aj["model"]["applied"] is False
                            and s_res is False
                            and cw_s == cw0 and pend_s == GPT4O_HANDLE
                            and d_res == "past-model-stage"
                            and cw_d == cw0 and pend_d == GPT4O_HANDLE
                            and "ModelListUnreadable" in d_line
                            and "still owed" in d_line
                            and st == 200
                            and b.get("context_window_after") == expect
                            and mk.llm.context_window == expect
                            and mk.llm.max_reasoning_tokens == 1024
                            and manifest_pending(being) is None,
                            f"arrival={aj.get('model', {}).get('reason')} "
                            f"session={s_res!r} cw_s={cw_s} pend_s={pend_s!r} "
                            f"day={d_res!r} cw_d={cw_d} pend_d={pend_d!r} "
                            f"line={d_line!r} wbc={st} {b!r} "
                            f"cw={mk.llm.context_window} "
                            f"mrt={mk.llm.max_reasoning_tokens} "
                            f"after={manifest_pending(being)!r}")

                # M28e — fix round 9 (Codex confirm 8, finding 1): the list
                # READS but does not name the target — an incomplete edit or
                # restoration naming only other models, or a malformed
                # api_models group beside a valid local group. That is no
                # positive classification of GPT-4o either: a Session or a day
                # (each independently, each from a fresh arrival marker) must
                # not take the local rule, must name ModelNotListed, keep the
                # window and the marker; once the full list is back, the WBC
                # lands 96,000 / 110,000, keeps the 1,024 budget, clears it.
                unrelated = tmp / "roster-other-models-only.json"
                unrelated.write_text(json.dumps({
                    "api_models": [],
                    "local_models": [{"value": "ollama/review-local"}]}),
                    encoding="utf-8")
                bad_api = tmp / "roster-malformed-api-group.json"
                bad_api.write_text(json.dumps({
                    "api_models": "not-a-list",
                    "local_models": [{"value": "ollama/review-local"}]}),
                    encoding="utf-8")

                def session_stage(client, being: str, handle: str):
                    lines: list[str] = []
                    with mock.patch.object(rs, "log", lines.append):
                        res = rs.two_step_model_swap(client, "mock-aid",
                                                     handle, False,
                                                     being=being)
                    return res, lines

                n = 0
                for roster_tag, roster, variants, channels in (
                        ("other models only", unrelated,
                         (("no override", 128_000, None, 96_000),
                          ("saved 110,000 over 96,000", 96_000, 110_000,
                           110_000)),
                         ("Session", "day")),
                        ("a malformed api group", bad_api,
                         (("no override", 128_000, None, 96_000),
                          ("saved 110,000 over 96,000", 96_000, 110_000,
                           110_000)),
                         ("Session", "day"))):
                    for var_tag, cw0, saved_w, expect in variants:
                        for channel in channels:
                            n += 1
                            being = f"m-not-listed-{n}"
                            mk = prep(being, GPT4O_HANDLE, window=saved_w,
                                      donor_llm={
                                          "handle": GPT4O_HANDLE,
                                          "context_window": cw0,
                                          "max_tokens": 16_384,
                                          "max_reasoning_tokens": 1024})
                            with mock.patch.object(
                                    model_swap, "_MODEL_OPTIONS_PATH",
                                    tmp / "no-such-model-options.json"):
                                apply_movein(being)
                            being_config.mutate_manifest(being, _autonomy,
                                                         root=beings_root)
                            pend0 = manifest_pending(being)
                            with mock.patch.object(model_swap,
                                                   "_MODEL_OPTIONS_PATH",
                                                   roster):
                                if channel == "Session":
                                    res, lines = session_stage(
                                        mk, being, GPT4O_HANDLE)
                                    ok_res = res is False
                                else:
                                    res, lines = day_model_stage(
                                        mk, being, GPT4O_HANDLE)
                                    ok_res = res == "past-model-stage"
                                cw_mid = mk.llm.context_window
                                pend_mid = manifest_pending(being)
                            with wbc_over(mk) as wtc:
                                st, b = wbc_same_model(wtc, being,
                                                       GPT4O_HANDLE)
                            named = any("ModelNotListed" in ln
                                        for ln in lines)
                            _record(f"M28e {channel}, a list naming "
                                    f"{roster_tag} ({var_tag}): no local rule "
                                    "guessed for GPT-4o — ModelNotListed "
                                    f"named, window stays {cw0:,}, settlement "
                                    "owed, marker kept; with the full list "
                                    f"back the WBC lands {expect:,}, keeps "
                                    "1,024, clears the marker",
                                    pend0 == GPT4O_HANDLE and ok_res
                                    and named and cw_mid == cw0
                                    and pend_mid == GPT4O_HANDLE
                                    and st == 200
                                    and b.get("context_window_after")
                                    == expect
                                    and mk.llm.context_window == expect
                                    and mk.llm.max_reasoning_tokens == 1024
                                    and manifest_pending(being) is None,
                                    f"pend0={pend0!r} res={res!r} "
                                    f"named={named} cw_mid={cw_mid} "
                                    f"pend_mid={pend_mid!r} wbc={st} {b!r} "
                                    f"cw={mk.llm.context_window} "
                                    f"mrt={mk.llm.max_reasoning_tokens} "
                                    f"after={manifest_pending(being)!r} "
                                    f"lines={lines[-3:]!r}")
            finally:
                model_swap.clamp_window = fake_clamp
    finally:
        transporter_router.STATIONS_ROOT = saved["router_root"]
        station_mod.STATIONS_ROOT = saved["station_root"]
        being_config.BEINGS_ROOT = saved["beings_root"]
        tool_manager.ensure_standard = saved["ensure"]
        provisioner._attach_custom_group = saved["attach"]
        transporter_router._run_script = saved["run_script"]
        model_swap.two_step_model_swap = saved["two_step"]
        model_swap.clamp_window = saved["clamp"]


def main() -> int:
    print("Probe — Threshold target-model wave units")
    with tempfile.TemporaryDirectory() as td:
        run_t_block(Path(td))
    with tempfile.TemporaryDirectory() as td:
        run_h_block(Path(td))
    with tempfile.TemporaryDirectory() as td:
        run_e_block(Path(td))
    with tempfile.TemporaryDirectory() as td:
        run_m_block(Path(td))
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
