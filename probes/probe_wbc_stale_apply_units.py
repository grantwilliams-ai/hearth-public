#!/usr/bin/env python3
"""Probe — a Well-Being Center result stays with the being it belongs to
(readiness pass 2026-10-10, Stream E; GPT 6.1 Sol finding 5).

The defect: an apply handler awaits the server, and only AFTER the answer
arrives did it check that the being on screen is still the one the request was
for — the result, the cleared preview, the cleared inputs and the toast had
already been written. With two residents, applying to A and switching to B
showed A's result in B's panel and wiped B's half-typed inputs.

The page's own script is run under node against the DOM stand-in the
autonomous-Sessions probe already uses (this file is the only pin for the
finding, so a missing node FAILS it rather than skipping). Every awaited mutation handler is driven three ways with the server
answer held back on a fake that settles only when the harness says so — so
nothing here can loop or buffer:

  switched-ok    apply to A, select B, A's request succeeds
  switched-fail  apply to A, select B, A's request is refused
  same-ok        apply to A, stay on A, the request succeeds (the control:
                 the result must still land and the panel must re-render)

For the two switched cases nothing of A's may reach shared page state, B's
in-progress inputs and the page data must be byte-for-byte as they were, the
page must not re-render, and one plain toast must name A.

Run (always with a private turn store, warnings folder and temp folder):
    HEARTH_TURN_STORE=<scratch>/turns.sqlite3 HEARTH_WARNINGS_DIR=<scratch>/warnings \\
    TMPDIR=<scratch>/tmp timeout 120 .venv/bin/python3 probes/probe_wbc_stale_apply_units.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(HERE))

from probe_sessions_switch_units import _DOM, _run_node, _script_block  # noqa: E402

PAGE = REPO / "being-manager.html"
A = "alpha-test-01"
B = "beta-test-01"

_results: list[tuple[str, bool, str]] = []


def check(case: str, ok: bool, detail: str = "") -> None:
    _results.append((case, bool(ok), detail))
    line = f"  [{'PASS' if ok else 'FAIL'}] {case}"
    if detail and not ok:
        line += f" — {detail}"
    print(line)


_HARNESS = r"""
;(async function () {
  var A = 'alpha-test-01', B = 'beta-test-01';
  var toasts = [], renders = 0, pendings = [], out = {};
  var holdNext = false, apiHeld = null;
  toast = function (m) { toasts.push(String(m)); };
  renderDetail = function () { renders++; };
  // api answers at once, except the ONE read the harness holds back (the
  // follow-up fetch an apply makes after its own answer arrives).
  api = async function () {
    if (holdNext) {
      holdNext = false;
      return new Promise(function (res) { apiHeld = res; });
    }
    return { fresh: true, value: 'v' };
  };
  // every page fetch waits for the harness; the apply request is the first one
  fetch = function () { return new Promise(function (res) { pendings.push(res); }); };
  collectRuntimeChanges = function () { return { params: { temperature: 0.5 }, errors: [] }; };
  systemOriginal = function () { return 'orig'; };
  var LONG = new Array(501).join('x') + '\nsecond line of the refusal';
  var PAUSED = "Sleeptime's worker could not be checked after this change. " +
               'This being is paused. Press Repair on its Sleeptime card.';
  var NOT_IN_VIEW = "block not yet in the being's view — the next block save, " +
                    'memory edit or compaction brings it in';
  var answer = null;      // one case's own server answer (else the stock one)
  function finish(ok, longDetail) {
    var body = answer || (ok ? { status: 'ok', applied: true, message: 'done', label: 'persona' }
                             : { detail: longDetail ? LONG : 'refused for test' });
    pendings[0]({ ok: ok, status: ok ? 200 : 409, json: async function () { return body; } });
  }
  async function settle() { for (var i = 0; i < 40; i++) await Promise.resolve(); }
  function sel(n) { return { type: 'being', name: n, status: 'active', model: null }; }
  function dom() { return document.createElement('div'); }
  function btn() { return document.createElement('button'); }

  // Each spec: setA() = what A's panel holds when Apply is pressed; start() =
  // the handler call; setB() = what B's panel holds once the Steward has
  // switched (selectItem cleared the slots, then B's own inputs were typed);
  // leaked() = true if A's result is visible in shared state; landed() = true
  // if the result reached the panel it belongs to; bOk() = B's inputs intact.
  var specs = {
    runtime: {
      setA: function () { runtimeEdits = { a: 1 }; runtimeReq = { a: 1 }; runtimeApplyResult = null; },
      start: function () { return doRuntimeApply(dom(), 'RUNTIME ' + A); },
      setB: function () { runtimeEdits = { b: 'typed' }; runtimeReq = { b: 1 }; runtimeApplyResult = null; },
      leaked: function () { return runtimeApplyResult !== null; },
      landed: function () { return runtimeApplyResult !== null; },
      bOk: function () { return runtimeEdits && runtimeEdits.b === 'typed' && runtimeReq && runtimeReq.b === 1; },
    },
    context_window: {
      setA: function () { cwReq = 100000; cwEdit = 100000; cwApplyResult = null; },
      start: function () { return doCwApply(dom(), 'CONTEXT ' + A); },
      setB: function () { cwReq = 50000; cwEdit = 50001; cwApplyResult = null; },
      leaked: function () { return cwApplyResult !== null; },
      landed: function () { return cwApplyResult !== null; },
      bOk: function () { return cwReq === 50000 && cwEdit === 50001; },
    },
    compaction: {
      setA: function () { compReq = { clip_chars: 5 }; compEdit = { clip_chars: 5 }; compApplyResult = null; },
      start: function () { return doCompApply(dom(), 'COMPACTION ' + A); },
      setB: function () { compReq = { clip_chars: 9 }; compEdit = { clip_chars: 9 }; compApplyResult = null; },
      leaked: function () { return compApplyResult !== null; },
      landed: function () { return compApplyResult !== null; },
      bOk: function () { return compReq && compReq.clip_chars === 9 && compEdit && compEdit.clip_chars === 9; },
    },
    manual_compact: {
      setA: function () { mcReq = true; mcApplyResult = null; },
      start: function () { return doMcApply(dom(), 'COMPACT-NOW ' + A); },
      setB: function () { mcReq = true; mcApplyResult = null; },
      leaked: function () { return mcApplyResult !== null; },
      landed: function () { return mcApplyResult !== null; },
      bOk: function () { return mcReq === true; },
    },
    summary_prompt: {
      setA: function () { spBaseline = 'old'; spEdit = 'new'; spReq = true; spApplyResult = null; },
      start: function () { return doSpApply(dom(), 'SUMMARY PROMPT ' + A); },
      setB: function () { spBaseline = 'B base'; spEdit = 'B draft'; spReq = true; spApplyResult = null; },
      leaked: function () { return spApplyResult !== null; },
      landed: function () { return spApplyResult !== null; },
      bOk: function () { return spBaseline === 'B base' && spEdit === 'B draft' && spReq === true; },
    },
    input_policy: {
      setA: function () { lipEdit = { mode: 'block' }; lipApplyResult = null; },
      start: function () { return doLipApply(dom(), 'INPUT POLICY ' + A, { mode: 'block', threshold: 5 }); },
      setB: function () { lipEdit = { mode: 'route_to_file', b: 1 }; lipApplyResult = null; },
      leaked: function () { return lipApplyResult !== null; },
      landed: function () { return lipApplyResult !== null; },
      bOk: function () { return lipEdit && lipEdit.b === 1; },
    },
    system: {
      setA: function () { systemEdit = 'A new text'; systemReq = true; systemApplyResult = null; },
      start: function () { return doSystemApply(dom(), 'INSTRUCTIONS ' + A); },
      setB: function () { systemEdit = 'B draft text'; systemReq = true; systemApplyResult = null; },
      leaked: function () { return systemApplyResult !== null; },
      landed: function () { return systemApplyResult !== null; },
      bOk: function () { return systemEdit === 'B draft text' && systemReq === true; },
    },
    block_value: {
      setA: function () { blockApplyResult = null; },
      start: function () {
        var ta = dom(); ta.value = 'new value';
        return doBlockApply(dom(), dom(), 'persona', ta, 1000, 'BLOCK ' + A);
      },
      // B's block draft lives in the page data the handler invalidates
      setB: function () { blockApplyResult = null; detailData.blockValues = { persona: { value: 'B typed' } }; },
      leaked: function () { return blockApplyResult !== null; },
      landed: function () { return blockApplyResult !== null; },
      bOk: function () { return !!(detailData.blockValues && detailData.blockValues.persona
                                   && detailData.blockValues.persona.value === 'B typed'); },
    },
    capabilities: {
      setA: function () { capabilityDesired = { web_search: true }; capabilityApplyResult = null; },
      start: function () { return doCapabilityApply(dom(), dom(), 'APPLY ' + A); },
      setB: function () { capabilityDesired = { web_search: false, b: 1 }; capabilityApplyResult = null; },
      leaked: function () { return capabilityApplyResult !== null; },
      landed: function () { return capabilityApplyResult !== null; },
      bOk: function () { return capabilityDesired && capabilityDesired.b === 1; },
    },
    model: {
      setA: function () { modelTarget = 'model-a'; modelApplyResult = null; },
      start: function () { return doModelApply(dom(), 'MODEL ' + A); },
      setB: function () { modelTarget = 'model-b'; modelApplyResult = null; },
      leaked: function () { return modelApplyResult !== null; },
      landed: function () { return modelApplyResult !== null; },
      bOk: function () { return modelTarget === 'model-b'; },
    },
    new_chat: {
      setA: function () { profileCreateForm = { label: 'one', model: 'm' }; profileCreateReq = true; profileCreateResult = null; },
      start: function () { return doProfileApply(dom(), 'ADD PROFILE ' + A); },
      setB: function () { profileCreateForm = { label: 'b-draft', model: 'm2' }; profileCreateReq = true; profileCreateResult = null; },
      leaked: function () { return profileCreateResult !== null; },
      landed: function () { return profileCreateResult !== null; },
      bOk: function () { return profileCreateForm && profileCreateForm.label === 'b-draft' && profileCreateReq === true; },
    },
    add_block: {
      setA: function () { blockCreateForm = { label: 'x' }; blockCreateResult = null; },
      start: function () {
        return doBlockCreateApply(A, { label: 'x', description: 'd', value: 'v', limit: 100, read_only: false },
                                  'ADD BLOCK ' + A, dom(), dom(), btn());
      },
      setB: function () { blockCreateForm = { label: 'b-draft' }; blockCreateResult = null; },
      leaked: function () { return blockCreateResult !== null; },
      landed: function () { return blockCreateResult !== null; },
      bOk: function () { return blockCreateForm && blockCreateForm.label === 'b-draft'; },
    },
    block_settings: {
      setA: function () { blockMetaResult = null; },
      start: function () {
        return doBlockMetaApply(A, 'persona', { limit: 500 }, 'BLOCK SETTINGS ' + A, dom(), dom(), btn());
      },
      // B's open editor and half-edited form live in the page data
      setB: function () {
        blockMetaResult = null;
        detailData.blockMetaPlans = { persona: { open: true } };
        detailData.blockMetaForms = { persona: { limit: 7 } };
      },
      leaked: function () { return blockMetaResult !== null; },
      landed: function () { return blockMetaResult !== null; },
      bOk: function () { return !!(detailData.blockMetaForms && detailData.blockMetaForms.persona
                                   && detailData.blockMetaForms.persona.limit === 7
                                   && detailData.blockMetaPlans && detailData.blockMetaPlans.persona); },
    },
    hands: {
      setA: function () {},
      start: function () { return handsAction('/api/hands/start', { being: A }, 'Hands started', btn()); },
      setB: function () {},
      leaked: function () { return detailData.handsState === undefined; },
      landed: function () { return !!(detailData.handsState && detailData.handsState.fresh); },
      bOk: function () { return !!(detailData.handsState && detailData.handsState.who === 'B'); },
      noToastName: false,
    },
    sleeptime: {
      setA: function () { sleeptimeResult = null; sleeptimeProfileSel = 'a-choice'; },
      start: function () { return doSleeptimeOp('repair', null, btn(), dom()); },
      setB: function () { sleeptimeResult = null; sleeptimeProfileSel = 'b-choice'; },
      leaked: function () { return sleeptimeResult !== null; },
      landed: function () { return sleeptimeResult !== null; },
      bOk: function () { return sleeptimeProfileSel === 'b-choice'; },
    },
    sessions_switch: {
      setA: function () { sessionsSwitchSavingFor = null; sessionsSwitchError = null; },
      start: function () { return doSessionsSwitch(true); },
      setB: function () { sessionsSwitchSavingFor = B; },
      leaked: function () { return sessionsSwitchSavingFor !== B; },
      landed: function () { return sessionsSwitchSavingFor === null; },
      bOk: function () { return sessionsSwitchSavingFor === B; },
    },
  };

  function data(who) {
    return { config: { who: who, llm_config: {} }, doctor: { who: who }, lipPlan: {},
             blockValues: {}, blocks: { who: who }, handsState: { who: who } };
  }
  // The real selection path: the Steward clicks B, then clicks A again. The
  // panel reloads and its inputs start empty; then B-side drafts are typed
  // (spec.setB stands for "what the panel holds now").
  async function leaveAndComeBack(spec) {
    await selectItem('being', B, 'active', null);
    await selectItem('being', A, 'active', null);
    detailData = data('B');
    spec.setB();
  }

  async function run(spec, outcome) {
    toasts = []; renders = 0; pendings = []; holdNext = false; apiHeld = null;
    selected = sel(A);
    detailData = data('A');
    spec.setA();
    var p = spec.start(), err = null;
    await settle();
    if (!pendings.length) return { err: 'request was never sent' };
    var late = outcome === 'roundtrip-late';
    var r0 = 0, before = null, followup = null;
    if (outcome === 'switched-ok' || outcome === 'switched-fail' || outcome === 'switched-long') {
      selected = sel(B);
      detailData = data('B');
      spec.setB();
      before = JSON.stringify(detailData);
    } else if (outcome === 'roundtrip-ok' || outcome === 'roundtrip-fail') {
      await leaveAndComeBack(spec);
      before = JSON.stringify(detailData);
    }
    if (late) {
      // the answer arrives while A is still on screen; the handler then asks
      // for fresh data and THAT read is held while the Steward goes B -> A
      holdNext = true;
      finish(true);
      await settle();
      followup = !!apiHeld;
      if (followup) {
        await leaveAndComeBack(spec);
        before = JSON.stringify(detailData);
        r0 = renders;
        apiHeld({ fresh: true, value: 'late' });
      } else { holdNext = false; }
    } else {
      r0 = renders;
      finish(outcome !== 'switched-fail' && outcome !== 'roundtrip-fail' && outcome !== 'switched-long', outcome === 'switched-long');
    }
    try { await p; } catch (e) { err = String((e && e.message) || e); }
    await settle();
    var r = { err: err, renders: renders - r0, toasts: toasts.slice() };
    if (late) r.followup = followup;
    if (outcome === 'same-ok') { r.landed = !!spec.landed(); }
    else if (!late || followup) {
      r.leaked = !!spec.leaked();
      r.b_ok = !!spec.bOk();
      r.data_same = JSON.stringify(detailData) === before;
    }
    return r;
  }

  for (var k of Object.keys(specs)) {
    out[k] = {};
    for (var o of ['switched-ok', 'switched-fail', 'switched-long', 'same-ok', 'roundtrip-ok', 'roundtrip-fail', 'roundtrip-late']) {
      out[k][o] = await run(specs[k], o);
    }
  }
  // Integration review (Grok MEDIUM x2): a switched-away answer that carries a
  // pause must still be said, named for its being.
  answer = { status: 'refused', applied: false, detail: PAUSED };
  out.sleeptime['switched-paused'] = await run(specs.sleeptime, 'switched-fail');
  answer = { status: 'ok', applied: true, message: 'Memory block created and attached.',
             label: 'x', sleeptime: 'paused', warning: NOT_IN_VIEW + '; ' + PAUSED };
  out.add_block['switched-warning'] = await run(specs.add_block, 'switched-ok');
  out.add_block['same-warning'] = await run(specs.add_block, 'same-ok');
  out.add_block['same-warning'].shown = !!(blockCreateResult && blockCreateResult.warning);
  answer = null;
  // Review round 2: the management refusal for a paused being, exactly as the
  // route words it (REAL, built by the route's own code for a 24-character
  // name), read by the page's own readers — the remedy must survive their cut.
  var REAL = /*REAL_DETAILS*/{};
  async function refused(start, body, switchAway) {
    toasts = []; pendings = []; selected = sel(A); detailData = data('A');
    sleeptimeResult = null; restorePointResult = null; rpInFlight = false;
    var p = start();
    await settle();
    if (!pendings.length) return { err: 'request was never sent' };
    if (switchAway) { selected = sel(B); detailData = data('B'); }
    pendings[0]({ ok: false, status: 409, json: async function () { return body; } });
    try { await p; } catch (e) { return { err: String((e && e.message) || e) }; }
    await settle();
    return { card: sleeptimeResult && sleeptimeResult.message,
             restore: restorePointResult && restorePointResult.error,
             toasts: toasts.slice() };
  }
  out.real = {};
  for (var kind of Object.keys(REAL)) {
    var body = { status: 'refused', applied: false, detail: REAL[kind] };
    out.real[kind] = {
      sleeptime: await refused(function () { return doSleeptimeOp('repair', null, btn(), dom()); }, body, false),
      stale: await refused(function () { return doSleeptimeOp('repair', null, btn(), dom()); }, body, true),
      restore: await refused(function () { return createRestorePoint(btn(), dom()); }, body, false),
    };
  }
  // O4-06 (2026-10-11): a block edit names the text its editor was filled
  // with. The real editor is built by renderBlockValueArea; the apply's own
  // request body is read; a "changed since you opened it" refusal offers the
  // current text instead of a second apply from the same stale editor.
  out.loaded = await (async function () {
    var sent = [], reads = 0, r = {};
    var keepFetch = fetch, keepApi = api;
    fetch = function (u, o) {
      sent.push(JSON.parse(o.body));
      return new Promise(function (res) { pendings.push(res); });
    };
    api = async function () {
      reads++;
      return { value: 'being wrote this', value_sha: 'sha-of-new', read_only: false,
               eligible_for_live_apply: true, character_count: 16, limit: 1000 };
    };
    function buttons(n) { return n.querySelectorAll('button').map(function (b) { return b.textContent; }); }
    function press(n, label) {
      var b = n.querySelectorAll('button').filter(function (x) { return x.textContent === label; })[0];
      if (!b) return false;
      b.onclick({ stopPropagation: function () {} });
      return true;
    }
    try {
      toasts = []; pendings = []; selected = sel(A); detailData = data('A');
      blockApplyResult = null;
      detailData.blockValues = { persona: { value: 'loaded text', value_sha: 'sha-of-loaded',
        read_only: false, eligible_for_live_apply: true, character_count: 11, limit: 1000 } };
      var host = dom();
      renderBlockValueArea('persona', host);
      var ta = host.querySelectorAll('textarea')[0];
      r.editor = !!ta && ta.value === 'loaded text';
      // the page cache moves on (another read lands) — the editor keeps its own
      detailData.blockValues.persona = { value: 'later', value_sha: 'sha-of-later',
        read_only: false, eligible_for_live_apply: true, character_count: 5, limit: 1000 };
      ta.value = 'typo fixed';
      r.pressed = press(host, 'Apply value');
      var phrase = host.querySelectorAll('input')[0];
      if (phrase) phrase.value = 'BLOCK ' + A;
      r.confirmed = press(host, 'Confirm apply');
      await settle();
      r.sent = sent[0] || null;
      pendings[0]({ ok: false, status: 409, json: async function () {
        return { status: 'refused', applied: false, changed_since_load: true,
                 detail: 'This block changed since you opened it. Nothing was saved. ' +
                         'Load the current text, then make your edit again.' }; } });
      await settle();
      r.after_refusal = buttons(host);
      r.text_kept = ta.value === 'typo fixed';
      r.said = host.textContent.indexOf('This block changed since you opened it') >= 0;
      r.reloaded = press(host, 'Load current text');
      await settle();
      var ta2 = host.querySelectorAll('textarea')[0];
      r.reads = reads;
      r.fresh_editor = !!ta2 && ta2.value === 'being wrote this' && ta2._loadedSha === 'sha-of-new';
      r.after_reload = buttons(host);
      // an ordinary refusal (busy) keeps the Apply button, as before
      pendings = []; sent = [];
      press(host, 'Apply value');
      var phrase2 = host.querySelectorAll('input')[0];
      if (phrase2) phrase2.value = 'BLOCK ' + A;
      press(host, 'Confirm apply');
      await settle();
      r.sent2 = sent[0] || null;
      pendings[0]({ ok: false, status: 409, json: async function () {
        return { status: 'refused', applied: false, detail: 'refused for test' }; } });
      await settle();
      r.after_plain = buttons(host);
      // Kimi L4: "reload_required" gets the same way forward as "changed"
      pendings = []; sent = [];
      press(host, 'Apply value');
      var phrase3 = host.querySelectorAll('input')[0];
      if (phrase3) phrase3.value = 'BLOCK ' + A;
      press(host, 'Confirm apply');
      await settle();
      pendings[0]({ ok: false, status: 409, json: async function () {
        return { status: 'refused', applied: false, reload_required: true,
                 detail: 'Reload this page before editing this block. Nothing was saved.' }; } });
      await settle();
      r.after_reload_required = buttons(host);
      r.reload_said = host.textContent.indexOf('Nothing was saved') >= 0;
      // a save that was sent but could not be read back offers Load current text
      r.reloaded_for_unconfirmed = press(host, 'Load current text');
      await settle();
      pendings = []; sent = [];
      press(host, 'Apply value');
      var phrase4 = host.querySelectorAll('input')[0];
      if (phrase4) phrase4.value = 'BLOCK ' + A;
      press(host, 'Confirm apply');
      await settle();
      pendings[0]({ ok: false, status: 500, json: async function () {
        return { status: 'error', applied: false, load_current: true,
                 detail: 'the save was sent but could not be confirmed. Press Load current text to see what is stored.' };
      }});
      await settle();
      r.after_unconfirmed = buttons(host);
      r.unconfirmed_said = host.textContent.indexOf('could not be confirmed') >= 0
        && host.textContent.indexOf('was not saved') < 0;
    } catch (e) { r.err = String((e && e.stack) || e); }
    fetch = keepFetch; api = keepApi;
    return r;
  })();
  // Kimi H1 (page half): the removal's answer names what was kept and the
  // folder it is in — it must stay on screen; and a refusal's reason and way
  // forward must not be cut at 200 characters.
  out.remove = await (async function () {
    var r = {}, kept = [], keepFetch = fetch;
    var keepTK = toastKeep, keepLB = loadBeings, keepRO = renderOverview, keepSt = stamp;
    var OKMSG = 'Being removed. A final restore point was taken first. A copy of every ' +
      'file in its home was kept in the backups area, beside the restore points, in the ' +
      'folder alpha-test-01-home-files-20261011T000000Z-0a1b2c3d (Chamber 2 files, ' +
      'Memory 5 files). Earlier restore points and snapshots are kept.';
    var NOROOM = "Not removed: a final restore point was written, but reading it back " +
      "did not show this being's agent in it (its name, its system text, its messages " +
      "and its memory blocks). The file is kept. Press Remove again to take a fresh " +
      "one. Nothing was removed.";
    try {
      toastKeep = function (m, k) { kept.push([String(m), k]); };
      loadBeings = async function () {}; renderOverview = function () {}; stamp = function () {};
      toasts = []; pendings = []; selected = sel(B); detailData = data('B');
      fetch = function () { return new Promise(function (res) { pendings.push(res); }); };
      var row = dom();
      var p = doRemoveBeing(row, { name: A }, A, 'REMOVE ' + A);
      await settle();
      pendings[0]({ ok: true, status: 200, json: async function () {
        return { status: 'ok', deleted: true, message: OKMSG }; } });
      await p;
      r.kept = kept.slice(); r.timed = toasts.slice(); r.want = OKMSG;
      pendings = []; kept = [];
      var row2 = dom();
      p = doRemoveBeing(row2, { name: A }, A, 'REMOVE ' + A);
      await settle();
      pendings[0]({ ok: false, status: 422, json: async function () {
        return { status: 'refused', deleted: false, detail: NOROOM }; } });
      await p;
      r.refusal_whole = row2.textContent.indexOf(NOROOM) >= 0;
      r.refusal_len = NOROOM.length;
      r.offered_again = row2.querySelectorAll('button').length >= 1;
      var NOTE = 'Saved prompts for this being could not be checked or were kept; ' +
        'a few cache files may remain. Run the residue report to see.';
      pendings = []; kept = [];
      var row3 = dom();
      p = doRemoveBeing(row3, { name: A }, A, 'REMOVE ' + A);
      await settle();
      pendings[0]({ ok: true, status: 200, json: async function () {
        return { status: 'ok', deleted: true, message: OKMSG + ' ' + NOTE }; } });
      await p;
      r.note_text = (kept[0] && kept[0][0]) || '';
      r.note_kind = (kept[0] && kept[0][1]) || '';
      r.plain_has_note = (r.want || '').indexOf(NOTE) >= 0;
    } catch (e) { r.err = String((e && e.stack) || e); }
    fetch = keepFetch; toastKeep = keepTK; loadBeings = keepLB;
    renderOverview = keepRO; stamp = keepSt;
    return r;
  })();
  // O4-05 (2026-10-11): the model plan's smaller-window warning is shown in
  // the plan and again in the typed confirm — read from the plan at that
  // moment, and never borrowed from a plan for another target.
  out.fit = (function () {
    var r = {};
    try {
      var WARN = 'alpha-test-01 is holding about 170,000 tokens in mind, and this model ' +
                 'would give a window of 96,000.';
      selected = sel(A); detailData = data('A');
      var plan = { current_model: 'm-big', requested_model: 'm-small', would_change: true,
                   requested_in_allow_list: true, coupled_effects: [],
                   eligible_for_live_apply: true, blocking_reasons: [],
                   window_warning: WARN };
      modelTarget = 'm-small';
      detailData.modelPlan = plan;
      var host = dom();
      renderModelPlan(plan, host);
      r.plan_shows = host.textContent.indexOf('Warning: ' + WARN) >= 0;
      var area = dom();
      enterModelApplyConfirm(area);
      r.confirm_shows = area.textContent.indexOf('Warning: ' + WARN) >= 0;
      r.confirm_has_phrase = area.querySelectorAll('input').length === 1;
      // the Steward picked another target; its plan has not arrived yet
      modelTarget = 'm-other';
      var area2 = dom();
      enterModelApplyConfirm(area2);
      r.other_target_silent = area2.textContent.indexOf('Warning:') < 0;
      // a plan with no warning says nothing
      modelTarget = 'm-small';
      detailData.modelPlan = Object.assign({}, plan, { window_warning: null });
      var host3 = dom(), area3 = dom();
      renderModelPlan(detailData.modelPlan, host3);
      enterModelApplyConfirm(area3);
      r.none_silent = host3.textContent.indexOf('Warning:') < 0
                      && area3.textContent.indexOf('Warning:') < 0;
      // no plan at all (failed read) does not throw
      detailData.modelPlan = { _error: true };
      var area4 = dom();
      enterModelApplyConfirm(area4);
      r.error_silent = area4.textContent.indexOf('Warning:') < 0;
    } catch (e) { r.err = String((e && e.stack) || e); }
    modelTarget = null;
    return r;
  })();
  // O3-06 (2026-10-11): switching Sleeptime on makes a worker on a second
  // model on this computer. The server refuses the first Apply (nothing
  // changed) and names the model; the page asks a plain question and, on
  // yes, sends the same Apply again with the confirmation. Repair never asks.
  out.ack = await (async function () {
    var r = {}, sent = [], asked = [], sayYes = true;
    var keepFetch = fetch, keepApi = api;
    globalThis.window = globalThis.window || globalThis;
    var keepConfirm = window.confirm;
    window.confirm = function (m) { asked.push(String(m)); return sayYes; };
    fetch = function (u, o) {
      sent.push({ url: String(u), body: JSON.parse(o.body) });
      return new Promise(function (res) { pendings.push(res); });
    };
    api = async function () { return { fresh: true }; };
    var NEED = { status: 'refused', name: A, applied: false, needs_ack: 'local_worker',
                 worker_model: 'ollama/worker-test-model', detail: /*ACK_DETAIL*/'' };
    function answer422(i) {
      pendings[i]({ ok: false, status: 422, json: async function () { return NEED; } });
    }
    function reset() {
      toasts = []; pendings = []; sent = []; asked = []; selected = sel(A);
      detailData = data('A'); sleeptimeResult = null;
      sleeptimeFocusVal = ''; sleeptimeFreqVal = 15;
    }
    try {
      // yes: the second Apply carries the confirmation, the first did not
      reset(); sayYes = true;
      var b1 = btn(), p = doSleeptimeOp('apply', 'inbox_only', b1, dom());
      await settle(); answer422(0); await settle();
      r.yes_asked = asked.slice();
      r.yes_sent = sent.map(function (x) { return x.body; });
      if (pendings[1]) pendings[1]({ ok: true, status: 200, json: async function () {
        return { status: 'ok', applied: true, profile: 'inbox_only', enabled: true }; } });
      await p; await settle();
      r.yes_landed = !!(sleeptimeResult && sleeptimeResult.ok);
      // no: one request only, nothing shown as an error, the button is back
      reset(); sayYes = false;
      var b2 = btn(); p = doSleeptimeOp('apply', 'inbox_only', b2, dom());
      await settle(); answer422(0); await p; await settle();
      r.no_sent = sent.length; r.no_asked = asked.length;
      r.no_toasts = toasts.slice(); r.no_result = sleeptimeResult;
      r.no_button_back = b2.disabled === false;
      // Repair: never asks, never sends a confirmation, shows the whole reason
      reset(); sayYes = true;
      p = doSleeptimeOp('repair', null, btn(), dom());
      await settle(); answer422(0); await p; await settle();
      r.repair_sent = sent.map(function (x) { return x.body; });
      r.repair_asked = asked.length;
      r.repair_message = sleeptimeResult && sleeptimeResult.message;
      // the Steward moved to another being before the answer: no question
      reset(); sayYes = true;
      p = doSleeptimeOp('apply', 'inbox_only', btn(), dom());
      await settle(); selected = sel(B); detailData = data('B');
      answer422(0); await p; await settle();
      r.stale_asked = asked.length; r.stale_sent = sent.length;
      r.stale_toasts = toasts.slice();
      // the status card names the worker's model while Sleeptime is on
      selected = sel(A); detailData = data('A');
      detailData.sleeptimeCatalog = { profiles: [], protected_blocks: [] };
      detailData.sleeptimeState = { live_state: 'ok', enabled: true, current_profile: 'inbox_only',
        frequency: 15, group_exists: true, fence_ok: true, sleeptime_attached_labels: [],
        worker_model: 'ollama/worker-test-model' };
      r.card_on = renderSleeptimeStateCard().textContent;
      detailData.sleeptimeState = { live_state: 'ok', enabled: false, current_profile: 'off',
        worker_model: null, sleeptime_attached_labels: [] };
      r.card_off = renderSleeptimeStateCard().textContent;
    } catch (e) { r.err = String((e && e.stack) || e); }
    fetch = keepFetch; api = keepApi; window.confirm = keepConfirm;
    return r;
  })();
  // GLUE2 item 8 (2026-10-11): the stuck-turn refusal names a command the
  // Steward has to type. For a long name the 200-character cut ended inside
  // it. The refusal now carries the command on its own; the page shows the
  // sentence and the command whole, in a toast that stays until dismissed.
  out.stuck = await (async function () {
    var r = {};
    var STUCK = /*STUCK*/{};
    function rail() { return document.querySelector('#toasts'); }
    async function refusedHands(switchAway, body) {
      toasts = []; pendings = []; selected = sel(A); detailData = data('A');
      rail().children = [];
      var b = btn(); b.disabled = true;
      var p = handsAction('/api/hands/start', { being: A }, 'Hands started', b);
      await settle();
      if (switchAway) { selected = sel(B); detailData = data('B'); }
      pendings[0]({ ok: false, status: 409, json: async function () { return body; } });
      await p; await settle();
      var kept = rail().children.slice();
      var one = kept[0] || null;
      var res = { plain: toasts.slice(), kept: kept.length,
                  text: one ? one.textContent : '', button_back: b.disabled === false };
      if (one) {
        var dismiss = one.querySelectorAll('button')[0];
        res.dismiss_label = dismiss ? dismiss.textContent : null;
        if (dismiss) dismiss.onclick({ stopPropagation: function () {} });
        res.after_dismiss = rail().children.length;
      }
      return res;
    }
    try {
      var body = { error: 'turn_unresolved', status: 'turn_unresolved',
                   message: STUCK.message, command: STUCK.command };
      r.same = await refusedHands(false, body);
      r.stale = await refusedHands(true, body);
      // the ordinary short refusal (no command) is the plain toast, as before
      r.ordinary = await refusedHands(false, { error: 'turn_unresolved',
        status: 'turn_unresolved', message: 'recovering, try again shortly' });
    } catch (e) { r.err = String((e && e.stack) || e); }
    return r;
  })();
  console.log(JSON.stringify(out));
})().catch(function (e) { console.error(String((e && e.stack) || e)); process.exit(1); });
"""

# handlers whose same-selection success re-renders through a lazy reload the
# harness stubs out (the summary prompt reseeds via loadSummaryPrompt, Hands via
# loadHandsState): their control case checks the result landed, not a re-render
# these three settle from the apply's own answer and ask for nothing afterwards
_NO_FOLLOWUP = {"capabilities", "new_chat", "sessions_switch"}
_NO_DIRECT_RENDER = {"summary_prompt", "hands"}
_LABEL = {"runtime": "doRuntimeApply", "context_window": "doCwApply",
          "compaction": "doCompApply", "manual_compact": "doMcApply",
          "summary_prompt": "doSpApply", "input_policy": "doLipApply",
          "system": "doSystemApply", "block_value": "doBlockApply",
          "capabilities": "doCapabilityApply", "model": "doModelApply",
          "new_chat": "doProfileApply", "add_block": "doBlockCreateApply",
          "block_settings": "doBlockMetaApply", "hands": "handsAction",
          "sleeptime": "doSleeptimeOp",
          "sessions_switch": "doSessionsSwitch"}


_REMEDY = {"compaction": ("compaction", "Finish checking"),
           "hands": ("Hands change", "Finish checking"),
           "sleeptime": ("Sleeptime", "Repair"),
           "both": ("compaction", "Finish checking", "Repair")}


def _real_details() -> dict:
    """The management refusal's own `detail` for each kind of hold, built by
    the route's code against a private store, for a 24-character name."""
    import os
    import tempfile
    from unittest import mock

    sys.path.insert(0, str(REPO / "scripts"))
    sys.path.insert(0, str(REPO))
    import manage_router
    import turn_store

    name = "a-being-with-a-long-name"
    sleeptime = {"phase": "fence", "profile": "inbox_only",
                 "worker": "agent-synthetic-worker", "private_blocks": []}
    ids = [turn_store.mutation_field_hash(i) for i in ("m1", "m2", "m3")]
    compaction = {"id_hashes": ids, "recent_hashes": ids, "live_count": 3}
    plans = {"compaction": [("compaction", compaction)],
             "hands": [("patch", {"description": "synthetic"})],
             "sleeptime": [("sleeptime", sleeptime)],
             "both": [("compaction", compaction), ("sleeptime", sleeptime)]}
    out = {}
    with tempfile.TemporaryDirectory() as td:
        for key, plan in plans.items():
            path = Path(td) / key / "turns.sqlite3"
            store = turn_store.TurnStore(path)
            for kind, fields in plan:
                store.begin_mutation(name, kind=kind, fields=fields)
            with mock.patch.dict(os.environ, {"HEARTH_TURN_STORE": str(path)}):
                out[key] = json.loads(manage_router._pending_change_409(name).body)["detail"]
    return out


def _ack_detail() -> str:
    """The Repair refusal's own words for an unconfirmed local worker: the
    engine's sentence plus the route's pointer to Apply (O3-06)."""
    sys.path.insert(0, str(REPO / "scripts"))
    import sleeptime_manager
    return (str(sleeptime_manager.SleeptimeLocalWorkerUnconfirmed(
        "ollama/worker-test-model"))
        + " Use Apply to switch Sleeptime on: it asks you first.")


def _stuck_refusal() -> dict:
    """The stuck-turn refusal's own message and command, built by the house's
    code against a private store, for a 24-character name (too long for the
    command to fit a 200-character surface)."""
    import sqlite3
    import tempfile
    import time

    sys.path.insert(0, str(REPO / "scripts"))
    import turn_reconcile
    import turn_store

    name = "a-being-with-a-long-name"
    notice = getattr(turn_reconcile, "stuck_turn_notice", None)
    command = getattr(turn_reconcile, "stuck_turn_command", lambda b: "")(name)
    with tempfile.TemporaryDirectory() as td:
        store = turn_store.TurnStore(Path(td) / "turns.sqlite3")
        store.claim(name, "implicit", "t-stuck", "hash-t-stuck")
        store.mark_dispatched(name, "implicit", "t-stuck", owner_pid=1,
                              conversation_target="implicit",
                              dispatch_hash=turn_store.dispatch_hash("synthetic"))
        message = (notice(store, name, clock=lambda: time.time() + 7200)
                   if notice else "") or ""
    return {"name": name, "message": message, "command": command}


def _gate(status: str, d: object, detail: str) -> tuple[bool, str]:
    """Can the page be driven? No node is a FAILURE here, never a skip."""
    if status == "no-node":
        return False, "no `node` on PATH — this file cannot pin anything without it"
    return status == "ok" and isinstance(d, dict), detail


def main() -> int:
    print("probe_wbc_stale_apply_units — results stay with the being they belong to")
    html = PAGE.read_text(encoding="utf-8")
    real = _real_details()
    status, d, detail = _run_node(_DOM + _script_block(html) + _HARNESS.replace(
        "/*REAL_DETAILS*/{}", json.dumps(real)).replace(
        "/*ACK_DETAIL*/''", json.dumps(_ack_detail())).replace(
        "/*STUCK*/{}", json.dumps(_stuck_refusal())))
    ok, why = _gate(status, d, detail)
    check("W00 the page script runs under node and every handler can be driven", ok, why)
    check("W11 a machine without node FAILS this file (it is the only pin for the "
          "finding; a skip would report the regression as passed)",
          _gate("no-node", None, "")[0] is False and _gate("ok", {}, "")[0] is True)
    if not isinstance(d, dict):
        return 1
    for key, label in _LABEL.items():
        cases = d.get(key) or {}
        for outcome in ("switched-ok", "switched-fail", "roundtrip-ok", "roundtrip-fail"):
            r = cases.get(outcome) or {}
            tag = f"{label} {outcome}"
            check(f"W01 {tag}: ran clean", r.get("err") is None, json.dumps(r))
            check(f"W02 {tag}: A's result never reaches the shared state B's panel reads",
                  r.get("leaked") is False, json.dumps(r))
            check(f"W03 {tag}: B's in-progress inputs are untouched",
                  r.get("b_ok") is True, json.dumps(r))
            check(f"W04 {tag}: the page data B shows is untouched and nothing re-rendered",
                  r.get("data_same") is True and r.get("renders") == 0, json.dumps(r))
            check(f"W05 {tag}: one plain toast names the being it was for",
                  any(A in t for t in r.get("toasts", [])) and len(r.get("toasts", [])) == 1,
                  json.dumps(r.get("toasts")))
        if key == "hands":
            r = cases.get("switched-ok") or {}
            check("W10 handsAction switched-ok: the toast says what was done, not \"Saved\"",
                  r.get("toasts") == [f"Hands started for {A}."], json.dumps(r.get("toasts")))
        r = cases.get("switched-long") or {}
        toasts = r.get("toasts", [])
        check(f"W09 {label} switched-long: a long, many-line refusal is cut to its first "
              "line and 200 characters, like the page's other error text",
              r.get("err") is None and len(toasts) == 1 and "\n" not in toasts[0]
              and "second line" not in toasts[0] and A in toasts[0] and len(toasts[0]) <= 260,
              json.dumps([len(t) for t in toasts]))
        r = cases.get("roundtrip-late") or {}
        tag = f"{label} roundtrip-late"
        check(f"W07 {tag}: ran clean", r.get("err") is None, json.dumps(r))
        if r.get("followup"):
            check(f"W08 {tag}: the follow-up read answered after B -> A changes nothing "
                  "(no draft wiped, no page data written, no re-render, no second toast)",
                  r.get("leaked") is False and r.get("b_ok") is True
                  and r.get("data_same") is True and r.get("renders") == 0
                  and len(r.get("toasts", [])) <= 1, json.dumps(r))
        else:
            check(f"W08 {tag}: handler makes no follow-up read (nothing to go stale)",
                  key in _NO_FOLLOWUP, json.dumps(r))
        r = cases.get("same-ok") or {}
        check(f"W06 {label} same-ok: the result still lands on the being it belongs to",
              r.get("err") is None and r.get("landed") is True and (key in _NO_DIRECT_RENDER or (r.get("renders") or 0) >= 1),
              json.dumps(r))

    pause = "This being is paused. Press Repair on its Sleeptime card."
    r = (d.get("sleeptime") or {}).get("switched-paused") or {}
    toasts = r.get("toasts", [])
    check("W12 doSleeptimeOp switched-paused: an answer that says the being is paused "
          "is still said, in one toast named for that being, and never on the other "
          "being's card",
          r.get("err") is None and len(toasts) == 1 and A in toasts[0]
          and pause in toasts[0] and r.get("leaked") is False
          and r.get("b_ok") is True and r.get("data_same") is True
          and r.get("renders") == 0, json.dumps(r))
    r = (d.get("sleeptime") or {}).get("switched-ok") or {}
    check("W13 doSleeptimeOp switched-ok: the toast says what was done, for whom",
          r.get("toasts") == [f"Sleeptime updated for {A}."], json.dumps(r.get("toasts")))
    r = (d.get("add_block") or {}).get("switched-warning") or {}
    toasts = r.get("toasts", [])
    check("W14 doBlockCreateApply switched-warning: a block add that left Sleeptime "
          "paused says so after the save line (one toast, named, the whole pause "
          "sentence even behind another note), and never on the other being's card",
          r.get("err") is None and len(toasts) == 1
          and toasts[0].startswith(f"Saved for {A}.") and pause in toasts[0]
          and "\n" not in toasts[0] and len(toasts[0]) <= 700
          and r.get("leaked") is False and r.get("b_ok") is True
          and r.get("data_same") is True and r.get("renders") == 0, json.dumps(r))
    r = (d.get("add_block") or {}).get("same-warning") or {}
    check("W15 doBlockCreateApply same-warning: staying on the being still shows the "
          "note in its own result (the control)",
          r.get("err") is None and r.get("landed") is True and r.get("shown") is True,
          json.dumps(r))

    r = d.get("ack") or {}
    asked = r.get("yes_asked") or []
    ys = r.get("yes_sent") or []
    check("W30 Sleeptime Apply, second local model (O3-06): the first Apply carries "
          "no confirmation; the page asks ONE plain question naming the being, the "
          "model and the graphics card; on yes the same Apply goes again with it",
          r.get("err") is None and len(asked) == 1 and A in asked[0]
          and "ollama/worker-test-model" in asked[0]
          and "loads a second model on the graphics card while the being's own "
              "model is working" in asked[0]
          and len(ys) == 2 and "ack_local_worker" not in ys[0]
          and ys[1].get("ack_local_worker") is True
          and ys[1].get("profile") == "inbox_only" and r.get("yes_landed") is True,
          json.dumps(r)[:600])
    check("W31 Sleeptime Apply, the Steward says no: nothing more is sent, no error "
          "box is left, the button works again and one toast says it stayed off",
          r.get("no_sent") == 1 and r.get("no_asked") == 1
          and r.get("no_result") is None and r.get("no_button_back") is True
          and r.get("no_toasts") == ["Sleeptime was not switched on."],
          json.dumps(r)[:600])
    check("W32 Sleeptime Repair is never asked and never sends a confirmation; the "
          "refusal is shown whole, with where the question is (Apply)",
          r.get("repair_asked") == 0 and r.get("repair_sent") == [{}]
          and r.get("repair_message") == _ack_detail()
          and (r.get("repair_message") or "").endswith("it asks you first."),
          json.dumps(r)[:600])
    check("W33 Sleeptime Apply answered after the Steward moved to another being: "
          "no question, no second send, one toast named for the being it was for",
          r.get("stale_asked") == 0 and r.get("stale_sent") == 1
          and len(r.get("stale_toasts") or []) == 1
          and A in (r.get("stale_toasts") or [""])[0], json.dumps(r)[:600])
    check("W34 the Sleeptime status card names the worker's model while it is on, "
          "and shows a dash when it is off",
          "Worker modelollama/worker-test-model" in (r.get("card_on") or "")
          and "Worker model—" in (r.get("card_off") or ""),
          json.dumps([r.get("card_on"), r.get("card_off")])[:600])

    stuck = _stuck_refusal()
    r = d.get("stuck") or {}
    for key, where in (("same", "on the being's own card"),
                       ("stale", "after the Steward moved to another being")):
        c = r.get(key) or {}
        text = c.get("text") or ""
        check(f"W40 a stuck-turn refusal {where}: the sentence and the command are "
              "shown WHOLE (a 24-character name; nothing cut, no ellipsis), with the "
              "command on its own as well, in a toast that stays until dismissed",
              r.get("err") is None and len(stuck["message"]) > 200
              and stuck["command"] and stuck["message"].count(stuck["command"]) == 1
              and c.get("kept") == 1 and c.get("plain") == []
              and text.count(stuck["command"]) == 2 and stuck["message"] in text
              and "…" not in text and stuck["name"] in text
              and c.get("dismiss_label") == "Dismiss" and c.get("after_dismiss") == 0,
              json.dumps(c)[:500])
    c = r.get("ordinary") or {}
    check("W41 the ordinary short 'recovering' refusal (no command) is the plain "
          "toast it always was, and the button works again",
          c.get("kept") == 0 and c.get("plain") == ["recovering, try again shortly"]
          and c.get("button_back") is True
          and (r.get("same") or {}).get("button_back") is True, json.dumps(r)[:500])

    r = d.get("loaded") or {}
    sent = r.get("sent") or {}
    check("W20 block edit: the editor is built from the loaded value and the apply is sent",
          r.get("err") is None and r.get("editor") is True and r.get("pressed") is True
          and r.get("confirmed") is True and sent.get("value") == "typo fixed", json.dumps(r))
    check("W21 block edit: the apply carries the digest of the text THIS editor was filled "
          "with (O4-06) — not whatever the page cache holds by then",
          sent.get("loaded_sha") == "sha-of-loaded" and sent.get("dry_run") is False,
          json.dumps(sent))
    check("W22 block edit: a 'changed since you opened it' refusal says so, keeps the typed "
          "text, and offers the current text — not a second apply from the stale editor",
          r.get("said") is True and r.get("text_kept") is True
          and "Load current text" in (r.get("after_refusal") or [])
          and "Apply value" not in (r.get("after_refusal") or []), json.dumps(r))
    check("W23 block edit: Load current text reads the block again and rebuilds the editor "
          "with the new text and its digest; Apply is offered again",
          r.get("reloaded") is True and r.get("reads") == 1 and r.get("fresh_editor") is True
          and "Apply value" in (r.get("after_reload") or [])
          and "Load current text" not in (r.get("after_reload") or []), json.dumps(r))
    check("W24 block edit: the next apply names the new text's digest, and an ordinary "
          "refusal still leaves the Apply button",
          (r.get("sent2") or {}).get("loaded_sha") == "sha-of-new"
          and "Apply value" in (r.get("after_plain") or [])
          and "Load current text" not in (r.get("after_plain") or []), json.dumps(r))

    rm = d.get("remove") or {}
    check("W28 Remove being: the answer that says what was kept and names the "
          "folder is shown whole in a notice that stays until dismissed — not "
          "in the toast that goes after a few seconds (Kimi H1)",
          rm.get("err") is None and rm.get("kept") == [[rm.get("want"), "ok"]]
          and rm.get("timed") == [], json.dumps(rm)[:400])
    check("W29 Remove being: a refusal's reason and way forward are shown "
          "whole (this one is over 200 characters), and Remove is "
          "offered again (Kimi H1)",
          rm.get("refusal_whole") is True and (rm.get("refusal_len") or 0) > 200
          and rm.get("offered_again") is True, json.dumps({k: v for k, v in rm.items() if k not in ("kept", "want")}))
    note = ("Saved prompts for this being could not be checked or were kept; "
            "a few cache files may remain. Run the residue report to see.")
    shown = rm.get("note_text") or ""
    check("W29b Remove being: the saved-prompt sentence is shown under "
          "Being removed, and a removal without it does not invent one",
          rm.get("err") is None and shown.startswith("Being removed.")
          and note in shown and rm.get("note_kind") == "ok"
          and rm.get("plain_has_note") is False
          and note not in (rm.get("want") or ""),
          json.dumps({"note": shown[:240], "plain": rm.get("plain_has_note")}))
    check("W27 block edit: a 'reload_required' refusal (no digest) is not answered "
          "with an Apply button that would be refused the same way for ever — it "
          "offers Load current text, and says nothing was saved (Kimi L4)",
          "Load current text" in (r.get("after_reload_required") or [])
          and "Apply value" not in (r.get("after_reload_required") or [])
          and r.get("reload_said") is True, json.dumps(r))
    check("P1 block edit: a save that was sent but could not be confirmed does not "
          "say it was not saved, and offers Load current text",
          "Load current text" in (r.get("after_unconfirmed") or [])
          and "Apply value" not in (r.get("after_unconfirmed") or [])
          and r.get("unconfirmed_said") is True, json.dumps(r)[:600])

    r = d.get("fit") or {}
    check("W25 model change: the plan's smaller-window warning (O4-05) is shown in the "
          "plan and again where the phrase is typed",
          r.get("err") is None and r.get("plan_shows") is True
          and r.get("confirm_shows") is True and r.get("confirm_has_phrase") is True,
          json.dumps(r))
    check("W26 model change: no warning is borrowed from a plan for another target, "
          "and a plan without one (or a failed plan) says nothing",
          r.get("other_target_silent") is True and r.get("none_silent") is True
          and r.get("error_silent") is True, json.dumps(r))

    for kind, words in _REMEDY.items():
        r = (d.get("real") or {}).get(kind) or {}
        card = (r.get("sleeptime") or {}).get("card") or ""
        stale = ((r.get("stale") or {}).get("toasts") or [""])
        restore = (r.get("restore") or {}).get("restore") or ""
        check(f"W16 {kind}: the paused-being refusal, as the route words it, keeps its "
              "remedy on the Sleeptime card (inside the page's 197-character cut)",
              all(w in card for w in words) and "…" not in card, json.dumps(card))
        check(f"W17 {kind}: ...and in the toast when the Steward has switched beings "
              "(one toast, named for the being it was for)",
              len(stale) == 1 and A in stale[0] and all(w in stale[0] for w in words)
              and (r.get("stale") or {}).get("card") is None, json.dumps(stale))
        check(f"W18 {kind}: ...and Create restore point shows it instead of only "
              "\"could not be created\"",
              all(w in restore for w in words), json.dumps(restore))

    failed = [c for c, ok, _ in _results if not ok]
    print(f"\nSummary: {len(_results) - len(failed)}/{len(_results)} PASS"
          + (f" — FAILURES: {len(failed)}" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
