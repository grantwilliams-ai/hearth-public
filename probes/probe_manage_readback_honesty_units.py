#!/usr/bin/env python3
"""Read-back honesty units for manage_router apply routes (BUG-29/30/31/32).

Hermetic. Reuses the fake clients + the whole router/TestClient build machinery
from probe_conc001_inprocess_routes_lock_lease_units by temporarily swapping the
route's client factory for one whose READ-BACK is deliberately dishonest, then
asserts the response tells the truth rather than claiming a clean success:

  BUG-29  system_apply       — a TRUNCATED write reads back "changed" but NOT
                               "took"; the response must say took:false + warn.
  BUG-30  block_create_apply — a failed post-attach read-back must NOT say
                               "created and attached"; attached:false + warn.
  BUG-31  compaction_prompt  — a spurious duplicate tools.list row must NOT fire
                               a false "tool count changed" (dedupe-by-ID).
  BUG-32  compaction_manual  — a >1000-row history saturates the count cap, so
                               "after >= before" is vacuous; durable must be null.

No live Letta. Run: .venv/bin/python probes/probe_manage_readback_honesty_units.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent          # probes/
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "scripts"))

import probe_conc001_inprocess_routes_lock_lease_units as conc  # noqa: E402

_results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    _results.append((name, ok, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


def _drive_with(route: str, factory):
    """Run conc.drive(route) (free path -> 200) with the route's client factory
    swapped for `factory`; returns the parsed JSON body."""
    status, body = _drive_status(route, factory)
    if status == 200:
        return body
    return {"_status": status, **(body if isinstance(body, dict) else {})}


def _drive_status(route: str, factory):
    spec = conc._ROUTES[route]
    orig = spec["client"]
    spec["client"] = factory
    try:
        resp, *_ = conc.drive(route)
    finally:
        spec["client"] = orig
    try:
        body = resp.json()
    except ValueError:
        body = {}
    return resp.status_code, body if isinstance(body, dict) else {}


# ── dishonest client factories (reusing conc001's honest fakes) ──────────────
def _sys_trunc_factory():
    """system_apply: update() stores a TRUNCATED system, so the read-back
    differs from before (changed) but not from the request (not took)."""
    c = conc._SysClient()

    def _upd(agent_id=None, system=None, llm_config=None):
        c.mutations.append(("update", system))
        if system is not None:
            c.state = conc._SysState(system=system[:3])   # truncated
    c.agents.update = _upd
    return c


def _cw_unstick_factory():
    c = conc._CwClient()

    def _upd(agent_id=None, llm_config=None):
        c.mutations.append(("update", llm_config))

    c.agents.update = _upd
    return c


def _comp_unstick_factory():
    c = conc._CompClient()

    def _upd(agent_id=None, compaction_settings=None, **kw):
        c.mutations.append(("update", compaction_settings))

    c.agents.update = _upd
    return c


def _block_unstick_factory():
    """block_apply: update returns without the stored text changing."""
    c = conc._BlockClient()

    def _upd(agent_id=None, block_label=None, value=None, **kw):
        c.mutations.append(("update", block_label))

    c.agents.blocks.update = _upd
    return c


def _block_readback_fails_factory():
    """block_apply: the write is sent, then the read-back itself fails."""
    c = conc._BlockClient()

    def _list(agent_id=None):
        if c.mutations:
            raise RuntimeError("synthetic read-back failure")
        return [c.block]

    c.agents.blocks.list = _list
    return c


def _blockcreate_noattach_factory():
    """block_create_apply: attach records a mutation (does not raise, so no
    rollback) but the read-back list never shows the block -> attached false."""
    c = conc._BlockCreateClient()
    c.agents.blocks.list = lambda agent_id=None: []       # read-back sees nothing
    return c


def _comp_duptool_factory():
    """compaction_prompt_apply: tools.list grows a DUPLICATE-ID row between the
    before/after reads. Raw len -> 1 then 2 (a false 'changed'); dedupe -> 1==1."""
    c = conc._CompClient()
    dup = conc._Tool("t1", "journal_write_x")
    calls = {"n": 0}

    def _list(agent_id=None, limit=None):
        calls["n"] += 1
        return [dup] if calls["n"] == 1 else [dup, dup]   # duplicate id in the after-read
    c.agents.tools.list = _list
    return c


def _comp_capsat_factory():
    """compaction_manual_apply: the persisted-count probe saturates at the
    1000-row cap both before and after, so 'after >= before' is vacuous."""
    c = conc._CompClient()
    big = ["p"] * 1000
    c.agents.messages.list = (
        lambda agent_id=None, limit=None, conversation_id=None, order=None: list(big))
    return c


def run() -> None:
    print("Probe — manage_router read-back honesty (BUG-29/30/31/32)")

    # BUG-29 / P2 — system_apply: truncated write is not a success.
    status, body = _drive_status("system", _sys_trunc_factory)
    check("P2 truncated system read-back is applied false, not a success",
          status == 500 and body.get("applied") is False
          and body.get("detail") == "system prompt did not read back as set"
          and "System instructions updated" not in str(body),
          f"status={status} body={body}")

    # P2 — the other applies: a read-back miss is not a success toast.
    for route, factory, phrase, success in (
            ("context", _cw_unstick_factory,
             "context_window did not read back as set", "Context window updated"),
            ("compaction", _comp_unstick_factory,
             "one or more fields did not read back as set: clip_chars",
             "Compaction settings updated"),
            ("compaction_prompt", _comp_unstick_factory,
             "summary prompt did not read back as set",
             "Compaction summary prompt updated"),
    ):
        status, body = _drive_status(route, factory)
        check(f"P2 {route} read-back miss is applied false, not a success",
              status == 500 and body.get("applied") is False
              and body.get("detail") == phrase
              and success not in str(body),
              f"status={status} body={body}")

    page = (HERE.parent / "being-manager.html").read_text(encoding="utf-8")
    for fn in ("runRuntimeApply", "runCwApply", "runCompApply",
               "runSpApply", "runSystemApply"):
        start = page.find(f"async function {fn}(")
        chunk = page[start:start + 5000]
        check(f"P2 {fn} treats applied false as not a success",
              start >= 0 and "body.applied" in chunk and "body.detail" in chunk,
              fn)

    # P1 — block_apply: a write that does not stick is not "Block updated."
    status, body = _drive_status("block", _block_unstick_factory)
    check("P1 a block write that does not stick is refused, not Block updated",
          status == 409 and body.get("applied") is False
          and body.get("detail") == (
              "the memory was not saved — the stored text does not match")
          and "Block updated" not in str(body),
          f"status={status} body={body}")

    status, body = _drive_status("block", _block_readback_fails_factory)
    detail = body.get("detail") or ""
    check("P1 a block read-back that cannot be done does not claim the memory was not saved",
          status == 500 and body.get("applied") is False
          and body.get("load_current") is True
          and detail == (
              "the save was sent but could not be confirmed. Press Load "
              "current text to see what is stored.")
          and "was not saved" not in detail
          and "Block updated" not in str(body),
          f"status={status} body={body}")
    start = page.find("function doBlockApply(")
    chunk = page[start:start + 4000]
    check("P1 an unconfirmed block save offers Load current text, not another Apply",
          "res.loadCurrent" in chunk and "Load current text" in chunk
          and "body.load_current" in page,
          "page does not offer Load current text for an unconfirmed save")

    # BUG-30 — block_create_apply: attach not confirmed -> attached:false + warning
    d = _drive_with("block_create", _blockcreate_noattach_factory)
    check("BUG-30 unconfirmed attach -> attached:false, applied:true",
          d.get("attached") is False and d.get("applied") is True,
          f"attached={d.get('attached')}")
    check("BUG-30 message no longer claims 'attached'; warns",
          "and attached" not in (d.get("message") or "")
          and "attach did not read back" in (d.get("warning") or ""),
          f"message={d.get('message')!r} warning={d.get('warning')!r}")

    # BUG-31 — compaction_prompt: duplicate tool row must not fire a false warning
    d = _drive_with("compaction_prompt", _comp_duptool_factory)
    check("BUG-31 duplicate tools row -> tools_unchanged:true (deduped)",
          d.get("tools_unchanged") is True,
          f"tools_unchanged={d.get('tools_unchanged')}")
    check("BUG-31 no false 'tool count changed' warning",
          "tool count changed" not in (d.get("warning") or ""),
          f"warning={d.get('warning')!r}")

    # BUG-32 — compaction_manual: count-cap saturation -> durable:null + warning
    d = _drive_with("compaction_manual", _comp_capsat_factory)
    check("BUG-32 count-cap saturation -> durable:null (not a false all-clear)",
          d.get("durable") is None, f"durable={d.get('durable')!r}")
    check("BUG-32 warns 'durability unverified … cap'",
          "durability unverified" in (d.get("warning") or ""),
          f"warning={d.get('warning')!r}")

    # OBS-b — tool_manager.ensure_standard must not mask a repair_bundle refusal
    # as status "attached" with count 0 (the move-in verdict, BUG-18, reads it).
    import tool_manager
    import provisioner
    _keys = [k for k in provisioner.BEING_BUNDLE
             if tool_manager.TOOL_CATALOG.get(k)
             and tool_manager.TOOL_CATALOG[k]["defer_to"] != "capability"]
    _target = _keys[0]
    _orig_repair = tool_manager.repair_bundle
    _orig_attached = tool_manager._attached_map
    tool_manager._attached_map = lambda client, agent_id: {}   # nothing attached
    tool_manager.repair_bundle = (
        lambda client, agent_id, name, ident, key, *, created_tool_ids=None:
        {"status": "refused", "key": key, "reason": "not manageable"}
        if key == _target else
        {"status": "ok", "key": key, "repaired": [], "count": 0})
    try:
        _out = tool_manager.ensure_standard(None, "agent-x", "anya", "anya")
    finally:
        tool_manager.repair_bundle = _orig_repair
        tool_manager._attached_map = _orig_attached
    _row = {r["key"]: r for r in _out["results"]}.get(_target, {})
    check("OBS-b ensure_standard records a repair refusal honestly, not 'attached'",
          _row.get("status") == "refused" and _row.get("reason") == "not manageable",
          f"row={_row}")

    # Leakage floor: no agent_id in any body we drove.
    leaked = [b for b in conc._LEAK_NEEDLES if conc.AGENT_ID in b]
    check("leak scan (no agent_id in any response body)", not leaked,
          f"leaks={len(leaked)}")


def main() -> int:
    run()
    passed = sum(1 for _, ok, _ in _results if ok)
    total = len(_results)
    print("\n" + "=" * 60)
    print(f"RESULT: {passed}/{total} checks passed" if passed == total
          else f"{passed}/{total} passed — {total - passed} FAILED")
    print("=" * 60)
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
