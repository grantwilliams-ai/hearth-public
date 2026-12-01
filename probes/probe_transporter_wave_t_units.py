#!/usr/bin/env python3
"""Probe — transporter Wave-T units (the "Bring <name> home" redesign wave).

Hermetic: temp dirs only, no station tree under the repo, no Letta, no
network. Reuses the FIXW2 harness's fixture builders (intermediate / donor /
real backend_af emit) by import; the FIXW2 file itself stays byte-unmodified.

S-block — cross-step station serialization (the Wave-2 ledger observation:
emit and move-in held DIFFERENT locks, so an emit could rewrite
out/<being>-warmstart.af mid-move-in) + the additive `busy_step` status field:
  S01 a mid-flight step (occupied via the same _station_step guard the routes
      run under) makes a DIFFERENT step for the same being refuse 409, the
      body naming the running step; after release the same request succeeds
  S02 same-step 409 bodies are BYTE-IDENTICAL to the pre-Wave-T literals
      (the FIXW2-harness compatibility contract), for all five steps
  S03 `busy_step` on GET /stations/{being}: the running step's name while
      occupied, null after; the stations-list rows carry the same field
  S04 FIXW2-harness pattern preserved: holding ONLY the raw per-step lock
      (no registry entry) still meets the same-step 409 — the L-block's
      exact acquire-raw-lock shape stays green by construction
  S05 the registry clears even when the step body raises: after an exception
      inside the guard, busy_step is null and the per-step lock re-acquires
  S06 cross-BEING independence: being A mid-move-in never blocks an emit for
      being B
  S07 HR-010: parse 409s while an emit runs, naming the emit — BEFORE any
      parse argv is built (no subprocess)
  S08 HR-010: blocks PUT + handle-map PUT/DELETE each 409 mid-emit and
      nothing lands on disk (fail closed)
  S09 HR-010: parse 409s while a move-in runs, naming the move-in
  S10 HR-010 inverse: a running parse makes emit/apply 409 naming the parse,
      and busy_step reads 'parse'
  S11 HR-010: a double-fired parse meets the new byte-pinned same-step 409
      literal; the five pre-Wave-T bodies re-assert byte-identical

W-block — HR-010 rider (intermediate write atomicity):
  W1 transporter_common.write_json (the parse subprocess's intermediate
      writer) lands exact content + returns the final file's sha, no residue
  W2 write_json is temp+replace in source — a reader mid-parse sees the old
      intermediate or the new one, never a truncated file

U-block — BUG-53 (source upload collision honesty):
  U01 first upload OK; response keys ok/filename/bytes/sha256 present
  U02 re-upload of the SAME bytes → 200, additive already_present:true,
      same sha; the file is untouched
  U03 upload of DIFFERENT bytes under the SAME name → 409 in plain words;
      the original file is byte-untouched (raw exports are preserved as
      received — never silently replaced)

O-block — BUG-52 (import-orphan best-effort cleanup):
  O01 rehearse: import_file succeeds but returns no id → 422 raised AND the
      just-created probe-named orphan (`hearth-probe-movein-<being>`) is
      best-effort deleted by name
  O02 trust-check: same no-id path → 422; the expected copy names (the .af
      agent's own name and its `_copy` form) are swept when probe-shaped
  O03 move-in: same no-id path; a non-probe-shaped candidate name is
      NEVER deleted (log-only) — §2.13's probe-naming floor holds even in
      cleanup — and because that copy may remain, the answer is 502 in plain
      words ("may already exist", "do not import it again"), not a 422
  O04 control: a normal import (id present) never triggers the sweep

A-block — BUG-51 (atomic emit finalize, router-side; backend_af byte-identical):
  A01 happy emit: out/<being>-warmstart.af + history package land complete,
      no *.tmp-emit* residue in out/, report sha matches the final file
  A02 red-shape: a backend that writes a PARTIAL .af then exits nonzero →
      422 AND warmstart_present stays False (no truncated .af under the
      final name; pre-fix this left a half-written warm-start that status
      reported as present)

T-block — trust-check durable report + verified-sha resume truth:
  T01 trust-check writes reports/trust-<ts>.json (like its four siblings) and
      the response carries report_file + additive warmstart_sha256 matching
      the emitted file
  T02 rehearse response + report carry the same additive warmstart_sha256
  T03 leakage floor: the trust report carries no corpus text, no live ids
  (2026-10-09 — the wake turn's one more attempt. Seen live that day and on
  2026-07-16 / 2026-07-19: every verify row pass, wake_turn fail "marker absent
  from assistant_message" in about a second, the identical request passing
  right after. The wake turn proves the import can take a turn and answer; it
  does not grade the donor model's obedience)
  T05 the stubbed smoke answering "marker absent" twice: the reason passes
      through verbatim and the report says wake_turn_attempts 2
  T08 a normal reply without the marker, then one with it: pass, 2 attempts,
      the second prompt the firmer one
  T09 two normal replies without the marker: fail, the authored reason, 2
      attempts — never a third
  T10 a stream error: fail, ONE attempt (a real fault is never retried)
  T11 no assistant message at all: fail, ONE attempt
  T12 a reply without the marker whose run did not end normally (an error
      event, a stop reason other than end_turn, no stop reason): fail, ONE
      attempt, the reason says how it ended
  T13 rehearse, through the route: absent-then-present is verdict pass with
      wake_turn_attempts 2 in the answer and the report
  T14 rehearse: absent twice is verdict fail, the reason and attempts 2 in the
      answer and the report, torn down to nothing
  T15 rehearse: a stream error is verdict fail after ONE attempt
  T16 trust-check: the same rule; smoke_attempts in the answer and the report
  T17 the reply text never reaches an answer, a report or the log

P-block — verify pagination (Wave-2 observation (1)):
  P01 a >500-message history served in 500-message pages verifies pass —
      every page is read (pre-fix the verify saw only the first 500 and
      failed `present` on a healthy arrival)
  P02 the paginating mock proves >1 page was actually requested
  P03 an absurd history (> the sanity ceiling) refuses 422 rather than
      verifying dishonestly

Y-block — BUG-50 (export_af_snapshot YAML reading):
  Y01 a nested `status:` / `agent_id:` line under a mapping key no longer
      shadows the top-level values (pre-fix the flat parser took the LAST
      occurrence of any key at any depth)
  Y02 flat manifests read exactly as before (top-level status/agent_id)

D-block — MOVE-IN-PATH-11 (the donor 422 names its cause):
  D01 a refused donor provision surfaces ProvisionResult.error in the 422
      detail (pre-fix: bare "donor provision refused (status partial)")
  D02 the reason is sanitized — a Letta-id-shaped sentinel inside it is
      redacted, never reaching the wire (AGENTS §2.1)
  D03 the pre-existing status literal is preserved (additive, not a rename)
  D04 a refusal carrying no error says "no reason reported", never "None"
  D05 a multi-line provider exception leaves no secret-shaped tail on the
      wire (Bearer …, sk-…, api_key=…, password=…)
  D06 nothing after the exception's FIRST LINE reaches the wire — no
      response body, no submitted block text
  D07 the reason stays USEFUL: the class name and the first line's cause
      still reach the Steward
  D08 the 422 carries an 8-hex [ref …] token and the SERVER LOG carries the
      full error text under that same token (ERR-A correlation)
  D09 an Authorization: Bearer <JWT> on the FIRST line does not cross (no
      sk- prefix for the bare-key alternative to fall back on)
  D10 Authorization: Basic <base64> is redacted
  D11 a key name with a word-char prefix (LETTA_SERVER_PASSWORD=) is a key
  D12 a JSON-quoted credential value is redacted
  D13 a Google-shaped provider key (AIza…) is redacted
  D14 controls: useful reasons (a model handle, an unreachable URL, a block
      limit, context/max_tokens figures) pass through byte-identical
  D15 a QUOTED header dict — {'Authorization': 'Bearer <jwt>'}, its
      double-quoted twin, and a quoted Basic value — is redacted
  D16 a user:password@ credential inside a URL is redacted; the host and
      path stay readable
  D17 the value tail runs to the END of the line: an unlisted scheme word
      (Token), a list-valued header repr and a `:=` separator no longer
      leave the credential on the wire

G-block — MOVE-IN-PATH-06 (history_package is THIS run's package):
  G01 an archival emit writes a package and reports its sha
  G02 a following default-tier re-emit — which writes no package — reports
      history_package: null (pre-fix: the earlier package's name + sha)
  G03 the earlier package is NOT unlinked; it stays byte-identical on disk
  G04 the emit report's read_back still lists it, so the residue is visible
  G05 not-too-strict: a later archival emit reports its package again
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
TRANSPORTER = REPO / "transporter"
sys.path.insert(0, str(TRANSPORTER))
sys.path.insert(0, str(HERE))

from fastapi import HTTPException  # noqa: E402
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
import probe_transporter_movein_units as w2  # noqa: E402 — fixture builders

_results: list[tuple[str, bool, str]] = []


def _record(case: str, ok: bool, detail: str = "") -> None:
    _results.append((case, ok, detail))
    mark = "PASS" if ok else "FAIL"
    line = f"  [{mark}] {case}"
    if detail:
        line += f" — {detail}"
    print(line)


# The pre-Wave-T same-step 409 literals (FIXW2-pinned wire bodies).
SAME_STEP_409 = {
    "emit": "an emit is already running for this being",
    "donor": "a donor provision is already running for this being",
    "trust": "a trust-check is already running for this being",
    "rehearse": "a rehearsal is already running for this being",
    "movein": "a move-in is already running for this being",
}

# HR-010 additive literal: parse now enters the same per-being registry
# (blocks/pins holds are instantaneous, so only parse has a meaningful
# same-step double-fire on the wire).
PARSE_SAME_STEP_409 = "a parse is already running for this being"


def _mk_app(get_client=None, **router_kw):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    app = FastAPI()
    app.include_router(
        transporter_router.create_transporter_router(get_client=get_client,
                                                     **router_kw),
        prefix="/api/transporter")
    # Match the real server: an unhandled exception is a 500 response, not a
    # re-raise into the caller (Z03 drives the rollback with a forced one).
    return TestClient(app, raise_server_exceptions=False)


class _Patched:
    """Point the router + station module at a temp stations/beings tree."""

    def __init__(self, tmp: Path):
        sys.path.insert(0, str(REPO / "scripts"))
        import station as station_mod
        import being_config
        self.station_mod = station_mod
        self.being_config = being_config
        self.stations_root = tmp / "stations"
        self.beings_root = tmp / "beings"
        self.beings_root.mkdir(parents=True, exist_ok=True)
        self.saved = (transporter_router.STATIONS_ROOT,
                      station_mod.STATIONS_ROOT, being_config.BEINGS_ROOT)

    def __enter__(self):
        import station as station_mod
        transporter_router.STATIONS_ROOT = self.stations_root
        station_mod.STATIONS_ROOT = self.stations_root
        self.being_config.BEINGS_ROOT = self.beings_root
        return self

    def __exit__(self, *a):
        import station as station_mod
        (transporter_router.STATIONS_ROOT,
         station_mod.STATIONS_ROOT,
         self.being_config.BEINGS_ROOT) = self.saved
        return False


def _make_station(tc, root: Path, being: str, af_src: Path | None = None,
                  inter: dict | None = None, donor_src: Path | None = None):
    r = tc.post("/api/transporter/stations/create", json={"being": being})
    assert r.status_code == 200, f"station create failed for {being}"
    st = root / being
    if inter is not None:
        (st / "intermediate" / "intermediate.json").write_text(
            json.dumps(inter), encoding="utf-8")
    if af_src is not None:
        # K-S8: the station's warm-start names its own being, as a real one does.
        w2.place_warmstart(af_src, st / "out" / f"{being}-warmstart.af", being)
        # T2 (2026-10-08): move-in crosses only a warm-start a rehearsal
        # passed on — every station built with one is rehearsed. (After the
        # intermediate: the planted emit record names what the station holds.)
        w2.plant_rehearsal(st)
    if donor_src is not None:
        shutil.copyfile(donor_src, st / "donor" / "fresh.af")
    return st


# ── S-block — cross-step serialization + busy_step ──────────────────────────
def run_s_block(tmp: Path) -> None:
    inter = w2.build_intermediate()
    af_src = w2.emit(tmp, inter, w2.build_donor(), tag="s")
    donor_src = tmp / "donor-s.af"

    with _Patched(tmp) as env:
        tc = _mk_app()
        P = "/api/transporter"
        _make_station(tc, env.stations_root, "wt-cross",
                      inter=inter, donor_src=donor_src)

        # S01 — a mid-flight move-in (the guard the route itself runs under)
        # refuses a concurrent emit; the same emit succeeds after release.
        guard = transporter_router._station_step("wt-cross", "movein")
        guard.__enter__()
        r_busy = tc.post(f"{P}/stations/wt-cross/emit/apply",
                         json={"confirm_phrase": "EMIT wt-cross"})
        # S03 while occupied — status + list both name the step.
        r_st = tc.get(f"{P}/stations/wt-cross")
        r_ls = tc.get(f"{P}/stations")
        guard.__exit__(None, None, None)
        r_free = tc.post(f"{P}/stations/wt-cross/emit/apply",
                         json={"confirm_phrase": "EMIT wt-cross"})
        _record("S01 cross-step: emit 409s naming the mid-flight move-in, "
                "then succeeds after release",
                r_busy.status_code == 409
                and "a move-in is already running" in r_busy.text
                and "one transporter step at a time" in r_busy.text
                and r_free.status_code == 200
                and r_free.json().get("ok") is True,
                f"busy={r_busy.status_code} free={r_free.status_code}")
        row = next((x for x in r_ls.json()["stations"]
                    if x["being"] == "wt-cross"), {})
        _record("S03 busy_step: 'movein' while occupied (status + list), "
                "null after",
                r_st.json().get("busy_step") == "movein"
                and row.get("busy_step") == "movein"
                and tc.get(f"{P}/stations/wt-cross").json()["busy_step"]
                is None,
                f"status={r_st.json().get('busy_step')!r}")

        # S02 — same-step bodies byte-identical (all five steps). Raw-lock
        # holds reproduce the FIXW2 L-block shape exactly (also S04).
        _make_station(tc, env.stations_root, "wt-same", af_src=af_src,
                      inter=inter, donor_src=donor_src)
        ok_bodies, details = True, []
        calls = {
            "emit": lambda: tc.post(
                f"{P}/stations/wt-same/emit/apply",
                json={"confirm_phrase": "EMIT wt-same"}),
            "donor": lambda: tc.post(
                f"{P}/stations/wt-same/donor/provision",
                json={"confirm_phrase": "DONOR wt-same"}),
            "trust": lambda: tc.post(f"{P}/stations/wt-same/trust-check"),
            "rehearse": lambda: tc.post(f"{P}/stations/wt-same/rehearse"),
            "movein": lambda: tc.post(
                f"{P}/stations/wt-same/movein/apply",
                json={"confirm_phrase": "MOVE IN wt-same"}),
        }
        # donor/trust/rehearse/movein reach their locks only with a client.
        tc_live = _mk_app(get_client=lambda: SimpleNamespace(
            agents=SimpleNamespace(list=lambda name=None, limit=None: [])))
        live_calls = {
            "donor": lambda: tc_live.post(
                f"{P}/stations/wt-same/donor/provision",
                json={"confirm_phrase": "DONOR wt-same"}),
            "trust": lambda: tc_live.post(
                f"{P}/stations/wt-same/trust-check"),
            "rehearse": lambda: tc_live.post(
                f"{P}/stations/wt-same/rehearse"),
            "movein": lambda: tc_live.post(
                f"{P}/stations/wt-same/movein/apply",
                json={"confirm_phrase": "MOVE IN wt-same"}),
        }
        for step in ("emit", "donor", "trust", "rehearse", "movein"):
            lock = transporter_router._emit_lock(f"{step}:wt-same")
            assert lock.acquire(blocking=False)
            r = (calls if step == "emit" else live_calls)[step]()
            lock.release()
            body = (r.json().get("detail")
                    if r.headers.get("content-type", "").startswith(
                        "application/json") else r.text)
            good = r.status_code == 409 and body == SAME_STEP_409[step]
            ok_bodies = ok_bodies and good
            if not good:
                details.append(f"{step}:{r.status_code}:{body!r}")
        _record("S02+S04 same-step 409 bodies byte-identical under a raw "
                "per-step lock hold (the FIXW2 harness shape), all five",
                ok_bodies, "; ".join(details) or "all exact")

        # S05 — the registry clears when the step body raises.
        try:
            with transporter_router._station_step("wt-cross", "emit"):
                raise RuntimeError("boom")
        except RuntimeError:
            pass
        relock = transporter_router._emit_lock("emit:wt-cross")
        reacquired = relock.acquire(blocking=False)
        if reacquired:
            relock.release()
        _record("S05 registry + lock clear after an exception in the body",
                tc.get(f"{P}/stations/wt-cross").json()["busy_step"] is None
                and reacquired, f"reacquired={reacquired}")

        # S06 — cross-being independence.
        guard_b = transporter_router._station_step("wt-cross", "movein")
        guard_b.__enter__()
        _make_station(tc, env.stations_root, "wt-other",
                      inter=inter, donor_src=donor_src)
        r_other = tc.post(f"{P}/stations/wt-other/emit/apply",
                          json={"confirm_phrase": "EMIT wt-other"})
        guard_b.__exit__(None, None, None)
        _record("S06 being A mid-move-in never blocks being B's emit",
                r_other.status_code == 200
                and r_other.json().get("ok") is True,
                f"status={r_other.status_code}")

        # ── S07–S11 — HR-010: station-INPUT mutations enter the SAME
        # registry. A parse rewrites intermediate/intermediate.json (the very
        # file a running emit re-reads and hands its backend subprocess);
        # blocks/pins feed the next emit/parse. Each must refuse while a step
        # runs — and the box steps must refuse while a parse runs — with the
        # honest 409, never a silent last-writer-wins.
        _make_station(tc, env.stations_root, "wt-inputs",
                      inter=inter, donor_src=donor_src)
        (env.stations_root / "wt-inputs" / "source"
         / "export.json").write_text(
            json.dumps([{"chat": {"title": "x", "history": {
                "currentId": "m0", "messages": {}}}}]), encoding="utf-8")
        parse_req = {"source_file": "export.json", "provider": "openwebui"}
        run_calls: list = []
        saved_run = transporter_router._run

        def _no_run(argv):
            run_calls.append(list(argv))
            return (1, "no subprocess may run in this test")

        transporter_router._run = _no_run
        try:
            # S07 + S08 — hold 'emit' (the guard the route runs under).
            guard_e = transporter_router._station_step("wt-inputs", "emit")
            guard_e.__enter__()
            r_parse = tc.post(f"{P}/stations/wt-inputs/parse", json=parse_req)
            r_blk = tc.put(f"{P}/stations/wt-inputs/blocks/persona",
                           json={"text": "draft while busy"})
            r_pin = tc.put(f"{P}/stations/wt-inputs/handle-map",
                           json={"owui_id": "m1",
                                 "handle": "ollama/qwen3:32b"})
            r_pind = tc.delete(f"{P}/stations/wt-inputs/handle-map/m1")
            guard_e.__exit__(None, None, None)
            _record("S07 cross-step: parse 409s naming the mid-flight emit, "
                    "BEFORE any argv/subprocess",
                    r_parse.status_code == 409
                    and "an emit is already running" in r_parse.text
                    and "one transporter step at a time" in r_parse.text
                    and run_calls == [],
                    f"status={r_parse.status_code} runs={len(run_calls)}")
            persona = tc.get(f"{P}/stations/wt-inputs/blocks").json()[
                "blocks"]["persona"]["text"]
            hmap = tc.get(f"{P}/stations/wt-inputs/handle-map").json()[
                "handle_map"]
            _record("S08 blocks PUT + handle-map PUT/DELETE each 409 "
                    "mid-emit; nothing lands on disk",
                    all(r.status_code == 409
                        and "an emit is already running" in r.text
                        for r in (r_blk, r_pin, r_pind))
                    and persona != "draft while busy" and hmap == {},
                    f"statuses={[r.status_code for r in (r_blk, r_pin, r_pind)]} "
                    f"persona_written={persona == 'draft while busy'} "
                    f"pins={hmap}")

            # S09 — parse refuses mid-move-in (the crossing-step direction).
            guard_m = transporter_router._station_step("wt-inputs", "movein")
            guard_m.__enter__()
            r_p2 = tc.post(f"{P}/stations/wt-inputs/parse", json=parse_req)
            guard_m.__exit__(None, None, None)
            _record("S09 cross-step: parse 409s naming the mid-flight "
                    "move-in, no subprocess",
                    r_p2.status_code == 409
                    and "a move-in is already running" in r_p2.text
                    and run_calls == [],
                    f"status={r_p2.status_code} runs={len(run_calls)}")

            # S10 — inverse: a running parse refuses the box steps and shows
            # as busy_step truth.
            guard_p = transporter_router._station_step("wt-inputs", "parse")
            guard_p.__enter__()
            r_emit = tc.post(f"{P}/stations/wt-inputs/emit/apply",
                             json={"confirm_phrase": "EMIT wt-inputs"})
            busy = tc.get(f"{P}/stations/wt-inputs").json().get("busy_step")
            guard_p.__exit__(None, None, None)
            _record("S10 inverse: emit/apply 409s naming the running parse; "
                    "busy_step reads 'parse'",
                    r_emit.status_code == 409
                    and "a parse is already running" in r_emit.text
                    and busy == "parse",
                    f"status={r_emit.status_code} busy={busy!r}")

            # S11 — a double-fired parse meets the new byte-pinned same-step
            # literal (raw per-step lock hold — the FIXW2 L-block shape).
            lock = transporter_router._emit_lock("parse:wt-inputs")
            assert lock.acquire(blocking=False)
            r_pp = tc.post(f"{P}/stations/wt-inputs/parse", json=parse_req)
            lock.release()
            body = (r_pp.json().get("detail")
                    if r_pp.headers.get("content-type", "").startswith(
                        "application/json") else r_pp.text)
            _record("S11 same-step parse double-fire → the new byte-pinned "
                    "409 literal, no subprocess",
                    r_pp.status_code == 409 and body == PARSE_SAME_STEP_409
                    and run_calls == [],
                    f"status={r_pp.status_code} body={body!r}")

            # S11 re-assert — the five pre-Wave-T same-step bodies stay
            # byte-identical after the additive HR-010 literals.
            ok5, det5 = True, []
            for step in ("emit", "donor", "trust", "rehearse", "movein"):
                lk = transporter_router._emit_lock(f"{step}:wt-same")
                assert lk.acquire(blocking=False)
                r5 = (calls if step == "emit" else live_calls)[step]()
                lk.release()
                b5 = (r5.json().get("detail")
                      if r5.headers.get("content-type", "").startswith(
                          "application/json") else r5.text)
                good = r5.status_code == 409 and b5 == SAME_STEP_409[step]
                ok5 = ok5 and good
                if not good:
                    det5.append(f"{step}:{r5.status_code}:{b5!r}")
            _record("S11 the five pre-existing same-step 409 bodies stay "
                    "byte-identical (S02 re-assert)",
                    ok5, "; ".join(det5) or "all exact")
        finally:
            transporter_router._run = saved_run


# ── U-block — BUG-53 (source upload collision honesty) ──────────────────────
def run_u_block(tmp: Path) -> None:
    import base64
    with _Patched(tmp) as env:
        tc = _mk_app()
        P = "/api/transporter"
        _make_station(tc, env.stations_root, "wt-upload")
        payload_a = json.dumps([{"chat": {"title": "a", "history": {
            "currentId": "m0", "messages": {}}}}]).encode()
        payload_b = json.dumps([{"chat": {"title": "b — different", "history": {
            "currentId": "m0", "messages": {}}}}]).encode()

        r1 = tc.post(f"{P}/stations/wt-upload/source", json={
            "filename": "export.json",
            "content_b64": base64.b64encode(payload_a).decode()})
        j1 = r1.json()
        _record("U01 first upload OK with ok/filename/bytes/sha256",
                r1.status_code == 200 and j1.get("ok") is True
                and j1.get("filename") == "export.json"
                and j1.get("bytes") == len(payload_a)
                and isinstance(j1.get("sha256"), str)
                and "already_present" not in j1,
                f"status={r1.status_code}")

        r2 = tc.post(f"{P}/stations/wt-upload/source", json={
            "filename": "export.json",
            "content_b64": base64.b64encode(payload_a).decode()})
        j2 = r2.json()
        _record("U02 same-bytes re-upload → 200 + already_present:true, "
                "same sha",
                r2.status_code == 200 and j2.get("ok") is True
                and j2.get("already_present") is True
                and j2.get("sha256") == j1.get("sha256"),
                f"status={r2.status_code} keys={sorted(j2)}")

        r3 = tc.post(f"{P}/stations/wt-upload/source", json={
            "filename": "export.json",
            "content_b64": base64.b64encode(payload_b).decode()})
        on_disk = (env.stations_root / "wt-upload" / "source"
                   / "export.json").read_bytes()
        _record("U03 different-bytes collision → 409 plain words; the "
                "original export byte-untouched",
                r3.status_code == 409
                and "preserved as received" in r3.text
                and on_disk == payload_a,
                f"status={r3.status_code} untouched={on_disk == payload_a}")


# ── O-block — BUG-52 (import-orphan best-effort cleanup) ────────────────────
class FakeBoxClient:
    """A client whose import_file 'succeeds' but returns NO parseable id —
    the BUG-52 path. Records name-lookups and deletions."""

    def __init__(self, orphan_names: dict[str, str] | None = None,
                 being_names: set[str] | None = None):
        self.listed: list[str] = []
        self.deleted: list[str] = []
        self._orphans = orphan_names or {}      # name -> orphan agent id
        self._beings = being_names or set()
        self.agents = SimpleNamespace(
            import_file=lambda file=None, append_copy_suffix=None, name=None, timeout=None:
                SimpleNamespace(agent_ids=[]),
            list=self._list,
            delete=lambda agent_id=None: self.deleted.append(agent_id),
            blocks=SimpleNamespace(list=lambda agent_id=None: []),
        )
        self.blocks = SimpleNamespace(delete=lambda bid: None)

    def _list(self, name=None, limit=None):
        self.listed.append(name)
        if name in self._orphans:
            return [SimpleNamespace(id=self._orphans[name], name=name)]
        if name in self._beings:
            return [SimpleNamespace(id="live-being", name=name)]
        return []


def run_o_block(tmp: Path) -> None:
    inter = w2.build_intermediate()
    af_src = w2.emit(tmp, inter, w2.build_donor(), tag="o")
    # A probe-named donor .af — the REAL flow's shape (the donor provision
    # names its probe hearth-probe-donor-<being> and the emitted warm-start
    # keeps the donor's agent name).
    probe_named = tmp / "warmstart-probe-named.af"
    doc = json.loads(af_src.read_text(encoding="utf-8"))
    doc["agents"][0]["name"] = "hearth-probe-donor-wt-orph"
    probe_named.write_text(json.dumps(doc), encoding="utf-8")

    with _Patched(tmp) as env:
        holder: dict = {"client": None}
        tc = _mk_app(get_client=lambda: holder["client"])
        P = "/api/transporter"

        # O01 — rehearse's explicit import name is swept.
        _make_station(tc, env.stations_root, "wt-orph1", af_src=af_src,
                      inter=inter)
        cl = FakeBoxClient(orphan_names={
            "hearth-probe-movein-wt-orph1": "orphan-a"})
        holder["client"] = cl
        r = tc.post(f"{P}/stations/wt-orph1/rehearse")
        _record("O01 rehearse no-id import → 422 + probe-named orphan swept",
                r.status_code == 422
                and "no agent id" in r.text
                and "hearth-probe-movein-wt-orph1" in cl.listed
                and cl.deleted == ["orphan-a"],
                f"status={r.status_code} deleted={cl.deleted}")

        # O02 — trust-check sweeps the copy-suffix candidates when the .af
        # agent name is probe-shaped.
        _make_station(tc, env.stations_root, "wt-orph2", inter=inter)
        shutil.copyfile(probe_named, env.stations_root / "wt-orph2" / "out"
                        / "wt-orph2-warmstart.af")
        cl = FakeBoxClient(orphan_names={
            "hearth-probe-donor-wt-orph_copy": "orphan-b"})
        holder["client"] = cl
        r = tc.post(f"{P}/stations/wt-orph2/trust-check")
        _record("O02 trust-check no-id import → 422 + copy-suffix candidates "
                "swept (probe-shaped)",
                r.status_code == 422
                and "hearth-probe-donor-wt-orph_copy" in cl.listed
                and cl.deleted == ["orphan-b"],
                f"status={r.status_code} listed={cl.listed} "
                f"deleted={cl.deleted}")

        # O03 — move-in with a NON-probe-shaped .af agent name ('donor'):
        # log-only, NEVER deleted (§2.13 probe-naming floor holds in cleanup).
        _make_station(tc, env.stations_root, "wt-orph3", af_src=af_src,
                      inter=inter)
        cl = FakeBoxClient(orphan_names={"donor_copy": "not-yours"})
        holder["client"] = cl
        r = tc.post(f"{P}/stations/wt-orph3/movein/apply",
                    json={"confirm_phrase": "MOVE IN wt-orph3"})
        _record("O03 move-in no-id import → 502 (a copy may remain, do not "
                "import again); non-probe-shaped candidate NEVER deleted "
                "(log-only)",
                r.status_code == 502 and cl.deleted == []
                and "may already exist" in r.text.lower()
                and "do not import" in r.text.lower()
                and "donor_copy" not in cl.listed,
                f"status={r.status_code} deleted={cl.deleted}")

        # O04 — control: a normal import (id present) never sweeps by name.
        _make_station(tc, env.stations_root, "wt-orph4", af_src=af_src,
                      inter=inter)
        mock = w2.MockLive(env.stations_root / "wt-orph4" / "out"
                           / "wt-orph4-warmstart.af")
        listed: list[str] = []
        mock.agents.import_file = (
            lambda file=None, append_copy_suffix=None, name=None, timeout=None:
            SimpleNamespace(agent_ids=["good-aid"]))
        mock.agents.list = lambda name=None, limit=None: (
            listed.append(name) or [])
        mock.agents.delete = lambda agent_id=None: None
        holder["client"] = mock
        sys.path.insert(0, str(REPO / "scripts"))
        import check_af_import as cai
        saved_smoke, saved_verify = (cai.streaming_smoke_turn,
                                     cai.verify_deletion)
        try:
            cai.streaming_smoke_turn = lambda client, aid: (True, "ok")
            cai.verify_deletion = lambda client, aid: True
            r = tc.post(f"{P}/stations/wt-orph4/rehearse")
        finally:
            cai.streaming_smoke_turn, cai.verify_deletion = (saved_smoke,
                                                             saved_verify)
        _record("O04 control: id-carrying import never sweeps by name",
                r.status_code == 200 and r.json()["verdict"] == "pass"
                and listed == [],
                f"status={r.status_code} listed={listed}")


# ── A-block — BUG-51 (atomic emit finalize; engine byte-identical) ──────────
def run_a_block(tmp: Path) -> None:
    inter = w2.build_intermediate()
    donor_src = tmp / "donor-a.af"
    donor_src.write_text(json.dumps(w2.build_donor()), encoding="utf-8")

    with _Patched(tmp) as env:
        tc = _mk_app()
        P = "/api/transporter"

        # A01 — happy emit (archival remainder so the history package also
        # lands): both artifacts complete, no *.emitting residue, report sha
        # matches the final file.
        _make_station(tc, env.stations_root, "wt-atomic",
                      inter=inter, donor_src=donor_src)
        r = tc.post(f"{P}/stations/wt-atomic/emit/apply",
                    json={"confirm_phrase": "EMIT wt-atomic",
                          "remainder": "archival"})
        j = r.json()
        out_dir = env.stations_root / "wt-atomic" / "out"
        residue = [p.name for p in out_dir.iterdir()
                   if ".emitting" in p.name]
        final_af = out_dir / "wt-atomic-warmstart.af"
        from transporter_common import sha256_file as shafile
        _record("A01 happy emit: both artifacts complete, no .emitting "
                "residue, report sha == final file",
                r.status_code == 200 and j.get("ok") is True
                and final_af.is_file()
                and (out_dir / "history_package.md").is_file()
                and j.get("history_package") is not None
                and residue == []
                and j["out_sha256"] == shafile(str(final_af)),
                f"status={r.status_code} residue={residue}")

        # A02 — a backend that writes a PARTIAL .af then dies must leave NO
        # truncated warm-start under the final name (pre-fix: 422 but the
        # half-written file sat at the final name and status read it
        # warmstart_present=True).
        _make_station(tc, env.stations_root, "wt-truncated",
                      inter=inter, donor_src=donor_src)
        fake = tmp / "fake_backend_dies.py"
        fake.write_text(
            "import sys\n"
            "argv = sys.argv[1:]\n"
            "out = argv[argv.index('-o') + 1]\n"
            "open(out, 'w').write('{\"agents\": [ TRUNCATED')\n"
            "sys.exit(1)\n", encoding="utf-8")
        saved_backend = transporter_router.BACKEND
        try:
            transporter_router.BACKEND = fake
            r = tc.post(f"{P}/stations/wt-truncated/emit/apply",
                        json={"confirm_phrase": "EMIT wt-truncated"})
        finally:
            transporter_router.BACKEND = saved_backend
        st = tc.get(f"{P}/stations/wt-truncated").json()
        out_dir2 = env.stations_root / "wt-truncated" / "out"
        residue2 = [p.name for p in out_dir2.iterdir()]
        _record("A02 mid-write backend death: 422, NO truncated .af under "
                "the final name, warmstart_present stays false, no residue",
                r.status_code == 422
                and not (out_dir2 / "wt-truncated-warmstart.af").exists()
                and st["warmstart_present"] is False
                and residue2 == [],
                f"status={r.status_code} out/={residue2} "
                f"present={st['warmstart_present']}")


# ── T-block — trust-check durable report + verified-sha resume truth ────────
def run_t_block(tmp: Path) -> None:
    from transporter_common import sha256_file as shafile
    inter = w2.build_intermediate()
    af_src = w2.emit(tmp, inter, w2.build_donor(), tag="t")

    sys.path.insert(0, str(REPO / "scripts"))
    import check_af_import as cai

    with _Patched(tmp) as env:
        holder: dict = {"client": None}
        tc = _mk_app(get_client=lambda: holder["client"])
        P = "/api/transporter"

        _make_station(tc, env.stations_root, "wt-report", af_src=af_src,
                      inter=inter)
        af_path = (env.stations_root / "wt-report" / "out"
                   / "wt-report-warmstart.af")
        af_sha = shafile(str(af_path))

        deleted: list[str] = []
        holder["client"] = SimpleNamespace(agents=SimpleNamespace(
            import_file=lambda file=None, append_copy_suffix=None, timeout=None:
                SimpleNamespace(agent_ids=["tc-live-aid"]),
            delete=lambda agent_id=None: deleted.append(agent_id)))
        saved = (cai.list_memory_blocks, cai.list_attached_tools,
                 cai.message_type_breakdown, cai.streaming_smoke_turn,
                 cai.verify_deletion)
        try:
            cai.list_memory_blocks = lambda c, a: [("persona", 10)] * 4
            cai.list_attached_tools = lambda c, a: ["t1", "t2"]
            cai.message_type_breakdown = lambda c, a: (35, {})
            cai.streaming_smoke_turn = lambda c, a: (True, "ok")
            cai.verify_deletion = lambda c, a: True
            r = tc.post(f"{P}/stations/wt-report/trust-check")
        finally:
            (cai.list_memory_blocks, cai.list_attached_tools,
             cai.message_type_breakdown, cai.streaming_smoke_turn,
             cai.verify_deletion) = saved
        j = r.json()
        rep_dir = env.stations_root / "wt-report" / "reports"
        trust_reports = sorted(rep_dir.glob("trust-*.json"))
        rep_doc = (json.loads(trust_reports[-1].read_text(encoding="utf-8"))
                   if trust_reports else {})
        listed = tc.get(f"{P}/stations/wt-report/reports").json()["reports"]
        _record("T01 trust-check writes a durable trust-<ts>.json + response "
                "carries report_file + warmstart_sha256",
                r.status_code == 200 and j["verdict"] == "pass"
                and str(j.get("report_file", "")).startswith("trust-")
                and len(trust_reports) == 1
                and j.get("warmstart_sha256") == af_sha
                and rep_doc.get("warmstart_sha256") == af_sha
                and any(x["name"].startswith("trust-") for x in listed),
                f"status={r.status_code} report={j.get('report_file')}")

        # T02 — rehearse response + report carry the same sha truth.
        mock = w2.MockLive(af_path)
        mock.agents.import_file = (
            lambda file=None, append_copy_suffix=None, name=None, timeout=None:
            SimpleNamespace(agent_ids=["reh-aid"]))
        mock.agents.delete = lambda agent_id=None: None
        holder["client"] = mock
        saved2 = (cai.streaming_smoke_turn, cai.verify_deletion)
        try:
            cai.streaming_smoke_turn = lambda c, a: (True, "ok")
            cai.verify_deletion = lambda c, a: True
            r2 = tc.post(f"{P}/stations/wt-report/rehearse")
        finally:
            cai.streaming_smoke_turn, cai.verify_deletion = saved2
        j2 = r2.json()
        reh_reports = sorted(rep_dir.glob("rehearse-*.json"))
        rep2 = (json.loads(reh_reports[-1].read_text(encoding="utf-8"))
                if reh_reports else {})
        _record("T02 rehearse response + report carry warmstart_sha256",
                r2.status_code == 200 and j2["verdict"] == "pass"
                and j2.get("warmstart_sha256") == af_sha
                and rep2.get("warmstart_sha256") == af_sha,
                f"status={r2.status_code}")

        # T03 — leakage floor on the new durable report.
        blob = json.dumps(rep_doc) + json.dumps(rep2)
        _record("T03 trust/rehearse reports carry no corpus text, no live ids",
                w2.SECRET_TURN not in blob and "tc-live-aid" not in blob
                and "reh-aid" not in blob and "live-" not in blob,
                "clean")

        # T04 — a FAILED smoke: the stored table tells ONE story and says WHY.
        #       Red pre-fix: table["all_pass"] stayed True beside
        #       wake_turn:"fail" (it was computed before the fold-in) and the
        #       smoke reason was discarded entirely, so a Steward could not
        #       tell a transient flake from a real defect (seen live
        #       2026-07-19: a wake_turn flake stopped the one-card flow; the
        #       immediate re-rehearse passed in 1.3s).
        holder["client"] = mock
        saved3 = (cai.streaming_smoke_turn, cai.verify_deletion)
        try:
            cai.streaming_smoke_turn = lambda c, a: (
                False, "stream error: ReadTimeout: HTTPSConnectionPool("
                       "host='letta') agent reh-aid unsafe-detail-tail")
            cai.verify_deletion = lambda c, a: True
            r3 = tc.post(f"{P}/stations/wt-report/rehearse")
        finally:
            cai.streaming_smoke_turn, cai.verify_deletion = saved3
        j3 = r3.json()
        reh3 = sorted(rep_dir.glob("rehearse-*.json"))
        rep3 = (json.loads(reh3[-1].read_text(encoding="utf-8"))
                if reh3 else {})
        reason = str(rep3.get("wake_turn_reason", ""))
        _record("T04 failed smoke: stored all_pass matches the verdict and a "
                "sanitized wake_turn_reason + ref token land in the report",
                r3.status_code == 200 and j3.get("verdict") == "fail"
                and j3.get("verify", {}).get("checks", {}).get("wake_turn") == "fail"
                and j3.get("verify", {}).get("all_pass") is False
                and rep3.get("verify", {}).get("all_pass") is False
                and reason == "stream error: ReadTimeout"
                and "reh-aid" not in json.dumps(rep3)
                and "unsafe-detail-tail" not in json.dumps(rep3)
                and len(str(rep3.get("wake_turn_ref", ""))) == 8,
                f"verdict={j3.get('verdict')} "
                f"all_pass={j3.get('verify', {}).get('all_pass')} "
                f"reason={reason[:50]!r} ref={rep3.get('wake_turn_ref')}")

        # T05 — the authored (non-exception) smoke reasons pass through whole:
        #       they are content-free by construction in check_af_import.
        #       2026-10-09: a normal reply without the marker gets ONE more
        #       attempt, so this stub (which answers it every time) is asked
        #       twice and the report says so.
        holder["client"] = mock
        saved4 = (cai.streaming_smoke_turn, cai.verify_deletion)
        asked4: list = []
        try:
            cai.streaming_smoke_turn = lambda c, a, *p: (
                asked4.append(p) or (False,
                                     "marker absent from assistant_message"))
            cai.verify_deletion = lambda c, a: True
            r4 = tc.post(f"{P}/stations/wt-report/rehearse")
        finally:
            cai.streaming_smoke_turn, cai.verify_deletion = saved4
        reh4 = sorted(rep_dir.glob("rehearse-*.json"))
        rep4 = (json.loads(reh4[-1].read_text(encoding="utf-8"))
                if reh4 else {})
        _record("T05 authored smoke reason passes through verbatim; asked "
                "twice, and the report says wake_turn_attempts 2",
                r4.status_code == 200
                and rep4.get("wake_turn_reason")
                    == "marker absent from assistant_message"
                and len(asked4) == 2
                and rep4.get("wake_turn_attempts") == 2,
                f"status={r4.status_code} "
                f"reason={rep4.get('wake_turn_reason')!r} "
                f"asked={len(asked4)} "
                f"attempts={rep4.get('wake_turn_attempts')!r}")

        # T06/T07 — OCT-04 (review round 2): the rehearsal's failed wake turn
        # used to log streaming_smoke_turn's FULL reason ("stream error:
        # <Type>: <text>") with only the throwaway id stripped. Codex's
        # reproduction: the REAL streaming_smoke_turn, the client's
        # messages.create raising a REAL installed APIStatusError whose body
        # carries a private passage and a credential.
        import httpx
        import letta_client
        import error_surface
        t_secret = "sk-synthetic-review-only"
        t_passage = "SYNTHETIC-PRIVATE-PASSAGE"

        def _raise_status(**_kw):
            req = httpx.Request("POST",
                                "http://letta.invalid/v1/agents/reh-aid/messages")
            body = {"detail": f"{t_passage} {t_secret}"}
            raise letta_client.APIStatusError(
                f"Error code: 500 - {body}",
                response=httpx.Response(500, request=req, json=body),
                body=body)

        def _rehearse_logged(raw: bool):
            recs: list[str] = []

            class _Cap(logging.Handler):
                def emit(self, record):
                    recs.append(record.getMessage())

            deleted: list = []
            cap = _Cap()
            tl = logging.getLogger("hearth.transporter")
            saved_lvl, saved_prop = tl.level, tl.propagate
            tl.addHandler(cap)
            tl.setLevel(logging.DEBUG)
            tl.propagate = False
            prev_raw = error_surface.raw_diagnostics_enabled()
            error_surface.set_raw_diagnostics(raw)
            saved_vd = cai.verify_deletion
            mock.agents.messages.create = _raise_status
            mock.agents.delete = lambda agent_id=None: deleted.append(agent_id)
            holder["client"] = mock
            try:
                cai.verify_deletion = lambda c, a: True
                resp = tc.post(f"{P}/stations/wt-report/rehearse")
            finally:
                cai.verify_deletion = saved_vd
                error_surface.set_raw_diagnostics(prev_raw)
                tl.removeHandler(cap)
                tl.setLevel(saved_lvl)
                tl.propagate = saved_prop
            reps = sorted(rep_dir.glob("rehearse-*.json"))
            rep = (reps[-1].read_text(encoding="utf-8") if reps else "")
            return resp, rep, recs, deleted

        r6, rep6, recs6, del6 = _rehearse_logged(raw=False)
        j6 = r6.json()
        ref6 = str(j6.get("wake_turn_ref", ""))
        _record("T06 a failed rehearsal wake turn (a real SDK error): verdict "
                "fail, cleanup ran, a content-free reason + ref; nothing "
                "private in the response, the report or the default log",
                r6.status_code == 200 and j6.get("verdict") == "fail"
                and j6.get("wake_turn_reason") == "stream error: APIStatusError"
                and len(ref6) == 8 and del6 == ["reh-aid"]
                and j6.get("torn_down_0_0") is True
                and t_passage not in r6.text and t_secret not in r6.text
                and t_passage not in rep6 and t_secret not in rep6
                and any(ref6 in x for x in recs6)
                and not any(t_passage in x or t_secret in x for x in recs6),
                f"verdict={j6.get('verdict')} reason={j6.get('wake_turn_reason')!r} "
                f"deleted={del6} "
                f"log_leak={any(t_passage in x for x in recs6)}")
        r7, rep7, recs7, _ = _rehearse_logged(raw=True)
        j7 = r7.json()
        ref7 = str(j7.get("wake_turn_ref", ""))
        _record("T07 flag on: the full reason reaches the log under the same "
                "ref; the response and report are exactly as clean",
                len(ref7) == 8
                and any(ref7 in x and t_passage in x for x in recs7)
                and t_passage not in r7.text and t_passage not in rep7,
                f"ref={ref7}")

        # T08–T17 — the wake turn takes ONE more attempt when the first reply
        # is a normal one that merely lacks the marker (2026-10-09). The REAL
        # check_af_import functions run here; only agents.messages.create is
        # scripted, one outcome per attempt: a list of stream events, or an
        # exception to raise.
        reply_text = "SYNTHETIC-SMOKE-REPLY-never-returned-0a17"

        def _ev(kind, **kw):
            return SimpleNamespace(message_type=kind, **kw)

        def _reply(text, *tail):
            """A streamed reply: its text, then `tail` (default: a normal
            end — stop reason end_turn, then the usage line)."""
            return ([_ev("assistant_message", id="m1", content=text)]
                    + (list(tail) if tail
                       else [_ev("stop_reason", stop_reason="end_turn"),
                             _ev("usage_statistics")]))

        class _Scripted:
            def __init__(self, *outcomes):
                self.outcomes = list(outcomes)
                self.prompts: list = []

            def __call__(self, agent_id=None, messages=None, streaming=None,
                         stream_tokens=None):
                self.prompts.append(messages[0]["content"])
                out = self.outcomes.pop(0)
                if isinstance(out, BaseException):
                    raise out

                class _Stream:
                    def __enter__(self_inner):
                        return iter(out)

                    def __exit__(self_inner, *a):
                        return False
                return _Stream()

        def _wake(*outcomes):
            """(result, script) of the real wake turn over scripted attempts;
            result None when check_af_import has no wake_turn (pre-fix)."""
            sc = _Scripted(*outcomes)
            cl = SimpleNamespace(agents=SimpleNamespace(
                messages=SimpleNamespace(create=sc)))
            fn = getattr(cai, "wake_turn", None)
            return (fn(cl, "reh-aid") if fn else None), sc

        retry_prompt = getattr(cai, "SMOKE_RETRY_PROMPT", None)
        res8, sc8 = _wake(_reply("Good morning."), _reply("IMPORT_OK"))
        _record("T08 a normal reply without the marker, then one with it: "
                "pass, 2 attempts, the second prompt the firmer one",
                res8 == (True, "marker present in assistant_message", 2)
                and sc8.prompts == [cai.SMOKE_PROMPT, retry_prompt]
                and retry_prompt != cai.SMOKE_PROMPT
                and cai.SMOKE_MARKER in str(retry_prompt),
                f"result={res8!r} prompts={len(sc8.prompts)}")

        res9, sc9 = _wake(_reply(reply_text), _reply(reply_text + " again"),
                          _reply("IMPORT_OK"))
        _record("T09 two normal replies without the marker: fail, the "
                "authored reason, 2 attempts — never a third",
                res9 == (False, "marker absent from assistant_message", 2)
                and len(sc9.prompts) == 2 and len(sc9.outcomes) == 1,
                f"result={res9!r} prompts={len(sc9.prompts)}")

        res10, sc10 = _wake(RuntimeError("boom " + reply_text),
                            _reply("IMPORT_OK"))
        _record("T10 a stream error: fail after ONE attempt (never retried)",
                res10 is not None and res10[0] is False and res10[2] == 1
                and str(res10[1]).startswith("stream error: RuntimeError")
                and len(sc10.prompts) == 1,
                f"result={(res10 or ())[:1]!r} attempts="
                f"{(res10 or (0, 0, None))[2]!r} prompts={len(sc10.prompts)}")

        res11, sc11 = _wake([_ev("stop_reason", stop_reason="end_turn")],
                            _reply("IMPORT_OK"))
        _record("T11 no assistant message at all: fail after ONE attempt",
                res11 == (False, "no assistant_message events received", 1)
                and len(sc11.prompts) == 1,
                f"result={res11!r} prompts={len(sc11.prompts)}")

        abnormal = {
            "an error event": _reply(
                "Partly said.", _ev("error_message", message=reply_text),
                _ev("stop_reason", stop_reason="error")),
            "a stop reason other than end_turn": _reply(
                "Partly said.", _ev("stop_reason", stop_reason="max_steps")),
            "no stop reason": _reply("Partly said.", _ev("usage_statistics")),
        }
        bad12 = []
        reasons12 = []
        for label, events in abnormal.items():
            res, sc = _wake(events, _reply("IMPORT_OK"))
            reasons12.append((res or (None, None))[1])
            if not (res is not None and res[0] is False and res[2] == 1
                    and len(sc.prompts) == 1
                    and res[1] != "marker absent from assistant_message"
                    and "did not end normally" in str(res[1])
                    and reply_text not in str(res[1])):
                bad12.append((label, res))
        _record("T12 a reply without the marker whose run did not end "
                "normally: fail after ONE attempt, the reason says how it "
                "ended",
                not bad12 and len(set(reasons12)) == 3,
                f"bad={bad12!r} reasons={reasons12!r}")

        def _route(path, client, *outcomes, patch_structural=False):
            """POST a box step with the real smoke functions over scripted
            attempts. Returns (response, newest report text, log lines,
            deleted ids, script)."""
            sc = _Scripted(*outcomes)
            client.agents.messages.create = sc
            deleted: list = []
            client.agents.delete = lambda agent_id=None: deleted.append(agent_id)
            recs: list = []

            class _Cap(logging.Handler):
                def emit(self, record):
                    recs.append(record.getMessage())

            cap = _Cap()
            tl = logging.getLogger("hearth.transporter")
            saved_lvl, saved_prop = tl.level, tl.propagate
            tl.addHandler(cap)
            tl.setLevel(logging.DEBUG)
            tl.propagate = False
            prev_raw = error_surface.raw_diagnostics_enabled()
            error_surface.set_raw_diagnostics(True)   # the loudest log setting
            saved_fns = (cai.verify_deletion, cai.list_memory_blocks,
                         cai.list_attached_tools, cai.message_type_breakdown)
            holder["client"] = client
            try:
                cai.verify_deletion = lambda c, a: True
                if patch_structural:
                    cai.list_memory_blocks = lambda c, a: [("persona", 10)] * 4
                    cai.list_attached_tools = lambda c, a: ["t1", "t2"]
                    cai.message_type_breakdown = lambda c, a: (35, {})
                resp = tc.post(f"{P}/stations/wt-report/{path}")
            finally:
                (cai.verify_deletion, cai.list_memory_blocks,
                 cai.list_attached_tools, cai.message_type_breakdown) = saved_fns
                error_surface.set_raw_diagnostics(prev_raw)
                tl.removeHandler(cap)
                tl.setLevel(saved_lvl)
                tl.propagate = saved_prop
            prefix = "rehearse" if path == "rehearse" else "trust"
            reps = sorted(rep_dir.glob(f"{prefix}-*.json"))
            return (resp, (reps[-1].read_text(encoding="utf-8") if reps else ""),
                    recs, deleted, sc)

        def _doc(text):
            try:
                return json.loads(text)
            except ValueError:
                return {}

        leaks: list = []

        def _leak_check(label, resp, rep, recs):
            if (reply_text in resp.text or reply_text in rep
                    or any(reply_text in x for x in recs)):
                leaks.append(label)

        r13, rep13, recs13, del13, sc13 = _route(
            "rehearse", mock, _reply(reply_text), _reply("IMPORT_OK"))
        j13, d13 = _doc(r13.text), _doc(rep13)
        _leak_check("T13", r13, rep13, recs13)
        _record("T13 rehearse: absent-then-present is verdict pass with "
                "wake_turn_attempts 2 in the answer and the report",
                r13.status_code == 200 and j13.get("verdict") == "pass"
                and j13.get("verify", {}).get("checks", {}).get("wake_turn")
                    == "pass"
                and j13.get("verify", {}).get("all_pass") is True
                and j13.get("wake_turn_attempts") == 2
                and d13.get("wake_turn_attempts") == 2
                and "wake_turn_reason" not in j13
                and j13.get("torn_down_0_0") is True and del13 == ["reh-aid"]
                and len(sc13.prompts) == 2,
                f"status={r13.status_code} verdict={j13.get('verdict')} "
                f"attempts={j13.get('wake_turn_attempts')!r} "
                f"report_attempts={d13.get('wake_turn_attempts')!r} "
                f"prompts={len(sc13.prompts)}")

        r14, rep14, recs14, del14, sc14 = _route(
            "rehearse", mock, _reply(reply_text), _reply(reply_text + " again"),
            _reply("IMPORT_OK"))
        j14, d14 = _doc(r14.text), _doc(rep14)
        _leak_check("T14", r14, rep14, recs14)
        _record("T14 rehearse: absent twice is verdict fail, the reason and "
                "attempts 2 in the answer and the report, torn down",
                r14.status_code == 200 and j14.get("verdict") == "fail"
                and j14.get("verify", {}).get("checks", {}).get("wake_turn")
                    == "fail"
                and j14.get("wake_turn_reason")
                    == "marker absent from assistant_message"
                and j14.get("wake_turn_attempts") == 2
                and d14.get("wake_turn_attempts") == 2
                and d14.get("wake_turn_reason")
                    == "marker absent from assistant_message"
                and len(str(j14.get("wake_turn_ref", ""))) == 8
                and j14.get("torn_down_0_0") is True and del14 == ["reh-aid"]
                and len(sc14.prompts) == 2,
                f"status={r14.status_code} verdict={j14.get('verdict')} "
                f"reason={j14.get('wake_turn_reason')!r} "
                f"attempts={j14.get('wake_turn_attempts')!r} "
                f"prompts={len(sc14.prompts)}")

        r15, rep15, recs15, del15, sc15 = _route(
            "rehearse", mock, RuntimeError("boom " + reply_text),
            _reply("IMPORT_OK"))
        j15, d15 = _doc(r15.text), _doc(rep15)
        _record("T15 rehearse: a stream error is verdict fail after ONE "
                "attempt",
                r15.status_code == 200 and j15.get("verdict") == "fail"
                and j15.get("wake_turn_reason") == "stream error: RuntimeError"
                and j15.get("wake_turn_attempts") == 1
                and d15.get("wake_turn_attempts") == 1
                and len(sc15.prompts) == 1 and del15 == ["reh-aid"]
                and reply_text not in r15.text and reply_text not in rep15,
                f"status={r15.status_code} verdict={j15.get('verdict')} "
                f"reason={j15.get('wake_turn_reason')!r} "
                f"attempts={j15.get('wake_turn_attempts')!r} "
                f"prompts={len(sc15.prompts)}")

        def _trust_client():
            return SimpleNamespace(agents=SimpleNamespace(
                import_file=lambda file=None, append_copy_suffix=None, timeout=None:
                    SimpleNamespace(agent_ids=["tc-live-aid"]),
                messages=SimpleNamespace()))

        r16a, rep16a, recs16a, del16a, sc16a = _route(
            "trust-check", _trust_client(), _reply(reply_text),
            _reply("IMPORT_OK"), patch_structural=True)
        j16a, d16a = _doc(r16a.text), _doc(rep16a)
        _leak_check("T16a", r16a, rep16a, recs16a)
        r16b, rep16b, recs16b, del16b, sc16b = _route(
            "trust-check", _trust_client(), _reply(reply_text),
            _reply(reply_text), _reply("IMPORT_OK"), patch_structural=True)
        j16b, d16b = _doc(r16b.text), _doc(rep16b)
        _leak_check("T16b", r16b, rep16b, recs16b)
        r16c, rep16c, recs16c, del16c, sc16c = _route(
            "trust-check", _trust_client(), RuntimeError("boom"),
            _reply("IMPORT_OK"), patch_structural=True)
        j16c = _doc(r16c.text)
        _record("T16 trust-check, the same rule: absent-then-present pass "
                "with smoke_attempts 2 (answer + report); absent twice fail "
                "with 2; a stream error fail with 1",
                r16a.status_code == 200 and j16a.get("verdict") == "pass"
                and j16a.get("smoke_ok") is True
                and j16a.get("smoke_attempts") == 2
                and d16a.get("smoke_attempts") == 2
                and del16a == ["tc-live-aid"] and len(sc16a.prompts) == 2
                and j16b.get("verdict") == "fail"
                and j16b.get("smoke_ok") is False
                and j16b.get("smoke_attempts") == 2
                and d16b.get("smoke_attempts") == 2
                and len(sc16b.prompts) == 2
                and j16c.get("verdict") == "fail"
                and j16c.get("smoke_attempts") == 1
                and len(sc16c.prompts) == 1,
                f"a: status={r16a.status_code} verdict={j16a.get('verdict')} "
                f"attempts={j16a.get('smoke_attempts')!r} | b: "
                f"verdict={j16b.get('verdict')} "
                f"attempts={j16b.get('smoke_attempts')!r} | c: "
                f"verdict={j16c.get('verdict')} "
                f"attempts={j16c.get('smoke_attempts')!r}")

        # A shape-valid unknown upstream stop must never become public text.
        unknown_stop = "synthetic_private_words"
        r18, rep18, recs18, del18, sc18 = _route(
            "rehearse", mock, _reply(reply_text,
                _ev("stop_reason", stop_reason=unknown_stop)))
        res18, _ = _wake(_reply(reply_text,
            _ev("stop_reason", stop_reason=unknown_stop)))
        _record("T18 unknown stop is absent from returned reason, HTTP body, report and log",
                res18 == (False, "the run did not end normally (stop reason unknown)", 1)
                and r18.status_code == 200 and len(sc18.prompts) == 1
                and _doc(rep18).get("wake_turn_reason") == res18[1]
                and all(unknown_stop not in text for text in
                        [str(res18), r18.text, rep18, *recs18]),
                f"attempts={len(sc18.prompts)} public_reason={_doc(rep18).get('wake_turn_reason')!r}")

        _record("T17 the reply text never reaches an answer, a report or the "
                "log (rehearse and trust-check, pass and fail, the log at "
                "its loudest setting)",
                not leaks and r13.status_code == 200
                and r14.status_code == 200 and r16a.status_code == 200
                and r16b.status_code == 200,
                f"leaks={leaks}")


# ── P-block — verify pagination (Wave-2 observation (1)) ────────────────────
def build_long_intermediate(n_turns: int) -> dict:
    from datetime import datetime as _dt
    base = _dt.fromisoformat("2026-04-01T08:00:00+00:00")
    turns = []
    for i in range(n_turns):
        role = "user" if i % 2 == 0 else "assistant"
        ts = _dt.fromtimestamp(base.timestamp() + 60 * i,
                               tz=base.tzinfo).isoformat()
        turns.append({"role": role, "text": f"long turn {i}", "ts": ts,
                      "source_conv": "long-conv",
                      "source_model": ("ollama/qwen3:32b"
                                       if role == "assistant" else None)})
    return {
        "being": "probe-long",
        "source": {"provider": "openwebui", "export": "synthetic-long",
                   "extracted_at": "2026-07-12T00:00:00+00:00"},
        "memory_blocks": {"persona": "p", "human": "", "self_state": "",
                          "threads": ""},
        "turns": turns,
        "window_policy": {"recent_in_context": 10,
                          "remainder": "present-not-in-context"},
    }


class MockPaged(w2.MockLive):
    """MockLive whose messages.list honors limit + after (id-cursor pages),
    counting the pages actually requested."""

    def __init__(self, af_path: Path):
        super().__init__(af_path)
        self.pages = 0
        self.agents = SimpleNamespace(
            messages=SimpleNamespace(list=self._plist),
            retrieve=self._retrieve,
            blocks=SimpleNamespace(list=lambda agent_id=None: list(self._blocks)))

    def _plist(self, agent_id: str, limit: int = 500, after=None, order=None):
        self.pages += 1
        # LIVE_A_PROOF.md §A / live/diag_page.py; full evidence path in fixture.
        from letta_message_paging import message_page
        return message_page(self._msgs, limit=limit, after=after, order=order)


class MockEndless:
    """Always returns full unique pages — the sanity-ceiling probe."""

    def __init__(self):
        self.n = 0
        self.agents = SimpleNamespace(
            messages=SimpleNamespace(list=self._plist),
            retrieve=lambda agent_id=None: SimpleNamespace(message_ids=[]))

    def _plist(self, agent_id: str, limit: int = 500, after=None, order=None):
        from datetime import datetime as _dt
        out = []
        for _ in range(limit):
            out.append(SimpleNamespace(
                id=f"endless-{self.n}", message_type="user_message",
                date=_dt.fromisoformat("2026-04-01T08:00:00+00:00")))
            self.n += 1
        return out


def run_p_block(tmp: Path) -> None:
    inter = build_long_intermediate(600)
    af = w2.emit(tmp, inter, w2.build_donor(), tag="p")

    mock = MockPaged(af)
    try:
        table = transporter_router._verify_import(mock, "aid", af)
        outcome = f"all_pass={table['all_pass']}"
        ok = table["all_pass"]
    except HTTPException as e:
        outcome, ok = f"HTTP {e.status_code}", False
    _record("P01 a 601-message history verifies pass (every page read)",
            ok, outcome)
    _record("P02 more than one page was actually requested",
            mock.pages >= 2, f"pages={mock.pages}")

    try:
        transporter_router._verify_import(MockEndless(), "aid", af)
        outcome = "no-raise"
    except HTTPException as e:
        outcome = f"HTTP {e.status_code}"
    except Exception as e:
        outcome = type(e).__name__
    _record("P03 an absurd history refuses 422 (never mis-verifies)",
            outcome == "HTTP 422", f"outcome={outcome}")

    # B5 — the trust-check message count reads every page, not just the first.
    import check_af_import as cai
    mock2 = MockPaged(af)
    total, _counts = cai.message_type_breakdown(mock2, "aid")
    _record("P04 message_type_breakdown counts every page (not just the first)",
            total == len(mock2._msgs), f"total={total} expected={len(mock2._msgs)}")
    _record("P05 message_type_breakdown requested more than one page",
            mock2.pages >= 2, f"pages={mock2.pages}")


# ── Y-block — BUG-50 (export_af_snapshot YAML reading) ──────────────────────
def run_y_block(tmp: Path) -> None:
    sys.path.insert(0, str(REPO / "scripts"))
    import export_af_snapshot as eas

    beings = tmp / "beings"
    beings.mkdir(parents=True, exist_ok=True)
    saved_root = eas.BEINGS_ROOT
    try:
        eas.BEINGS_ROOT = beings

        # Y01 — a manifest whose NESTED mapping carries status/agent_id lines
        # (the runtime.model-era shape, extended): the top-level values must
        # win. The old flat parser took the LAST occurrence at ANY depth.
        (beings / "wt-nested.yaml").write_text(
            "schema_version: 1\n"
            "purpose_profile: prepared_home\n"
            "agent_id: agent-top\n"
            "status: active\n"
            "runtime:\n"
            "  model: ollama/mistral-small:24b\n"
            "  status: archived\n"
            "  agent_id: agent-nested-wrong\n",
            encoding="utf-8")
        f = eas.read_being_yaml("wt-nested")
        _record("Y01 nested status/agent_id can no longer shadow top-level",
                f.get("status") == "active"
                and f.get("agent_id") == "agent-top",
                f"status={f.get('status')!r} agent_id={f.get('agent_id')!r}")

        # Y02 — a flat manifest reads exactly as before (quotes stripped).
        (beings / "wt-flat.yaml").write_text(
            "agent_id: \"agent-flat\"\n"
            "status: 'active'\n"
            "purpose_profile: prepared_home\n",
            encoding="utf-8")
        f2 = eas.read_being_yaml("wt-flat")
        _record("Y02 flat manifests read as before",
                f2.get("agent_id") == "agent-flat"
                and f2.get("status") == "active"
                and f2.get("purpose_profile") == "prepared_home",
                f"fields={sorted(f2)}")
    finally:
        eas.BEINGS_ROOT = saved_root


# ── Z-block — throwaway deletes cascade the copy's blocks (live-leg find) ───
class BlockTrackingClient(w2.MockLive):
    """MockLive plus block listing/deletion tracking — the §19 cascade probe.
    Letta's agent-delete does not cascade core blocks; the routes' throwaway
    deletes must sweep them (4 orphan rows/run measured on the live leg)."""

    def __init__(self, af_path: Path, fail_update: bool = False):
        super().__init__(af_path)
        self.block_deletes: list[str] = []
        self.agent_deletes: list[str] = []
        self._fail_update = fail_update
        self.agents = SimpleNamespace(
            messages=SimpleNamespace(list=self._list),
            retrieve=self._retrieve,
            import_file=lambda file=None, append_copy_suffix=None, name=None, timeout=None:
                SimpleNamespace(agent_ids=["copy-aid"]),
            update=self._update,
            list=lambda name=None, limit=None: [],
            delete=lambda agent_id=None: self.agent_deletes.append(agent_id),
            # the file's four blocks, as blk-0..3 (labels and text for the
            # verify table's blocks row; the ids are what the sweep deletes)
            blocks=SimpleNamespace(
                list=lambda agent_id=None: w2.af_live_blocks(af_path)),
        )
        self.blocks = SimpleNamespace(
            delete=lambda bid: self.block_deletes.append(bid))

    def _update(self, agent_id=None, name=None):
        if self._fail_update:
            raise RuntimeError("forced rename failure")


def run_z_block(tmp: Path) -> None:
    inter = w2.build_intermediate()
    af_src = w2.emit(tmp, inter, w2.build_donor(), tag="z")
    sys.path.insert(0, str(REPO / "scripts"))
    import check_af_import as cai

    # B6 — the "zero residue" wording points at residue_report.py as the
    # authoritative zero-proof; verify_deletion is scoped to agent-absence only.
    vd_doc = cai.verify_deletion.__doc__ or ""
    _record("B6 verify_deletion docstring is scoped to agent-absence + names "
            "residue_report",
            "residue_report" in vd_doc and "only" in vd_doc.lower(),
            f"doc={vd_doc[:80]!r}")
    _record("B6 TRUST_CONTRACT names residue_report.py as the zero-proof",
            "residue_report" in transporter_router.TRUST_CONTRACT["does"],
            f"does={transporter_router.TRUST_CONTRACT['does'][:90]!r}")

    with _Patched(tmp) as env:
        holder: dict = {"client": None}
        tc = _mk_app(get_client=lambda: holder["client"])
        P = "/api/transporter"
        _make_station(tc, env.stations_root, "wt-cascade", af_src=af_src,
                      inter=inter)

        saved = (cai.list_memory_blocks, cai.list_attached_tools,
                 cai.message_type_breakdown, cai.streaming_smoke_turn,
                 cai.verify_deletion)
        try:
            cai.list_memory_blocks = lambda c, a: [("persona", 10)] * 4
            cai.list_attached_tools = lambda c, a: ["t1"]
            cai.message_type_breakdown = lambda c, a: (35, {})
            cai.streaming_smoke_turn = lambda c, a: (True, "ok")
            cai.verify_deletion = lambda c, a: True

            cl = BlockTrackingClient(env.stations_root / "wt-cascade" / "out"
                                     / "wt-cascade-warmstart.af")
            holder["client"] = cl
            r = tc.post(f"{P}/stations/wt-cascade/trust-check")
            _record("Z01 trust-check sweeps the copy's 4 blocks after the "
                    "agent delete",
                    r.status_code == 200 and len(cl.agent_deletes) == 1
                    and len(cl.block_deletes) == 4,
                    f"agent_deletes={len(cl.agent_deletes)} "
                    f"block_deletes={len(cl.block_deletes)}")

            cl = BlockTrackingClient(env.stations_root / "wt-cascade" / "out"
                                     / "wt-cascade-warmstart.af")
            holder["client"] = cl
            r = tc.post(f"{P}/stations/wt-cascade/rehearse")
            _record("Z02 rehearse sweeps the copy's 4 blocks",
                    r.status_code == 200 and len(cl.block_deletes) == 4,
                    f"block_deletes={len(cl.block_deletes)}")

            # Finding 9 — a block delete that fails must not read as zero
            # residue. Agent absence is a separate fact.
            cl = BlockTrackingClient(env.stations_root / "wt-cascade" / "out"
                                     / "wt-cascade-warmstart.af")
            cl.blocks.delete = lambda bid: (_ for _ in ()).throw(
                RuntimeError("synthetic block delete"))
            holder["client"] = cl
            r = tc.post(f"{P}/stations/wt-cascade/rehearse")
            j = r.json()
            _record("Z05 a failed block delete is not torn down to nothing; "
                    "agent absence is a separate fact, and leftover blocks "
                    "do not fail the rehearsal",
                    r.status_code == 200 and j.get("torn_down_0_0") is False
                    and j.get("agent_absent") is True
                    and j.get("verdict") == "pass",
                    f"status={r.status_code} torn={j.get('torn_down_0_0')!r} "
                    f"agent_absent={j.get('agent_absent')!r} "
                    f"verdict={j.get('verdict')}")

            # Z03 — a FAILED move-in's rollback sweeps the import's blocks.
            _make_station(tc, env.stations_root, "wt-rollb", af_src=af_src,
                          inter=inter)
            cl = BlockTrackingClient(env.stations_root / "wt-rollb" / "out"
                                     / "wt-rollb-warmstart.af",
                                     fail_update=True)
            holder["client"] = cl
            r = tc.post(f"{P}/stations/wt-rollb/movein/apply",
                        json={"confirm_phrase": "MOVE IN wt-rollb"})
            _record("Z03 move-in rollback sweeps the imported copy's blocks",
                    r.status_code == 500 and len(cl.agent_deletes) == 1
                    and len(cl.block_deletes) == 4,
                    f"status={r.status_code} "
                    f"block_deletes={len(cl.block_deletes)}")

            # Z04 — control: a SUCCESSFUL move-in never deletes anything.
            _make_station(tc, env.stations_root, "wt-keep", af_src=af_src,
                          inter=inter)
            cl = BlockTrackingClient(env.stations_root / "wt-keep" / "out"
                                     / "wt-keep-warmstart.af")
            cl.renamed = None
            cl.agents.retrieve = lambda agent_id=None: SimpleNamespace(
                name="wt-keep", system=cl.system,   # the .af's own system line
                message_ids=list(cl.message_ids))
            cl.agents.tools = SimpleNamespace(
                list=lambda agent_id=None, limit=None: [
                    SimpleNamespace(name=f"tool-{i}") for i in range(5)])
            holder["client"] = cl
            import tool_manager
            import provisioner
            saved_e = tool_manager.ensure_standard
            saved_a = provisioner._attach_custom_group
            saved_r = transporter_router._run_script
            try:
                tool_manager.ensure_standard = (
                    lambda c, a, n, i, *, created_tool_ids=None: {
                        "status": "ok",
                        "results": [dict(x) for x in GOOD_ROWS_Z]})
                provisioner._attach_custom_group = lambda *a, **k: None

                def fake_run(argv, *, with_stderr=False, pass_fds=()):
                    s = " ".join(str(a) for a in argv)
                    if "apply_capabilities" in s:
                        return (0, "")
                    if "export_af_snapshot" in s:
                        fresh = tmp / "fresh-z.af"
                        fresh.write_text("{}", encoding="utf-8")
                        return (0, f"output: {fresh}\n", "")
                    if "snapshot_create" in s:
                        return (0, "snapshot_id: snap-z\ndirectory: d\n"
                                   "verification: ok\n", "")
                    raise AssertionError(s)
                transporter_router._run_script = fake_run
                r = tc.post(f"{P}/stations/wt-keep/movein/apply",
                            json={"confirm_phrase": "MOVE IN wt-keep"})
            finally:
                tool_manager.ensure_standard = saved_e
                provisioner._attach_custom_group = saved_a
                transporter_router._run_script = saved_r
            j = r.json()
            _record("Z04 control: a successful move-in deletes NOTHING",
                    r.status_code == 200 and j["verdict"] == "pass"
                    and cl.agent_deletes == [] and cl.block_deletes == [],
                    f"verdict={j.get('verdict')} "
                    f"deletes={len(cl.block_deletes)}")
        finally:
            (cai.list_memory_blocks, cai.list_attached_tools,
             cai.message_type_breakdown, cai.streaming_smoke_turn,
             cai.verify_deletion) = saved


GOOD_ROWS_Z = [
    {"key": "journal", "status": "attached"},
    {"key": "chamber", "status": "already_attached"},
    {"key": "lattice", "status": "deferred"},
    {"key": "stop_session", "status": "attached"},
    {"key": "request_hands", "status": "attached"},
]


def run_e_block(root: Path) -> None:
    """OBS-e: backend_af writes -o / the history package ATOMICALLY on the CLI
    hand-run path (temp + fsync + os.replace), matching the router's BUG-51
    finalize — a crash mid-write can't leave a truncated .af under the name."""
    import os as _os
    from unittest import mock as _mock
    import backend_af

    real_fsync = _os.fsync
    calls: list = []

    def _rec(fd):
        calls.append(fd)
        return real_fsync(fd)

    target = root / "sub" / "warm.af"
    target.parent.mkdir(parents=True, exist_ok=True)
    with _mock.patch.object(_os, "fsync", _rec):
        backend_af._atomic_write_text(str(target), '{"ok":true}\n')
    _record("E1 backend_af._atomic_write_text fsyncs before the rename",
            len(calls) >= 1, f"fsync_calls={len(calls)}")
    _record("E1 backend_af._atomic_write_text lands the exact content",
            target.read_text(encoding="utf-8") == '{"ok":true}\n')
    leftovers = [p.name for p in (root / "sub").iterdir() if p.name != "warm.af"]
    _record("E1 no stray temp left behind on success", not leftovers,
            f"leftovers={leftovers}")

    src = (TRANSPORTER / "backend_af.py").read_text(encoding="utf-8")
    _record("E2 backend_af emit + history-package use the atomic writer",
            "_atomic_write_text(args.out" in src
            and "_atomic_write_text(args.history_package" in src
            and 'open(args.out, "w"' not in src,
            "the -o / package writes must be atomic")


def run_w_block(tmp: Path) -> None:
    """HR-010 rider — transporter_common.write_json (the parse subprocess's
    intermediate writer) must land atomically: a station reader (emit,
    /turns) that opens intermediate.json mid-parse sees the OLD document or
    the NEW one, never a truncated file (a raw JSONDecodeError 500)."""
    from transporter_common import sha256_file as shafile
    from transporter_common import write_json

    target = tmp / "intermediate" / "intermediate.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text('{"old": true}', encoding="utf-8")
    digest = write_json(str(target), {"turns": ["a", "b"]})
    _record("W1 write_json lands exact content + returns the final file's "
            "sha",
            digest == shafile(str(target))
            and json.loads(target.read_text(encoding="utf-8"))
            == {"turns": ["a", "b"]}, "")
    leftovers = [p.name for p in target.parent.iterdir()
                 if p.name != "intermediate.json"]
    _record("W1 no temp residue next to the intermediate", not leftovers,
            f"leftovers={leftovers}")

    src = (TRANSPORTER / "transporter_common.py").read_text(encoding="utf-8")
    _record("W2 write_json is temp+replace in source (never a plain "
            "open(path, 'w') on the final name)",
            "os.replace" in src
            and 'open(path, "w"' not in src,
            "the intermediate write must be atomic")


# ── C-block — chats listing: a failed run leaves no transient report (B4) ───
def run_c_block(tmp: Path) -> None:
    with _Patched(tmp) as env:
        tc = _mk_app()
        P = "/api/transporter"
        st = _make_station(tc, env.stations_root, "wt-chats")
        (st / "source" / "export.json").write_text("[]", encoding="utf-8")
        reports = st / "reports"
        saved_run = transporter_router._run

        # C01 — the CLI wrote a report then exited nonzero: 422, and the
        # transient chats-*.json must NOT leak (pre-fix the 422 raised before
        # the unlink).
        def _run_fail(argv):
            rj = argv[argv.index("--report-json") + 1]
            Path(rj).write_text('{"chats": []}', encoding="utf-8")
            return (1, "boom")

        transporter_router._run = _run_fail
        try:
            r = tc.post(f"{P}/stations/wt-chats/chats",
                        json={"source_file": "export.json",
                              "provider": "openwebui"})
            leaked = sorted(p.name for p in reports.glob("chats-*.json"))
            _record("C01 chats rc!=0 → 422 AND no leaked chats-*.json report",
                    r.status_code == 422 and leaked == [],
                    f"status={r.status_code} leaked={leaked}")
        finally:
            transporter_router._run = saved_run

        # C02 — the CLI wrote a MALFORMED report then exited 0: json.loads
        # raises, and the transient report must still be swept (pre-fix that
        # raise also skipped the unlink).
        def _run_badjson(argv):
            rj = argv[argv.index("--report-json") + 1]
            Path(rj).write_text("{not valid json", encoding="utf-8")
            return (0, "")

        transporter_router._run = _run_badjson
        try:
            r = tc.post(f"{P}/stations/wt-chats/chats",
                        json={"source_file": "export.json",
                              "provider": "openwebui"})
            leaked = sorted(p.name for p in reports.glob("chats-*.json"))
            _record("C02 chats malformed report (json.loads raises) → no leak",
                    leaked == [], f"status={r.status_code} leaked={leaked}")
        finally:
            transporter_router._run = saved_run

        # C03 (D5) — two listings inside the same second must not share one
        # report name (the first to finish deleted the other's file → 500).
        # The clock is frozen so both requests see the same second; the
        # second request runs INSIDE the first one's CLI call, as two
        # threadpool requests would overlap.
        names: list = []
        inner: dict = {}

        def _run_overlap(argv):
            rj = Path(argv[argv.index("--report-json") + 1])
            names.append(rj.name)
            if len(names) == 1:
                inner["r"] = tc.post(f"{P}/stations/wt-chats/chats",
                                     json={"source_file": "export.json",
                                           "provider": "openwebui"})
            rj.write_text('{"chats": [], "n": %d}' % len(names), encoding="utf-8")
            return (0, "")

        transporter_router._run = _run_overlap
        saved_stamp = transporter_router._stamp
        transporter_router._stamp = lambda: "20261011T120000Z"
        try:
            try:
                r = tc.post(f"{P}/stations/wt-chats/chats",
                            json={"source_file": "export.json",
                                  "provider": "openwebui"})
                outer = r.status_code
            except Exception as e:  # noqa: BLE001 — pre-fix: FileNotFoundError
                outer = type(e).__name__
            leaked = sorted(p.name for p in reports.glob("chats-*.json"))
            _record("C03 two chat listings in the same second: different report "
                    "names, both answer 200, nothing left behind",
                    len(names) == 2 and names[0] != names[1] and outer == 200
                    and getattr(inner.get("r"), "status_code", None) == 200
                    and leaked == [],
                    f"names={names} outer={outer} "
                    f"inner={getattr(inner.get('r'), 'status_code', None)} leaked={leaked}")
        finally:
            transporter_router._run = saved_run
            transporter_router._stamp = saved_stamp


# ── D-block — MOVE-IN-PATH-11: the donor 422 must carry the reason ─────────
def run_d_block(tmp: Path) -> None:
    """The donor step is the first card step that needs a live local model.
    When provision_probe refuses, ProvisionResult.error holds the reason
    (manage_router returns it to its callers); the transporter's 422 used to
    throw it away, leaving the Steward a bare 'donor provision refused
    (status partial)' four steps into move-in day. Reason in, ids out."""
    sys.path.insert(0, str(REPO / "scripts"))
    import provisioner

    # A Letta-identifier-shaped sentinel riding inside the reason text: the
    # provisioner's error is f"{type(exc).__name__}: {exc}" and a provider
    # exception tail can carry ids. It must never reach the wire (AGENTS §2.1).
    LEAK = "agent-0badf00d-1111-2222-3333-444455556666"
    REASON = ("RuntimeError: model handle ollama/mistral-small:24b is not "
              f"served by the Ollama provider (probe {LEAK})")

    with _Patched(tmp) as env:
        tc = _mk_app(get_client=lambda: object())
        P = "/api/transporter"

        def _refuse(err):
            def _fake(client, cfg):
                return provisioner.ProvisionResult(
                    status="partial", name=cfg["name"], kind="probe",
                    error=err)
            return _fake

        saved = provisioner.provision_probe
        try:
            _make_station(tc, env.stations_root, "wt-donorwhy")
            provisioner.provision_probe = _refuse(REASON)
            r = tc.post(f"{P}/stations/wt-donorwhy/donor/provision",
                        json={"confirm_phrase": "DONOR wt-donorwhy"})
            detail = (r.json() or {}).get("detail", "")

            _record("D01 donor refusal 422 carries the provisioner's reason "
                    "(the missing-model cause reaches the card)",
                    r.status_code == 422
                    and "ollama/mistral-small:24b" in detail
                    and "not served by the Ollama provider" in detail,
                    f"status={r.status_code} detail={detail[:120]!r}")

            _record("D02 the reason is sanitized: no raw Letta id on the wire",
                    LEAK not in r.text and "0badf00d" not in r.text
                    and "<redacted>" in detail,
                    f"detail={detail[:160]!r}")

            _record("D03 the pre-existing status literal is preserved",
                    "donor provision refused (status partial)" in detail,
                    f"detail={detail[:120]!r}")

            # A refusal that reports no reason must not print 'None'.
            _make_station(tc, env.stations_root, "wt-donornoreason")
            provisioner.provision_probe = _refuse(None)
            r2 = tc.post(f"{P}/stations/wt-donornoreason/donor/provision",
                         json={"confirm_phrase": "DONOR wt-donornoreason"})
            d2 = (r2.json() or {}).get("detail", "")
            _record("D04 a reasonless refusal says so, never 'None'",
                    r2.status_code == 422 and "None" not in d2
                    and "no reason reported" in d2,
                    f"status={r2.status_code} detail={d2[:120]!r}")

            # ── D05-D08 (Codex P0 #1) — the reason is not just id-redacted:
            # a provider/SDK exception is a MULTI-LINE object whose tail can
            # carry an Authorization header, a provider key, a response body,
            # or submitted block text. ERR-A: first line only, secrets out,
            # capped, plus a ref token; the full text server-log-only.
            SECRET = "sk-live-9f8e7d6c5b4a392817060x"
            SECRET_REASON = (
                "AuthenticationError: provider rejected the model handle "
                "ollama/mistral-small:24b\n"
                "request headers: {'Authorization': 'Bearer " + SECRET + "'}\n"
                "body: api_key=" + SECRET + "&password=hunter2\n"
                "submitted block persona text: I am a being in the Hearth.")

            records: list[str] = []

            class _Capture(logging.Handler):
                def emit(self, record):
                    records.append(record.getMessage())

            handler = _Capture()
            tlog = logging.getLogger("hearth.transporter")
            tlog.addHandler(handler)
            saved_level, saved_prop = tlog.level, tlog.propagate
            tlog.setLevel(logging.WARNING)
            tlog.propagate = False
            try:
                _make_station(tc, env.stations_root, "wt-donorsecret")
                provisioner.provision_probe = _refuse(SECRET_REASON)
                r3 = tc.post(f"{P}/stations/wt-donorsecret/donor/provision",
                             json={"confirm_phrase": "DONOR wt-donorsecret"})
                d3 = (r3.json() or {}).get("detail", "")
            finally:
                tlog.removeHandler(handler)
                tlog.setLevel(saved_level)
                tlog.propagate = saved_prop

            _record("D05 no secret-shaped tail on the wire (Bearer / sk- / "
                    "api_key= / password=)",
                    SECRET not in r3.text and "Bearer" not in r3.text
                    and "api_key=" not in r3.text
                    and "password=" not in r3.text
                    and "hunter2" not in r3.text,
                    f"detail={d3[:200]!r}")

            _record("D06 nothing after the exception's first line reaches the "
                    "wire (no response body, no submitted block text)",
                    "block persona" not in r3.text
                    and "I am a being in the Hearth." not in r3.text
                    and "request headers" not in r3.text,
                    f"detail={d3[:200]!r}")

            _record("D07 the reason is still USEFUL: the class name and the "
                    "first line's cause survive",
                    r3.status_code == 422
                    and "AuthenticationError" in d3
                    and "ollama/mistral-small:24b" in d3,
                    f"status={r3.status_code} detail={d3[:200]!r}")

            # OCT-04 (review): the log carries the SAME ref for correlation but
            # not the reason's text — its tail can quote headers, keys or block
            # text. The full reason is logged only with the opt-in switch (D08b).
            m_ref = re.search(r"\[ref ([0-9a-f]{8})\]", d3)
            _record("D08 the 422 carries an 8-hex ref token and the SERVER LOG "
                    "carries that ref — but NOT the reason's text (OCT-04)",
                    bool(m_ref)
                    and any(m_ref.group(1) in msg for msg in records)
                    and not any(SECRET in msg or "hunter2" in msg
                                or "submitted block persona text" in msg
                                for msg in records),
                    f"ref={(m_ref.group(1) if m_ref else None)!r} "
                    f"log_records={len(records)} "
                    f"secret_logged={any(SECRET in msg for msg in records)}")

            # D08b — HEARTH_RAW_ERROR_DIAGNOSTICS on: the full reason reaches
            # the log under the same ref; the 422 is exactly as clean.
            import error_surface
            records.clear()
            tlog.addHandler(handler)
            tlog.setLevel(logging.WARNING)
            tlog.propagate = False
            prev_raw = error_surface.raw_diagnostics_enabled()
            error_surface.set_raw_diagnostics(True)
            try:
                _make_station(tc, env.stations_root, "wt-donorraw")
                provisioner.provision_probe = _refuse(SECRET_REASON)
                r3b = tc.post(f"{P}/stations/wt-donorraw/donor/provision",
                              json={"confirm_phrase": "DONOR wt-donorraw"})
                d3b = (r3b.json() or {}).get("detail", "")
            finally:
                error_surface.set_raw_diagnostics(prev_raw)
                tlog.removeHandler(handler)
                tlog.setLevel(saved_level)
                tlog.propagate = saved_prop
            m_ref_b = re.search(r"\[ref ([0-9a-f]{8})\]", d3b)
            _record("D08b flag on: the full reason is logged under the same ref, "
                    "and the 422 is exactly as clean",
                    bool(m_ref_b) and SECRET not in r3b.text
                    and any(m_ref_b.group(1) in msg and SECRET in msg
                            for msg in records),
                    f"ref={(m_ref_b.group(1) if m_ref_b else None)!r} "
                    f"log_records={len(records)}")

            # ── D09-D16 — the redaction has to hold on the FIRST line, which
            # is the only line that crosses. D05's fixture could not catch
            # this class: its token was `sk-`-prefixed, so the bare-key
            # alternative swept up whatever the header alternative left
            # behind. A JWT — what Letta and most OpenAI-compatible gateways
            # actually issue — has no such prefix, so an `Authorization:
            # Bearer <jwt>` on line one crossed the wire whole (review
            # 2026-09-06, both rounds).
            JWT = ("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJhZG1pbiJ9"
                   ".s3cr3tSignatureValue")
            HEADER_REASON = (
                "AuthenticationError: Authorization: Bearer " + JWT + "\n"
                "while calling the Ollama provider")
            _make_station(tc, env.stations_root, "wt-donorjwt")
            provisioner.provision_probe = _refuse(HEADER_REASON)
            r4 = tc.post(f"{P}/stations/wt-donorjwt/donor/provision",
                         json={"confirm_phrase": "DONOR wt-donorjwt"})
            d4 = (r4.json() or {}).get("detail", "")
            _record("D09 an Authorization: Bearer <JWT> on the exception's "
                    "FIRST line does not cross the wire (no sk- prefix to "
                    "fall back on)",
                    r4.status_code == 422
                    and JWT not in r4.text and "eyJhbGciOi" not in r4.text
                    and "Bearer" not in r4.text
                    and "AuthenticationError" in d4,
                    f"status={r4.status_code} detail={d4[:200]!r}")

            # The remaining shapes are checked against the redactor itself:
            # each is a first-line secret an earlier cut of the regex let
            # through, plus controls that the useful reason is not touched.
            _sr = transporter_router._safe_reason
            DSN = ("OperationalError: could not connect to "
                   "postgres://letta:hunter2sekret@127.0.0.1:5432/letta")
            leaks = [
                ("D10 an Authorization: Basic <base64> pair is redacted",
                 "HTTPError: Authorization: Basic dXNlcjpwYXNzd29yZA==",
                 ["dXNlcjpwYXNzd29yZA==", "Basic"]),
                ("D11 a key name with a word-char prefix is still a key name "
                 "(the Hearth's own LETTA_SERVER_PASSWORD=)",
                 "ValueError: bad config LETTA_SERVER_PASSWORD=hunter2sekret "
                 "in environment",
                 ["hunter2sekret"]),
                ("D12 a JSON-quoted credential value is redacted",
                 'AuthError: 401 {"api_key": "abc123XYZ789QQ"}',
                 ["abc123XYZ789QQ"]),
                ("D13 a Google-shaped provider key is redacted",
                 "PermissionError: rejected key "
                 "AIzaSyFAKE0KEY0FOR0REDACTION0TEST000000",
                 ["AIzaSyFAKE0KEY0FOR0REDACTION0TEST000000"]),
                # The ordinary repr of an SDK/httpx exception carrying its
                # request headers: the scheme word sits behind a QUOTE, so a
                # value tail that wants the scheme right after the colon
                # consumes only the quote-plus-scheme and resumes past the
                # token (second review round).
                ("D15a a single-quoted header dict {'Authorization': "
                 "'Bearer <jwt>'} is redacted",
                 "AuthenticationError: 401 {'Authorization': 'Bearer "
                 + JWT + "'}",
                 [JWT, "eyJhbGciOi", "Bearer"]),
                ("D15b a double-quoted header dict is redacted",
                 'AuthError: {"Authorization": "Bearer ' + JWT + '"}',
                 [JWT, "eyJhbGciOi", "Bearer"]),
                ("D15c a quoted Basic value under another key name is "
                 "redacted",
                 'AuthError: {"auth_token": "Basic dXNlcjpwdw=="}',
                 ["dXNlcjpwdw==", "Basic"]),
                # A credential embedded in a URL (DSN-style). No provision
                # path is known to raise one today; the shape is cheap to
                # close while the expression is open.
                ("D16 a user:password@ credential inside a URL is redacted",
                 DSN, ["hunter2sekret", "letta:hunter2sekret"]),
                # Third round (adversarial pass, 2026-09-06): a value tail
                # that stops at whitespace stops SHORT whenever an unlisted
                # scheme word, a bracket, a `:=` separator or a list repr
                # sits between the separator and the credential. The tail
                # now runs to the end of the line; these pin that.
                ("D17a an unlisted scheme word (Token) does not shield the "
                 "credential behind it",
                 "AuthenticationError: Authorization: Token "
                 "deadbeefcafe0123456789abcdef4242",
                 ["deadbeefcafe0123456789abcdef4242"]),
                ("D17b a list-valued header repr is redacted whole",
                 "AuthenticationError: {'authorization': ['Bearer', '"
                 + JWT + "']}",
                 [JWT, "eyJhbGciOi"]),
                ("D17c a `:=` separator is a separator",
                 "AuthenticationError: api_key := "
                 "deadbeefcafe0123456789abcdef4242",
                 ["deadbeefcafe0123456789abcdef4242"]),
            ]
            for label, raw, forbidden in leaks:
                got = _sr(raw)
                _record(label,
                        all(bad not in got for bad in forbidden)
                        and "<redacted>" in got,
                        f"out={got!r}")
            got16 = _sr(DSN)
            _record("D16b the URL's host and path stay readable around the "
                    "redacted credential",
                    "127.0.0.1:5432/letta" in got16 and "postgres://" in got16,
                    f"out={got16!r}")

            USEFUL = [
                "NotFoundError: model handle ollama/mistral-small:24b "
                "is not served by the Ollama provider",
                "ConnectionError: cannot reach http://127.0.0.1:11434/v1",
                "ValueError: block 'persona' exceeds its limit: 5000 > 4000",
                "RuntimeError: context_window 32768 exceeds max_tokens 4096",
            ]
            for i, useful in enumerate(USEFUL):
                _record(f"D14{'abcd'[i]} control: a useful refusal reason is "
                        "not touched by the widened redaction",
                        _sr(useful) == useful, f"out={_sr(useful)!r}")
        finally:
            provisioner.provision_probe = saved



# ── K-block — D6: a donor provisioned again never silently replaces the old ─
def run_k_block(tmp: Path) -> None:
    """The donor step used to overwrite donor/<being>-donor.af without a word,
    so an emit report's donor_sha256 could point at bytes the station no
    longer held. Now: same bytes -> left alone; different bytes -> the old
    file is kept beside the new one under a name that carries its hash and is
    not an .af (no donor listing takes it for the station's donor)."""
    sys.path.insert(0, str(REPO / "scripts"))
    import hashlib
    import os
    import provisioner

    exports = {"text": '{"agents": [{"system": "first"}]}'}

    class _Client:
        agents = SimpleNamespace(
            list=lambda name=None, limit=None: [SimpleNamespace(id="x", name=name)],
            export_file=lambda agent_id=None: exports["text"])

    def _ok(client, cfg):
        return provisioner.ProvisionResult(status="ok", name=cfg["name"],
                                           kind="probe")

    def sha(text: str) -> str:
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    with _Patched(tmp) as env:
        tc = _mk_app(get_client=lambda: _Client())
        P = "/api/transporter"
        st = _make_station(tc, env.stations_root, "wt-donorkeep")
        ddir = st / "donor"
        saved = (provisioner.provision_probe, transporter_router._run_script)
        provisioner.provision_probe = _ok
        transporter_router._run_script = lambda argv, **kw: (0, "")

        def provision():
            return tc.post(f"{P}/stations/wt-donorkeep/donor/provision",
                           json={"confirm_phrase": "DONOR wt-donorkeep"})

        def afs():
            return sorted(q.name for q in ddir.glob("*.af"))

        try:
            first = exports["text"]
            r1 = provision()
            j1 = r1.json()
            _record("K01 the first donor: written, nothing to keep",
                    r1.status_code == 200 and afs() == ["wt-donorkeep-donor.af"]
                    and j1.get("donor_sha256") == sha(first)
                    and j1.get("previous_donor_kept_as") is None
                    and sorted(q.name for q in ddir.iterdir())
                    == ["wt-donorkeep-donor.af"],
                    f"status={r1.status_code} files={sorted(q.name for q in ddir.iterdir())}")

            ino = (ddir / "wt-donorkeep-donor.af").stat().st_ino
            r2 = provision()
            j2 = r2.json()
            _record("K02 provisioned again with the same bytes: the file is left "
                    "as it was (not rewritten), nothing kept",
                    r2.status_code == 200 and j2.get("donor_sha256") == sha(first)
                    and j2.get("previous_donor_kept_as") is None
                    and (ddir / "wt-donorkeep-donor.af").stat().st_ino == ino
                    and len(list(ddir.iterdir())) == 1,
                    f"status={r2.status_code} files={sorted(q.name for q in ddir.iterdir())}")

            exports["text"] = '{"agents": [{"system": "second"}]}'
            r3 = provision()
            j3 = r3.json()
            kept_name = j3.get("previous_donor_kept_as") or ""
            kept = ddir / kept_name if kept_name else None
            _record("K03 provisioned again with different bytes: the new donor is "
                    "the station's donor, and the old one is kept beside it, "
                    "byte for byte, under a name carrying its hash",
                    r3.status_code == 200
                    and j3.get("donor_sha256") == sha(exports["text"])
                    and kept is not None and kept.is_file()
                    and kept.read_text(encoding="utf-8") == first
                    and sha(first)[:12] in kept_name,
                    f"status={r3.status_code} kept={kept_name!r}")
            status = tc.get(f"{P}/stations/wt-donorkeep").json()
            plan = tc.post(f"{P}/stations/wt-donorkeep/donor/provision/plan").json()
            _record("K04 the kept file is not taken for a donor: one .af in "
                    "donor/, the plan lists one, and the emit plan would pick it",
                    afs() == ["wt-donorkeep-donor.af"]
                    and plan.get("donor_already_present") == ["wt-donorkeep-donor.af"]
                    and status.get("donor_present") is True
                    and not kept_name.endswith(".af"),
                    f"afs={afs()} plan={plan.get('donor_already_present')}")

            # A third, different donor: both earlier ones stay.
            second = exports["text"]
            exports["text"] = '{"agents": [{"system": "third"}]}'
            r4 = provision()
            olds = sorted(q.read_text(encoding="utf-8")
                          for q in ddir.iterdir() if q.name.endswith(".old"))
            _record("K05 a third donor: both earlier donors are still kept",
                    r4.status_code == 200 and olds == sorted([first, second])
                    and afs() == ["wt-donorkeep-donor.af"],
                    f"status={r4.status_code} olds={len(olds)}")

            # The old donor cannot be kept -> nothing is written over it.
            exports["text"] = '{"agents": [{"system": "fourth"}]}'
            third_sha = sha('{"agents": [{"system": "third"}]}')
            saved_link, saved_ab = os.link, transporter_router._atomic_write_bytes

            def _no_link(*a, **k):
                raise OSError("links refused (test)")

            def _no_copy(path, data):
                if str(path).endswith(".old"):
                    raise OSError("copy refused (test)")
                return saved_ab(path, data)

            os.link = _no_link
            transporter_router._atomic_write_bytes = _no_copy
            try:
                try:
                    r5 = provision()
                    code5 = r5.status_code
                except OSError:
                    code5 = "raised"
            finally:
                os.link = saved_link
                transporter_router._atomic_write_bytes = saved_ab
            _record("K06 when the old donor cannot be kept, the step fails and "
                    "the old donor is still the station's donor (never lost)",
                    code5 in (500, "raised")
                    and transporter_router.sha256_file(
                        str(ddir / "wt-donorkeep-donor.af")) == third_sha,
                    f"code={code5}")
        finally:
            provisioner.provision_probe, transporter_router._run_script = saved



# ── N-block — O1-08: the graphics card when a resident is in the house ──────
def run_n_block(tmp: Path) -> None:
    """The donor step, the trust-check and the rehearsal each run a local
    model. With the Conductor's one-local-model rule injected they refuse
    before starting anything while another being is busy on a different local
    model; and the station status names the other beings living on a local
    model, so the card can say so first."""
    sys.path.insert(0, str(REPO / "scripts"))
    import provisioner
    import yaml

    inter = w2.build_intermediate()
    af_src = w2.emit(tmp, inter, w2.build_donor(), tag="n")
    asked: list = []
    answer = {"why": None, "boom": False}

    def gate(being, model):
        asked.append((being, model))
        if answer["boom"]:
            raise RuntimeError("gate cannot look (test)")
        return answer["why"]

    started = {"provision": 0, "import": 0}

    class _Client:
        agents = SimpleNamespace(
            list=lambda name=None, limit=None: [],
            import_file=lambda **kw: started.__setitem__(
                "import", started["import"] + 1) or SimpleNamespace(agent_ids=[]))

    def _provision(client, cfg):
        started["provision"] += 1
        return provisioner.ProvisionResult(status="partial", name=cfg["name"],
                                           kind="probe", error="stopped here (test)")

    WHY = ("resident-01's day is running on another local model "
           "(openai-proxy/some-body); only one local model runs at a time. "
           "Stop that day from the Orchestra, or wait for it to finish.")
    with _Patched(tmp) as env:
        tc = _mk_app(get_client=lambda: _Client(), local_model_gate=gate)
        P = "/api/transporter"
        _make_station(tc, env.stations_root, "wt-card", af_src=af_src, inter=inter)
        saved = provisioner.provision_probe
        provisioner.provision_probe = _provision
        calls = {
            "donor": lambda: tc.post(f"{P}/stations/wt-card/donor/provision",
                                     json={"confirm_phrase": "DONOR wt-card"}),
            "trust": lambda: tc.post(f"{P}/stations/wt-card/trust-check"),
            "rehearse": lambda: tc.post(f"{P}/stations/wt-card/rehearse"),
        }
        try:
            answer["why"] = WHY
            got = {k: f() for k, f in calls.items()}
            details = {k: str((r.json() or {}).get("detail", "")) for k, r in got.items()}
            _record("N01 another being busy on a different local model: the donor "
                    "step, the trust-check and the rehearsal each answer 409 "
                    "'the graphics card is in use', with the gate's own words "
                    "and 'Nothing was started'",
                    all(r.status_code == 409 for r in got.values())
                    and all(transporter_router.LOCAL_MODEL_BUSY in d
                            and "resident-01's day is running" in d
                            and "Nothing was started." in d for d in details.values()),
                    f"codes={ {k: r.status_code for k, r in got.items()} } "
                    f"donor={details['donor'][:140]!r}")
            _record("N02 ...and nothing was started: no donor provisioned, no "
                    "import made, no station step left held",
                    started == {"provision": 0, "import": 0}
                    and tc.get(f"{P}/stations/wt-card").json().get("busy_step") is None,
                    f"started={started}")
            _record("N03 the gate was asked for THIS being and a local model "
                    "(the donor's: the provisioner's own choice; the others': "
                    "the model the warm-start carries)",
                    len(asked) == 3 and all(b == "wt-card" for b, _ in asked)
                    and asked[0][1] == provisioner._chosen_model({})
                    and asked[1][1] == asked[2][1] == provisioner.DEFAULT_CHAT_MODEL,
                    f"asked={asked}")

            # No reason, and a gate that cannot look: the steps go on.
            for label, setup in (("says nothing", {"why": None, "boom": False}),
                                 ("raises", {"why": None, "boom": True})):
                answer.update(setup)
                before = dict(started)
                r_d, r_t = calls["donor"](), calls["trust"]()
                _record(f"N04 a gate that {label}: the steps are not refused "
                        "(the donor reaches the provisioner, the trust-check "
                        "its import)",
                        r_d.status_code == 422 and r_t.status_code != 409
                        and started["provision"] == before["provision"] + 1
                        and started["import"] == before["import"] + 1,
                        f"donor={r_d.status_code} trust={r_t.status_code} started={started}")
        finally:
            provisioner.provision_probe = saved

        # No gate injected (every other test, and a build without the server).
        tc_plain = _mk_app(get_client=lambda: _Client())
        provisioner.provision_probe = _provision
        try:
            n = started["provision"]
            r = tc_plain.post(f"{P}/stations/wt-card/donor/provision",
                              json={"confirm_phrase": "DONOR wt-card"})
        finally:
            provisioner.provision_probe = saved
        _record("N05 no gate injected: no check, as before",
                r.status_code == 422 and started["provision"] == n + 1,
                f"status={r.status_code}")

        # The status fact the card reads.
        def manifest(name, model=None):
            doc = {"schema_version": 1, "agent_id": "x", "status": "active"}
            if model:
                doc["runtime"] = {"model": model}
            (env.beings_root / f"{name}.yaml").write_text(
                yaml.safe_dump(doc), encoding="utf-8")

        st0 = tc.get(f"{P}/stations/wt-card/local-residents").json()
        manifest("resident-01", "openai-proxy/some-body")
        manifest("resident-02", "anthropic/claude-sonnet-4-6")
        manifest("resident-03", provisioner.DEFAULT_CHAT_MODEL)
        manifest("resident-04")
        manifest("wt-card", "ollama/another-local:1b")
        (env.beings_root / "broken.yaml").write_text(": : not yaml [", encoding="utf-8")
        st1 = tc.get(f"{P}/stations/wt-card/local-residents").json()
        polled = tc.get(f"{P}/stations/wt-card").json()
        _record("N06 the card's read names the OTHER beings living on a local "
                "model that is not the local default — not one on an API "
                "model, on the default itself, with no recorded model, this "
                "being, or an unreadable manifest; name and model only",
                st0.get("local_residents") == []
                and st1.get("local_residents")
                == [{"name": "resident-01", "model": "openai-proxy/some-body"}]
                and "local_residents" not in polled
                and tc.get(f"{P}/stations/no-such-station/local-residents").status_code == 404,
                f"empty={st0.get('local_residents')} got={st1.get('local_residents')}")


# ── G-block — MOVE-IN-PATH-06: history_package is THIS run's package ───────
def run_g_block(tmp: Path) -> None:
    """backend_af.py writes out/history_package.md only for a non-empty
    archival tier, and nothing clears out/. An archival emit followed by a
    default-tier re-emit left the earlier package in place and the emit
    report hashed it as THIS emit's package — a Steward stages a package
    built from a different window/tier. The report must say null instead;
    the existing file is left alone (unlinking it would discard a good
    archival package on any later default-tier re-emit)."""
    from transporter_common import sha256_file as shafile
    inter = w2.build_intermediate()
    donor_src = tmp / "donor-g.af"
    donor_src.write_text(json.dumps(w2.build_donor()), encoding="utf-8")

    with _Patched(tmp) as env:
        tc = _mk_app()
        P = "/api/transporter"
        _make_station(tc, env.stations_root, "wt-pkg",
                      inter=inter, donor_src=donor_src)
        out_dir = env.stations_root / "wt-pkg" / "out"
        pkg = out_dir / "history_package.md"

        r1 = tc.post(f"{P}/stations/wt-pkg/emit/apply",
                     json={"confirm_phrase": "EMIT wt-pkg",
                           "remainder": "archival"})
        j1 = r1.json()
        _record("G01 archival emit really writes a package and reports it",
                r1.status_code == 200 and pkg.is_file()
                and (j1.get("history_package") or {}).get("sha256")
                == shafile(str(pkg)),
                f"status={r1.status_code} pkg={j1.get('history_package')}")
        stale_sha = shafile(str(pkg))

        # Re-emit at the default tier: the backend writes NO package.
        r2 = tc.post(f"{P}/stations/wt-pkg/emit/apply",
                     json={"confirm_phrase": "EMIT wt-pkg",
                           "remainder": "present-not-in-context"})
        j2 = r2.json()
        _record("G02 a re-emit that produced no package reports "
                "history_package: null (pre-fix: the stale sha)",
                r2.status_code == 200 and j2.get("history_package") is None,
                f"status={r2.status_code} pkg={j2.get('history_package')}")

        _record("G03 the earlier archival package is NOT unlinked "
                "(it is still on disk, byte-identical)",
                pkg.is_file() and shafile(str(pkg)) == stale_sha,
                f"present={pkg.is_file()}")

        _record("G04 the read-back inventory still lists the file, so the "
                "residue stays visible to the Steward",
                any(f["name"] == "history_package.md"
                    for f in (j2.get("read_back") or [])),
                f"read_back={[f['name'] for f in (j2.get('read_back') or [])]}")

        # And a later archival emit reports a package again (not too strict).
        r3 = tc.post(f"{P}/stations/wt-pkg/emit/apply",
                     json={"confirm_phrase": "EMIT wt-pkg",
                           "remainder": "archival"})
        j3 = r3.json()
        _record("G05 a subsequent archival emit reports its package again",
                r3.status_code == 200
                and (j3.get("history_package") or {}).get("sha256")
                == shafile(str(pkg)),
                f"status={r3.status_code} pkg={j3.get('history_package')}")


def main() -> int:
    print("Probe — transporter Wave-T units")
    with tempfile.TemporaryDirectory() as td:
        run_e_block(Path(td))
    with tempfile.TemporaryDirectory() as td:
        run_s_block(Path(td))
    with tempfile.TemporaryDirectory() as td:
        run_w_block(Path(td))
    with tempfile.TemporaryDirectory() as td:
        run_u_block(Path(td))
    with tempfile.TemporaryDirectory() as td:
        run_o_block(Path(td))
    with tempfile.TemporaryDirectory() as td:
        run_a_block(Path(td))
    with tempfile.TemporaryDirectory() as td:
        run_t_block(Path(td))
    with tempfile.TemporaryDirectory() as td:
        run_p_block(Path(td))
    with tempfile.TemporaryDirectory() as td:
        run_y_block(Path(td))
    with tempfile.TemporaryDirectory() as td:
        run_z_block(Path(td))
    with tempfile.TemporaryDirectory() as td:
        run_c_block(Path(td))
    with tempfile.TemporaryDirectory() as td:
        run_d_block(Path(td))
    with tempfile.TemporaryDirectory() as td:
        run_k_block(Path(td))
    with tempfile.TemporaryDirectory() as td:
        run_n_block(Path(td))
    with tempfile.TemporaryDirectory() as td:
        run_g_block(Path(td))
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
