#!/usr/bin/env python3
"""Probe — transporter move-in units (deep-scan fix Wave 2).

Hermetic: every artifact lives in a tempfile.TemporaryDirectory — no station
tree under the repo, no Letta, no network. backend_af.py runs as a real
subprocess (it is pure local-file work); the "live agent" is a mock client
seeded from the emitted warm-start .af exactly the way the proven live E2E
showed Letta imports one (1:1 messages, in_context_message_ids honored,
created_at carried). The live sabotage/rehearse drills stay deferred to a
separately-authorized box session.

V-block — BUG-10 (_verify_import expectations come from the emitted .af):
  V01 the acceptance fixture really exercises all four emit shapings:
      two oversize turns demoted, a token-budget demotion, a surviving
      backfill turn OLDER than the naive tail, live count < window
  V02 fixture is build-legal (validate_intermediate clean) — guards realism
  V03 verify passes on a faithful mock, and is order-independent: the same
      table whether the mock lists messages in stored or fully reversed order
  V04 donor-turns=after with a 2-boot-turn donor: donor ua messages counted
      and their in-context membership honored — verify passes
  V05 timestamp-tie determinism (the mapping's stated tie-break): membership
      inside a same-(date,time,role) tie group is exchangeable — swapping
      which twin is in-context still passes; a swap ACROSS different keys
      fails. The fixture pins a same-second same-role pair straddling the
      budget-demotion boundary.
  V06 negative controls: a dropped in-context id, an extra in-context id,
      and a missing message each turn the verdict red (a verifier that
      cannot fail is no verifier)
  V07 leakage floor: the verify table carries no corpus text and no live ids
  V08 a non-single-agent .af is refused (422), never mis-verified

E-block — BUG-18 (move-in verdict covers equip failures), end-to-end through
POST /movein/apply with a mock client + stubbed scripts-side calls
(tool_manager.ensure_standard / provisioner._attach_custom_group /
transporter_router._run_script); _equip_home_bundle's own capture and the
verdict block run REAL. Happy-path rows use the derived real status
vocabulary (attached / already_attached / deferred / rendered+attached):
  E01 happy path on the SHAPED history: verdict pass, reason None, the
      equipped block carries the real strings + capabilities_rc 0
  E02 nonzero apply_capabilities rc → verdict fail, reason equip-failed
  E03 a 'skipped' ensure_standard row (its real fourth string) → equip-failed
  E04 equip + restore-point failures join as
      equip-failed+restore-point-failed
  E05 all three reasons join in the pinned order
  E06 leakage floor: no agent id, no live ids in any move-in response
  E07 fail-closed direction pinned: an equip result with capabilities_rc
      ABSENT reads equip-failed (None is not 0 — an equip step that never
      reported cannot read healthy)
  E08 (GPT-NEW-014) a snapshot returning an id but verification=incomplete is
      NOT a written restore point: written False, reason names it, verdict
      fail restore-point-failed; the snapshot id is still surfaced (evidence)
  E09 fail-closed: a missing/unreadable verification line reads NOT ok (the
      restore point is not written)
  E10 not-too-strict control: a fully "ok" snapshot is still a written
      restore point and the verdict passes as before the fix
  E11 (MOVE-IN-PATH-08) the manifest the move-in registration writes carries
      an explicit hands disable, so manage_router.hands_enabled() reads
      (False, "manifest") — the arriving being's Hands gate is CLOSED until
      the Steward opens it in the Well-Being Center

S-block — MOVE-IN-PATH-01 (the donor's system prompt reached the being):
  S01 provision_probe passes cfg["system"] through to agents.create
  S02 and still defaults to PROBE_SYSTEM when the cfg carries none
  S03 the router's donor cfg names the BEING ("You are <being>, a being in
      the Hearth."), not the donor probe
  S04 the move-in PLAN refuses a warm-start whose agent system head reads as
      a test probe
  S05 an empty or absent system head is refused the same way
  S06 a proper being system head raises no problem (not too strict)
  S07 the verify table carries a `system` row, green when the live agent
      holds the file's prompt
  S08 a divergent live system turns the row red AND fails all_pass, so the
      move-in verdict reads import-checks-failed
  S09 leakage floor: neither the plan problem nor the verify table echoes
      the system text

R-block — T2 (2026-10-08; CLAUDE_CODE_HANDOFF.md D.4): move-in crosses only
the exact warm-start a rehearsal PASSED on — R01-R07 (see run_r_block). Every
other block's move-in fixture now plants a passing rehearsal of its file.

F-block — T8 (2026-10-08): the card's fix tables cover every reason the
router can produce — F01-F03 (see run_f_block); F04 (fix round 3, Grok 2):
the model-apply-failed fix-action tells swap-failed from window-failed; F05
(Grok LOW 1): a derived window is labelled "the derived window"; F06 (fix
round 4): CONTEXT is offered for a window only; F07 (fix round 5): the
failure promise is for a window or temperature, and the record-only exception
is named; F08 (fix round 6): the window-failed description names every
registry cause.

L-block — BUG-71 (namespaced transporter lock keys) + UI-37 server half
(trust_check / rehearse gain the non-blocking _emit_lock):
  L01 the five 'step:being' keys for the BUG-71 name pair (being 'donor-x'
      vs a donor provision for 'x') are pairwise distinct lock objects
  L02 trust-check refuses 409 while trust:<being> is held
  L03 rehearse refuses 409 while rehearse:<being> is held
  L04 donor provision refuses 409 while donor:<being> is held
  L05 move-in refuses 409 while movein:<being> is held
  L06 emit refuses 409 while emit:<being> is held
  L07 the BUG-71 regression: with donor:x HELD (a donor provision for 'x'
      in flight), a REAL emit for the being named 'donor-x' proceeds to 200
      — twice in a row, proving the lock releases after success
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
TRANSPORTER = REPO / "transporter"
sys.path.insert(0, str(TRANSPORTER))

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
from transporter_common import validate_intermediate  # noqa: E402

_results: list[tuple[str, bool, str]] = []

SECRET_TURN = "SECRET-CORPUS-the-beings-private-words-must-never-surface"
WINDOW = 10
N_TURNS = 34
BASE_TS = datetime.fromisoformat("2026-05-01T10:00:00+00:00")
# Sizes chosen so (window 10, donor context_window 11024 -> budget 5512 tok):
#   naive tail = turns 24..33; 28 + 31 oversize (>8000 ch) -> demoted, and the
#   window backfills turns 23 AND 22; the live tail then sums 5520 est tokens,
#   one over budget -> the OLDEST live turn (22) is budget-demoted and 23
#   SURVIVES as an in-context turn outside the naive tail (the backfill proof).
OVERSIZE = {28, 31}
SIZES = {28: 9000, 31: 9000, 30: 4000, 32: 4000, 33: 4000,
         24: 2000, 25: 2000, 26: 2000, 27: 2000, 29: 2000}
DONOR_CTX_WINDOW = 11024
EXPECTED_LIVE = {23, 24, 25, 26, 27, 29, 30, 32, 33}   # turn indices
TIE_TWINS = (22, 23)          # same second, same role, membership differs
_ABSENT = object()            # S-block: "leave the key out entirely"


def _record(case: str, ok: bool, detail: str = "") -> None:
    _results.append((case, ok, detail))
    mark = "PASS" if ok else "FAIL"
    line = f"  [{mark}] {case}"
    if detail:
        line += f" — {detail}"
    print(line)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ── fixture builders ─────────────────────────────────────────────────────────
def build_intermediate() -> dict:
    turns = []
    for i in range(N_TURNS):
        role = "user" if i % 2 == 0 else "assistant"
        if i == TIE_TWINS[0]:
            role = "assistant"          # force the same-role tie pair (22, 23)
        seconds = 60 * i
        if i == TIE_TWINS[1]:
            seconds = 60 * TIE_TWINS[0]  # same-second same-role tie
        if i == 11:
            seconds = 60 * 10            # same-second CROSS-role pair (10, 11)
        ts = BASE_TS.timestamp() + seconds
        iso = datetime.fromtimestamp(ts, tz=BASE_TS.tzinfo).isoformat()
        text = f"turn {i} " + "x" * max(0, SIZES.get(i, 40) - 8)
        if i == 5:
            text = SECRET_TURN + " " + text
        turns.append({"role": role, "text": text, "ts": iso,
                      "source_conv": "probe-conv",
                      "source_model": ("ollama/qwen3:32b"
                                       if role == "assistant" else None)})
    return {
        "being": "probe-w2",
        "source": {"provider": "openwebui", "export": "synthetic-fixw2",
                   "extracted_at": "2026-07-11T00:00:00+00:00"},
        "memory_blocks": {"persona": "probe persona", "human": "",
                          "self_state": "", "threads": ""},
        "turns": turns,
        "window_policy": {"recent_in_context": WINDOW,
                          "remainder": "present-not-in-context"},
    }


def place_warmstart(src: Path, dest: Path, being: str) -> Path:
    """Copy a test warm-start into a station as THAT being's: its system line
    names the being, as a real donor's always does ("You are <being>, a being
    in the Hearth."). The move-in apply checks the line (K-S8), so a fixture
    without it would be refused before the step under test."""
    doc = json.loads(Path(src).read_text(encoding="utf-8"))
    doc["agents"][0]["system"] = f"You are {being}, a being in the Hearth."
    Path(dest).write_text(json.dumps(doc), encoding="utf-8")
    return Path(dest)


def build_donor(boot_turns: int = 0) -> dict:
    """The proven donor shape (18-key template, system head, 4 blocks) —
    mirrors transporter/test_router_smoke.py::mock_donor."""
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
    for b in range(boot_turns):
        role = "user" if b % 2 == 0 else "assistant"
        msgs.append(msg(b + 1, role, f"boot turn {b}",
                        f"2026-06-12T09:00:{b:02d}+00:00"))
    blocks = [{"label": lab, "value": f"placeholder {lab}", "limit": lim}
              for lab, lim in (("persona", 2000), ("human", 2000),
                               ("self_state", 3000), ("threads", 4000))]
    return {"agents": [{
        "name": "donor", "messages": msgs,
        "in_context_message_ids": [m["id"] for m in msgs],
        "llm_config": {"context_window": DONOR_CTX_WINDOW},
        "blocks": blocks,
    }], "blocks": blocks}


def emit(tmp: Path, inter: dict, donor: dict, donor_turns: str = "drop",
         tag: str = "a", extra: tuple = ()) -> Path:
    inter_p = tmp / f"inter-{tag}.json"
    donor_p = tmp / f"donor-{tag}.af"
    out_p = tmp / f"warmstart-{tag}.af"
    pkg_p = tmp / f"pkg-{tag}.md"
    inter_p.write_text(json.dumps(inter), encoding="utf-8")
    donor_p.write_text(json.dumps(donor), encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, str(TRANSPORTER / "backend_af.py"), str(inter_p),
         "--donor", str(donor_p), "-o", str(out_p),
         "--donor-turns", donor_turns, "--history-package", str(pkg_p),
         *extra],
        capture_output=True, text=True, timeout=120)
    if proc.returncode != 0:
        raise RuntimeError(f"backend_af emit failed rc={proc.returncode}")
    return out_p


def af_live_blocks(af_path: Path) -> list:
    """The memory blocks import_file lands on the live agent: the file's own
    blocks, by label and text (new server ids). O1-04: the verify table's
    blocks row reads these, so a faithful mock must expose them."""
    doc = json.loads(Path(af_path).read_text(encoding="utf-8"))
    rows = doc.get("blocks") or doc["agents"][0].get("blocks") or []
    return [SimpleNamespace(id=f"blk-{i}", label=b.get("label"),
                            value=b.get("value"))
            for i, b in enumerate(rows)]


class MockLive:
    """A live agent seeded from an emitted .af the way the proven E2E showed
    import_file lands one: same messages (new server ids), created_at carried,
    in_context_message_ids honored. `reverse=True` returns messages.list in
    fully reversed order — the verify must not depend on list order."""

    _TYPE = {"system": "system_message", "user": "user_message",
             "assistant": "assistant_message"}

    def __init__(self, af_path: Path, reverse: bool = False):
        doc = json.loads(af_path.read_text(encoding="utf-8"))
        agent = doc["agents"][0]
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
        # MOVE-IN-PATH-01: import_file carries the file's agent-level system
        # prompt onto the live agent, so a faithful mock must expose it.
        self.system = agent.get("system")
        self._blocks = af_live_blocks(af_path)
        self._reverse = reverse
        self.agents = SimpleNamespace(
            messages=SimpleNamespace(list=self._list),
            retrieve=self._retrieve,
            blocks=SimpleNamespace(list=lambda agent_id=None: list(self._blocks)))
        self.blocks = SimpleNamespace(delete=lambda bid: None)

    def _list(self, agent_id: str, limit: int = 500, after=None, order=None):
        # LIVE_A_PROOF.md §A / live/diag_page.py; full evidence path in fixture.
        from letta_message_paging import message_page
        page = message_page(self._msgs, limit=limit, after=after, order=order)
        # Explicit fault injection for the order-independent comparison test.
        return list(reversed(page)) if self._reverse else page

    def _retrieve(self, agent_id: str):
        return SimpleNamespace(message_ids=list(self.message_ids),
                               system=self.system)

    # corruption knobs (V05/V06)
    def swap_membership(self, out_id: str, in_id: str) -> None:
        self.message_ids = [m for m in self.message_ids if m != out_id]
        self.message_ids.append(in_id)

    def drop_ctx(self, live_id: str) -> None:
        self.message_ids = [m for m in self.message_ids if m != live_id]

    def add_ctx(self, live_id: str) -> None:
        self.message_ids.append(live_id)

    def drop_message(self, live_id: str) -> None:
        self._msgs = [m for m in self._msgs if m.id != live_id]


def _turn_af_id(i: int) -> str:
    """Turn i's file-local id in the drop-mode emit: message-0 is the donor
    system head, authored turns follow in order."""
    return f"message-{i + 1}"


def _turn_live_id(i: int) -> str:
    return f"live-{i + 1}"


# ── V-block — BUG-10 ─────────────────────────────────────────────────────────
def run_v_block(tmp: Path) -> None:
    inter = build_intermediate()

    # V02 first (build-legality guards everything downstream).
    errs = validate_intermediate(inter)
    _record("V02 fixture is build-legal (validate_intermediate clean)",
            not errs, f"violations={errs[:3]}")

    af = emit(tmp, inter, build_donor(), donor_turns="drop", tag="drop")
    agent = json.loads(af.read_text(encoding="utf-8"))["agents"][0]
    ctx = set(agent["in_context_message_ids"])

    exp_ctx = {"message-0"} | {_turn_af_id(i) for i in EXPECTED_LIVE}
    shaped = (
        ctx == exp_ctx
        and all(_turn_af_id(i) not in ctx for i in OVERSIZE)      # oversize
        and _turn_af_id(22) not in ctx                            # budget
        and _turn_af_id(23) in ctx                                # backfill
        and 23 < N_TURNS - WINDOW + 0                             # older than
        and len(ctx) - 1 < WINDOW                                 # < window
        and len(agent["messages"]) == N_TURNS + 1)                # drop mode
    _record("V01 fixture exercises oversize + budget + backfill + <window",
            shaped,
            f"live={sorted(ctx)!r}"[:90])

    # V03 — faithful import passes, independent of the server's list order.
    t_fwd = transporter_router._verify_import(MockLive(af), "aid", af)
    t_rev = transporter_router._verify_import(
        MockLive(af, reverse=True), "aid", af)
    _record("V03 verify passes on a faithful mock (stored + reversed order)",
            t_fwd["all_pass"] and t_rev["all_pass"]
            and t_fwd["checks"] == t_rev["checks"],
            f"fwd={t_fwd['checks']}"[:110])
    _record("V03b counts: authored + in_context match the file",
            t_fwd["counts"]["authored"] == N_TURNS
            and t_fwd["counts"]["in_context"] == len(exp_ctx)
            and t_fwd["counts"]["leading_out_of_context"]
            == N_TURNS - len(EXPECTED_LIVE),
            f"counts={t_fwd['counts']}")

    # V04 — donor-turns=after: 2 donor boot turns kept and in-context.
    af2 = emit(tmp, inter, build_donor(boot_turns=2),
               donor_turns="after", tag="after")
    agent2 = json.loads(af2.read_text(encoding="utf-8"))["agents"][0]
    t_after = transporter_router._verify_import(MockLive(af2), "aid", af2)
    _record("V04 donor-turns=after (2 boot ua) verifies pass",
            len(agent2["messages"]) == N_TURNS + 3
            and t_after["all_pass"]
            and t_after["counts"]["authored"] == N_TURNS + 2,
            f"checks={t_after['checks']}"[:110])

    # V05 — timestamp-tie determinism. Twins 22/23 share (date, time, role)
    # and straddle the demotion boundary (22 demoted, 23 live). Membership
    # inside the tie group is exchangeable BY DESIGN...
    twin = MockLive(af)
    twin.swap_membership(_turn_live_id(23), _turn_live_id(22))
    t_twin = transporter_router._verify_import(twin, "aid", af)
    _record("V05 same-key twin swap still passes (tie group exchangeable)",
            t_twin["all_pass"], f"checks={t_twin['checks']}"[:110])
    # ...but a swap ACROSS keys is a real corruption and must fail.
    cross = MockLive(af)
    cross.swap_membership(_turn_live_id(25), _turn_live_id(22))
    t_cross = transporter_router._verify_import(cross, "aid", af)
    _record("V05b cross-key membership swap fails",
            not t_cross["all_pass"]
            and t_cross["checks"]["tail_live_in_context"] == "fail",
            f"checks={t_cross['checks']}"[:110])

    # V06 — negative controls.
    m1 = MockLive(af)
    m1.drop_ctx(_turn_live_id(33))
    r1 = transporter_router._verify_import(m1, "aid", af)
    m2 = MockLive(af)
    m2.add_ctx(_turn_live_id(22))
    r2 = transporter_router._verify_import(m2, "aid", af)
    m3 = MockLive(af)
    m3.drop_message(_turn_live_id(7))
    r3 = transporter_router._verify_import(m3, "aid", af)
    _record("V06 dropped ctx id / extra ctx id / missing message all fail",
            not r1["all_pass"] and not r2["all_pass"] and not r3["all_pass"]
            and r1["checks"]["tail_live_in_context"] == "fail"
            and r2["checks"]["tail_live_in_context"] == "fail"
            and r3["checks"]["present"] == "fail",
            "red where it must be")

    # V07 — leakage floor: no corpus text, no live ids in the table.
    dumped = json.dumps(t_fwd) + json.dumps(t_after) + json.dumps(r1)
    _record("V07 verify table carries no corpus text and no live ids",
            SECRET_TURN not in dumped and "live-" not in dumped,
            "clean")

    # V08 — a non-single-agent .af is refused, never mis-verified.
    bad = tmp / "two-agents.af"
    doc = json.loads(af.read_text(encoding="utf-8"))
    doc["agents"] = [doc["agents"][0], doc["agents"][0]]
    bad.write_text(json.dumps(doc), encoding="utf-8")
    try:
        transporter_router._verify_import(MockLive(af), "aid", bad)
        outcome = "no-raise"
    except HTTPException as e:
        outcome = f"HTTP {e.status_code}"
    except Exception as e:  # any other escape is a fail
        outcome = type(e).__name__
    _record("V08 non-single-agent .af refused with 422",
            outcome == "HTTP 422", f"outcome={outcome}")

    # V09 — O1-04: the blocks row. The being's own words, compared by label
    # between the warm-start file and the live agent; pass/fail only.
    def blocks_row(mock, path=af):
        t = transporter_router._verify_import(mock, "aid", path)
        others = {k: v for k, v in t["checks"].items() if k != "blocks"}
        return (t["checks"].get("blocks"), t["all_pass"],
                all(v == "pass" for v in others.values()), t)

    def by_label(mock, label):
        return next(b for b in mock._blocks if b.label == label)

    good = blocks_row(MockLive(af))
    _record("V09a a faithful import: blocks row pass, all four compared",
            good[0] == "pass" and good[1]
            and good[3]["counts"].get("blocks_compared") == 4,
            f"row={good[0]} counts={good[3]['counts']}")
    m = MockLive(af)
    by_label(m, "persona").value = "someone else's persona"
    changed = blocks_row(m)
    _record("V09b one block's text differs live: blocks row FAIL, the table "
            "is red, every other row still green",
            changed[0] == "fail" and not changed[1] and changed[2],
            f"row={changed[0]} all_pass={changed[1]}")
    m = MockLive(af)
    m._blocks = [b for b in m._blocks if b.label != "threads"]
    missing = blocks_row(m)
    _record("V09c a block the file has is missing live: FAIL",
            missing[0] == "fail" and not missing[1], f"row={missing[0]}")
    m = MockLive(af)
    by_label(m, "persona").value = "probe persona\n"
    m._blocks.append(SimpleNamespace(id="blk-x", label="a_later_block",
                                     value="not in the file"))
    lenient = blocks_row(m)
    _record("V09d blank space at the end of a block, and a block the agent "
            "holds beyond the file's, do not turn the row red",
            lenient[0] == "pass" and lenient[1], f"row={lenient[0]}")
    m = MockLive(af)
    by_label(m, "persona").value = "probe  persona"
    inner = blocks_row(m)
    _record("V09e a difference inside the text (one extra space) is a FAIL",
            inner[0] == "fail", f"row={inner[0]}")
    m = MockLive(af)
    m.agents.blocks = SimpleNamespace(
        list=lambda agent_id=None: (_ for _ in ()).throw(
            RuntimeError("blocks unreadable: probe persona")))
    unread = blocks_row(m)
    _record("V09f the agent's blocks cannot be read: FAIL in the table, not "
            "an error out of the verify and never a silent pass",
            unread[0] == "fail" and not unread[1] and unread[2],
            f"row={unread[0]}")
    # The AgentFile shape: top-level rows with ids, the agent naming its own.
    doc = json.loads(af.read_text(encoding="utf-8"))
    for i, row in enumerate(doc["blocks"]):
        row["id"] = f"block-{i}"
    doc["blocks"].append({"id": "block-9", "label": "persona",
                          "value": "another agent's persona"})
    doc["agents"][0].pop("blocks", None)
    doc["agents"][0]["block_ids"] = [f"block-{i}" for i in range(4)]
    shaped = tmp / "agentfile-shape.af"
    shaped.write_text(json.dumps(doc), encoding="utf-8")
    named = blocks_row(MockLive(af), shaped)
    _record("V09g AgentFile shape (top-level rows named by the agent's "
            "block_ids): only the agent's own four are the expectation",
            named[0] == "pass"
            and named[3]["counts"].get("blocks_compared") == 4,
            f"row={named[0]} counts={named[3]['counts']}")
    dumped = "".join(json.dumps(x[3]) for x in
                     (good, changed, missing, lenient, inner, unread, named))
    _record("V09h no block text and no ids in any of those tables",
            "probe persona" not in dumped and "someone else" not in dumped
            and "placeholder" not in dumped and "blk-" not in dumped,
            "clean")


# ── E-block — BUG-18 ─────────────────────────────────────────────────────────
# The complete healthy vocabulary, with provenance (see EQUIP_OK_STATUSES in
# transporter_router.py): tool_manager.ensure_standard emits attached /
# already_attached / deferred / skipped; _equip_home_bundle overwrites the
# lattice row with its own "rendered+attached" literal.
GOOD_ROWS = [
    {"key": "journal", "status": "attached"},
    {"key": "chamber", "status": "already_attached"},
    {"key": "lattice", "status": "deferred"},
    {"key": "stop_session", "status": "attached"},
    {"key": "request_hands", "status": "attached"},
]


class MoveInMock(MockLive):
    """MockLive plus the agent surface movein_apply touches: import_file,
    rename, first-arrival listing, tools listing, delete (rollback)."""

    def __init__(self, af_path: Path):
        super().__init__(af_path)
        self.renamed = None
        self.deleted = []
        self.agents = SimpleNamespace(
            messages=SimpleNamespace(list=self._list),
            retrieve=self._retrieve_named,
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
        self.blocks = SimpleNamespace(delete=lambda bid: None)

    def _update(self, agent_id=None, name=None):
        self.renamed = name

    def _retrieve_named(self, agent_id=None):
        return SimpleNamespace(name=self.renamed,
                               message_ids=list(self.message_ids),
                               system=self.system)


def run_e_block(tmp: Path) -> None:
    sys.path.insert(0, str(REPO / "scripts"))
    import station as station_mod
    import being_config
    import tool_manager
    import provisioner
    import manage_router
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    stations_root = tmp / "stations"
    beings_root = tmp / "beings"
    beings_root.mkdir(parents=True, exist_ok=True)

    knobs = {"rc_caps": 0, "snap_rc": 0, "snap_ver": "ok", "rows": GOOD_ROWS,
             "exp_rc": 0, "exp_err": "", "snap_err": ""}

    def fake_ensure(client, agent_id, name, ident, *, created_tool_ids=None):
        return {"status": "ok", "name": name,
                "results": [dict(r) for r in knobs["rows"]]}

    def fake_run_script(argv, *, with_stderr=False, pass_fds=()):
        s = " ".join(str(a) for a in argv)
        if "apply_capabilities" in s:
            return (knobs["rc_caps"], "")
        if "export_af_snapshot" in s:
            if knobs["exp_rc"]:
                return (knobs["exp_rc"], "", knobs["exp_err"])
            fresh = tmp / "fresh-export.af"
            fresh.write_text("{}", encoding="utf-8")
            return (0, f"output: {fresh}\n", "")
        if "snapshot_create" in s:
            if knobs["snap_rc"]:
                return (knobs["snap_rc"], "", knobs["snap_err"])
            # Faithfully mirror snapshot_create.py's real stdout contract:
            # it prints "verification: <overall>" where overall is "ok" or
            # "incomplete" (GPT-NEW-014). snap_ver=None omits the line entirely
            # (the missing/unreadable-verification fail-closed case). The old
            # fixture returned an unrealistic "sha-verified" that the real
            # writer never emits — it only passed because the pre-fix router
            # never checked the value.
            out_lines = ["snapshot_id: snap-0001", "directory: dir"]
            if knobs["snap_ver"] is not None:
                out_lines.append(f"verification: {knobs['snap_ver']}")
                if knobs["snap_ver"] != "ok":
                    # what the real writer prints for the canonical incomplete
                    # case (a first snapshot with no prior .af)
                    out_lines.append("af: NONE (incomplete)")
            return (0, "\n".join(out_lines) + "\n", "")
        raise AssertionError(f"unexpected script call: {s}")

    holder: dict = {"client": None}
    app = FastAPI()
    app.include_router(
        transporter_router.create_transporter_router(
            get_client=lambda: holder["client"]),
        prefix="/api/transporter")
    tc = TestClient(app)
    P = "/api/transporter"

    inter = build_intermediate()
    af_src = emit(tmp, inter, build_donor(), tag="e")

    def station_for(being: str) -> Path:
        root = stations_root / being
        for sub in ("out", "intermediate", "reports", "donor",
                    "blocks", "source"):
            (root / sub).mkdir(parents=True, exist_ok=True)
        place_warmstart(af_src, root / "out" / f"{being}-warmstart.af", being)
        (root / "intermediate" / "intermediate.json").write_text(
            json.dumps(inter), encoding="utf-8")
        plant_rehearsal(root)   # T2: move-in crosses only a rehearsed file
        return root

    def movein(being: str, corrupt: bool = False):
        root = station_for(being)
        mock = MoveInMock(root / "out" / f"{being}-warmstart.af")
        if corrupt:
            mock.drop_ctx(_turn_live_id(33))
        holder["client"] = mock
        r = tc.post(f"{P}/stations/{being}/movein/apply",
                    json={"confirm_phrase": f"MOVE IN {being}"})
        return r, mock

    saved_stations = transporter_router.STATIONS_ROOT
    saved_station_mod = station_mod.STATIONS_ROOT
    saved_beings = being_config.BEINGS_ROOT
    saved_ensure = tool_manager.ensure_standard
    saved_attach = provisioner._attach_custom_group
    saved_run = transporter_router._run_script
    responses: list[str] = []
    try:
        transporter_router.STATIONS_ROOT = stations_root
        station_mod.STATIONS_ROOT = stations_root
        being_config.BEINGS_ROOT = beings_root
        tool_manager.ensure_standard = fake_ensure
        provisioner._attach_custom_group = lambda *a, **k: None
        transporter_router._run_script = fake_run_script

        r, mock = movein("w2-pass")
        j = r.json()
        responses.append(r.text)
        _record("E01 happy-path move-in: verdict pass on the SHAPED history",
                r.status_code == 200 and j["verdict"] == "pass"
                and j["verdict_reason"] is None and j["all_pass"] is True
                and j["restore_point"]["written"] is True
                and mock.renamed == "w2-pass"
                and (beings_root / "w2-pass.yaml").is_file(),
                f"verdict={j.get('verdict')} reason={j.get('verdict_reason')}")
        _record("E01b equipped block carries the real vocabulary + rc 0",
                j["equipped"]["bundles"] == {
                    "journal": "attached", "chamber": "already_attached",
                    "lattice": "rendered+attached",
                    "stop_session": "attached", "request_hands": "attached"}
                and j["equipped"]["capabilities_rc"] == 0
                and j["equipped"]["tool_count"] == 7,
                f"equipped={j.get('equipped')}")

        # E11 (MOVE-IN-PATH-08) — the arrival manifest closes the Hands gate.
        # request_hands stays in the floor bundle (Grant, 2026-09-06), so the
        # ONLY thing standing between an arriving being and a live Hands launch
        # is the manifest block hands_enabled() reads. Absent = enabled-by-
        # default, so the registration must write the explicit false.
        _man = being_config.load("w2-pass")
        _hands_on, _hands_src = manage_router.hands_enabled(_man)
        _record("E11 arrival manifest gates Hands OFF (hands_enabled reads "
                "disabled from the manifest, not default-on)",
                _man.get("hands") == {"enabled": False}
                and _hands_on is False and _hands_src == "manifest",
                f"hands={_man.get('hands')!r} "
                f"enabled={_hands_on} source={_hands_src}")

        knobs["rc_caps"] = 1
        r, _ = movein("w2-caps")
        j = r.json()
        responses.append(r.text)
        _record("E02 nonzero apply_capabilities rc → verdict fail equip-failed",
                r.status_code == 200 and j["verdict"] == "fail"
                and j["verdict_reason"] == "equip-failed"
                and j["all_pass"] is True
                and j["restore_point"]["written"] is True,
                f"reason={j.get('verdict_reason')}")
        knobs["rc_caps"] = 0

        knobs["rows"] = GOOD_ROWS[:-1] + [
            {"key": "request_hands", "status": "skipped"}]
        r, _ = movein("w2-row")
        j = r.json()
        responses.append(r.text)
        _record("E03 'skipped' ensure_standard row → equip-failed",
                j["verdict"] == "fail"
                and j["verdict_reason"] == "equip-failed"
                and j["equipped"]["bundles"]["request_hands"] == "skipped",
                f"reason={j.get('verdict_reason')}")
        knobs["rows"] = GOOD_ROWS

        knobs["rc_caps"], knobs["snap_rc"] = 1, 1
        r, _ = movein("w2-both")
        j = r.json()
        responses.append(r.text)
        _record("E04 equip + restore-point failures join in order",
                j["verdict_reason"] == "equip-failed+restore-point-failed"
                and j["restore_point"]["written"] is False
                and str(j["restore_point"]["reason"]).startswith(
                    "snapshot-failed (rc 1)"),
                f"reason={j.get('verdict_reason')}")

        r, _ = movein("w2-triple", corrupt=True)
        j = r.json()
        responses.append(r.text)
        _record("E05 all three reasons join in the pinned order",
                j["verdict_reason"]
                == "import-checks-failed+equip-failed+restore-point-failed",
                f"reason={j.get('verdict_reason')}")
        knobs["rc_caps"], knobs["snap_rc"] = 0, 0

        # GPT-NEW-014 — a snapshot that returns an id but verifies "incomplete"
        # (e.g. af NONE — the very artifact a restore needs) must NOT count as a
        # written restore point. RED on the pre-fix router (written = bool(id) →
        # verdict pass); GREEN after (written False, reason names the
        # incompleteness, verdict fail with restore-point-failed). The snapshot
        # id is still surfaced: the incomplete snapshot is kept as evidence,
        # just not COUNTED as a valid restore point.
        knobs["snap_ver"] = "incomplete"
        r, _ = movein("w2-incompl")
        j = r.json()
        responses.append(r.text)
        _record("E08 rc=0 + id + verification=incomplete → NOT a written "
                "restore point (safety proof)",
                r.status_code == 200 and j["verdict"] == "fail"
                and j["verdict_reason"] == "restore-point-failed"
                and j["restore_point"]["written"] is False
                and str(j["restore_point"]["reason"]).startswith(
                    "snapshot-incomplete (incomplete)")
                and j["restore_point"]["snapshot_id"] == "snap-0001",
                f"written={j['restore_point'].get('written')} "
                f"reason={j['restore_point'].get('reason')}")

        # Fail-closed: a missing/unreadable verification field is NOT "ok".
        knobs["snap_ver"] = None
        r, _ = movein("w2-nover")
        j = r.json()
        responses.append(r.text)
        _record("E09 rc=0 + id + NO verification line → fail closed "
                "(not written)",
                j["verdict"] == "fail"
                and j["verdict_reason"] == "restore-point-failed"
                and j["restore_point"]["written"] is False
                and "verification-missing" in str(j["restore_point"]["reason"]),
                f"reason={j['restore_point'].get('reason')}")
        knobs["snap_ver"] = "ok"

        # Not-too-strict control: a fully "ok" snapshot is still a written
        # restore point and the verdict passes exactly as before the fix.
        r, _ = movein("w2-okctl")
        j = r.json()
        responses.append(r.text)
        _record("E10 rc=0 + id + verification=ok → written restore point, "
                "verdict pass (control)",
                j["verdict"] == "pass" and j["verdict_reason"] is None
                and j["restore_point"]["written"] is True
                and j["restore_point"]["reason"] is None,
                f"written={j['restore_point'].get('written')}")

        # ── OCT-04 (review) — restore-point diagnostics stay out of the log.
        # A failed export_af_snapshot.py / snapshot_create.py prints the Letta
        # exception it died on (headers, ids, block text) to stderr; the
        # Transporter used to log that captured output unconditionally. Now the
        # response keeps its fixed reason + ref, the arrival is KEPT, and the
        # captured output reaches the log only with the opt-in switch.
        import error_surface
        rp_secret = "sk-rpSENTINEL0123456789abcdef"
        rp_stderr = (
            "Traceback (most recent call last):\n  ...\n"
            "letta_client.APIStatusError: Error code: 500 - {'detail': "
            "'export failed for agent-5e1f0000-aaaa-4bbb-8ccc-00000000e0b1', "
            "'headers': {'Authorization': 'Bearer " + rp_secret + "'}, "
            "'block': 'SENTINEL-RP-BLOCK-PASSAGE prefers quiet mornings'}\n")
        rp_needles = (rp_secret, "SENTINEL-RP-BLOCK", "agent-5e1f0000")

        def _movein_logged(being: str, raw: bool = False):
            recs: list[str] = []

            class _Cap(logging.Handler):
                def emit(self, record):
                    try:
                        recs.append(self.format(record))
                    except Exception:
                        recs.append("<unformattable>")

            cap = _Cap()
            cap.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
            tl = logging.getLogger("hearth.transporter")
            saved_lvl, saved_prop = tl.level, tl.propagate
            tl.addHandler(cap)
            tl.setLevel(logging.DEBUG)
            tl.propagate = False
            prev_raw = error_surface.raw_diagnostics_enabled()
            error_surface.set_raw_diagnostics(raw)
            try:
                resp, _ = movein(being)
            finally:
                error_surface.set_raw_diagnostics(prev_raw)
                tl.removeHandler(cap)
                tl.setLevel(saved_lvl)
                tl.propagate = saved_prop
            return resp, recs

        def _ref_of(j_: dict):
            m_ = re.search(r"\[ref ([0-9a-f]{8})\]",
                           str((j_.get("restore_point") or {}).get("reason")))
            return m_.group(1) if m_ else None

        knobs["exp_rc"], knobs["exp_err"] = 1, rp_stderr
        r, recs = _movein_logged("w2-rpexp")
        j = r.json()
        responses.append(r.text)
        ref = _ref_of(j)
        _record("E12 a failed restore-point EXPORT keeps the arrival: verdict "
                "fail restore-point-failed, not written, fixed reason + ref",
                r.status_code == 200 and j["verdict"] == "fail"
                and j["verdict_reason"] == "restore-point-failed"
                and j["restore_point"]["written"] is False
                and str(j["restore_point"]["reason"]).startswith(
                    "export-failed (rc 1) [ref ")
                and ref is not None,
                f"reason={j['restore_point'].get('reason')}")
        _record("E13 its captured stderr never reaches the routine log — the "
                "ref does — and nothing private is in the response",
                ref is not None and any(ref in x for x in recs)
                and not any(n in x for x in recs for n in rp_needles)
                and not any(n in r.text for n in rp_needles),
                f"ref_logged={bool(ref) and any(ref in x for x in recs)} "
                f"leaked={[n for n in rp_needles if any(n in x for x in recs)]}")
        r, recs = _movein_logged("w2-rpexpraw", raw=True)
        j = r.json()
        responses.append(r.text)
        ref = _ref_of(j)
        _record("E14 flag on: the captured stderr is logged under the same ref, "
                "and the response is exactly as clean",
                ref is not None and any(ref in x and rp_secret in x for x in recs)
                and not any(n in r.text for n in rp_needles),
                f"ref={ref}")
        knobs["exp_rc"], knobs["exp_err"] = 0, ""

        knobs["snap_rc"], knobs["snap_err"] = 1, rp_stderr
        r, recs = _movein_logged("w2-rpsnap")
        j = r.json()
        responses.append(r.text)
        ref = _ref_of(j)
        _record("E15 a failed SNAPSHOT: fixed reason + ref, arrival kept, and "
                "its captured stderr out of the routine log",
                j["verdict_reason"] == "restore-point-failed"
                and str(j["restore_point"]["reason"]).startswith(
                    "snapshot-failed (rc 1) [ref ")
                and ref is not None and any(ref in x for x in recs)
                and not any(n in x for x in recs for n in rp_needles),
                f"reason={j['restore_point'].get('reason')} "
                f"leaked={[n for n in rp_needles if any(n in x for x in recs)]}")
        knobs["snap_rc"], knobs["snap_err"] = 0, ""

        blob = "\n".join(responses)
        _record("E06 move-in responses carry no agent id and no live ids",
                "mock-aid" not in blob and "live-" not in blob
                and SECRET_TURN not in blob,
                "clean")

        # E07 — fail-closed: capabilities_rc ABSENT must read equip-failed.
        saved_equip = transporter_router._equip_home_bundle
        try:
            transporter_router._equip_home_bundle = (
                lambda client, being, agent_id, lease_fd=None,
                created_tool_ids=None: {
                    "bundles": {r["key"]: r["status"] for r in GOOD_ROWS},
                    "tool_count": 7})   # no capabilities_rc key at all
            r, _ = movein("w2-norc")
            j = r.json()
            _record("E07 absent capabilities_rc fails closed → equip-failed",
                    r.status_code == 200 and j["verdict"] == "fail"
                    and j["verdict_reason"] == "equip-failed"
                    and "capabilities_rc" not in j["equipped"],
                    f"reason={j.get('verdict_reason')}")
        finally:
            transporter_router._equip_home_bundle = saved_equip

        # ── R2-001 — ownership-matched destruction in the move-in rollback ────
        from fastapi import HTTPException as _HTTPExc
        _saved_eq = transporter_router._equip_home_bundle
        # A FOREIGN manifest present at rollback (agent_id != the agent we
        # imported) must be left BYTE-INTACT — the ownership readback refuses to
        # delete someone else's being. Force a rollback AFTER a racer replaced our
        # manifest (created_manifest is True, but the readback no longer matches).

        def _equip_foreign(client, being, agent_id, lease_fd=None,
                           created_tool_ids=None):
            being_config.write_manifest_locked(
                being_config.BEINGS_ROOT / f"{being}.yaml",
                {"schema_version": 1, "agent_id": "FOREIGN-agent", "status": "active"})
            raise _HTTPExc(500, "forced failure after a foreign manifest appeared")
        transporter_router._equip_home_bundle = _equip_foreign
        try:
            r_own, _ = movein("w2-owner")
        finally:
            transporter_router._equip_home_bundle = _saved_eq
        _mp = beings_root / "w2-owner.yaml"
        _record("R2-001 ownership readback: a FOREIGN manifest at rollback is NOT "
                "deleted (left byte-intact)",
                r_own.status_code >= 400 and _mp.is_file()
                and "FOREIGN-agent" in _mp.read_text(encoding="utf-8"),
                f"status={r_own.status_code} manifest_present={_mp.is_file()}")

        # CONTROL (not-too-strict): a failed SOLO move-in (no racer) still cleans
        # up its OWN manifest + home completely — the readback matched our agent id.
        def _equip_fail(client, being, agent_id, lease_fd=None,
                        created_tool_ids=None):
            raise _HTTPExc(500, "forced failure, no racer")
        transporter_router._equip_home_bundle = _equip_fail
        try:
            r_own2, _ = movein("w2-cleanown")
        finally:
            transporter_router._equip_home_bundle = _saved_eq
        _record("R2-001 not-too-strict: a failed solo move-in cleans its OWN "
                "manifest + home",
                r_own2.status_code >= 400
                and not (beings_root / "w2-cleanown.yaml").is_file()
                and not (beings_root / "w2-cleanown").exists(),
                f"status={r_own2.status_code} "
                f"man={(beings_root / 'w2-cleanown.yaml').is_file()}")

        # Finding 10 — the final report write sits outside the kept-arrival
        # boundary. A full disk there must still say the being arrived.
        real_write = transporter_router._atomic_write

        def _fail_movein_report(path, text):
            if "movein-" in Path(path).name:
                raise OSError("synthetic report write failed")
            return real_write(path, text)

        transporter_router._atomic_write = _fail_movein_report
        recs: list[str] = []

        class _Cap(logging.Handler):
            def emit(self, record):
                try:
                    recs.append(self.format(record))
                except Exception:
                    recs.append("<unformattable>")

        cap = _Cap()
        cap.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
        tl = logging.getLogger("hearth.transporter")
        saved_lvl, saved_prop = tl.level, tl.propagate
        tl.addHandler(cap)
        tl.setLevel(logging.DEBUG)
        tl.propagate = False
        try:
            try:
                r, _ = movein("w2-rpt")
                j = r.json()
                note = str(j.get("report_note") or "")
                reports = list((stations_root / "w2-rpt" / "reports").glob(
                    "movein-*.json"))
                st = tc.get(f"{P}/stations/w2-rpt").json()
                import turn_lease as _tl
                outcome = (f"HTTP {r.status_code} verdict={j.get('verdict')} "
                           f"note={note!r} reports={len(reports)} "
                           f"home={(beings_root / 'w2-rpt.yaml').is_file()} "
                           f"busy={st.get('busy_step')!r} "
                           f"home_present={st.get('home_present')!r}")
                ok = (r.status_code == 200 and j.get("verdict") == "pass"
                      and j.get("verdict_reason") is None
                      and j.get("report_written") is False
                      and note.startswith(
                          "arrived; the report could not be saved [ref ")
                      and note.endswith("]")
                      and "before touching anything" not in r.text
                      and "synthetic report write failed" not in r.text
                      and (beings_root / "w2-rpt.yaml").is_file()
                      and (beings_root / "w2-rpt").is_dir()
                      and not reports
                      and st.get("busy_step") is None
                      and st.get("home_present") is True
                      and _tl.lease_busy("w2-rpt") is False
                      and any("move-in report could not be saved" in x
                              for x in recs)
                      and not any("synthetic report write failed" in x
                                  for x in recs))
            except Exception as e:
                outcome = f"{type(e).__name__}: {e}"
                ok = False
            _record("K10 a failed move-in report write still returns the "
                    "arrival: verdict unchanged, report_written false, the "
                    "being stays home, locks released, no pre-touch sentence",
                    ok, outcome)
        finally:
            transporter_router._atomic_write = real_write
            tl.removeHandler(cap)
            tl.setLevel(saved_lvl)
            tl.propagate = saved_prop

        # Sol c2 finding 1 — attempt A saves a fail, the home is removed,
        # attempt B arrives and only its report write fails. Resume must
        # not apply A's deletion instructions to B.
        being = "w2-rebind"
        try:
            ra, _ = movein(being, corrupt=True)
            ja = ra.json()
            a_reports = list((stations_root / being / "reports").glob(
                "movein-*.json"))
            for p in (beings_root / f"{being}.yaml",):
                if p.is_file():
                    p.unlink()
            home_dir = beings_root / being
            if home_dir.exists():
                shutil.rmtree(home_dir)
            real_write = transporter_router._atomic_write

            def _fail_only_b(path, text):
                if Path(path).name.startswith("movein-"):
                    raise OSError("synthetic report write failed")
                return real_write(path, text)

            transporter_router._atomic_write = _fail_only_b
            try:
                rb, _ = movein(being)
                jb = rb.json()
            finally:
                transporter_router._atomic_write = real_write
            st = tc.get(f"{P}/stations/{being}").json()
            rows = tc.get(f"{P}/stations/{being}/reports").json().get(
                "reports") or []
            moveins = [r for r in rows
                       if str(r.get("name") or "").startswith("movein-")]
            a_row = moveins[0] if moveins else {}
            a_data = a_row.get("data") or {}
            status, shown, detail = _node_resume({
                "name": being,
                "status": st,
                "reports": rows,
            })
            text = ""
            if shown:
                text = f"{shown.get('text') or ''} {shown.get('note') or ''}"
            home_attempt = st.get("home_attempt")
            a_attempt = a_data.get("attempt")
            b_attempt = jb.get("attempt")
            bound = (isinstance(home_attempt, str) and home_attempt
                     and isinstance(a_attempt, str) and a_attempt
                     and isinstance(b_attempt, str)
                     and b_attempt == home_attempt
                     and a_attempt != home_attempt)
            misleading = ("re-import" in text.lower()
                          or "delete the minutes-old" in text.lower()
                          or "do not roll back" in text.lower()
                          or "well-being center" in text.lower()
                          or "is home." in text)
            honest = (status == "ok" and shown
                      and shown.get("panel") == "stop"
                      and shown.get("state") == "stopped"
                      and "earlier attempt" in text.lower()
                      and "completion cannot be confirmed" in text.lower()
                      and "Meet " not in text
                      and not misleading)
            outcome = (f"A={ra.status_code}/{ja.get('verdict_reason')} "
                       f"reports_before={len(a_reports)} "
                       f"B={rb.status_code} verdict={jb.get('verdict')} "
                       f"written={jb.get('report_written')} "
                       f"home_attempt={home_attempt!r} "
                       f"a_attempt={a_attempt!r} b_attempt={b_attempt!r} "
                       f"moveins={len(moveins)} card={text[:220]!r} "
                       f"node={status} {detail[:80]}")
            ok = (ra.status_code == 200
                  and ja.get("verdict") == "fail"
                  and "import-checks-failed" in str(ja.get("verdict_reason"))
                  and len(a_reports) == 1
                  and rb.status_code == 200
                  and jb.get("verdict") == "pass"
                  and jb.get("registered") is True
                  and jb.get("report_written") is False
                  and st.get("home_present") is True
                  and len(moveins) == 1
                  and a_data.get("verdict") == "fail"
                  and bound and honest)
        except Exception as e:
            outcome = f"{type(e).__name__}: {e}"
            ok = False
        _record("R22 an earlier failed report is not applied to a later "
                "arrival whose own report could not be saved",
                ok, outcome)

        console = (TRANSPORTER / "transporter-console.html").read_text(
            encoding="utf-8")
        _record("K11 the card treats a missing report as a kept arrival: "
                "the being is home, do not move in again, and resume reads "
                "the live home — not the pre-touch refusal",
                "report_written === false" in console
                and "Do not move them in again" in console
                and "home_present" in console
                and "The move-in refused before touching anything" in console,
                "card source")

        # R08 — a verify that stops advancing must release the arrival's
        # locks through the existing rollback, not hold them.
        being = "w2-stuck"
        root = station_for(being)
        mock = MoveInMock(root / "out" / f"{being}-warmstart.af")
        stuck_pages = _BoundedPages("repeat")
        mock.agents.messages.list = stuck_pages.list
        holder["client"] = mock
        try:
            r = tc.post(f"{P}/stations/{being}/movein/apply",
                        json={"confirm_phrase": f"MOVE IN {being}"})
            detail = ""
            try:
                detail = str(r.json().get("detail") or "")
            except Exception:
                detail = r.text
            import turn_lease as _tl
            st = tc.get(f"{P}/stations/{being}").json()
            outcome = (f"HTTP {r.status_code} calls={stuck_pages.calls} "
                       f"detail={detail[:80]!r} busy={st.get('busy_step')!r} "
                       f"home={(beings_root / being).exists()} "
                       f"lease={_tl.lease_busy(being)}")
            ok = (r.status_code == 422 and stuck_pages.calls <= 3
                  and "stuck-same" not in detail
                  and st.get("busy_step") is None
                  and not (beings_root / f"{being}.yaml").exists()
                  and not (beings_root / being).exists()
                  and _tl.lease_busy(being) is False)
        except Exception as e:
            outcome = (f"{type(e).__name__}: {e} calls={stuck_pages.calls}")
            ok = False
        _record("P14 a stuck verify during move-in is a 422 and the existing "
                "cleanup releases the station lock, the home and the lease",
                ok, outcome)

        # Finding 8 — an exception after two tool renders must still hand
        # those ids to the rollback sweep. The list has to be the caller's.
        deleted_tools: list[str] = []

        def _mid_equip(client, agent_id, name, ident, *, created_tool_ids=None):
            if created_tool_ids is not None:
                created_tool_ids.append("tid-a")
                created_tool_ids.append("tid-b")
            raise RuntimeError("forced mid-equip")

        being = "w2-equipids"
        root = station_for(being)
        mock = MoveInMock(root / "out" / f"{being}-warmstart.af")
        mock.tools = SimpleNamespace(
            delete=lambda tid: deleted_tools.append(tid))
        holder["client"] = mock
        saved_mid = tool_manager.ensure_standard
        tool_manager.ensure_standard = _mid_equip
        try:
            try:
                tc.post(f"{P}/stations/{being}/movein/apply",
                        json={"confirm_phrase": f"MOVE IN {being}"})
            except RuntimeError:
                pass
            _record("K08 an equip exception after two renders still lets "
                    "rollback delete those tool ids",
                    deleted_tools == ["tid-a", "tid-b"],
                    f"deleted={deleted_tools}")
        finally:
            tool_manager.ensure_standard = saved_mid
    finally:
        transporter_router.STATIONS_ROOT = saved_stations
        station_mod.STATIONS_ROOT = saved_station_mod
        being_config.BEINGS_ROOT = saved_beings
        tool_manager.ensure_standard = saved_ensure
        provisioner._attach_custom_group = saved_attach
        transporter_router._run_script = saved_run


# ── O-block — GPT-NEW-001 (home-ownership: refuse pre-existing/symlinked home,
#             rollback removes only what this invocation created) ─────────────
def run_o_block(tmp: Path) -> None:
    """GPT-NEW-001 — move-in must REFUSE (never adopt-then-delete) a pre-existing
    or symlinked home, and rollback must remove ONLY a home this invocation
    created. Red on the pre-fix router (adopt via mkdir(exist_ok=True) + an
    unconditional shutil.rmtree in rollback); green after.

    Failures here are forced by making _equip_home_bundle raise AFTER
    registration, so the TestClient is built with raise_server_exceptions=False
    (a raised RuntimeError/FileExistsError surfaces as a 500 response, exactly
    what the pre-fix router returns while its rollback deletes the home)."""
    sys.path.insert(0, str(REPO / "scripts"))
    import station as station_mod
    import being_config
    import tool_manager
    import provisioner
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    stations_root = tmp / "stations"
    beings_root = tmp / "beings"
    beings_root.mkdir(parents=True, exist_ok=True)

    def fake_ensure(client, agent_id, name, ident, *, created_tool_ids=None):
        return {"status": "ok", "name": name,
                "results": [dict(r) for r in GOOD_ROWS]}

    def fake_run_script(argv, *, with_stderr=False, pass_fds=()):
        s = " ".join(str(a) for a in argv)
        if "apply_capabilities" in s:
            return (0, "")
        if "export_af_snapshot" in s:
            fresh = tmp / "fresh-export.af"
            fresh.write_text("{}", encoding="utf-8")
            return (0, f"output: {fresh}\n", "")
        if "snapshot_create" in s:
            return (0, "snapshot_id: snap-0001\ndirectory: dir\n"
                       "verification: sha-verified\n", "")
        raise AssertionError(f"unexpected script call: {s}")

    def _raise_equip(client, being, agent_id, lease_fd=None,
                     created_tool_ids=None):
        raise RuntimeError("forced equip failure (test)")

    holder: dict = {"client": None}
    app = FastAPI()
    app.include_router(
        transporter_router.create_transporter_router(
            get_client=lambda: holder["client"]),
        prefix="/api/transporter")
    # raise_server_exceptions=False: observe the pre-fix router's 500 (after its
    # rollback deletes the home) instead of re-raising into the probe.
    tc = TestClient(app, raise_server_exceptions=False)
    P = "/api/transporter"

    inter = build_intermediate()
    af_src = emit(tmp, inter, build_donor(), tag="o")

    def station_for(being: str) -> Path:
        root = stations_root / being
        for sub in ("out", "intermediate", "reports", "donor",
                    "blocks", "source"):
            (root / sub).mkdir(parents=True, exist_ok=True)
        place_warmstart(af_src, root / "out" / f"{being}-warmstart.af", being)
        (root / "intermediate" / "intermediate.json").write_text(
            json.dumps(inter), encoding="utf-8")
        plant_rehearsal(root)   # T2: move-in crosses only a rehearsed file
        return root

    def _mock_for(being: str) -> MoveInMock:
        return MoveInMock(stations_root / being / "out" / f"{being}-warmstart.af")

    def _apply(being: str):
        return tc.post(f"{P}/stations/{being}/movein/apply",
                       json={"confirm_phrase": f"MOVE IN {being}"})

    saved_stations = transporter_router.STATIONS_ROOT
    saved_station_mod = station_mod.STATIONS_ROOT
    saved_beings = being_config.BEINGS_ROOT
    saved_ensure = tool_manager.ensure_standard
    saved_attach = provisioner._attach_custom_group
    saved_run = transporter_router._run_script
    saved_equip = transporter_router._equip_home_bundle
    try:
        transporter_router.STATIONS_ROOT = stations_root
        station_mod.STATIONS_ROOT = stations_root
        being_config.BEINGS_ROOT = beings_root
        tool_manager.ensure_standard = fake_ensure
        provisioner._attach_custom_group = lambda *a, **k: None
        transporter_router._run_script = fake_run_script

        # ── (a) pre-existing manifestless home + forced later failure ────────
        being_a = "w2-preexist"
        station_for(being_a)
        home_a = beings_root / being_a
        (home_a / "Memory").mkdir(parents=True, exist_ok=True)
        keep_a = home_a / "Memory" / "keep.txt"
        keep_a.write_bytes(b"precious-resident-bytes-DO-NOT-DELETE\n")
        sha_a = _sha256(keep_a)
        transporter_router._equip_home_bundle = _raise_equip
        holder["client"] = _mock_for(being_a)
        ra = _apply(being_a)
        transporter_router._equip_home_bundle = saved_equip
        survived_a = keep_a.is_file() and _sha256(keep_a) == sha_a
        _record("O01 pre-existing manifestless home -> 409 refusal (no adoption)",
                ra.status_code == 409, f"status={ra.status_code}")
        _record("O01b pre-existing home sentinel survives byte-identical",
                survived_a,
                "sentinel intact" if survived_a else "SENTINEL DESTROYED")
        _record("O01c refused move-in writes no manifest",
                not (beings_root / f"{being_a}.yaml").exists(), "no yaml")

        # ── (b) symlinked home (target exists) refused — SEC-003 ─────────────
        being_b = "w2-symlink"
        station_for(being_b)
        target = beings_root / "_elsewhere"
        (target / "Memory").mkdir(parents=True, exist_ok=True)
        keep_b = target / "Memory" / "keep.txt"
        keep_b.write_bytes(b"symlink-target-precious\n")
        sha_b = _sha256(keep_b)
        os.symlink(str(target), str(beings_root / being_b))
        holder["client"] = _mock_for(being_b)
        rb = _apply(being_b)
        link_intact = (beings_root / being_b).is_symlink() and \
            os.readlink(str(beings_root / being_b)) == str(target)
        _record("O02 symlinked home -> 409 refusal (SEC-003)",
                rb.status_code == 409, f"status={rb.status_code}")
        _record("O02b symlink + its target survive untouched",
                link_intact and keep_b.is_file() and _sha256(keep_b) == sha_b,
                "link+target intact")
        _record("O02c no manifest written through the symlink",
                not (beings_root / f"{being_b}.yaml").exists(), "no yaml")

        # ── (b2) DANGLING symlink refused — is_symlink() catches what exists()
        #        misses (proves the explicit is_symlink() clause is load-bearing)
        being_b2 = "w2-dangling"
        station_for(being_b2)
        os.symlink(str(beings_root / "_nonexistent"),
                   str(beings_root / being_b2))
        holder["client"] = _mock_for(being_b2)
        rb2 = _apply(being_b2)
        _record("O03 dangling symlink refused (exists()=False, is_symlink()=True)",
                rb2.status_code == 409, f"status={rb2.status_code}")

        # ── (c) apply-time race: home appears AFTER preflight, BEFORE register ─
        being_c = "w2-race"
        station_for(being_c)
        home_c = beings_root / being_c
        race = {"sha": None}

        class RacingMock(MoveInMock):
            """import_file lands the home + a sentinel as a side effect — a
            concurrent creator winning the window between preflight and
            _register_being."""
            def __init__(self, af_path: Path):
                super().__init__(af_path)

                def _racing_import(file=None, append_copy_suffix=None,
                                   name=None, timeout=None):
                    (home_c / "Memory").mkdir(parents=True, exist_ok=True)
                    k = home_c / "Memory" / "keep.txt"
                    k.write_bytes(b"raced-in-precious\n")
                    race["sha"] = _sha256(k)
                    return SimpleNamespace(agent_ids=["mock-aid"])

                self.agents.import_file = _racing_import

        transporter_router._equip_home_bundle = _raise_equip
        holder["client"] = RacingMock(
            stations_root / being_c / "out" / f"{being_c}-warmstart.af")
        rc = _apply(being_c)
        transporter_router._equip_home_bundle = saved_equip
        k_c = home_c / "Memory" / "keep.txt"
        raced_survived = (k_c.is_file() and race["sha"] is not None
                          and _sha256(k_c) == race["sha"])
        _record("O04 apply-time race -> refused (409), raced-in home not adopted",
                rc.status_code == 409, f"status={rc.status_code}")
        _record("O04b rollback removes ONLY what this call created — raced-in "
                "home survives byte-identical",
                raced_survived,
                "raced-in sentinel intact" if raced_survived
                else "RACED-IN CONTENT DESTROYED")

        # Finding 9 — a remove that leaves the home must be said, including
        # when the original failure is not an HTTPException.
        being_d = "w2-rmtree"
        station_for(being_d)

        def _leave_home(path, ignore_errors=False, **k):
            return

        saved_rmtree = shutil.rmtree
        shutil.rmtree = _leave_home
        transporter_router._equip_home_bundle = _raise_equip
        holder["client"] = _mock_for(being_d)
        try:
            rd = _apply(being_d)
        finally:
            shutil.rmtree = saved_rmtree
            transporter_router._equip_home_bundle = saved_equip
        home_left = (beings_root / being_d).is_dir()
        _record("K09 a remove that leaves the home does not become a "
                "pre-touch refusal, and the home is still there",
                home_left and rd.status_code >= 400
                and "refused before touching anything" not in rd.text
                and "forced equip failure" not in rd.text,
                f"status={rd.status_code} home_left={home_left} "
                f"body={rd.text[:160]!r}")
    finally:
        transporter_router.STATIONS_ROOT = saved_stations
        station_mod.STATIONS_ROOT = saved_station_mod
        being_config.BEINGS_ROOT = saved_beings
        tool_manager.ensure_standard = saved_ensure
        provisioner._attach_custom_group = saved_attach
        transporter_router._run_script = saved_run
        transporter_router._equip_home_bundle = saved_equip


# ── R-block — T2: server-side rehearsal freshness (handoff contract D.4) ─────
_REHEARSAL_N = [0]


def plant_rehearsal(root: Path, verdict: str = "pass",
                    sha: str | None = None, emit_record: bool = True) -> Path:
    """A rehearse report as the rehearse route writes it (verdicts + the
    warm-start hash only). sha None = the station's CURRENT warm-start.
    emit_record False leaves the station's emit reports alone (a test that
    ran the real emit route, or that wants none)."""
    _REHEARSAL_N[0] += 1
    af = next((root / "out").glob("*-warmstart.af"))
    rep = root / "reports" / f"rehearse-20261008T0000{_REHEARSAL_N[0]:02d}Z.json"
    rep.write_text(json.dumps({
        "ok": True, "step": "rehearse", "verdict": verdict,
        "warmstart_sha256": sha or _sha256(af)}), encoding="utf-8")
    if emit_record:
        plant_emit(root)
    return rep


def plant_emit(root: Path) -> Path:
    """O1-01: an emit report as the emit route writes it (hashes only) — this
    warm-start, built from the intermediate and the block drafts the station
    holds NOW. Move-in refuses a warm-start it cannot trace to those. Call
    after the station's intermediate and drafts are in place."""
    af = next((root / "out").glob("*-warmstart.af"))
    inter = root / "intermediate" / "intermediate.json"
    rep = root / "reports" / "emit-fixture.json"
    rep.write_text(json.dumps({
        "ok": True, "out_sha256": _sha256(af),
        "intermediate_sha256": _sha256(inter) if inter.is_file() else None,
        "blocks_sha256": transporter_router._blocks_sha256(root)}),
        encoding="utf-8")
    return rep


def run_r_block(tmp: Path) -> None:
    """T2 (RESIDENT_READINESS_REVIEW_2026-10-08 §5; CLAUDE_CODE_HANDOFF.md
    D.4): move-in refuses unless a rehearsal PASSED for the CURRENT warm-start
    sha256. The one-card flow always rehearses before its pause, so a normal
    crossing is unchanged; this closes the Advanced surface's hole (MOVE IN
    typed against a never-rehearsed or since-re-emitted file).
      R01 no rehearse report -> 409 rehearsal-stale; nothing imported, no
          home, no manifest, no lease file left behind
      R02 a passing rehearsal of a DIFFERENT warm-start (re-emitted since)
          -> 409
      R03 a FAILED rehearsal of this warm-start (a corrupt report beside it
          is skipped, never a crash) -> 409
      R04 the move-in PLAN says the same before the gate: not ready, the
          problem leads with rehearsal-stale; a passing rehearsal of this
          exact file clears it
      R05 a passing rehearsal of this exact warm-start -> the move-in
          proceeds (200, verdict pass)
      R06 the warm-start changes between the pre-flight and the step guard
          (an emit finishing in that window) -> 409 under the guard, nothing
          imported, nothing left behind
      R07 the refusal names no hash, path or report file"""
    sys.path.insert(0, str(REPO / "scripts"))
    import station as station_mod
    import being_config
    import tool_manager
    import provisioner
    import turn_lease
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    stations_root = tmp / "stations"
    beings_root = tmp / "beings"
    beings_root.mkdir(parents=True, exist_ok=True)

    def fake_ensure(client, agent_id, name, ident, *, created_tool_ids=None):
        return {"status": "ok", "name": name,
                "results": [dict(r) for r in GOOD_ROWS]}

    def fake_run_script(argv, *, with_stderr=False, pass_fds=()):
        s = " ".join(str(a) for a in argv)
        if "apply_capabilities" in s:
            return (0, "")
        if "export_af_snapshot" in s:
            fresh = tmp / "fresh-export.af"
            fresh.write_text("{}", encoding="utf-8")
            return (0, f"output: {fresh}\n", "")
        if "snapshot_create" in s:
            return (0, "snapshot_id: snap-0001\ndirectory: dir\n"
                       "verification: ok\n", "")
        raise AssertionError(f"unexpected script call: {s}")

    holder: dict = {"client": None}
    app = FastAPI()
    app.include_router(
        transporter_router.create_transporter_router(
            get_client=lambda: holder["client"]),
        prefix="/api/transporter")
    tc = TestClient(app, raise_server_exceptions=False)
    P = "/api/transporter"

    inter = build_intermediate()
    af_src = emit(tmp, inter, build_donor(), tag="r")
    imports: list[str] = []

    def station_for(being: str) -> Path:
        root = stations_root / being
        for sub in ("out", "intermediate", "reports", "donor",
                    "blocks", "source"):
            (root / sub).mkdir(parents=True, exist_ok=True)
        # A proper being system head, so the plan's only possible problem
        # here is the one under test (MOVE-IN-PATH-01 refuses an empty head).
        doc = json.loads(af_src.read_text(encoding="utf-8"))
        doc["agents"][0]["system"] = f"You are {being}, a being in the Hearth."
        (root / "out" / f"{being}-warmstart.af").write_text(
            json.dumps(doc), encoding="utf-8")
        (root / "intermediate" / "intermediate.json").write_text(
            json.dumps(inter), encoding="utf-8")
        return root

    def mock_for(being: str) -> MoveInMock:
        mk = MoveInMock(stations_root / being / "out"
                        / f"{being}-warmstart.af")
        real_import = mk.agents.import_file

        def counted(file=None, append_copy_suffix=None, name=None,
                    timeout=None):
            imports.append(being)
            return real_import(file=file,
                               append_copy_suffix=append_copy_suffix,
                               name=name)
        mk.agents.import_file = counted
        holder["client"] = mk
        return mk

    def apply(being: str):
        return tc.post(f"{P}/stations/{being}/movein/apply",
                       json={"confirm_phrase": f"MOVE IN {being}"})

    def untouched(being: str) -> bool:
        return (being not in imports
                and not (beings_root / f"{being}.yaml").exists()
                and not (beings_root / being).exists()
                and not turn_lease._lease_path(being).exists())

    STALE = "rehearsal-stale"
    saved = (transporter_router.STATIONS_ROOT, station_mod.STATIONS_ROOT,
             being_config.BEINGS_ROOT, tool_manager.ensure_standard,
             provisioner._attach_custom_group, transporter_router._run_script,
             being_config.lifecycle_lock)
    refusals: list[str] = []
    try:
        transporter_router.STATIONS_ROOT = stations_root
        station_mod.STATIONS_ROOT = stations_root
        being_config.BEINGS_ROOT = beings_root
        tool_manager.ensure_standard = fake_ensure
        provisioner._attach_custom_group = lambda *a, **k: None
        transporter_router._run_script = fake_run_script

        b = "r-never"
        station_for(b)
        mock_for(b)
        r = apply(b)
        refusals.append(r.text)
        _record("R01 never rehearsed -> 409 rehearsal-stale; nothing "
                "imported, no home / manifest / lease left",
                r.status_code == 409 and STALE in r.text and untouched(b),
                f"status={r.status_code} {r.text[:140]} untouched="
                f"{untouched(b)}")

        b = "r-other-file"
        root = station_for(b)
        plant_rehearsal(root, "pass", sha="0" * 64)
        mock_for(b)
        r = apply(b)
        refusals.append(r.text)
        _record("R02 a passing rehearsal of a DIFFERENT warm-start -> 409",
                r.status_code == 409 and STALE in r.text and untouched(b),
                f"status={r.status_code} {r.text[:140]}")

        b = "r-failed"
        root = station_for(b)
        plant_rehearsal(root, "fail")
        (root / "reports" / "rehearse-20261008T999999Z.json").write_text(
            "{corrupt", encoding="utf-8")
        mock_for(b)
        r = apply(b)
        refusals.append(r.text)
        _record("R03 a FAILED rehearsal of this warm-start (+ a corrupt "
                "report, skipped) -> 409, never a crash",
                r.status_code == 409 and STALE in r.text and untouched(b),
                f"status={r.status_code} {r.text[:140]}")

        b = "r-plan"
        root = station_for(b)
        mock_for(b)
        p1 = tc.post(f"{P}/stations/{b}/movein/plan").json()
        plant_rehearsal(root, "pass")
        p2 = tc.post(f"{P}/stations/{b}/movein/plan").json()
        _record("R04 the plan says it first (not ready, problem leads with "
                "rehearsal-stale); a passing rehearsal of this file clears it",
                p1.get("ready") is False
                and any(p.startswith(STALE) for p in p1.get("problems", []))
                and p2.get("ready") is True
                and not any(STALE in p for p in p2.get("problems", [])),
                f"p1={p1.get('problems')} p2={p2.get('problems')}")

        b = "r-fresh"
        root = station_for(b)
        plant_rehearsal(root, "fail")
        plant_rehearsal(root, "pass")
        mock_for(b)
        r = apply(b)
        j = r.json() if r.status_code == 200 else {}
        _record("R05 a passing rehearsal of this exact warm-start -> the "
                "move-in proceeds (200, verdict pass)",
                r.status_code == 200 and j.get("verdict") == "pass"
                and b in imports,
                f"status={r.status_code} {r.text[:160]}")

        b = "r-raced"
        root = station_for(b)
        plant_rehearsal(root, "pass")
        mock_for(b)
        af = root / "out" / f"{b}-warmstart.af"
        real_lock = saved[6]

        def racing_lock(name, root_):
            # An emit finishing between the pre-flight and the step guard.
            af.write_text(af.read_text(encoding="utf-8") + "\n",
                          encoding="utf-8")
            return real_lock(name, root_)

        being_config.lifecycle_lock = racing_lock
        try:
            r = apply(b)
        finally:
            being_config.lifecycle_lock = real_lock
        refusals.append(r.text)
        _record("R06 warm-start changed between pre-flight and the step "
                "guard -> 409 under the guard, nothing imported or left",
                r.status_code == 409 and STALE in r.text and untouched(b),
                f"status={r.status_code} {r.text[:140]} untouched="
                f"{untouched(b)}")

        leaked = [t for t in refusals
                  if re.search(r"[0-9a-f]{40,}", t) or "rehearse-2026" in t
                  or "/" in json.loads(t).get("detail", "").replace(
                      "rehearsal-stale", "")]
        _record("R07 the refusals name no hash, path or report file",
                len(refusals) == 4 and not leaked, f"leaked={leaked}")
    finally:
        (transporter_router.STATIONS_ROOT, station_mod.STATIONS_ROOT,
         being_config.BEINGS_ROOT, tool_manager.ensure_standard,
         provisioner._attach_custom_group, transporter_router._run_script,
         being_config.lifecycle_lock) = saved


# ── B-block — O1-01: a warm-start is only as current as what it was built from
def run_built_from_block(tmp: Path) -> None:
    """O1-01 (final-readiness audit 2026-10-11): a station prepared ahead used
    to move in its OLD warm-start after the history was parsed again or the
    identity blocks were edited — every row green. The emit report records the
    intermediate's hash and the block drafts' hash; move-in's plan and apply
    compare both with what the station holds now. The warm-starts here come
    from the REAL emit route (its own report), never a planted emit record.
      B01 emit, rehearse -> the plan is ready, the emit plan says not stale,
          and the emit report carries the drafts' hash
      B02 a block draft saved after the emit -> the plan refuses (problem
          leads with warmstart-stale), the emit plan says stale, the apply is
          a 409 and nothing is imported or left behind
      B03 emit again + rehearse -> ready again
      B04 the history parsed again (the intermediate rewritten) -> refused
          the same way, plan and apply
      B05 no emit report at all (a hand-run emit) -> refused: nothing shows
          what the warm-start was built from
      B06 an emit report from before the drafts' hash was recorded -> refused
      B07 a block draft saved between the pre-flight and the step guard ->
          409 under the guard, nothing imported or left behind
      B08 the refusals name no hash, path or report file"""
    sys.path.insert(0, str(REPO / "scripts"))
    import station as station_mod
    import being_config
    import turn_lease
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    stations_root = tmp / "stations"
    beings_root = tmp / "beings"
    beings_root.mkdir(parents=True, exist_ok=True)
    imports: list[str] = []

    def _no_import(**_kw):
        imports.append("import")
        raise AssertionError("a stale warm-start reached the import")

    holder: dict = {"client": SimpleNamespace(agents=SimpleNamespace(
        list=lambda name=None, limit=None: [], import_file=_no_import))}
    app = FastAPI()
    app.include_router(
        transporter_router.create_transporter_router(
            get_client=lambda: holder["client"]),
        prefix="/api/transporter")
    tc = TestClient(app, raise_server_exceptions=False)
    P = "/api/transporter"
    b = "built-from-01"
    STALE = transporter_router.WARMSTART_STALE

    def plan() -> dict:
        return tc.post(f"{P}/stations/{b}/movein/plan").json()

    def emit_plan() -> dict:
        return tc.post(f"{P}/stations/{b}/emit/plan", json={}).json()

    def apply():
        return tc.post(f"{P}/stations/{b}/movein/apply",
                       json={"confirm_phrase": f"MOVE IN {b}"})

    def emit_and_rehearse() -> dict:
        r = tc.post(f"{P}/stations/{b}/emit/apply",
                    json={"confirm_phrase": f"EMIT {b}"})
        assert r.status_code == 200, f"emit failed: {r.text[:200]}"
        plant_rehearsal(root, emit_record=False)
        return r.json()

    def stale(p: dict) -> bool:
        return (p.get("ready") is False
                and any(x.startswith(STALE) for x in p.get("problems", [])))

    def untouched() -> bool:
        return (not imports
                and not (beings_root / f"{b}.yaml").exists()
                and not (beings_root / b).exists()
                and not turn_lease._lease_path(b).exists())

    saved = (transporter_router.STATIONS_ROOT, station_mod.STATIONS_ROOT,
             being_config.BEINGS_ROOT, being_config.lifecycle_lock)
    refusals: list[str] = []
    try:
        transporter_router.STATIONS_ROOT = stations_root
        station_mod.STATIONS_ROOT = stations_root
        being_config.BEINGS_ROOT = beings_root

        r = tc.post(f"{P}/stations/create", json={"being": b})
        assert r.status_code == 200, "station create failed"
        root = stations_root / b
        inter = build_intermediate()
        inter_path = root / "intermediate" / "intermediate.json"
        inter_path.write_text(json.dumps(inter), encoding="utf-8")
        donor = build_donor()
        donor["agents"][0]["system"] = f"You are {b}, a being in the Hearth."
        (root / "donor" / "fresh.af").write_text(json.dumps(donor),
                                                 encoding="utf-8")

        e1 = emit_and_rehearse()
        rep = json.loads((root / "reports" / e1["report_file"]).read_text(
            encoding="utf-8"))
        p1, ep1 = plan(), emit_plan()
        _record("B01 emit + rehearse -> plan ready, emit plan not stale, "
                "the emit report carries the drafts' hash",
                p1.get("ready") is True and ep1.get("warmstart_stale") is False
                and re.fullmatch(r"[0-9a-f]{64}",
                                 rep.get("blocks_sha256") or "") is not None,
                f"problems={p1.get('problems')} "
                f"stale={ep1.get('warmstart_stale')}")

        r = tc.put(f"{P}/stations/{b}/blocks/persona",
                   json={"text": "a later draft of the persona"})
        assert r.status_code == 200, "block save failed"
        p2, ep2, a2 = plan(), emit_plan(), apply()
        refusals.append(a2.text)
        _record("B02 a block draft saved after the emit -> plan refuses "
                "(warmstart-stale), emit plan says stale, apply 409, nothing "
                "imported or left",
                stale(p2) and ep2.get("warmstart_stale") is True
                and a2.status_code == 409 and STALE in a2.text
                and "history or the identity blocks changed" in a2.text
                and untouched(),
                f"problems={p2.get('problems')} apply={a2.status_code} "
                f"{a2.text[:120]}")

        emit_and_rehearse()
        p3, ep3 = plan(), emit_plan()
        _record("B03 emit again + rehearse -> ready again",
                p3.get("ready") is True
                and ep3.get("warmstart_stale") is False,
                f"problems={p3.get('problems')}")

        # B03b/c (D6): the donor this warm-start was built from is replaced
        # in donor/ (a donor provisioned again) — the emit report's
        # donor_sha256 no longer matches the station's donor.
        donor_path = root / "donor" / "fresh.af"
        donor_before = donor_path.read_text(encoding="utf-8")
        donor_path.write_text(donor_before + "\n", encoding="utf-8")
        p3b, ep3b, a3b = plan(), emit_plan(), apply()
        refusals.append(a3b.text)
        _record("B03b the station's donor replaced after the emit -> refused "
                "(warmstart-stale: plan, emit plan, apply 409), nothing "
                "imported or left",
                stale(p3b) and ep3b.get("warmstart_stale") is True
                and a3b.status_code == 409 and STALE in a3b.text
                and "donor was provisioned again" in a3b.text and untouched(),
                f"problems={p3b.get('problems')} apply={a3b.status_code}")
        emit_and_rehearse()
        p3c, ep3c = plan(), emit_plan()
        _record("B03c emit again from the new donor + rehearse -> ready again "
                "(the remedy the card runs works)",
                p3c.get("ready") is True
                and ep3c.get("warmstart_stale") is False,
                f"problems={p3c.get('problems')}")

        later = json.loads(inter_path.read_text(encoding="utf-8"))
        later["turns"][-1]["text"] += " (a later export)"
        inter_path.write_text(json.dumps(later), encoding="utf-8")
        p4, ep4, a4 = plan(), emit_plan(), apply()
        refusals.append(a4.text)
        _record("B04 the history parsed again after the emit -> refused the "
                "same way (plan, emit plan, apply 409)",
                stale(p4) and ep4.get("warmstart_stale") is True
                and a4.status_code == 409 and STALE in a4.text
                and untouched(),
                f"problems={p4.get('problems')} apply={a4.status_code}")

        emit_and_rehearse()
        kept = {q.name: q.read_text(encoding="utf-8")
                for q in (root / "reports").glob("emit-*.json")}
        for q in (root / "reports").glob("emit-*.json"):
            q.unlink()
        p5, ep5, a5 = plan(), emit_plan(), apply()
        refusals.append(a5.text)
        _record("B05 no emit report (a hand-run emit) -> refused: nothing "
                "shows what the warm-start was built from",
                stale(p5) and ep5.get("warmstart_stale") is True
                and a5.status_code == 409 and "no record" in a5.text
                and untouched(),
                f"problems={p5.get('problems')} apply={a5.status_code}")

        newest = sorted(kept)[-1]
        old = json.loads(kept[newest])
        old.pop("blocks_sha256", None)
        (root / "reports" / newest).write_text(json.dumps(old),
                                               encoding="utf-8")
        p6, a6 = plan(), apply()
        refusals.append(a6.text)
        _record("B06 an emit report without the drafts' hash -> refused",
                stale(p6) and a6.status_code == 409 and STALE in a6.text
                and untouched(),
                f"problems={p6.get('problems')} apply={a6.status_code}")
        (root / "reports" / newest).write_text(kept[newest], encoding="utf-8")

        ready7 = plan().get("ready")
        real_lock = saved[3]

        def racing_lock(name, root_):
            # A block save landing between the pre-flight and the step guard.
            (root / "blocks" / "human.md").write_text(
                "a draft saved while the move-in was starting",
                encoding="utf-8")
            return real_lock(name, root_)

        being_config.lifecycle_lock = racing_lock
        try:
            a7 = apply()
        finally:
            being_config.lifecycle_lock = real_lock
        refusals.append(a7.text)
        _record("B07 a block draft saved between the pre-flight and the step "
                "guard -> 409 under the guard, nothing imported or left",
                ready7 is True and a7.status_code == 409 and STALE in a7.text
                and untouched(),
                f"ready_before={ready7} apply={a7.status_code} "
                f"{a7.text[:120]} untouched={untouched()}")

        leaked = [t for t in refusals
                  if re.search(r"[0-9a-f]{40,}", t) or "emit-2026" in t
                  or "/" in json.loads(t).get("detail", "")]
        _record("B08 the refusals name no hash, path or report file",
                len(refusals) == 6 and not leaked, f"leaked={leaked}")

        # B09–B13 (review fix, Grok W1a #1): a station prepared from one
        # export, then given a fresher one that was never parsed. Every other
        # gate is green on the earlier history; the plan and the apply refuse.
        def parsed_at(when: float) -> None:
            doc = json.loads(inter_path.read_text(encoding="utf-8"))
            doc.setdefault("source", {})["extracted_at"] = (
                datetime.fromtimestamp(when, tz=timezone.utc).isoformat())
            inter_path.write_text(json.dumps(doc), encoding="utf-8")

        def add_export(name: str, when: float) -> None:
            q = root / "source" / name
            q.write_text("[]", encoding="utf-8")
            os.utime(q, (when, when))

        def held_back() -> list:
            return (tc.get(f"{P}/stations/{b}").json()["intermediate"]
                    .get("exports_since_parse"))

        t0 = time.time() - 86_400
        add_export("chats-2026-10-10.json", t0 - 60)
        parsed_at(t0)
        emit_and_rehearse()
        p9 = plan()
        _record("B09 one export, parsed, built, rehearsed -> ready; nothing "
                "is held back",
                p9.get("ready") is True and held_back() == [],
                f"problems={p9.get('problems')} held={held_back()}")

        add_export("chats-2026-10-11.json", t0 + 3600)
        p10, a10 = plan(), apply()
        d10 = json.loads(a10.text).get("detail", "")
        _record("B10 a fresher export added and never parsed -> the plan "
                "refuses naming it, the apply is a 409, nothing imported or "
                "left, and the station's status names it",
                p10.get("ready") is False
                and any("chats-2026-10-11.json" in x and "added after" in x
                        for x in p10.get("problems", []))
                and not any(x.startswith(STALE) for x in p10["problems"])
                and a10.status_code == 409
                and "chats-2026-10-11.json" in d10
                and "chats-2026-10-10.json" not in d10 and "/" not in d10
                and held_back() == ["chats-2026-10-11.json"] and untouched(),
                f"problems={p10.get('problems')} apply={a10.status_code} "
                f"{d10[:160]} held={held_back()}")

        emit_and_rehearse()
        p11, a11 = plan(), apply()
        _record("B11 building and rehearsing again (which rewrites the "
                "history file) does not make the unparsed export go away",
                p11.get("ready") is False and a11.status_code == 409
                and "chats-2026-10-11.json" in a11.text and untouched(),
                f"problems={p11.get('problems')} apply={a11.status_code}")

        parsed_at(t0 + 7200)
        emit_and_rehearse()
        p12 = plan()
        _record("B12 a parse made after both exports were in the station -> "
                "ready again (the way forward the card names)",
                p12.get("ready") is True and held_back() == [],
                f"problems={p12.get('problems')} held={held_back()}")

        doc13 = json.loads(inter_path.read_text(encoding="utf-8"))
        doc13["source"].pop("extracted_at", None)
        inter_path.write_text(json.dumps(doc13), encoding="utf-8")
        _record("B13 several exports and no readable parse time -> every "
                "export is held back (fails closed); one export is never held",
                station_mod.exports_since_parse(root)
                == ["chats-2026-10-10.json", "chats-2026-10-11.json"]
                and (root / "source" / "chats-2026-10-11.json").unlink() is None
                and station_mod.exports_since_parse(root) == [],
                f"held={station_mod.exports_since_parse(root)}")
        # B14–B16 (Kimi M5): an export uploaded WHILE a parse is running. The
        # parse time used to be stamped when the parse finished, so the
        # upload was older than the stamp and no surface ever named it. The
        # real parse route and the real front end; the "upload" lands inside
        # the parse, just before the front end is started.
        export_a = root / "source" / "chats-2026-10-10.json"
        export_a.write_text(json.dumps([{"title": "Synthetic", "chat": {
            "title": "Synthetic", "history": {"currentId": "m2", "messages": {
                "m1": {"id": "m1", "parentId": None, "childrenIds": ["m2"],
                       "role": "user", "content": "a question",
                       "timestamp": 1700000000},
                "m2": {"id": "m2", "parentId": "m1", "childrenIds": [],
                       "role": "assistant", "model": "qwen3:32b",
                       "content": "an answer", "timestamp": 1700000010}}}}}]),
            encoding="utf-8")
        os.utime(export_a, (t0 - 60, t0 - 60))
        real_run = transporter_router._run
        seen = {}

        def run_with_an_upload_landing(argv):
            seen["argv"] = list(argv)
            (root / "source" / "chats-mid-parse.json").write_text(
                "[]", encoding="utf-8")          # mtime: now, mid-parse
            time.sleep(0.05)
            return real_run(argv)

        asked_from = datetime.now(timezone.utc)
        transporter_router._run = run_with_an_upload_landing
        try:
            r14 = tc.post(f"{P}/stations/{b}/parse", json={
                "source_file": "chats-2026-10-10.json", "provider": "openwebui"})
        finally:
            transporter_router._run = real_run
        argv14 = seen.get("argv") or []
        handed = (argv14[argv14.index("--parse-started-at") + 1]
                  if "--parse-started-at" in argv14 else "")
        stamped = (json.loads(inter_path.read_text(encoding="utf-8"))
                   .get("source") or {}).get("extracted_at")
        _record("B14 the parse route takes the time BEFORE it runs the parse "
                "and the front end writes exactly that into the history file",
                r14.status_code == 200 and bool(handed) and stamped == handed
                and asked_from <= datetime.fromisoformat(handed)
                and datetime.fromisoformat(handed).timestamp()
                < (root / "source" / "chats-mid-parse.json").stat().st_mtime,
                f"status={r14.status_code} {r14.text[:160]} handed={handed!r} "
                f"stamped={stamped!r}")
        p15, a15 = plan(), apply()
        _record("B15 the export that landed while the parse ran is named by "
                "the status and by the plan, and the apply is a 409 with "
                "nothing touched; the export that was parsed is not named",
                held_back() == ["chats-mid-parse.json"]
                and p15.get("ready") is False
                and any("chats-mid-parse.json" in x and "added after" in x
                        for x in p15.get("problems", []))
                and "chats-2026-10-10.json" not in " ".join(p15["problems"])
                and a15.status_code == 409 and untouched(),
                f"held={held_back()} problems={p15.get('problems')} "
                f"apply={a15.status_code}")
        import frontend_chatgpt
        doc16, _ = frontend_chatgpt.build_intermediate(
            [], being=b, export_label="x.json", window=30,
            remainder="present-not-in-context", fallback="ollama/x",
            extra_map={}, memory_blocks={},
            extracted_at="2026-10-11T08:00:00+00:00")
        import contextlib as _ctx
        import io as _io
        with _ctx.redirect_stdout(_io.StringIO()) as _buf16:
            _rc16 = frontend_chatgpt.selftest()
        _record("B16b the ChatGPT front end's own selftest passes (F-T3/F-T4: "
                "foreign shapes are counted, never fatal; analysis-channel "
                "text is dropped)",
                _rc16 == 0, _buf16.getvalue().strip()[:300])
        src16 = Path(frontend_chatgpt.__file__).read_text(encoding="utf-8")
        _record("B16 the ChatGPT front end has the same shape: the time it is "
                "given is the time it records, taken before the export is read",
                doc16["source"]["extracted_at"] == "2026-10-11T08:00:00+00:00"
                and src16.index("parse_started_at = (args.parse_started_at")
                < src16.index("with open(args.export"),
                f"got={doc16['source'].get('extracted_at')!r}")
    finally:
        (transporter_router.STATIONS_ROOT, station_mod.STATIONS_ROOT,
         being_config.BEINGS_ROOT, being_config.lifecycle_lock) = saved


# ── LT-block — O1-03: long turns left out of live memory are counted and said
def run_long_turn_block(tmp: Path) -> None:
    """O1-03 (final-readiness audit 2026-10-11): a turn over 8,000 characters
    never rides in live memory, and the pause could still say "the whole
    imported history rides in live memory" (it compared a count that included
    the system message with the number of turns).
      LT01 the plan's fit counts turns alone (live_turns) and the long turns
           left out of the recent stretch, read from the warm-start itself
      LT02 a history with no long turn reports none left out
      LT03 the cap the router states is the engine's own default
      LT04 the move-in plan warns in plain words, with the count and the cap;
           a warm-start with nothing left out gets no such warning
      LT05 an unreadable warm-start reports unknown, never zero"""
    sys.path.insert(0, str(REPO / "scripts"))
    import station as station_mod
    import being_config
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    af_long = emit(tmp, build_intermediate(), build_donor(), tag="lt")
    fit = transporter_router._live_tail_fit(af_long, 32768)
    _record("LT01 fit counts the turns that ride live and the long turns "
            "left out of the recent stretch",
            fit.get("live_turns") == len(EXPECTED_LIVE)
            and fit.get("live_messages") == len(EXPECTED_LIVE) + 1
            and fit.get("long_turns_left_out") == len(OVERSIZE),
            f"fit={ {k: fit.get(k) for k in ('live_turns', 'live_messages', 'long_turns_left_out')} }")

    short = build_intermediate()
    for t in short["turns"]:
        t["text"] = t["text"][:40]
    af_short = emit(tmp, short, build_donor(), tag="lt-short")
    fit_short = transporter_router._live_tail_fit(af_short, 32768)
    _record("LT02 no long turn -> none left out; the live stretch is the "
            "window's worth of turns",
            fit_short.get("long_turns_left_out") == 0
            and fit_short.get("live_turns") == WINDOW,
            f"fit={ {k: fit_short.get(k) for k in ('live_turns', 'long_turns_left_out')} }")

    src = (TRANSPORTER / "backend_af.py").read_text(encoding="utf-8")
    m = re.search(r'"--max-live-turn-chars",\s*type=int,\s*default=(\d+)', src)
    _record("LT03 with no live budget the cap the router states is the "
            "engine's own default",
            bool(m) and int(m.group(1)) == transporter_router.LIVE_TURN_CHAR_CAP
            and transporter_router._live_turn_char_cap(None)
            == transporter_router.LIVE_TURN_CHAR_CAP,
            f"engine={m.group(1) if m else None} "
            f"router={transporter_router.LIVE_TURN_CHAR_CAP}")

    # LT03b/c (review fix, Grok W1a #2): the cap follows the live budget, so
    # an ordinary long turn rides live on a 110K or 200K arrival.
    cap = transporter_router._live_turn_char_cap
    _record("LT03b the cap is scaled to the live budget (55,000 on a 110K "
            "window, 100,000 on a 200K one) and never falls below the "
            "engine's default",
            cap(55_000) == 55_000 and cap(100_000) == 100_000
            and cap(4_000) == 8_000 and cap(0) == 8_000 and cap(True) == 8_000
            and cap("55000") == 8_000,
            f"caps={[cap(55_000), cap(100_000), cap(4_000), cap(0)]}")
    af_scaled = emit(tmp, build_intermediate(), build_donor(), tag="lt-scaled",
                     extra=("--max-live-window-tokens", "55000",
                            "--max-live-turn-chars", str(cap(55_000))))
    fit_scaled = transporter_router._live_tail_fit(af_scaled, 110_000)
    _record("LT03c built under the scaled cap, the two 9,000-character turns "
            "ride live — no holes (they are left out under the default)",
            fit_scaled.get("long_turns_left_out") == 0
            and fit_scaled.get("live_turns") == WINDOW
            and fit.get("long_turns_left_out") == len(OVERSIZE),
            f"scaled={ {k: fit_scaled.get(k) for k in ('live_turns', 'long_turns_left_out')} }")

    stations_root = tmp / "stations"
    beings_root = tmp / "beings"
    beings_root.mkdir(parents=True, exist_ok=True)
    holder: dict = {"client": SimpleNamespace(
        agents=SimpleNamespace(list=lambda name=None, limit=None: []))}
    app = FastAPI()
    app.include_router(
        transporter_router.create_transporter_router(
            get_client=lambda: holder["client"]),
        prefix="/api/transporter")
    tc = TestClient(app)
    P = "/api/transporter"

    def station_with(being: str, af_src: Path, inter: dict) -> dict:
        r = tc.post(f"{P}/stations/create", json={"being": being})
        assert r.status_code == 200, f"station create failed for {being}"
        root = stations_root / being
        doc = json.loads(af_src.read_text(encoding="utf-8"))
        doc["agents"][0]["system"] = f"You are {being}, a being in the Hearth."
        (root / "out" / f"{being}-warmstart.af").write_text(
            json.dumps(doc), encoding="utf-8")
        (root / "intermediate" / "intermediate.json").write_text(
            json.dumps(inter), encoding="utf-8")
        plant_rehearsal(root)
        return tc.post(f"{P}/stations/{being}/movein/plan").json()

    saved = (transporter_router.STATIONS_ROOT, station_mod.STATIONS_ROOT,
             being_config.BEINGS_ROOT)
    try:
        transporter_router.STATIONS_ROOT = stations_root
        station_mod.STATIONS_ROOT = stations_root
        being_config.BEINGS_ROOT = beings_root
        p_long = station_with("long-turn-01", af_long, build_intermediate())
        p_short = station_with("long-turn-02", af_short, short)
        said = [w for w in p_long.get("warnings", [])
                if "left out of live memory" in w]
        _record("LT04 the plan warns with the count and the cap in plain "
                "words; nothing left out -> no such warning; no turn text",
                p_long.get("ready") is True and len(said) == 1
                and said[0].startswith(f"{len(OVERSIZE)} long turns")
                and "8,000 characters" in said[0]
                and p_long["fit"]["long_turns_left_out"] == len(OVERSIZE)
                and not any("left out of live memory" in w
                            for w in p_short.get("warnings", []))
                and p_short["fit"]["long_turns_left_out"] == 0
                and "xxxx" not in json.dumps(p_long),
                f"long={said} short={p_short.get('warnings')}")
        # LT04b: the cap said is the one the warm-start was BUILT under (its
        # emit record), not a fixed number.
        rec_p = sorted((stations_root / "long-turn-01" / "reports")
                       .glob("emit-*.json"))[-1]
        rec = json.loads(rec_p.read_text(encoding="utf-8"))
        rec["live_turn_char_cap"] = 55_000
        rec_p.write_text(json.dumps(rec), encoding="utf-8")
        said_b = [w for w in tc.post(f"{P}/stations/long-turn-01/movein/plan")
                  .json().get("warnings", []) if "left out of live memory" in w]
        _record("LT04b the plan states the cap the warm-start was built "
                "under, read from its emit record",
                len(said_b) == 1 and "55,000 characters" in said_b[0]
                and "8,000" not in said_b[0], f"said={said_b}")
    finally:
        (transporter_router.STATIONS_ROOT, station_mod.STATIONS_ROOT,
         being_config.BEINGS_ROOT) = saved

    # O1-07 — the message ceiling is known from the parsed history.
    C = transporter_router._VERIFY_CEILING
    over = transporter_router._over_message_ceiling
    _record("LT06 (O1-07) the too-long verdict: every turn counts on the "
            "default tier, only the recent window on the archival tier; "
            "unknown counts are not a verdict",
            over({"turns": C, "window": 30,
                  "remainder": "present-not-in-context"}) is True
            and over({"turns": C - 1, "window": 30,
                      "remainder": "present-not-in-context"}) is True
            and over({"turns": C - 500, "window": 30,
                      "remainder": "present-not-in-context"}) is False
            and over({"turns": C * 3, "window": 30,
                      "remainder": "archival"}) is False
            and over({"present": False}) is False
            and over({"present": True, "valid": False}) is False,
            f"ceiling={C}")
    saved7 = (transporter_router.STATIONS_ROOT, station_mod.STATIONS_ROOT)
    try:
        transporter_router.STATIONS_ROOT = stations_root
        station_mod.STATIONS_ROOT = stations_root
        st7 = tc.get(f"{P}/stations/long-turn-01").json()
    finally:
        transporter_router.STATIONS_ROOT, station_mod.STATIONS_ROOT = saved7
    _record("LT07 (O1-07) station status states the ceiling and the verdict",
            st7.get("message_ceiling") == C
            and st7.get("over_message_ceiling") is False,
            f"ceiling={st7.get('message_ceiling')} "
            f"over={st7.get('over_message_ceiling')}")

    bad = tmp / "not-json.af"
    bad.write_text("{nope", encoding="utf-8")
    fit_bad = transporter_router._live_tail_fit(bad, 32768)
    _record("LT05 an unreadable warm-start reports unknown, never zero",
            fit_bad.get("long_turns_left_out") is None
            and fit_bad.get("live_turns") is None
            and transporter_router._left_out_warning(1).startswith(
                "1 long turn from the recent stretch was left out"),
            f"fit={fit_bad}")


# ── F-block — T8: the card's fix tables cover the router's reasons ──────────
def run_f_block(tmp: Path) -> None:
    """T8 (RESIDENT_READINESS_REVIEW_2026-10-08 §5): the console's restore-fix
    table lacked two reasons the router produces (snapshot-incomplete,
    restore-point-error), so the card showed no fix-action for them. A static
    read of the two sources (no browser; verdictFixText looks restore reasons
    up by PREFIX):
      F01 every restore-point reason the router passes to _rp_fail has a
          RESTORE_FIX row that is its prefix
      F02 every verdict_reason token has a VERDICT_FIX row
      F03 the pre-flight refusal token (rehearsal-stale, T2) has a
          MOVEIN_REFUSAL_FIX row
      F04 (fix round 3, Grok 2) the model-apply-failed fix-action, on the
          card and in the runbook row, tells swap-failed from window-failed
          and never calls a being whose model already changed "on the local
          default"
      F05 (fix round 3, Grok LOW 1) the plan's window-fit row calls a
          derived window "the derived window", not "the model's default"
      F06 (fix round 4, Codex confirm 3 finding 2) CONTEXT is offered for
          window-failed only — the card, the runbook row and the move-in log
          send temperature-failed / manifest-failed to the same-model apply
      F07 (fix round 5, Codex confirm 4 finding 2) the card and the runbook
          row promise a failure answer only for a window or temperature
          cause, and name the record-only exception ('Model changed' with
          'Manifest recorded' no -> apply the same model again)
      F08 (fix round 6, Grok post-landing finding 3) the runbook row's
          window-failed description names RegistryUnavailable,
          RegistryRowMissing and RegistryWindowInvalid, and points the
          answered-but-unusable cases at the provider row and its maximum\""""
    router_src = (TRANSPORTER / "transporter_router.py").read_text(
        encoding="utf-8")
    console = (TRANSPORTER / "transporter-console.html").read_text(
        encoding="utf-8")

    def table_keys(name: str) -> list[str]:
        m = re.search(r"const " + name + r" = \{(.*?)\n\};", console, re.S)
        return (re.findall(r'^\s*"([a-z][a-z-]*)"\s*:', m.group(1), re.M)
                if m else [])

    reasons = sorted(set(re.findall(r'_rp_fail\(\s*f?"([a-z][a-z-]*)',
                                    router_src)))
    restore_keys = table_keys("RESTORE_FIX")
    missing = [r for r in reasons
               if not any(r.startswith(k) for k in restore_keys)]
    _record("F01 every restore-point reason the router can produce has a "
            "RESTORE_FIX row",
            len(reasons) >= 7 and not missing,
            f"reasons={reasons} missing={missing}")

    # \b: the verdict list is `failed`, not the rollback's `rollback_failed`.
    verdicts = sorted(set(re.findall(r'\bfailed\.append\("([a-z][a-z-]*)"\)',
                                     router_src)))
    vkeys = table_keys("VERDICT_FIX")
    _record("F02 every verdict_reason token has a VERDICT_FIX row",
            len(verdicts) == 5 and all(v in vkeys for v in verdicts),
            f"verdicts={verdicts} keys={vkeys}")

    _record("F03 the rehearsal-stale and warmstart-stale refusals each have "
            "a MOVEIN_REFUSAL_FIX row",
            transporter_router.REHEARSAL_STALE
            in table_keys("MOVEIN_REFUSAL_FIX")
            and transporter_router.WARMSTART_STALE
            in table_keys("MOVEIN_REFUSAL_FIX"),
             f"keys={table_keys('MOVEIN_REFUSAL_FIX')}")
    _record("F10 the plan does not say a second arrival finds no prior live being",
            "no prior live being" not in router_src
            and "anyone already home is" in router_src
            and "left as they are" in router_src,
            "plan text still says the house is empty")
    _record("F03b a long-stuck turn at move-in names --cancel-stuck, on the "
            "router and on the card",
            "--cancel-stuck {being} --confirm {being}"
            in transporter_router.MOVEIN_UNRESOLVED_REASON
            and "scripts/turn_reconcile.py --cancel-stuck" in console
            and "checking an interrupted operation" in console,
            "card or router omitted the command")

    # F04 (fix round 3, Grok 2): after window-failed the being is already ON
    # its target — the card and the runbook used to tell that case it was on
    # the local default and send it to a same-model apply that refused.
    m = re.search(r'^\s*"model-apply-failed":\s*"([^"\n]*)"', console, re.M)
    card = m.group(1) if m else ""
    runbook = (TRANSPORTER / "MOVE_IN_RUNBOOK.md").read_text(encoding="utf-8")
    row = next((ln for ln in runbook.splitlines()
                if ln.startswith("| `model-apply-failed`")), "")
    both = (card, row)
    _record("F04 the model-apply-failed fix-action (card + runbook row) "
            "tells the stages apart: swap-failed -> apply the chosen model; "
            "window-failed -> the model ALREADY changed, apply the SAME "
            "model again or set the window with CONTEXT — and never says "
            "that case is on the local default",
            all("swap-failed" in t and "window-failed" in t
                and "already changed" in t.lower()
                and "same" in t.lower() and "CONTEXT" in t
                and "the being is on the local default" not in t
                and "the being is on the imported local default" not in t
                for t in both),
            f"card={card[:240]!r} row={row[:240]!r}")

    # F06 (fix round 4, Codex confirm 3 finding 2): CONTEXT sets a window —
    # it applies no temperature and records no model, and clears no owed
    # settlement — so it is offered for window-failed ONLY; temperature- and
    # manifest-failed are named on their own and sent to the same-model
    # apply. Checked on the card, the runbook row and the move-in log line.
    def context_only_for_window(t: str) -> bool:
        sents = re.split(r"(?<=[.;:])\s+(?=\S)", t)
        offers = [s for s in sents if "with CONTEXT" in s]
        return (bool(offers)
                and all("window" in s and "temperature" not in s
                        and "manifest" not in s for s in offers))

    # The move-in's own log lines, as Python joins their string literals.
    import ast
    fmts = [n.args[0].value for n in ast.walk(ast.parse(router_src))
            if isinstance(n, ast.Call)
            and getattr(n.func, "attr", "") == "warning" and n.args
            and isinstance(n.args[0], ast.Constant)
            and isinstance(n.args[0].value, str)
            and n.args[0].value.startswith("move-in model apply")]
    ctx_lines = [f for f in fmts if "with CONTEXT" in f]
    log_ok = (len(ctx_lines) == 1
              and ctx_lines[0].startswith("move-in model apply window-failed")
              and any("CONTEXT cannot" in f for f in fmts))
    _record("F06 CONTEXT is offered for a window only: the card and the "
            "runbook row name temperature-failed and manifest-failed with "
            "the same-model apply, and the move-in log offers CONTEXT only "
            "on its window line",
            all("temperature-failed" in t and "manifest-failed" in t
                and context_only_for_window(t) for t in both)
            and log_ok,
            f"card={card!r} row={row[-420:]!r} log_lines={fmts!r}")

    # F07 (fix round 5, Codex confirm 4 finding 2): the WBC apply answers a
    # persisting WINDOW or TEMPERATURE failure as still owed (a 500), but a
    # record that alone could not be written as "Model changed" with
    # "Manifest recorded: no" — the documented partial success. The card and
    # the runbook row must promise the 500 only for the first kind and tell
    # the Steward how to see — and finish — the second.
    def failure_promise_qualified(t: str) -> bool:
        sents = re.split(r"(?<=[.;:])\s+(?=\S)", t)
        promises = [s for s in sents
                    if "500" in s or "reports the same" in s]
        return (bool(promises)
                and all(("window" in s or "temperature" in s)
                        and "manifest" not in s.lower() for s in promises))

    _record("F07 the card and the runbook row promise a failure answer only "
            "for a window or temperature cause, and name the record-only "
            "exception: the answer is 'Model changed' — check 'Manifest "
            "recorded', and while it says no, apply the same model again",
            all(failure_promise_qualified(t)
                and re.search(r"Manifest recorded[^.]*?\bno\b[^.]*?same model",
                              t) is not None
                for t in both),
            f"card={card[-700:]!r} row={row[-700:]!r}")

    # F08 (fix round 6, Grok post-landing finding 3): the runbook row's
    # window-failed description names every window cause the step reports —
    # a registry that could not be read (RegistryUnavailable) AND one that
    # answered without a usable row for the model (RegistryRowMissing /
    # RegistryWindowInvalid) — and says what to check for the latter: the
    # provider's row and its maximum, not Letta's reachability.
    wf_start = row.find("**`window-failed`**")
    wf = row[wf_start:row.find("**`temperature-failed`**", wf_start + 1)]
    _record("F08 the runbook's window-failed description names "
            "RegistryUnavailable, RegistryRowMissing and RegistryWindowInvalid, "
            "and for the answered-but-unusable cases points at the provider "
            "row and its maximum",
            wf_start >= 0
            and all(t in wf for t in ("RegistryUnavailable",
                                      "RegistryRowMissing",
                                      "RegistryWindowInvalid"))
            and "row" in wf and "maximum" in wf,
            f"window_failed={wf!r}")

    # F05 (fix round 3, Grok LOW 1): a derived window is the window the rule
    # derives for the body (GPT-4o: the 96,000 clamp), not the registry's
    # default for the model — the plan's window-fit row says so.
    derived = re.findall(r'window_source === "derived"\s*\?\s*"([^"]*)"',
                         console)
    _record("F05 the plan's window-fit row labels a derived window 'the "
            "derived window', never 'the model's default'",
            derived == [" (the derived window)"]
            and "the model's default" not in console,
            f"derived_labels={derived}")

    # The card used to promise the captured tool output was in the server log.
    # The log holds a short entry; full detail needs the diagnostic switch.
    promised = "captured output is in the server log"
    rows = {
        "export-failed": re.search(
            r'"export-failed":\s*"([^"]*)"', console),
        "snapshot-failed": re.search(
            r'"snapshot-failed":\s*"([^"]*)"', console),
        "snapshot-output-unparsed": re.search(
            r'"snapshot-output-unparsed":\s*"([^"]*)"', console),
    }
    texts = {k: (m.group(1) if m else "") for k, m in rows.items()}
    _record("F09 the card does not promise captured output is in the log: "
            "a short entry under the reference, full detail only with "
            "HEARTH_RAW_ERROR_DIAGNOSTICS",
            all(texts.values())
            and promised not in console
            and all("short entry" in t and "HEARTH_RAW_ERROR_DIAGNOSTICS" in t
                    and "off by default" in t for t in texts.values()),
            f"texts={texts}")


# ── L-block — BUG-71 + UI-37 (server half) ───────────────────────────────────
def run_l_block(tmp: Path) -> None:
    sys.path.insert(0, str(REPO / "scripts"))
    import station as station_mod
    import being_config
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    stations_root = tmp / "stations"
    beings_root = tmp / "beings"
    beings_root.mkdir(parents=True, exist_ok=True)

    holder: dict = {"client": object()}   # non-None; untouched before locks
    app = FastAPI()
    app.include_router(
        transporter_router.create_transporter_router(
            get_client=lambda: holder["client"]),
        prefix="/api/transporter")
    tc = TestClient(app)
    P = "/api/transporter"

    inter = build_intermediate()
    af_src = emit(tmp, inter, build_donor(), tag="l")

    def make_station(being: str, with_af: bool = False,
                     with_inter: bool = False, with_donor: bool = False):
        r = tc.post(f"{P}/stations/create", json={"being": being})
        assert r.status_code == 200, f"station create failed for {being}"
        root = stations_root / being
        if with_inter:
            doc = dict(inter)
            (root / "intermediate" / "intermediate.json").write_text(
                json.dumps(doc), encoding="utf-8")
        if with_af:
            place_warmstart(af_src, root / "out" / f"{being}-warmstart.af", being)
            plant_rehearsal(root)   # T2: move-in crosses only a rehearsed file
        if with_donor:
            shutil.copyfile(tmp / "donor-l.af", root / "donor" / "fresh.af")
        return root

    def held(key: str):
        lock = transporter_router._emit_lock(key)
        assert lock.acquire(blocking=False), f"test could not acquire {key}"
        return lock

    saved_stations = transporter_router.STATIONS_ROOT
    saved_station_mod = station_mod.STATIONS_ROOT
    saved_beings = being_config.BEINGS_ROOT
    try:
        transporter_router.STATIONS_ROOT = stations_root
        station_mod.STATIONS_ROOT = stations_root
        being_config.BEINGS_ROOT = beings_root

        pair = ["emit:donor-x", "donor:x", "movein:x", "trust:x",
                "rehearse:x", "emit:x"]
        objs = [transporter_router._emit_lock(k) for k in pair]
        _record("L01 namespaced keys are pairwise distinct lock objects",
                len({id(o) for o in objs}) == len(objs),
                "emit:donor-x vs donor:x cannot collide")

        make_station("w2-locktrust", with_af=True)
        lk = held("trust:w2-locktrust")
        r = tc.post(f"{P}/stations/w2-locktrust/trust-check")
        lk.release()
        _record("L02 trust-check 409 while trust:<being> held",
                r.status_code == 409 and "already running" in r.text,
                f"status={r.status_code}")

        make_station("w2-lockreh", with_af=True, with_inter=True)
        lk = held("rehearse:w2-lockreh")
        r = tc.post(f"{P}/stations/w2-lockreh/rehearse")
        lk.release()
        _record("L03 rehearse 409 while rehearse:<being> held",
                r.status_code == 409 and "already running" in r.text,
                f"status={r.status_code}")

        make_station("w2-lockdonor")
        lk = held("donor:w2-lockdonor")
        r = tc.post(f"{P}/stations/w2-lockdonor/donor/provision",
                    json={"confirm_phrase": "DONOR w2-lockdonor"})
        lk.release()
        _record("L04 donor provision 409 while donor:<being> held",
                r.status_code == 409 and "already running" in r.text,
                f"status={r.status_code}")

        make_station("w2-lockmove", with_af=True, with_inter=True)
        holder["client"] = SimpleNamespace(agents=SimpleNamespace(
            list=lambda name=None, limit=None: []))
        lk = held("movein:w2-lockmove")
        r = tc.post(f"{P}/stations/w2-lockmove/movein/apply",
                    json={"confirm_phrase": "MOVE IN w2-lockmove"})
        lk.release()
        holder["client"] = object()
        _record("L05 move-in 409 while movein:<being> held",
                r.status_code == 409 and "already running" in r.text,
                f"status={r.status_code}")

        make_station("w2-lockemit", with_inter=True, with_donor=True)
        lk = held("emit:w2-lockemit")
        r = tc.post(f"{P}/stations/w2-lockemit/emit/apply",
                    json={"confirm_phrase": "EMIT w2-lockemit"})
        lk.release()
        _record("L06 emit 409 while emit:<being> held",
                r.status_code == 409 and "already running" in r.text,
                f"status={r.status_code}")

        # L07 — the literal BUG-71 scenario, green side: a donor provision
        # for 'x' is mid-flight (donor:x HELD) and the Steward emits for a
        # being NAMED 'donor-x' — the emit must proceed, not 409. Twice, so
        # a successful apply provably releases its lock.
        make_station("donor-x", with_inter=True, with_donor=True)
        lk = held("donor:x")
        r1 = tc.post(f"{P}/stations/donor-x/emit/apply",
                     json={"confirm_phrase": "EMIT donor-x"})
        r2 = tc.post(f"{P}/stations/donor-x/emit/apply",
                     json={"confirm_phrase": "EMIT donor-x"})
        lk.release()
        ok1 = r1.status_code == 200 and r1.json().get("ok") is True
        ok2 = r2.status_code == 200 and r2.json().get("ok") is True
        _record("L07 emit for 'donor-x' proceeds while donor:x is held (×2)",
                ok1 and ok2 and bool(r1.json().get("out_sha256")),
                f"status={r1.status_code},{r2.status_code}")
    finally:
        transporter_router.STATIONS_ROOT = saved_stations
        station_mod.STATIONS_ROOT = saved_station_mod
        being_config.BEINGS_ROOT = saved_beings


def run_s_block(tmp: Path) -> None:
    """S-block — MOVE-IN-PATH-01: the one-card donor handed the arriving being
    the probe system prompt "I am a Hearth test probe." as its own self-
    description. The donor cfg now names the BEING, the move-in plan refuses
    to cross with a probe-shaped system head, and the verify table checks it."""
    sys.path.insert(0, str(REPO / "scripts"))
    import provisioner
    import station as station_mod
    import being_config
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    # ── S01/S02 — provision_probe honors cfg["system"] ───────────────────────
    class _Agents:
        def __init__(self) -> None:
            self.kwargs: dict = {}

        def list(self, name=None, limit=None):
            return []

        def create(self, **kw):
            self.kwargs = dict(kw)
            raise RuntimeError("probe stops the provision after agents.create")

    saved_beings_root = provisioner.BEINGS_ROOT
    saved_probes_dir = provisioner.PROBES_DIR
    try:
        provisioner.BEINGS_ROOT = tmp / "pbeings"
        provisioner.PROBES_DIR = tmp / "pprobes"
        provisioner.BEINGS_ROOT.mkdir(parents=True, exist_ok=True)
        provisioner.PROBES_DIR.mkdir(parents=True, exist_ok=True)

        base_cfg = {"name": "hearth-probe-donor-s01", "category": "api-behavior",
                    "purpose": "unit: system passthrough", "tools": []}
        ag = _Agents()
        provisioner.provision_probe(
            SimpleNamespace(agents=ag),
            dict(base_cfg, system="You are arrival-s, a being in the Hearth."))
        _record("S01 provision_probe passes cfg['system'] through to "
                "agents.create",
                ag.kwargs.get("system")
                == "You are arrival-s, a being in the Hearth.",
                f"system={ag.kwargs.get('system')!r}")

        ag2 = _Agents()
        provisioner.provision_probe(SimpleNamespace(agents=ag2),
                                    dict(base_cfg, name="hearth-probe-donor-s02"))
        _record("S02 with no cfg['system'] a plain probe still gets "
                "PROBE_SYSTEM",
                ag2.kwargs.get("system") == provisioner.PROBE_SYSTEM,
                f"system={ag2.kwargs.get('system')!r}")
    finally:
        provisioner.BEINGS_ROOT = saved_beings_root
        provisioner.PROBES_DIR = saved_probes_dir

    # ── station-backed cases (S03 donor cfg, S04-S06 plan preflight) ─────────
    stations_root = tmp / "stations"
    beings_root = tmp / "beings"
    beings_root.mkdir(parents=True, exist_ok=True)

    holder: dict = {"client": SimpleNamespace(
        agents=SimpleNamespace(list=lambda name=None, limit=None: []))}
    app = FastAPI()
    app.include_router(
        transporter_router.create_transporter_router(
            get_client=lambda: holder["client"]),
        prefix="/api/transporter")
    tc = TestClient(app)
    P = "/api/transporter"

    af_src = emit(tmp, build_intermediate(), build_donor(), tag="s")

    def warmstart_with(being: str, system_value) -> Path:
        """A station whose emitted warm-start carries `system_value` on
        agents[0] (a sentinel object means: leave the key absent)."""
        r = tc.post(f"{P}/stations/create", json={"being": being})
        assert r.status_code == 200, f"station create failed for {being}"
        doc = json.loads(af_src.read_text(encoding="utf-8"))
        if system_value is not _ABSENT:
            doc["agents"][0]["system"] = system_value
        else:
            doc["agents"][0].pop("system", None)
        dest = stations_root / being / "out" / f"{being}-warmstart.af"
        dest.write_text(json.dumps(doc), encoding="utf-8")
        # O1-01: the history the planted emit record names.
        (stations_root / being / "intermediate" / "intermediate.json") \
            .write_text(json.dumps(build_intermediate()), encoding="utf-8")
        # T2: rehearsed, so the system-head check is the only plan problem
        # this block can meet.
        plant_rehearsal(stations_root / being)
        return dest

    PROBE_PROBLEM = "warm-start carries a probe system prompt"
    saved_stations = transporter_router.STATIONS_ROOT
    saved_station_mod = station_mod.STATIONS_ROOT
    saved_beings = being_config.BEINGS_ROOT
    saved_provision = provisioner.provision_probe
    try:
        transporter_router.STATIONS_ROOT = stations_root
        station_mod.STATIONS_ROOT = stations_root
        being_config.BEINGS_ROOT = beings_root

        # S03 — the router's donor cfg names the BEING, not the donor probe.
        seen: dict = {}

        def _capture(client, cfg):
            seen.update(cfg)
            return SimpleNamespace(status="refused")

        provisioner.provision_probe = _capture
        tc.post(f"{P}/stations/create", json={"being": "arrival-s3"})
        tc.post(f"{P}/stations/arrival-s3/donor/provision",
                json={"confirm_phrase": "DONOR arrival-s3"})
        provisioner.provision_probe = saved_provision
        _record("S03 the donor cfg carries the BEING's system line, not the "
                "probe's",
                seen.get("system")
                == "You are arrival-s3, a being in the Hearth.",
                f"cfg system={seen.get('system')!r}")

        # S04 — a probe-shaped system head is a PLAN problem.
        warmstart_with("arrival-s4", "I am a Hearth test probe.")
        p4 = tc.post(f"{P}/stations/arrival-s4/movein/plan").json()
        hit4 = [p for p in p4["problems"] if PROBE_PROBLEM in p]
        _record("S04 move-in plan refuses a warm-start whose system head reads "
                "as a test probe",
                bool(hit4) and p4["ready"] is False,
                f"ready={p4['ready']} problems={len(p4['problems'])}")

        # S05 — an empty/absent system head is the same refusal.
        warmstart_with("arrival-s5", _ABSENT)
        p5 = tc.post(f"{P}/stations/arrival-s5/movein/plan").json()
        warmstart_with("arrival-s5b", "   ")
        p5b = tc.post(f"{P}/stations/arrival-s5b/movein/plan").json()
        NO_HEAD = "warm-start has no system line"
        _record("S05 an empty or absent system head is refused too — in its "
                "own words, not as 'a probe system prompt' (Kimi L12)",
                p5["ready"] is False and p5b["ready"] is False
                and any(NO_HEAD in p for p in p5["problems"])
                and any(NO_HEAD in p for p in p5b["problems"])
                and not any(PROBE_PROBLEM in p
                            for p in p5["problems"] + p5b["problems"]),
                f"absent={p5['problems']} blank={p5b['problems']}")

        # S06 — a proper being system head passes the preflight silently.
        warmstart_with("arrival-s6", "You are arrival-s6, a being in the Hearth.")
        p6 = tc.post(f"{P}/stations/arrival-s6/movein/plan").json()
        _record("S06 a proper 'You are <name>, a being in the Hearth.' head "
                "raises no problem",
                not any(PROBE_PROBLEM in p for p in p6["problems"])
                and p6["ready"] is True,
                f"ready={p6['ready']} problems={p6['problems']}")

        # S06b (K-S8) — a head that names ANOTHER being (another station's
        # donor dropped into this one) is refused; so is a longer name that
        # merely starts with this one. The other name is not repeated.
        WRONG_NAME = "does not name this being"
        warmstart_with("arrival-s6b",
                       "You are arrival-other, a being in the Hearth.")
        p6b = tc.post(f"{P}/stations/arrival-s6b/movein/plan").json()
        warmstart_with("arrival-s6c",
                       "You are arrival-s6c-two, a being in the Hearth.")
        p6c = tc.post(f"{P}/stations/arrival-s6c/movein/plan").json()
        _record("S06b (K-S8) a system head naming another being is a plan "
                "problem that names this station's being, not the other one",
                p6b["ready"] is False and p6c["ready"] is False
                and any(WRONG_NAME in p and "'arrival-s6b'" in p
                        for p in p6b["problems"])
                and any(WRONG_NAME in p for p in p6c["problems"])
                and "arrival-other" not in json.dumps(p6b)
                and not any(WRONG_NAME in p for p in p6["problems"]),
                f"s6b={p6b['problems']} s6c={p6c['problems']}")

        # S06e (Kimi L12) — the check is on the START of the system text: a
        # head made for another being that quotes this being's line further
        # down is still another being's head. Leading blank space is not.
        warmstart_with("arrival-s6e",
                       "You are arrival-other, a being in the Hearth.\n"
                       "A friend once said: You are arrival-s6e, a being "
                       "in the Hearth.")
        p6e = tc.post(f"{P}/stations/arrival-s6e/movein/plan").json()
        warmstart_with("arrival-s6f",
                       "\n  You are arrival-s6f, a being in the Hearth.")
        p6f = tc.post(f"{P}/stations/arrival-s6f/movein/plan").json()
        _record("S06e (Kimi L12) a head that opens for another being and "
                "only quotes this being's line later is refused; a proper "
                "head after leading blank space is not",
                p6e["ready"] is False
                and any(WRONG_NAME in p for p in p6e["problems"])
                and p6f["ready"] is True, f"s6e={p6e['problems']} "
                f"s6f={p6f['problems']}")

        # S06c (K-S8, the apply) — the plan is advice; the APPLY is the gate.
        # Typed MOVE IN against the same stations is refused with the plan's
        # own reason, before anything is imported (this client has no
        # import_file: reaching it would be a 500) and before a home exists.
        def _apply(being: str):
            return tc.post(f"{P}/stations/{being}/movein/apply",
                           json={"confirm_phrase": f"MOVE IN {being}"})
        a6b, a6c, a4 = _apply("arrival-s6b"), _apply("arrival-s6c"), _apply("arrival-s4")
        _record("S06c (K-S8) the move-in APPLY refuses a warm-start whose "
                "system line names another being — 409, the plan's reason, "
                "the other name not repeated, nothing created",
                a6b.status_code == 409 and a6c.status_code == 409
                and WRONG_NAME in a6b.json().get("detail", "")
                and "'arrival-s6b'" in a6b.json().get("detail", "")
                and "arrival-other" not in a6b.text
                and not (beings_root / "arrival-s6b").exists()
                and not (beings_root / "arrival-s6b.yaml").exists(),
                f"s6b={a6b.status_code} {a6b.text[:160]} s6c={a6c.status_code}")
        _record("S06d the apply refuses a probe system line the same way",
                a4.status_code == 409
                and PROBE_PROBLEM in a4.json().get("detail", "")
                and not (beings_root / "arrival-s4").exists(),
                f"{a4.status_code} {a4.text[:160]}")

        # S10 — an agent record this preflight cannot read is REFUSED, not
        # swallowed. The check used to catch its own AttributeError and set
        # _sys=None, which reads exactly like "the head is fine".
        UNREADABLE = "warm-start's agent record is unreadable"

        def _plan_with_agents(being: str, agents_value) -> dict:
            r = tc.post(f"{P}/stations/create", json={"being": being})
            assert r.status_code == 200, f"station create failed for {being}"
            doc = json.loads(af_src.read_text(encoding="utf-8"))
            doc["agents"] = agents_value
            dest = stations_root / being / "out" / f"{being}-warmstart.af"
            dest.write_text(json.dumps(doc), encoding="utf-8")
            return tc.post(f"{P}/stations/{being}/movein/plan").json()

        p10 = _plan_with_agents("arrival-s10", ["not-an-agent-record"])
        _record("S10 a non-dict agents[0] is refused with a clear problem",
                any(UNREADABLE in p for p in p10["problems"])
                and p10["ready"] is False,
                f"ready={p10['ready']} problems={p10['problems']}")

        p10b = _plan_with_agents("arrival-s10b", {"0": {"system": "x"}})
        _record("S10 an agents field that is not a list is refused too",
                any(UNREADABLE in p for p in p10b["problems"])
                and p10b["ready"] is False,
                f"ready={p10b['ready']} problems={p10b['problems']}")

        warmstart_with("arrival-s10c", 7)
        p10c = tc.post(f"{P}/stations/arrival-s10c/movein/plan").json()
        _record("S10 a non-string system head is refused, not crashed on",
                any(UNREADABLE in p for p in p10c["problems"])
                and p10c["ready"] is False,
                f"ready={p10c['ready']} problems={p10c['problems']}")

        def _plan_with_raw(being: str, raw: str) -> dict:
            r = tc.post(f"{P}/stations/create", json={"being": being})
            assert r.status_code == 200, f"station create failed for {being}"
            dest = stations_root / being / "out" / f"{being}-warmstart.af"
            dest.write_text(raw, encoding="utf-8")
            return tc.post(f"{P}/stations/{being}/movein/plan").json()

        p10e = _plan_with_raw("arrival-s10e", json.dumps(["not", "a", "record"]))
        _record("S10 a warm-start whose top level is not an object is refused",
                any(UNREADABLE in p for p in p10e["problems"])
                and p10e["ready"] is False,
                f"ready={p10e['ready']} problems={p10e['problems']}")

        p10d = _plan_with_agents("arrival-s10d", [])
        _record("S10 an empty agents list still belongs to emit + verify, "
                "not to this check",
                not any(UNREADABLE in p for p in p10d["problems"]),
                f"problems={p10d['problems']}")

        # S09a — the refusal names the condition, never the system text.
        _record("S09a the plan problem carries no system text",
                all("Hearth test probe" not in p for p in p4["problems"]),
                "boolean/reason only")
    finally:
        provisioner.provision_probe = saved_provision
        transporter_router.STATIONS_ROOT = saved_stations
        station_mod.STATIONS_ROOT = saved_station_mod
        being_config.BEINGS_ROOT = saved_beings

    # ── S07/S08/S09b — the verify table's system row ─────────────────────────
    af_ok = tmp / "verify-ok.af"
    doc = json.loads(af_src.read_text(encoding="utf-8"))
    doc["agents"][0]["system"] = "You are arrival-s7, a being in the Hearth."
    af_ok.write_text(json.dumps(doc), encoding="utf-8")

    t_ok = transporter_router._verify_import(MockLive(af_ok), "aid", af_ok)
    _record("S07 verify table has a system row and it passes when the live "
            "agent holds the file's system prompt",
            t_ok["checks"].get("system") == "pass" and t_ok["all_pass"] is True,
            f"system={t_ok['checks'].get('system')}")

    diverged = MockLive(af_ok)
    diverged.system = "I am a Hearth test probe."
    t_bad = transporter_router._verify_import(diverged, "aid", af_ok)
    _record("S08 a divergent live system turns the row red and fails "
            "import-checks",
            t_bad["checks"].get("system") == "fail"
            and t_bad["all_pass"] is False,
            f"system={t_bad['checks'].get('system')} "
            f"all_pass={t_bad['all_pass']}")

    blob = json.dumps(t_bad)
    _record("S09b the verify table reports the system row without echoing the "
            "prompt",
            "Hearth test probe" not in blob and "a being in the Hearth" not in blob,
            "pass/fail only")


class _BoundedPages:
    """A messages.list that stops itself. Never an endless page source.

    `mode` "repeat" returns one full page of the same id. "stuck-cursor"
    returns new ids but the same last id. "no-new" returns already-seen ids
    with a moving last id. "advance" returns unique full pages. Every mode
    raises once `raise_after` calls have been made, so an unfixed loop
    finishes in a handful of calls instead of spinning.
    """

    def __init__(self, mode: str = "repeat", raise_after: int = 6):
        self.mode = mode
        self.raise_after = raise_after
        self.calls = 0
        self.n = 0
        self.agents = SimpleNamespace(
            messages=SimpleNamespace(list=self.list),
            retrieve=lambda agent_id=None: SimpleNamespace(
                message_ids=[], system=""))

    def list(self, agent_id=None, limit=500, after=None, order=None):
        from datetime import datetime as _dt
        self.calls += 1
        if self.calls > self.raise_after:
            raise RuntimeError("bounded page fake stopped")
        when = _dt.fromisoformat("2026-04-01T08:00:00+00:00")
        if self.mode == "repeat":
            return [SimpleNamespace(id="stuck-same", message_type="user_message",
                                    date=when) for _ in range(limit)]
        if self.mode == "stuck-cursor":
            rows = []
            for i in range(limit - 1):
                rows.append(SimpleNamespace(
                    id=f"new-{self.n}", message_type="user_message", date=when))
                self.n += 1
            rows.append(SimpleNamespace(
                id="cursor-stuck", message_type="user_message", date=when))
            return rows
        if self.mode == "no-new":
            # Full page of ids the first page already returned, last id moves
            # so only the "no new ids" check can stop it.
            ids = [f"seen-{i}" for i in range(limit)]
            if self.calls > 1:
                ids = list(reversed(ids))
            return [SimpleNamespace(id=i, message_type="user_message", date=when)
                    for i in ids]
        rows = []
        for _ in range(limit):
            rows.append(SimpleNamespace(
                id=f"adv-{self.n}", message_type="user_message", date=when))
            self.n += 1
        return rows


def _tiny_af(path: Path) -> Path:
    path.write_text(json.dumps({
        "agents": [{"messages": [], "in_context_message_ids": [],
                    "system": "You are page-probe, a being in the Hearth."}]
    }), encoding="utf-8")
    return path


def _verify_pages(fake: _BoundedPages, af: Path, bound: int | None = None):
    saved = getattr(transporter_router, "_VERIFY_PAGE_BOUND", None)
    if bound is not None:
        transporter_router._VERIFY_PAGE_BOUND = bound
    try:
        try:
            transporter_router._verify_import(fake, "aid", af)
            return "no-raise", fake.calls
        except HTTPException as e:
            return f"HTTP {e.status_code}:{e.detail}", fake.calls
        except Exception as e:
            return type(e).__name__, fake.calls
    finally:
        if bound is not None:
            if saved is None:
                try:
                    del transporter_router._VERIFY_PAGE_BOUND
                except Exception:
                    pass
            else:
                transporter_router._VERIFY_PAGE_BOUND = saved


def run_page_block(tmp: Path) -> None:
    """R08 — import verification must not spin on a page that does not advance.

    The fakes raise after 6 calls. An unfixed loop hits that raise; the fix
    returns the content-free 422 before the fake stops itself.
    """
    af = _tiny_af(tmp / "stuck.af")
    repeat = _BoundedPages("repeat")
    outcome, calls = _verify_pages(repeat, af)
    _record("P10 a repeated full page stops with a content-free 422 before "
            "the fake's own stop (not an endless read)",
            outcome.startswith("HTTP 422:") and calls <= 3
            and "stuck-same" not in outcome
            and "honestly" in outcome,
            f"outcome={outcome} calls={calls}")

    stuck = _BoundedPages("stuck-cursor")
    outcome, calls = _verify_pages(stuck, af)
    _record("P11 a cursor that does not advance stops with 422 before the "
            "fake's own stop",
            outcome.startswith("HTTP 422:") and calls <= 3
            and "cursor-stuck" not in outcome,
            f"outcome={outcome} calls={calls}")

    nonew = _BoundedPages("no-new")
    outcome, calls = _verify_pages(nonew, af)
    _record("P12 a full page that adds no new ids stops with 422 before the "
            "fake's own stop",
            outcome.startswith("HTTP 422:") and calls <= 3
            and "seen-" not in outcome,
            f"outcome={outcome} calls={calls}")

    advancing = _BoundedPages("advance")
    outcome, calls = _verify_pages(advancing, af, bound=3)
    _record("P13 a hard page-count bound stops a still-advancing read before "
            "the fake's own stop",
            outcome.startswith("HTTP 422:") and calls <= 4
            and "adv-" not in outcome,
            f"outcome={outcome} calls={calls}")

    # L8: the real ceiling sentence, not the page-bound one. The fake raises
    # after 41 calls so an unfixed spin still finishes.
    ceiling = _BoundedPages("advance", raise_after=41)
    outcome, calls = _verify_pages(ceiling, af)
    _record("P16 a still-advancing history past 20000 gets the ceiling "
            "sentence, not the page-bound one",
            outcome.startswith("HTTP 422:") and "exceeds 20000" in outcome
            and "page bound" not in outcome and calls <= 41
            and "bounded page fake" not in outcome,
            f"outcome={outcome} calls={calls}")


def run_b2_block(tmp: Path) -> None:
    """B2 (HR-007 inverse) — the ensure_standard equip ids are tracked for
    rollback. _equip_home_bundle must thread its created_tool_ids list into BOTH
    ensure_standard AND the lattice render; and _attach_one must track only a
    NEWLY-created tool name (an upsert of an existing shared row returns its id
    and must NOT be tracked for a global delete)."""
    import tool_manager
    import provisioner

    # ── B2a — the wiring: _equip_home_bundle returns every equip-created id ──
    saved_ensure = tool_manager.ensure_standard
    saved_attach = provisioner._attach_custom_group
    saved_runscript = transporter_router._run_script
    try:
        def fake_ensure(client, agent_id, name, ident, *, created_tool_ids=None):
            # POST-FIX shape: record the four standard-bundle ids it rendered,
            # but ONLY when handed the out-param (pre-fix _equip passes none).
            if created_tool_ids is not None:
                created_tool_ids.extend(
                    ["tid-journal", "tid-chamber", "tid-stop", "tid-hands"])
            return {"status": "ok", "name": name, "results": [
                {"key": k, "status": "attached", "count": 1}
                for k in ("journal", "chamber", "stop_session", "request_hands")]}

        def fake_attach(client, agent_id, group, being, ident, result,
                        created_tool_ids):
            created_tool_ids.append("tid-lattice")

        tool_manager.ensure_standard = fake_ensure
        provisioner._attach_custom_group = fake_attach
        transporter_router._run_script = lambda argv: (0, "")

        client = SimpleNamespace(agents=SimpleNamespace(tools=SimpleNamespace(
            list=lambda agent_id=None, limit=None: [
                SimpleNamespace(name=n) for n in
                ("journal", "chamber", "stop_session", "request_hands",
                 "lattice")])))
        equip = transporter_router._equip_home_bundle(
            client, "arrival-b2", "agent-x")
        ids = set(equip.get("created_tool_ids", []))
        _record("B2a _equip_home_bundle tracks ensure_standard AND lattice ids "
                "for rollback",
                ids == {"tid-journal", "tid-chamber", "tid-stop", "tid-hands",
                        "tid-lattice"},
                f"created_tool_ids={sorted(ids)}")
    finally:
        tool_manager.ensure_standard = saved_ensure
        provisioner._attach_custom_group = saved_attach
        transporter_router._run_script = saved_runscript

    # ── B2b — the HR-007 snapshot: _attach_one tracks only a NEW name ────────
    upserted = {"name": ""}
    fake_client = SimpleNamespace(
        tools=SimpleNamespace(
            upsert=lambda source_code=None: SimpleNamespace(
                id="id-" + upserted["name"], name=upserted["name"]),
            # R-3 ownership lookup: nothing under the computed name yet, so
            # the collision guard passes and this stays a snapshot test.
            list=lambda name=None, limit=None: []),
        agents=SimpleNamespace(tools=SimpleNamespace(
            attach=lambda tid, agent_id=None: None)))

    class _Mod:
        def render_source(self, func, being, being_ident):
            return "src"

    func = SimpleNamespace(__name__="tool")
    try:
        created_new: list = []
        upserted["name"] = "tool_new_x"
        tool_manager._attach_one(fake_client, "aid", _Mod(), func, "b", "x",
                                 pre={"tool_old_y"}, created_tool_ids=created_new)
        created_existing: list = []
        upserted["name"] = "tool_old_y"
        tool_manager._attach_one(fake_client, "aid", _Mod(), func, "b", "x",
                                 pre={"tool_old_y"},
                                 created_tool_ids=created_existing)
        ok = created_new == ["id-tool_new_x"] and created_existing == []
        detail = f"new={created_new} existing={created_existing}"
    except TypeError as e:
        ok, detail = False, f"pre-fix _attach_one has no snapshot params: {e}"
    _record("B2b _attach_one tracks a created id only when the name is absent "
            "from the pre-upsert snapshot (HR-007)", ok, detail)


def _js_block(html: str, name: str, kind: str = "function") -> str:
    if kind == "function":
        key = f"function {name}("
        start = html.find(key)
        if start < 0:
            return ""
        i = html.find("{", start)
        if html[max(0, start - 6):start] == "async ":
            start -= 6
    else:
        key = f"const {name} ="
        start = html.find(key)
        if start < 0:
            return ""
        i = start + len(key)
        while i < len(html) and html[i] in " \n":
            i += 1
    depth = 0
    started = False
    for j in range(i, len(html)):
        if html[j] in "{[":
            depth += 1
            started = True
        elif html[j] in "}]":
            depth -= 1
            if started and depth == 0:
                end = j + 1
                if kind != "function" and end < len(html) and html[end] == ";":
                    end += 1
                return html[start:end]
    return ""


def _node_resume(scenario: dict) -> tuple[str, dict | None, str]:
    """Drive the card's real resume decision under node. Bounded."""
    node = shutil.which("node")
    if not node:
        return "no-node", None, ""
    html = (TRANSPORTER / "transporter-console.html").read_text(encoding="utf-8")
    parts = []
    for name in ("CARD_STEPS", "VERDICT_FIX", "RESTORE_FIX", "STEP_FIX"):
        block = _js_block(html, name, "const")
        if not block:
            return "failed", None, f"missing const {name}"
        parts.append(block)
    for name in ("describeBoxResult", "verdictFixText", "homeKeptLine", "unconfirmedArrivalFix",
                 "sameArrival", "cardWarmstartSha", "cardReportPass",
                 "setCardStep", "stopElapsed", "stopCold", "renderCardHome",
                 "moveinResume", "applyMoveinResume", "cardUnparsedExports", "deriveCardSteps"):
        block = _js_block(html, name)
        if block:
            parts.append(block)
    if "function deriveCardSteps(" not in "\n".join(parts):
        return "failed", None, "deriveCardSteps missing"
    root = Path(tempfile.mkdtemp(prefix="hearth-resume-"))
    try:
        script = root / "resume.js"
        script.write_text(
            "const scenario = " + json.dumps(scenario) + ";\n"
            "function summarizerWords(h) { return h || ''; }\n"
            "function renderCardRows() {}\n"
            "function cardStationNote() { return 'station'; }\n"
            "const card = { name: scenario.name, steps: {}, timer: null };\n"
            "const state = { status: scenario.status, reports: scenario.reports };\n"
            "const els = {};\n"
            "function $(id) {\n"
            "  if (!els[id]) {\n"
            "    const el = { id, className: 'hidden', innerHTML: '', textContent: '',\n"
            "      children: [], style: {},\n"
            "      classList: { add(c){ el.className = el.className.replace('hidden','').trim(); },\n"
            "                   remove(c){ if (c==='hidden') el.className += ' hidden'; },\n"
            "                   contains(c){ return el.className.includes(c); } },\n"
            "      append(...xs){ el.children.push(...xs); } };\n"
            "    els[id] = el;\n"
            "  }\n"
            "  return els[id];\n"
            "}\n"
            "const document = { createElement() { return { className: '', textContent: '',\n"
            "  style: {}, append(){}, appendChild(){ return this; },\n"
            "  classList: { add(){}, remove(){} } }; } };\n"
            + "\n".join(parts) + "\n"
            "deriveCardSteps();\n"
            "let shown;\n"
            "if (typeof applyMoveinResume === 'function') shown = applyMoveinResume();\n"
            "else if ((card.steps.movein || {}).state === 'done')\n"
            "  shown = { panel: 'home', text: card.steps.movein.note || '' };\n"
            "else shown = { panel: 'none', text: (card.steps.movein || {}).note || '' };\n"
            "const step = card.steps.movein || {};\n"
            "const homeText = (els['card-home'] && els['card-home'].textContent) || '';\n"
            "console.log(JSON.stringify({ state: step.state || '', note: step.note || '',\n"
            "  panel: shown.panel, text: shown.text || '', homeText }));\n",
            encoding="utf-8")
        proc = subprocess.run([node, str(script)], capture_output=True, text=True,
                              timeout=30)
        if proc.returncode != 0:
            return "failed", None, (proc.stderr or proc.stdout).strip()[:500]
        line = proc.stdout.strip().splitlines()[-1]
        return "ok", json.loads(line), ""
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _record_fresh_fail_wording() -> None:
    """A just-returned fail must not add a home sentence the verdict denies."""
    node = shutil.which("node")
    if not node:
        _record("R19 fresh fail wording skipped — no node", False, "node required")
        return
    html = (TRANSPORTER / "transporter-console.html").read_text(encoding="utf-8")
    parts = []
    for name in ("VERDICT_FIX", "RESTORE_FIX", "STEP_FIX"):
        block = _js_block(html, name, "const")
        if not block:
            _record("R19 fresh fail wording", False, f"missing {name}")
            return
        parts.append(block)
    for name in ("describeBoxResult", "verdictFixText", "homeKeptLine", "unconfirmedArrivalFix",
                 "presentMoveinResult"):
        block = _js_block(html, name)
        if name == "homeKeptLine" and not block:
            continue
        if not block:
            _record("R19 fresh fail wording", False, f"missing {name}")
            return
        parts.append(block)
    root = Path(tempfile.mkdtemp(prefix="hearth-fresh-"))
    try:
        script = root / "fresh.js"
        script.write_text(
            "function summarizerWords(h) { return h || ''; }\n"
            "function renderCardRows() {}\n"
            "function renderCardHome(t) { shown.home = t; }\n"
            "function setCardStep(id, stateName, note) {\n"
            "  card.steps[id] = { state: stateName, note: note || '' };\n"
            "}\n"
            "let shown = { home: '', fix: '' };\n"
            "function stopCold(step, said, fix) { shown.fix = fix || ''; }\n"
            "const card = { name: 'red-table', steps: {} };\n"
            + "\n".join(parts) + "\n"
            "presentMoveinResult({ verdict: 'fail',\n"
            "  verdict_reason: 'import-checks-failed', report_written: false });\n"
            "console.log(JSON.stringify({ fix: shown.fix, home: shown.home }));\n",
            encoding="utf-8")
        proc = subprocess.run([node, str(script)], capture_output=True, text=True,
                              timeout=30)
        if proc.returncode != 0:
            _record("R19 a fresh import-checks-failed does not say the being "
                    "is home", False, (proc.stderr or proc.stdout).strip()[:400])
            return
        data = json.loads(proc.stdout.strip().splitlines()[-1])
        fix = data.get("fix") or ""
        both = ("re-import" in fix.lower()
                and "do not move them in again" in fix.lower())
        _record("R19 a fresh import-checks-failed does not say both re-import "
                "and do not move them in again",
                "re-import" in fix.lower() and not both
                and "is home." not in fix.lower()
                and "is home." not in (data.get("home") or "").lower(),
                fix[:240])
        script.write_text(
            "\n".join(parts) + "\n"
            "const combined = verdictFixText({ verdict_reason: "
            "'import-checks-failed+equip-failed' });\n"
            "console.log(JSON.stringify({ combined }));\n",
            encoding="utf-8")
        proc = subprocess.run([node, str(script)], capture_output=True, text=True,
                              timeout=30)
        if proc.returncode != 0:
            _record("R27 a broken arrival does not also say do not re-run",
                    False, (proc.stderr or proc.stdout).strip()[:300])
            return
        combined = json.loads(proc.stdout.strip().splitlines()[-1]).get(
            "combined") or ""
        _record("R27 import-checks-failed with another reason shows only "
                "the verify-table sentence",
                "re-import" in combined.lower()
                and "do not re-run" not in combined.lower()
                and "do not roll back" not in combined.lower(),
                combined[:240])
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _record_kept_offer() -> None:
    """A fresh kept-arrival fail must not offer another move-in."""
    node = shutil.which("node")
    if not node:
        _record("R26 kept-arrival offer skipped — no node", False, "node required")
        return
    html = (TRANSPORTER / "transporter-console.html").read_text(encoding="utf-8")
    parts = []
    for name in ("CARD_STEPS", "VERDICT_FIX", "RESTORE_FIX", "STEP_FIX"):
        block = _js_block(html, name, "const")
        if not block:
            _record("R26 kept-arrival offer", False, f"missing {name}")
            return
        parts.append(block)
    for name in ("describeBoxResult", "verdictFixText", "homeKeptLine", "unconfirmedArrivalFix",
                 "setCardStep", "stopElapsed", "stopCold", "presentMoveinResult"):
        block = _js_block(html, name)
        if name == "homeKeptLine" and not block:
            continue
        if not block:
            _record("R26 kept-arrival offer", False, f"missing {name}")
            return
        parts.append(block)
    root = Path(tempfile.mkdtemp(prefix="hearth-offer-"))
    try:
        script = root / "offer.js"
        script.write_text(
            "function summarizerWords(h) { return h || ''; }\n"
            "function renderCardHome() {}\n"
            "function renderCardRows() {}\n"
            "const texts = [];\n"
            "function $(id) {\n"
            "  return { classList: { add(){}, remove(){}, contains(){ return false; } },\n"
            "    className: '', innerHTML: '', textContent: '', style: {},\n"
            "    append(...xs) { xs.forEach(x => texts.push(x.textContent || '')); } };\n"
            "}\n"
            "const document = { createElement() {\n"
            "  return { className: '', textContent: '', style: {},\n"
            "    append(){}, appendChild(){ return this; },\n"
            "    classList: { add(){}, remove(){} } };\n"
            "} };\n"
            "const card = { name: 'kept-one', steps: {}, timer: null };\n"
            + "\n".join(parts) + "\n"
            "function run(reason) {\n"
            "  texts.length = 0;\n"
            "  presentMoveinResult({ verdict: 'fail', verdict_reason: reason,\n"
            "    report_written: true });\n"
            "  return texts.join(' ');\n"
            "}\n"
            "console.log(JSON.stringify({\n"
            "  equip: run('equip-failed'),\n"
            "  checks: run('import-checks-failed')\n"
            "}));\n",
            encoding="utf-8")
        proc = subprocess.run([node, str(script)], capture_output=True, text=True,
                              timeout=30)
        if proc.returncode != 0:
            _record("R26 a kept arrival does not offer another move-in",
                    False, (proc.stderr or proc.stdout).strip()[:400])
            return
        data = json.loads(proc.stdout.strip().splitlines()[-1])
        equip = data.get("equip") or ""
        checks = data.get("checks") or ""
        offer = "press \"bring"
        _record("R26 a kept arrival does not offer another move-in, and a "
                "failed arrival still does",
                offer not in equip.lower()
                and "do not re-run move-in" in equip.lower()
                and offer in checks.lower()
                and "re-import" in checks.lower(),
                f"equip={equip[:180]!r} checks={checks[:180]!r}")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _record_wait_hides_panels() -> None:
    """Switching to a running move-in must not leave the previous home panel."""
    node = shutil.which("node")
    if not node:
        _record("R28 running station hides panels skipped — no node", False,
                "node required")
        return
    html = (TRANSPORTER / "transporter-console.html").read_text(encoding="utf-8")
    parts = []
    for name in ("homeKeptLine", "sameArrival", "unconfirmedArrivalFix", "moveinResume",
                 "applyMoveinResume"):
        block = _js_block(html, name)
        if not block:
            _record("R28 a running move-in hides the previous home panel",
                    False, f"missing {name}")
            return
        parts.append(block)
    root = Path(tempfile.mkdtemp(prefix="hearth-wait-"))
    try:
        script = root / "wait.js"
        script.write_text(
            "const card = { name: 'bee', steps: {} };\n"
            "const state = { status: { home_present: true, busy_step: 'movein',\n"
            "  folders: { source: [], out: [] } }, reports: [] };\n"
            "const els = {};\n"
            "function make(id) {\n"
            "  const el = { id, className: '', textContent: '' };\n"
            "  el.classList = {\n"
            "    add(c) {\n"
            "      const bits = el.className.split(/\\s+/).filter(Boolean);\n"
            "      if (!bits.includes(c)) bits.push(c);\n"
            "      el.className = bits.join(' ');\n"
            "    },\n"
            "    remove(c) {\n"
            "      el.className = el.className.split(/\\s+/).filter(\n"
            "        x => x && x !== c).join(' ');\n"
            "    },\n"
            "    contains(c) { return el.className.split(/\\s+/).includes(c); }\n"
            "  };\n"
            "  els[id] = el;\n"
            "  return el;\n"
            "}\n"
            "function $(id) { return els[id] || make(id); }\n"
            "function stopCold() {}\n"
            "function renderCardHome() {}\n"
            + "\n".join(parts) + "\n"
            "make('card-home');\n"
            "make('card-stop');\n"
            "applyMoveinResume();\n"
            "console.log(JSON.stringify({\n"
            "  home: els['card-home'].className,\n"
            "  stop: els['card-stop'].className\n"
            "}));\n",
            encoding="utf-8")
        proc = subprocess.run([node, str(script)], capture_output=True, text=True,
                              timeout=30)
        if proc.returncode != 0:
            _record("R28 a running move-in hides the previous home panel",
                    False, (proc.stderr or proc.stdout).strip()[:300])
            return
        data = json.loads(proc.stdout.strip().splitlines()[-1])
        home = data.get("home") or ""
        stop = data.get("stop") or ""
        _record("R28 a running move-in hides the previous home and stop panels",
                "hidden" in home.split() and "hidden" in stop.split(),
                json.dumps(data))
    finally:
        shutil.rmtree(root, ignore_errors=True)


def run_resume_block(tmp: Path) -> None:
    """H1 / Sol 2 — resume must not paint a failed, running, or unconfirmed
    arrival as a green home."""
    fail = {
        "name": "movein-20261010T010000Z.json",
        "data": {"verdict": "fail", "verdict_reason": "model-apply-failed",
                 "report_file": "movein-20261010T010000Z.json"},
    }
    cases = {
        "kept-fail": {
            "name": "kept-fail",
            "status": {"home_present": True, "busy_step": None,
                       "folders": {"source": [], "out": []}},
            "reports": [fail],
        },
        "running": {
            "name": "still-running",
            "status": {"home_present": True, "busy_step": "movein",
                       "folders": {"source": [], "out": []}},
            "reports": [],
        },
        "unconfirmed": {
            "name": "rolled-back",
            "status": {"home_present": True, "busy_step": None,
                       "folders": {"source": [], "out": []}},
            "reports": [],
        },
        "pass": {
            "name": "already-home",
            "status": {"home_present": True, "busy_step": None,
                       "folders": {"source": [], "out": []}},
            "reports": [{"name": "movein-20261010T020000Z.json",
                         "data": {"verdict": "pass",
                                  "report_file": "movein-20261010T020000Z.json"}}],
        },
        "pass-gone": {
            "name": "torn-down",
            "status": {"home_present": False, "busy_step": None,
                       "folders": {"source": [], "out": []}},
            "reports": [{"name": "movein-20261010T020000Z.json",
                         "data": {"verdict": "pass",
                                  "report_file": "movein-20261010T020000Z.json"}}],
        },
        "gone-fail": {
            "name": "torn-down",
            "status": {"home_present": False, "busy_step": None,
                       "folders": {"source": [], "out": []}},
            "reports": [fail],
        },
        "checks-failed": {
            "name": "red-table",
            "status": {"home_present": True, "busy_step": None,
                       "folders": {"source": [], "out": []}},
            "reports": [{
                "name": "movein-20261010T030000Z.json",
                "data": {"verdict": "fail",
                         "verdict_reason": "import-checks-failed",
                         "report_file": "movein-20261010T030000Z.json"},
            }],
        },
        "reports-unread": {
            "name": "read-failed",
            "status": {"home_present": True, "busy_step": None,
                       "folders": {"source": [], "out": []}},
            "reports": None,
        },
        "no-verdict": {
            "name": "blank-report",
            "status": {"home_present": True, "busy_step": None,
                       "folders": {"source": [], "out": []}},
            "reports": [{"name": "movein-20261010T040000Z.json", "data": {}}],
        },
        "other-attempt": {
            "name": "later-home",
            "status": {"home_present": True, "busy_step": None,
                       "home_attempt": "bbbbbbbbbbbbbbbb",
                       "folders": {"source": [], "out": []}},
            "reports": [{
                "name": "movein-20261010T030000Z.json",
                "data": {"verdict": "fail",
                         "verdict_reason": "import-checks-failed",
                         "attempt": "aaaaaaaaaaaaaaaa"},
            }],
        },
        "untokened-earlier": {
            "name": "later-home",
            "status": {"home_present": True, "busy_step": None,
                       "home_attempt": "bbbbbbbbbbbbbbbb",
                       "folders": {"source": [], "out": []}},
            "reports": [{
                "name": "movein-20261010T030000Z.json",
                "data": {"verdict": "fail",
                         "verdict_reason": "import-checks-failed"},
            }],
        },
        "same-attempt": {
            "name": "this-arrival",
            "status": {"home_present": True, "busy_step": None,
                       "home_attempt": "aaaaaaaaaaaaaaaa",
                       "folders": {"source": [], "out": []}},
            "reports": [{
                "name": "movein-20261010T030000Z.json",
                "data": {"verdict": "fail",
                         "verdict_reason": "import-checks-failed",
                         "attempt": "aaaaaaaaaaaaaaaa"},
            }],
        },
    }
    got = {}
    for key, sc in cases.items():
        status, data, detail = _node_resume(sc)
        if status == "no-node":
            _record("R10 resume cases skipped — no node on PATH", False,
                    "node is required for this card check")
            return
        if status != "ok":
            _record(f"R10 resume script runs — {key}", False, detail)
            return
        got[key] = data
    fail_row = got["kept-fail"]
    _record("R10 a saved fail keeps its verdict and repair text, and is not "
            "a green home or a missing-report sentence",
            fail_row["state"] == "stopped" and fail_row["panel"] != "home"
            and "model-apply-failed" in fail_row["text"]
            and "do not roll back" in fail_row["text"].lower()
            and "report was not saved" not in fail_row["text"].lower()
            and "could not be saved" not in fail_row["text"].lower()
            and "Meet " not in fail_row["text"],
            json.dumps(fail_row))
    run_row = got["running"]
    _record("R11 a move-in that is still running is not shown as finished",
            run_row["state"] == "running" and run_row["panel"] != "home"
            and "could not be saved" not in run_row["text"].lower()
            and "is home." not in run_row["text"],
            json.dumps(run_row))
    miss = got["unconfirmed"]
    _record("R12 no report and a registration says no report was found, "
            "and does not claim the save failed or offer the Lounge",
            miss["state"] != "done" and miss["panel"] != "home"
            and "no move-in report was found" in miss["text"].lower()
            and "could not be saved" not in miss["text"].lower()
            and "is home." not in miss["text"]
            and "Meet " not in miss["text"],
            json.dumps(miss))
    ok_row = got["pass"]
    _record("R13 a saved pass still reads as home",
            ok_row["state"] == "done" and ok_row["panel"] == "home"
            and "verdict: pass" in ok_row["text"],
            json.dumps(ok_row))
    gone_pass = got["pass-gone"]
    home_paint = (gone_pass.get("homeText") or "") + gone_pass.get("text", "")
    _record("R25 a saved pass with no registration does not say the being "
            "is home or offer the Lounge",
            gone_pass["state"] != "done" and gone_pass["panel"] not in
            ("home", "stop")
            and "is home." not in home_paint
            and "Meet " not in home_paint
            and "not registered" in gone_pass["text"].lower()
            and "passed" in gone_pass["text"].lower(),
            json.dumps(gone_pass))
    gone = got["gone-fail"]
    _record("R15 a saved fail with no registration returns to the normal "
            "path and does not say the being is home",
            gone["state"] != "stopped" and gone["panel"] not in ("stop", "home")
            and "do not move them in again" not in gone["text"].lower()
            and "is home." not in gone["text"].lower()
            and "not registered" in gone["text"].lower(),
            json.dumps(gone))
    red = got["checks-failed"]
    both = ("re-import" in red["text"].lower()
            and "do not move them in again" in red["text"].lower())
    _record("R16 a saved import-checks-failed does not say both re-import "
            "and do not move them in again",
            red["state"] == "stopped" and red["panel"] == "stop"
            and "re-import" in red["text"].lower()
            and not both
            and "is home." not in red["text"].lower(),
            json.dumps(red))
    other = got["other-attempt"]
    other_text = other["text"].lower()
    _record("R22 card a saved fail from another attempt is not this "
            "arrival's verdict",
            other["state"] == "stopped" and other["panel"] == "stop"
            and "earlier attempt" in other_text
            and "completion cannot be confirmed" in other_text
            and "re-import" not in other_text
            and "delete the minutes-old" not in other_text
            and "do not roll back" not in other_text
            and "is home." not in other["text"],
            json.dumps(other))
    bare = got["untokened-earlier"]
    bare_text = bare["text"].lower()
    _record("R23 card a report with no attempt is not applied to a home "
            "that recorded one",
            bare["panel"] == "stop"
            and "re-import" not in bare_text
            and "completion cannot be confirmed" in bare_text
            and "is home." not in bare["text"],
            json.dumps(bare))
    same = got["same-attempt"]
    _record("R24 card a fail whose attempt matches the home keeps its "
            "repair text",
            same["state"] == "stopped" and same["panel"] == "stop"
            and "re-import" in same["text"].lower()
            and "earlier attempt" not in same["text"].lower(),
            json.dumps(same))
    unread = got["reports-unread"]
    _record("R17 a failed report read is not told as a failed save",
            unread["state"] == "stopped" and unread["panel"] != "home"
            and "could not be loaded" in unread["text"].lower()
            and "could not be saved" not in unread["text"].lower()
            and "is home." not in unread["text"].lower(),
            json.dumps(unread))
    blank = got["no-verdict"]
    _record("R18 a report with no verdict is not told as a failed save",
            blank["panel"] != "home"
            and "could not be saved" not in blank["text"].lower()
            and "no verdict" in blank["text"].lower()
            and "is home." not in blank["text"].lower(),
            json.dumps(blank))
    _record_fresh_fail_wording()
    _record_kept_offer()
    _record_wait_hides_panels()

    # L6: the newest move-in report must survive a full page of later names.
    sys.path.insert(0, str(REPO / "scripts"))
    import station as station_mod
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    stations_root = tmp / "stations"
    being = "w2-rptcap"
    reports = stations_root / being / "reports"
    reports.mkdir(parents=True)
    (reports / "movein-20261010T000000Z.json").write_text(json.dumps(
        {"verdict": "fail", "verdict_reason": "restore-point-failed"}),
        encoding="utf-8")
    for i in range(20):
        (reports / f"trust-20261010T0000{i:02d}Z.json").write_text(
            "{}", encoding="utf-8")
    saved = transporter_router.STATIONS_ROOT, station_mod.STATIONS_ROOT
    try:
        transporter_router.STATIONS_ROOT = stations_root
        station_mod.STATIONS_ROOT = stations_root
        app = FastAPI()
        app.include_router(transporter_router.create_transporter_router(),
                           prefix="/api/transporter")
        r = TestClient(app).get(f"/api/transporter/stations/{being}/reports")
        names = [row["name"] for row in r.json().get("reports", [])]
        _record("R14 the newest move-in report is listed even when twenty "
                "later reports fill the page",
                r.status_code == 200
                and "movein-20261010T000000Z.json" in names,
                f"status={r.status_code} names={names[:3]}… n={len(names)}")
    finally:
        transporter_router.STATIONS_ROOT, station_mod.STATIONS_ROOT = saved


def run_refresh_block() -> None:
    """Sol 4 — a failed status refresh must not replace a known arrival."""
    node = shutil.which("node")
    if not node:
        _record("R20 status-refresh case skipped — no node", False, "node required")
        return
    html = (TRANSPORTER / "transporter-console.html").read_text(encoding="utf-8")
    start = html.find('startElapsed("movein");')
    end = html.find("cardLockControls();", start)
    if start < 0 or end < 0:
        _record("R20 the move-in apply handler is present", False, "slice missing")
        return
    end = html.find("}", end)
    handler = html[start:end + 1]
    parts = []
    for name in ("VERDICT_FIX", "RESTORE_FIX", "STEP_FIX", "MOVEIN_REFUSAL_FIX"):
        parts.append(_js_block(html, name, "const"))
    for name in ("describeBoxResult", "verdictFixText", "homeKeptLine", "unconfirmedArrivalFix",
                 "moveinRefusalFix", "setCardStep", "stopElapsed",
                 "renderCardHome", "presentMoveinResult", "finishMoveinApply"):
        block = _js_block(html, name)
        if block:
            parts.append(block)
    root = Path(tempfile.mkdtemp(prefix="hearth-refresh-"))
    try:
        script = root / "refresh.js"
        script.write_text(
            "function summarizerWords(h) { return h || ''; }\n"
            "function renderCardRows() {}\n"
            "function startElapsed() {}\n"
            "function cardLockControls() {}\n"
            "const card = { name: 'kept-one', steps: {}, timer: null, running: true };\n"
            "const state = { being: 'kept-one' };\n"
            "let cold = null;\n"
            "const _stop = stopCold;\n"
            "function stopCold(step, said, fix, again) {\n"
            "  cold = { said: said || '', fix: fix || '', again: again !== false };\n"
            "  card.steps[step] = card.steps[step] || {};\n"
            "  card.steps[step].state = 'stopped';\n"
            "}\n"
            "function $(id) { return { classList: { add(){}, remove(){}, contains(){return false;} },\n"
            "  className: '', innerHTML: '', textContent: '', append(){}, style: {} }; }\n"
            "const document = { createElement() { return { className: '', textContent: '',\n"
            "  style: {}, append(){}, appendChild(){ return this; }, classList: { add(){}, remove(){} } }; } };\n"
            + "\n".join(parts) + "\n"
            "const r = { verdict: 'pass', report_written: false,\n"
            "  report_note: 'arrived; the report could not be saved [ref abcd1234]' };\n"
            "async function api(path) {\n"
            "  if (String(path).includes('/movein/apply')) return r;\n"
            "  throw new Error('status get failed');\n"
            "}\n"
            "async function refreshStatus() { throw new Error('status get failed'); }\n"
            "const name = 'kept-one';\n"
            "const input = { value: 'MOVE IN kept-one' };\n"
            "async function go() {\n"
            + handler + "\n"
            "}\n"
            "go().then(() => {\n"
            "  const step = card.steps.movein || {};\n"
            "  console.log(JSON.stringify({\n"
            "    state: step.state || '', note: step.note || '',\n"
            "    cold: cold, refused: cold ? String(cold.fix).includes('refused before touching') : false\n"
            "  }));\n"
            "}).catch(e => { console.error(e); process.exit(1); });\n",
            encoding="utf-8")
        proc = subprocess.run([node, str(script)], capture_output=True, text=True,
                              timeout=30)
        if proc.returncode != 0:
            _record("R20 a failed status refresh keeps the arrival", False,
                    (proc.stderr or proc.stdout).strip()[:400])
            return
        data = json.loads(proc.stdout.strip().splitlines()[-1])
        _record("R20 a failed status refresh keeps the known arrival and does "
                "not offer the pre-touch refusal",
                data.get("state") == "done" and data.get("cold") is None
                and data.get("refused") is False
                and "could not be saved" in (data.get("note") or "")
                and "status get failed" not in (data.get("note") or ""),
                json.dumps(data)[:300])
    finally:
        shutil.rmtree(root, ignore_errors=True)


def run_cleanup_carry_block(tmp: Path) -> None:
    """Sol 3 — throwaway cleanup tokens must not be dropped on the other paths."""
    import logging
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import station as station_mod
    import being_config
    import check_af_import as cai

    recs: list[str] = []

    class _Cap(logging.Handler):
        def emit(self, record):
            recs.append(record.getMessage())

    cap = _Cap()
    tl = logging.getLogger("hearth.transporter")
    tl.addHandler(cap)
    tl.setLevel(logging.WARNING)
    saved_prop = tl.propagate
    tl.propagate = False

    class _Blocks:
        def __init__(self, fail: str):
            self.fail = fail
        def list(self, agent_id=None):
            return [SimpleNamespace(id="block-1")]
        def delete(self, bid):
            if self.fail == "notfound":
                err = type("NotFoundError", (Exception,), {})("gone")
                raise err
            if self.fail == "404":
                err = RuntimeError("missing")
                err.status_code = 404
                raise err
            raise RuntimeError("synthetic block delete")

    def _client(fail: str):
        blocks = _Blocks(fail)
        return SimpleNamespace(
            agents=SimpleNamespace(
                import_file=lambda file=None, append_copy_suffix=None, name=None, timeout=None:
                    SimpleNamespace(agent_ids=["aid-throw"]),
                list=lambda name=None, limit=None: [
                    SimpleNamespace(id="aid-throw", name=name)] if name and name.startswith(
                        "hearth-probe-") else [],
                blocks=blocks,
                delete=lambda agent_id=None: None,
            ),
            blocks=blocks,
        )

    stations_root = tmp / "stations"
    beings_root = tmp / "beings"
    beings_root.mkdir()
    being = "w2-clean"
    root = stations_root / being
    for sub in ("out", "intermediate", "reports"):
        (root / sub).mkdir(parents=True)
    af = root / "out" / f"{being}-warmstart.af"
    _tiny_af(af)
    (root / "intermediate" / "intermediate.json").write_text("{}", encoding="utf-8")

    saved = (transporter_router.STATIONS_ROOT, station_mod.STATIONS_ROOT,
             being_config.BEINGS_ROOT, cai.extract_imported_id,
             cai.list_memory_blocks, cai.list_attached_tools,
             cai.message_type_breakdown, cai.wake_turn, cai.verify_deletion,
             transporter_router._verify_import, transporter_router._import_af)
    holder = {"client": _client("raise")}
    app = FastAPI()
    app.include_router(transporter_router.create_transporter_router(
        get_client=lambda: holder["client"]), prefix="/api/transporter")
    tc = TestClient(app, raise_server_exceptions=False)
    try:
        transporter_router.STATIONS_ROOT = stations_root
        station_mod.STATIONS_ROOT = stations_root
        being_config.BEINGS_ROOT = beings_root
        cai.extract_imported_id = lambda imported: "aid-throw"
        cai.list_memory_blocks = lambda c, a: []
        cai.list_attached_tools = lambda c, a: []
        cai.message_type_breakdown = lambda c, a: (0, {})
        cai.wake_turn = lambda c, a: (True, "ok", 1)
        cai.verify_deletion = lambda c, a: True
        r = tc.post(f"/api/transporter/stations/{being}/trust-check")
        j = r.json()
        note = str(j.get("cleanup_note") or "")
        tokens = j.get("cleanup_incomplete") or []
        _record("C20 a trust-check that cannot delete blocks says so, and "
                "keeps agent absence separate",
                r.status_code == 200 and j.get("deleted") is True
                and "block-delete" in tokens
                and "not all removed" in note.lower()
                and any("block-delete" in x for x in recs)
                and "block-1" not in r.text,
                f"status={r.status_code} deleted={j.get('deleted')!r} "
                f"tokens={tokens!r} note={note!r}")

        recs.clear()
        may_remain, residue = transporter_router._sweep_import_orphan(
            _client("raise"), af, "rehearse", being,
            explicit_name="hearth-probe-orphan")
        _record("C21 an orphan sweep that leaves blocks does not claim the "
                "copy may still exist",
                may_remain is False and "block-delete" in residue
                and any("block-delete" in x for x in recs),
                f"may_remain={may_remain!r} residue={residue!r} log={recs!r}")
        try:
            transporter_router._import_returned_no_id(
                _client("raise"), af, "rehearse", being,
                "import_file returned no agent id",
                explicit_name="hearth-probe-orphan")
            no_id_status, no_id_detail = 0, ""
        except HTTPException as exc:
            no_id_status, no_id_detail = exc.status_code, str(exc.detail)
        _record("C24 block residue after a swept copy is not told as an "
                "import that may still exist",
                no_id_status == 422
                and "may already exist" not in no_id_detail.lower()
                and "cleanup incomplete" in no_id_detail
                and "block-delete" in no_id_detail,
                f"status={no_id_status} detail={no_id_detail[:180]!r}")

        recs.clear()
        transporter_router._import_af = lambda *a, **k: "aid-throw"
        transporter_router._verify_import = lambda *a, **k: (_ for _ in ()).throw(
            HTTPException(422, "history pagination stopped advancing — "
                          "this verify cannot read it honestly"))
        holder["client"] = _client("raise")
        rr = tc.post(f"/api/transporter/stations/{being}/rehearse")
        detail = ""
        try:
            detail = str(rr.json().get("detail") or "")
        except Exception:
            detail = rr.text
        _record("C22 a rehearsal that fails before its report still says "
                "cleanup was incomplete",
                rr.status_code == 422 and "cleanup incomplete" in detail
                and "block-delete" in detail
                and "synthetic block delete" not in detail
                and any("block-delete" in x for x in recs),
                f"status={rr.status_code} detail={detail[:160]!r}")

        gone = transporter_router._delete_throwaway(_client("notfound"), "aid")
        gone404 = transporter_router._delete_throwaway(_client("404"), "aid")
        _record("C23 a block that is already gone is not residue",
                gone == [] and gone404 == [],
                f"notfound={gone!r} status404={gone404!r}")

        recs.clear()
        cai.list_memory_blocks = lambda c, a: (_ for _ in ()).throw(
            RuntimeError("synthetic inspection"))

        def _delete_raises(agent_id=None):
            raise RuntimeError("synthetic agent delete")

        failing = _client("raise")
        failing.agents.delete = _delete_raises
        holder["client"] = failing
        r_insp = tc.post(f"/api/transporter/stations/{being}/trust-check")
        logged = "\n".join(recs)
        _record("C25 a trust-check whose inspection fails still records a "
                "failed agent delete",
                r_insp.status_code >= 500
                and "trust-check cleanup incomplete" in logged
                and "throwaway-delete" in logged
                and "synthetic inspection" not in logged
                and "synthetic agent delete" not in logged,
                f"status={r_insp.status_code} log={logged[:240]!r}")

        recs.clear()
        cai.list_memory_blocks = lambda c, a: []
        noted = _client("raise")
        noted.agents.delete = _delete_raises
        holder["client"] = noted
        r_note = tc.post(f"/api/transporter/stations/{being}/trust-check")
        j_note = r_note.json()
        note = str(j_note.get("cleanup_note") or "")
        tokens = j_note.get("cleanup_incomplete") or []
        _record("C26 a failed throwaway delete is not described as leftover "
                "blocks",
                r_note.status_code == 200
                and "throwaway-delete" in tokens
                and "memory blocks were not all removed" not in note.lower()
                and "could not be confirmed gone" in note.lower(),
                f"status={r_note.status_code} tokens={tokens!r} note={note!r}")
    finally:
        (transporter_router.STATIONS_ROOT, station_mod.STATIONS_ROOT,
         being_config.BEINGS_ROOT, cai.extract_imported_id,
         cai.list_memory_blocks, cai.list_attached_tools,
         cai.message_type_breakdown, cai.wake_turn, cai.verify_deletion,
         transporter_router._verify_import, transporter_router._import_af) = saved
        tl.removeHandler(cap)
        tl.propagate = saved_prop


def run_warning_resume_block() -> None:
    """Sol 3 — a reload must still show a saved cleanup warning."""
    node = shutil.which("node")
    if not node:
        _record("R21 resume warning skipped — no node", False, "node required")
        return
    html = (TRANSPORTER / "transporter-console.html").read_text(encoding="utf-8")
    parts = []
    for name in ("CARD_STEPS", "VERDICT_FIX", "RESTORE_FIX", "STEP_FIX"):
        block = _js_block(html, name, "const")
        if not block:
            _record("R21 resume warning", False, f"missing {name}")
            return
        parts.append(block)
    for name in ("describeBoxResult", "verdictFixText", "homeKeptLine", "unconfirmedArrivalFix",
                 "cardWarmstartSha", "cardReportPass", "moveinResume",
                 "cardUnparsedExports", "deriveCardSteps",
                 "renderCardRows"):
        block = _js_block(html, name)
        if not block:
            _record("R21 resume warning", False, f"missing {name}")
            return
        parts.append(block)
    sha = "abc123sha256value"
    warn = ("The checks passed. The rehearsal copy's memory blocks were "
            "not all removed — run the residue report.")
    trust_note = ("The checks ran. The throwaway copy's memory blocks were "
                  "not all removed — run the residue report.")
    scenario = {
        "name": "residue-one",
        "status": {
            "home_present": False, "busy_step": None,
            "folders": {"source": [], "out": [{
                "name": "residue-one-warmstart.af", "sha256": sha}]},
        },
        "reports": [
            {"name": "rehearse-20261010T050000Z.json",
             "data": {"verdict": "pass", "warmstart_sha256": sha,
                      "torn_down_0_0": False, "agent_absent": True}},
            {"name": "trust-20261010T040000Z.json",
             "data": {"verdict": "pass", "warmstart_sha256": sha,
                      "cleanup_note": trust_note}},
        ],
    }
    root = Path(tempfile.mkdtemp(prefix="hearth-warn-"))
    try:
        script = root / "warn.js"
        script.write_text(
            "const scenario = " + json.dumps(scenario) + ";\n"
            "function summarizerWords(h) { return h || ''; }\n"
            "function cardStationNote() { return 'station'; }\n"
            "function makeEl() {\n"
            "  const el = { className: '', textContent: '', id: '', children: [],\n"
            "    style: {}, classList: { add(){}, remove(){}, contains(){ return false; } },\n"
            "    append(...xs){ el.children.push(...xs); },\n"
            "    appendChild(x){ el.children.push(x); return x; } };\n"
            "  Object.defineProperty(el, 'innerHTML', {\n"
            "    set(){ el.children = []; }, get(){ return ''; } });\n"
            "  return el;\n"
            "}\n"
            "const els = {};\n"
            "function $(id) { if (!els[id]) els[id] = makeEl(); return els[id]; }\n"
            "const document = { createElement() { return makeEl(); } };\n"
            "const card = { name: scenario.name, steps: {}, timer: null };\n"
            "const state = { status: scenario.status, reports: scenario.reports };\n"
            + "\n".join(parts) + "\n"
            "deriveCardSteps();\n"
            "renderCardRows();\n"
            "function textOf(node) {\n"
            "  let out = node.textContent || '';\n"
            "  for (const c of node.children || []) out += ' ' + textOf(c);\n"
            "  return out;\n"
            "}\n"
            "const rendered = textOf($('card-rows'));\n"
            "const steps = card.steps;\n"
            "console.log(JSON.stringify({\n"
            "  rehearse: steps.rehearse || {}, trust: steps.trust || {},\n"
            "  rendered }));\n",
            encoding="utf-8")
        proc = subprocess.run([node, str(script)], capture_output=True, text=True,
                              timeout=30)
        if proc.returncode != 0:
            _record("R21 a reloaded rehearsal residue warning stays visible",
                    False, (proc.stderr or proc.stdout).strip()[:400])
            return
        data = json.loads(proc.stdout.strip().splitlines()[-1])
        rendered = data.get("rendered") or ""
        reh = data.get("rehearse") or {}
        trust = data.get("trust") or {}
        _record("R21 a reloaded rehearsal residue warning stays visible, "
                "and the pass is unchanged",
                reh.get("state") == "done"
                and warn in rendered
                and trust_note in rendered
                and (trust.get("warn") or "") == trust_note,
                rendered[:300])
    finally:
        shutil.rmtree(root, ignore_errors=True)


def run_rehearse_gate_block(tmp: Path) -> None:
    """M1 — leftover throwaway blocks must not fail the rehearsal verdict."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import station as station_mod
    import check_af_import as cai

    being = "w2-blocks"
    stations_root = tmp / "stations"
    root = stations_root / being
    for sub in ("out", "intermediate", "reports"):
        (root / sub).mkdir(parents=True)
    _tiny_af(root / "out" / f"{being}-warmstart.af")
    (root / "intermediate" / "intermediate.json").write_text("{}", encoding="utf-8")

    class _Blocks:
        def list(self, agent_id=None):
            return [SimpleNamespace(id="block-left")]
        def delete(self, bid):
            raise RuntimeError("synthetic block delete")

    blocks = _Blocks()
    client = SimpleNamespace(
        agents=SimpleNamespace(
            blocks=blocks, delete=lambda agent_id=None: None),
        blocks=blocks)
    holder = {"client": client}
    app = FastAPI()
    app.include_router(transporter_router.create_transporter_router(
        get_client=lambda: holder["client"]), prefix="/api/transporter")
    tc = TestClient(app, raise_server_exceptions=False)
    saved_root = transporter_router.STATIONS_ROOT
    saved_station = station_mod.STATIONS_ROOT
    saved_import = transporter_router._import_af
    saved_verify = transporter_router._verify_import
    saved_wake = cai.wake_turn
    saved_gone = cai.verify_deletion
    try:
        transporter_router.STATIONS_ROOT = stations_root
        station_mod.STATIONS_ROOT = stations_root
        transporter_router._import_af = lambda *a, **k: "aid-throw"
        transporter_router._verify_import = lambda *a, **k: {
            "all_pass": True, "checks": {"present": "pass"}}
        cai.wake_turn = lambda c, a: (True, "ok", 1)
        cai.verify_deletion = lambda c, a: True
        r = tc.post(f"/api/transporter/stations/{being}/rehearse")
        j = r.json()
        _record("C30 a rehearsal whose checks passed is not failed by "
                "leftover throwaway blocks",
                r.status_code == 200 and j.get("verdict") == "pass"
                and j.get("agent_absent") is True
                and j.get("torn_down_0_0") is False,
                f"status={r.status_code} verdict={j.get('verdict')!r} "
                f"torn={j.get('torn_down_0_0')!r} "
                f"agent_absent={j.get('agent_absent')!r}")
    finally:
        transporter_router.STATIONS_ROOT = saved_root
        station_mod.STATIONS_ROOT = saved_station
        transporter_router._import_af = saved_import
        transporter_router._verify_import = saved_verify
        cai.wake_turn = saved_wake
        cai.verify_deletion = saved_gone

    html = (TRANSPORTER / "transporter-console.html").read_text(encoding="utf-8")
    step = _js_block(html, "STEP_FIX", "const")
    rehearse_fix = ""
    mark = step.find("rehearse:")
    if mark >= 0:
        rehearse_fix = step[mark:step.find("movein:", mark)]
    warning = ("The checks passed. The rehearsal copy's memory blocks were "
               "not all removed — run the residue report.")
    _record("C31 the card warns about leftover rehearsal blocks and does not "
            "claim the copy was torn down to nothing",
            warning in html and "torn down to nothing" not in rehearse_fix,
            f"fix={rehearse_fix[:180]!r}")


def run_boundary_block(tmp: Path) -> None:
    """M2 — an unexpected move-in failure uses the house error boundary."""
    import logging
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import station as station_mod
    import being_config
    import error_surface

    recs: list[str] = []

    class _Cap(logging.Handler):
        def emit(self, record):
            recs.append(record.getMessage())

    cap = _Cap()
    tl = logging.getLogger("hearth.transporter")
    tl.addHandler(cap)
    saved_level, saved_prop = tl.level, tl.propagate
    tl.setLevel(logging.DEBUG)
    tl.propagate = False

    being = "w2-bound"
    stations_root = tmp / "stations"
    beings_root = tmp / "beings"
    beings_root.mkdir()
    inter = build_intermediate()
    af_src = emit(tmp, inter, build_donor(), tag="bound")
    root = stations_root / being
    for sub in ("out", "intermediate", "reports", "donor", "blocks", "source"):
        (root / sub).mkdir(parents=True)
    place_warmstart(af_src, root / "out" / f"{being}-warmstart.af", being)
    (root / "intermediate" / "intermediate.json").write_text(
        json.dumps(inter), encoding="utf-8")
    plant_rehearsal(root)

    holder = {"client": MoveInMock(root / "out" / f"{being}-warmstart.af")}
    app = FastAPI()
    app.add_middleware(error_surface.UncaughtErrorBoundary, logger=tl)
    app.include_router(transporter_router.create_transporter_router(
        get_client=lambda: holder["client"]), prefix="/api/transporter")
    tc = TestClient(app, raise_server_exceptions=False)

    def _leave(path, ignore_errors=False, **k):
        return

    saved = (transporter_router.STATIONS_ROOT, station_mod.STATIONS_ROOT,
             being_config.BEINGS_ROOT, transporter_router._equip_home_bundle,
             shutil.rmtree)
    try:
        transporter_router.STATIONS_ROOT = stations_root
        station_mod.STATIONS_ROOT = stations_root
        being_config.BEINGS_ROOT = beings_root
        shutil.rmtree = _leave

        def _boom(client, being, agent_id, lease_fd=None, created_tool_ids=None):
            raise RuntimeError("synthetic equip blew up with private text")

        transporter_router._equip_home_bundle = _boom
        r = tc.post(f"/api/transporter/stations/{being}/movein/apply",
                    json={"confirm_phrase": f"MOVE IN {being}"})
        detail = ""
        try:
            detail = str(r.json().get("detail") or "")
        except Exception:
            detail = r.text
        ref_m = re.search(r"\(ref: ([0-9a-fA-F]+)\)", detail)
        wire_ref = ref_m.group(1) if ref_m else ""
        _record("C40 an unexpected move-in failure names incomplete cleanup "
                "under the same reference as the log, not the exception text",
                r.status_code == 500
                and "cleanup was incomplete" in detail
                and "was undone" not in detail
                and "Nothing is home" not in detail
                and "synthetic equip" not in detail
                and "RuntimeError and cleanup" not in detail
                and bool(wire_ref)
                and any(f"ref={wire_ref}" in x and "cleanup=" in x
                        and "scaffold-remove" in x for x in recs)
                and not any("stage=uncaught" in x for x in recs),
                f"status={r.status_code} detail={detail!r} ref={wire_ref!r}")

        recs.clear()
        being_left = "w2-agentleft"
        root_left = stations_root / being_left
        for sub in ("out", "intermediate", "reports", "donor", "blocks", "source"):
            (root_left / sub).mkdir(parents=True)
        place_warmstart(af_src, root_left / "out" / f"{being_left}-warmstart.af", being_left)
        (root_left / "intermediate" / "intermediate.json").write_text(
            json.dumps(inter), encoding="utf-8")
        plant_rehearsal(root_left)
        holder["client"] = MoveInMock(
            root_left / "out" / f"{being_left}-warmstart.af")

        def _no_delete(agent_id=None):
            raise RuntimeError("synthetic agent delete")

        holder["client"].agents.delete = _no_delete
        r_left = tc.post(
            f"/api/transporter/stations/{being_left}/movein/apply",
            json={"confirm_phrase": f"MOVE IN {being_left}"})
        detail_left = ""
        try:
            detail_left = str(r_left.json().get("detail") or "")
        except Exception:
            detail_left = r_left.text
        ref_m = re.search(r"\(ref: ([0-9a-fA-F]+)\)", detail_left)
        wire_ref = ref_m.group(1) if ref_m else ""
        same_line = any(
            f"ref={wire_ref}" in x and "cleanup=" in x and "agent-delete" in x
            for x in recs)
        _record("C43 an agent-delete failure does not claim the rollback "
                "succeeded, and the wire reference is the cleanup line",
                r_left.status_code == 500
                and "cleanup was incomplete" in detail_left
                and "was undone" not in detail_left
                and "Nothing is home" not in detail_left
                and "synthetic" not in detail_left
                and bool(wire_ref) and same_line
                and not any("stage=uncaught" in x for x in recs),
                f"status={r_left.status_code} detail={detail_left[:180]!r} "
                f"ref={wire_ref!r}")

        def _http(client, being, agent_id, lease_fd=None, created_tool_ids=None):
            raise HTTPException(409, {"code": "not-a-string"})

        transporter_router._equip_home_bundle = _http
        being2 = "w2-bound2"
        root2 = stations_root / being2
        for sub in ("out", "intermediate", "reports", "donor", "blocks", "source"):
            (root2 / sub).mkdir(parents=True)
        place_warmstart(af_src, root2 / "out" / f"{being2}-warmstart.af", being2)
        (root2 / "intermediate" / "intermediate.json").write_text(
            json.dumps(inter), encoding="utf-8")
        plant_rehearsal(root2)
        holder["client"] = MoveInMock(root2 / "out" / f"{being2}-warmstart.af")
        r2 = tc.post(f"/api/transporter/stations/{being2}/movein/apply",
                     json={"confirm_phrase": f"MOVE IN {being2}"})
        _record("C41 an HTTP refusal with a non-string detail keeps its status",
                r2.status_code == 409 and "HTTPException and cleanup" not in r2.text,
                f"status={r2.status_code} body={r2.text[:120]!r}")
    finally:
        (transporter_router.STATIONS_ROOT, station_mod.STATIONS_ROOT,
         being_config.BEINGS_ROOT, transporter_router._equip_home_bundle,
         shutil.rmtree) = saved
        tl.removeHandler(cap)
        tl.setLevel(saved_level)
        tl.propagate = saved_prop

    node = shutil.which("node")
    if not node:
        _record("C42 card boundary wording skipped — no node", False, "node required")
        return
    html = (TRANSPORTER / "transporter-console.html").read_text(encoding="utf-8")
    parts = [_js_block(html, "STEP_FIX", "const"),
             _js_block(html, "MOVEIN_REFUSAL_FIX", "const"),
             _js_block(html, "moveinRefusalFix")]
    # Kimi M4: the multiple-exports refusal, in the router's OWN words (one
    # newer export, and two), so the card's mapping cannot drift from them.
    exports_words = []
    real_since = transporter_router.station_mod.exports_since_parse
    try:
        for newer in (["b.json"], ["b.json", "c.json"]):
            transporter_router.station_mod.exports_since_parse = \
                lambda root, _n=newer: _n
            exports_words.append(
                transporter_router._unparsed_exports_problem(Path("unused")))
    finally:
        transporter_router.station_mod.exports_since_parse = real_since
    rootp = Path(tempfile.mkdtemp(prefix="hearth-bound-"))
    try:
        script = rootp / "fix.js"
        script.write_text("\n".join(parts) + "\n"
            "const boundary = moveinRefusalFix('internal error (ref: abcd1234)');\n"
            "const rollback = moveinRefusalFix('box tool timed out "
            "(rollback incomplete: scaffold-remove)');\n"
            "const cleanup = moveinRefusalFix('the move-in failed; "
            "cleanup was incomplete — an import or files may remain "
            "(ref: abcd1234)');\n"
            "const renamed = moveinRefusalFix('rename to canonical being name failed');\n"
            "const timed = moveinRefusalFix('box tool timed out');\n"
            "const appeared = moveinRefusalFix(\"being home for 'x' appeared "
            "during move-in — refusing to adopt it\");\n"
            "const pre = moveinRefusalFix(\"typed confirmation phrase does not "
            "match 'MOVE IN x'\");\n"
            "const may = moveinRefusalFix('The arrival\\'s import may already "
            "exist, but the answer never came back');\n"
            f"const exportsOne = moveinRefusalFix({json.dumps(exports_words[0])});\n"
            f"const exportsTwo = moveinRefusalFix({json.dumps(exports_words[1])});\n"
            "const noHead = moveinRefusalFix('warm-start has no system line "
            "— its donor was not made by this station\\'s donor step');\n"
            "console.log(JSON.stringify({fix: boundary, rollback, cleanup, "
            "renamed, timed, appeared, pre, may, exportsOne, exportsTwo, "
            "noHead}));\n",
            encoding="utf-8")
        proc = subprocess.run([node, str(script)], capture_output=True, text=True,
                              timeout=30)
        if proc.returncode != 0:
            _record("C42 the card does not call a boundary error a pre-touch refusal",
                    False, (proc.stderr or "").strip()[:300])
            return
        got = json.loads(proc.stdout.strip().splitlines()[-1])
        fix = got["fix"]
        _record("C42 a boundary error is not a pre-touch refusal or a "
                "finished rollback",
                "refused before touching anything" not in fix
                and "Nothing is home" not in fix
                and "was undone" not in fix,
                fix[:180])
        rollback = got.get("rollback") or ""
        cleanup = got.get("cleanup") or ""
        honest = (
            "refused before touching anything" not in rollback
            and "Nothing is home" not in rollback
            and "was undone" not in rollback
            and "beings" in rollback.lower()
            and "Nothing is home" not in fix
            and "was undone" not in fix
            and "Nothing is home" not in cleanup
            and "was undone" not in cleanup
            and "may remain" in cleanup.lower())
        _record("C44 rollback guidance does not claim a cleanup it cannot prove",
                honest, f"boundary={fix[:120]!r} rollback={rollback[:120]!r}")
        _record("C42y the 'no system line' refusal is a refused-before-touching "
                "answer on the card, not 'cannot tell' (Kimi L12)",
                "refused before touching anything" in (got.get("noHead") or "")
                and "cannot tell" not in (got.get("noHead") or ""),
                (got.get("noHead") or "")[:160])
        for which in ("exportsOne", "exportsTwo"):
            words = got.get(which) or ""
            _record(f"C42x ({which}) the multiple-exports refusal — designed, "
                    "nothing touched — is answered with 'Nothing was touched' "
                    "and the way forward (Advanced → 2 · Parse, then press "
                    "again), never with 'cannot tell whether anything was "
                    "left behind' (Kimi M4)",
                    words.startswith("Nothing was touched.")
                    and "Advanced → 2 · Parse" in words
                    and "press the button again" in words
                    and "cannot tell" not in words, words[:200])
        rolled = "the move-in stopped and was rolled back; nothing was left behind"
        post = {
            "rename": got.get("renamed") or "",
            "timeout": got.get("timed") or "",
            "appeared": got.get("appeared") or "",
        }
        pre_fix = got.get("pre") or ""
        may_fix = got.get("may") or ""
        post_ok = all(
            rolled in v.lower()
            and "refused before touching anything" not in v
            and "nothing was touched" not in v.lower()
            for v in post.values())
        _record("C45 a clean rollback after import does not say nothing "
                "was touched",
                post_ok
                and "refused before touching anything" in pre_fix
                and "nothing was left behind" not in may_fix.lower()
                and "refused before touching anything" not in may_fix,
                f"post={ {k: v[:80] for k, v in post.items()} } "
                f"pre={pre_fix[:80]!r} may={may_fix[:80]!r}")
    finally:
        shutil.rmtree(rootp, ignore_errors=True)


def run_manifest_block(tmp: Path) -> None:
    """L2 — a missing manifest is not reported as left behind."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import station as station_mod
    import being_config

    stations_root = tmp / "stations"
    beings_root = tmp / "beings"
    beings_root.mkdir()
    inter = build_intermediate()
    af_src = emit(tmp, inter, build_donor(), tag="man")
    holder = {"client": None}
    app = FastAPI()
    app.include_router(transporter_router.create_transporter_router(
        get_client=lambda: holder["client"]), prefix="/api/transporter")
    tc = TestClient(app, raise_server_exceptions=False)
    saved = (transporter_router.STATIONS_ROOT, station_mod.STATIONS_ROOT,
             being_config.BEINGS_ROOT, transporter_router._equip_home_bundle,
             being_config.delete_manifest_locked)

    def _station(being: str) -> Path:
        root = stations_root / being
        for sub in ("out", "intermediate", "reports", "donor", "blocks", "source"):
            (root / sub).mkdir(parents=True, exist_ok=True)
        place_warmstart(af_src, root / "out" / f"{being}-warmstart.af", being)
        (root / "intermediate" / "intermediate.json").write_text(
            json.dumps(inter), encoding="utf-8")
        plant_rehearsal(root)
        holder["client"] = MoveInMock(root / "out" / f"{being}-warmstart.af")
        return root

    try:
        transporter_router.STATIONS_ROOT = stations_root
        station_mod.STATIONS_ROOT = stations_root
        being_config.BEINGS_ROOT = beings_root
        _station("w2-noman")

        def _drop_yaml(client, being, agent_id, lease_fd=None,
                       created_tool_ids=None):
            (beings_root / f"{being}.yaml").unlink(missing_ok=True)
            raise HTTPException(500, "forced after the manifest was already gone")

        transporter_router._equip_home_bundle = _drop_yaml
        r = tc.post("/api/transporter/stations/w2-noman/movein/apply",
                    json={"confirm_phrase": "MOVE IN w2-noman"})
        detail = ""
        try:
            detail = str(r.json().get("detail") or "")
        except Exception:
            detail = r.text
        _record("C50 a missing manifest is not called left behind",
                r.status_code >= 400 and "manifest-left" not in detail,
                f"status={r.status_code} detail={detail[:160]!r}")

        _station("w2-mandel")

        def _keep(client, being, agent_id, lease_fd=None, created_tool_ids=None):
            raise HTTPException(500, "forced while the manifest is still ours")

        def _boom_delete(name):
            raise OSError("synthetic manifest delete")

        transporter_router._equip_home_bundle = _keep
        being_config.delete_manifest_locked = _boom_delete
        r2 = tc.post("/api/transporter/stations/w2-mandel/movein/apply",
                     json={"confirm_phrase": "MOVE IN w2-mandel"})
        detail2 = ""
        try:
            detail2 = str(r2.json().get("detail") or "")
        except Exception:
            detail2 = r2.text
        home_gone = not (beings_root / "w2-mandel").exists()
        _record("C51 a failed manifest delete is its own token, and the home "
                "is still removed",
                "manifest-delete" in detail2 and "scaffold-remove" not in detail2
                and home_gone,
                f"status={r2.status_code} home_gone={home_gone} "
                f"detail={detail2[:180]!r}")
    finally:
        (transporter_router.STATIONS_ROOT, station_mod.STATIONS_ROOT,
         being_config.BEINGS_ROOT, transporter_router._equip_home_bundle,
         being_config.delete_manifest_locked) = saved


def run_marker_block(tmp: Path) -> None:
    """F-T6 / F-T1 at the emit: the boundary marker does not count against the
    live-turn cap, and two conversations that had the same title get a marker
    between them once the parse has numbered them."""
    CAP = 8000

    def inter_with(convs_and_lengths):
        turns = []
        for n, (conv, length) in enumerate(convs_and_lengths):
            turns.append({"role": "user", "text": "u" * length,
                          "ts": f"2026-04-01T08:{n:02d}:00+00:00",
                          "source_conv": conv, "source_model": None})
            turns.append({"role": "assistant", "text": f"reply {n}",
                          "ts": f"2026-04-01T08:{n:02d}:30+00:00",
                          "source_conv": conv, "source_model": "ollama/qwen3:32b"})
        return {"being": "probe-w2",
                "source": {"provider": "openwebui", "export": "synthetic",
                           "extracted_at": "2026-07-11T00:00:00+00:00"},
                "memory_blocks": {"persona": "", "human": "", "self_state": "",
                                  "threads": ""},
                "turns": turns,
                "window_policy": {"recent_in_context": 30,
                                  "remainder": "present-not-in-context"}}

    def emitted(tag, convs_and_lengths):
        af = emit(tmp, inter_with(convs_and_lengths), build_donor(), tag=tag,
                  extra=("--max-live-turn-chars", str(CAP)))
        agent = json.loads(af.read_text(encoding="utf-8"))["agents"][0]
        ctx = set(agent["in_context_message_ids"])
        users = [m for m in agent["messages"] if m["role"] == "user"]
        return [(m["content"][0]["text"], m["id"] in ctx) for m in users]

    at_cap = emitted("cap", [("conv one", 10), ("conv two", CAP)])
    over = emitted("over", [("conv one", 10), ("conv two", CAP + 1)])
    _record("M-01 (F-T6) a turn of exactly the cap that opens a new "
            "conversation rides live: its marker is not counted against the cap",
            at_cap[1][0].startswith("[— continued from conversation: “conv two” —]")
            and at_cap[1][0].endswith("u" * CAP) and at_cap[1][1] is True,
            f"live={at_cap[1][1]} len={len(at_cap[1][0])}")
    _record("M-02 (F-T6) control: one character over the cap is still left out "
            "of live memory",
            over[1][1] is False, f"live={over[1][1]}")
    same = emitted("same", [("New chat", 10), ("New chat", 10)])
    import frontend_owui as owui
    def _ow(title, t, text):
        return {"title": title, "chat": {"title": title, "history": {
            "currentId": "b", "messages": {
                "a": {"id": "a", "parentId": None, "childrenIds": ["b"],
                      "role": "user", "content": text, "timestamp": t},
                "b": {"id": "b", "parentId": "a", "childrenIds": [],
                      "role": "assistant", "model": "qwen3:32b",
                      "content": "reply", "timestamp": t + 5}}}}}
    parsed, _pst = owui.build_intermediate(
        [_ow("New chat", 1700000100, "u" * 10),
         _ow("New chat", 1700000200, "v" * 10)],
        being="probe-w2", export_label="synthetic", window=30,
        remainder="present-not-in-context", fallback="ollama/mistral-small:24b",
        extra_map={}, memory_blocks={})
    numbered_af = emit(tmp, parsed, build_donor(), tag="parsed-num",
                       extra=("--max-live-turn-chars", str(CAP)))
    numbered_agent = json.loads(numbered_af.read_text(encoding="utf-8"))["agents"][0]
    numbered = [(m["content"][0]["text"], m["id"] in set(
        numbered_agent["in_context_message_ids"]))
                for m in numbered_agent["messages"] if m["role"] == "user"]
    _record("M-03 (F-T1) two conversations under ONE name get no marker (why "
            "the parse now numbers them); numbered, the second opens with its "
            "own marker",
            not same[1][0].startswith("[—")
            and numbered[1][0].startswith("[— continued from conversation: “New chat ·2” —]"),
            f"same={same[1][0][:20]!r} numbered={numbered[1][0][:50]!r}")


def run_cut_off_block(tmp: Path) -> None:
    """O1-05 — a crossing cut off by a crash or a restart. No recovery
    machinery: the plan and the card say where the steps are."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import station as station_mod
    import being_config

    stations_root = tmp / "stations"
    beings_root = tmp / "beings"
    beings_root.mkdir()
    inter = build_intermediate()
    af_src = emit(tmp, inter, build_donor(), tag="cut")
    holder = {"client": None}
    app = FastAPI()
    app.include_router(transporter_router.create_transporter_router(
        get_client=lambda: holder["client"]), prefix="/api/transporter")
    tc = TestClient(app, raise_server_exceptions=False)
    saved = (transporter_router.STATIONS_ROOT, station_mod.STATIONS_ROOT,
             being_config.BEINGS_ROOT)
    b = "cut-off-check-01"
    try:
        transporter_router.STATIONS_ROOT = stations_root
        station_mod.STATIONS_ROOT = stations_root
        being_config.BEINGS_ROOT = beings_root
        root = stations_root / b
        for sub in ("out", "intermediate", "reports", "donor", "blocks", "source"):
            (root / sub).mkdir(parents=True, exist_ok=True)
        place_warmstart(af_src, root / "out" / f"{b}-warmstart.af", b)
        (root / "intermediate" / "intermediate.json").write_text(
            json.dumps(inter), encoding="utf-8")
        plant_rehearsal(root)
        mk = MoveInMock(root / "out" / f"{b}-warmstart.af")
        # Cut off after the rename, before registration: an agent under the
        # being's name, no manifest, no home.
        mk.agents.list = lambda name=None, limit=None: [
            SimpleNamespace(id="x", name=name)]
        holder["client"] = mk
        plan = tc.post(f"/api/transporter/stations/{b}/movein/plan").json()
        line = next((x for x in plan.get("problems", [])
                     if "a live agent named" in x), "")
        _record("X01 an agent under the name with no manifest (a crossing cut "
                "off before registration): the plan refuses and says a "
                "cut-off leaves no log lines and where the steps are",
                plan.get("ready") is False and "cut off" in line
                and "A crossing that was cut off" in line
                and "move-in rollback" in line,
                f"line={line[:200]!r}")
        apply = tc.post(f"/api/transporter/stations/{b}/movein/apply",
                        json={"confirm_phrase": f"MOVE IN {b}"})
        _record("X02 ...and MOVE IN still refuses it, importing nothing",
                apply.status_code == 409 and "already present" in apply.text
                and not (beings_root / b).exists(),
                f"status={apply.status_code}")
        (beings_root / f"{b}.yaml").write_text("agent_id: x\n", encoding="utf-8")
        plan2 = tc.post(f"/api/transporter/stations/{b}/movein/plan").json()
        line2 = next((x for x in plan2.get("problems", [])
                      if "a live agent named" in x), "")
        _record("X03 with a manifest (a registered being) the same line does "
                "not talk about a cut-off",
                bool(line2) and "cut off" not in line2, f"line={line2[:160]!r}")
    finally:
        (transporter_router.STATIONS_ROOT, station_mod.STATIONS_ROOT,
         being_config.BEINGS_ROOT) = saved

    console = (TRANSPORTER / "transporter-console.html").read_text(encoding="utf-8")
    runbook = (TRANSPORTER / "MOVE_IN_RUNBOOK.md").read_text(encoding="utf-8")
    body = console.split("function unconfirmedArrivalFix(name)", 1)[-1].split(
        "function moveinResume", 1)[0]
    _record("X04 the card's 'registered, but no report of this arrival' stops "
            "(no report, an earlier attempt's report, unreadable, no verdict) "
            "all give the way forward: not again, do not speak yet, and the "
            "runbook part by name — without claiming the being is home",
            console.count("unconfirmedArrivalFix(name)") == 5
            and "not speak to" in body
            and "A crossing that was cut off" in body
            and "is home" not in body,
            f"uses={console.count('unconfirmedArrivalFix(name)')}")
    _record("X05 the runbook part the card names exists, with the exact "
            "commands and the residue report",
            "**A crossing that was cut off**" in runbook
            and "scripts/being_lifecycle.py delete --name <name> --dry-run" in runbook
            and "scripts/residue_report.py" in runbook
            and "after the import, before the rename" in runbook)


def run_home_shape_block(tmp: Path) -> None:
    """D7 — a moved-in home has the rooms and modes of a provisioned one,
    whatever the process umask: every room 0o775, Hands/.queue present,
    Images/.queue setgid 0o2775. Compared with a home the provisioner's own
    helpers make in the same temp folder."""
    import stat
    import being_config
    import provisioner
    import tool_manager

    beings_root = tmp / "beings"
    beings_root.mkdir()
    saved_root = being_config.BEINGS_ROOT
    old_umask = os.umask(0o077)     # a tight umask: plain mkdir would give 0o700
    try:
        being_config.BEINGS_ROOT = beings_root
        b = "shape-check-01"
        (beings_root / b).mkdir(parents=True, exist_ok=False)   # as movein_apply does
        transporter_router._register_being(b, "agent-shape-check")

        ref = beings_root / "shape-ref-01"      # the provisioner's own steps
        res = provisioner.ProvisionResult(status="ok", name="shape-ref-01", kind="being")
        made: list = []
        provisioner._make_dirs([ref], made, res)
        provisioner._make_dirs([ref / f for f in provisioner.BEING_FOLDERS], made, res)
        provisioner._make_dirs([ref / "Images" / ".queue"], made, res)
        provisioner._make_dirs([ref / "Hands" / ".queue"], made, res)
        tool_manager._ensure_image_queue(ref / "Images")        # the image bundle's attach
    finally:
        os.umask(old_umask)
        being_config.BEINGS_ROOT = saved_root

    def shape(home: Path) -> dict:
        out = {".": stat.S_IMODE(home.stat().st_mode)}
        for q in sorted(home.rglob("*")):
            if q.is_dir():
                out[str(q.relative_to(home))] = stat.S_IMODE(q.stat().st_mode)
        return out

    got, want = shape(beings_root / b), shape(ref)
    _record("H01 (D7) a moved-in home has the same rooms and modes as a "
            "provisioned one under a tight umask (all 0o775, Hands/.queue "
            "there, Images/.queue setgid)",
            got == want and got.get("Hands/.queue") == 0o775
            and got.get("Images/.queue") == 0o2775 and got.get(".") == 0o775
            and all(got.get(f) == 0o775 for f in provisioner.BEING_FOLDERS),
            f"got={ {k: oct(v) for k, v in got.items()} } "
            f"want={ {k: oct(v) for k, v in want.items()} }")
    _record("H02 (D7) ...and the manifest is still written (the registration "
            "itself is unchanged)",
            (beings_root / f"{b}.yaml").is_file())


def run_sdk_page_block(tmp: Path) -> None:
    """Sol 1 — the installed SDK pages inside list() before Hearth's guards.

    A real Letta client, retries off, in-memory transport that returns the
    same full page and raises after six requests. The content-free 422 must
    arrive before that tripwire, and the arrival's locks must be released.
    """
    import httpx
    from letta_client import Letta
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import station as station_mod
    import being_config
    import tool_manager

    hits = {"n": 0}

    def _handler(request: httpx.Request) -> httpx.Response:
        hits["n"] += 1
        if hits["n"] > 6:
            raise RuntimeError("sdk page tripwire")
        items = [{
            "id": f"stuck-page-{i:04d}",
            "message_type": "user_message",
            "content": "synthetic",
            "date": "2026-04-01T08:00:00+00:00",
        } for i in range(transporter_router._VERIFY_PAGE)]
        return httpx.Response(200, json=items)

    transport = httpx.MockTransport(_handler)
    http = httpx.Client(transport=transport)
    real = Letta(base_url="http://letta.test", api_key="synthetic",
                 max_retries=0, http_client=http)

    being = "w2-sdkpage"
    stations_root = tmp / "stations"
    beings_root = tmp / "beings"
    beings_root.mkdir(parents=True)
    inter = build_intermediate()
    af_src = emit(tmp, inter, build_donor(), tag="sdk")
    root = stations_root / being
    for sub in ("out", "intermediate", "reports", "donor", "blocks", "source"):
        (root / sub).mkdir(parents=True)
    place_warmstart(af_src, root / "out" / f"{being}-warmstart.af", being)
    (root / "intermediate" / "intermediate.json").write_text(
        json.dumps(inter), encoding="utf-8")
    plant_rehearsal(root)

    class _Hybrid:
        """Real messages.list; every other call is a stub so only paging hits HTTP."""

        def __init__(self):
            self.agents = SimpleNamespace(
                messages=real.agents.messages,
                list=lambda name=None, limit=None: [],
                update=lambda agent_id=None, name=None: None,
                retrieve=lambda agent_id=None: SimpleNamespace(
                    name=being, message_ids=[], system=""),
                delete=lambda agent_id=None: None,
                blocks=SimpleNamespace(list=lambda agent_id=None: af_live_blocks(
                    root / "out" / f"{being}-warmstart.af")),
                tools=SimpleNamespace(list=lambda agent_id=None, limit=None: []),
                import_file=lambda file=None, append_copy_suffix=None, name=None, timeout=None:
                    SimpleNamespace(agent_ids=["aid-sdk"]),
            )
            self.blocks = SimpleNamespace(delete=lambda bid: None)
            self.tools = SimpleNamespace(delete=lambda tid: None)

    holder = {"client": _Hybrid()}
    app = FastAPI()
    app.include_router(
        transporter_router.create_transporter_router(
            get_client=lambda: holder["client"]),
        prefix="/api/transporter")
    tc = TestClient(app, raise_server_exceptions=False)

    saved = (transporter_router.STATIONS_ROOT, station_mod.STATIONS_ROOT,
             being_config.BEINGS_ROOT, tool_manager.ensure_standard,
             transporter_router._equip_home_bundle)
    try:
        transporter_router.STATIONS_ROOT = stations_root
        station_mod.STATIONS_ROOT = stations_root
        being_config.BEINGS_ROOT = beings_root
        tool_manager.ensure_standard = lambda *a, **k: {"status": "ok"}
        transporter_router._equip_home_bundle = (
            lambda client, being, agent_id, lease_fd=None, created_tool_ids=None: {
                "bundles": {"journal": "attached"}, "capabilities_rc": 0,
                "tool_count": 1})
        try:
            r = tc.post(f"/api/transporter/stations/{being}/movein/apply",
                        json={"confirm_phrase": f"MOVE IN {being}"})
            detail = ""
            try:
                detail = str(r.json().get("detail") or "")
            except Exception:
                detail = r.text
            status = r.status_code
        except Exception as e:
            status, detail = 0, f"{type(e).__name__}: {e}"
        import turn_lease as _tl
        try:
            st = tc.get(f"/api/transporter/stations/{being}").json()
            busy = st.get("busy_step")
        except Exception as e:
            busy = f"status-read {type(e).__name__}"
        home = (beings_root / f"{being}.yaml").exists() or (beings_root / being).exists()
        lease = _tl.lease_busy(being)
        outcome = (f"HTTP {status} calls={hits['n']} detail={detail[:120]!r} "
                   f"busy={busy!r} home={home} lease={lease}")
        ok = (status == 422 and hits["n"] <= 6
              and "stopped advancing" in detail
              and "sdk page tripwire" not in detail
              and "stuck-page-" not in detail
              and "synthetic" not in detail
              and busy is None and not home and lease is False)
        _record("P15 the installed SDK's repeated full page stops with a "
                "content-free 422 before the six-request tripwire, and the "
                "arrival lock, home and lease are released",
                ok, outcome)
    finally:
        (transporter_router.STATIONS_ROOT, station_mod.STATIONS_ROOT,
         being_config.BEINGS_ROOT, tool_manager.ensure_standard,
         transporter_router._equip_home_bundle) = saved
        http.close()


def run_provisioner_name_block(tmp: Path) -> None:
    """A list that returns only a longer name must not refuse provisioning.
    An exact name still must."""
    sys.path.insert(0, str(REPO / "scripts"))
    import provisioner

    saved = (provisioner.BEINGS_ROOT, provisioner.PROBES_DIR)
    beings = tmp / "prov-beings"
    probes = tmp / "prov-probes"
    beings.mkdir()
    probes.mkdir()

    def client_for(listed):
        created = []

        def _list(name=None, limit=None):
            return list(listed)

        def _create(**kw):
            created.append(kw.get("name"))
            raise RuntimeError("past-uniqueness")

        return SimpleNamespace(
            agents=SimpleNamespace(list=_list, create=_create)), created

    try:
        provisioner.BEINGS_ROOT = beings
        provisioner.PROBES_DIR = probes
        probe = "hearth-probe-donor-an"
        longer = SimpleNamespace(id="longer-aid", name=probe + "-two")
        exact = SimpleNamespace(id="exact-aid", name=probe)
        cfg = {"name": probe, "category": "api-behavior",
               "purpose": "unit: exact name", "tools": []}
        only_longer, _ = client_for([longer])
        try:
            got = provisioner._validate_probe_cfg(only_longer, cfg)
            probe_ok = got == probe
            probe_err = ""
        except provisioner.ProvisionError as exc:
            probe_ok = False
            probe_err = str(exc)
        exact_client, _ = client_for([exact])
        try:
            provisioner._validate_probe_cfg(exact_client, cfg)
            exact_refused = False
            exact_err = "returned"
        except provisioner.ProvisionError as exc:
            exact_refused = "already exists" in str(exc)
            exact_err = str(exc)
        _record("N04 probe provisioning does not refuse a list that returns "
                "only a longer name, and still refuses the exact name",
                probe_ok and exact_refused,
                f"probe_ok={probe_ok} err={probe_err!r} "
                f"exact_refused={exact_refused} exact_err={exact_err!r}")

        being = "prefix-01"
        being_longer = SimpleNamespace(id="being-longer", name=being + "-two")
        being_exact = SimpleNamespace(id="being-exact", name=being)
        bcfg = {"name": being, "model": "ollama/mistral-small:24b"}
        b_client, b_created = client_for([being_longer])
        b_res = provisioner.provision_being(b_client, bcfg)
        e_client, e_created = client_for([being_exact])
        e_res = provisioner.provision_being(e_client, bcfg)
        _record("N05 being provisioning does not refuse a list that returns "
                "only a longer name, and still refuses the exact name",
                b_res.status != "failed"
                and "already exists" not in (b_res.error or "")
                and b_created == [being]
                and e_res.status == "failed"
                and "already exists" in (e_res.error or "")
                and e_created == [],
                f"longer status={b_res.status} err={(b_res.error or '')[:160]!r} "
                f"created={b_created} exact status={e_res.status} "
                f"err={(e_res.error or '')[:160]!r} created={e_created}")
    finally:
        provisioner.BEINGS_ROOT, provisioner.PROBES_DIR = saved


def run_exact_name_block(tmp: Path) -> None:
    """audit T1: agents.list(name=) can return a longer name. That agent is
    not this arrival. Plan and apply must not 409 on it; the donor must not
    export it; the orphan sweep must not delete it."""
    sys.path.insert(0, str(REPO / "scripts"))
    import station as station_mod
    import being_config
    import tool_manager
    import provisioner
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    stations_root = tmp / "stations-exact"
    beings_root = tmp / "beings-exact"
    beings_root.mkdir(parents=True)
    being = "prefix-01"
    longer_name = being + "-two"
    longer = SimpleNamespace(id="other-aid", name=longer_name)
    exported: list = []
    deleted: list = []
    scripts: list = []

    def fake_ensure(client, agent_id, name, ident, *, created_tool_ids=None):
        return {"status": "ok", "name": name,
                "results": [dict(r) for r in GOOD_ROWS]}

    def fake_run_script(argv, *, with_stderr=False, pass_fds=()):
        scripts.append([str(a) for a in argv])
        s = " ".join(str(a) for a in argv)
        if "apply_capabilities" in s:
            return (0, "")
        if "export_af_snapshot" in s:
            fresh = tmp / "fresh-export.af"
            fresh.write_text("{}", encoding="utf-8")
            return (0, f"output: {fresh}\n", "") if not with_stderr else (
                0, f"output: {fresh}\n", "")
        if "snapshot_create" in s:
            return (0, "snapshot_id: snap-0001\ndirectory: dir\n"
                       "verification: ok\n", "") if with_stderr else (
                0, "snapshot_id: snap-0001\ndirectory: dir\nverification: ok\n")
        if "probe_lifecycle" in s:
            return (0, "")
        raise AssertionError(f"unexpected script: {s}")

    holder: dict = {"client": None}
    app = FastAPI()
    app.include_router(
        transporter_router.create_transporter_router(
            get_client=lambda: holder["client"]),
        prefix="/api/transporter")
    tc = TestClient(app, raise_server_exceptions=False)
    P = "/api/transporter"
    inter = build_intermediate()
    af_src = emit(tmp, inter, build_donor(), tag="exact")

    def station_for(name: str) -> Path:
        root = stations_root / name
        for sub in ("out", "intermediate", "reports", "donor", "blocks", "source"):
            (root / sub).mkdir(parents=True, exist_ok=True)
        doc = json.loads(af_src.read_text(encoding="utf-8"))
        doc["agents"][0]["system"] = f"You are {name}, a being in the Hearth."
        (root / "out" / f"{name}-warmstart.af").write_text(
            json.dumps(doc), encoding="utf-8")
        (root / "intermediate" / "intermediate.json").write_text(
            json.dumps(inter), encoding="utf-8")
        return root

    saved = (transporter_router.STATIONS_ROOT, station_mod.STATIONS_ROOT,
             being_config.BEINGS_ROOT, tool_manager.ensure_standard,
             provisioner._attach_custom_group, transporter_router._run_script,
             provisioner.provision_probe)
    try:
        transporter_router.STATIONS_ROOT = stations_root
        station_mod.STATIONS_ROOT = stations_root
        being_config.BEINGS_ROOT = beings_root
        tool_manager.ensure_standard = fake_ensure
        provisioner._attach_custom_group = lambda *a, **k: None
        transporter_router._run_script = fake_run_script

        root = station_for(being)
        plant_rehearsal(root, "pass")
        mk = MoveInMock(root / "out" / f"{being}-warmstart.af")
        mk.agents.list = lambda name=None, limit=None: [longer]
        mk.agents.export_file = lambda agent_id=None: exported.append(agent_id) or "{}"
        real_delete = mk.agents.delete

        def _delete(agent_id=None):
            deleted.append(agent_id)
            return real_delete(agent_id=agent_id)

        mk.agents.delete = _delete
        holder["client"] = mk

        plan = tc.post(f"{P}/stations/{being}/movein/plan").json()
        apply = tc.post(f"{P}/stations/{being}/movein/apply",
                        json={"confirm_phrase": f"MOVE IN {being}"})
        body = {}
        detail = ""
        try:
            body = apply.json() or {}
        except Exception:
            body = {}
        if apply.status_code != 200:
            detail = str(body.get("detail", apply.text))
        _record("N01 a list that returns only a longer name does not refuse "
                "the plan or the apply (200), and that agent is not deleted "
                "or exported",
                plan.get("ready") is True
                and not any("already exists" in p for p in plan.get("problems", []))
                and apply.status_code == 200
                and body.get("ok") is True
                and body.get("step") == "move-in"
                and "other-aid" not in deleted
                and "other-aid" not in exported
                and longer_name not in " ".join(" ".join(s) for s in scripts),
                f"ready={plan.get('ready')} problems={plan.get('problems')} "
                f"apply={apply.status_code} {detail[:180]} "
                f"deleted={deleted} exported={exported}")

        # Donor: the list hit is a longer probe name. Do not export it.
        donor_being = "prefix-02"
        (stations_root / donor_being).mkdir(parents=True)
        donor_name = f"hearth-probe-donor-{donor_being}"
        donor_longer = SimpleNamespace(id="donor-other", name=donor_name + "-two")
        donor_exported: list = []
        donor_deleted: list = []

        def _prov(client, cfg):
            return provisioner.ProvisionResult(
                status="ok", name=cfg["name"], kind="probe", agent_created=True)

        provisioner.provision_probe = _prov
        holder["client"] = SimpleNamespace(
            agents=SimpleNamespace(
                list=lambda name=None, limit=None: [donor_longer],
                export_file=lambda agent_id=None: donor_exported.append(agent_id) or "{}",
                delete=lambda agent_id=None: donor_deleted.append(agent_id),
            ))
        d = tc.post(f"{P}/stations/{donor_being}/donor/provision",
                    json={"confirm_phrase": f"DONOR {donor_being}"})
        try:
            d_detail = str((d.json() or {}).get("detail", d.text))
        except Exception:
            d_detail = d.text
        _record("N02 donor does not export or delete the longer-named agent",
                d.status_code == 422 and "donor not found" in d_detail
                and not donor_exported and "donor-other" not in donor_deleted
                and donor_name + "-two" not in " ".join(
                    " ".join(s) for s in scripts),
                f"status={d.status_code} {d_detail[:160]} "
                f"exported={donor_exported} deleted={donor_deleted}")

        sweep_deleted: list = []
        sweep_client = SimpleNamespace(
            agents=SimpleNamespace(
                list=lambda name=None, limit=None: [
                    SimpleNamespace(id="sweep-other", name=(name or "") + "-two")],
                delete=lambda agent_id=None: sweep_deleted.append(agent_id),
                blocks=SimpleNamespace(list=lambda agent_id=None: []),
            ),
            blocks=SimpleNamespace(delete=lambda bid: None),
        )
        af = root / "out" / f"{being}-warmstart.af"
        transporter_router._sweep_import_orphan(
            sweep_client, af, "rehearse", being,
            explicit_name="hearth-probe-exact")
        _record("N03 the orphan sweep does not delete a longer probe name",
                sweep_deleted == [], f"deleted={sweep_deleted}")

        # The exact agent is on a later page unless the list is asked for a
        # generous limit. Without that, the plan would say the name is free.
        page_being = "prefix-03"
        page_root = station_for(page_being)
        plant_rehearsal(page_root, "pass")
        seen = {}

        def _page_list(name=None, limit=None):
            seen["limit"] = limit
            longer = SimpleNamespace(id="page-other", name=(name or "") + "-two")
            if (limit is not None
                    and int(limit) >= transporter_router._AGENT_NAME_LIST_LIMIT):
                return [SimpleNamespace(id="page-exact", name=name), longer]
            return [longer]

        page_mk = MoveInMock(page_root / "out" / f"{page_being}-warmstart.af")
        page_mk.agents.list = _page_list
        holder["client"] = page_mk
        plan_p = tc.post(f"{P}/stations/{page_being}/movein/plan").json()
        apply_p = tc.post(f"{P}/stations/{page_being}/movein/apply",
                          json={"confirm_phrase": f"MOVE IN {page_being}"})
        _record("N06 an exact name past the default page is still a refusal",
                seen.get("limit") == transporter_router._AGENT_NAME_LIST_LIMIT
                and plan_p.get("ready") is False
                and any("already exists" in p for p in plan_p.get("problems", []))
                and apply_p.status_code == 409,
                f"limit={seen.get('limit')} ready={plan_p.get('ready')} "
                f"problems={plan_p.get('problems')} apply={apply_p.status_code}")
    finally:
        (transporter_router.STATIONS_ROOT, station_mod.STATIONS_ROOT,
         being_config.BEINGS_ROOT, tool_manager.ensure_standard,
         provisioner._attach_custom_group, transporter_router._run_script,
         provisioner.provision_probe) = saved


def run_chatgpt_titles_block() -> None:
    """audit T3: ChatGPT duplicate and blank titles are numbered, and the
    report says how many."""
    import frontend_chatgpt as cg

    def one(title, t, text):
        return {
            "title": title, "current_node": "a",
            "mapping": {
                "u": {"id": "u", "parent": None, "children": ["a"],
                      "message": {"author": {"role": "user"}, "create_time": t,
                                  "content": {"content_type": "text",
                                              "parts": [text]},
                                  "metadata": {}}},
                "a": {"id": "a", "parent": "u", "children": [],
                      "message": {"author": {"role": "assistant"},
                                  "create_time": t + 5,
                                  "content": {"content_type": "text",
                                              "parts": ["reply"]},
                                  "metadata": {"model_slug": "gpt-4o"}}},
            },
        }

    export = [one("New chat", 1700000300, "third"),
              one("New chat", 1700000100, "first"),
              one("", 1700000200, "blank"),
              one("Untitled", 1700000400, "named")]
    doc, stats = cg.build_intermediate(
        export, being="probe", export_label="synthetic", window=30,
        remainder="present-not-in-context", fallback="ollama/x",
        extra_map={}, memory_blocks={})
    convs = [t["source_conv"] for t in doc["turns"] if t["role"] == "user"]
    # Job 1 T2: the analysis-channel drop, on build_intermediate itself.
    analysis = {
        "author": {"role": "assistant"}, "create_time": 1700000120,
        "content": {"content_type": "text", "parts": ["private draft thinking"]},
        "metadata": {"model_slug": "o3", "channel": "analysis"},
    }
    aside = {
        "author": {"role": "assistant"}, "create_time": 1700000125,
        "content": {"content_type": "text", "parts": ["a note before the tool"]},
        "metadata": {"model_slug": "o3"}, "channel": "commentary",
    }
    final = {
        "author": {"role": "assistant"}, "create_time": 1700000130,
        "content": {"content_type": "text", "parts": ["the answer"]},
        "metadata": {"model_slug": "o3", "channel": "final"},
    }
    foreign = [{
        "title": "Foreign", "current_node": "f4",
        "mapping": {
            "f1": {"id": "f1", "parent": None, "children": ["f2"],
                   "message": {"author": {"role": "user"}, "create_time": 1700000110,
                               "content": {"content_type": "text", "parts": ["question"]},
                               "metadata": {}}},
            "f2": {"id": "f2", "parent": "f1", "children": ["f3"], "message": analysis},
            "f3": {"id": "f3", "parent": "f2", "children": ["f4"], "message": aside},
            "f4": {"id": "f4", "parent": "f3", "children": [], "message": final},
        },
    }]
    doc_f, stats_f = cg.build_intermediate(
        foreign, being="probe", export_label="synthetic", window=30,
        remainder="present-not-in-context", fallback="ollama/x",
        extra_map={}, memory_blocks={})
    texts_f = [t["text"] for t in doc_f["turns"]]
    _record("G02 ChatGPT build_intermediate drops the analysis channel and "
            "keeps the words around it",
            texts_f == ["question", "a note before the tool", "the answer"]
            and stats_f.get("dropped_reasoning_channel") == 1,
            f"texts={texts_f} dropped={stats_f.get('dropped_reasoning_channel')}")
    _record("G01 ChatGPT duplicate and blank titles are numbered, and the "
            "report counts them",
            convs == ["New chat", "Untitled", "New chat ·2", "Untitled ·2"]
            and stats.get("duplicate_titles") == 2,
            f"convs={convs} duplicate_titles={stats.get('duplicate_titles')}")


def main() -> int:
    print("Probe — transporter move-in units (deep-scan fix Wave 2)")
    with tempfile.TemporaryDirectory() as td:
        run_v_block(Path(td))
    with tempfile.TemporaryDirectory() as td:
        run_e_block(Path(td))
    with tempfile.TemporaryDirectory() as td:
        run_o_block(Path(td))
    with tempfile.TemporaryDirectory() as td:
        run_r_block(Path(td))
    with tempfile.TemporaryDirectory() as td:
        run_built_from_block(Path(td))
    with tempfile.TemporaryDirectory() as td:
        run_long_turn_block(Path(td))
    with tempfile.TemporaryDirectory() as td:
        run_f_block(Path(td))
    with tempfile.TemporaryDirectory() as td:
        run_l_block(Path(td))
    with tempfile.TemporaryDirectory() as td:
        run_s_block(Path(td))
    with tempfile.TemporaryDirectory() as td:
        run_page_block(Path(td))
    with tempfile.TemporaryDirectory() as td:
        run_sdk_page_block(Path(td))
    with tempfile.TemporaryDirectory() as td:
        run_resume_block(Path(td))
    run_refresh_block()
    with tempfile.TemporaryDirectory() as td:
        run_cleanup_carry_block(Path(td))
    with tempfile.TemporaryDirectory() as td:
        run_warning_resume_block()
        run_rehearse_gate_block(Path(td))
    with tempfile.TemporaryDirectory() as td:
        run_boundary_block(Path(td))
    with tempfile.TemporaryDirectory() as td:
        run_manifest_block(Path(td))
    with tempfile.TemporaryDirectory() as td:
        run_b2_block(Path(td))
    with tempfile.TemporaryDirectory() as td:
        run_home_shape_block(Path(td))
    with tempfile.TemporaryDirectory() as td:
        run_cut_off_block(Path(td))
    with tempfile.TemporaryDirectory() as td:
        run_marker_block(Path(td))
    with tempfile.TemporaryDirectory() as td:
        run_exact_name_block(Path(td))
        run_provisioner_name_block(Path(td))
    run_chatgpt_titles_block()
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
