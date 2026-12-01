#!/usr/bin/env python3
"""Probe — two residents share the Lounge page: what belongs to one being
stays with that being across a switch (final-readiness K-S4/S5/S6, O2-04/06/07/08).

Hermetic: reads index.html off disk and drives the page's own functions under
node with small fakes. No server, no network, no vault write. Each case is one
short node run with a hard timeout; no loop is unbounded.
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

sys.path.append(str(Path(__file__).resolve().parent))
from probe_lounge_history_send_units import _block  # noqa: E402

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
PAGE = REPO / "index.html"

_fails = 0


def check(label: str, cond: bool, detail: str = "") -> None:
    global _fails
    if not cond:
        _fails += 1
    print(f"  {'PASS' if cond else 'FAIL'}  {label}"
          + (f"  — {detail}" if detail and not cond else ""))


def _line(page: str, pattern: str) -> str:
    """One declaration line lifted from the page, so the probe runs the page's
    own declaration and not a copy."""
    m = re.search(pattern, page, flags=re.M)
    return m.group(0) if m else ""


def _blocks(page: str, markers: tuple[str, ...]) -> tuple[list[str], list[str]]:
    found, missing = [], []
    for m in markers:
        b = _block(page, m)
        if b:
            found.append(b)
        else:
            missing.append(m)
    return found, missing


def _node(label: str, script: str) -> dict:
    node = shutil.which("node")
    if not node:
        check(label + " (node present)", False, "no node on PATH")
        return {}
    work = Path(tempfile.mkdtemp(prefix="hearth-lounge-switch-"))
    try:
        path = work / "case.js"
        path.write_text(script, encoding="utf-8")
        proc = subprocess.run([node, str(path)], capture_output=True, text=True,
                              timeout=30)
        if proc.returncode != 0 or not proc.stdout.strip():
            check(label + " (page code runs)", False,
                  f"rc={proc.returncode} stderr={proc.stderr[-400:]!r}")
            return {}
        return json.loads(proc.stdout.strip().splitlines()[-1])
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ── K-S5: the lost-send id is kept per being ──────────────────────────────
def held_turn_cases(page: str) -> None:
    decl = _line(page, r"^\s*const heldTurns\s*=.*$")
    parts, missing = _blocks(page, (
        "function sameImageNames(",
        "function payloadForSend(",
        "function holdTurnForResend(",
        "function clearHeldTurn(",
    ))
    check("K-S5 page keeps held turns per being", bool(decl) and not missing,
          f"decl={decl!r} missing={missing}")
    if not decl or missing:
        return
    script = decl + "\n" + "\n".join(parts) + r"""
let n = 0;
const crypto = {randomUUID() { n += 1; return 'fresh-' + n; }};
const out = {};
holdTurnForResend('held-A', 'hello', 'Alpha', null, [], false);
out.toBeta = payloadForSend('anything', 'Beta', null, [], false).turnId;
out.backOnAlpha = payloadForSend('hello', 'Alpha', null, [], false).turnId;
holdTurnForResend('held-B', 'hi', 'Beta', null, [], false);
clearHeldTurn('Beta');
out.alphaAfterBetaCleared = payloadForSend('hello', 'Alpha', null, [], false).turnId;
out.betaAfterCleared = payloadForSend('hi', 'Beta', null, [], false).turnId;
out.alphaOtherWords = payloadForSend('different', 'Alpha', null, [], false).turnId;
out.alphaAfterOtherWords = payloadForSend('hello', 'Alpha', null, [], false).turnId;
console.log(JSON.stringify(out));
"""
    d = _node("K-S5", script)
    if not d:
        return
    check("K-S5 a send to the second being gets its own new id",
          str(d.get("toBeta", "")).startswith("fresh-"), json.dumps(d))
    check("K-S5 the first being's resend still goes out under its held id",
          d.get("backOnAlpha") == "held-A"
          and d.get("alphaAfterBetaCleared") == "held-A", json.dumps(d))
    check("K-S5 clearing one being's held turn clears only that one",
          str(d.get("betaAfterCleared", "")).startswith("fresh-"), json.dumps(d))
    check("K-S5 different words to the same being still replace its own held turn",
          str(d.get("alphaOtherWords", "")).startswith("fresh-")
          and str(d.get("alphaAfterOtherWords", "")).startswith("fresh-"),
          json.dumps(d))


# ── The being-switch handler, run as the page wrote it ────────────────────
# Stubs first; the page's own functions are appended after them and win.
_SWITCH_ENV = r"""
const calls = [];
const cues = [];
let agents = [{name: 'Alpha'}, {name: 'Beta'}];
let selectedAgentId = 'Alpha';
let activeProfileLabel = null;
let inFlight = false;
let historyGen = 0;
const elInput = {value: '', disabled: false, focus() { calls.push('focus'); }};
const elAgent = {value: 'Alpha', onchange: null};
elAgent.addEventListener = (ev, fn) => { if (ev === 'change') elAgent.onchange = fn; };
function selectedAgent() { return agents.find(a => a.name === selectedAgentId) || null; }
function setCue(text, isError) { cues.push({text: text || '', isError: !!isError}); }
function bumpHistoryGen() { historyGen += 1; return historyGen; }
let memDirty = false;
let snDirty = false;
let confirmAnswer = true;
const confirms = [];
const window = {confirm(msg) { confirms.push(msg); return confirmAnswer; }};
function memoryPanelDirty() { return memDirty; }
function thresholdPromptsDirty() { return false; }   // the O2-08 case lifts the page's own
function clearBeingNotices() { calls.push('clearBeingNotices'); }
function clearModelError() { calls.push('clearModelError'); }
function stopPlayback() { calls.push('stopPlayback'); }
function dropForeignPendingImages() {}
function closeCompactConfirm() {}
function updateLoungeTitle() {}
function renderMemory() { calls.push('renderMemory'); }
function loadStewardNotes() { calls.push('loadStewardNotes'); }
function loadThresholdPrompts() {}
function loadContextStatus() {}
function loadModelFavorites() {}
function populateModelSelect() {}
function restoreVoiceProfileFor() {}
function syncPlaybackRow() {}
function refreshSendEnabled() { calls.push('refreshSendEnabled'); }
function loadConversationProfiles() {}
function switchTo(name) {
  elAgent.value = name;
  if (!elAgent.onchange) throw new Error('no being-change handler');
  elAgent.onchange();
}
async function tick() { await new Promise(r => setTimeout(r, 0)); }
"""
_HANDLER = "elAgent.addEventListener('change', () => {"
# Declarations the handler itself reads, lifted from the page for every case.
_BASE_LINES = (r"^\s*const draftByBeing\s*=.*$",)


def _switch_script(page: str, markers: tuple[str, ...], lines: tuple[str, ...],
                   body: str, label: str) -> str | None:
    """Stubs, then the page's own declarations and functions, then the being
    switch handler, then the case."""
    decls = [_line(page, pat) for pat in _BASE_LINES + lines]
    parts, missing = _blocks(page, markers + (_HANDLER,))
    ok = all(decls) and not missing
    check(label + " page code extracts", ok,
          f"decls={decls} missing={missing}")
    if not ok:
        return None
    return (_SWITCH_ENV + "\n".join(decls) + "\n" + "\n".join(parts) + "\n"
            + "const out = {};\n(async () => {\n  try {\n" + body
            + "\n  } catch (e) { out.error = String(e && e.stack || e); }\n"
            + "  console.log(JSON.stringify(out));\n})();\n")


# ── K-S4: unsent message text stays with its being ────────────────────────
def draft_cases(page: str) -> None:
    script = _switch_script(page, (
        "function putDraftFor(",
        "function appendDraftFor(",
        "async function startRecording(",
        "function firstBeingFor(",
    ), (), r"""
    // L-L5: the being on screen is remembered for this tab.
    out.beforeAnySwitch = firstBeingFor(agents);
    const tabStore = new Map();
    global.sessionStorage = {
      getItem: (k) => (tabStore.has(k) ? tabStore.get(k) : null),
      setItem: (k, v) => { tabStore.set(k, String(v)); },
    };
    switchTo('Beta');
    out.rememberedAfterSwitch = [...tabStore.entries()];
    out.reloadPicks = firstBeingFor(agents);
    out.goneBeing = firstBeingFor([{name: 'Alpha'}, {name: 'Gamma'}]);
    global.sessionStorage = {
      getItem() { throw new Error('storage blocked'); },
      setItem() { throw new Error('storage blocked'); },
    };
    out.blockedPick = firstBeingFor(agents);
    switchTo('Alpha');
    out.blockedSwitch = selectedAgentId;
    delete global.sessionStorage;
    elInput.value = 'words for alpha';
    switchTo('Beta');
    out.betaFirst = elInput.value;
    elInput.value = 'words for beta';
    switchTo('Alpha');
    out.alphaBack = elInput.value;
    switchTo('Beta');
    out.betaBack = elInput.value;

    // A lost send's words go back to the being they were sent to.
    elInput.value = 'beta typing';
    putDraftFor('Alpha', 'alpha lost send');
    out.betaAfterForeignRestore = elInput.value;
    switchTo('Alpha');
    out.alphaLostSend = elInput.value;
    putDraftFor('Alpha', 'same being restore');
    out.sameBeingRestore = elInput.value;

    // Speech-to-text: recording began on Alpha, the answer lands under Beta.
    elInput.value = 'alpha typed';
    let recorder = null;
    global.MediaRecorder = function () {
      recorder = this; this.state = 'inactive';
      this.start = () => { this.state = 'recording'; };
      this.stop = () => { this.state = 'inactive'; return this.onstop(); };
    };
    Object.defineProperty(global, 'navigator', {configurable: true, value: {
      mediaDevices: {getUserMedia: async () => ({getTracks: () => []})}}});
    global.Blob = function () {};
    global.FormData = function () { this.append = () => {}; };
    global.fetch = async () => ({json: async () => ({text: 'spoken words'})});
    await startRecording();
    switchTo('Beta');
    out.betaBeforeSpeech = elInput.value;
    cues.length = 0;
    await recorder.stop();
    out.betaAfterSpeech = elInput.value;
    out.speechCue = cues.map(c => c.text);
    switchTo('Alpha');
    out.alphaAfterSpeech = elInput.value;

    // Same being all the way: the words land in the box as before.
    await startRecording();
    await recorder.stop();
    out.sameBeingSpeech = elInput.value;

    // L-L9: words that could not be transcribed are not dropped in silence.
    async function speak(answer) {
      global.fetch = async () => answer;
      const before = elInput.value;
      cues.length = 0;
      await startRecording();
      await recorder.stop();
      return {cue: cues.map(c => c.text), err: cues.map(c => !!c.isError),
              boxKept: elInput.value === before, micFree: elMic.disabled === false};
    }
    out.stt = {
      refused: await speak({ok: false, status: 400,
        json: async () => ({detail: 'empty audio upload\nSECOND-LINE'})}),
      broken: await speak({ok: false, status: 500,
        json: async () => { throw new Error('not json'); }}),
      list: await speak({ok: false, status: 422,
        json: async () => ({detail: [{msg: 'RAW-VALIDATION'}]})}),
      silence: await speak({ok: true, status: 200, json: async () => ({text: ''})}),
    };
""", "K-S4")
    if not script:
        return
    script = script.replace(
        _SWITCH_ENV,
        _SWITCH_ENV + "let mediaRecorder = null;\nlet audioChunks = [];\n"
        "const LAST_BEING_KEY = 'hearth.lounge.being';\n"
        "const elMic = {disabled: false, classList: {add() {}, remove() {}}};\n", 1)
    d = _node("K-S4", script)
    if not d:
        return
    check("K-S4 the case ran", not d.get("error"), str(d.get("error")))
    check("L-L5 the being on screen is remembered for this tab, by name, and a "
          "reload opens on it",
          d.get("beforeAnySwitch") == "Alpha"
          and d.get("rememberedAfterSwitch") == [["hearth.lounge.being", "Beta"]]
          and d.get("reloadPicks") == "Beta", json.dumps(d))
    check("L-L5 a remembered being that is gone, or storage that cannot be used, "
          "is the first being as before — and a switch still works",
          d.get("goneBeing") == "Alpha" and d.get("blockedPick") == "Alpha"
          and d.get("blockedSwitch") == "Alpha", json.dumps(d))
    check("L-L5 the page opens on the remembered being",
          "selectedAgentId = firstBeingFor(agents);" in page
          and "agents[0].name" not in page)
    check("K-S4 the second being opens with an empty message box",
          d.get("betaFirst") == "", json.dumps(d))
    check("K-S4 each being gets its own unsent text back",
          d.get("alphaBack") == "words for alpha"
          and d.get("betaBack") == "words for beta", json.dumps(d))
    check("K-S4 a lost send's words return to the being they were sent to",
          d.get("betaAfterForeignRestore") == "beta typing"
          and d.get("alphaLostSend") == "alpha lost send"
          and d.get("sameBeingRestore") == "same being restore", json.dumps(d))
    check("K-S4 spoken words do not land in the other being's box",
          d.get("betaBeforeSpeech") == "beta typing"
          and d.get("betaAfterSpeech") == "beta typing"
          and d.get("alphaAfterSpeech") == "alpha typed spoken words"
          and any("Alpha" in c for c in d.get("speechCue", [])),
          json.dumps(d))
    stt = d.get("stt") or {}
    said = {k: (v.get("cue") or [""])[-1] for k, v in stt.items()}
    check("L-L9 spoken words the house could not turn into text say so, with the "
          "house's own sentence when it is one, and the box and the mic are left alone",
          said.get("refused") == "Your spoken words could not be turned into text "
          "(empty audio upload). Nothing was added to the message box."
          and said.get("broken") == "Your spoken words could not be turned into text. "
          "Nothing was added to the message box."
          and said.get("list") == said.get("broken")
          and all(v.get("boxKept") and v.get("micFree") for v in stt.values())
          and all(stt[k]["err"][-1] is True for k in ("refused", "broken", "list")),
          json.dumps(stt))
    check("L-L9 a recording with no words in it says that, and not as an error",
          said.get("silence", "").startswith("No words were made out")
          and (stt.get("silence") or {}).get("err") == [False], json.dumps(stt.get("silence")))
    check("K-S4 spoken words still append when the being has not changed",
          d.get("sameBeingSpeech")
          == "alpha typed spoken words spoken words", json.dumps(d))
    send = _block(page, "async function send(") or ""
    lost = (_block(page, "function couldNotTell(") or "") \
        + (_block(page, "async function settleLostPost(") or "")
    check("K-S4 every put-the-words-back goes through the per-being helper",
          "elInput.value = text" not in send + lost
          and send.count("putDraftFor(agent.name, text)") == 2
          and lost.count("putDraftFor(being, text)") == 2,
          "send/couldNotTell/settleLostPost")


# ── K-S6: a switch asks before it discards unsaved edits ──────────────────
def unsaved_cases(page: str) -> None:
    script = _switch_script(page, ("async function saveStewardNotes(",), (), r"""
    // Nothing unsaved: no question, the switch happens.
    switchTo('Beta');
    out.clean = {asked: confirms.length, now: selectedAgentId,
                 modelErrorCleared: calls.includes('clearModelError')};
    switchTo('Alpha');

    // Unsaved memory edits, Steward says no: nothing moves.
    memDirty = true; confirmAnswer = false; calls.length = 0; confirms.length = 0;
    elInput.value = 'half typed';
    switchTo('Beta');
    out.refused = {asked: confirms.slice(), now: selectedAgentId,
                   modelErrorCleared: calls.includes('clearModelError'),
                   picker: elAgent.value, input: elInput.value,
                   reloaded: calls.includes('renderMemory')
                             || calls.includes('loadStewardNotes')};

    // Both unsaved, Steward says yes: the switch goes ahead.
    snDirty = true; confirmAnswer = true; confirms.length = 0; calls.length = 0;
    switchTo('Beta');
    out.accepted = {asked: confirms.slice(), now: selectedAgentId,
                    reloaded: calls.includes('renderMemory')
                              && calls.includes('loadStewardNotes')};

    // Only the notes unsaved.
    memDirty = false; snDirty = true; confirmAnswer = false; confirms.length = 0;
    switchTo('Alpha');
    out.notesOnly = {asked: confirms.slice(), now: selectedAgentId};

    // A notes Save that answers after the switch leaves the new being's
    // unsaved mark, Save button and status line alone.
    for (const mode of ['ok', 'fail']) {
      selectedAgentId = 'Alpha'; elAgent.value = 'Alpha';
      memDirty = false; snDirty = true; confirmAnswer = true; cues.length = 0;
      elSnText.value = 'alpha notes'; elSnText.disabled = false;
      snStatus.length = 0;
      let settle;
      global.fetch = () => new Promise((resolve, reject) => {
        settle = () => mode === 'ok'
          ? resolve({ok: true, json: async () => ({})})
          : reject(new Error('down'));
      });
      const saving = saveStewardNotes();
      switchTo('Beta');
      snDirty = true; elSnSave.disabled = true; snStatus.length = 0;
      settle();
      await saving;
      out['lateSave_' + mode] = {dirty: snDirty, saveDisabled: elSnSave.disabled,
                                 status: snStatus.slice(),
                                 cues: cues.map(c => c.text)};
    }
    // Same being all the way: the save still clears the mark.
    selectedAgentId = 'Alpha'; snDirty = true; snStatus.length = 0;
    global.fetch = async () => ({ok: true, json: async () => ({})});
    await saveStewardNotes();
    out.sameBeingSave = {dirty: snDirty, status: snStatus.slice()};
""", "K-S6")
    if not script:
        return
    script = script.replace(
        _SWITCH_ENV,
        _SWITCH_ENV + "const elSnText = {value: '', disabled: false};\n"
        "const elSnSave = {disabled: false};\nconst snStatus = [];\n"
        "function setSnStatus(t) { snStatus.push(t); }\n", 1)
    d = _node("K-S6", script)
    if not d:
        return
    check("K-S6 the case ran", not d.get("error"), str(d.get("error")))
    check("L3 a being switch takes the other being's 'Model switch failed' "
          "line off the screen; a switch that is declined leaves it (Kimi L3)",
          (d.get("clean") or {}).get("modelErrorCleared") is True
          and (d.get("refused") or {}).get("modelErrorCleared") is False,
          json.dumps([d.get("clean"), d.get("refused")]))
    c = d.get("clean") or {}
    check("K-S6 a switch with nothing unsaved asks nothing",
          c.get("asked") == 0 and c.get("now") == "Beta", json.dumps(c))
    r = d.get("refused") or {}
    asked = (r.get("asked") or [""])[0]
    check("K-S6 unsaved memory edits: the page asks, naming both beings",
          len(r.get("asked") or []) == 1 and "memory edits" in asked
          and "Alpha" in asked and "Beta" in asked
          and "Steward notes" not in asked, json.dumps(r))
    check("K-S6 saying no leaves the being, the picker, the panels and the message box alone",
          r.get("now") == "Alpha" and r.get("picker") == "Alpha"
          and r.get("input") == "half typed" and r.get("reloaded") is False,
          json.dumps(r))
    a = d.get("accepted") or {}
    asked = (a.get("asked") or [""])[0]
    check("K-S6 saying yes switches, and the question named both kinds of edit",
          a.get("now") == "Beta" and a.get("reloaded") is True
          and "memory edits and Steward notes" in asked, json.dumps(a))
    n = d.get("notesOnly") or {}
    check("K-S6 unsaved Steward notes alone also ask",
          len(n.get("asked") or []) == 1 and "Steward notes" in n["asked"][0]
          and "memory edits" not in n["asked"][0] and n.get("now") == "Beta",
          json.dumps(n))
    for mode in ("ok", "fail"):
        s = d.get("lateSave_" + mode) or {}
        check(f"K-S6 a notes save answering after a switch leaves the new being's notes alone ({mode})",
              s.get("dirty") is True and s.get("saveDisabled") is True
              and s.get("status") == [], json.dumps(s))
    s = d.get("lateSave_fail") or {}
    check("K-S6 a notes save that failed after a switch is named, not silent",
          any("Alpha" in c and "Steward notes" in c for c in s.get("cues", [])),
          json.dumps(s))
    s = d.get("sameBeingSave") or {}
    check("K-S6 an ordinary notes save still clears the unsaved mark",
          s.get("dirty") is False and s.get("status", [None])[-1] == "Saved",
          json.dumps(s))


# ── O2-07: one being's notices do not stay on screen under the other ──────
def notice_cases(page: str) -> None:
    script = _switch_script(page, (
        "function clearBeingNotices(",
        "async function refreshHealth(",
    ), (r"^\s*let lastMutationCue\s*=.*$",), r"""
    // Alpha has an interrupted change; Beta has none.
    await refreshHealth();
    setCtxCompactStatus('Compacting…', '');
    out.alpha = {cue: elCue.textContent, button: !hiddenSet.has('hidden'),
                 compact: compactStatus};
    const before = healthCalls;
    switchTo('Beta');
    out.atSwitch = {cue: elCue.textContent, button: !hiddenSet.has('hidden'),
                    compact: compactStatus, asked: healthCalls - before};
    await tick(); await tick(); await tick();
    out.beta = {cue: elCue.textContent, button: !hiddenSet.has('hidden'),
                compact: compactStatus};
    switchTo('Alpha');
    await tick(); await tick(); await tick();
    out.alphaBack = {cue: elCue.textContent, button: !hiddenSet.has('hidden')};
    out.health = healthCalls;
""", "O2-07")
    if not script:
        return
    script = script.replace(
        _SWITCH_ENV,
        _SWITCH_ENV + r"""
const elCue = {textContent: ''};
const hiddenSet = new Set(['hidden']);
const elFinishChecking = {classList: {
  add(c) { hiddenSet.add(c); },
  toggle(c, on) { if (on) hiddenSet.add(c); else hiddenSet.delete(c); },
}};
let compactStatus = '';
function setCtxCompactStatus(t) { compactStatus = t || ''; }
const HEALTH_PILLS = [];
function setPill() {}
let healthCalls = 0;
global.fetch = async () => {
  healthCalls += 1;
  if (healthCalls > 10) throw new Error('health poll unbounded');
  return {ok: true, json: async () => ({pending_mutations: {
    Alpha: {message: 'An earlier change is unfinished.', action: 'finish',
            state: 'needs_attention'}}})};
};
""", 1)
    # The real cue line: refreshHealth compares against what is on screen.
    script = script.replace(
        "function setCue(text, isError) { cues.push({text: text || '', isError: !!isError}); }",
        "function setCue(text, isError) { elCue.textContent = text || ''; "
        "cues.push({text: text || '', isError: !!isError}); }", 1)
    script = script.replace(
        "function clearBeingNotices() { calls.push('clearBeingNotices'); }\n", "", 1)
    d = _node("O2-07", script)
    if not d:
        return
    check("O2-07 the case ran", not d.get("error"), str(d.get("error")))
    a = d.get("alpha") or {}
    check("O2-07 (control) the first being's hold notice and button are shown",
          "unfinished" in a.get("cue", "") and a.get("button") is True
          and a.get("compact") == "Compacting…", json.dumps(a))
    s = d.get("atSwitch") or {}
    check("O2-07 at the switch the notice, the button and Compacting… are gone at once",
          s.get("cue") == "" and s.get("button") is False
          and s.get("compact") == "", json.dumps(s))
    check("O2-07 the switch reads the selected being's state now, once",
          s.get("asked") == 1, json.dumps(s))
    b = d.get("beta") or {}
    check("O2-07 the second being shows none of the first one's notices",
          b.get("cue") == "" and b.get("button") is False
          and b.get("compact") == "", json.dumps(b))
    k = d.get("alphaBack") or {}
    check("O2-07 switching back shows the first being's notice and button again",
          "unfinished" in k.get("cue", "") and k.get("button") is True,
          json.dumps(k))
    handler = _block(page, _HANDLER) or ""
    check("O2-07 the being switch clears the notices after it changes the being",
          0 < handler.find("selectedAgentId = elAgent.value")
          < handler.find("clearBeingNotices()"), "switch handler order")


# ── Kimi LOW: one being's voice stops when the other is selected ──────────
def playback_cases(page: str) -> None:
    script = _switch_script(page, ("function stopPlayback(",), (), r"""
    // A replay of Alpha's last answer is speaking, with more queued.
    isPaused = true; pausedPending = ['h1', 'h2']; replayGen = 5; stops = 0;
    switchTo('Beta');
    out.switched = {stops, replayGen, isPaused, pending: pausedPending.length,
                    now: selectedAgentId};
    // A switch that does not happen must not cut the voice off.
    stops = 0; replayGen = 5; inFlight = true;
    switchTo('Alpha');
    out.midTurn = {stops, replayGen, now: selectedAgentId};
    inFlight = false; memDirty = true; confirmAnswer = false;
    switchTo('Alpha');
    out.declined = {stops, replayGen, now: selectedAgentId};
""", "voice")
    if not script:
        return
    script = script.replace(
        _SWITCH_ENV,
        _SWITCH_ENV + "let isPaused = false;\nlet pausedPending = [];\n"
        "let replayGen = 0;\nlet stops = 0;\nconst audioCtx = null;\n"
        "const elPpToggle = null;\nfunction stopAllAudio() { stops += 1; }\n", 1)
    d = _node("voice", script)
    if not d:
        return
    check("voice: the case ran", not d.get("error"), str(d.get("error")))
    s = d.get("switched") or {}
    check("voice: a being switch stops the speech and cancels a running replay",
          s.get("now") == "Beta" and s.get("stops") == 1
          and s.get("replayGen") == 6 and s.get("isPaused") is False
          and s.get("pending") == 0, json.dumps(s))
    m, c = d.get("midTurn") or {}, d.get("declined") or {}
    check("voice: a switch that is refused or declined leaves the speech alone",
          m.get("stops") == 0 and m.get("replayGen") == 5 and m.get("now") == "Beta"
          and c.get("stops") == 0 and c.get("replayGen") == 5
          and c.get("now") == "Beta", json.dumps([m, c]))


# ── L-L10: a sentence still being fetched at a Stop is not spoken ─────────
def enqueue_cases(page: str) -> None:
    fn = _block(page, "async function enqueueAudio(")
    check("L-L10 page code extracts", bool(fn))
    if not fn:
        return
    script = r"""
let replayGen = 0; let audioQueue = []; let currentSource = null; let played = 0;
let release = null;
function fetchAndDecodeAudio(hash) { return new Promise((res) => { release = () => res('buf-' + hash); }); }
function playNext() { played += 1; currentSource = {}; audioQueue.shift(); }
""" + fn + r"""
const out = {};
(async () => {
  try {
    // An ordinary sentence: fetched, queued, played.
    let p = enqueueAudio('a'); release(); await p;
    out.plain = {played, queued: audioQueue.length};
    // Stop (or a being switch) lands while the next sentence is being fetched.
    played = 0; currentSource = null;
    p = enqueueAudio('b'); replayGen += 1; release(); await p;
    out.stopped = {played, queued: audioQueue.length};
    // A sentence that starts after the Stop is spoken as before.
    p = enqueueAudio('c'); release(); await p;
    out.after = {played, queued: audioQueue.length};
  } catch (e) { out.error = String(e && e.stack || e); }
  console.log(JSON.stringify(out));
})();
"""
    d = _node("L-L10", script)
    if not d:
        return
    check("L-L10: the case ran", not d.get("error"), str(d.get("error")))
    check("L-L10: an ordinary sentence is queued and played",
          (d.get("plain") or {}).get("played") == 1, json.dumps(d.get("plain")))
    check("L-L10: a sentence still being fetched when Stop lands is dropped, not spoken",
          d.get("stopped") == {"played": 0, "queued": 0}, json.dumps(d.get("stopped")))
    check("L-L10: a sentence that starts after the Stop is spoken as before",
          (d.get("after") or {}).get("played") == 1, json.dumps(d.get("after")))


# ── O2-08: Doorbell / Wrap Up send only what this being has saved ─────────
def threshold_cases(page: str) -> None:
    check("O2-08 the wiring placeholder text is gone from the page",
          "placeholder for wiring" not in page and "(placeholder text)" not in page
          and "DOORBELL_PROMPT" not in page and "AFTERCARE_PROMPT" not in page)
    script = _switch_script(page, (
        "function refreshSendEnabled(",
        "async function loadThresholdPrompts(",
        "async function saveThresholdPrompts(",
        "function thresholdPromptsDirty(",
        "async function sendThreshold(",
    ), (r"^\s*let thresholdPrompts\s*=.*$",), r"""
    const state = () => ({door: elDoorbell.disabled, wrap: elAftercare.disabled,
                          note: elThresholdNote.textContent,
                          editors: [elTpDoorbell.value, elTpAftercare.value],
                          prompts: {...thresholdPrompts}});
    out.atLoad = state();   // before anything is fetched

    let p = loadThresholdPrompts({name: 'Alpha'});
    answer('Alpha', {doorbell: 'ALPHA DOOR', aftercare: 'ALPHA WRAP'});
    await p;
    out.alphaSaved = state();

    // The switch itself blanks the prompts, before the other being's answer.
    switchTo('Beta');
    out.atSwitch = state();
    answer('Beta', {doorbell: '', aftercare: ''});
    await tick(); await tick();
    out.betaNone = state();

    p = loadThresholdPrompts({name: 'Beta'});
    answer('Beta', {doorbell: 'BETA DOOR', aftercare: '   '});
    await p;
    out.betaDoorOnly = state();

    p = loadThresholdPrompts({name: 'Beta'});
    answer('Beta', null, new Error('down'));
    await p;
    out.betaUnreadable = state();

    // A blank prompt sends nothing even if something calls the send directly.
    const genBefore = historyGen;
    await sendThreshold('   ', 'Hearth Threshold — Doorbell', {skipGap: true});
    await sendThreshold(thresholdPrompts.doorbell, 'Hearth Threshold — Doorbell', {skipGap: true});
    out.blankSend = {moved: historyGen - genBefore, posts: posts.length};

    // A prompts Save for Alpha that answers after the switch to Beta.
    for (const mode of ['ok', 'fail']) {
      selectedAgentId = 'Alpha'; elAgent.value = 'Alpha';
      elTpDoorbell.value = 'ALPHA NEW DOOR'; elTpAftercare.value = 'ALPHA NEW WRAP';
      elTpDoorbell.disabled = false; cues.length = 0;
      const saving = saveThresholdPrompts();
      switchTo('Beta');
      answer('Beta', {doorbell: '', aftercare: ''});
      await tick(); await tick();
      tpStatus.length = 0; elTpSave.disabled = true;
      if (mode === 'ok') answer('Alpha', {saved: true});
      else answer('Alpha', null, new Error('down'));
      await saving;
      out['lateSave_' + mode] = {...state(), status: tpStatus.slice(),
                                 saveDisabled: elTpSave.disabled,
                                 cues: cues.map(c => c.text)};
    }

    // Same being all the way: the saved text becomes what the buttons send.
    elTpDoorbell.value = 'BETA NEW DOOR'; elTpAftercare.value = '';
    elTpDoorbell.disabled = false; tpStatus.length = 0;
    const own = saveThresholdPrompts();
    answer('Beta', {saved: true});
    await own;
    out.ownSave = {...state(), status: tpStatus.slice()};

    // Unsaved Doorbell / Wrap Up text and a being switch (FIX1 W2a).
    out.tpCleanAfterSave = thresholdPromptsDirty();
    elTpAftercare.value = 'typed, not saved';
    confirmAnswer = false; confirms.length = 0;
    switchTo('Alpha');
    out.tpRefused = {asked: confirms.slice(), now: selectedAgentId,
                     picker: elAgent.value, kept: elTpAftercare.value};
    elTpDoorbell.disabled = true;
    out.tpEditorsOff = thresholdPromptsDirty();
    elTpDoorbell.disabled = false;
    thresholdPrompts.aftercare = 'line one\r\nline two';
    elTpAftercare.value = 'line one\nline two';
    out.tpLineEnds = thresholdPromptsDirty();
    thresholdPrompts.aftercare = '';
    elTpAftercare.value = 'typed, not saved';
    confirmAnswer = true; confirms.length = 0;
    switchTo('Alpha');
    out.tpAccepted = {asked: confirms.length, now: selectedAgentId,
                      editors: [elTpDoorbell.value, elTpAftercare.value],
                      dirty: thresholdPromptsDirty()};
    confirms.length = 0;
    switchTo('Beta');                 // Alpha's prompts are still loading
    out.tpWhileLoading = {asked: confirms.length, now: selectedAgentId};

    inFlight = true; refreshSendEnabled();
    out.midTurn = state();
""", "O2-08")
    if not script:
        return
    script = script.replace(
        _SWITCH_ENV,
        _SWITCH_ENV + r"""
const elSend = {disabled: true};
const elAttach = null;
const elDoorbell = {disabled: true};
const elAftercare = {disabled: true};
const elThresholdNote = {textContent: ''};
const elTpDoorbell = {value: '', disabled: true};
const elTpAftercare = {value: '', disabled: true};
const elTpSave = {disabled: true};
const elTpReset = {disabled: true};
const tpStatus = [];
function setTpStatus(t) { tpStatus.push(t); }
function refreshCompactEnabled() {}
const waiting = [];
const posts = [];
global.fetch = (url, opts) => {
  if (String(url).includes('/api/converse')) posts.push(url);
  if (waiting.length > 20) throw new Error('fetch unbounded');
  return new Promise((resolve, reject) => waiting.push({url: String(url), resolve, reject}));
};
function answer(part, body, err) {
  const i = waiting.findIndex(w => w.url.includes('/' + part + '/'));
  if (i < 0) throw new Error('no fetch waiting for ' + part);
  const w = waiting.splice(i, 1)[0];
  if (err) w.reject(err); else w.resolve({ok: true, status: 200, json: async () => body});
}
""", 1)
    d = _node("O2-08", script)
    if not d:
        return
    check("O2-08 the case ran", not d.get("error"), str(d.get("error")))

    def both_off(s: dict) -> bool:
        return s.get("door") is True and s.get("wrap") is True

    s = d.get("atLoad") or {}
    check("O2-08 the page starts with no built-in prompt text",
          s.get("prompts") == {"doorbell": "", "aftercare": ""}, json.dumps(s))
    s = d.get("alphaSaved") or {}
    check("O2-08 a being with both prompts saved has both buttons on and no note",
          s.get("door") is False and s.get("wrap") is False and s.get("note") == ""
          and s.get("prompts", {}).get("doorbell") == "ALPHA DOOR", json.dumps(s))
    s = d.get("atSwitch") or {}
    check("O2-08 a switch turns both buttons off before the other being's prompts load",
          both_off(s) and s.get("prompts") == {"doorbell": "", "aftercare": ""},
          json.dumps(s))
    check("L1 at the switch the Doorbell / Wrap Up editors are emptied at once — "
          "the first being's text does not sit under the second being's name "
          "while its own is fetched (Kimi L1)",
          (d.get("alphaSaved") or {}).get("editors") == ["ALPHA DOOR", "ALPHA WRAP"]
          and s.get("editors") == ["", ""], json.dumps(s))
    s = d.get("betaNone") or {}
    check("O2-08 a being with no saved prompts has both buttons off, with a plain note naming it",
          both_off(s) and "Doorbell and Wrap Up are off" in s.get("note", "")
          and "Beta" in s.get("note", "") and "Threshold prompts" in s.get("note", ""),
          json.dumps(s))
    s = d.get("betaDoorOnly") or {}
    check("O2-08 only the button with a saved prompt is on; the note names the other",
          s.get("door") is False and s.get("wrap") is True
          and s.get("note", "").startswith("Wrap Up is off"), json.dumps(s))
    s = d.get("betaUnreadable") or {}
    check("O2-08 prompts that could not be read leave both buttons off",
          both_off(s) and s.get("note", "") != "", json.dumps(s))
    not_loaded = "Doorbell and Wrap Up are off — Beta's saved prompts are not loaded."
    check("the note after a failed read says the prompts are not loaded — it "
          "does not tell the Steward to write one in an editor that is off",
          s.get("note") == not_loaded, json.dumps(s))
    check("the note while a being's prompts are still loading says the same, "
          "not 'no saved prompt … write and save one'",
          (d.get("atSwitch") or {}).get("note") == not_loaded,
          json.dumps(d.get("atSwitch")))
    check("once loaded, a being with a blank prompt is told to write and save "
          "one (the editor is on)",
          "Write and save one" in (d.get("betaNone") or {}).get("note", "")
          and "Write and save one" in (d.get("betaDoorOnly") or {}).get("note", "")
          and "not loaded." not in (d.get("betaNone") or {}).get("note", ""),
          json.dumps([d.get("betaNone"), d.get("betaDoorOnly")]))
    s = d.get("blankSend") or {}
    check("O2-08 a blank prompt sends nothing",
          s.get("moved") == 0 and s.get("posts") == 0, json.dumps(s))
    for mode in ("ok", "fail"):
        s = d.get("lateSave_" + mode) or {}
        check(f"O2-08 a prompts save answering after a switch does not become the other being's prompts ({mode})",
              s.get("prompts") == {"doorbell": "", "aftercare": ""} and both_off(s)
              and s.get("status") == [] and s.get("saveDisabled") is True,
              json.dumps(s))
    s = d.get("lateSave_fail") or {}
    check("O2-08 a prompts save that failed after a switch is named, not silent",
          any("Alpha" in c and "prompts" in c for c in s.get("cues", [])),
          json.dumps(s))
    s = d.get("ownSave") or {}
    check("O2-08 an ordinary save takes effect at once and says which button stays off",
          s.get("door") is False and s.get("wrap") is True
          and s.get("prompts", {}).get("doorbell") == "BETA NEW DOOR"
          and "Wrap Up blank" in (s.get("status") or [""])[-1]
          and "default" not in (s.get("status") or [""])[-1], json.dumps(s))
    s = d.get("midTurn") or {}
    check("O2-08 both buttons are off while a turn is in flight", both_off(s),
          json.dumps(s))
    r, a = d.get("tpRefused") or {}, d.get("tpAccepted") or {}
    check("a switch with unsaved Doorbell / Wrap Up text asks first, naming the "
          "being and what would be lost; declined, the being and the text stay",
          d.get("tpCleanAfterSave") is False and len(r.get("asked", [])) == 1
          and "Doorbell / Wrap Up prompts" in r["asked"][0]
          and "for Beta" in r["asked"][0] and "Alpha" in r["asked"][0]
          and r.get("now") == "Beta" and r.get("picker") == "Beta"
          and r.get("kept") == "typed, not saved", json.dumps([r, d.get("tpCleanAfterSave")]))
    check("accepted, the switch goes on and the editors are emptied for the "
          "other being; nothing is asked while editors are off or loading, and "
          "saved text that differs only in line ends is not 'unsaved'",
          a.get("asked") == 1 and a.get("now") == "Alpha"
          and a.get("editors") == ["", ""] and a.get("dirty") is False
          and d.get("tpEditorsOff") is False and d.get("tpLineEnds") is False
          and (d.get("tpWhileLoading") or {}) == {"asked": 0, "now": "Beta"},
          json.dumps([a, d.get("tpEditorsOff"), d.get("tpLineEnds"),
                      d.get("tpWhileLoading")]))
    note_css = re.search(r"\.threshold-note\s*\{[^}]*font-size:\s*(\d+)px", page)
    check("O2-08 the note is at least 16px (AGENTS §2.14)",
          bool(note_css) and int(note_css.group(1)) >= 16
          and 'id="threshold-note"' in page, "threshold-note rule")


# ── Kimi L1: the Steward-notes box is emptied when a being's load starts ──
def notes_load_cases(page: str) -> None:
    script = _switch_script(page, ("async function loadStewardNotes(",), (), r"""
    let p = loadStewardNotes({name: 'Alpha'});
    waiting.shift().resolve({ok: true, json: async () => ({content: 'ALPHA NOTES'})});
    await p;
    out.alpha = {text: elSnText.value, disabled: elSnText.disabled};
    switchTo('Beta');                    // Beta's fetch is still out
    out.atSwitch = {text: elSnText.value, disabled: elSnText.disabled,
                    status: snStatus[snStatus.length - 1]};
    waiting.shift().resolve({ok: true, json: async () => ({content: 'BETA NOTES'})});
    await tick(); await tick();
    out.beta = {text: elSnText.value, disabled: elSnText.disabled};
""", "L1")
    if not script:
        return
    script = script.replace(
        _SWITCH_ENV,
        _SWITCH_ENV + "const elSnText = {value: '', disabled: false};\n"
        "const elSnSave = {disabled: false};\nconst snStatus = [];\n"
        "function setSnStatus(t) { snStatus.push(t); }\n"
        "function disableStewardNotes() {}\nconst waiting = [];\n"
        "global.fetch = () => new Promise((resolve, reject) => {\n"
        "  if (waiting.length > 5) throw new Error('fetch unbounded');\n"
        "  waiting.push({resolve, reject}); });\n", 1)
    d = _node("L1", script)
    if not d:
        return
    check("L1 the case ran", not d.get("error"), str(d.get("error")))
    check("L1 (control) the first being's notes are shown once loaded",
          d.get("alpha") == {"text": "ALPHA NOTES", "disabled": False},
          json.dumps(d.get("alpha")))
    check("L1 at the switch the Steward-notes box is emptied at once and shows "
          "Loading — the first being's notes are not on screen under the "
          "second being's name (Kimi L1)",
          d.get("atSwitch") == {"text": "", "disabled": True, "status": "Loading…"},
          json.dumps(d.get("atSwitch")))
    check("L1 the second being's own notes then arrive",
          d.get("beta") == {"text": "BETA NOTES", "disabled": False},
          json.dumps(d.get("beta")))


# ── O2-06: a being with no saved voice is not spoken in the other's voice ──
def voice_choice_cases(page: str) -> None:
    script = _switch_script(page, (
        "function voiceKeyFor(",
        "function restoreVoiceProfileFor(",
    ), (), r"""
    store[voiceKeyFor('Alpha')] = 'first-voice';
    elProfile.value = 'first-voice';
    switchTo('Beta');
    out.betaNoSaved = elProfile.value;
    switchTo('Alpha');
    out.alphaBack = elProfile.value;
    store[voiceKeyFor('Beta')] = 'voice-no-longer-listed';
    switchTo('Beta');
    out.betaGone = elProfile.value;
    switchTo('Alpha');
    store[voiceKeyFor('Beta')] = 'second-voice';
    switchTo('Beta');
    out.betaOwn = elProfile.value;
    switchTo('Alpha');
    store[voiceKeyFor('Beta')] = '';
    switchTo('Beta');
    out.betaChoseNone = elProfile.value;
""", "O2-06")
    if not script:
        return
    script = script.replace(
        _SWITCH_ENV,
        _SWITCH_ENV + "const store = {};\n"
        "const localStorage = {getItem(k) { return k in store ? store[k] : null; }};\n"
        "const elProfile = {value: '', options: [{value: ''}, "
        "{value: 'first-voice'}, {value: 'second-voice'}]};\n"
        # Lounge on Piper (2026-10-12): the house names no default voice here,
        # so every O2-06 answer below is what it was. The default itself is
        # probes/probe_lounge_voice_default_units.py.
        "let loungeDefaultVoice = '';\n"
        "const document = {getElementById() { return null; }};\n"
        "function clearVoiceNote() {}\nfunction showVoiceNote() {}\n", 1)
    d = _node("O2-06", script)
    if not d:
        return
    check("O2-06 the case ran", not d.get("error"), str(d.get("error")))
    check("O2-06 a being with no saved voice gets (no voice), not the other being's",
          d.get("betaNoSaved") == "", json.dumps(d))
    check("O2-06 each being's own saved voice comes back",
          d.get("alphaBack") == "first-voice" and d.get("betaOwn") == "second-voice",
          json.dumps(d))
    check("O2-06 a saved voice that is no longer listed falls to (no voice)",
          d.get("betaGone") == "" and d.get("betaChoseNone") == "", json.dumps(d))


def main() -> int:
    page_path = PAGE
    if len(sys.argv) >= 3 and sys.argv[1] == "--page":
        page_path = Path(sys.argv[2])
    print("Probe — the Lounge page with two residents: each being keeps its own")
    page = page_path.read_text(encoding="utf-8")
    held_turn_cases(page)
    draft_cases(page)
    unsaved_cases(page)
    notice_cases(page)
    playback_cases(page)
    enqueue_cases(page)
    threshold_cases(page)
    notes_load_cases(page)
    voice_choice_cases(page)
    print()
    if _fails:
        print(f"FAIL — {_fails} check(s) failed")
        return 1
    print("PASS — what belongs to one being stays with that being")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
