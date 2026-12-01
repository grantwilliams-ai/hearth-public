#!/usr/bin/env python3
"""Probe — the Lounge page tells the truth about an unfinished model settlement
(integration review I4, 2026-10-09 — the page half).

Hermetic: reads index.html off disk and drives the page's OWN model-switch
functions under node against a small DOM / fetch stand-in. No server, no
network, no vault write.

The gap: POST /api/agent/model always answered ok:true, the page announced
"model now …" and cached the handle, and choosing that same model again then
returned locally (`if (newModel === oldModel) return;`) — so a being left with
its window or card temperature unsettled showed as fine and the one action
that finishes the settlement never reached the server. The route now answers
an unfinished settlement as a 500 with settlement_owed true and the part by
name (probes/probe_guarded_mutation_parity_units.py, section G); this probe
pins what the page does with it:

  S01-S06 static contract (the note's text size, its one repair action, the
          same-model early return no longer absolute, no raw wording)
  B01 a clean switch                -> "model now …", no note
  B02 the model changed, its window is owed -> the select STAYS on the new
      model, a plain note names the setting, "Finish settling" is offered,
      nothing says "Reverting"
  B03 "Finish settling"             -> the SAME model is sent to the server
      again; a settled answer removes the note
  B04 choosing the same model again -> reaches the server while owed; stays a
      local no-op when nothing is owed
  B05 a refused switch (busy)       -> the old error + revert, unchanged
  B06 the model did NOT change (the swap did not take) -> a failure, reverted
  B07 the record alone was not saved -> the note says so, same repair
  B08 the note belongs to its being -> hidden for another being, back again
  B09 a repair that is refused      -> says so, keeps the note and its button
  B10 a card temperature / a reasoning budget owed -> named in plain words
  B11 the outcome reader on shapeless answers
  B12 + S07 after a RELOAD: GET /api/agents flags the being
      (model_settle_owed), so the note and its repair are there from the
      first paint — the page no longer needs to have seen the switch itself

Behavioural cases run under node when a `node` binary is on PATH (dev-only,
not a declared dependency — the static cases still run without it).

Run:
    python probes/probe_lounge_model_settle_units.py [--page <file>]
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
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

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


def _block(src: str, marker: str) -> str | None:
    """One statement from the page: `marker` to the brace that closes it
    (brace-balanced — these functions hold no string with a lone brace), plus
    a trailing ');' / ';'. None when the page has no such statement."""
    i = src.find(marker)
    if i < 0:
        return None
    j = src.index("{", i)
    depth = 0
    for k in range(j, len(src)):
        if src[k] == "{":
            depth += 1
        elif src[k] == "}":
            depth -= 1
            if depth == 0:
                end = k + 1
                tail = src[end:end + 2]
                if tail == ");":
                    end += 2
                elif tail[:1] == ";":
                    end += 1
                return src[i:end]
    return None


def _css_rule(src: str, selector: str) -> str:
    m = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", src)
    return m.group(1) if m else ""


def _font_px(rule: str) -> int:
    m = re.search(r"font-size:\s*(\d+)px", rule)
    return int(m.group(1)) if m else 0


# A DOM / fetch / timer stand-in — just enough for the model row.
_PRELUDE = r"""
function mk(tag) {
  var n = { tag: tag, id: '', className: '', textContent: '', disabled: false,
            children: [], parent: null, attrs: {}, handlers: {} };
  n.appendChild = function (c) { c.parent = n; n.children.push(c); return c; };
  n.append = function () { for (var i = 0; i < arguments.length; i++) n.appendChild(arguments[i]); };
  n.remove = function () {
    if (!n.parent) return;
    n.parent.children = n.parent.children.filter(function (c) { return c !== n; });
    n.parent = null;
  };
  n.setAttribute = function (k, v) { n.attrs[k] = v; };
  n.addEventListener = function (t, fn) { (n.handlers[t] = n.handlers[t] || []).push(fn); };
  n.click = function () { return Promise.all((n.handlers.click || []).map(function (f) { return f(); })); };
  return n;
}
function walk(n, fn) { if (fn(n)) return n; for (var i = 0; i < n.children.length; i++) { var r = walk(n.children[i], fn); if (r) return r; } return null; }
var root = mk('body');
var modelRow = mk('div'); modelRow.id = 'model-row'; root.appendChild(modelRow);
globalThis.document = {
  createElement: mk,
  getElementById: function (id) { return walk(root, function (n) { return n.id === id; }); },
  querySelector: function (sel) {
    var m = /^#([\w-]+) (\w+)$/.exec(sel);
    if (!m) throw new Error('harness: unsupported selector ' + sel);
    var host = globalThis.document.getElementById(m[1]);
    return host ? walk(host, function (n) { return n !== host && n.tag === m[2]; }) : null;
  },
};
var timers = [], timerMs = [];
globalThis.setTimeout = function (fn, ms) { timers.push(fn); timerMs.push(ms); return timers.length; };
globalThis.clearTimeout = function (id) { if (id) timers[id - 1] = null; };
function flushTimers() { var t = timers; timers = []; t.forEach(function (f) { if (f) f(); }); }

var agents = [
  { name: 'settle-check', chat_model: 'api/old-model' },
  { name: 'other-being', chat_model: 'api/old-model' },
];
var selectedAgentId = 'settle-check';
function selectedAgent() { return agents.find(function (a) { return a.name === selectedAgentId; }) || null; }
var inFlight = false;
var modelErrorTimeout = null;
var cues = [];
function setCue(text, isError) { cues.push([text, !!isError]); }
var ctxReads = [];
function loadContextStatus(a) { ctxReads.push(a && a.name); }
function refreshFavToggle() {}
function modelLabelMap() {
  return new Map([['api/old-model', 'Old Model'], ['local/new-body', 'New Body 27B']]);
}
var elModel = mk('select'); elModel.value = 'api/old-model';
var confirms = [];
var confirmAnswer = true;
globalThis.window = { confirm: function (text) { confirms.push(text); return confirmAnswer; } };
var calls = [];
var script = [];
globalThis.fetch = async function (url, init) {
  calls.push({ url: url, body: init ? JSON.parse(init.body) : {} });
  var next = script.shift();
  if (!next) throw new Error('harness: unscripted fetch');
  if (next.during) next.during();
  if (next.reject) throw new TypeError('Failed to fetch');
  return { ok: next.status >= 200 && next.status < 300, status: next.status,
           json: async function () { if (next.bodyFail) throw new TypeError('body interrupted'); return next.body; } };
};
"""

_HARNESS = r"""
async function choose(value) {
  elModel.value = value;
  await Promise.all((elModel.handlers.change || []).map(function (f) { return f(); }));
}
// A button's click handler starts the switch without returning its promise:
// let every queued step (the scripted fetch, the awaits after it) finish.
function drain() { return new Promise(function (r) { setImmediate(r); }); }
async function press(btn) { await btn.click(); await drain(); await drain(); }
function note() { return document.getElementById('model-owed'); }
function noteText() { var n = note(); return n ? n.children[0].textContent : null; }
function noteButton() { return document.querySelector('#model-owed button'); }
function errorText() { var e = document.getElementById('model-error'); return e ? e.textContent : null; }
function lastCue() { return cues.length ? cues[cues.length - 1][0] : null; }
function reset() {
  agents.forEach(function (a) { a.chat_model = 'api/old-model'; a.model_owed = null; a.model_settle_owed = false; });
  selectedAgentId = 'settle-check'; inFlight = false; cues = []; calls = []; script = [];
  elModel.value = 'api/old-model'; flushTimers();
  var e = document.getElementById('model-error'); if (e) e.remove();
  syncModelOwed();
}
var OWED = function (part, extra) {
  var b = { status: 'error', being: 'settle-check', applied: false, settlement_owed: true,
            reason: part + '-failed (RegistryUnavailable)', part: part, model: 'local/new-body',
            model_before: 'api/old-model', model_after: 'local/new-body',
            detail: 'the model is set, but its window did not settle' };
  for (var k in (extra || {})) b[k] = extra[k];
  return { status: 500, body: b };
};
var OK = { status: 200, body: { ok: true, being: 'settle-check', model: 'local/new-body',
                                 manifest_recorded: true, context_window_after: 249000 } };
var BUSY = { status: 409, body: { error: 'agent_busy', message: 'agent is busy — try again after the current turn completes.' } };

(async function () {
  var out = {};
  var me = function () { return agents[0]; };

  reset(); script = [OK]; ctxReads.length = 0;
  await choose('local/new-body');
  out.b01 = { model: me().chat_model, cue: lastCue(), note: noteText(), error: errorText(), calls: calls.length };
  out.l11 = { afterSwitch: ctxReads.slice(), being: me().name };
  reset(); script = [BUSY]; ctxReads.length = 0;
  await choose('local/new-body');
  flushTimers();
  out.l11.afterRefusal = ctxReads.slice();

  reset(); script = [OWED('window')];
  await choose('local/new-body');
  flushTimers();
  out.b02 = { model: me().chat_model, select: elModel.value, note: noteText(),
              button: noteButton() ? noteButton().textContent : null,
              buttonDisabled: noteButton() ? noteButton().disabled : null,
              error: errorText(), cue: lastCue(), selectDisabled: elModel.disabled };

  script = [OK];
  await press(noteButton());
  out.b03 = { calls: calls.map(function (c) { return [c.url, c.body.being, c.body.model]; }),
              note: noteText(), cue: lastCue(), model: me().chat_model };

  reset(); script = [OWED('window'), OK];
  await choose('local/new-body');
  var before = calls.length;
  await choose('local/new-body');          // the same model again, while owed
  var afterOwed = calls.length;
  await choose('local/new-body');          // and again, now that it settled
  out.b04 = { sentWhileOwed: afterOwed - before, sentModel: calls[calls.length - 1].body.model,
              sentWhenSettled: calls.length - afterOwed, note: noteText() };

  reset(); script = [BUSY];
  await choose('local/new-body');
  var errShown = errorText();
  flushTimers();
  out.b05 = { model: me().chat_model, error: errShown, selectAfterRevert: elModel.value, note: noteText() };

  reset(); script = [OWED('swap', { reason: 'swap-failed (HandleMismatch)', model_after: 'api/old-model',
                                     message: 'the model did not change — choose it again to retry',
                                     detail: 'the model change did not take (swap-failed (HandleMismatch))' })];
  await choose('local/new-body');
  var errSwap = errorText();
  flushTimers();
  out.b06 = { model: me().chat_model, error: errSwap, selectAfterRevert: elModel.value, note: noteText() };

  reset(); script = [{ status: 200, body: { ok: true, being: 'settle-check', model: 'local/new-body',
                                             manifest_recorded: false, context_window_after: 249000 } }];
  await choose('local/new-body');
  out.b07 = { model: me().chat_model, note: noteText(), button: !!noteButton(), error: errorText() };

  reset(); script = [OWED('window')];
  await choose('local/new-body');
  selectedAgentId = 'other-being'; syncModelOwed();
  var hidden = noteText();
  selectedAgentId = 'settle-check'; syncModelOwed();
  out.b08 = { whileOther: hidden, back: noteText() };

  reset(); script = [OWED('window'), BUSY];
  await choose('local/new-body');
  await press(noteButton());
  out.b09 = { error: errorText(), note: noteText(), buttonDisabled: noteButton() ? noteButton().disabled : null,
              model: me().chat_model, sent: calls[calls.length - 1].body.model };
  flushTimers();
  out.b09.selectAfterTimer = elModel.value;

  reset(); script = [OWED('temperature')];
  await choose('local/new-body');
  var t = noteText();
  reset(); script = [OWED('reasoning')];
  await choose('local/new-body');
  out.b10 = { temperature: t, reasoning: noteText() };

  // B12 — a reload: the page knows only what GET /api/agents says. A row
  // flagged model_settle_owed shows the note (no part named) and the repair.
  reset();
  agents[0].chat_model = 'local/new-body'; agents[0].model_settle_owed = true;
  seedModelOwed(agents);
  elModel.value = 'local/new-body'; syncModelOwed();
  var loadText = noteText();
  var otherOwed = agents[1].model_owed || null;
  script = [OK];
  await press(noteButton());
  out.b12 = { text: loadText, other: otherOwed, sent: calls.map(function (c) { return c.body.model; }),
              noteAfter: noteText(), cue: lastCue() };

  reset(); script = [OWED('window')];
  await choose('local/new-body');
  script = [{status: 200, body: {ok: true, repair_superseded: true,
                               model: 'api/old-model', settlement_owed: false}}];
  await press(noteButton());
  out.b13 = {repair: calls[calls.length - 1].body.repair, model: me().chat_model,
             select: elModel.value, note: noteText()};

  reset(); script = [OWED('settings', {model_after: 'local/new-body'})];
  await choose('local/new-body'); flushTimers();
  out.b14 = {model: me().chat_model, select: elModel.value, error: errorText(), note: noteText()};
  reset(); script = [{status: 500, body: {model_state_unknown: true, settlement_owed: true,
                                        model_after: null, detail: 'Model state is unknown — refresh to check it.'}}];
  await choose('local/new-body'); flushTimers();
  out.b15 = {model: me().chat_model, select: elModel.value, note: noteText(),
             button: noteButton() ? noteButton().textContent : null};
  script = [{status: 200, body: [{name: 'settle-check', chat_model: 'local/new-body', model_settle_owed: true}]}];
  await press(noteButton());
  out.b16 = {model: me().chat_model, select: elModel.value, note: noteText(),
             button: noteButton() ? noteButton().textContent : null, url: calls[calls.length-1].url};

  for (const failure of ['reject', 'bodyFail']) {
    reset();
    // Server has independently finished its mutation; only the answer is lost.
    script = [{status: 200, [failure]: true}];
    await choose('local/new-body'); flushTimers();
    const unknown = {model: me().chat_model, select: elModel.value, error: errorText(),
                     note: noteText(), button: noteButton() ? noteButton().textContent : null};
    script = [{status: 200, body: [{name: 'settle-check', chat_model: 'local/new-body', model_settle_owed: false}]}];
    if (noteButton()) await press(noteButton());
    out[failure] = {unknown, model: me().chat_model, select: elModel.value,
                    note: noteText(), url: calls[calls.length - 1].url};
  }

  // O4-05 (Lounge half): the server changed nothing and asks first.
  var ASK = { status: 200, body: { ok: false, needs_confirm: true, being: 'settle-check',
                                   window_warning: 'WARNING-SENTENCE' } };
  reset(); confirms = []; confirmAnswer = true; script = [ASK, OK];
  await choose('local/new-body');
  out.b18 = { model: me().chat_model, select: elModel.value, cue: lastCue(), confirms: confirms.slice(),
              asks: calls.map(function (c) { return c.body.ask_first; }),
              models: calls.map(function (c) { return c.body.model; }),
              note: noteText(), error: errorText(), selectDisabled: elModel.disabled };

  reset(); confirms = []; confirmAnswer = false; script = [ASK];
  await choose('local/new-body'); flushTimers();
  out.b19 = { model: me().chat_model, select: elModel.value, cue: lastCue(), confirms: confirms.length,
              calls: calls.length, note: noteText(), error: errorText(), selectDisabled: elModel.disabled };

  reset(); confirms = []; confirmAnswer = true;
  script = [{ status: 200, body: ASK.body, during: function () { selectedAgentId = 'other-being'; elModel.value = 'api/old-model'; } }];
  await choose('local/new-body');
  out.b20 = { confirms: confirms.length, calls: calls.length, model: me().chat_model,
              otherSelect: elModel.value };

  reset(); confirms = []; confirmAnswer = true;
  script = [{ status: 200, body: ASK.body, during: function () { inFlight = true; } }];
  await choose('local/new-body');
  out.b21 = { confirms: confirms.length, calls: calls.length, model: me().chat_model,
              select: elModel.value, cue: cues[cues.length - 1] };

  // Kimi L3: a refused switch whose answer arrives after the Steward has
  // moved to another being.
  reset();
  script = [{ status: 409, body: BUSY.body,
              during: function () { selectedAgentId = 'other-being'; elModel.value = 'api/old-model'; cues = []; } }];
  await choose('local/new-body');
  out.b23 = { error: errorText(), cues: cues.slice(), model: me().chat_model,
              owed: me().model_owed || null, selectDisabled: elModel.disabled };
  flushTimers();
  out.b23.otherSelect = elModel.value;

  // Kimi M2 (page half): a refusal with a reason stays long enough to read.
  var HELD = { status: 409, body: { error: 'model_switch_held',
    message: "settle-check's autonomous day is running, so its model cannot be changed now. " +
             "Stop the day from the Orchestra, or wait for it to end (a stopped day still has " +
             "its closing turn to finish)" } };
  reset(); timerMs = []; script = [BUSY];
  await choose('local/new-body');
  var shortMs = timerMs[timerMs.length - 1]; flushTimers();
  reset(); timerMs = []; script = [HELD];
  await choose('local/new-body');
  out.b24 = { error: errorText(), ms: timerMs[timerMs.length - 1], shortMs: shortMs,
              model: me().chat_model };
  flushTimers();
  out.b24.selectAfterTimer = elModel.value; out.b24.errorAfterTimer = errorText();

  reset(); confirms = []; script = [OWED('window'), OK];
  await choose('local/new-body');
  await press(noteButton());
  out.b22 = { asks: calls.map(function (c) { return c.body.ask_first; }), confirms: confirms.length };
  confirmAnswer = true;

  // The pure classifier, on shapes the page must never trip over.
  out.pure = [
    modelSwitchOutcome(false, 500, null, 'm'), modelSwitchOutcome(false, 502, 'text', 'm'),
    modelSwitchOutcome(false, 500, { settlement_owed: 'yes', part: 'window' }, 'm'),
    modelSwitchOutcome(true, 200, {}, 'm'),
  ];
  console.log(JSON.stringify(out));
})();
"""

_PAGE_PARTS = (
    "function modelSwitchOutcome(",
    "const MODEL_OWED_WORDS =",
    "function modelOwedText(",
    "function clearModelError(",
    "function syncModelOwed(",
    "async function applyModelSwitch(",
    "function seedModelOwed(",
    "elModel.addEventListener('change', async () => {",
    "async function refreshModelState(",
)


def _run_node(parts: list[str], harness: str = _HARNESS) -> dict | None:
    node = shutil.which("node")
    if not node:
        return None
    work = Path(tempfile.mkdtemp(prefix="hearth-lounge-settle-"))
    try:
        script = work / "lounge_settle.js"
        script.write_text(_PRELUDE + "\n".join(parts) + harness, encoding="utf-8")
        proc = subprocess.run([node, str(script)], capture_output=True, text=True,
                              timeout=60)
        if proc.returncode != 0:
            return {"_error": proc.stderr.strip()[-600:]}
        return json.loads(proc.stdout.strip().splitlines()[-1])
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main() -> int:
    page_path = PAGE
    if len(sys.argv) >= 3 and sys.argv[1] == "--page":
        page_path = Path(sys.argv[2])
    print("Probe — the Lounge model switch and an unfinished settlement (I4)")
    page = page_path.read_text(encoding="utf-8")
    parts = [_block(page, m) for m in _PAGE_PARTS]
    missing = [m for m, p in zip(_PAGE_PARTS, parts) if p is None]

    # ── static contract ────────────────────────────────────────────────────
    check("S01 the page has the outcome reader, the note and the shared "
          "switch function", not missing, f"missing={missing}")
    listener = parts[7] or ""
    check("S02 the same-model early return is no longer absolute: it consults "
          "the owed state first",
          "model_owed" in listener
          and "if (newModel === oldModel) return;" not in listener,
          listener[-420:])
    note_fn = parts[4] or ""
    check("S03 the note offers ONE action, 'Finish settling', which sends the "
          "being's current owed model through the same switch function",
          note_fn.count("createElement('button')") == 1
          and "'Finish settling'" in note_fn
          and "applyModelSwitch(a, a.model_owed.model" in note_fn, note_fn[:300])
    rule, btn_rule = _css_rule(page, ".model-owed"), _css_rule(page, ".model-owed button")
    check("S04 the note and its button are at the 16px floor, in full ink "
          "(AGENTS.md §2.14)",
          _font_px(rule) >= 16 and _font_px(btn_rule) >= 16
          and "var(--ink)" in rule and "var(--ink)" in btn_rule
          and "opacity" not in rule,
          f"note={rule.strip()!r} button={btn_rule.strip()!r}")
    text_fn = parts[2] or ""
    check("S05 the note names the model by its menu label and never prints "
          "the server's reason code",
          "modelLabelMap()" in text_fn and "reason" not in text_fn
          and "reason" not in note_fn, text_fn)
    populate = _block(page, "function populateModelSelect(") or ""
    check("S06 the note is re-drawn whenever the model row is (it follows the "
          "selected being)", "syncModelOwed()" in populate)

    # ── behavioural: the page's own functions under node ───────────────────
    if missing:
        print("  SKIP  B01-B10 — the page has no settlement-aware switch to drive")
        print()
        print(f"FAIL — {_fails} check(s) failed")
        return 1
    data = _run_node([p for p in parts if p])
    if data is None:
        print("  SKIP  B01-B10 behavioural cases — no `node` on PATH "
              "(dev-only; install with: .venv/bin/pip install nodejs-bin)")
        print()
        if _fails:
            print(f"FAIL — {_fails} check(s) failed")
            return 1
        print("PASS — static contract holds (behavioural cases skipped)")
        return 0
    if "_error" in data:
        check("B00 the page's model-switch code runs under the harness", False,
              data["_error"])
        print()
        print(f"FAIL — {_fails} check(s) failed")
        return 1

    NEW, OLD = "local/new-body", "api/old-model"
    b = data["b13"]
    check("B13 stale repair identifies itself, accepts current model, clears obsolete note",
          b.get("repair") is True and b["model"] == OLD and b["select"] == OLD
          and b["note"] is None, json.dumps(b))
    b = data["b14"]
    check("B14 interrupted landed swap keeps actual model and owed note",
          b["model"] == NEW and b["select"] == NEW and b["error"] is None
          and b["note"] is not None, json.dumps(b))
    b = data["b15"]
    check("B15 unknown model state offers Refresh with no cached model claimed",
          b["model"] is None and b["select"] == "" and b["button"] == "Refresh"
          and "unknown" in (b["note"] or "").lower(), json.dumps(b))
    b = data["b16"]
    check("B16 Refresh reconciles actual state with GET, then offers safe repair",
          b["model"] == NEW and b["select"] == NEW and b["url"] == '/api/agents?reconcile_model=settle-check'
          and b["button"] == 'Finish settling' and b["note"] is not None, json.dumps(b))
    for failure in ("reject", "bodyFail"):
        b = data[failure]
        u = b["unknown"]
        check(f"B17 {failure}: lost answer is unknown, GET reconciles independently completed swap",
              u["model"] is None and u["select"] == "" and u["error"] is None
              and u["button"] == "Refresh" and "unknown" in (u["note"] or "").lower()
              and b["model"] == NEW and b["select"] == NEW
              and b["url"] == "/api/agents?reconcile_model=settle-check" and b["note"] is None, json.dumps(b))
    b = data["b18"]
    check("B18 the server asks first: a plain confirm shows the warning, and "
          "'yes' sends the switch again without asking",
          b["confirms"] == ["WARNING-SENTENCE\n\nSwitch anyway?"]
          and b["asks"] == [True, False] and b["models"] == [NEW, NEW]
          and b["model"] == NEW and b["select"] == NEW
          and b["cue"] == f"model now {NEW}" and b["note"] is None
          and b["error"] is None and b["selectDisabled"] is False, json.dumps(b))
    b = data["b19"]
    check("B19 'no' leaves the being on its model: the select goes back, "
          "nothing more is sent, and nothing claims a failure",
          b == {"model": OLD, "select": OLD, "cue": "", "confirms": 1,
                "calls": 1, "note": None, "error": None,
                "selectDisabled": False}, json.dumps(b))
    b = data["b20"]
    check("B20 another being on screen when the answer comes: no question, "
          "no switch, the other being's select untouched",
          b == {"confirms": 0, "calls": 1, "model": OLD, "otherSelect": OLD},
          json.dumps(b))
    b = data["b24"]
    check("B24 a refused switch that gives a reason (a day is running) shows "
          "the whole reason and keeps it on screen long enough to read — "
          "longer than a short refusal, ten seconds or more, never past "
          "fifteen — then puts the select back; the being's model is "
          "unchanged (Kimi M2)",
          "autonomous day is running" in (b.get("error") or "")
          and "closing turn to finish" in (b.get("error") or "")
          and 10000 <= b["ms"] <= 15000 and 2500 <= b["shortMs"] < b["ms"]
          and b["model"] == OLD and b["selectAfterTimer"] == OLD
          and b["errorAfterTimer"] is None, json.dumps(b))
    b = data["b23"]
    check("B23 a refused switch answering after the Steward moved to another "
          "being writes nothing into that being's model row — no 'Model "
          "switch failed' line, no cue — and the first being's own record is "
          "unchanged (Kimi L3)",
          b == {"error": None, "cues": [], "model": OLD, "owed": None,
                "selectDisabled": False, "otherSelect": OLD}, json.dumps(b))
    b = data["b21"]
    check("B21 a turn began meanwhile: no question, no switch, the select "
          "goes back and the page says why",
          b["confirms"] == 0 and b["calls"] == 1 and b["model"] == OLD
          and b["select"] == OLD
          and b["cue"] == ["cannot change model while a turn is in flight", True],
          json.dumps(b))
    b = data["b22"]
    check("B22 a fresh choice asks first; 'Finish settling' (a repair) never does",
          b == {"asks": [True, False], "confirms": 0}, json.dumps(b))
    b = data["b01"]
    check("B01 a clean switch: 'model now …', one request, no note, no error",
          b == {"model": NEW, "cue": f"model now {NEW}", "note": None,
                "error": None, "calls": 1}, json.dumps(b))
    b = data["l11"]
    check("L-L11 a switch that took re-reads that being's window once; a refused "
          "switch re-reads nothing",
          b["afterSwitch"] == [b["being"]] and b["afterRefusal"] == [], json.dumps(b))
    b = data["b02"]
    check("B02 the model changed and its window is owed: the select STAYS on "
          "the new model and a plain note says which setting",
          b["model"] == NEW and b["select"] == NEW
          and b["note"] == ("Model changed to New Body 27B, but its context "
                            "window is not settled yet."), json.dumps(b))
    check("B02 … with 'Finish settling' offered and enabled, and nothing "
          "claiming the switch failed or was reverted",
          b["button"] == "Finish settling" and b["buttonDisabled"] is False
          and b["error"] is None and b["cue"] == ""
          and b["selectDisabled"] is False, json.dumps(b))
    b = data["b03"]
    check("B03 'Finish settling' sends the SAME model to the server again; "
          "the settled answer removes the note",
          b["calls"] == [["/api/agent/model", "settle-check", NEW],
                         ["/api/agent/model", "settle-check", NEW]]
          and b["note"] is None and b["cue"] == f"model now {NEW}"
          and b["model"] == NEW, json.dumps(b))
    b = data["b04"]
    check("B04 choosing the same model again reaches the server while its "
          "settlement is owed, and is a local no-op once nothing is owed",
          b == {"sentWhileOwed": 1, "sentModel": NEW, "sentWhenSettled": 0,
                "note": None}, json.dumps(b))
    b = data["b05"]
    check("B05 a refused switch keeps the old behaviour: the error names the "
          "refusal and the select goes back",
          b["model"] == OLD and b["selectAfterRevert"] == OLD
          and b["note"] is None
          and (b["error"] or "").startswith("Model switch failed — agent is busy")
          and (b["error"] or "").endswith("Reverting."), json.dumps(b))
    b = data["b06"]
    check("B06 the model did NOT change (the swap did not take): a failure in "
          "the server's plain words (no reason code), reverted — never the "
          "'changed' note",
          b["model"] == OLD and b["selectAfterRevert"] == OLD
          and b["note"] is None
          and b["error"] == ("Model switch failed — the model did not change "
                             "— choose it again to retry. Reverting."),
          json.dumps(b))
    b = data["b07"]
    check("B07 the record alone was not saved: the note says so and offers "
          "the same repair",
          b["model"] == NEW and b["button"] is True and b["error"] is None
          and b["note"] == ("Model changed to New Body 27B, but the change "
                            "was not saved in its settings file yet."),
          json.dumps(b))
    b = data["b08"]
    check("B08 the note belongs to its being: hidden while another being is "
          "shown, back when this one is",
          b["whileOther"] is None
          and (b["back"] or "").startswith("Model changed to New Body 27B"),
          json.dumps(b))
    b = data["b09"]
    check("B09 a repair that is refused says so, changes nothing and keeps "
          "the note with a working button",
          (b["error"] or "").startswith("Could not finish settling — agent is busy")
          and "Reverting" not in (b["error"] or "")
          and (b["note"] or "").startswith("Model changed to New Body 27B")
          and b["buttonDisabled"] is False and b["model"] == NEW
          and b["sent"] == NEW and b["selectAfterTimer"] == NEW, json.dumps(b))
    b = data["b10"]
    check("B10 a card temperature and a reasoning budget are named in plain "
          "words",
          b == {"temperature": ("Model changed to New Body 27B, but its "
                                "temperature setting is not settled yet."),
                "reasoning": ("Model changed to New Body 27B, but its "
                              "reasoning budget is not settled yet.")},
          json.dumps(b))
    b = data["b12"]
    check("B12 after a reload the note is there from the first paint for a "
          "being the server lists as still owed (and only for it), and its "
          "button sends the being's current model; a settled answer clears it",
          b == {"text": ("New Body 27B is the model now, but its settings "
                         "are not fully settled yet."),
                "other": None, "sent": [NEW], "noteAfter": None,
                "cue": f"model now {NEW}"}, json.dumps(b))
    loader = _block(page, "async function loadAgents(") or ""
    check("S07 the list load seeds that note (the loader calls the seeding "
          "function before the first paint)", "seedModelOwed(agents)" in loader)
    p = data["pure"]
    check("B11 the outcome reader never trips on a shapeless answer: no body, "
          "a text body and a non-boolean flag are failures; an empty 200 is "
          "the requested model",
          [x["kind"] for x in p] == ["failed", "failed", "failed", "ok"]
          and p[0]["message"] == "HTTP 500" and p[3]["model"] == "m",
          json.dumps(p))

    print()
    if _fails:
        print(f"FAIL — {_fails} check(s) failed")
        return 1
    print("PASS — the Lounge says when a model's settings are not settled, "
          "and keeps the repair")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
