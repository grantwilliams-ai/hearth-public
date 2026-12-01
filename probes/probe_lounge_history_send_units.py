#!/usr/bin/env python3
"""Probe — Lounge history stays with its being, and a lost send does not mint
a second turn id (Astra R02; GPT 6.1 Sol findings 3 and 4; the Retry-closure note).

Hermetic: reads index.html off disk and drives the page's own functions under
node. No server, no network, no vault write. Every fake stops after a small
fixed number of calls. Status polls are collapsed to instant timers so both
the old and the new page finish in seconds.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
PAGE = REPO / "index.html"

_fails = 0

REACHED = (
    "Stopped waiting. The message did reach the being — "
    "its reply will be in the history."
)
STILL_FINISHING = (
    "Stopped waiting. The being is still finishing this turn — "
    "its reply will be in the history."
)
UNCERTAIN_CUE = (
    "The message reached the being, but the house could not see its reply finish. "
    "The reply will be in the history."
)
COULD_NOT_TELL = (
    "I could not tell whether that message arrived; "
    "check the history before sending it again"
)
# L-L4: a turn the house recorded as failed says the way out as well.
FAILED_TYPED = COULD_NOT_TELL + (
    ". If it is not there, change a word and send it — "
    "the same words would be refused again.")
FAILED_PRESSED = COULD_NOT_TELL + (
    ". If it is not there, reload this page in your browser and press again — "
    "until then the same press would be refused.")


def check(label: str, cond: bool, detail: str = "") -> None:
    global _fails
    if not cond:
        _fails += 1
    print(f"  {'PASS' if cond else 'FAIL'}  {label}"
          + (f"  — {detail}" if detail and not cond else ""))


def _skip_noise(src: str, k: int, in_str, escape, line_comment, block_comment):
    """Advance one scan step. Strings, comments, and ${} inside templates
    are noise so a brace in a comment or a template does not end the function."""
    ch = src[k]
    nxt = src[k + 1] if k + 1 < len(src) else ""
    if line_comment:
        return k + 1, in_str, False, ch != "\n", block_comment, True
    if block_comment:
        if ch == "*" and nxt == "/":
            return k + 2, in_str, False, False, False, True
        return k + 1, in_str, False, False, True, True
    if in_str:
        if escape:
            return k + 1, in_str, False, False, False, True
        if ch == "\\":
            return k + 1, in_str, True, False, False, True
        if ch == in_str:
            return k + 1, None, False, False, False, True
        return k + 1, in_str, False, False, False, True
    if ch == "/" and nxt == "/":
        return k + 2, None, False, True, False, True
    if ch == "/" and nxt == "*":
        return k + 2, None, False, False, True, True
    if ch in ("'", '"', "`"):
        return k + 1, ch, False, False, False, True
    return k, None, False, False, False, False


def _body_brace(src: str, pos: int) -> int:
    """`pos` is just after the opening '(' of a function. Return the index of
    the body '{', skipping a destructured parameter."""
    paren = 1
    brace = 0
    in_str = None
    escape = False
    line_comment = False
    block_comment = False
    k = pos
    while k < len(src):
        k2, in_str, escape, line_comment, block_comment, skipped = _skip_noise(
            src, k, in_str, escape, line_comment, block_comment)
        if skipped:
            k = k2
            continue
        ch = src[k]
        if ch == "(":
            paren += 1
        elif ch == ")":
            paren -= 1
            if paren == 0 and brace == 0:
                k += 1
                while k < len(src) and src[k] in " \t\n\r":
                    k += 1
                return k if k < len(src) and src[k] == "{" else -1
        elif ch == "{":
            brace += 1
        elif ch == "}":
            brace -= 1
        k += 1
    return -1


def _block(src: str, marker: str) -> str | None:
    i = src.find(marker)
    if i < 0:
        return None
    if marker.rstrip().endswith("{"):
        j = i + marker.rfind("{")
    else:
        j = _body_brace(src, i + len(marker))
        if j < 0:
            return None
    depth = 0
    in_str = None
    escape = False
    line_comment = False
    block_comment = False
    k = j
    while k < len(src):
        k2, in_str, escape, line_comment, block_comment, skipped = _skip_noise(
            src, k, in_str, escape, line_comment, block_comment)
        if skipped:
            k = k2
            continue
        ch = src[k]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                end = k + 1
                tail = src[end:end + 2]
                if tail == ");":
                    end += 2
                elif tail[:1] == ";":
                    end += 1
                return src[i:end]
        k += 1
    return None


_MARKERS = (
    "function bumpHistoryGen(",
    "function historyStillCurrent(",
    "function speakerForRole(",
    "function classForRole(",
    "function rememberOldest(",
    "function beingNameFor(",
    "function historyUrl(",
    "function historyMessages(",
    "function renderHistoryArray(",
    "function renderTranscriptError(",
    "function offerHistoryReload(",
    "function retireLoadingLine(",
    "function offerReplyReload(",
    "function resetEarlierButton(",
    "async function loadConversationProfiles(",
    "async function enterProfile(",
    "async function loadHistory(",
    "async function loadEarlier(",
    "async function runCompaction(",
    "function putDraftFor(",
    "function payloadForSend(",
    "function turnIdForSend(",
    "function holdTurnForResend(",
    "function clearHeldTurn(",
    "function couldNotTell(",
    "function readConverseError(",
    "async function refusedSendCue(",
    "function putPicturesBack(",
    "function stopWaiting(",
    "function statusRequestSignal(",
    "async function readTurnStatus(",
    "async function settleLostPost(",
    "async function send(",
    "async function sendThreshold(",
    "function handleEvent(",
    "elAgent.addEventListener('change', () => {",
)

_HARNESS = r"""
const turns = [];
const cues = [];
const pending = [];
const posted = [];
const postedBodies = [];
let converseQueue = [];
let agents = [{name: 'Alpha'}, {name: 'Beta'}];
let selectedAgentId = 'Alpha';
let activeProfileLabel = null;
let conversationProfiles = [];
let oldestMessageDate = null;
let noMoreHistory = false;
let loadEarlierBusy = false;
let loadEarlierOwner = 0;
let historyGen = 0;
const heldTurns = new Map();
const draftByBeing = new Map();
function heldNow() { return [...heldTurns.values()][0] || null; }
let inFlight = false;
let replayGen = 0;
let turnAbort = null;
let statusAbort = null;
let statusHang = null;
let pendingImages = [];
let uuidN = 0;
let converseMode = 'delay';
let statusPlan = [];
let statusCalls = 0;
let sleepCount = 0;
let compactRefreshes = 0;
let memoryRefreshes = 0;
function refreshMemoryIfClean() { memoryRefreshes++; }
const HISTORY_PAGE_SIZE = 200;
const TURN_STATUS_TRIES = 3;
const TURN_STATUS_GAPS_MS = [500, 1500];
const TURN_STATUS_TIMEOUT_MS = 1500;
const TURN_STATUS_DEADLINE_MS = 4000;
const STOPPED_WAITING_CUE = 'Stopped waiting. The being is still finishing this turn — its reply will be in the history.';
const REACHED_CUE = 'Stopped waiting. The message did reach the being — its reply will be in the history.';
const UNCERTAIN_CUE = 'The message reached the being, but the house could not see its reply finish. The reply will be in the history.';
const STREAM_BROKE_CUE = 'The connection to the house broke before the reply finished. The message did reach the being — its reply will be in the history.';
const COULD_NOT_TELL_CUE = 'I could not tell whether that message arrived; check the history before sending it again';
const FAILED_TYPED_WAY_OUT = '. If it is not there, change a word and send it — the same words would be refused again.';
const FAILED_PRESSED_WAY_OUT = '. If it is not there, reload this page in your browser and press again — until then the same press would be refused.';
const ALREADY_REACHED_CUE = 'That message already reached the being — check the history.';
const DID_NOT_REACH_CUE = 'That message did not reach the being.';
const REFUSED_SEND_WORDS_MAX = 300;
const MAX_PENDING_IMAGES = 4;
const sleptGaps = [];
function sleepMs(ms) {
  sleptGaps.push(ms);
  return new Promise((resolve) => setTimeout(resolve, ms));
}
const elInput = {value: '', disabled: false, focus() {}};
const elProfile = {value: ''};
const elAgent = {value: 'Alpha', onchange: null};
elAgent.addEventListener = (ev, fn) => { if (ev === 'change') elAgent.onchange = fn; };
/* PAGE_CHANGE_HANDLER */
const elCue = {textContent: '', classList: {toggle() {}}};
const elCProfile = {
  value: '',
  innerHTML: '',
  appendChild(n) { this._opts = this._opts || []; this._opts.push(n); return n; },
};
const elCProfileCell = {hidden: true};
const elCProfileModelCell = {hidden: true};
const elCtxConfirm = {classList: {remove() {}, add() {}, contains() { return false; }}};
const elCtxConfirmInput = {value: 'COMPACT-NOW Alpha'};
const elCtxConfirmGo = {disabled: false};
const elCtxCompact = {disabled: false};
const elCtxCompactStatus = {textContent: '', className: ''};
const elLoadEarlier = {
  disabled: false,
  textContent: 'Load earlier',
  classList: {add() {}, remove() {}, contains() { return false; }},
};
const elTranscript = {
  _html: '',
  panel: null,
  children: [],
  scrollHeight: 400,
  scrollTop: 0,
  clientHeight: 400,
  firstChild: null,
  set innerHTML(v) {
    this._html = String(v);
    turns.length = 0;
    this.panel = null;
    this.children = [];
  },
  get innerHTML() { return this._html; },
  appendChild(n) { this.panel = n; this.children.push(n); n.parentElement = this; return n; },
  querySelector(sel) {
    if (sel === '.history-loading' && this._html.includes('history-loading')) return {};
    if (sel === '[data-from="profiles"]' && this._html.includes('data-from="profiles"')) return {};
    return null;
  },
  querySelectorAll(sel) {
    if (sel !== '[data-message-id]') return [];
    const out = [];
    for (const n of this.children) {
      const tx = n.textEl;
      if (tx && tx.dataset && tx.dataset.messageId) out.push(tx);
    }
    return out;
  },
  insertBefore(n) { turns.unshift(n); return n; },
  addEventListener() {},
};
function mk(tag) {
  const n = {tag, className: '', textContent: '', style: {}, children: [], onclick: null, dataset: {}};
  n.appendChild = (c) => { n.children.push(c); return c; };
  n.addEventListener = (ev, fn) => { if (ev === 'click') n.onclick = fn; };
  n.setAttribute = () => {};
  n.classList = {add() {}, remove() {}};
  return n;
}
const document = {createElement: mk, title: '', activeElement: null, body: {}};
function selectedAgent() {
  return agents.find(a => a.name === selectedAgentId) || null;
}
function expectedCompactPhrase(agent) { return 'COMPACT-NOW ' + agent.name; }
function setCue(text, isError) { cues.push({text: text || '', isError: !!isError}); }
function setBusy(b) { inFlight = !!b; elInput.disabled = !!b; }
function setCtxCompactStatus(text) { elCtxCompactStatus.textContent = text || ''; }
function refreshCompactEnabled() { compactRefreshes += 1; }
function refreshSendEnabled() {}
async function loadContextStatus() {}
function clearCProfileModelConfirm() {}
function populateProfileModelSelect() {}
function renderContextMeter() {}
function normalizeAssistantText(t) { return t; }
function recallAssistantModel() { return ''; }
function historyModelLabel(agentId, msg) { return msg.model || recallAssistantModel(agentId, msg.id); }
function attachTurnImages() {}
function attachSharedImages() {}
function scrollTranscriptToBottom() {}
function maybeAutoScroll() {}
function resumePlayback() {}
function clearPendingNotes() {}
function renderPendingImages() {}
function activeModelLabel() { return 'Test Model'; }
function captureContextUsage() {}
function renderStreamError() {}
function rememberAssistantModel() {}
let sseGate = null;
let liveReply = null;
async function consumeSSE(resp, replyTextEl) {
  liveReply = replyTextEl;
  if (sseGate) return sseGate;
}
async function converseBusyCue() { return 'Agent is busy — please wait'; }
function dropForeignPendingImages() {}
function closeCompactConfirm() {}
function memoryPanelDirty() { return false; }
function thresholdPromptsDirty() { return false; }
function clearBeingNotices() {}
function clearModelError() {}
function stopPlayback() {}
let snDirty = false;
function updateLoungeTitle() {}
function renderMemory() {}
function loadStewardNotes() {}
function loadThresholdPrompts() {}
function loadModelFavorites() {}
function populateModelSelect() {}
function restoreVoiceProfileFor() {}
function syncPlaybackRow() {}
function bumpHistoryGen() { historyGen += 1; return historyGen; }
function appendTurn(speaker, text) {
  const wrap = {
    speaker, text, children: [],
    parentElement: null,
    appendChild(n) { wrap.children.push(n); return n; },
    remove() {
      const i = turns.indexOf(wrap);
      if (i >= 0) turns.splice(i, 1);
      const p = wrap.parentElement;
      if (p && p.children) {
        const j = p.children.indexOf(wrap);
        if (j >= 0) p.children.splice(j, 1);
      }
      wrap.parentElement = null;
    },
  };
  const tx = {textContent: text, dataset: {}, parentElement: wrap};
  wrap.textEl = tx;
  turns.push(wrap);
  elTranscript.appendChild(wrap);
  return tx;
}
function prependTurn(speaker, text) {
  const wrap = {speaker, text, remove() { const i = turns.indexOf(wrap); if (i >= 0) turns.splice(i, 1); }};
  const tx = {textContent: text, dataset: {}, parentElement: wrap};
  turns.unshift(wrap);
  return tx;
}
function removeTurn(textEl) {
  if (textEl && textEl.parentElement && textEl.parentElement.remove) textEl.parentElement.remove();
}
const crypto = {randomUUID() { uuidN += 1; return 'tid-' + uuidN; }};
const realSetTimeout = setTimeout;
global.setTimeout = (fn, ms, ...rest) => {
  if (typeof ms === 'number' && ms >= 50) {
    sleepCount += 1;
    if (sleepCount > 8) throw new Error('sleep unbounded');
    return realSetTimeout(fn, 0, ...rest);
  }
  return realSetTimeout(fn, ms, ...rest);
};
function historyBody(rows) {
  return {ok: true, status: 200, json: async () => rows};
}
function release(part, value) {
  const i = pending.findIndex(p => String(p.url).includes(part));
  if (i < 0) throw new Error('no pending fetch ' + part + ' among ' + pending.map(p => p.url).join(' | '));
  const p = pending.splice(i, 1)[0];
  if (value && value.reject) p.reject(value.reject);
  else p.resolve(value);
}
global.fetch = (url, opts) => {
  const u = String(url);
  if (u.includes('/api/turn-status')) {
    statusCalls += 1;
    if (statusCalls > 12) return Promise.reject(new Error('status poll unbounded'));
    if (statusHang === 'fetch' || statusHang === 'body') {
      return new Promise((resolve, reject) => {
        const signal = opts && opts.signal;
        const fail = () => reject(Object.assign(new Error('aborted'), {name: 'AbortError'}));
        if (signal) {
          if (signal.aborted) { fail(); return; }
          signal.addEventListener('abort', fail, {once: true});
        }
        if (statusHang === 'body') {
          resolve({status: 200, ok: true, json: () => new Promise(() => {})});
        }
      });
    }
    const plan = statusPlan.shift();
    if (!plan) return Promise.resolve({status: 404, ok: false, json: async () => ({detail: 'turn not found'})});
    if (plan.throw) return Promise.reject(new Error('status down'));
    return Promise.resolve({
      status: plan.status,
      ok: plan.status === 200,
      json: async () => plan.body || {},
    });
  }
  if (u.includes('/api/converse')) {
    const body = JSON.parse(opts.body);
    posted.push(body.turn_id);
    postedBodies.push({
      turn_id: body.turn_id,
      images: body.images || [],
      skip: !!body.skip_temporal_gap_note,
      message: body.message,
    });
    const plan = converseQueue.shift();
    if (plan) {
      if (plan.throw) return Promise.reject(new TypeError('socket hang up'));
      if (plan.hang) {
        return new Promise((resolve, reject) => {
          const signal = opts && opts.signal;
          let settled = false;
          const giveUp = (err) => { if (!settled) { settled = true; reject(err); } };
          const aborted = Object.assign(new Error('aborted'), {name: 'AbortError'});
          if (signal) {
            if (signal.aborted) { giveUp(aborted); return; }
            signal.addEventListener('abort', () => giveUp(aborted), {once: true});
          }
          realSetTimeout(() => giveUp(new Error('converse hang cap')), 1500);
        });
      }
      const resp = {
        status: plan.status,
        ok: plan.status >= 200 && plan.status < 300,
        statusText: plan.statusText || '',
        json: async () => {
          if (plan.bodyFail) throw new Error('broken body');
          return plan.body || {};
        },
      };
      resp.clone = () => resp;
      return Promise.resolve(resp);
    }
    if (converseMode === 'throw') return Promise.reject(new TypeError('socket hang up'));
  }
  return new Promise((resolve, reject) => { pending.push({url: u, opts, resolve, reject}); });
};
function texts() { return turns.map(t => t.text); }
function speakers() { return turns.map(t => t.speaker); }
function reloadButton() {
  const nodes = elTranscript.children || [];
  let found = null;
  for (const n of nodes) {
    const kids = n.children || [];
    const btn = kids.find(c => c.textContent === 'Reload');
    if (btn) found = btn;
  }
  return found;
}
function reloadLineText() {
  const nodes = elTranscript.children || [];
  let found = '';
  for (const n of nodes) {
    const kids = n.children || [];
    if (kids.some(c => c.textContent === 'Reload')) found = n.textContent || '';
  }
  return found;
}
function historyPending() {
  return pending.some(p => String(p.url).includes('/api/history')
    || String(p.url).includes('/api/profiles/history'));
}
function releaseHistory(value) {
  const part = pending.some(p => String(p.url).includes('/api/profiles/history'))
    ? '/api/profiles/history' : '/api/history';
  if (!pending.some(p => String(p.url).includes(part))) return false;
  release(part, value);
  return true;
}
function retryButton() {
  const panel = elTranscript.panel;
  if (!panel || !panel.children) return null;
  return panel.children.find(c => c.textContent === 'Retry') || null;
}
function switchTo(name) {
  elAgent.value = name;
  if (!elAgent.onchange) throw new Error('no being-change handler');
  elAgent.onchange();
}
function row(role, content, created) {
  return {role, content, created_at: created, id: content};
}
async function tick() { await new Promise(r => realSetTimeout(r, 0)); }
function deadline(label) {
  return new Promise((_, rej) => realSetTimeout(() => rej(new Error('deadline ' + label)), 2000));
}
async function wait(p, label) {
  return Promise.race([p, deadline(label)]);
}

const out = {};
(async () => {
  try {
    // H1 — late initial history must not replace the being now on screen.
    selectedAgentId = 'Alpha';
    const late = loadHistory('Alpha');
    switchTo('Beta');
    const current = loadHistory('Beta');
    release('/api/history?being=Beta', historyBody([row('assistant', 'BETA-WORD', '2024-02-01T00:00:00Z')]));
    await wait(current, 'h1-current');
    release('/api/history?being=Alpha', historyBody([row('assistant', 'ALPHA-WORD', '2024-01-01T00:00:00Z')]));
    await wait(late, 'h1-late');
    await tick();
    out.h1 = {texts: texts(), speakers: speakers()};

    // H2 — late Load earlier must not prepend, and must not stick paging.
    turns.length = 0; cues.length = 0; pending.length = 0;
    selectedAgentId = 'Alpha'; activeProfileLabel = null;
    oldestMessageDate = '2024-03-01T00:00:00Z'; noMoreHistory = false; loadEarlierBusy = false;
    const earlier = loadEarlier();
    switchTo('Beta');
    const afterSwitch = {disabled: elLoadEarlier.disabled, label: elLoadEarlier.textContent};
    const keptDate = oldestMessageDate;
    const keptNoMore = noMoreHistory;
    release('before=', historyBody([row('assistant', 'ALPHA-OLD', '2019-01-01T00:00:00Z')]));
    await wait(earlier, 'h2');
    await tick();
    out.h2 = {texts: texts(), speakers: speakers(), oldest: oldestMessageDate,
              keptDate, noMore: noMoreHistory, keptNoMore, busy: loadEarlierBusy,
              afterSwitch, buttonDisabled: elLoadEarlier.disabled,
              buttonLabel: elLoadEarlier.textContent};

    // H3 — an empty earlier page must not mark the new being as finished.
    turns.length = 0; cues.length = 0; pending.length = 0;
    selectedAgentId = 'Alpha'; activeProfileLabel = null; historyGen = historyGen;
    oldestMessageDate = '2024-03-01T00:00:00Z'; noMoreHistory = false; loadEarlierBusy = false;
    const emptyEarlier = loadEarlier();
    switchTo('Beta');
    release('before=', historyBody([]));
    await wait(emptyEarlier, 'h3');
    out.h3 = {noMore: noMoreHistory, busy: loadEarlierBusy, texts: texts()};

    // H4 — a failed earlier load must not cue the new being, and must not stick busy.
    cues.length = 0; pending.length = 0;
    selectedAgentId = 'Alpha'; activeProfileLabel = null;
    oldestMessageDate = '2024-03-01T00:00:00Z'; noMoreHistory = false; loadEarlierBusy = false;
    const badEarlier = loadEarlier();
    switchTo('Beta');
    release('before=', {reject: new Error('history down')});
    await wait(badEarlier, 'h4');
    out.h4 = {cues: cues.map(c => c.text), busy: loadEarlierBusy,
              buttonDisabled: elLoadEarlier.disabled, buttonLabel: elLoadEarlier.textContent};

    // H8 — entering a conversation while Load earlier is in flight must not
    // leave that conversation's button disabled or labelled Loading….
    turns.length = 0; cues.length = 0; pending.length = 0;
    selectedAgentId = 'Alpha'; activeProfileLabel = null; elAgent.value = 'Alpha';
    oldestMessageDate = '2024-03-01T00:00:00Z'; noMoreHistory = false; loadEarlierBusy = false;
    elLoadEarlier.disabled = false; elLoadEarlier.textContent = 'Load earlier';
    const earlierProfile = loadEarlier();
    const enteredStudy = enterProfile('Study');
    const studyRows = [];
    for (let i = 0; i < HISTORY_PAGE_SIZE; i++) {
      studyRows.push(row('assistant', 'STUDY-' + i, '2024-02-01T00:00:00Z'));
    }
    release('/api/profiles/enter', {ok: true, status: 200, json: async () => ({history: studyRows})});
    await wait(enteredStudy, 'h8-enter');
    const h8mid = {disabled: elLoadEarlier.disabled, label: elLoadEarlier.textContent,
                   busy: loadEarlierBusy};
    release('before=', historyBody([row('assistant', 'ALPHA-OLD', '2019-01-01T00:00:00Z')]));
    await wait(earlierProfile, 'h8-earlier');
    out.h8 = {mid: h8mid, disabled: elLoadEarlier.disabled, label: elLoadEarlier.textContent,
              busy: loadEarlierBusy, speakers: speakers().slice(0, 2)};

    // H9 — a stale profiles failure must not clear the conversation now on screen.
    turns.length = 0; cues.length = 0; pending.length = 0;
    selectedAgentId = 'Alpha'; activeProfileLabel = null; elAgent.value = 'Alpha';
    elCProfile.innerHTML = 'kept'; elCProfileCell.hidden = false;
    const alphaProfiles = loadConversationProfiles();
    switchTo('Beta');
    release('being=Beta', {ok: true, status: 200, json: async () => ({
      profiles: [{label: 'Study', key: 'study', role: ''}],
      primary_conversation: {mode: 'profile', profile_key: 'study', label: 'Study'},
    })});
    await tick();
    release('/api/profiles/enter', {ok: true, status: 200, json: async () => ({
      history: [row('assistant', 'STUDY-WORD', '2024-02-01T00:00:00Z')]})});
    for (let i = 0; i < 6 && !texts().includes('STUDY-WORD'); i++) await tick();
    release('being=Alpha', {reject: new Error('profiles down')});
    await wait(alphaProfiles, 'h9');
    await tick();
    out.h9 = {label: activeProfileLabel, hidden: elCProfileCell.hidden,
              texts: texts().slice(), html: elTranscript.innerHTML};

    // H10 — a rejected profile-enter body must not replace the conversation now on screen.
    turns.length = 0; cues.length = 0; pending.length = 0;
    selectedAgentId = 'Alpha'; activeProfileLabel = null; elAgent.value = 'Alpha';
    let rejectBody = null;
    const entered502 = enterProfile('Study');
    release('/api/profiles/enter', {
      ok: false, status: 502,
      json: () => new Promise((resolve, reject) => { rejectBody = reject; }),
    });
    await tick();
    switchTo('Beta');
    release('being=Beta', {ok: true, status: 200, json: async () => ({
      profiles: [],
      primary_conversation: {mode: 'implicit', label: 'Primary Conversation'},
    })});
    await tick();
    release('/api/history?being=Beta', historyBody([row('assistant', 'BETA-WORD', '2024-02-01T00:00:00Z')]));
    for (let i = 0; i < 6 && !texts().includes('BETA-WORD'); i++) await tick();
    const h10mid = texts().slice();
    if (rejectBody) rejectBody(new Error('body failed'));
    await wait(entered502, 'h10');
    await tick();
    out.h10 = {mid: h10mid, texts: texts().slice(), html: elTranscript.innerHTML};

    // H5 — Retry after a switch must not paint the old being.
    turns.length = 0; cues.length = 0; pending.length = 0;
    selectedAgentId = 'Alpha'; activeProfileLabel = null; elAgent.value = 'Alpha';
    const failed = loadHistory('Alpha');
    release('/api/history?being=Alpha', {ok: false, status: 500, json: async () => ({})});
    await wait(failed, 'h5-fail');
    const btn = retryButton();
    switchTo('Beta');
    if (btn && btn.onclick) {
      const again = btn.onclick();
      if (again && again.then) {
        if (pending.some(p => String(p.url).includes('/api/history'))) {
          release('/api/history', historyBody([row('assistant', 'ALPHA-RETRY', '2024-01-01T00:00:00Z')]));
        }
        await wait(again, 'h5-retry');
      }
    }
    await tick();
    out.h5 = {hadButton: !!btn, texts: texts(), speakers: speakers(),
              pending: pending.map(p => p.url)};

    // H6 — a profile enter invalidates an in-flight main-thread history load.
    turns.length = 0; pending.length = 0;
    selectedAgentId = 'Alpha'; activeProfileLabel = null; elAgent.value = 'Alpha';
    const main = loadHistory('Alpha');
    const entered = enterProfile('Study');
    release('/api/history?being=Alpha', historyBody([row('assistant', 'ALPHA-MAIN', '2024-01-01T00:00:00Z')]));
    await wait(main, 'h6-main');
    const mid = texts().slice();
    const midHtml = elTranscript.innerHTML;
    release('/api/profiles/enter', {ok: true, status: 200, json: async () => ({
      history: [row('assistant', 'STUDY-WORD', '2024-02-01T00:00:00Z')]})});
    await wait(entered, 'h6-enter');
    out.h6 = {mid, midHtml, final: texts()};

    // H7 — compaction completion after a switch must not reload the old being.
    turns.length = 0; pending.length = 0; cues.length = 0;
    selectedAgentId = 'Alpha'; activeProfileLabel = null; elAgent.value = 'Alpha';
    elCtxConfirmInput.value = 'COMPACT-NOW Alpha';
    elCtxCompactStatus.textContent = '';
    const compacting = runCompaction();
    switchTo('Beta');
    release('compaction/manual', {ok: true, status: 200, json: async () => ({
      status: 'ok', applied: true, live_before: 10, live_after: 2, recent_kept: true})});
    await wait(compacting, 'h7');
    await tick();
    if (pending.some(p => String(p.url).includes('/api/history'))) {
      release('/api/history', historyBody([row('assistant', 'ALPHA-COMPACT', '2024-01-01T00:00:00Z')]));
      await tick();
    }
    out.h7 = {texts: texts(), status: elCtxCompactStatus.textContent,
              pending: pending.map(p => p.url)};

    // H11 — a conversation switch during compaction must still show the result.
    turns.length = 0; pending.length = 0; cues.length = 0; compactRefreshes = 0;
    selectedAgentId = 'Alpha'; activeProfileLabel = null; elAgent.value = 'Alpha';
    elCtxConfirmInput.value = 'COMPACT-NOW Alpha';
    elCtxCompactStatus.textContent = '';
    const compactingProfile = runCompaction();
    const enteredDuring = enterProfile('Study');
    release('/api/profiles/enter', {ok: true, status: 200, json: async () => ({
      history: [row('assistant', 'STUDY-WORD', '2024-02-01T00:00:00Z')]})});
    await wait(enteredDuring, 'h11-enter');
    release('compaction/manual', {ok: true, status: 200, json: async () => ({
      status: 'ok', applied: true, live_before: 10, live_after: 2, recent_kept: true})});
    await wait(compactingProfile, 'h11');
    await tick();
    out.h11 = {status: elCtxCompactStatus.textContent, texts: texts().slice(),
               pending: pending.map(p => p.url), refreshes: compactRefreshes};

    // H12 — Compact now refused with a 409: three different facts, three
    // different sentences (review round 2). Each answer is released once.
    async function compactRefused(body) {
      turns.length = 0; pending.length = 0; cues.length = 0;
      selectedAgentId = 'Alpha'; activeProfileLabel = null; elAgent.value = 'Alpha';
      elCtxConfirmInput.value = 'COMPACT-NOW Alpha';
      elCtxCompactStatus.textContent = '';
      const p = runCompaction();
      release('compaction/manual', {ok: false, status: 409, json: async () => body});
      await wait(p, 'h12');
      await tick();
      return elCtxCompactStatus.textContent;
    }
    const TURN_DETAIL = 'Cannot apply to Alpha yet: the house is still checking a turn that was interrupted. Nothing was changed. It clears by itself once Letta shows that turn has ended.';
    out.h12 = {
      hold: await compactRefused({status: 'refused', applied: false, pending_change: true,
        detail: 'Alpha is paused: an earlier compaction is still being checked.'}),
      turn: await compactRefused({status: 'refused', applied: false, turn_unresolved: true,
        detail: TURN_DETAIL + '\nsecond line'}),
      busy: await compactRefused({status: 'refused', applied: false,
        detail: 'cannot apply while Alpha is active (mid-turn) — try again in a moment'}),
      turnDetail: TURN_DETAIL,
    };

    // S1 — lost POST, server has the completed turn: no second UUID.
    posted.length = 0; turns.length = 0; cues.length = 0; statusCalls = 0; sleepCount = 0;
    converseMode = 'throw'; statusPlan = [
      {status: 200, body: {state: 'in_progress'}},
      {status: 200, body: {state: 'completed'}},
    ];
    elInput.value = 'hello there'; selectedAgentId = 'Alpha'; inFlight = false;
    memoryRefreshes = 0;
    await send();
    const s1mem = memoryRefreshes;
    const s1cue = cues.map(c => c.text);
    const s1you = turns.filter(t => t.speaker === 'You').map(t => t.text);
    await send();
    out.s1 = {posted: posted.slice(), cue: s1cue, you: s1you, input: elInput.value,
              statusCalls, mem: s1mem};
    memoryRefreshes = 0;

    // S2 — server does not know the id: restore text, reuse the same id.
    posted.length = 0; turns.length = 0; cues.length = 0; statusCalls = 0; sleepCount = 0;
    statusPlan = []; uuidN = 0;
    elInput.value = 'hello there'; inFlight = false;
    await send();
    const s2input = elInput.value;
    const s2you = turns.filter(t => t.speaker === 'You').map(t => t.text);
    await send();
    out.s2 = {posted: posted.slice(), input: s2input, you: s2you, statusCalls,
              mem: memoryRefreshes};
    memoryRefreshes = 0;

    // S3 — status check itself fails: claim neither, keep the text, same id.
    posted.length = 0; turns.length = 0; cues.length = 0; statusCalls = 0; sleepCount = 0;
    statusPlan = [{throw: true}, {throw: true}, {throw: true}]; uuidN = 0;
    elInput.value = 'hello there'; inFlight = false;
    await send();
    const s3 = {cue: cues.map(c => c.text), input: elInput.value,
                you: turns.filter(t => t.speaker === 'You').map(t => t.text), statusCalls};
    await send();
    s3.posted = posted.slice();
    s3.mem = memoryRefreshes; memoryRefreshes = 0;
    out.s3 = s3;

    // S4 — still running when the bound ends: keep You, do not mint a new id.
    posted.length = 0; turns.length = 0; cues.length = 0; statusCalls = 0; sleepCount = 0;
    statusPlan = [
      {status: 200, body: {state: 'in_progress'}},
      {status: 200, body: {state: 'in_progress'}},
      {status: 200, body: {state: 'in_progress'}},
    ];
    uuidN = 0; elInput.value = 'hello there'; inFlight = false;
    await send();
    await send();
    out.s4 = {posted: posted.slice(), cue: cues.map(c => c.text),
              you: turns.filter(t => t.speaker === 'You').map(t => t.text), statusCalls,
              mem: memoryRefreshes};

    // S4b — the same words typed after a still-running lost turn are a new message.
    posted.length = 0; turns.length = 0; cues.length = 0; statusCalls = 0; sleepCount = 0;
    statusPlan = [
      {status: 200, body: {state: 'in_progress'}},
      {status: 200, body: {state: 'in_progress'}},
      {status: 200, body: {state: 'in_progress'}},
      {throw: true}, {throw: true}, {throw: true},
    ];
    uuidN = 0; heldTurns.clear(); elInput.value = 'yes'; inFlight = false;
    await send();
    elInput.value = 'yes';
    await send();
    out.s4b = {posted: posted.slice()};

    // S5 — uncertain: the existing recovery sentence, You kept, same id if retried.
    posted.length = 0; turns.length = 0; cues.length = 0; statusCalls = 0; sleepCount = 0;
    statusPlan = [{status: 200, body: {state: 'uncertain'}}];
    uuidN = 0; elInput.value = 'hello there'; inFlight = false;
    memoryRefreshes = 0;
    await send();
    const s5you = turns.filter(t => t.speaker === 'You').map(t => t.text);
    elInput.value = 'hello there';
    await send();
    out.s5 = {posted: posted.slice(), cue: cues.map(c => c.text), you: s5you,
              mem: memoryRefreshes};
    memoryRefreshes = 0;

    // S6 — threshold send, completed: the next click must not post a new UUID.
    posted.length = 0; turns.length = 0; cues.length = 0; statusCalls = 0; sleepCount = 0;
    statusPlan = [{status: 200, body: {state: 'completed'}}];
    uuidN = 0; inFlight = false; selectedAgentId = 'Alpha';
    await sendThreshold('DOORBELL-PROMPT', 'Hearth Threshold — Doorbell', {skipGap: true});
    const s6marker = turns.filter(t => t.text === 'DOORBELL-PROMPT').map(t => t.speaker);
    await sendThreshold('DOORBELL-PROMPT', 'Hearth Threshold — Doorbell', {skipGap: true});
    out.s6 = {posted: posted.slice(), marker: s6marker, cue: cues.map(c => c.text),
              mem: memoryRefreshes};

    // S7 — changed text after a missing turn mints a new id.
    posted.length = 0; statusCalls = 0; sleepCount = 0; statusPlan = []; uuidN = 0;
    elInput.value = 'hello there'; inFlight = false;
    await send();
    elInput.value = 'a different note';
    await send();
    out.s7 = {posted: posted.slice()};

    // S8 — a lost send that had a picture must resend that picture with the same id.
    posted.length = 0; postedBodies.length = 0; turns.length = 0; cues.length = 0;
    statusCalls = 0; sleepCount = 0; statusPlan = [{throw: true}, {throw: true}, {throw: true}];
    converseQueue = []; uuidN = 0; heldTurns.clear(); pendingImages = [
      {being: 'Alpha', filename: 'synthetic.png', previewUrl: 'blob:synthetic'},
    ];
    elInput.value = 'see this'; inFlight = false; selectedAgentId = 'Alpha';
    activeProfileLabel = null;
    await send();
    elInput.value = 'see this';
    await send();
    out.s8 = {posted: posted.slice(), bodies: postedBodies.slice(),
              input: elInput.value, held: heldNow()};

    // S8b — a doorbell's gap flag is part of the held request. The same words
    // typed in the composer are a different request and must not reuse the id.
    posted.length = 0; postedBodies.length = 0; turns.length = 0; cues.length = 0;
    statusCalls = 0; sleepCount = 0; statusPlan = [{throw: true}, {throw: true}, {throw: true}];
    converseQueue = []; uuidN = 0; heldTurns.clear(); pendingImages = [];
    inFlight = false; selectedAgentId = 'Alpha'; activeProfileLabel = null;
    await sendThreshold('DOORBELL-PROMPT', 'Hearth Threshold — Doorbell', {skipGap: true});
    elInput.value = 'DOORBELL-PROMPT';
    await send();
    out.s8b = {posted: posted.slice(), bodies: postedBodies.map(b => ({id: b.turn_id, skip: b.skip}))};

    // S9 — a conflict on that resend must not invite a fresh-id third send.
    posted.length = 0; postedBodies.length = 0; turns.length = 0; cues.length = 0;
    statusCalls = 0; sleepCount = 0; statusPlan = [{throw: true}, {throw: true}, {throw: true}];
    converseQueue = [
      {throw: true},
      {status: 409, body: {error: 'turn_id_conflict'}},
    ];
    uuidN = 0; heldTurns.clear(); pendingImages = [
      {being: 'Alpha', filename: 'synthetic.png', previewUrl: 'blob:synthetic'},
    ];
    elInput.value = 'see this'; inFlight = false;
    await send();
    await send();
    const s9you = turns.filter(t => t.speaker === 'You').map(t => t.text);
    const s9after = {input: elInput.value, cue: cues.map(c => c.text), you: s9you,
                     held: heldNow() && heldNow().turnId};
    await send();
    out.s9 = {posted: posted.slice(), bodies: postedBodies.slice(), after: s9after};

    // S10 — a later missing record overrides an earlier running claim.
    posted.length = 0; postedBodies.length = 0; turns.length = 0; cues.length = 0;
    statusCalls = 0; sleepCount = 0; converseQueue = []; heldTurns.clear(); pendingImages = [];
    statusPlan = [
      {status: 200, body: {state: 'in_progress'}},
      {status: 404},
      {status: 404},
    ];
    uuidN = 0; elInput.value = 'hello there'; inFlight = false; selectedAgentId = 'Alpha';
    await send();
    const s10cue = cues.map(c => c.text);
    const s10input = elInput.value;
    elInput.value = 'hello there';
    await send();
    out.s10 = {posted: posted.slice(), cue: s10cue, input: s10input};

    // S11 — a later failed record is not still running, and the id is not reused.
    posted.length = 0; turns.length = 0; cues.length = 0;
    statusCalls = 0; sleepCount = 0; heldTurns.clear();
    statusPlan = [
      {status: 200, body: {state: 'in_progress'}},
      {status: 200, body: {state: 'failed'}},
      {status: 200, body: {state: 'failed'}},
    ];
    uuidN = 0; elInput.value = 'hello there'; inFlight = false;
    await send();
    const s11 = {cue: cues.map(c => c.text), input: elInput.value};
    elInput.value = 'hello there';
    statusPlan = [{throw: true}];
    await send();
    s11.posted = posted.slice();
    out.s11 = s11;

    // S12 — a 409 failed turn is not "busy", and the next send can use a new id.
    posted.length = 0; turns.length = 0; cues.length = 0; converseQueue = [
      {status: 409, body: {error: 'turn_failed'}},
    ];
    uuidN = 0; heldTurns.clear(); elInput.value = 'hello there'; inFlight = false;
    await send();
    out.s12 = {cue: cues.map(c => c.text), input: elInput.value, posted: posted.slice()};

    // L3 (L-L3) — a refused send that is not a 409 shows the server's own
    // sentence: a string only, its first line, bounded; else the status line.
    async function refusedWith(plan, useThreshold) {
      posted.length = 0; turns.length = 0; cues.length = 0; heldTurns.clear();
      elTranscript.innerHTML = '';
      uuidN = 0; inFlight = false; pendingImages = [];
      converseQueue = [plan];
      if (useThreshold) {
        await sendThreshold('DOORBELL-PROMPT', 'Hearth Threshold — Doorbell', {skipGap: true});
      } else {
        elInput.value = 'hello there';
        await send();
      }
      return {cue: cues.map(c => c.text), input: elInput.value, inFlight,
              turns: texts().length};
    }
    out.ll3 = {};
    for (const [label, th] of [['send', false], ['threshold', true]]) {
      out.ll3[label] = {
        detail: await refusedWith({status: 503, statusText: 'Service Unavailable',
          body: {detail: 'The house is still starting.\nSECOND-LINE'}}, th),
        message: await refusedWith({status: 413, statusText: 'Too Large',
          body: {message: 'That message is too large.', detail: 'OTHER'}}, th),
        list: await refusedWith({status: 422, statusText: 'Unprocessable',
          body: {detail: [{loc: ['body'], msg: 'RAW-VALIDATION'}]}}, th),
        long: await refusedWith({status: 500, statusText: 'Server Error',
          body: {detail: 'x'.repeat(5000)}}, th),
        unreadable: await refusedWith({status: 502, statusText: 'Bad Gateway',
          bodyFail: true}, th),
      };
    }

    // L-L2 — pictures staged for a message the server refuses go back into
    // the tray with the words; a picture is never listed twice, never for
    // another being, and never past the cap.
    async function refusedPictures(plan, opts) {
      posted.length = 0; postedBodies.length = 0; turns.length = 0; cues.length = 0;
      heldTurns.clear(); elTranscript.innerHTML = '';
      uuidN = 0; inFlight = false;
      selectedAgentId = 'Alpha'; elAgent.value = 'Alpha';
      pendingImages = [
        {being: 'Alpha', filename: 'one.png', previewUrl: 'blob:1'},
        {being: 'Alpha', filename: 'two.png', previewUrl: 'blob:2'},
      ];
      converseQueue = [plan];
      elInput.value = 'look at these';
      const going = send();
      if (opts && opts.stagedMeanwhile) pendingImages = opts.stagedMeanwhile.slice();
      if (opts && opts.switchTo) selectedAgentId = opts.switchTo;
      await going;
      const res = {tray: pendingImages.map(p => p.filename), input: elInput.value,
                   sent: (postedBodies[0] || {}).images};
      selectedAgentId = 'Alpha';
      return res;
    }
    const busyPlan = {status: 409, body: {error: 'agent_busy'}};
    out.ll2 = {
      busy: await refusedPictures(busyPlan),
      notReady: await refusedPictures({status: 503, body: {detail: 'starting'}}),
      meanwhile: await refusedPictures(busyPlan, {stagedMeanwhile: [
        {being: 'Alpha', filename: 'two.png', previewUrl: 'blob:2b'},
        {being: 'Alpha', filename: 'three.png', previewUrl: 'blob:3'},
        {being: 'Alpha', filename: 'four.png', previewUrl: 'blob:4'},
        {being: 'Alpha', filename: 'five.png', previewUrl: 'blob:5'},
      ]}),
      switched: await refusedPictures(busyPlan, {switchTo: 'Beta'}),
    };
    pendingImages = [];

    // L-L4 — a 409 turn_failed on a Doorbell press says ITS way out (there
    // is no word to change), and an ordinary could-not-tell says neither.
    out.ll4 = {
      pressed: await refusedWith({status: 409, body: {error: 'turn_failed'}}, true),
      typed: await refusedWith({status: 409, body: {error: 'turn_failed'}}, false),
      plain: await refusedWith({status: 409, body: {}}, false),
    };
    heldTurns.clear();

    function cancelWait() {
      if (typeof stopWaiting === 'function') stopWaiting();
      else if (turnAbort) turnAbort.abort();
    }
    // S13 — Stop waiting must free the page while a status fetch never settles.
    posted.length = 0; cues.length = 0; statusCalls = 0; sleepCount = 0;
    statusHang = 'fetch'; converseQueue = []; heldTurns.clear(); pendingImages = [];
    uuidN = 0; elInput.value = 'hello there'; inFlight = false; selectedAgentId = 'Alpha';
    const hungFetch = send();
    await new Promise(r => realSetTimeout(r, 40));
    cancelWait();
    const stopFetch = await Promise.race([
      hungFetch.then(() => 'settled'),
      new Promise(r => realSetTimeout(() => r('stuck'), 500)),
    ]);
    out.s13 = {result: stopFetch, inFlight, disabled: elInput.disabled,
               input: elInput.value, cue: cues.map(c => c.text)};
    statusHang = null;

    // S14 — a status body that never finishes must also free the page.
    cues.length = 0; statusCalls = 0; sleepCount = 0; statusHang = 'body';
    elInput.value = 'hello there'; inFlight = false; heldTurns.clear();
    const hungBody = send();
    await new Promise(r => realSetTimeout(r, 40));
    cancelWait();
    const stopBody = await Promise.race([
      hungBody.then(() => 'settled'),
      new Promise(r => realSetTimeout(() => r('stuck'), 500)),
    ]);
    out.s14 = {result: stopBody, inFlight, disabled: elInput.disabled};
    statusHang = null;

    // S15 — without Stop waiting, a hung status fetch still settles on its own deadline.
    cues.length = 0; statusCalls = 0; sleepCount = 0; statusHang = 'fetch';
    elInput.value = 'hello there'; inFlight = false; heldTurns.clear();
    const hungDeadline = send();
    const deadlineResult = await Promise.race([
      hungDeadline.then(() => 'settled'),
      new Promise(r => realSetTimeout(() => r('stuck'), 5000)),
    ]);
    out.s15 = {result: deadlineResult, inFlight, disabled: elInput.disabled, statusCalls};
    statusHang = null;

    // S16 — a turn still running after the poll offers Reload, and it loads history.
    turns.length = 0; cues.length = 0; pending.length = 0; statusCalls = 0; sleepCount = 0;
    statusHang = null; converseQueue = []; heldTurns.clear();
    statusPlan = [
      {status: 200, body: {state: 'in_progress'}},
      {status: 200, body: {state: 'in_progress'}},
      {status: 200, body: {state: 'in_progress'}},
    ];
    uuidN = 0; elInput.value = 'hello there'; inFlight = false; selectedAgentId = 'Alpha';
    activeProfileLabel = null; elAgent.value = 'Alpha';
    await send();
    const reload = reloadButton();
    let s16texts = texts().slice();
    if (reload && reload.onclick) {
      const again = reload.onclick();
      if (again && again.then && pending.some(p => String(p.url).includes('/api/history'))) {
        release('/api/history', historyBody([row('assistant', 'LATER-WORD', '2024-04-01T00:00:00Z')]));
        await wait(again, 's16');
      }
      s16texts = texts().slice();
    }
    out.s16 = {had: !!reload, texts: s16texts};

    // S17 — Reload after a switch must not load the old being.
    turns.length = 0; pending.length = 0; statusCalls = 0; sleepCount = 0;
    statusPlan = [
      {status: 200, body: {state: 'in_progress'}},
      {status: 200, body: {state: 'in_progress'}},
      {status: 200, body: {state: 'in_progress'}},
    ];
    elInput.value = 'hello there'; inFlight = false; selectedAgentId = 'Alpha'; elAgent.value = 'Alpha';
    await send();
    const reloadLate = reloadButton();
    switchTo('Beta');
    const beforePending = pending.map(p => p.url);
    if (reloadLate && reloadLate.onclick) reloadLate.onclick();
    await tick();
    out.s17 = {had: !!reloadLate,
               added: pending.map(p => p.url).filter(u => !beforePending.includes(u))};

    // L4 — "check the history" has to be doable on this page, not by reloading
    // the browser (that would drop the held id and the composer text).
    turns.length = 0; cues.length = 0; pending.length = 0; statusCalls = 0; sleepCount = 0;
    statusHang = null; converseQueue = []; heldTurns.clear(); pendingImages = [];
    statusPlan = [{throw: true}, {throw: true}, {throw: true}];
    uuidN = 0; elInput.value = 'hello there'; inFlight = false; selectedAgentId = 'Alpha';
    activeProfileLabel = null; elAgent.value = 'Alpha';
    await send();
    const couldNotTellReload = reloadButton();
    const l4line = reloadLineText();
    const l4input = elInput.value;
    let l4texts = texts().slice();
    if (couldNotTellReload && couldNotTellReload.onclick) {
      const again = couldNotTellReload.onclick();
      if (again && again.then && pending.some(p => String(p.url).includes('/api/history'))) {
        release('/api/history', historyBody([row('assistant', 'LATER-WORD', '2024-04-01T00:00:00Z')]));
        await wait(again, 'l4');
        l4texts = texts().slice();
      }
    }
    out.l4 = {had: !!couldNotTellReload, line: l4line, input: l4input, after: elInput.value,
              texts: l4texts, cue: cues.map(c => c.text)};

    // F1 — a 409 whose body cannot be read is not proof the server never
    // took the turn. The next send of the same words must keep the id.
    posted.length = 0; postedBodies.length = 0; turns.length = 0; cues.length = 0;
    pending.length = 0; statusCalls = 0; sleepCount = 0; statusHang = null;
    converseQueue = [
      {throw: true},
      {status: 409, bodyFail: true},
      {throw: true},
    ];
    statusPlan = [
      {throw: true}, {throw: true}, {throw: true},
      {throw: true}, {throw: true}, {throw: true},
    ];
    uuidN = 0; heldTurns.clear(); pendingImages = []; converseMode = 'delay';
    elInput.value = 'hello'; inFlight = false; selectedAgentId = 'Alpha';
    activeProfileLabel = null;
    await send();
    elInput.value = 'hello';
    await send();
    const f1mid = {held: heldNow() && heldNow().turnId, input: elInput.value,
                   cue: cues.map(c => c.text)};
    elInput.value = 'hello';
    await send();
    out.f1 = {posted: posted.slice(), mid: f1mid};

    // F1 — Stop waiting before the resend's headers is the same ambiguity.
    posted.length = 0; cues.length = 0; statusCalls = 0; sleepCount = 0;
    converseQueue = [
      {throw: true},
      {hang: true},
      {throw: true},
    ];
    statusPlan = [
      {throw: true}, {throw: true}, {throw: true},
      {throw: true}, {throw: true}, {throw: true},
    ];
    uuidN = 0; heldTurns.clear(); elInput.value = 'hello'; inFlight = false;
    await send();
    const f1aStatus = statusCalls;
    elInput.value = 'hello';
    const abortedRetry = send();
    await new Promise(r => realSetTimeout(r, 30));
    if (typeof stopWaiting === 'function') stopWaiting();
    const abortResult = await Promise.race([
      abortedRetry.then(() => 'settled'),
      new Promise(r => realSetTimeout(() => r('stuck'), 2000)),
    ]);
    const f1aMid = {held: heldNow() && heldNow().turnId, cue: cues.map(c => c.text),
                    statusCalls, inFlight};
    elInput.value = 'hello';
    await send();
    out.f1a = {posted: posted.slice(), result: abortResult, mid: f1aMid,
               statusBefore: f1aStatus};

    // F1 — the doorbell path has the same two holes.
    posted.length = 0; cues.length = 0; statusCalls = 0; sleepCount = 0;
    converseQueue = [
      {throw: true},
      {status: 409, bodyFail: true},
      {throw: true},
    ];
    statusPlan = [
      {throw: true}, {throw: true}, {throw: true},
      {throw: true}, {throw: true}, {throw: true},
    ];
    uuidN = 0; heldTurns.clear(); inFlight = false; selectedAgentId = 'Alpha';
    await sendThreshold('DOORBELL-PROMPT', 'Hearth Threshold — Doorbell', {skipGap: true});
    await sendThreshold('DOORBELL-PROMPT', 'Hearth Threshold — Doorbell', {skipGap: true});
    await sendThreshold('DOORBELL-PROMPT', 'Hearth Threshold — Doorbell', {skipGap: true});
    out.f1b = {posted: posted.slice(), held: heldNow() && heldNow().turnId,
               cue: cues.map(c => c.text)};

    // F2 — failed is a turn that may already have run. It is not proof the
    // message never arrived, so the id stays and the page does not say so.
    posted.length = 0; cues.length = 0; statusCalls = 0; sleepCount = 0;
    converseQueue = [{throw: true}, {throw: true}];
    statusPlan = [{status: 200, body: {state: 'failed'}}];
    uuidN = 0; heldTurns.clear(); pendingImages = [];
    elInput.value = 'hello'; inFlight = false; selectedAgentId = 'Alpha';
    await send();
    const f2mid = {held: heldNow() && heldNow().turnId, input: elInput.value,
                   cue: cues.map(c => c.text),
                   you: turns.filter(t => t.speaker === 'You').map(t => t.text)};
    elInput.value = 'hello';
    statusPlan = [{throw: true}, {throw: true}, {throw: true}];
    await send();
    out.f2 = {posted: posted.slice(), mid: f2mid};

    posted.length = 0; cues.length = 0; statusCalls = 0; sleepCount = 0;
    converseQueue = [
      {throw: true},
      {status: 409, body: {error: 'turn_failed'}},
      {throw: true},
    ];
    statusPlan = [
      {throw: true}, {throw: true}, {throw: true},
      {throw: true}, {throw: true}, {throw: true},
    ];
    uuidN = 0; heldTurns.clear(); elInput.value = 'hello'; inFlight = false;
    await send();
    elInput.value = 'hello';
    await send();
    const f2bMid = {held: heldNow() && heldNow().turnId, cue: cues.map(c => c.text)};
    elInput.value = 'hello';
    await send();
    out.f2b = {posted: posted.slice(), mid: f2bMid};

    function visibleNow() {
      return (elTranscript.children || []).map(
        (n) => (n.textEl && n.textEl.textContent) || n.textContent || '');
    }
    function attached(el) {
      return !!(el && el.parentElement && elTranscript.children.includes(el.parentElement));
    }
    // F3 — Reload while a later reply is still arriving must not detach it.
    turns.length = 0; cues.length = 0; pending.length = 0; statusCalls = 0; sleepCount = 0;
    statusHang = null; heldTurns.clear(); pendingImages = []; sseGate = null; liveReply = null;
    converseMode = 'delay'; converseQueue = [{throw: true}];
    statusPlan = [
      {status: 200, body: {state: 'in_progress'}},
      {status: 200, body: {state: 'in_progress'}},
      {status: 200, body: {state: 'in_progress'}},
    ];
    uuidN = 0; elInput.value = 'lost'; inFlight = false; selectedAgentId = 'Alpha';
    activeProfileLabel = null; elAgent.value = 'Alpha';
    await send();
    const oldReload = reloadButton();
    let releaseSse = null;
    sseGate = new Promise((resolve) => {
      releaseSse = resolve;
      realSetTimeout(resolve, 1500);
    });
    liveReply = null;
    converseQueue = [{status: 200, body: {}}];
    elInput.value = 'live hello'; inFlight = false;
    const live = send();
    for (let i = 0; i < 8 && !liveReply; i++) await tick();
    const f3before = {inFlight, attached: attached(liveReply)};
    const pendingBefore = pending.length;
    if (oldReload && oldReload.onclick) oldReload.onclick();
    await tick();
    if (liveReply) handleEvent({event_type: 'assistant_message', delta: 'NEW-REPLY'}, liveReply);
    out.f3 = {
      had: !!oldReload, before: f3before,
      attached: attached(liveReply),
      replyText: liveReply && liveReply.textContent,
      visible: visibleNow(),
      addedHistory: pending.slice(pendingBefore).some(p => String(p.url).includes('/api/history')),
    };
    if (releaseSse) releaseSse();
    sseGate = null;
    await Promise.race([
      live.then(() => 'settled'),
      new Promise(r => realSetTimeout(() => r('stuck'), 2000)),
    ]);

    // F3 — Reload already fetching when Send begins must not paint over that send.
    turns.length = 0; cues.length = 0; pending.length = 0; statusCalls = 0; sleepCount = 0;
    heldTurns.clear(); liveReply = null; sseGate = null; inFlight = false;
    converseQueue = [{throw: true}];
    statusPlan = [
      {status: 200, body: {state: 'in_progress'}},
      {status: 200, body: {state: 'in_progress'}},
      {status: 200, body: {state: 'in_progress'}},
    ];
    elInput.value = 'lost'; selectedAgentId = 'Alpha';
    await send();
    const earlyReload = reloadButton();
    let earlyLoad = null;
    if (earlyReload && earlyReload.onclick) earlyLoad = earlyReload.onclick();
    await tick();
    releaseSse = null;
    sseGate = new Promise((resolve) => {
      releaseSse = resolve;
      realSetTimeout(resolve, 1500);
    });
    liveReply = null;
    converseQueue = [{status: 200, body: {}}];
    elInput.value = 'live hello'; inFlight = false;
    const liveAfter = send();
    for (let i = 0; i < 8 && !liveReply; i++) await tick();
    if (pending.some(p => String(p.url).includes('/api/history'))) {
      release('/api/history', historyBody([row('assistant', 'OLD-REPLY', '2024-04-01T00:00:00Z')]));
    }
    if (earlyLoad && earlyLoad.then) await wait(earlyLoad, 'f3b');
    if (liveReply) handleEvent({event_type: 'assistant_message', delta: 'NEW-REPLY'}, liveReply);
    out.f3b = {
      had: !!earlyReload, inFlight,
      attached: attached(liveReply),
      replyText: liveReply && liveReply.textContent,
      visible: visibleNow(),
    };
    if (releaseSse) releaseSse();
    sseGate = null;
    await Promise.race([
      liveAfter.then(() => 'settled'),
      new Promise(r => realSetTimeout(() => r('stuck'), 2000)),
    ]);

    // A Reload started from the unknown-delivery line, then a newer turn that
    // finishes before that history response (or its JSON body) comes back.
    // The hold is a promise the test releases, not a timer.
    async function lostReload() {
      turns.length = 0; cues.length = 0; pending.length = 0;
      statusCalls = 0; sleepCount = 0; statusHang = null;
      heldTurns.clear(); liveReply = null; sseGate = null; inFlight = false;
      pendingImages = []; converseMode = 'delay';
      elTranscript.innerHTML = '';
      converseQueue = [{throw: true}];
      statusPlan = [{throw: true}, {throw: true}, {throw: true}];
      uuidN = 0; elInput.value = 'lost'; selectedAgentId = 'Alpha';
      activeProfileLabel = null; elAgent.value = 'Alpha';
      await send();
      const btn = reloadButton();
      let load = null;
      if (btn && btn.onclick) load = btn.onclick();
      await tick();
      return {had: !!btn, load, startedHistory: historyPending()};
    }
    async function finishNewer() {
      let releaseSse = null;
      sseGate = new Promise((resolve) => { releaseSse = resolve; });
      liveReply = null;
      converseQueue = [{status: 200, body: {}}];
      elInput.value = 'new question';
      inFlight = false;
      const live = send();
      for (let i = 0; i < 8 && !liveReply; i++) await tick();
      if (liveReply) {
        handleEvent({event_type: 'assistant_message', delta: 'NEW-ANSWER'}, liveReply);
      }
      const reply = liveReply;
      if (releaseSse) releaseSse();
      sseGate = null;
      const settled = await Promise.race([
        live.then(() => 'settled'),
        new Promise(r => realSetTimeout(() => r('stuck'), 2000)),
      ]);
      return {
        settled, inFlight, reply,
        before: visibleNow(),
        attached: attached(reply),
      };
    }
    const lateWhole = await lostReload();
    const lateMid = await finishNewer('f3c');
    const releasedWhole = releaseHistory(
      historyBody([row('assistant', 'OLD-ANSWER', '2024-04-01T00:00:00Z')]));
    if (lateWhole.load && lateWhole.load.then) await wait(lateWhole.load, 'f3c');
    await tick();
    out.f3c = {
      had: lateWhole.had,
      startedHistory: lateWhole.startedHistory,
      released: releasedWhole,
      settled: lateMid.settled,
      inFlight: lateMid.inFlight,
      before: lateMid.before,
      after: visibleNow(),
      attached: attached(lateMid.reply),
    };

    let releaseJson = null;
    const slowBody = {
      ok: true, status: 200,
      json() {
        return new Promise((resolve) => {
          releaseJson = () => resolve([
            row('assistant', 'OLD-BODY', '2024-04-01T00:00:00Z'),
          ]);
        });
      },
    };
    const lateBody = await lostReload();
    const headersOut = releaseHistory(slowBody);
    await tick();
    const bodyMid = await finishNewer('f3d');
    const bodyHeld = typeof releaseJson === 'function';
    if (bodyHeld) releaseJson();
    if (lateBody.load && lateBody.load.then) await wait(lateBody.load, 'f3d');
    await tick();
    out.f3d = {
      had: lateBody.had,
      startedHistory: lateBody.startedHistory,
      headersOut,
      bodyHeld,
      settled: bodyMid.settled,
      inFlight: bodyMid.inFlight,
      before: bodyMid.before,
      after: visibleNow(),
      attached: attached(bodyMid.reply),
      errorPanel: !!(elTranscript.panel && elTranscript.panel.className === 'transcript-error'),
    };

    const lateErr = await lostReload();
    const errMid = await finishNewer('f3e');
    const releasedErr = releaseHistory({reject: new Error('history down')});
    if (lateErr.load && lateErr.load.then) await wait(lateErr.load, 'f3e');
    await tick();
    out.f3e = {
      had: lateErr.had,
      startedHistory: lateErr.startedHistory,
      released: releasedErr,
      settled: errMid.settled,
      inFlight: errMid.inFlight,
      before: errMid.before,
      after: visibleNow(),
      attached: attached(errMid.reply),
      errorPanel: !!(elTranscript.panel && elTranscript.panel.className === 'transcript-error'),
    };

    // L3 — every gap the page declares is a gap the status check actually waits.
    sleptGaps.length = 0; statusCalls = 0; sleepCount = 0; cues.length = 0;
    statusHang = null; sseGate = null; liveReply = null; heldTurns.clear();
    converseQueue = [{throw: true}]; converseMode = 'delay'; pendingImages = [];
    statusPlan = [{throw: true}, {throw: true}, {throw: true}, {throw: true}];
    uuidN = 0; elInput.value = 'hello'; inFlight = false; selectedAgentId = 'Alpha';
    await send();
    out.l3 = {slept: sleptGaps.slice(), tries: TURN_STATUS_TRIES, calls: statusCalls};

    // N1 — Send while Load earlier is held must not leave paging disabled.
    // The earlier page is discarded; the button comes back for this transcript.
    async function heldPaging(profile, useThreshold) {
      turns.length = 0; cues.length = 0; pending.length = 0; posted.length = 0;
      statusCalls = 0; sleepCount = 0; statusHang = null; heldTurns.clear();
      liveReply = null; sseGate = null; inFlight = false; converseMode = 'delay';
      pendingImages = [];
      elTranscript.innerHTML = '';
      selectedAgentId = 'Alpha'; elAgent.value = 'Alpha';
      activeProfileLabel = profile;
      oldestMessageDate = '2024-03-01T00:00:00Z';
      noMoreHistory = false; loadEarlierBusy = false; loadEarlierOwner = 0;
      elLoadEarlier.disabled = false; elLoadEarlier.textContent = 'Load earlier';
      const earlier = loadEarlier();
      await tick();
      if (useThreshold) {
        converseQueue = [{status: 200, body: {}}];
        await sendThreshold('DOORBELL-PROMPT', 'Hearth Threshold — Doorbell', {skipGap: true});
      } else {
        converseQueue = [{status: 200, body: {}}];
        elInput.value = 'question';
        await send();
      }
      const released = pending.some(p => String(p.url).includes('before='));
      if (released) {
        release('before=', historyBody([row('assistant', 'HELD-PAGE', '2019-01-01T00:00:00Z')]));
      }
      await wait(earlier, 'n1');
      await tick();
      return {
        profile: profile || '',
        threshold: !!useThreshold,
        released,
        disabled: elLoadEarlier.disabled,
        label: elLoadEarlier.textContent,
        busy: loadEarlierBusy,
        inFlight,
        oldest: oldestMessageDate,
        noMore: noMoreHistory,
        painted: texts().includes('HELD-PAGE'),
      };
    }
    out.n1 = {
      primarySend: await heldPaging(null, false),
      primaryThreshold: await heldPaging(null, true),
      profileSend: await heldPaging('Study', false),
      profileThreshold: await heldPaging('Study', true),
    };

    // N2 — a refused second Send must not kill the first turn's Reload.
    async function refusedReload(profile, useThreshold) {
      turns.length = 0; cues.length = 0; pending.length = 0; posted.length = 0;
      statusCalls = 0; sleepCount = 0; statusHang = null; heldTurns.clear();
      liveReply = null; sseGate = null; inFlight = false; converseMode = 'delay';
      pendingImages = [];
      elTranscript.innerHTML = '';
      selectedAgentId = 'Alpha'; elAgent.value = 'Alpha';
      activeProfileLabel = profile;
      converseQueue = [{throw: true}];
      statusPlan = [
        {status: 200, body: {state: 'in_progress'}},
        {status: 200, body: {state: 'in_progress'}},
        {status: 200, body: {state: 'in_progress'}},
      ];
      uuidN = 0;
      if (useThreshold) {
        await sendThreshold('DOORBELL-PROMPT', 'Hearth Threshold — Doorbell', {skipGap: true});
      } else {
        elInput.value = 'first question';
        await send();
      }
      const btn = reloadButton();
      converseQueue = [{status: 409, body: {error: 'agent_busy'}}];
      if (useThreshold) {
        await sendThreshold('OTHER-PROMPT', 'Hearth Threshold — Wrap Up', {skipGap: false});
      } else {
        elInput.value = 'other question';
        await send();
      }
      const still = reloadButton();
      const before = pending.length;
      if (still && still.onclick) still.onclick();
      await tick();
      const requested = pending.slice(before).some(p =>
        String(p.url).includes('/api/history') || String(p.url).includes('/api/profiles/history'));
      return {
        profile: profile || '',
        threshold: !!useThreshold,
        present: !!btn,
        still: !!still,
        inFlight,
        requested,
      };
    }
    out.n2 = {
      primarySend: await refusedReload(null, false),
      primaryThreshold: await refusedReload(null, true),
      profileSend: await refusedReload('Study', false),
      profileThreshold: await refusedReload('Study', true),
    };

    // W1 — O2-04: "Stop waiting" on a turn that reached the being offers a
    // Reload; pressed while the turn is still running it keeps the line and
    // says so, and once the turn is over it loads the reply.
    async function stoppedReload(useThreshold) {
      turns.length = 0; cues.length = 0; pending.length = 0; posted.length = 0;
      elTranscript.innerHTML = '';
      statusCalls = 0; sleepCount = 0; statusHang = null; heldTurns.clear();
      liveReply = null; inFlight = false; converseMode = 'delay';
      selectedAgentId = 'Alpha'; elAgent.value = 'Alpha'; activeProfileLabel = null;
      uuidN = 0; pendingImages = [];
      converseQueue = [{status: 200}];
      sseGate = Promise.reject(Object.assign(new Error('aborted'), {name: 'AbortError'}));
      sseGate.catch(() => {});
      if (useThreshold) {
        await wait(sendThreshold('DOORBELL-PROMPT', 'Hearth Threshold — Doorbell', {skipGap: true}), 'w1-send');
      } else {
        elInput.value = 'are you there';
        await wait(send(), 'w1-send');
      }
      sseGate = null;
      const first = reloadButton();
      const res = {offered: !!first, line: reloadLineText(), inFlight,
                   stopCue: cues.map(c => c.text)};
      if (!first) return res;
      // Still running: three status reads, all in_progress.
      cues.length = 0; statusCalls = 0; sleepCount = 0;
      statusPlan = [1, 2, 3].map(() => ({status: 200, body: {state: 'in_progress'}}));
      await wait(first.onclick(), 'w1-early');
      res.early = {cue: cues.map(c => c.text), still: reloadButton() === first,
                   historyAsked: historyPending(), disabled: !!first.disabled,
                   statusCalls};
      // Review fix (Grok W2a #1): a status the house cannot read, or has no
      // record of, says nothing about the turn — nothing on screen is thrown
      // away, the line stays, and no history is asked for.
      const before = elTranscript.innerHTML;
      res.unreadable = {};
      for (const [key, plan] of [
        ['throws', [1, 2, 3].map(() => ({throw: true}))],
        ['server_error', [1, 2, 3].map(() => ({status: 500, body: {}}))],
        ['missing', [1, 2, 3].map(() => ({status: 404, body: {detail: 'turn not found'}}))],
      ]) {
        cues.length = 0; statusCalls = 0; sleepCount = 0;
        statusPlan = plan;
        await wait(first.onclick(), 'w1-' + key);
        res.unreadable[key] = {
          cue: cues.map(c => c.text), still: reloadButton() === first,
          historyAsked: historyPending(), disabled: !!first.disabled,
          kept: elTranscript.innerHTML === before
            && !elTranscript.innerHTML.includes('Loading history'),
          statusCalls};
      }
      // Over: the history is read and the reply is on screen.
      cues.length = 0; statusCalls = 0; sleepCount = 0;
      statusPlan = [{status: 200, body: {state: 'completed'}}];
      const loading = first.onclick();
      for (let i = 0; i < 6 && !historyPending(); i++) await tick();
      res.late = {historyAsked: historyPending()};
      if (res.late.historyAsked) {
        releaseHistory(historyBody([row('assistant', 'THE-REPLY', '2024-05-01T00:00:00Z')]));
        await wait(loading, 'w1-late');
        await tick();
        res.late.texts = texts();
        res.late.lineGone = !reloadButton();
      }
      // A different being on screen: the old button does nothing.
      statusCalls = 0; statusPlan = [];
      selectedAgentId = 'Beta';
      await wait(Promise.resolve(first.onclick()), 'w1-foreign');
      res.foreign = {statusCalls, historyAsked: historyPending()};
      selectedAgentId = 'Alpha';
      return res;
    }
    out.w1 = {send: await stoppedReload(false), threshold: await stoppedReload(true)};

    // L-L1 — a message sent while the history is still loading: the loading
    // line does not stay for good, the late history is not painted over the
    // turn, Send was never held back, and Reload brings the history.
    async function sentWhileLoading(useThreshold) {
      turns.length = 0; cues.length = 0; pending.length = 0; posted.length = 0;
      elTranscript.innerHTML = '';
      statusCalls = 0; heldTurns.clear(); liveReply = null; sseGate = null;
      inFlight = false; converseMode = 'delay';
      selectedAgentId = 'Alpha'; elAgent.value = 'Alpha'; activeProfileLabel = null;
      uuidN = 0; pendingImages = [];
      const loading = loadHistory('Alpha');
      await tick();
      const res = {loadingShown: elTranscript.innerHTML.includes('Loading history'),
                   asked: historyPending(), sendFree: !inFlight && !elInput.disabled};
      converseQueue = [{status: 200}];
      if (useThreshold) {
        await wait(sendThreshold('DOORBELL-PROMPT', 'Hearth Threshold — Doorbell', {skipGap: true}), 'll1-send');
      } else {
        elInput.value = 'good morning';
        await wait(send(), 'll1-send');
      }
      res.posted = posted.length;
      res.loadingLeft = elTranscript.innerHTML.includes('Loading');
      res.line = reloadLineText();
      res.turnsAfterSend = texts();
      releaseHistory(historyBody([row('assistant', 'OLD-HISTORY', '2024-05-01T00:00:00Z')]));
      await wait(loading, 'll1-late');
      await tick();
      res.latePainted = texts().includes('OLD-HISTORY');
      const btn = reloadButton();
      res.offered = !!btn;
      if (btn) {
        const again = btn.onclick();
        for (let i = 0; i < 6 && !historyPending(); i++) await tick();
        res.reloadAsked = historyPending();
        if (res.reloadAsked) {
          releaseHistory(historyBody([row('assistant', 'OLD-HISTORY', '2024-05-01T00:00:00Z')]));
          await wait(again, 'll1-reload');
          await tick();
          res.reloaded = texts().includes('OLD-HISTORY');
        }
      }
      // An ordinary send, with the history already on screen, adds no such line.
      cues.length = 0; converseQueue = [{status: 200}];
      elInput.value = 'and again';
      await wait(send(), 'll1-plain');
      res.plainLine = reloadLineText();
      res.plainKept = texts().includes('OLD-HISTORY');
      return res;
    }
    out.ll1 = {send: await sentWhileLoading(false), threshold: await sentWhileLoading(true)};

    // L-L1b — the first "Loading…" is the profile load, not loadHistory. A send
    // while it is still out clears that line, drops the previous being's
    // conversation labels, and Reload re-resolves the Primary Conversation
    // (a named profile must not open as the default /api/history thread).
    turns.length = 0; cues.length = 0; pending.length = 0; posted.length = 0;
    elTranscript.innerHTML = '';
    inFlight = false; converseMode = 'delay'; converseQueue = [{status: 200}];
    selectedAgentId = 'Alpha'; elAgent.value = 'Alpha'; activeProfileLabel = null;
    uuidN = 0; pendingImages = []; heldTurns.clear();
    elCProfile.innerHTML = 'OLD-LABEL'; elCProfileCell.hidden = false;
    const profilesLoad = loadConversationProfiles();
    const ll1bStart = {
      html: elTranscript.innerHTML,
      menu: elCProfile.innerHTML,
      hidden: elCProfileCell.hidden,
      asked: pending.map(p => p.url),
    };
    elInput.value = 'good morning';
    await wait(send(), 'll1b-send');
    const ll1bSent = {
      posted: posted.length,
      loadingLeft: elTranscript.innerHTML.includes('Loading'),
      line: reloadLineText(),
      offered: !!reloadButton(),
      turns: texts(),
      menu: elCProfile.innerHTML,
    };
    release('being=Alpha', {ok: true, status: 200, json: async () => ({
      profiles: [{label: 'Study', key: 'study', role: ''}],
      primary_conversation: {mode: 'profile', profile_key: 'study', label: 'Study'},
    })});
    await wait(profilesLoad, 'll1b-stale');
    await tick();
    const ll1bStale = {
      texts: texts().slice(),
      entered: pending.some(p => String(p.url).includes('/api/profiles/enter')),
      menu: elCProfile.innerHTML,
    };
    const ll1bBtn = reloadButton();
    let ll1bReload = {clicked: false};
    if (ll1bBtn && ll1bBtn.onclick) {
      const again = ll1bBtn.onclick();
      await tick();
      const urls = pending.map(p => String(p.url));
      ll1bReload = {
        clicked: true,
        urls,
        history: urls.some(u => u.includes('/api/history')),
        profiles: urls.some(u => u.includes('/api/profiles?being=')),
      };
      if (ll1bReload.profiles) {
        release('being=Alpha', {ok: true, status: 200, json: async () => ({
          profiles: [{label: 'Study', key: 'study', role: ''}],
          primary_conversation: {mode: 'profile', profile_key: 'study', label: 'Study'},
        })});
        await tick();
        if (pending.some(p => String(p.url).includes('/api/profiles/enter'))) {
          release('/api/profiles/enter', {ok: true, status: 200, json: async () => ({
            history: [row('assistant', 'STUDY-WORD', '2024-02-01T00:00:00Z')]})});
        }
        await wait(again, 'll1b-reload');
        await tick();
        ll1bReload.study = texts().includes('STUDY-WORD');
        ll1bReload.label = activeProfileLabel;
      }
    }
    out.ll1b = {start: ll1bStart, sent: ll1bSent, stale: ll1bStale, reload: ll1bReload};

    // F5 — which placeholder this is comes from an attribute, not the words.
    // The text says "Loading history" on purpose: sniffing that string would
    // open the default thread.
    turns.length = 0; cues.length = 0; pending.length = 0; posted.length = 0;
    elTranscript.innerHTML = '<div class="status-line muted history-loading" data-from="profiles">Loading history…</div>';
    selectedAgentId = 'Alpha'; elAgent.value = 'Alpha'; activeProfileLabel = null;
    inFlight = false;
    retireLoadingLine('Alpha', null);
    const f5btn = reloadButton();
    const f5 = {offered: !!f5btn, line: reloadLineText()};
    if (f5btn && f5btn.onclick) {
      const again = f5btn.onclick();
      await tick();
      const urls = pending.map(p => String(p.url));
      f5.urls = urls;
      f5.profiles = urls.some(u => u.includes('/api/profiles?being='));
      f5.history = urls.some(u => u.includes('/api/history'));
      if (f5.profiles) {
        release('being=Alpha', {reject: new Error('stop')});
        await wait(Promise.resolve(again), 'f5').catch(() => {});
      }
    }
    out.f5 = f5;

    // TS-1 — a later page that repeats an id already on screen does not draw it twice.
    turns.length = 0; cues.length = 0; pending.length = 0;
    elTranscript.innerHTML = ''; elTranscript.children = [];
    selectedAgentId = 'Alpha'; activeProfileLabel = null; noMoreHistory = false;
    renderHistoryArray([{id: 'tie-new', role: 'assistant', content: 'TIED-NEW',
                         created_at: '2024-01-01T00:00:00Z'}], 'Alpha');
    const earlierTie = loadEarlier();
    await tick();
    release('before=', historyBody([
      {id: 'tie-old', role: 'user', content: 'TIED-OLD', created_at: '2024-01-01T00:00:00Z'},
      {id: 'tie-new', role: 'assistant', content: 'TIED-NEW', created_at: '2024-01-01T00:00:00Z'},
    ]));
    await wait(earlierTie, 'ts1');
    await tick();
    out.ts1 = {texts: texts().slice()};

    // F1 — 250 rows share one timestamp, with older rows beneath them.
    // A full page of already-drawn ids must fetch once more at the server
    // cap, and that page must draw the older rows. If the cap also draws
    // nothing new, the next request moves past that timestamp.
    function beforeOf(url) {
      const q = String(url).split('before=')[1] || '';
      return decodeURIComponent(q.split('&')[0] || '');
    }
    async function tiedBlock(profile) {
      const T = '2024-06-01T12:00:00Z';
      try {
        turns.length = 0; cues.length = 0; pending.length = 0;
        elTranscript.innerHTML = '';
        selectedAgentId = 'Alpha'; activeProfileLabel = profile ? 'Study' : null;
        noMoreHistory = false; loadEarlierBusy = false;
        elLoadEarlier.disabled = false; elLoadEarlier.textContent = 'Load earlier';
        const first = [];
        for (let i = 50; i < 250; i++) {
          first.push({id: 'tie-' + i, role: 'assistant', content: 'TIE-' + i, created_at: T});
        }
        renderHistoryArray(first, 'Alpha');
        const earlier = loadEarlier();
        await tick();
        const urls = [];
        urls.push(pending.map(p => String(p.url)));
        const same = first.map(r => ({id: r.id, role: r.role, content: r.content, created_at: r.created_at}));
        const wrap = (rows) => profile
          ? {ok: true, status: 200, json: async () => ({history: rows})}
          : historyBody(rows);
        release('before=', wrap(same));
        await tick();
        urls.push(pending.map(p => String(p.url)));
        const wide = [];
        for (let i = 0; i < 5; i++) {
          wide.push({id: 'old-' + i, role: 'user', content: 'OLDER-' + i,
                     created_at: '2024-01-0' + (i + 1) + 'T00:00:00Z'});
        }
        for (let i = 0; i < 250; i++) {
          wide.push({id: 'tie-' + i, role: 'assistant', content: 'TIE-' + i, created_at: T});
        }
        release('before=', wrap(wide));
        await wait(earlier, 'tie250');
        await tick();
        const flat = urls.flat();
        return {
          ok: true, profile: !!profile, urls: flat,
          limits: flat.map(u => (u.match(/limit=\d+/) || [''])[0]),
          older: texts().includes('OLDER-0'),
          undrawnTie: texts().includes('TIE-0'),
          tieOnce: texts().filter(t => t === 'TIE-200').length,
          noMore: noMoreHistory, busy: loadEarlierBusy,
          cue: cues.map(c => c.text),
        };
      } catch (e) {
        return {ok: false, profile: !!profile, error: String(e && e.message || e)};
      }
    }
    async function movePast(profile) {
      const T = '2024-06-01T12:00:00Z';
      try {
        turns.length = 0; cues.length = 0; pending.length = 0;
        elTranscript.innerHTML = '';
        selectedAgentId = 'Alpha'; activeProfileLabel = profile ? 'Study' : null;
        noMoreHistory = false; loadEarlierBusy = false;
        const first = [];
        for (let i = 0; i < HISTORY_PAGE_SIZE; i++) {
          first.push({id: 'cap-' + i, role: 'assistant', content: 'CAP-' + i, created_at: T});
        }
        renderHistoryArray(first, 'Alpha');
        const earlier = loadEarlier();
        await tick();
        const urls = [];
        const wrap = (rows) => profile
          ? {ok: true, status: 200, json: async () => ({history: rows})}
          : historyBody(rows);
        const same = first.map(r => ({id: r.id, role: r.role, content: r.content, created_at: r.created_at}));
        urls.push((pending[0] && String(pending[0].url)) || '');
        release('before=', wrap(same));
        await tick();
        urls.push((pending[0] && String(pending[0].url)) || '');
        release('before=', wrap(same));
        await tick();
        urls.push((pending[0] && String(pending[0].url)) || '');
        const stepped = beforeOf(urls[2]);
        if (stepped && stepped !== T) {
          release('before=', wrap([
            {id: 'beneath', role: 'user', content: 'BENEATH', created_at: '2020-01-01T00:00:00Z'},
          ]));
        }
        await wait(earlier, 'movepast');
        await tick();
        return {
          ok: true, profile: !!profile, urls,
          befores: urls.map(beforeOf),
          beneath: texts().includes('BENEATH'),
          capOnce: texts().filter(t => t === 'CAP-0').length,
          noMore: noMoreHistory, busy: loadEarlierBusy,
          cue: cues.map(c => c.text),
        };
      } catch (e) {
        return {ok: false, profile: !!profile, error: String(e && e.message || e),
                cue: cues.map(c => c.text)};
      }
    }
    out.tie250 = {main: await tiedBlock(false), profile: await tiedBlock(true)};
    out.movePast = {main: await movePast(false), profile: await movePast(true)};

    // M1 — L-M1: the reply stream breaks on its own, with no "Stop waiting",
    // before the turn's result. The id is kept (the same words again are the
    // same turn), the cue says the message reached the being, Reload is there.
    async function brokenStream(useThreshold) {
      turns.length = 0; cues.length = 0; pending.length = 0; posted.length = 0;
      elTranscript.innerHTML = '';
      statusCalls = 0; sleepCount = 0; statusHang = null; heldTurns.clear();
      liveReply = null; inFlight = false; converseMode = 'delay';
      selectedAgentId = 'Alpha'; elAgent.value = 'Alpha'; activeProfileLabel = null;
      uuidN = 0; pendingImages = [];
      const go = async () => {
        if (useThreshold) {
          await wait(sendThreshold('DOORBELL-PROMPT', 'Hearth Threshold — Doorbell', {skipGap: true}), 'm1-send');
        } else {
          elInput.value = 'are you there';
          await wait(send(), 'm1-send');
        }
      };
      converseQueue = [{status: 200}];
      sseGate = Promise.reject(new TypeError('network error'));
      sseGate.catch(() => {});
      await go();
      sseGate = null;
      const res = {offered: !!reloadButton(), line: reloadLineText(), inFlight,
                   cue: cues.map(c => c.text),
                   held: heldTurns.has('Alpha'),
                   rawError: cues.some(c => /network error|stream error/.test(c.text))};
      // The same words again: the server still owns that turn and says so.
      cues.length = 0;
      converseQueue = [{status: 409, body: {error: 'turn_in_progress'}}];
      await go();
      res.posted = posted.slice();
      res.secondCue = cues.map(c => c.text);
      return res;
    }
    out.m1 = {send: await brokenStream(false), threshold: await brokenStream(true)};

    // M1c — after a broken stream, Reload once the turn is over shows the
    // reply and lets go of the id: the same words later are a NEW message.
    async function brokenThenReload(state) {
      turns.length = 0; cues.length = 0; pending.length = 0; posted.length = 0;
      elTranscript.innerHTML = '';
      statusCalls = 0; sleepCount = 0; statusHang = null; heldTurns.clear();
      liveReply = null; inFlight = false; converseMode = 'delay';
      selectedAgentId = 'Alpha'; elAgent.value = 'Alpha'; activeProfileLabel = null;
      uuidN = 0; pendingImages = [];
      converseQueue = [{status: 200}];
      sseGate = Promise.reject(new TypeError('network error'));
      sseGate.catch(() => {});
      elInput.value = 'ok';
      await wait(send(), 'm1c-send');
      sseGate = null;
      const btn = reloadButton();
      const res = {offered: !!btn, heldBefore: heldTurns.has('Alpha')};
      if (!btn) return res;
      statusPlan = [1, 2, 3].map(() => ({status: 200, body: {state}}));
      const loading = btn.onclick();
      for (let i = 0; i < 6 && !historyPending(); i++) await tick();
      if (historyPending()) {
        releaseHistory(historyBody([row('assistant', 'THE-REPLY', '2024-05-01T00:00:00Z')]));
      }
      await wait(Promise.resolve(loading), 'm1c-reload');
      await tick();
      res.heldAfter = heldTurns.has('Alpha');
      converseQueue = [{status: 200}];
      elInput.value = 'ok';
      await wait(send(), 'm1c-again');
      res.posted = posted.slice();
      return res;
    }
    out.m1c = {over: await brokenThenReload('completed'),
               running: await brokenThenReload('in_progress')};

    // M1b — the page's own stream reader: a read that fails AFTER the turn's
    // result is quiet; before it, it is an error; "Stop waiting" stays one.
    async function readerCase(frames, failWith) {
      cues.length = 0;
      const enc = new TextEncoder();
      const queue = frames.map(f => enc.encode('data: ' + JSON.stringify(f) + '\n\n'));
      const resp = {body: {getReader() {
        return {async read() {
          if (queue.length) return {value: queue.shift(), done: false};
          if (failWith) throw failWith;
          return {value: undefined, done: true};
        }};
      }}};
      const reply = mk('div');
      try {
        await wait(realConsumeSSE(resp, reply), 'm1b');
        return {threw: false, text: reply.textContent, cue: cues.map(c => c.text)};
      } catch (e) {
        return {threw: true, name: e && e.name, text: reply.textContent};
      }
    }
    const done = {event_type: 'turn_result', status: 'completed', persisted: true,
                  canonical_final_text: 'FINAL-REPLY'};
    const delta = {event_type: 'assistant_message', delta: 'PARTIAL'};
    const abortErr = Object.assign(new Error('aborted'), {name: 'AbortError'});
    out.m1b = {
      afterResult: await readerCase([delta, done], new TypeError('network error')),
      beforeResult: await readerCase([delta], new TypeError('network error')),
      endedEarly: await readerCase([delta], null),
      clean: await readerCase([delta, done], null),
      stopAfterResult: await readerCase([delta, done], abortErr),
    };
  } catch (e) {
    out.error = String(e && e.stack || e);
  }
  console.log(JSON.stringify(out));
  process.exit(0);
})();
"""


def _with_page_window(harness: str, page: str) -> str:
    """The status loop must wait the gaps the page declares, not a copy."""
    gaps = re.search(r"const TURN_STATUS_GAPS_MS = (\[[0-9, ]+\]);", page)
    tries = re.search(r"const TURN_STATUS_TRIES = (\d+);", page)
    if gaps:
        harness = re.sub(
            r"const TURN_STATUS_GAPS_MS = \[[0-9, ]+\];",
            "const TURN_STATUS_GAPS_MS = " + gaps.group(1) + ";",
            harness, count=1)
    if tries:
        harness = re.sub(
            r"const TURN_STATUS_TRIES = \d+;",
            "const TURN_STATUS_TRIES = " + tries.group(1) + ";",
            harness, count=1)
    return harness


def _run(parts: list[str], handler: str, page: str = "") -> dict:
    node = shutil.which("node")
    if not node:
        return {"_missing_node": True}
    work = Path(tempfile.mkdtemp(prefix="hearth-lounge-hist-"))
    try:
        script = work / "lounge_hist.js"
        harness = _with_page_window(
            _HARNESS.replace("/* PAGE_CHANGE_HANDLER */", handler), page)
        script.write_text("\n".join(parts) + "\n" + harness, encoding="utf-8")
        proc = subprocess.run([node, str(script)], capture_output=True, text=True,
                              timeout=30)
        if proc.returncode != 0 or not proc.stdout.strip():
            return {"_error": f"rc={proc.returncode} stderr={proc.stderr[-400:]!r} stdout={proc.stdout[-200:]!r}"}
        line = proc.stdout.strip().splitlines()[-1]
        return json.loads(line)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main() -> int:
    page_path = PAGE
    if len(sys.argv) >= 3 and sys.argv[1] == "--page":
        page_path = Path(sys.argv[2])
    print("Probe — Lounge history identity and a lost send (R02, Sol 3 and 4)")
    page = page_path.read_text(encoding="utf-8")
    blocks = {m: _block(page, m) for m in _MARKERS}
    required = (
        "function speakerForRole(",
        "async function loadHistory(",
        "async function loadEarlier(",
        "async function enterProfile(",
        "async function runCompaction(",
        "async function send(",
        "async function sendThreshold(",
        "elAgent.addEventListener('change', () => {",
    )
    missing = [m for m in required if not blocks[m]]
    check("page functions extract", not missing, f"missing={missing}")
    if missing:
        print(f"FAIL — {_fails} check(s) failed")
        return 1

    # The cue for a refused send: the server's own sentence for an interrupted
    # turn and for a local model that is not running; the busy line otherwise.
    cue_fn = _block(page, "async function converseBusyCue(") or ""
    cue_out = {}
    if cue_fn and shutil.which("node"):
        proc = subprocess.run(["node", "-e", cue_fn + """
const mk = (b) => ({ clone() { return { json: async () => { if (b === null) throw Error('x'); return b; } }; } });
(async () => {
  console.log(JSON.stringify({
    unresolved: await converseBusyCue(mk({ error: 'turn_unresolved', message: 'RECOVERING' })),
    model: await converseBusyCue(mk({ error: 'model_not_running', message: 'MODEL NOT RUNNING' })),
    modelNoWords: await converseBusyCue(mk({ error: 'model_not_running' })),
    loading: await converseBusyCue(mk({ error: 'model_loading', message: 'MODEL LOADING' })),
    busy: await converseBusyCue(mk({ error: 'agent_busy', message: 'server busy words' })),
    notJson: await converseBusyCue(mk(null)),
  }));
})();
"""], capture_output=True, text=True, timeout=15)
        try:
            cue_out = json.loads(proc.stdout or "{}")
        except ValueError:
            cue_out = {"error": proc.stderr[:200]}
    check("a refused send shows the server's sentence for an interrupted turn and "
          "for a model that is not running, and the busy line for everything else",
          cue_out == {"unresolved": "RECOVERING", "model": "MODEL NOT RUNNING",
                      "modelNoWords": "Agent is busy — please wait",
                      "loading": "MODEL LOADING",
                      "busy": "Agent is busy — please wait",
                      "notJson": "Agent is busy — please wait"}, json.dumps(cue_out))

    load_hist = blocks["async function loadHistory("] or ""
    earlier = blocks["async function loadEarlier("] or ""
    compact = blocks["async function runCompaction("] or ""
    send = blocks["async function send("] or ""
    threshold = blocks["async function sendThreshold("] or ""
    handler = blocks["elAgent.addEventListener('change', () => {"] or ""
    check("history load guards being, profile and generation before painting",
          "historyStillCurrent" in load_hist and "historyStillCurrent" in earlier,
          "loadHistory/loadEarlier lack historyStillCurrent")
    check("Retry closures check before they reload",
          load_hist.count("historyStillCurrent") >= 2,
          "loadHistory retry path")
    check("a being switch bumps the transcript generation",
          "bumpHistoryGen" in handler, handler[-240:])
    check("compaction completion checks before it reloads history",
          "historyStillCurrent" in compact and compact.find("historyStillCurrent")
          < compact.find("loadHistory("),
          "runCompaction")
    check("a lost send asks turn-status and bounds the tries",
          "/api/turn-status" in page and "TURN_STATUS_TRIES" in page
          and "settleLostPost" in send and "settleLostPost" in threshold,
          "send/sendThreshold")
    check("the could-not-tell sentence is the page's own words",
          COULD_NOT_TELL in page)
    check("a conflict says the message already reached the being",
          "That message already reached the being — check the history." in page)
    check("an uncertain turn does not say nothing new was sent",
          "could not see its reply finish" in page
          and "Nothing new was sent" not in page)

    handler = blocks["elAgent.addEventListener('change', () => {"] or ""
    parts = [blocks[m] for m in _MARKERS
             if blocks[m] and m != "elAgent.addEventListener('change', () => {"]
    # The harness stubs consumeSSE so a case can hold a stream open; the page's
    # own reader runs beside it under another name (L-M1).
    real_sse = _block(page, "async function consumeSSE(")
    check("the page's stream reader is found", bool(real_sse))
    parts.append((real_sse or "").replace(
        "async function consumeSSE(", "async function realConsumeSSE(", 1))
    data = _run(parts, handler, page)
    if data.get("_missing_node"):
        check("behavioural cases ran", False, "no node on PATH")
        print(f"FAIL — {_fails} check(s) failed")
        return 1
    if data.get("_error") or data.get("error"):
        check("page functions run under the harness", False,
              data.get("_error") or data.get("error"))
        print(f"FAIL — {_fails} check(s) failed")
        return 1

    h = data["h1"]
    check("H1 a late history load does not put the first being's words under the second",
          h["texts"] == ["BETA-WORD"] and h["speakers"] == ["Beta"],
          json.dumps(h))
    h = data["h2"]
    check("H2 a late Load earlier does not prepend onto the new being or move its paging date",
          "ALPHA-OLD" not in h["texts"] and h["oldest"] == h["keptDate"]
          and h["busy"] is False,
          json.dumps(h))
    check("H2 a discarded Load earlier does not leave the new being's button stuck",
          h.get("afterSwitch", {}).get("disabled") is False
          and h.get("afterSwitch", {}).get("label") == "Load earlier"
          and h.get("buttonDisabled") is False
          and h.get("buttonLabel") == "Load earlier",
          json.dumps(h))
    h = data["h3"]
    check("H3 an empty earlier page for the old being does not finish the new being's history",
          h["noMore"] is False and h["busy"] is False and "ALPHA-OLD" not in h["texts"],
          json.dumps(h))
    h = data["h4"]
    check("H4 a discarded earlier error does not cue the new being or stick the button",
          h["busy"] is False and not any("earlier" in c for c in h["cues"])
          and h.get("buttonDisabled") is False
          and h.get("buttonLabel") == "Load earlier",
          json.dumps(h))
    h = data["h5"]
    check("H5 Retry after a switch does not reload the old being",
          h["hadButton"] is True and "ALPHA-RETRY" not in h["texts"]
          and not any("/api/history" in u for u in h["pending"]),
          json.dumps(h))
    h = data["h6"]
    check("H6 entering a conversation drops the previous thread's late history",
          "ALPHA-MAIN" not in h["mid"] and h["final"] == ["STUDY-WORD"],
          json.dumps(h))
    h = data["h8"]
    check("H8 entering a conversation does not leave Load earlier disabled or labelled Loading",
          h["mid"]["disabled"] is False and h["mid"]["label"] == "Load earlier"
          and h["disabled"] is False and h["label"] == "Load earlier"
          and h["busy"] is False and h["speakers"][:1] == ["Alpha"],
          json.dumps(h))
    h = data["h9"]
    check("H9 a stale profiles failure does not clear the conversation now on screen",
          h["label"] == "Study" and h["hidden"] is False
          and h["texts"] == ["STUDY-WORD"]
          and "Could not resolve" not in (h["html"] or ""),
          json.dumps(h))
    h = data["h10"]
    check("H10 a rejected conversation body does not replace the transcript now on screen",
          h["mid"] == ["BETA-WORD"] and h["texts"] == ["BETA-WORD"]
          and "Could not load this conversation" not in (h["html"] or ""),
          json.dumps(h))

    h = data["h11"]
    check("H11 compaction finishing after a conversation switch still shows its result",
          "Compaction complete" in (h["status"] or "")
          and h["texts"] == ["STUDY-WORD"]
          and h["refreshes"] >= 1
          and not any("/api/history" in u or "/api/profiles/history" in u for u in h["pending"]),
          json.dumps(h))
    h = data["h7"]
    check("H7 compaction finishing after a switch does not reload the old transcript",
          "ALPHA-COMPACT" not in h["texts"]
          and not any("/api/history" in u for u in h["pending"])
          and "Compaction complete" not in (h["status"] or ""),
          json.dumps(h))

    h = data["h12"]
    check("H12a Compact now refused for an unfinished change points at the Lounge "
          "notice (there is one), not at a current turn",
          "notice in this Lounge" in h["hold"] and "current turn" not in h["hold"],
          json.dumps(h))
    check("H12b Compact now refused for an interrupted TURN shows the server's own "
          "sentence (first line) and never points at a notice that is not there",
          h["turn"] == h["turnDetail"] and "notice" not in h["turn"], json.dumps(h))
    check("H12c Compact now refused because the being is mid-turn keeps the busy line",
          h["busy"] == "Being is busy — try again after the current turn", json.dumps(h))
    s = data["s1"]
    check("S1 a lost send whose turn completed does not post a new id",
          s["posted"] == ["tid-1"] and s["input"] == ""
          and any("reach" in c and "history" in c for c in s["cue"])
          and s["statusCalls"] <= 3,
          json.dumps(s))
    mem = {k: data[k].get("mem") for k in ("s1", "s2", "s3", "s4", "s5", "s6")}
    check("S1m a lost send (or Doorbell) recovered as completed refreshes a clean "
          "memory panel beside the history reload (integration review, Grok LOW)",
          mem["s1"] == 1 and mem["s6"] == 1, json.dumps(mem))
    check("S1n a turn that is unknown to the server, could not be told, still running "
          "or uncertain never refreshes the memory panel (it may still be writing)",
          [mem[k] for k in ("s2", "s3", "s4", "s5")] == [0, 0, 0, 0], json.dumps(mem))
    s = data["s2"]
    check("S2 a turn the server does not know restores the text and reuses the id",
          s["posted"] == ["tid-1", "tid-1"] and s["input"] == "hello there"
          and s["you"] == [] and s["statusCalls"] <= 6,
          json.dumps(s))
    s = data["s3"]
    check("S3 a failed status check claims neither way, keeps the text, and reuses the id",
          s["posted"] == ["tid-1", "tid-1"] and s["input"] == "hello there"
          and s["you"] == []
          and COULD_NOT_TELL in s["cue"]
          and not any("reach" in c for c in s["cue"])
          and s["statusCalls"] <= 6,
          json.dumps(s))
    s = data["s4"]
    check("S4 a turn still running keeps the message and does not mint a new id",
          s["posted"] == ["tid-1"] and s["you"] == ["hello there"]
          and any("Stopped waiting" in c and "history" in c for c in s["cue"])
          and s["statusCalls"] <= 3,
          json.dumps(s))
    s = data["s4b"]
    check("S4b the same words after a running lost turn are not swallowed",
          s["posted"] == ["tid-1", "tid-2"], json.dumps(s))
    s = data["s5"]
    check("S5 an uncertain turn says the message reached the being and does not reuse the id",
          s["posted"] == ["tid-1", "tid-2"] and s["you"] == ["hello there"]
          and any("reached the being" in c and "reply finish" in c for c in s["cue"])
          and not any("Nothing new was sent" in c for c in s["cue"]),
          json.dumps(s))
    s = data["s6"]
    check("S6 a finished doorbell does not swallow the next press of the same words",
          s["posted"] == ["tid-1", "tid-2"]
          and any("reach" in c and "history" in c for c in s["cue"]),
          json.dumps(s))
    s = data["s7"]
    check("S7 changed text after a missing turn mints a new id",
          s["posted"] == ["tid-1", "tid-2"], json.dumps(s))
    s = data["s8"]
    check("S8 a lost picture send resends the same picture with the same id",
          s["posted"] == ["tid-1", "tid-1"]
          and s["bodies"][1]["images"] == ["synthetic.png"],
          json.dumps(s))
    s = data["s8b"]
    check("S8b a composer send does not reuse a doorbell id",
          s["posted"] == ["tid-1", "tid-2"]
          and s["bodies"][0]["skip"] is True
          and s["bodies"][1]["skip"] is False,
          json.dumps(s))
    s = data["s10"]
    check("S10 a later missing record overrides an earlier running claim",
          s["posted"] == ["tid-1", "tid-1"] and s["input"] == "hello there"
          and not any("still finishing" in c for c in s["cue"]),
          json.dumps(s))
    s = data["s11"]
    check("S11 a later failed record is not treated as still running",
          s["input"] == "hello there" and s["posted"] == ["tid-1", "tid-1"]
          and FAILED_TYPED in s["cue"]
          and not any("did not reach" in c for c in s["cue"])
          and not any("still finishing" in c for c in s["cue"]),
          json.dumps(s))
    s = data["s13"]
    check("S13 Stop waiting frees the page when a status fetch never settles",
          s["result"] == "settled" and s["inFlight"] is False and s["disabled"] is False
          and s["input"] == "hello there"
          and any("could not tell" in c for c in s["cue"]),
          json.dumps(s))
    s = data["s14"]
    check("S14 Stop waiting frees the page when a status body never finishes",
          s["result"] == "settled" and s["inFlight"] is False and s["disabled"] is False,
          json.dumps(s))
    s = data["s16"]
    check("S16 a turn still running after the poll can reload its answer",
          s["had"] is True and s["texts"] == ["LATER-WORD"],
          json.dumps(s))
    s = data["s17"]
    check("S17 Reload after a switch does not load the old being",
          s["had"] is True and not any("/api/history" in u for u in s["added"]),
          json.dumps(s))
    s = data["s15"]
    check("S15 a hung status fetch settles on its own deadline",
          s["result"] == "settled" and s["inFlight"] is False and s["disabled"] is False
          and s["statusCalls"] <= 4,
          json.dumps(s))
    s = data["s12"]
    check("S12 a failed turn is not shown as busy",
          s["input"] == "hello there"
          and FAILED_TYPED in s["cue"]
          and not any("did not reach" in c for c in s["cue"])
          and not any("busy" in c for c in s["cue"]),
          json.dumps(s))
    for label in ("send", "threshold"):
        r = data["ll3"][label]
        last = {k: (v["cue"][-1] if v["cue"] else "") for k, v in r.items()}
        check("L-L3 a refused send that is not a 409 shows the server's own sentence, "
              "first line only (" + label + ")",
              last["detail"] == "The house is still starting."
              and last["message"] == "That message is too large.",
              json.dumps(last)[:400])
        check("L-L3 a refusal with no plain sentence falls back to the status line, and a "
              "long one is bounded (" + label + ")",
              last["list"] == "request failed: 422 Unprocessable"
              and "RAW-VALIDATION" not in last["list"]
              and last["unreadable"] == "request failed: 502 Bad Gateway"
              and len(last["long"]) == 300,
              json.dumps({k: v[:60] for k, v in last.items()}))
        check("L-L3 the refused send still frees the page and takes its turn back (" + label + ")",
              all(v["inFlight"] is False and v["turns"] == 0 for v in r.values())
              and (label == "threshold" or all(v["input"] == "hello there" for v in r.values())),
              json.dumps({k: [v["inFlight"], v["turns"], v["input"]] for k, v in r.items()}))
    r = data["ll2"]
    check("L-L2 pictures staged for a refused send go back into the tray with the words",
          r["busy"]["tray"] == ["one.png", "two.png"]
          and r["busy"]["sent"] == ["one.png", "two.png"]
          and r["busy"]["input"] == "look at these"
          and r["notReady"]["tray"] == ["one.png", "two.png"],
          json.dumps(r))
    check("L-L2 putting pictures back never lists one twice and never passes the cap",
          r["meanwhile"]["tray"] == ["one.png", "two.png", "three.png", "four.png"],
          json.dumps(r["meanwhile"]))
    check("L-L2 pictures are not put into another being's tray",
          r["switched"]["tray"] == [], json.dumps(r["switched"]))
    r = data["ll4"]
    check("L-L4 a turn recorded as failed says the way out: change a word (typed), "
          "reload the page (a Doorbell press); an ordinary could-not-tell says neither",
          r["typed"]["cue"][-1] == FAILED_TYPED
          and r["pressed"]["cue"][-1] == FAILED_PRESSED
          and r["plain"]["cue"][-1] == COULD_NOT_TELL,
          json.dumps({k: v["cue"] for k, v in r.items()}))
    check("the page does not claim a failed turn never arrived",
          "That message did not reach the being." not in page)
    gaps_m = re.search(r"const TURN_STATUS_GAPS_MS = (\[[0-9, ]+\]);", page)
    tries_m = re.search(r"const TURN_STATUS_TRIES = (\d+);", page)
    declared = json.loads(gaps_m.group(1)) if gaps_m else []
    tries_n = int(tries_m.group(1)) if tries_m else 0
    s = data.get("l3") or {}
    check("L3 every declared status gap is waited, and none is left unused",
          s.get("slept") == declared and len(declared) == tries_n - 1
          and s.get("calls") == tries_n,
          json.dumps({"declared": declared, "tries": tries_n, "ran": s}))
    s = data.get("f3") or {}
    check("F3 Reload during a live reply does not detach it",
          s.get("had") is True and (s.get("before") or {}).get("inFlight") is True
          and (s.get("before") or {}).get("attached") is True
          and s.get("attached") is True and s.get("replyText") == "NEW-REPLY"
          and "NEW-REPLY" in (s.get("visible") or [])
          and s.get("addedHistory") is False,
          json.dumps(s))
    s = data.get("f3b") or {}
    check("F3 a Reload already in flight does not paint over a newer live reply",
          s.get("had") is True and s.get("inFlight") is True
          and s.get("attached") is True and s.get("replyText") == "NEW-REPLY"
          and "NEW-REPLY" in (s.get("visible") or [])
          and "OLD-REPLY" not in (s.get("visible") or []),
          json.dumps(s))
    kept = ["new question", "NEW-ANSWER"]

    # L-L1: the Reload had already cleared the screen to "Loading history…"
    # when the newer message went out, so the send replaced that line with the
    # honest one (and its own Reload). The newer turn is what must survive.
    def _kept(seen):
        return isinstance(seen, list) and seen[-2:] == kept and len(seen) == 3

    s = data.get("f3c") or {}
    check("F3 a delayed Reload does not replace a newer finished turn",
          s.get("had") is True and s.get("startedHistory") is True
          and s.get("released") is True and s.get("settled") == "settled"
          and s.get("inFlight") is False
          and _kept(s.get("before")) and _kept(s.get("after")) and s.get("after") == s.get("before") and (s.get("before") or [""])[0].startswith("The earlier messages had not finished loading")
          and s.get("attached") is True
          and "OLD-ANSWER" not in (s.get("after") or []),
          json.dumps(s))
    s = data.get("f3d") or {}
    check("F3 a delayed history body does not replace a newer finished turn",
          s.get("had") is True and s.get("headersOut") is True
          and s.get("bodyHeld") is True and s.get("settled") == "settled"
          and s.get("inFlight") is False
          and _kept(s.get("before")) and _kept(s.get("after")) and s.get("after") == s.get("before") and (s.get("before") or [""])[0].startswith("The earlier messages had not finished loading")
          and s.get("attached") is True
          and "OLD-BODY" not in (s.get("after") or [])
          and s.get("errorPanel") is False,
          json.dumps(s))
    s = data.get("f3e") or {}
    check("F3 a delayed history error does not replace a newer finished turn",
          s.get("had") is True and s.get("released") is True
          and s.get("settled") == "settled" and s.get("inFlight") is False
          and _kept(s.get("before")) and _kept(s.get("after")) and s.get("after") == s.get("before") and (s.get("before") or [""])[0].startswith("The earlier messages had not finished loading")
          and s.get("attached") is True and s.get("errorPanel") is False,
          json.dumps(s))
    send_body = blocks.get("async function send(") or ""
    threshold_body = blocks.get("async function sendThreshold(") or ""
    check("a turn start moves the history generation",
          "bumpHistoryGen()" in send_body and "bumpHistoryGen()" in threshold_body,
          "send/sendThreshold")
    reload_fn = blocks.get("function offerHistoryReload(") or ""
    hist_fn = blocks.get("async function loadHistory(") or ""
    busy_at = page.find("function setBusy(")
    busy_fn = page[busy_at:busy_at + 900] if busy_at >= 0 else ""
    check("F3 Reload is refused while a turn is live, and a late paint is too",
          "inFlight" in reload_fn and "inFlight" in hist_fn
          and "history-reload" in busy_fn,
          "Reload can still start or paint during a live send")
    s = data.get("f2") or {}
    check("F2 a failed turn keeps its id and does not say it never arrived",
          s.get("posted") == ["tid-1", "tid-1"]
          and (s.get("mid") or {}).get("held") == "tid-1"
          and (s.get("mid") or {}).get("input") == "hello"
          and (s.get("mid") or {}).get("you") == []
          and FAILED_TYPED in ((s.get("mid") or {}).get("cue") or [])
          and not any("did not reach" in c for c in ((s.get("mid") or {}).get("cue") or [])),
          json.dumps(s))
    s = data.get("f2b") or {}
    check("F2 a turn_failed reply keeps the id instead of inviting a new one",
          s.get("posted") == ["tid-1", "tid-1", "tid-1"]
          and (s.get("mid") or {}).get("held") == "tid-1"
          and COULD_NOT_TELL in ((s.get("mid") or {}).get("cue") or [])
          and not any("did not reach" in c for c in ((s.get("mid") or {}).get("cue") or [])),
          json.dumps(s))
    s = data.get("f1") or {}
    check("F1 an unreadable 409 keeps the turn id through a third send",
          s.get("posted") == ["tid-1", "tid-1", "tid-1"]
          and (s.get("mid") or {}).get("held") == "tid-1"
          and (s.get("mid") or {}).get("input") == "hello"
          and COULD_NOT_TELL in ((s.get("mid") or {}).get("cue") or [])
          and not any("busy" in c for c in ((s.get("mid") or {}).get("cue") or [])),
          json.dumps(s))
    s = data.get("f1a") or {}
    check("F1 stopping a retry before its headers keeps the turn id",
          s.get("result") == "settled" and s.get("posted") == ["tid-1", "tid-1", "tid-1"]
          and (s.get("mid") or {}).get("held") == "tid-1"
          and (s.get("mid") or {}).get("inFlight") is False
          and COULD_NOT_TELL in ((s.get("mid") or {}).get("cue") or [])
          and not any("still finishing" in c for c in ((s.get("mid") or {}).get("cue") or []))
          and s.get("statusBefore") == (s.get("mid") or {}).get("statusCalls"),
          json.dumps(s))
    s = data.get("f1b") or {}
    check("F1 an unreadable 409 on a doorbell keeps the turn id",
          s.get("posted") == ["tid-1", "tid-1", "tid-1"]
          and not any("busy" in c for c in (s.get("cue") or [])),
          json.dumps(s))
    send_fn = blocks["async function send("] or ""
    threshold_fn = blocks["async function sendThreshold("] or ""
    reader = blocks.get("function readConverseError(") or ""
    check("F1 a 409 body read gives up on its own",
          "readConverseError" in send_fn and "readConverseError" in threshold_fn
          and "TURN_STATUS_TIMEOUT_MS" in reader,
          "send/sendThreshold still await the 409 body with no deadline")
    s = data.get("l4") or {}
    check("L4 could not tell offers Reload, and the composer text survives it",
          s.get("had") is True and s.get("input") == "hello there"
          and s.get("after") == "hello there" and s.get("texts") == ["LATER-WORD"]
          and COULD_NOT_TELL in s.get("cue", []),
          json.dumps(s))
    unknown_line = "If that message arrived, the reply will be in the history."
    check("the unknown-delivery line does not promise a reply that may not exist",
          s.get("line") == unknown_line
          and unknown_line in page
          and "The reply will be in the history — press Reload" not in page
          and s.get("had") is True,
          json.dumps({"line": s.get("line")}))
    n1 = data.get("n1") or {}
    for key, label in (
        ("primarySend", "Primary Send"),
        ("primaryThreshold", "Primary Doorbell"),
        ("profileSend", "profile Send"),
        ("profileThreshold", "profile Doorbell"),
    ):
        s = n1.get(key) or {}
        check(
            "N1 a Send during Load earlier restores paging (" + label + ")",
            s.get("released") is True and s.get("disabled") is False
            and s.get("label") == "Load earlier" and s.get("busy") is False
            and s.get("inFlight") is False and s.get("painted") is False
            and s.get("oldest") == "2024-03-01T00:00:00Z"
            and s.get("noMore") is False,
            json.dumps(s))
    n2 = data.get("n2") or {}
    for key, label in (
        ("primarySend", "Primary Send"),
        ("primaryThreshold", "Primary Doorbell"),
        ("profileSend", "profile Send"),
        ("profileThreshold", "profile Doorbell"),
    ):
        s = n2.get(key) or {}
        check(
            "N2 a refused Send does not disable Reload (" + label + ")",
            s.get("present") is True and s.get("still") is True
            and s.get("inFlight") is False and s.get("requested") is True,
            json.dumps(s))
    for key, label in (("send", "Send"), ("threshold", "Doorbell")):
        w = (data.get("w1") or {}).get(key) or {}
        check("W1 Stop waiting on a turn that reached the being offers a Reload (" + label + ")",
              w.get("offered") is True and "Reload shows the reply" in w.get("line", "")
              and w.get("inFlight") is False and STILL_FINISHING in w.get("stopCue", []),
              json.dumps(w))
        e = w.get("early") or {}
        check("W1 Reload while the turn is still running keeps the line and says so (" + label + ")",
              e.get("still") is True and e.get("historyAsked") is False
              and e.get("disabled") is False and 1 <= e.get("statusCalls", 0) <= 3
              and any("still working" in c for c in e.get("cue", [])),
              json.dumps(e))
        for kind, words in (("throws", "could not tell"), ("server_error", "could not tell"),
                            ("missing", "no record of that turn")):
            u = (w.get("unreadable") or {}).get(kind) or {}
            check("W1 Reload when the turn's status cannot be read (" + kind + ") keeps what is on "
                  "screen, keeps the line, asks for no history and says so (" + label + ")",
                  u.get("still") is True and u.get("historyAsked") is False
                  and u.get("kept") is True and u.get("disabled") is False
                  and u.get("statusCalls", 0) >= 1
                  and any(words in c and "was kept" in c for c in u.get("cue", [])),
                  json.dumps(u))
        late = w.get("late") or {}
        check("W1 Reload after the turn is over shows the reply (" + label + ")",
              late.get("historyAsked") is True and "THE-REPLY" in late.get("texts", [])
              and late.get("lineGone") is True, json.dumps(late))
        f = w.get("foreign") or {}
        check("W1 the old Reload does nothing once another being is on screen (" + label + ")",
              f.get("statusCalls") == 0 and f.get("historyAsked") is False,
              json.dumps(f))
    check("W1 the long-turn line no longer calls a long turn unusual",
          "unusually long" not in page
          and "long turns are normal on a local model" in page)
    for label in ("send", "threshold"):
        r = data["ll1"][label]
        check("L-L1 a message sent while the history is loading goes out, and the loading "
              "line does not stay for good (" + label + ")",
              r["loadingShown"] is True and r["asked"] is True and r["sendFree"] is True
              and r["posted"] == 1 and r["loadingLeft"] is False
              and "had not finished loading" in r["line"] and r["offered"] is True
              and len(r["turnsAfterSend"]) >= 1,
              json.dumps(r))
        check("L-L1 the late history is not painted over the turn, and Reload brings it (" + label + ")",
              r["latePainted"] is False and r.get("reloadAsked") is True
              and r.get("reloaded") is True,
              json.dumps(r))
        check("L-L1 a send with the history already on screen adds no such line (" + label + ")",
              r["plainLine"] == "" and r["plainKept"] is True, json.dumps(r))
    b = data.get("ll1b") or {}
    start = b.get("start") or {}
    sent = b.get("sent") or {}
    stale = b.get("stale") or {}
    reload = b.get("reload") or {}
    check("L-L1 a send while conversations are still loading clears the first Loading line",
          "history-loading" in (start.get("html") or "")
          and "Loading…" in (start.get("html") or "")
          and start.get("menu") == "" and start.get("hidden") is True
          and any("/api/profiles?being=" in u for u in (start.get("asked") or []))
          and sent.get("posted") == 1 and sent.get("loadingLeft") is False
          and "had not finished loading" in (sent.get("line") or "")
          and sent.get("offered") is True and len(sent.get("turns") or []) >= 1
          and sent.get("menu") == "",
          json.dumps(b))
    t = data.get("ts1") or {}
    texts_ts = t.get("texts") or []
    check("TS-1 Load earlier skips a row whose id is already on screen",
          texts_ts.count("TIED-NEW") == 1 and texts_ts.count("TIED-OLD") == 1,
          json.dumps(t))
    for label, key in (("main thread", "main"), ("profile thread", "profile")):
        block = (data.get("tie250") or {}).get(key) or {}
        limits = block.get("limits") or []
        check("F1 a block of 250 rows at one timestamp still reaches the older "
              "rows beneath them (" + label + ")",
              block.get("ok") is True
              and limits[:2] == ["limit=200", "limit=1000"]
              and block.get("older") is True
              and block.get("undrawnTie") is True
              and block.get("tieOnce") == 1
              and block.get("busy") is False
              and not any("cannot be paged" in c for c in (block.get("cue") or [])),
              json.dumps(block))
        if key == "profile":
            urls = block.get("urls") or []
            check("F1 the profile thread asks its own history, not the default thread",
                  urls and all("/api/profiles/history" in u and "label=Study" in u
                               for u in urls)
                  and not any("/api/history?" in u for u in urls),
                  json.dumps(urls))
        past = (data.get("movePast") or {}).get(key) or {}
        befores = past.get("befores") or []
        stepped = befores[2] if len(befores) > 2 else ""
        earlier_ok = False
        if stepped:
            try:
                from datetime import datetime
                earlier_ok = (
                    datetime.fromisoformat(stepped)
                    < datetime.fromisoformat("2024-06-01T12:00:00Z"))
            except ValueError:
                earlier_ok = False
        check("F1 when a wider page also draws nothing, Load earlier moves past "
              "that timestamp and the older rows stay reachable (" + label + ")",
              past.get("ok") is True and earlier_ok and past.get("beneath") is True
              and past.get("capOnce") == 1 and past.get("busy") is False
              and not any("cannot be paged" in c for c in (past.get("cue") or [])),
              json.dumps(past))
    f5 = data.get("f5") or {}
    retire = blocks.get("function retireLoadingLine(") or ""
    check("F5 Reload tells a profile placeholder by its mark, not by sniffing the words",
          'data-from="profiles"' in page
          and "querySelector('[data-from=\"profiles\"]')" in retire
          and "Loading history" not in retire
          and "Loading conversation" not in retire
          and f5.get("offered") is True and f5.get("profiles") is True
          and f5.get("history") is False,
          json.dumps(f5))
    check("L-L1 a late profile answer does not paint over that send, and Reload "
          "opens the named Primary Conversation rather than the default thread",
          stale.get("entered") is False
          and "STUDY-WORD" not in (stale.get("texts") or [])
          and reload.get("clicked") is True and reload.get("profiles") is True
          and reload.get("history") is False and reload.get("study") is True
          and reload.get("label") == "Study",
          json.dumps(b))
    for label in ("send", "threshold"):
        m = data["m1"][label]
        check("M1 a stream that breaks by itself says the message reached the being, "
              "offers Reload and frees the page (" + label + ")",
              m["offered"] is True and m["inFlight"] is False
              and any("did reach the being" in c and "connection" in c for c in m["cue"])
              and m["rawError"] is False,
              json.dumps(m))
        check("M1 the same words after a broken stream go under the SAME turn id (" + label + ")",
              m["held"] is True and m["posted"] == ["tid-1", "tid-1"]
              and not any("busy" in c for c in m["secondCue"]),
              json.dumps(m))
    c = data["m1c"]
    check("M1 Reload after a broken stream, once the turn is over, lets go of the id: "
          "the same words later are a new message",
          c["over"]["offered"] is True and c["over"]["heldBefore"] is True
          and c["over"].get("heldAfter") is False
          and c["over"].get("posted") == ["tid-1", "tid-2"], json.dumps(c["over"]))
    check("M1 Reload while that turn is still running keeps the id: the same words "
          "again are still the same turn",
          c["running"].get("heldAfter") is True
          and c["running"].get("posted") == ["tid-1", "tid-1"], json.dumps(c["running"]))
    b = data["m1b"]
    check("M1 a read that fails after the turn's result is quiet and keeps the reply",
          b["afterResult"]["threw"] is False and b["afterResult"]["text"] == "FINAL-REPLY",
          json.dumps(b["afterResult"]))
    check("M1 a read that fails before the turn's result is still an error",
          b["beforeResult"]["threw"] is True and b["beforeResult"]["text"] == "PARTIAL",
          json.dumps(b["beforeResult"]))
    check("M1 a stream that ends without a result is still an error",
          b["endedEarly"]["threw"] is True, json.dumps(b["endedEarly"]))
    check("M1 a clean stream is neither",
          b["clean"]["threw"] is False and b["clean"]["text"] == "FINAL-REPLY",
          json.dumps(b["clean"]))
    check("M1 Stop waiting during the voice phase is still Stop waiting",
          b["stopAfterResult"]["threw"] is True
          and b["stopAfterResult"]["name"] == "AbortError",
          json.dumps(b["stopAfterResult"]))
    s = data["s9"]
    check("S9 a turn-id conflict does not invite a fresh-id third send",
          s["posted"] == ["tid-1", "tid-1"]
          and s["after"]["input"] == ""
          and "see this" in s["after"]["you"]
          and any("already reached" in c for c in s["after"]["cue"])
          and not any("busy" in c for c in s["after"]["cue"]),
          json.dumps(s))

    print()
    if _fails:
        print(f"FAIL — {_fails} check(s) failed")
        return 1
    print("PASS — late history stays with its being, and a lost send keeps its turn id")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
