#!/usr/bin/env python3
"""Probe — the Threshold page's one card: what a station HOLDS is shown before
anything is written, and never lost by default (2026-10-09).

Hermetic: reads transporter/transporter-console.html off disk and drives its
embedded script under node against a small DOM and a SCRIPTED Threshold API
(an in-memory fake of /api/transporter and /api/models). No server, no
network, no station on disk, no Letta, no vault write.

The trap (found by reading the page, confirmed here): the saved "Model to live
on" was loaded into the selector only when the Steward clicked a resume chip or
arrived by a #station= link. If he TYPED the name of a station that already
existed, the selector stayed at "Local default", and pressing "Bring <name>
home" sent DELETE …/target-model — wiping the saved model AND its saved window
(GPT-4o at 110,000, set days before the crossing) without a word. The being
would have crossed on the local default.

The rule now: the page loads what an existing station holds into the selector
on EVERY path that adopts it — a chip, a link, a typed name, and (as the last
guard) the run itself — and what the selector shows is written back only when
the Steward has changed it after that. An untouched selector never overwrites
and never deletes. The saved model and window are said in plain words wherever
the card names the station.

Behavioural cases run under node when a `node` binary is on PATH — node is a
dev-only convenience here (the probe_orchestra_console_units pattern), NOT a
declared dependency, so without it the static cases still run and this probe
still reports honestly. ONLY a missing node skips: a script node cannot run (a
syntax error, a throw) is a FAILED case.

  S01 the old load-on-resume-only helper is gone; the name field schedules the
      same adoption the chip and the link use
  S02 the run reads what the station holds before it may write, and the only
      DELETE on the page sits behind the "changed by the Steward" check
  A01 a TYPED name adopts the station: the selector shows the saved model, the
      line under the name says model + window in plain words, and pressing the
      button writes NOTHING — the being still arrives on GPT-4o at 110,000
  A02 a deliberate change to "Local default" on a station whose saved model
      the page has shown DOES remove it (one DELETE), and the card re-shapes
  A03 the last guard: the page could not show the saved choice (its read
      failed), the Steward touched nothing and pressed — the run shows it,
      writes nothing, and goes on
  A04 the same, but the Steward HAD picked a model himself: the run stops,
      shows what the station holds, changes nothing; the next press goes on
  A05 a resume chip and a #station= link adopt the same way; every chip says
      what its station holds
  A06 a deliberate change of model is saved (one PUT) and re-shapes
  A07 a saved model that has left the list: the selector cannot show it, the
      note says so, and an untouched press does NOT delete it
  A08 a NEW station still saves the model the Steward picked
  A09 leaving an adopted station for a new name drops ITS saved model from the
      selector (unless the Steward changed it — then it is his choice)
  A10 the same at the press itself: controls still showing another station's
      saved model and window (the name was changed while a run was under way)
      are not a choice for a new station — it gets no target written

Every saved change re-shapes (2026-10-09). The card kept one set of "steps run
in this page session" and re-ran emit / trust-check / rehearse after a changed
model only while they were NOT yet in that set — so the FIRST change in a
session re-shaped the warm-start and every later one did not: the Steward
could change the model again at the pause, press, and reach the typed gate
with a warm-start still sized for the model before:
  R01 a second and a third change of model in one page session each re-run
      emit, trust-check and rehearse
  R02 a press with nothing changed re-runs nothing, before and after

The "Window (tokens)" field (2026-10-09) — the window to live at on the chosen
model, optional, beside the selector. Empty = the derived window. The page
does no window arithmetic: every number, refusal and warning it shows is the
server's own answer (GET …/target-model?handle=&window=), and the scripted API
here serves the REAL router's answers, fetched from the router itself:
  W01 the field exists, labelled "Window (tokens)", a plain text input with a
      numeric keypad hint, described by its hint line; no inline small text
  W02 no model chosen: the field is off and says why
  W03 a model, the field empty: "Leave empty for the derived window: 96,000
      tokens." — asked of the server once, with no window
  W04 a good value (110000): "Window at arrival: 110,000 tokens. The derived
      window is 96,000." — nothing refused, nothing warned, the button armed
  W05 too small (2000): the server's own refusal, word for word; the button is
      off until the field is cleared
  W06 too large (118000): the server's own warning, word for word; never a
      refusal — the button stays armed. Above the model's maximum (150000):
      the window it lands on and both of the plan's sentences
  W07 not a whole number ("110k", "1.5", "110,00", …): the page says so, the
      button is off, and nothing is asked or sent; "110,000" reads as 110000
  W08 saving sends the window WITH the model: PUT {handle, window: 110000}
      for a new station, and the pause says the saved window
  W09 adoption fills the field with the station's saved window; a change of
      model empties it; back on the saved model it returns
  W10 a change of the window alone is saved (PUT with the new window) and
      re-shapes the warm-start
  W11 clearing the field sends NO window (PUT {handle} only) — the saved
      window is removed and the pause says the derived window
  W12 the one card's pause and the stage-by-stage move-in plan say the arrival
      window in the same words, saved, derived or unknown
  W13 the registry cannot be read: no number is invented; the server's
      sentence is shown
  W14 the last backstop: the page could not ask, the Steward pressed with a
      window the server refuses — nothing is saved and the stop says the
      server's sentence
  W15 the page holds none of the server's window numbers and never says "the
      model's default"
  W16 the last guard (A04) counts the window too: the same model the station
      holds but the Steward's own window, on a station the page could not
      show — stop, show the saved window, change nothing
  W17 a saved model the selector cannot show: the field is off and says the
      saved window stays as it is
  W18 the gate never outlives what it states: a window typed (or a model
      picked) AT the pause takes the typed-phrase gate away until the button
      is pressed again — the move-in can never cross on a saved setting the
      controls no longer show
  (Each refusal or warning line opens with its kind in words — "Refused:" /
  "Warning:" — in full-strength text; it never depends on its colour.)
  T01 self-test: the same script with a synthetic throw makes this probe fail

Run:
    python probes/probe_threshold_console_units.py
"""
from __future__ import annotations

import contextlib
import io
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
CONSOLE = REPO / "transporter" / "transporter-console.html"

GPT = "openai/gpt-4o-2024-11-20"
SONNET = "anthropic/claude-sonnet-4-6"
PRUNED = "openai/pruned-model"

_fails = 0


def check(label: str, cond: bool, detail: str = "") -> None:
    global _fails
    if not cond:
        _fails += 1
    print(f"  {'PASS' if cond else 'FAIL'}  {label}"
          + (f"  — {detail}" if detail and not cond else ""))


def _script_block(html: str) -> str:
    """The page's single embedded <script> body."""
    out, keep = [], False
    for line in html.splitlines():
        if line.strip() == "<script>":
            keep = True
            continue
        if line.strip() == "</script>":
            keep = False
            continue
        if keep:
            out.append(line)
    return "\n".join(out)


# ── the DOM + the scripted Threshold API (runs BEFORE the page's script) ────
_PRELUDE = r"""
const __real = { setTimeout: globalThis.setTimeout };
const __SCENARIO = process.argv[2];
const __FIX = JSON.parse(require("fs").readFileSync(process.argv[3], "utf8"));
const GPT = __FIX.GPT, SONNET = __FIX.SONNET, PRUNED = __FIX.PRUNED;

class __ClassList {
  constructor(el) { this.el = el; }
  _set() { return new Set(String(this.el.className || "").split(/\s+/).filter(Boolean)); }
  _put(s) { this.el.className = Array.from(s).join(" "); }
  add(...cs) { const s = this._set(); cs.forEach(c => s.add(c)); this._put(s); }
  remove(...cs) { const s = this._set(); cs.forEach(c => s.delete(c)); this._put(s); }
  toggle(c, force) {
    const s = this._set();
    const on = force === undefined ? !s.has(c) : !!force;
    if (on) s.add(c); else s.delete(c);
    this._put(s);
    return on;
  }
  contains(c) { return this._set().has(c); }
}
function __unesc(s) {
  return s.replace(/&quot;/g, '"').replace(/&lt;/g, "<").replace(/&gt;/g, ">")
          .replace(/&amp;/g, "&");
}
class __El {
  constructor(tag, id) {
    this.tagName = String(tag || "div").toUpperCase();
    this.id = id || "";
    this.children = []; this._text = ""; this._html = ""; this._value = "";
    this._options = null; this.style = {}; this.attrs = {};
    this.disabled = false; this.className = ""; this.placeholder = "";
    this.files = []; this.type = "";
    this.classList = new __ClassList(this);
    this.onclick = null; this.oninput = null; this.onchange = null;
  }
  get value() { return this._value; }
  set value(v) {
    v = String(v == null ? "" : v);
    // A <select> only takes a value one of its options carries.
    this._value = (this._options && !this._options.includes(v)) ? "" : v;
    // As a real file input: an emptied value lets go of the picked file.
    if (v === "" && this.files && this.files.length) this.files = [];
  }
  get textContent() {
    return this._text + this.children.map(
      c => (typeof c === "string") ? c : c.textContent).join("");
  }
  set textContent(v) {
    this._text = String(v == null ? "" : v); this.children = []; this._html = "";
  }
  get innerHTML() { return this._html; }
  set innerHTML(v) {
    this._html = String(v); this._text = ""; this.children = [];
    const opts = []; const re = /<option value="([^"]*)"/g; let m;
    while ((m = re.exec(this._html))) opts.push(__unesc(m[1]));
    if (opts.length) { this._options = opts; this._value = opts[0]; }
  }
  appendChild(c) {
    this.children.push(c);
    if (c && c.tagName === "OPTION" && this._options) { c.parent = this; this._options.push(String(c.value)); }
    return c;
  }
  remove() {
    const p = this.parent; if (!p) return;
    p.children = p.children.filter(x => x !== this);
    if (p._options) { const i = p._options.indexOf(String(this.value)); if (i >= 0) p._options.splice(i, 1); }
    if (p._value === String(this.value)) p._value = "";
    this.parent = null;
  }
  append(...cs) { cs.forEach(c => this.children.push(c)); }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return (k in this.attrs) ? this.attrs[k] : null; }
  removeAttribute(k) { delete this.attrs[k]; }
  querySelector() { return new __El("x"); }
  querySelectorAll() { return []; }
  focus() {}
  scrollIntoView() {}
}
const __els = new Map();
globalThis.document = {
  getElementById(id) {
    if (!__els.has(id)) __els.set(id, new __El("div", id));
    return __els.get(id);
  },
  createElement(tag) { return new __El(tag); },
  querySelectorAll() { return []; },
  body: new __El("body"),
};
globalThis.window = globalThis;
globalThis.scrollTo = () => {};
globalThis.location = { hash: "" };
globalThis.history = { replaceState() {} };
// Debounces fire on the next tick; tickers never fire.
globalThis.setTimeout = (fn, ms, ...a) => __real.setTimeout(fn, 0, ...a);
globalThis.setInterval = () => 0;
globalThis.clearInterval = () => {};

/* ── the scripted Threshold API ───────────────────────────────────────── */
const __held = [];
function __hold(match) {
  const h = { match, waiting: false, release: null };
  __held.push(h); return h;
}
const __server = { log: [], stations: {}, failOnce: {},
                   // names whose model registry "cannot be read" right now
                   registryDown: new Set(),
                   // true: every preview request fails (the page cannot ask)
                   previewsFail: false,
                   models: { api_models: [{ label: "GPT-4o (2024-11-20)", value: GPT },
                                          { label: "Sonnet 4.6", value: SONNET }],
                             local_models: [{ label: "Mistral Small 24B",
                                              value: "ollama/mistral-small:24b" }] } };
function __previews(name) {
  return __server.registryDown.has(name) ? __FIX.previews_down
    : (__server.stations[name] || {}).donor ? __FIX.previews_donor : __FIX.previews;
}
let __shaN = 0;
function __sha() { __shaN += 1; return String(__shaN).padStart(2, "0").repeat(32); }
function __pass(prefix, sha) {
  return { name: `${prefix}-2026100${__shaN}T000000Z.json`,
           data: { ok: true, verdict: "pass", warmstart_sha256: sha } };
}
function __station(name, done, saved) {
  const st = { name, saved: saved || null, source: [], parsed: false,
               donor: false, sha: null, reports: [] };
  if (done) {
    st.source = [{ name: "export.json", bytes: 1234, sha256: "5".repeat(64) }];
    st.parsed = true; st.donor = true; st.sha = __sha();
    st.reports = [__pass("trust", st.sha), __pass("rehearse", st.sha)];
    st.reports.push({ name: "emit-20261009T000000Z.json", data: __emitFacts(st) });
  }
  __server.stations[name] = st;
  return st;
}
function __status(name) {
  const st = __server.stations[name];
  return {
    being: name,
    folders: { source: st.source,
               donor: st.donor ? [{ name: "fresh.af", bytes: 10, sha256: "d".repeat(64) }] : [],
               out: st.sha ? [{ name: `${name}-warmstart.af`, bytes: 10, sha256: st.sha }] : [],
               intermediate: [], blocks: [], reports: [] },
    blocks: { persona: { chars: 0, limit: 2000, state: "empty → donor placeholder" },
              human: { chars: 0, limit: 2000, state: "empty → donor placeholder" } },
    intermediate: st.parsed
      ? { present: true, valid: true, violations: 0, turns: 12, window: 30,
          remainder: "present-not-in-context",
          ...(st.interExtra || {}),
          ...(st.parsedFrom ? { export: st.parsedFrom } : {}),
          ...(st.sinceParse ? { exports_since_parse: st.sinceParse } : {}) }
      : { present: false },
    donor_present: st.donor, warmstart_present: !!st.sha, busy_step: null,
    target_model: st.saved ? st.saved.handle : null,
    message_ceiling: 20000, over_message_ceiling: !!(st.tooLong && st.parsed),
  };
}
function __savedBody(st) {
  const s = st.saved;
  const out = { target_model: s ? s.handle : null,
                is_api: s ? (s.handle === GPT || s.handle === SONNET) : null };
  if (s && s.window) out.window = s.window;
  if (s && s.summarizer) out.summarizer = s.summarizer;
  return out;
}
function __previewKey(handle, window) { return handle + "|" + (window == null ? "" : window); }
function __emitFacts(st) {
  const s = st.saved;
  const pv = s ? __FIX.previews_donor[__previewKey(s.handle, s.window)] : null;
  return { target_model: s ? s.handle : null,
           live_budget_tokens: pv && pv.kind !== "local" ? Math.floor(pv.arrival_window / 2) : null };
}
function __reportHistory(st) {
  return st.reports.slice().sort((a, b) => b.name.localeCompare(a.name)).slice(0, 20);
}
function __plan(name) {
  const st = __server.stations[name];
  const s = st.saved;
  const listed = s && __server.models && [...__server.models.api_models,
    ...__server.models.local_models].some(m => m.value === s.handle);
  const pv = (s && listed)
    ? (__previews(name)[__previewKey(s.handle, s.window)] || {}) : null;
  return {
    being: name, step: "move-in", ready: true, problems: [],
    confirm_phrase_required: `MOVE IN ${name}`,
    warnings: pv ? (pv.warnings || [])
      : s && s.handle ? [`target model '${s.handle}' is no longer on the curated model list — move-in would arrive on the local default; re-save the target first`]
      : [],
    ...(s && s.summarizer ? {summarizer: s.summarizer} : {}),
    target_model: pv ? s.handle : null,
    window_source: pv ? (s.window ? "saved" : "derived") : null,
    fit: Object.assign({ live_tail_tokens_est: 4200, live_messages: 13,
           window_after: pv ? pv.arrival_window : 32768, fits: true },
           st.fitExtra || {}),
  };
}
function __respond(status, body) {
  return { ok: status >= 200 && status < 300, status,
           statusText: "status " + status, json: async () => body };
}
function __route(method, path, q, body) {
  if (path === "/api/models")
    return __server.models ? __respond(200, __server.models)
                           : __respond(500, { detail: "model list down" });
  const T = "/api/transporter";
  if (!path.startsWith(T)) return __respond(404, { detail: "not served" });
  const p = path.slice(T.length);
  if (p === "/stations" && method === "GET")
    return __respond(200, { stations: Object.keys(__server.stations).map(n => {
      const s = __status(n);
      return { being: n, source_files: s.folders.source.length,
               intermediate: s.intermediate, blocks: {},
               donor_present: s.donor_present,
               warmstart_present: s.warmstart_present, busy_step: null };
    }) });
  if (p === "/stations/create" && method === "POST") {
    if (__server.stations[body.being])
      return __respond(409, { detail: "station already exists" });
    __station(body.being, false, null);
    return __respond(200, { ok: true, being: body.being,
                            status: __status(body.being) });
  }
  const m = p.match(/^\/stations\/([a-z0-9-]+)(\/.*)?$/);
  if (!m) return __respond(404, { detail: "no route" });
  const name = m[1], rest = m[2] || "";
  const st = __server.stations[name];
  if (rest === "/target-model" && method === "GET" && ("handle" in q)) {
    if (__server.previewsFail)
      return __respond(500, { detail: "synthetic failure" });
    const out = st ? __savedBody(st) : { target_model: null, is_api: null };
    out.preview = __previews(name)[__previewKey(
      q.handle, ("window" in q) ? Number(q.window) : null)] || null;
    return __respond(200, out);
  }
  if (!st) return __respond(404, { detail: `no station for '${name}' — create it first` });
  if (rest === "") return __respond(200, __status(name));
  if (rest === "/reports") return __respond(200, { reports: __reportHistory(st) });
  if (rest === "/local-residents") {
    if (st.residentsFail) return __respond(500, { detail: "synthetic failure" });
    return __respond(200, { being: name, local_residents: st.localResidents || [] });
  }
  if (rest === "/target-model") {
    if (method === "GET") return __respond(200, __savedBody(st));
    if (method === "PUT") {
      // The PUT refuses exactly what the router's own preview says it would.
      const pv = __previews(name)[__previewKey(
        body.handle, ("window" in body) ? body.window : null)];
      if (pv && pv.refusal) return __respond(400, { detail: pv.refusal });
      // The real PUT refuses a model that is not on the curated list.
      if (body.handle && !__server.models.api_models.concat(__server.models.local_models)
            .some(m => m.value === body.handle))
        return __respond(400, { detail: `'${body.handle}' is not on the curated model list` });
      st.saved = { handle: body.handle,
                   window: ("window" in body) ? body.window : null,
                   ...(body.summarizer ? {summarizer: body.summarizer} : {}) };
      return __respond(200, Object.assign({ ok: true }, __savedBody(st)));
    }
    if (method === "DELETE") {
      const removed = !!st.saved; st.saved = null;
      return __respond(200, { ok: true, removed, target_model: null });
    }
  }
  if (method !== "POST") return __respond(404, { detail: "no route" });
  if (rest === "/source") {
    // As the router: a held name with the same content is "already present";
    // with different content it is refused; a new name is added.
    if (st.source.some(f => f.name === body.filename)) {
      if (st.heldDiffers)
        return __respond(409, { detail: `a DIFFERENT export named '${body.filename}' is already in this station` });
      return __respond(200, { ok: true, filename: body.filename, bytes: 1234,
                              sha256: "5".repeat(64), already_present: true });
    }
    st.source = st.source.concat([{ name: body.filename, bytes: 1234, sha256: "5".repeat(64) }])
      .sort((a, b) => a.name.localeCompare(b.name));
    return __respond(200, { ok: true, filename: body.filename, bytes: 1234,
                            sha256: "5".repeat(64) });
  }
  if (rest === "/parse") {
    st.parsed = true;
    return __respond(200, { kept: 12, branches_skipped: 0, window: 30,
      ...(st.parseExtra || {}),
      remainder: "present-not-in-context",
      first_turn_ts: "2026-05-01T10:00:00+00:00",
      last_turn_ts: "2026-05-02T10:00:00+00:00" });
  }
  if (rest === "/donor/provision/plan")
    return __respond(200, { confirm_phrase_required: `DONOR ${name}` });
  if (rest === "/donor/provision") {
    if (st.cardInUse)
      return __respond(409, { detail: "the graphics card is in use: this step runs on a local model (ollama/mistral-small:24b), and resident-01 is mid-turn on another local model (openai-proxy/some-body); only one local model runs at a time. Try again when that turn has finished. Nothing was started." });
    st.donor = true;
    return __respond(200, { donor_file: "fresh.af", torn_down: true });
  }
  if (rest === "/emit/plan")
    return __respond(200, { ...__emitFacts(st), ready: true, problems: [], warnings: [],
      warmstart_stale: !!st.inputsChanged,
      latest_emit: (st.reports.filter(r => r.name.startsWith("emit-")).sort(
        (a, b) => b.name.localeCompare(a.name))[0] || {}).data || null,
      donor_file: "fresh.af", donor_turns: "drop",
      confirm_phrase_required: `EMIT ${name}` });
  if (rest === "/emit/apply") {
    st.inputsChanged = false;
    st.sha = __sha();
    st.reports.push({ name: `emit-20261009T${String(__shaN).padStart(6, "0")}Z.json`, data: __emitFacts(st) });
    return __respond(200, { ok: true, out_sha256: st.sha, history_package: null });
  }
  if (rest === "/trust-check") {
    st.reports.unshift(__pass("trust", st.sha));
    return __respond(200, { verdict: "pass", smoke_ok: true, deleted: true,
                            structural: { messages: 14 } });
  }
  if (rest === "/rehearse") {
    if (st.rehearseTooLong)
      return __respond(422, { detail: "history exceeds 20000 messages — too large for this verify to read honestly" });
    st.reports.unshift(__pass("rehearse", st.sha));
    return __respond(200, { verdict: "pass", verify: { checks: {} },
                            torn_down_0_0: true });
  }
  if (rest === "/movein/plan") return __respond(200, __plan(name));
  if (rest === "/movein/apply") return __respond(200, { verdict: "pass" });
  return __respond(404, { detail: "no route" });
}
globalThis.fetch = async (url, opts = {}) => {
  const method = String(opts.method || "GET").toUpperCase();
  const [path, query = ""] = String(url).split("?");
  const q = {};
  for (const kv of query.split("&").filter(Boolean)) {
    const i = kv.indexOf("=");
    q[decodeURIComponent(i < 0 ? kv : kv.slice(0, i))] =
      decodeURIComponent(i < 0 ? "" : kv.slice(i + 1));
  }
  let body = null;
  try { body = opts.body ? JSON.parse(opts.body) : null; } catch (e) { body = opts.body; }
  __server.log.push({ method, path, query: q, body });
  const key = method + " " + path;
  // (A scripted one-off failure is for the plain request, never a preview.)
  if (__server.failOnce[key] && !("handle" in q)) {
    const status = __server.failOnce[key];
    delete __server.failOnce[key];
    return __respond(status, { detail: "synthetic failure" });
  }
  const response = __route(method, path, q, body);
  if (__server.loseSave && method === "PUT" && path.endsWith("/target-model")) {
    __server.loseSave = false;
    throw new Error("synthetic lost acknowledgement");
  }
  const held = __held.find(h => !h.waiting && h.match({ method, path, q }));
  if (held) {
    held.waiting = true;
    await new Promise(resolve => { held.release = resolve; });
  }
  return response;
};

/* ── what each scenario's Threshold looks like before the page loads ──── */
const __SETUPS = {
  stale_chip_status() { __twoStations(); },
  stale_advanced_status() { __twoStations(); },
  stale_hash_status() { __twoStations(); },
  capped_reports() {
    const st = __station("prepped", true, { handle: GPT, window: 110000 });
    for (let n = 0; n < 10; n++) {
      for (const kind of ["trust", "rehearse"]) {
        st.reports.push({ name: `${kind}-20260901T${String(n).padStart(6, "0")}Z.json`,
                          data: { verdict: "pass", warmstart_sha256: st.sha } });
      }
    }
  },
  chip_put() { __twoStations(); },
  chip_plan() { __twoStations(); },
  chip_movein() { __twoStations(); },
  name_pause() { __twoStations(); },
  advanced_plan() { __twoStations(); },
  lost_save() { __station("prepped", true, { handle: GPT, window: 110000 }); },
  reload_save() {
    const st = __station("prepped", true, { handle: GPT, window: 110000 });
    st.saved.window = 100000; // committed save before a fresh page, old durable emit
  },
  delayed_plan() { __station("prepped", true, { handle: GPT, window: 110000 }); },
  picked_other() { __station("prepped", true, { handle: GPT, window: 110000 }); },
  picked_same() { __station("prepped", true, { handle: GPT, window: 110000 }); },
  picked_changed() {
    __station("prepped", true, { handle: GPT, window: 110000 }).heldDiffers = true;
  },
  two_exports() {
    const st = __station("prepped", false, null);
    st.source = [{ name: "chats-2026-10-01.json", bytes: 1234, sha256: "5".repeat(64) },
                 { name: "chats-2026-10-11.json", bytes: 2345, sha256: "6".repeat(64) }];
  },
  file_carry() { __station("other", false, null); },
  fresh_export() {
    // A station prepared from one export (every row green), then given a
    // fresher one under Advanced that was never parsed.
    const st = __station("prepped", true, { handle: GPT, window: 110000 });
    st.source = [{ name: "chats-2026-10-10.json", bytes: 1234, sha256: "5".repeat(64) },
                 { name: "chats-2026-10-11.json", bytes: 2345, sha256: "6".repeat(64) }];
    st.parsedFrom = "chats-2026-10-10.json";
    st.sinceParse = ["chats-2026-10-11.json"];
  },
  long_turn_pause() {
    // Twelve turns, one of them too long to ride live: eleven live turns plus
    // the system message is twelve live MESSAGES — the count that used to
    // read as "the whole history".
    __station("prepped", true, { handle: GPT, window: 110000 }).fitExtra =
      { live_messages: 12, live_turns: 11, long_turns_left_out: 1 };
    __station("derived", true, null).fitExtra =
      { live_messages: 12, live_turns: 11, long_turns_left_out: 1 };
    __station("plain", true, { handle: GPT, window: 110000 }).fitExtra =
      { live_messages: 13, live_turns: 12, long_turns_left_out: 0 };
  },
  archival_pause() {
    // F-T2: 200 parsed turns, the "history package" tier, window 30 — only
    // 30 are imported. One on an API model (all 30 live), one where 17 of
    // the 30 ride live, and a control on the default tier.
    const a = __station("prepped", true, { handle: GPT, window: 110000 });
    a.interExtra = { turns: 200, window: 30, remainder: "archival" };
    a.fitExtra = { live_messages: 31, live_turns: 30, long_turns_left_out: 0 };
    const b = __station("derived", true, null);
    b.interExtra = { turns: 200, window: 30, remainder: "archival" };
    b.fitExtra = { live_messages: 18, live_turns: 17, long_turns_left_out: 0 };
    const c = __station("plain", true, { handle: GPT, window: 110000 });
    c.interExtra = { turns: 200, window: 30 };
    c.fitExtra = { live_messages: 31, live_turns: 30, long_turns_left_out: 0 };
  },
  long_turn_parse() {
    const st = __station("prepped", false, null);
    st.source = [{ name: "export.json", bytes: 1234, sha256: "5".repeat(64) }];
    st.parseExtra = { oversize_turns: 3, oversize_chars: 12000 };
  },
  overlap_parse() {
    const st = __station("prepped", false, null);
    st.source = [{ name: "export.json", bytes: 1234, sha256: "5".repeat(64) }];
    st.parseExtra = { overlapping_chats: 2 };
  },
  details_left_parse() {
    const st = __station("prepped", false, null);
    st.source = [{ name: "export.json", bytes: 1234, sha256: "5".repeat(64) }];
    st.parseExtra = { details_left: 1 };
  },
  attachments_parse() {
    const st = __station("prepped", false, null);
    st.source = [{ name: "export.json", bytes: 1234, sha256: "5".repeat(64) }];
    st.parseExtra = { attachments_dropped: 3 };
  },
  overlap_resume() {
    const st = __station("prepped", true, { handle: GPT, window: 110000 });
    st.reports.push({ name: "parse-20261011T000000Z.json",
                      data: { overlapping_chats: 2, kept: 12 } });
  },
  too_long() {
    const st = __station("prepped", false, null);
    st.source = [{ name: "export.json", bytes: 1234, sha256: "5".repeat(64) }];
    st.tooLong = true;
  },
  too_long_rehearse() {
    const st = __station("prepped", false, null);
    st.source = [{ name: "export.json", bytes: 1234, sha256: "5".repeat(64) }];
    st.rehearseTooLong = true;
  },
  station_switch_parse() {
    __station("prepped", false, null);
    __station("other", false, null);
  },
  advanced_residents() {
    const st = __station("prepped", true, { handle: GPT, window: 110000 });
    st.localResidents = [{ name: "resident-01", model: "openai-proxy/some-body" }];
  },
  local_resident() {
    // O1-08: another being lives on a local model that is not the default.
    const st = __station("prepped", false, null);
    st.source = [{ name: "export.json", bytes: 1234, sha256: "5".repeat(64) }];
    st.localResidents = [{ name: "resident-01", model: "openai-proxy/some-body" }];
  },
  card_in_use() {
    const st = __station("prepped", false, null);
    st.source = [{ name: "export.json", bytes: 1234, sha256: "5".repeat(64) }];
    st.cardInUse = true;
  },
  inputs_changed() {
    // A prepared station whose history or block drafts changed since its emit
    // (an Advanced parse or block save): the server's emit plan says so.
    __station("prepped", true, { handle: GPT, window: 110000 }).inputsChanged = true;
  },
  delayed_adoption() { __station("prepped", true, { handle: GPT, window: 110000 }); },
  edited_adoption() { __station("prepped", true, { handle: GPT, window: 110000 }); },
  donor_transition() {},
  summary_outcomes() {},
  summary_new() {},
  summary_choice() { __station("prepped", true, {handle: GPT, window: 110000}); },
  summary_adopt() { __station("prepped", true, {handle: GPT, window: 110000, summarizer: SONNET}); },
  summary_offlist() { __station("prepped", true, { handle: PRUNED, window: 150000 }); },
  summary_offlist_clear() { __station("prepped", true, { handle: PRUNED, window: 150000, summarizer: SONNET }); },
  summary_late() { __station("prepped", true, {handle: GPT, window: 110000, summarizer: SONNET}); },
  typed_name() { __station("prepped", true, { handle: GPT, window: 110000 }); },
  local_default() { __station("prepped", true, { handle: GPT, window: 110000 }); },
  unseen_untouched() {
    __station("prepped", true, { handle: GPT, window: 110000 });
  },
  unseen_touched() { __station("prepped", true, { handle: GPT, window: 110000 }); },
  chip_and_link() {
    __station("prepped", true, { handle: GPT, window: 110000 });
    __station("plain", true, null);
    __station("derived", true, { handle: SONNET, window: null });
    globalThis.location.hash = "#station=prepped";
  },
  model_change() { __station("prepped", true, { handle: GPT, window: 110000 }); },
  off_list() { __station("prepped", true, { handle: PRUNED, window: 150000 }); },
  new_station() {},
  name_changes() { __station("prepped", true, { handle: GPT, window: 110000 }); },
  reshape_again() { __station("prepped", true, { handle: GPT, window: 110000 }); },
  field_new() {},
  field_adopted() { __station("prepped", true, { handle: GPT, window: 110000 }); },
  pause_parity() {
    __station("prepped", true, { handle: GPT, window: 110000 });
    __station("derived", true, { handle: SONNET, window: null });
    __station("unknown", true, { handle: GPT, window: null });
    __server.registryDown.add("unknown");
  },
  field_registry_down() { __server.registryDown.add("newbie"); },
  field_refused_put() { __server.previewsFail = true; },
  unseen_window() { __station("prepped", true, { handle: GPT, window: 110000 }); },
  pause_withdrawn() { __station("prepped", true, { handle: GPT, window: 110000 }); },
  other_stations_display() {
    __station("prepped", true, { handle: GPT, window: 110000 });
  },
};
if (!__SETUPS[__SCENARIO]) throw new Error("no such scenario: " + __SCENARIO);
__SETUPS[__SCENARIO]();
"""

# ── the drivers (run AFTER the page's script; they see its own names) ───────
_HARNESS = r"""
const __tick = () => new Promise(r => __real.setTimeout(r, 0));
async function __settle(n) { for (let i = 0; i < (n || 30); i++) await __tick(); }
function __writes() {
  return __server.log.filter(r => /\/target-model$/.test(r.path) && r.method !== "GET")
    .map(r => ({ method: r.method, body: r.body }));
}
function __posts(suffix) {
  return __server.log.filter(r => r.method === "POST" && r.path.endsWith(suffix)).length;
}
async function __type(name) {
  $("card-name").value = name;
  $("card-name").oninput();
  await __settle();
}
async function __press() { await $("btn-home").onclick(); await __settle(); }
function __pick(handle) {
  const s = $("card-target");
  s.value = handle;
  if (s.onchange) s.onchange();
}
function __snap(name) {
  const st = __server.stations[name] || {};
  return {
    select: $("card-target").value,
    name_hint: $("card-name-hint").textContent,
    target_note: $("card-target-note").textContent,
    pause: $("card-pause").textContent,
    pause_shown: !$("card-pause").classList.contains("hidden"),
    stop: $("card-stop").textContent,
    stop_shown: !$("card-stop").classList.contains("hidden"),
    station_row: ((card.steps || {}).station || {}).note || "",
    button_disabled: $("btn-home").disabled,
    writes: __writes(),
    saved: st.saved === undefined ? "NO-STATION" : st.saved,
    reshaped: { emit: __posts("/emit/apply"), trust: __posts("/trust-check"),
                rehearse: __posts("/rehearse") },
  };
}
function __chips() {
  return $("card-resume-chips").children.map(c => c.textContent);
}
/* The lines of a list under the field: each one's label (its first child,
   the word that says what kind of line it is), its sentence, and the whole
   line as rendered. */
function __lines(id) {
  return $(id).children.map(li => {
    const full = (typeof li === "string") ? li : li.textContent;
    const first = (li && li.children && li.children[0]) || null;
    const label = (first && typeof first !== "string") ? first.textContent : "";
    return { full, label,
             text: label ? full.slice(label.length).replace(/^ /, "") : full };
  });
}
/* The window field as the Steward sees it. */
function __wsnap() {
  const refusal = __lines("card-window-refusal");
  const warnings = __lines("card-window-warnings");
  return {
    value: $("card-window").value,
    off: $("card-window").disabled === true,
    placeholder: $("card-window").placeholder,
    hint: $("card-window-hint").textContent,
    refusal: refusal.map(x => x.text),
    refusal_shown: !$("card-window-refusal").classList.contains("hidden"),
    warnings: warnings.map(x => x.text),
    warnings_shown: !$("card-window-warnings").classList.contains("hidden"),
    labels: refusal.concat(warnings).map(x => x.label),
    lines: refusal.concat(warnings).map(x => x.full),
    button_off: $("btn-home").disabled === true,
  };
}
function __asks() {
  return __server.log.filter(r => r.method === "GET"
      && /\/target-model$/.test(r.path) && ("handle" in r.query))
    .map(r => r.query);
}
async function __window(text) {
  $("card-window").value = text;
  if ($("card-window").oninput) $("card-window").oninput();
  await __settle();
}
function __file(name) {
  const text = '[{"chat": {"history": {"messages": {}}}}]';
  return { name: name || "export.json", size: text.length,
           slice() { return { text: async () => text }; },
           text: async () => text,
           arrayBuffer: async () => new TextEncoder().encode(text).buffer };
}

async function __waiting(h) {
  for (let n = 0; n < 100 && !h.waiting; n++) await __tick();
  if (!h.waiting) throw new Error("request was not held");
}
function __twoStations() {
  __station("prepped", true, { handle: GPT, window: 110000 });
  __station("derived", true, { handle: SONNET, window: null });
}
async function __chipRace(suffix, method) {
  await __type("prepped");
  if (method === "PUT") await __window("100000");
  const h = __hold(r => r.method === method && r.path.endsWith(suffix));
  const run = $("btn-home").onclick(); await __waiting(h);
  const chip = $("card-resume-chips").children.find(c => c.textContent.startsWith("resume: derived "));
  const disabled = chip.disabled;
  // Invoke the handler too: its guard must hold even for a queued click.
  await chip.onclick();
  h.release(); await run; await __settle();
  const panel = $("card-pause"), row = panel.children[panel.children.length - 1];
  const input = row.children[0].children[0], btn = row.children[1].children[0];
  input.value = "MOVE IN prepped"; input.oninput();
  const before = { name: card.name, state: state.being, snap: __snap("prepped"), disabled, restored: !chip.disabled };
  // A retained handler must still address the station whose plan it rendered.
  card.name = "derived";
  await btn.onclick();
  return { ...before, applied: __server.log.filter(r => r.path.endsWith("/movein/apply")).map(r => r.path),
           posts: __server.log.filter(r => r.method === "POST" && /\/(emit\/|trust-check|rehearse|movein\/)/.test(r.path)).map(r => r.path) };
}
async function __staleStatus(kind) {
  const h = __hold(r => r.method === "GET" && r.path === "/api/transporter/stations/prepped");
  let old;
  if (kind === "advanced") {
    await loadStations(); old = $("stations-grid").children[0].onclick();
  } else if (kind === "hash") {
    location.hash = "#station=prepped"; old = cardBoot();
  } else {
    old = $("card-resume-chips").children.find(c => c.textContent.startsWith("resume: prepped ")).onclick();
  }
  await __waiting(h);
  await __type("derived"); await __press();
  const snap = () => ({ name: card.name, being: state.being, shownFor: cardSaved.shownFor,
    select: $("card-target").value, field: __wsnap(), pause: __snap("derived").pause,
    pause_shown: __snap("derived").pause_shown, stage: state.stage });
  const before = snap(), reads = __server.log.length;
  h.release(); await old; await __settle();
  return { before, after: snap(), obsolete_reads: __server.log.slice(reads).filter(
    r => r.path === "/api/transporter/stations/prepped/target-model").length };
}
const __DRIVERS = {
  async stale_chip_status() { return __staleStatus("chip"); },
  async stale_advanced_status() { return __staleStatus("advanced"); },
  async stale_hash_status() { return __staleStatus("hash"); },
  async capped_reports() {
    await __type("prepped"); await __press(); const first = __snap("prepped");
    await __press(); const second = __snap("prepped");
    return { first, second, reports: __reportHistory(__server.stations.prepped).map(r => r.name) };
  },
  async summary_outcomes() {
    const success = describeBoxResult({summarizer: {requested: SONNET, model_after: SONNET, applied: true}});
    const reason = "The being arrived. The summarizer was not set. Set it in the Well-Being Center before the first conversation. [ref synthetic]";
    const failed = {summarizer: {requested: SONNET, applied: false, reason}, verdict_reason: "summarizer-apply-failed"};
    return {success, failure: describeBoxResult(failed), repair: verdictFixText(failed)};
  },
  async summary_new() {
    await __type("new-summary");
    $("card-summarizer").value = SONNET;
    if ($("card-summarizer").onchange) $("card-summarizer").onchange();
    $("card-file").files = [__file()]; if ($("card-file").onchange) $("card-file").onchange();
    await __press();
    return {writes: __writes(), pause: $("card-pause").textContent};
  },
  async summary_choice() {
    await __type("prepped");
    const def = $("card-summarizer").value;
    await __press(); const untouched = __writes();
    $("card-summarizer").value = SONNET;
    if ($("card-summarizer").onchange) $("card-summarizer").onchange();
    const withdrawn = $("card-pause").classList.contains("hidden");
    const hold = __hold(r => r.path.endsWith("/movein/plan"));
    const running = $("btn-home").onclick(); await __waiting(hold);
    const disabled = $("card-summarizer").disabled;
    hold.release(); await running;
    return {def, untouched, withdrawn, disabled, restored: !$("card-summarizer").disabled,
            writes: __writes(), pause: $("card-pause").textContent,
            note: $("card-name-hint").textContent};
  },
  async summary_adopt() {
    await __type("prepped"); const value = $("card-summarizer").value;
    await __press(); const writes = __writes();
    $("card-summarizer").value = "";
    if ($("card-summarizer").onchange) $("card-summarizer").onchange();
    await __press();
    return {value, writes, clear: __writes(), pause: $("card-pause").textContent};
  },
  async summary_offlist() {
    await __type("prepped");
    const typed = __snap("prepped");
    $("card-summarizer").value = SONNET;
    if ($("card-summarizer").onchange) $("card-summarizer").onchange();
    await __press();
    return { typed, pressed: __snap("prepped") };
  },
  async summary_offlist_clear() {
    await __type("prepped");
    const typed = __snap("prepped");
    $("card-summarizer").value = "";
    if ($("card-summarizer").onchange) $("card-summarizer").onchange();
    await __press();
    return { typed, pressed: __snap("prepped") };
  },
  async summary_late() {
    const hold = __hold(r => r.method === "GET" && r.path.endsWith("/prepped/target-model") && !("handle" in r.q));
    const typing = __type("prepped"); await __waiting(hold);
    $("card-summarizer").value = GPT;
    if ($("card-summarizer").onchange) $("card-summarizer").onchange();
    hold.release(); await typing;
    return {value: $("card-summarizer").value, touched: cardSaved.touched};
  },
  async chip_put() { return __chipRace("/target-model", "PUT"); },
  async chip_plan() { return __chipRace("/movein/plan", "POST"); },
  async chip_movein() {
    await __type("prepped"); await __press();
    const panel = $("card-pause");
    const row = panel.children[panel.children.length - 1];
    const input = row.children[0].children[0], btn = row.children[1].children[0];
    input.value = "MOVE IN prepped"; input.oninput();
    const h = __hold(r => r.path.endsWith("/movein/apply"));
    const run = btn.onclick(); await __waiting(h);
    const chip = $("card-resume-chips").children.find(c => c.textContent.startsWith("resume: derived "));
    const disabled = chip.disabled;
    await chip.onclick();
    const during = { name: card.name, state: state.being, disabled };
    h.release(); await run;
    return { during, restored: !chip.disabled };
  },
  async name_pause() {
    await __type("prepped"); await __press();
    await __type("derived");
    return __snap("derived");
  },
  async advanced_plan() {
    await __type("prepped"); await loadStations();
    const advanced = $("stations-grid").children[1];
    const h = __hold(r => r.path.endsWith("/movein/plan"));
    const run = $("btn-home").onclick(); await __waiting(h);
    await advanced.onclick();
    const during = { name: card.name, state: state.being };
    h.release(); await run;
    await advanced.onclick(); await __settle();
    return { during, after: __snap("derived"), name: card.name };
  },
  async lost_save() {
    await __type("prepped"); await __window("100000");
    __server.loseSave = true;
    await __press(); const first = __snap("prepped");
    await __press();
    return { first, retried: __snap("prepped"), reads: __server.log.filter(r => r.method === "GET" && r.path.endsWith("/prepped/target-model") && !("handle" in r.query)).length };
  },
  async reload_save() {
    await __type("prepped"); await __press();
    const first = __snap("prepped");
    await __press();
    return { first, second: __snap("prepped") };
  },
  async picked_other() {
    await __type("prepped");
    $("card-file").files = [__file("chats-2026-10-11.json")]; $("card-file").onchange();
    await __press();
    return { snap: __snap("prepped"), uploads: __posts("/source"), parses: __posts("/parse"),
             plans: __posts("/movein/plan") };
  },
  async picked_same() {
    await __type("prepped");
    $("card-file").files = [__file()]; $("card-file").onchange();
    await __press();
    const first = __snap("prepped");
    const source_row = ((card.steps || {}).source || {}).note || "";
    await __press();
    return { first, second: __snap("prepped"), uploads: __posts("/source"), parses: __posts("/parse"),
             source_row };
  },
  async picked_changed() {
    await __type("prepped");
    $("card-file").files = [__file()]; $("card-file").onchange();
    await __press();
    return { snap: __snap("prepped"), uploads: __posts("/source"), parses: __posts("/parse") };
  },
  async two_exports() {
    await __type("prepped");
    await __press();
    return { snap: __snap("prepped"), parses: __posts("/parse"),
             source_row: ((card.steps || {}).source || {}).note || "" };
  },
  async file_carry() {
    // A file picked BEFORE the name is typed stays picked while he types.
    $("card-file").files = [__file("first-being.json")]; $("card-file").onchange();
    await __type("fir"); await __type("first");
    const kept = !!card.file && $("card-file").files.length === 1;
    await __press();
    const first = { held: __server.stations.first.source.map(f => f.name),
                    picked: $("card-file").files.length, file: card.file,
                    note: $("card-file-note").textContent };
    // Then another being's name, with nothing picked again.
    await __type("other"); await __press();
    return { kept, first, snap: __snap("other"), uploads: __posts("/source"),
             other_held: __server.stations.other.source.map(f => f.name) };
  },
  async fresh_export() {
    const st = __server.stations.prepped;
    await __type("prepped"); await __press();
    const first = __snap("prepped");
    const parse_row = Object.assign({}, (card.steps || {}).parse || {});
    await __press();
    const second = __snap("prepped");
    // A status that does not say which exports the parse covers: still a stop.
    delete st.sinceParse;
    await __press();
    const untold = __snap("prepped");
    const counts = { parses: __posts("/parse"), donors: __posts("/donor/provision"),
                     plans: __posts("/movein/plan") };
    // The way forward: the Steward parses the export he means under Advanced.
    st.sinceParse = []; st.parsedFrom = "chats-2026-10-11.json";
    await __press();
    return { first, second, untold, parse_row, ...counts, after: __snap("prepped"),
             after_row: ((card.steps || {}).parse || {}).note || "" };
  },
  async long_turn_pause() {
    const out = {};
    for (const name of ["prepped", "derived", "plain"]) {
      await __type(name); await __press();
      out[name] = __snap(name).pause;
    }
    return out;
  },
  async archival_pause() {
    const out = {};
    for (const name of ["prepped", "derived", "plain"]) {
      await __type(name); await __press();
      out[name] = __snap(name).pause;
    }
    return out;
  },
  async long_turn_parse() {
    await __type("prepped"); await __press();
    const row = (card.steps || {}).parse || {};
    return { note: row.note || "", warn: row.warn || "" };
  },
  async overlap_parse() {
    await __type("prepped"); await __press();
    const row = (card.steps || {}).parse || {};
    return { warn: row.warn || "", pause: __snap("prepped").pause,
             pause_shown: __snap("prepped").pause_shown,
             stop_shown: __snap("prepped").stop_shown };
  },
  async details_left_parse() {
    await __type("prepped"); await __press();
    const row = (card.steps || {}).parse || {};
    return { warn: row.warn || "" };
  },
  async attachments_parse() {
    await __type("prepped"); await __press();
    const row = (card.steps || {}).parse || {};
    return { note: row.note || "", warn: row.warn || "" };
  },
  async overlap_resume() {
    await __type("prepped"); await __press();
    const snap = __snap("prepped");
    return { pause: snap.pause, pause_shown: snap.pause_shown,
             stop_shown: snap.stop_shown, parses: __posts("/parse") };
  },
  async too_long() {
    await __type("prepped"); await __press();
    const first = __snap("prepped");
    await __press();
    return { first, second: __snap("prepped"), parses: __posts("/parse"),
             donors: __posts("/donor/provision"), parse_row: ((card.steps || {}).parse || {}).state };
  },
  async too_long_rehearse() {
    await __type("prepped"); await __press();
    return { snap: __snap("prepped") };
  },
  async station_switch_parse() {
    state.being = "prepped";
    state.sourceFile = "old.json";
    state.provider = "openwebui";
    state.chats = [{ title: "kept" }];
    state.chatsChecked = new Set([0]);
    state.lastParse = { kept: 1 };
    state.plan = { ready: true };
    card.name = "prepped";
    $("card-name").value = "p";
    $("card-name").oninput();
    const partial = { sourceFile: state.sourceFile, checked: state.chatsChecked.size };
    $("card-name").value = "prepped";
    $("card-name").oninput();
    const retyped = { sourceFile: state.sourceFile, checked: state.chatsChecked.size };
    selectCardStation("other");
    const cleared = {
      sourceFile: state.sourceFile, provider: state.provider, chats: state.chats,
      checked: state.chatsChecked.size, lastParse: state.lastParse, plan: state.plan,
      parseDisabled: $("btn-parse").disabled,
      panelHidden: $("chats-panel").classList.contains("hidden"),
    };
    state.sourceFile = "stay.json";
    state.chatsChecked = new Set([1]);
    selectCardStation("other");
    return { partial, retyped, cleared, stayed: state.sourceFile,
             checked: state.chatsChecked.size };
  },
  async advanced_residents() {
    state.being = "prepped";
    const asks = [];
    let answer = false;
    window.confirm = (text) => { asks.push(String(text)); return answer; };
    renderHandoff();
    await $("hsb-b").onclick();
    const trust_declined = { asks: asks.length, trusts: __posts("/trust-check") };
    await $("hsb-a").onclick();
    const asks_after_plan = asks.length;
    $("hsph-a").value = "DONOR prepped";
    if ($("hsph-a").oninput) $("hsph-a").oninput();
    await $("hsa-a").onclick();
    const donor_declined = { asks: asks.length, donors: __posts("/donor/provision") };
    await $("hsb-d").onclick();
    $("hsph-d").value = "MOVE IN prepped";
    if ($("hsph-d").oninput) $("hsph-d").oninput();
    const asks_before_move = asks.length;
    await $("hsa-d").onclick();
    const asks_after_move = asks.length;
    answer = true;
    await $("hsb-c").onclick();
    return { trust_declined, asks_after_plan, donor_declined,
             asks_before_move, asks_after_move,
             moveins: __posts("/movein/apply"), rehearses: __posts("/rehearse"),
             first_ask: asks[0] || "" };
  },
  async local_resident() {
    const st = __server.stations.prepped;
    const asks = [];
    let answer = false;
    window.confirm = (text) => { asks.push(String(text)); return answer; };
    await __type("prepped"); await __press();          // Cancel
    const declined = __snap("prepped");
    const declined_posts = { donors: __posts("/donor/provision"),
                             trusts: __posts("/trust-check"), rehearses: __posts("/rehearse") };
    const asks_declined = asks.length;
    answer = true;
    await __press();                                   // OK
    const went_on = __snap("prepped");
    const asks_ok = asks.length;
    // A resident since switched to an API model is no longer named: the
    // status is read again at the moment of use, nothing was remembered.
    const st2 = __station("derived", false, null);
    st2.source = [{ name: "export.json", bytes: 1234, sha256: "5".repeat(64) }];
    await __type("derived"); await __press();
    const other = __snap("derived");
    // The read itself fails: the card holds nothing up.
    const st3 = __station("plain", false, null);
    st3.source = [{ name: "export.json", bytes: 1234, sha256: "5".repeat(64) }];
    st3.localResidents = [{ name: "resident-01", model: "openai-proxy/some-body" }];
    st3.residentsFail = true;
    await __type("plain"); await __press();
    return { declined, declined_posts, asks_declined, went_on, asks_ok,
             first_ask: asks[0] || "", asks_after_other: asks.length,
             other, unread: __snap("plain"),
             donors: __posts("/donor/provision") };
  },
  async card_in_use() {
    let asked = 0;
    window.confirm = () => { asked += 1; return true; };
    await __type("prepped"); await __press();
    return { snap: __snap("prepped"), asked };
  },
  async inputs_changed() {
    await __type("prepped"); await __press();
    const first = __snap("prepped");
    await __press();
    return { first, second: __snap("prepped") };
  },
  async delayed_plan() {
    await __type("prepped");
    const h = __hold(r => r.path.endsWith("/movein/plan"));
    const run = $("btn-home").onclick();
    await __waiting(h);
    const disabled = ["card-name", "card-target", "card-window"].map(id => $(id).disabled);
    // Match a browser edit: disabled fields cannot accept the user's input.
    if (!$("card-window").disabled) await __window("100000");
    if (!$("card-target").disabled) __pick(SONNET);
    if (!$("card-name").disabled) await __type("newbie");
    h.release(); await run; await __settle();
    const restored = ["card-name", "card-target", "card-window"].map(id => $(id).disabled);
    const paused = __snap("prepped");
    const value = $("card-window").value;
    await __window("100000");
    return { disabled, restored, paused, value, edited: __snap("prepped") };
  },
  async delayed_adoption() {
    const h = __hold(r => r.method === "GET" && r.path.endsWith("/prepped/target-model") && !("handle" in r.q));
    $("card-name").value = "prepped"; $("card-name").oninput();
    await __waiting(h);
    await __press();
    await __window("100000"); await __press();
    const before = { snap: __snap("prepped"), field: __wsnap() };
    h.release(); await __settle();
    return { before, after: { snap: __snap("prepped"), field: __wsnap() } };
  },
  async edited_adoption() {
    const h = __hold(r => r.method === "GET" && r.path.endsWith("/prepped/target-model") && !("handle" in r.q));
    $("card-name").value = "prepped"; $("card-name").oninput();
    await __waiting(h);
    __pick(SONNET); await __settle();
    h.release(); await __settle();
    return { select: $("card-target").value, touched: cardSaved.touched };
  },
  async donor_transition() {
    await __type("newbie");
    __pick("ollama/mistral-small:24b"); await __settle();
    await __window("65536");
    const before = __wsnap(), asks = __asks().length;
    $("card-file").files = [__file()]; $("card-file").onchange();
    await __press();
    return { before, after: __wsnap(), paused: __snap("newbie"),
             asks_after: __asks().length - asks };
  },
  async typed_name() {
    const before = __snap("prepped");
    await __type("prepped");
    const typed = __snap("prepped");
    await __press();
    return { before, typed, pressed: __snap("prepped") };
  },
  async local_default() {
    await __type("prepped");
    const typed = __snap("prepped");
    __pick("");
    await __settle();
    await __press();
    return { typed, pressed: __snap("prepped") };
  },
  async unseen_untouched() {
    __server.failOnce["GET /api/transporter/stations/prepped/target-model"] = 500;
    await __type("prepped");
    const typed = __snap("prepped");
    await __press();
    return { typed, pressed: __snap("prepped") };
  },
  async unseen_touched() {
    __pick(SONNET);
    __server.failOnce["GET /api/transporter/stations/prepped/target-model"] = 500;
    await __type("prepped");
    const typed = __snap("prepped");
    await __press();
    const first = __snap("prepped");
    await __press();
    return { typed, first, second: __snap("prepped") };
  },
  async chip_and_link() {
    const link = __snap("prepped");
    const chips = __chips();
    const chip = $("card-resume-chips").children.find(
      c => c.textContent.indexOf("resume: plain") === 0);
    await chip.onclick();
    await __settle();
    const plain = __snap("plain");
    const chip2 = $("card-resume-chips").children.find(
      c => c.textContent.indexOf("resume: derived") === 0);
    await chip2.onclick();
    await __settle();
    return { link, chips, plain, derived: __snap("derived") };
  },
  async model_change() {
    await __type("prepped");
    __pick(SONNET);
    await __settle();
    await __press();
    return { pressed: __snap("prepped") };
  },
  async off_list() {
    await __type("prepped");
    const typed = __snap("prepped");
    const field = ($("card-window").oninput) ? __wsnap() : null;
    await __press();
    return { typed, field, pressed: __snap("prepped") };
  },
  async new_station() {
    await __type("newbie");
    const typed = __snap("newbie");
    __pick(GPT);
    $("card-file").files = [__file()];
    $("card-file").onchange();
    await __settle();
    await __press();
    return { typed, pressed: __snap("newbie"),
             created: __posts("/stations/create") };
  },
  async name_changes() {
    await __type("prepped");
    const adopted = __snap("prepped").select;
    await __type("newbie");
    const left_untouched = __snap("newbie").select;
    const hint_new = __snap("newbie").name_hint;
    await __type("prepped");
    const back = __snap("prepped").select;
    __pick(SONNET);
    await __type("newbie");
    const left_touched = __snap("newbie").select;
    $("card-file").files = [__file()];
    $("card-file").onchange();
    await __settle();
    await __press();
    return { adopted, left_untouched, hint_new, back, left_touched,
             pressed: __snap("newbie"),
             prepped_saved: __server.stations.prepped.saved };
  },
  async reshape_again() {
    const counts = () => __snap("prepped").reshaped;
    await __type("prepped");
    await __press();
    const untouched = counts();           // nothing changed: nothing re-runs
    __pick(SONNET); await __settle();
    await __press();
    const first = counts();               // the first change
    await __press();
    const idle = counts();                // pressed again, nothing changed
    __pick(""); await __settle();
    await __press();
    const second = counts();              // a second change, same session
    __pick(GPT); await __settle();
    await __press();
    const third = counts();               // and a third
    return { untouched, first, idle, second, third,
             writes: __writes(), pause: $("card-pause").textContent,
             saved: __server.stations.prepped.saved };
  },
  async field_new() {
    const out = { fresh: __wsnap() };            // no model chosen
    await __type("newbie");
    __pick(GPT);
    await __settle();
    out.empty = __wsnap();
    out.asks_empty = __asks();
    $("card-window").value = "110000";
    if ($("card-window").oninput) $("card-window").oninput();
    out.pending = __wsnap();            // typed; the server has not answered
    await __settle();
    out.good = __wsnap();
    await __window("2000"); out.small = __wsnap();
    await __window(""); out.cleared = __wsnap();
    await __window("118000"); out.large = __wsnap();
    await __window("150000"); out.over_max = __wsnap();
    const asked = __asks().length;
    out.bad = {};
    for (const t of ["110k", "1.5", "110,00", "abc", "-5", "1e5", "110 000"]) {
      await __window(t);
      out.bad[t] = __wsnap();
    }
    out.asks_for_bad = __asks().length - asked;
    await __window("110,000"); out.comma = __wsnap();
    out.asks = __asks();
    __pick(""); await __settle();
    out.back_to_local = __wsnap();
    __pick(GPT); await __settle();
    out.repicked = __wsnap();
    await __window("110,000");
    $("card-file").files = [__file()];
    $("card-file").onchange();
    await __settle();
    await __press();
    out.pressed = __snap("newbie");
    out.pressed_field = __wsnap();
    return out;
  },
  async field_adopted() {
    const out = {};
    await __type("prepped");
    out.adopted = __wsnap();
    __pick(SONNET); await __settle();
    out.other_model = __wsnap();
    __pick(GPT); await __settle();
    out.back = __wsnap();
    await __window("100000");
    out.changed = __wsnap();
    await __press();
    out.pressed_changed = __snap("prepped");
    await __window("");
    out.emptied = __wsnap();
    await __press();
    out.pressed_cleared = __snap("prepped");
    return out;
  },
  async pause_parity() {
    const out = {};
    for (const name of ["prepped", "derived", "unknown"]) {
      await __type(name);
      await __press();
      const pause = $("card-pause").textContent;
      // The stage-by-stage plan for the same station (Advanced, stage 6).
      state.being = name;
      renderHandoff();
      await $("hsb-d").onclick();
      await __settle();
      out[name] = { pause, stage6: $("hspg-d").innerHTML,
                    writes: __writes().length };
    }
    return out;
  },
  async field_registry_down() {
    await __type("newbie");
    __pick(GPT); await __settle();
    const empty = __wsnap();
    await __window("110000");
    return { empty, typed: __wsnap() };
  },
  async field_refused_put() {
    await __type("newbie");
    __pick(GPT); await __settle();
    const empty = __wsnap();
    await __window("2000");
    const typed = __wsnap();
    $("card-file").files = [__file()];
    $("card-file").onchange();
    await __settle();
    await __press();
    return { empty, typed, pressed: __snap("newbie"), field: __wsnap() };
  },
  async unseen_window() {
    // The Steward picks the model the station already holds, but his own
    // window — and the page has not been able to show what the station holds.
    __pick(GPT);
    __server.failOnce["GET /api/transporter/stations/prepped/target-model"] = 500;
    await __type("prepped");
    await __window("100000");
    const typed = { select: $("card-target").value, field: __wsnap() };
    await __press();
    const first = __snap("prepped");
    const first_field = __wsnap();
    await __press();
    return { typed, first, first_field, second: __snap("prepped") };
  },
  async pause_withdrawn() {
    const gate = () => ({
      shown: !$("card-pause").classList.contains("hidden"),
      text: $("card-pause").textContent,
      movein_row: ((card.steps || {}).movein || {}).note || "",
      movein_state: ((card.steps || {}).movein || {}).state || "",
    });
    await __type("prepped");
    await __press();
    const paused = gate();
    await __window("100000");          // typed at the pause — not saved yet
    const after_window = gate();
    await __press();                   // saves it, re-shapes, pauses afresh
    const repaused = gate();
    const saved = __server.stations.prepped.saved;
    __pick(SONNET); await __settle();  // the selector, at the pause
    const after_model = gate();
    return { paused, after_window, repaused, saved, after_model,
             writes: __writes() };
  },
  async other_stations_display() {
    // The controls show what `prepped` holds (untouched). The name is then
    // changed while a run is under way — the one moment the name field's own
    // handler stands back — and the button is pressed for a NEW station.
    await __type("prepped");
    const shown = { select: $("card-target").value,
                    window: $("card-window").value };
    card.running = true;
    await __type("newbie");
    card.running = false;
    const still = { select: $("card-target").value,
                    window: $("card-window").value };
    // The running selection was refused; make the new selection after it ends.
    await __type("newbie");
    $("card-file").files = [__file()];
    $("card-file").onchange();
    await __settle();
    await __press();
    return { shown, still, pressed: __snap("newbie"),
             prepped_saved: __server.stations.prepped.saved };
  },
};

(async function () {
  await __settle();                      // the page's own boot
  const out = await __DRIVERS[__SCENARIO]();
  console.log(JSON.stringify(out));
  process.exit(0);
})().catch(function (e) {
  console.error(String(e && e.stack || e));
  process.exit(1);
});
"""

SCENARIOS = ("summary_offlist", "summary_offlist_clear", "summary_outcomes", "summary_new", "summary_choice", "summary_adopt", "summary_late", "typed_name", "local_default", "unseen_untouched",
             "unseen_touched", "chip_and_link", "model_change", "off_list",
             "new_station", "name_changes", "reshape_again",
             "field_new", "field_adopted", "pause_parity",
             "field_registry_down", "field_refused_put", "unseen_window",
             "pause_withdrawn", "other_stations_display", "delayed_plan",
             "delayed_adoption", "edited_adoption", "donor_transition",
             "chip_put", "chip_plan", "chip_movein", "name_pause", "advanced_plan", "lost_save", "reload_save",
             "stale_chip_status", "stale_advanced_status", "stale_hash_status", "capped_reports",
             "inputs_changed", "picked_other", "picked_same", "picked_changed", "two_exports",
             "fresh_export", "file_carry",
             "long_turn_pause", "long_turn_parse", "overlap_parse", "overlap_resume",
             "attachments_parse", "details_left_parse",
             "too_long", "too_long_rehearse", "local_resident", "advanced_residents",
             "station_switch_parse",
             "card_in_use",
             "archival_pause")

OLLAMA = "ollama/mistral-small:24b"
# The choices the scenarios ask about: (handle, window or None).
_ASKED = ((GPT, None), (GPT, 110_000), (GPT, 100_000), (GPT, 118_000),
          (GPT, 150_000), (GPT, 2_000), (SONNET, None), (OLLAMA, None), (OLLAMA, 65_536))
# The live registry rows the router reads: (max window, reply allowance) —
# GPT-4o's are the real ones (128,000 / 16,384; HEARTH_STATE §21, J1).
_REGISTRY = {GPT: (128_000, 16_384), SONNET: (1_000_000, 64_000),
             OLLAMA: (128_000, 8_192)}


def _real_previews() -> tuple[dict, dict, dict, dict]:
    """What the REAL router answers for each choice in _ASKED — with the
    registry readable, unreachable, and after donor preparation. The scripted API under node
    serves these verbatim, so every number, refusal and warning the page is
    seen to show here is the server's own sentence, not a copy kept in a
    test. Hermetic: a temp station root (no station is ever made), a temp
    curated list, a fake registry client; no Letta."""
    import os
    from types import SimpleNamespace
    from unittest import mock

    scratch = Path(tempfile.mkdtemp(prefix="hearth-threshold-fixture-"))
    # A direct run must never open the live turn store (the offline runner
    # sets this itself).
    os.environ.setdefault("HEARTH_TURN_STORE", str(scratch / "turns.sqlite3"))
    for p in (str(REPO / "transporter"), str(REPO / "scripts")):
        if p not in sys.path:
            sys.path.insert(0, p)
    import transporter_router
    import station as station_mod
    transporter_router._ensure_scripts_path()
    import model_swap
    from fastapi import FastAPI

    class _Registry:
        def __init__(self, broken: bool = False):
            self.broken = broken
            self.models = SimpleNamespace(list=self._list)

        def _list(self):
            if self.broken:
                raise ConnectionError("registry unreachable")
            return [SimpleNamespace(handle=h, model=h, max_context_window=r[0],
                                    context_window=(40_960 if h == OLLAMA else r[0]),
                                    max_tokens=r[1])
                    for h, r in _REGISTRY.items()]

    opts = scratch / "model_options.json"
    opts.write_text(json.dumps({
        "api_models": [{"label": "GPT-4o", "value": GPT},
                       {"label": "Sonnet", "value": SONNET}],
        "local_models": [{"label": "Mistral", "value": OLLAMA}],
    }), encoding="utf-8")
    holder = {"client": _Registry()}
    app = FastAPI()
    app.include_router(transporter_router.create_transporter_router(
        get_client=lambda: holder["client"]), prefix="/api/transporter")
    # This fixture tests the handler's JSON, without a threaded ASGI portal.
    endpoint = next(r.endpoint for r in app.routes
                    if r.path.endswith("/target-model") and "GET" in r.methods)
    donor_ready = {"value": False}
    original_glob = Path.glob
    def donor_glob(path, pattern):
        if pattern == "*.af":
            return iter([scratch / "synthetic-donor"] if donor_ready["value"] else [])
        return original_glob(path, pattern)
    saved = (transporter_router.STATIONS_ROOT, station_mod.STATIONS_ROOT)

    def ask_all() -> dict:
        out = {}
        for handle, window in _ASKED:
            params = {"handle": handle}
            if window is not None:
                params["window"] = window
            r = endpoint("fixture", **params)
            pv = json.loads(r.body).get("preview")
            out[f"{handle}|{'' if window is None else window}"] = pv
        return out

    try:
        transporter_router.STATIONS_ROOT = scratch / "stations"
        station_mod.STATIONS_ROOT = scratch / "stations"
        with mock.patch.object(model_swap, "_MODEL_OPTIONS_PATH", opts), \
             mock.patch.object(Path, "glob", donor_glob), \
             mock.patch.object(transporter_router, "_af_llm",
                               return_value=(OLLAMA, 32_768, 8_192)):
            # Actual donor-dependent API boundary, no fixed output overlay.
            with mock.patch.object(model_swap, "corrected_max_output", return_value=None):
                absent = json.loads(endpoint("fixture", handle=GPT, window=4096).body)["preview"]
                donor_ready["value"] = True
                with mock.patch.object(transporter_router, "_af_llm", return_value=(GPT, 128000, 8192)):
                    same = json.loads(endpoint("fixture", handle=GPT, window=4096).body)["preview"]
                api_boundary = {"absent": absent, "same": same}
            donor_ready["value"] = False
            # The ordinary page-word fixtures have established reply allowances.
            # Their independent hosted numbers are valid even before a donor.
            with mock.patch.object(model_swap, "corrected_max_output",
                                   side_effect=lambda h: _REGISTRY[h][1] if h in (GPT, SONNET) else None):
                up = ask_all()
                holder["client"] = _Registry(broken=True)
                down = ask_all()
                holder["client"] = _Registry()
                donor_ready["value"] = True
                donor = ask_all()
    finally:
        transporter_router.STATIONS_ROOT, station_mod.STATIONS_ROOT = saved
        shutil.rmtree(scratch, ignore_errors=True)
    return up, down, donor, api_boundary


def _fixture() -> dict:
    """What the scripted server knows: the real router's own preview answers
    (the move-in plan's arrival windows and warnings are the same numbers and
    sentences — probe_transporter_target_model_units M29 pins that)."""
    up, down, donor, api_boundary = _real_previews()
    return {"GPT": GPT, "SONNET": SONNET, "PRUNED": PRUNED,
            "previews": up, "previews_down": down, "previews_donor": donor,
            "api_boundary": api_boundary}


def _check_emit_evidence() -> None:
    """Real plan handler, retained synthetic JSON history; no donor or AF read."""
    from unittest import mock
    import transporter_router
    import station as station_mod
    from fastapi import FastAPI

    with tempfile.TemporaryDirectory(prefix="hearth-emit-evidence-") as tmp:
        root = Path(tmp)
        reports = root / "fixture" / "reports"
        reports.mkdir(parents=True)
        app = FastAPI()
        app.include_router(transporter_router.create_transporter_router())
        endpoint = next(r.endpoint for r in app.routes if r.path.endswith("/emit/plan"))
        status = {"folders": {"donor": []}, "intermediate": {"present": False}, "blocks": {}}
        with mock.patch.object(transporter_router, "STATIONS_ROOT", root), \
             mock.patch.object(station_mod, "build_status", return_value=status):
            def latest():
                return json.loads(endpoint("fixture", transporter_router.EmitPlanReq()).body).get("latest_emit", "ABSENT")
            check("C10 no durable emit evidence is explicitly null", latest() is None)
            for n in range(10):
                for kind in ("trust", "rehearse"):
                    (reports / f"{kind}-20261009T{n:06}Z.json").write_text('{}')
            facts = {"target_model": GPT, "live_budget_tokens": 55000}
            (reports / "emit-20261008T000000Z.json").write_text(json.dumps(
                {"target_model": SONNET, "live_budget_tokens": 100000}))
            newest = reports / "emit-20261009T235959Z.json"
            newest.write_text(json.dumps({**facts, "private_test_extra": "synthetic omitted extra"}))
            check("C11 real emit plan returns only latest target/budget despite capped history", latest() == facts)
            newest.write_text('{broken')
            check("C12 unreadable latest emit stays unknown instead of trusting older evidence", latest() is None)


def _run_node(block: str, scenario: str,
              fixture: dict) -> tuple[str, dict | None, str]:
    """(status, result, detail) for one scenario under node. status "no-node":
    no `node` on PATH — the ONLY skip. "failed": node exited nonzero (a syntax
    error, a runtime throw) or printed no JSON result — a FAILED test, never a
    skip. "ok": the result."""
    node = shutil.which("node")
    if not node:
        return "no-node", None, ""
    root = Path(tempfile.mkdtemp(prefix="hearth-threshold-console-"))
    try:
        script = root / "console.js"
        script.write_text(_PRELUDE + "\n" + block + "\n" + _HARNESS,
                          encoding="utf-8")
        fix = root / "fixture.json"
        fix.write_text(json.dumps(fixture), encoding="utf-8")
        proc = subprocess.run([node, str(script), scenario, str(fix)],
                              capture_output=True, text=True, timeout=120)
        if proc.returncode != 0:
            return ("failed", None, f"node exited {proc.returncode}: "
                                    f"{proc.stderr.strip()[-500:]}")
        try:
            return "ok", json.loads(proc.stdout.strip().splitlines()[-1]), ""
        except (IndexError, ValueError):
            return "failed", None, "node printed no JSON result line"
    finally:
        shutil.rmtree(root, ignore_errors=True)


SAVED_WORDS = f"saved model {GPT} · window 110,000 tokens"
ARRIVING = (f"Arriving on {GPT} · window 110,000 tokens (the station's saved "
            "window)")


def _card_parse_source() -> str:
    """The card's parse step as written in the page (for a no-hardcoded-number pin)."""
    html = (REPO / "transporter" / "transporter-console.html").read_text(encoding="utf-8")
    start = html.index("async function cardRunParse()")
    return html[start:html.index("async function cardRunDonor()", start)]


def _no_writes(snap: dict) -> bool:
    return snap.get("writes") == []


def _not_reshaped(snap: dict) -> bool:
    return snap.get("reshaped") == {"emit": 0, "trust": 0, "rehearse": 0}


def _reshaped_once(snap: dict) -> bool:
    return snap.get("reshaped") == {"emit": 1, "trust": 1, "rehearse": 1}


def run(block: str) -> int:
    """Every case against one extracted page script; 0 = pass, 1 = fail."""
    global _fails
    _fails = 0

    # ── static contract ──────────────────────────────────────────────────────
    name_handler = block[block.find('$("card-name").oninput'):]
    name_handler = name_handler[:name_handler.find("};") + 2]
    check("S01 the load-on-resume-only helper is gone; the name field "
          "schedules the same adoption the chip and the link use",
          "syncCardTargetFromStation" not in block
          and "selectCardStation(" in name_handler
          and "scheduleCardAdoption()" in block
          and block.count("adoptCardStation(") >= 4,
          f"name_handler={name_handler!r} "
          f"adopt_calls={block.count('adoptCardStation(')}")
    apply_src = block[block.find("async function cardApplyTarget("):]
    apply_src = apply_src[:apply_src.find("\n}\n") + 2]
    deletes = [m.start() for m in re.finditer(r'method:\s*"DELETE"', block)
               if "target-model" in block[max(0, m.start() - 160):m.start()]]
    check("S02 the run reads what the station holds before it may write; the "
          "page's only target DELETE sits in that function, after the "
          "'changed by the Steward' check",
          len(deletes) == 1
          and 'method: "DELETE"' in apply_src
          and "cardSaved.touched" in apply_src
          and apply_src.find("cardSaved.touched")
          < apply_src.find('method: "DELETE"')
          and apply_src.find("/target-model`)")
          < apply_src.find('method: "PUT"'),
          f"deletes={len(deletes)} in_apply={'DELETE' in apply_src}")

    html = CONSOLE.read_text(encoding="utf-8")
    check("F07 pause confirmation uses a bounded wrapping row and readable disabled text",
          'row.className = "pause-confirm"' in block
          and '.pause-confirm {' in html
          and 'overflow-wrap: anywhere' in html[html.find('.pause-confirm {'):html.find('.pause-confirm {')+700]
          and '#card-pause .btn:disabled' in html
          and 'opacity: 1' in html[html.find('#card-pause .btn:disabled'):html.find('#card-pause .btn:disabled')+160])

    # ── behavioural: the real page script over the scripted API ──────────────
    fixture = _fixture()
    _check_emit_evidence()
    got: dict = {}
    for sc in SCENARIOS:
        status, data, detail = _run_node(block, sc, fixture)
        if status == "no-node":
            print("  SKIP  A01-A09, R01-R02, W02-W14 behavioural cases — no "
                  "`node` on PATH (dev-only)")
            print()
            if _fails:
                print(f"FAIL — {_fails} Threshold page check(s) failed")
                return 1
            print("PASS — static page contract holds (behavioural cases "
                  "skipped)")
            return 0
        if status != "ok" or not isinstance(data, dict):
            check(f"A00 the page script runs under node — scenario {sc}",
                  False, detail)
            print()
            print(f"FAIL — {_fails} Threshold page check(s) failed")
            return 1
        got[sc] = data
    check("A00 the page script runs under node in every scenario (exit 0, one "
          "JSON result line each)", len(got) == len(SCENARIOS))

    check("Q10 optional Summarizer selector uses the same menu and readable label",
          'for="card-summarizer">Summarizer</label>' in html
          and 'Leave as it is (Letta chooses)' in block)
    d = got["summary_outcomes"]
    check("Q14 rendered result states success or failure honestly and gives the WBC repair",
          d["success"] == "Summarizer: Sonnet 4.6 set and checked."
          and "The being arrived. The summarizer was not set." in d["failure"]
          and "Well-Being Center before the first conversation" in d["failure"]
          and "Do not re-run move-in" in d["repair"]
          and "fresh restore point" in d["repair"], json.dumps(d))
    d = got["summary_new"]
    check("Q15 a new station can choose a summarizer with Local default",
          d["writes"] == [{"method": "PUT", "body": {"handle": None, "summarizer": SONNET}}]
          and "Summarizer: Sonnet 4.6." in d["pause"], json.dumps(d))
    d = got["summary_choice"]
    check("Q11 default changes nothing; choice saves, withdraws pause, disables during run and states summarizer",
          d["def"] == "" and d["untouched"] == [] and d["withdrawn"]
          and d["disabled"] and d["restored"]
          and d["writes"] == [{"method": "PUT", "body": {"handle": GPT, "window": 110000, "summarizer": SONNET}}]
          and "Summarizer: Sonnet" in d["pause"] and "summarizer Sonnet" in d["note"], json.dumps(d))
    d = got["summary_adopt"]
    check("Q12 saved summarizer adopted unchanged; default clears only station choice and is said at pause",
          d["value"] == SONNET and d["writes"] == []
          and d["clear"] == [{"method": "PUT", "body": {"handle": GPT, "window": 110000}}]
          and "Summarizer: leave as it is (Letta chooses)." in d["pause"], json.dumps(d))
    for key, saved_after in (("summary_offlist", {"handle": PRUNED, "window": 150000}),
                             ("summary_offlist_clear", {"handle": PRUNED, "window": 150000, "summarizer": SONNET})):
        d = got[key]
        check(f"Q16 {key}: a summarizer-only edit never deletes the saved off-list model and window; "
              "the unavailable model stays selected, the server's refusal is shown, and nothing "
              "is sent with Local default",
              d["typed"]["select"] == PRUNED
              and all(w["body"].get("handle") for w in d["pressed"]["writes"])
              and d["pressed"]["saved"] == saved_after
              and d["pressed"]["stop_shown"]
              and "not on the curated model list" in d["pressed"]["stop"]
              and not d["pressed"]["pause_shown"], json.dumps(d))
    d = got["summary_late"]
    check("Q13 late adoption cannot erase newer summarizer choice",
          d == {"value": GPT, "touched": True}, json.dumps(d))

    d = got["delayed_plan"]
    check("F01 held plan: all three controls disabled until finally; browser edits cannot change the confirmed choice",
          d["disabled"] == [True, True, True] and d["restored"] == [False, False, False]
          and d["value"] == "110000" and ARRIVING in d["paused"]["pause"]
          and d["paused"]["pause_shown"] and not d["edited"]["pause_shown"], json.dumps(d))
    d = got["delayed_adoption"]
    check("F02 adoption GET released after newer PUT cannot overwrite fields, caption or confirmation",
          d["before"] == d["after"] and d["after"]["field"]["value"] == "100000"
          and "100,000" in d["after"]["snap"]["name_hint"], json.dumps(d))
    d = got["edited_adoption"]
    check("F03 adoption GET cannot erase a newer user edit or touched state",
          d == {"select": SONNET, "touched": True}, json.dumps(d))
    d = got["donor_transition"]
    provisional = fixture["previews"][f"{OLLAMA}|65536"]
    check("F04 missing donor is provisional, with no claimed window; prepared donor refresh agrees with final pause",
          provisional.get("provisional") is True and provisional.get("arrival_window") is None
          and provisional.get("derived_window") is None
          and bool(provisional.get("provisional_reason"))
          and d["before"]["hint"] == provisional.get("provisional_reason")
          and d["before"]["placeholder"] == "" and d["asks_after"] > 0
          and "32,768" in d["after"]["hint"] and "32,768" in d["paused"]["pause"]
          and d["paused"]["pause_shown"], json.dumps(d))
    check("F05 hosted preview with a fixed reply overlay keeps its established number without donor facts",
          not fixture["previews"][f"{GPT}|"].get("provisional")
          and fixture["previews"][f"{GPT}|"]["arrival_window"] == 96_000)
    check("F06 the model caption does not promise automatic sizing beside a chosen window",
          "auto-sized generously" not in block)

    d = fixture["api_boundary"]
    check("C01 absent API donor suppresses the small-window claim until same-handle reply facts exist",
          d["absent"].get("provisional") is True
          and d["absent"].get("arrival_window") is None
          and not d["absent"].get("warnings")
          and d["same"].get("provisional") is False
          and d["same"].get("arrival_window") == 10000, json.dumps(d))
    for key in ("chip_put", "chip_plan"):
        d = got[key]
        check(f"C02 {key}: resume chips cannot redirect preparation; confirmation captures its station",
              d["disabled"] and d["restored"] and d["name"] == d["state"] == "prepped"
              and d["snap"]["pause_shown"] and "MOVE IN prepped" in d["snap"]["pause"]
              and ("100,000" if key == "chip_put" else "110,000") in d["snap"]["pause"]
              and d["applied"] == ["/api/transporter/stations/prepped/movein/apply"]
              and all("/prepped/" in p for p in d["posts"]), json.dumps(d))
    d = got["chip_movein"]
    check("C03 move-in locks station selection and restores it after the request",
          d["during"] == {"name": "prepped", "state": "prepped", "disabled": True}
          and d["restored"], json.dumps(d))
    d = got["name_pause"]
    check("C04 changing the name at a completed pause removes its old confirmation",
          not d["pause_shown"] and d["pause"] == "" and d["select"] == SONNET, json.dumps(d))
    d = got["advanced_plan"]
    check("C07 Advanced selection shares the running guard and withdraws a completed pause",
          d["during"] == {"name": "prepped", "state": "prepped"}
          and d["name"] == "derived" and not d["after"]["pause_shown"]
          and d["after"]["select"] == SONNET, json.dumps(d))
    d = got["lost_save"]
    check("C05 lost save acknowledgement is reconciled and retry reshapes the saved choice",
          "Nothing was saved" not in d["first"]["stop"] and d["reads"] >= 4
          and d["retried"]["saved"]["window"] == 100000
          and d["retried"]["reshaped"] == {"emit": 1, "trust": 1, "rehearse": 1}
          and d["retried"]["pause_shown"], json.dumps(d))
    d = got["reload_save"]
    check("C06 fresh page compares durable emit target/budget; matching work is reused on the next press",
          d["first"]["reshaped"] == {"emit": 1, "trust": 1, "rehearse": 1}
          and d["second"]["reshaped"] == d["first"]["reshaped"]
          and "100,000" in d["first"]["pause"], json.dumps(d))

    d = got["inputs_changed"]
    check("C06b (O1-01) a prepared station whose history or identity blocks changed since its emit: "
          "the card builds, trust-checks and rehearses again before the pause, once; matching work is "
          "reused on the next press",
          d["first"]["reshaped"] == {"emit": 1, "trust": 1, "rehearse": 1}
          and d["first"]["pause_shown"]
          and d["second"]["reshaped"] == d["first"]["reshaped"]
          and d["second"]["pause_shown"], json.dumps(d))

    d = got["picked_other"]
    check("C06c (O1-02) a file picked for a station that already holds a different export: the card stops, "
          "names both files, uploads and parses nothing, and never reaches the pause",
          d["snap"]["stop_shown"] and not d["snap"]["pause_shown"]
          and "chats-2026-10-11.json" in d["snap"]["stop"] and "export.json" in d["snap"]["stop"]
          and "nothing was uploaded" in d["snap"]["stop"]
          and d["uploads"] == 0 and d["parses"] == 0 and d["plans"] == 0
          and _not_reshaped(d["snap"]), json.dumps(d))
    d = got["picked_same"]
    check("C06d (O1-02) the same export picked again: the server confirms the content (once — the "
          "file is then let go), nothing is parsed or rebuilt, the pause shows — on every press",
          d["first"]["pause_shown"] and _not_reshaped(d["first"])
          and d["second"]["pause_shown"] and _not_reshaped(d["second"])
          and d["uploads"] == 1 and d["parses"] == 0
          and "same content" in d["source_row"], json.dumps(d))
    d = got["picked_changed"]
    check("C06e (O1-02) a picked file with a held export's name but different content: the server's "
          "refusal is shown, nothing is parsed or rebuilt, no pause",
          d["snap"]["stop_shown"] and not d["snap"]["pause_shown"]
          and "DIFFERENT export" in d["snap"]["stop"] and d["parses"] == 0
          and _not_reshaped(d["snap"]), json.dumps(d))
    d = got["two_exports"]
    check("C06f (O1-02) a station holding two exports: the export row names both; the card "
          "stops instead of parsing the first by name, and says where to choose",
          "chats-2026-10-01.json" in d["source_row"] and "chats-2026-10-11.json" in d["source_row"]
          and d["snap"]["stop_shown"] and d["parses"] == 0
          and "chats-2026-10-01.json" in d["snap"]["stop"]
          and "chats-2026-10-11.json" in d["snap"]["stop"]
          and "Advanced → 2 · Parse" in d["snap"]["stop"]
          and not d["snap"]["pause_shown"], json.dumps(d))

    d = got["fresh_export"]
    check("C06k (review fix) a prepared station given a fresher export that was never parsed: the card "
          "stops at the parse on every press, names both files and the one the history came from, "
          "rebuilds nothing and never reaches the pause — also when the status does not say which "
          "exports the parse covers",
          all(x["stop_shown"] and not x["pause_shown"]
              and "chats-2026-10-10.json" in x["stop"] and "chats-2026-10-11.json" in x["stop"]
              and "Advanced → 2 · Parse" in x["stop"] and _not_reshaped(x)
              for x in (d["first"], d["second"], d["untold"]))
          and "was parsed from chats-2026-10-10.json, before chats-2026-10-11.json was added"
              in d["first"]["stop"]
          and d["parse_row"].get("state") == "stopped"
          and d["parses"] == 0 and d["donors"] == 0 and d["plans"] == 0, json.dumps(d))
    check("C06l (review fix) once the export he means is parsed under Advanced, the next press "
          "carries on to the pause and the parse row names that export",
          d["after"]["pause_shown"] and not d["after"]["stop_shown"]
          and "parsed from chats-2026-10-11.json" in d["after_row"], json.dumps(d))

    d = got["file_carry"]
    check("C06m (review fix) a picked export is used for one being only: it stays picked while the name "
          "is typed, goes into that being's station, and is NOT uploaded into the next name's station",
          d["kept"] and d["first"]["held"] == ["first-being.json"]
          and d["first"]["picked"] == 0 and d["first"]["file"] is None
          and "first-being.json is in first's station" in d["first"]["note"]
          and d["uploads"] == 1 and d["other_held"] == []
          and d["snap"]["stop_shown"] and "no file picked" in d["snap"]["stop"]
          and not d["snap"]["pause_shown"], json.dumps(d))

    d = got["long_turn_pause"]
    check("C06g (O1-03) one long turn left out of live memory: the pause never says the whole history "
          "rides live (API model or local default) and counts turns, not messages; with nothing left "
          "out it still says so",
          "whole imported history" not in d["prepped"]
          and "11 of 12 imported turns ride in live memory" in d["prepped"]
          and "Only 11 of 12" in d["prepped"]
          and "whole imported history" not in d["derived"]
          and "11 of 12 imported turns ride in live memory" in d["derived"]
          and "the whole imported history rides in live memory" in d["plain"], json.dumps(d))
    d = got["archival_pause"]
    check("C06q (F-T2) the history-package tier: the pause counts only the turns that are imported "
          "(30 of 200 parsed), says the other 170 are NOT imported, names the package file and the "
          "step that places it, and never counts them as imported; the default tier reads as before",
          "170 older turn(s) are NOT imported" in d["prepped"]
          and "out/history_package.md" in d["prepped"] and "Memory room" in d["prepped"]
          and "section 11" in d["prepped"]
          and "all 30 imported turns ride in live memory" in d["prepped"]
          and "of 200" not in d["prepped"] and "whole imported history" not in d["prepped"]
          and "170 older turn(s) are NOT imported" in d["derived"]
          and "17 of 30 imported turns ride in live memory" in d["derived"]
          and "of 200" not in d["derived"]
          and "NOT imported" not in d["plain"]
          and "30 of 200 imported turns ride in live memory" in d["plain"], json.dumps(d))
    d = got["overlap_parse"]
    check("C06r (audit T2) overlapping chats: the parse row and the pause say how many "
          "overlap in time, that turns arrive woven together in time order, and to carry "
          "them one at a time — a notice, not a refusal, and not 'interleaved'",
          "2 chats overlap in time" in d["warn"]
          and "woven together in time order" in d["warn"]
          and "Carry them one at a time" in d["warn"]
          and "interleaved" not in d["warn"] and "interleaved" not in d["pause"]
          and d["pause_shown"] and not d["stop_shown"]
          and "2 chats overlap in time" in d["pause"]
          and "MOVE IN prepped" in d["pause"], json.dumps(d))
    d = got["overlap_resume"]
    check("C06s (audit T2) a station already parsed still says the overlap at the pause "
          "(the count is in the parse report; parse is not run again)",
          d["parses"] == 0 and d["pause_shown"] and not d["stop_shown"]
          and "2 chats overlap in time" in d["pause"]
          and "woven together in time order" in d["pause"]
          and "Carry them one at a time" in d["pause"]
          and "MOVE IN prepped" in d["pause"], json.dumps(d))
    d = got["details_left_parse"]
    check("C06w (Y) a kept <details> section is named on the parse row, not called a reasoning block",
          "1 assistant turn still contains a <details> section" in d["warn"]
          and "read that turn" in d["warn"]
          and "ordinary text or a reasoning block that was not closed" in d["warn"]
          and "still contains a reasoning block" not in d["warn"], json.dumps(d))
    d = got["attachments_parse"]
    check("C06t (audit T4) the card's dropped count includes attachments, and says they were not carried",
          "3 dropped" in d["note"] and "3 attachments were not carried" in d["warn"]
          and "0 dropped" not in d["note"], json.dumps(d))
    d = got["long_turn_parse"]
    check("C06h (O1-03) the parse row says how many turns are very long, with the length the SERVER "
          "counted against (never a number of the page's own), and does not claim they never ride live",
          "3 turn(s) are over 12,000 characters" in d["warn"]
          and "8,000" not in d["warn"] and "never rides" not in d["warn"]
          and "a bigger arrival window carries longer turns" in d["warn"]
          and "8,000" not in _card_parse_source(), json.dumps(d))

    d = got["too_long"]
    check("C06i (O1-07) a history at the message ceiling: the card stops right after the parse, before "
          "any donor or rehearsal, states the ceiling and the remedy — and stops again on the next "
          "press without parsing twice",
          all(x["stop_shown"] and not x["pause_shown"] and "20,000 messages" in x["stop"]
              and "tick fewer conversations" in x["stop"]
              and "history package for the Memory room" in x["stop"]
              and _not_reshaped(x) for x in (d["first"], d["second"]))
          and d["parses"] == 1 and d["donors"] == 0 and d["parse_row"] == "stopped", json.dumps(d))
    d = got["too_long_rehearse"]
    check("C06j (O1-07) the rehearsal's own too-long refusal carries the same remedy, not the generic one",
          d["snap"]["stop_shown"] and "history exceeds 20000 messages" in d["snap"]["stop"]
          and "tick fewer conversations" in d["snap"]["stop"]
          and "re-emit; re-rehearse" not in d["snap"]["stop"], json.dumps(d))

    d = got["local_resident"]
    check("C06n (O1-08) another being lives on a local model: before the first step that loads the "
          "local default on the graphics card the card asks once, naming the being and its model; "
          "Cancel stops with nothing started (no donor, trust-check or rehearsal) and the way forward",
          d["asks_declined"] == 1 and "resident-01 (openai-proxy/some-body) lives on a local model" in d["first_ask"]
          and "graphics card" in d["first_ask"]
          and d["declined"]["stop_shown"] and not d["declined"]["pause_shown"]
          and "stopped before using the graphics card" in d["declined"]["stop"]
          and "Nothing was started" in d["declined"]["stop"]
          and "Well-Being Center" in d["declined"]["stop"]
          and d["declined_posts"] == {"donors": 0, "trusts": 0, "rehearses": 0}, json.dumps(d))
    check("C06o (O1-08) pressing again asks again (nothing was remembered); OK goes on to the pause, "
          "asked once for the whole run; a station with no such resident is not asked at all, and a "
          "read that fails holds nothing up",
          d["asks_ok"] == 2 and d["went_on"]["pause_shown"] and "MOVE IN prepped" in d["went_on"]["pause"]
          and d["asks_after_other"] == 2 and d["other"]["pause_shown"]
          and d["unread"]["pause_shown"] and d["donors"] == 3, json.dumps(d))
    d = got["station_switch_parse"]
    check("C06v (M) changing station on the card drops the previous station's parse file and chat picks",
          d["partial"]["sourceFile"] == "old.json" and d["partial"]["checked"] == 1
          and d["retyped"]["sourceFile"] == "old.json" and d["retyped"]["checked"] == 1
          and d["cleared"]["sourceFile"] is None and d["cleared"]["provider"] is None
          and d["cleared"]["chats"] is None and d["cleared"]["checked"] == 0
          and d["cleared"]["lastParse"] is None and d["cleared"]["plan"] is None
          and d["cleared"]["parseDisabled"] and d["cleared"]["panelHidden"]
          and d["stayed"] == "stay.json" and d["checked"] == 1, json.dumps(d))
    d = got["advanced_residents"]
    check("C06u (A) Advanced trust-check and donor ask the card's residents question and do not "
          "post if declined; move-in apply does not ask (it does not start a model)",
          d["trust_declined"]["asks"] == 1 and d["trust_declined"]["trusts"] == 0
          and "resident-01 (openai-proxy/some-body) lives on a local model" in d["first_ask"]
          and d["asks_after_plan"] == 1
          and d["donor_declined"]["asks"] == 2 and d["donor_declined"]["donors"] == 0
          and d["asks_before_move"] == 2 and d["asks_after_move"] == 2
          and d["moveins"] == 1
          and d["rehearses"] == 1, json.dumps(d))
    d = got["card_in_use"]
    check("C06p (O1-08) the server's 'the graphics card is in use' refusal carries its own remedy "
          "(wait for the turn or day; nothing started), not the step's generic one; no question is "
          "asked when no being lives on a local model",
          d["snap"]["stop_shown"] and "the graphics card is in use" in d["snap"]["stop"]
          and "resident-01 is mid-turn" in d["snap"]["stop"]
          and "Wait for that turn or day to end" in d["snap"]["stop"]
          and "The donor provision refused" not in d["snap"]["stop"] and d["asked"] == 0, json.dumps(d))

    for key in ("stale_chip_status", "stale_advanced_status", "stale_hash_status"):
        d = got[key]
        check(f"C08 {key}: obsolete status continuation cannot adopt or render over a newer pause",
              d["before"] == d["after"] and d["obsolete_reads"] == 0
              and d["after"]["shownFor"] == "derived" and d["after"]["select"] == SONNET
              and d["after"]["pause_shown"] and "MOVE IN derived" in d["after"]["pause"], json.dumps(d))
    d = got["capped_reports"]
    check("C09 capped retained history reuses matching preparation on two unchanged presses",
          len(d["reports"]) == 20 and not any(n.startswith("emit-") for n in d["reports"])
          and _not_reshaped(d["first"]) and _not_reshaped(d["second"])
          and ARRIVING in d["second"]["pause"], json.dumps(d))

    d = got["typed_name"]
    check("A01 a TYPED name adopts the station: the selector shows the saved "
          "model, the line under the name says model + window, and pressing "
          "the button writes NOTHING — still GPT-4o at 110,000 at the pause",
          d["before"]["select"] == ""
          and d["typed"]["select"] == GPT
          and d["typed"]["name_hint"] == f"Existing station — {SAVED_WORDS}."
          and _no_writes(d["pressed"])
          and d["pressed"]["saved"] == {"handle": GPT, "window": 110000}
          and d["pressed"]["pause_shown"] and not d["pressed"]["stop_shown"]
          and ARRIVING in d["pressed"]["pause"]
          and d["pressed"]["station_row"] == f"station: prepped · {SAVED_WORDS}"
          and _not_reshaped(d["pressed"]),
          json.dumps({"typed": {k: d["typed"][k] for k in
                                ("select", "name_hint")},
                      "pressed": {k: d["pressed"][k] for k in
                                  ("writes", "saved", "station_row", "pause",
                                   "stop")}}))

    d = got["local_default"]
    check("A02 a deliberate change to Local default, on a station whose saved "
          "model the page has shown, removes it: exactly one DELETE, the card "
          "re-shapes, and the pause says the local default",
          d["typed"]["select"] == GPT
          and d["pressed"]["writes"] == [{"method": "DELETE", "body": None}]
          and d["pressed"]["saved"] is None
          and _reshaped_once(d["pressed"])
          and d["pressed"]["pause_shown"]
          and "Arriving on the local default (32K window)."
              in d["pressed"]["pause"]
          and d["pressed"]["station_row"]
              == "station: prepped · no saved model (the local default)"
          and d["pressed"]["name_hint"]
              == "Existing station — no saved model (the local default).",
          json.dumps({"typed_select": d["typed"]["select"],
                      "pressed": {k: d["pressed"][k] for k in
                                  ("writes", "saved", "reshaped",
                                   "station_row", "name_hint")}}))

    d = got["unseen_untouched"]
    check("A03 the last guard: the page could not show the saved choice (its "
          "read failed) and the Steward touched nothing — the run shows it, "
          "writes nothing, and goes on to the pause on GPT-4o at 110,000",
          d["typed"]["select"] == "" and d["typed"]["name_hint"] == ""
          and d["pressed"]["select"] == GPT
          and _no_writes(d["pressed"])
          and d["pressed"]["saved"] == {"handle": GPT, "window": 110000}
          and d["pressed"]["pause_shown"] and not d["pressed"]["stop_shown"]
          and ARRIVING in d["pressed"]["pause"]
          and d["pressed"]["name_hint"] == f"Existing station — {SAVED_WORDS}.",
          json.dumps({"typed": d["typed"]["select"],
                      "pressed": {k: d["pressed"][k] for k in
                                  ("select", "writes", "saved", "pause",
                                   "stop")}}))

    d = got["unseen_touched"]
    check("A04 the same, but the Steward had picked a model himself: the run "
          "stops, shows what the station holds and changes nothing; the next "
          "press goes on, still writing nothing",
          d["typed"]["select"] == SONNET
          and d["first"]["stop_shown"] and not d["first"]["pause_shown"]
          and SAVED_WORDS in d["first"]["stop"]
          and "Nothing was changed" in d["first"]["stop"]
          and d["first"]["select"] == GPT
          and _no_writes(d["first"])
          and d["second"]["pause_shown"] and not d["second"]["stop_shown"]
          and _no_writes(d["second"])
          and d["second"]["saved"] == {"handle": GPT, "window": 110000}
          and ARRIVING in d["second"]["pause"],
          json.dumps({"typed": d["typed"]["select"],
                      "first": {k: d["first"][k] for k in
                                ("select", "writes", "stop")},
                      "second": {k: d["second"][k] for k in
                                 ("writes", "saved", "pause")}}))

    d = got["chip_and_link"]
    check("A05 a #station= link and a resume chip adopt the same way, and "
          "every chip says what its station holds",
          d["link"]["select"] == GPT
          and d["link"]["name_hint"] == f"Existing station — {SAVED_WORDS}."
          and d["link"]["station_row"] == f"station: prepped · {SAVED_WORDS}"
          and d["chips"] == [
              f"resume: prepped (warm-start ready) · {SAVED_WORDS}",
              "resume: plain (warm-start ready) · no saved model (the local "
              "default)",
              f"resume: derived (warm-start ready) · saved model {SONNET} · "
              "the derived window"]
          and d["plain"]["select"] == ""
          and d["plain"]["name_hint"]
              == "Existing station — no saved model (the local default)."
          and d["derived"]["select"] == SONNET
          and d["derived"]["name_hint"]
              == f"Existing station — saved model {SONNET} · the derived "
                 "window."
          and _no_writes(d["derived"]),
          json.dumps({"link": {k: d["link"][k] for k in
                               ("select", "name_hint", "station_row")},
                      "chips": d["chips"],
                      "plain": d["plain"]["name_hint"],
                      "derived": d["derived"]["name_hint"]}))

    d = got["model_change"]
    check("A06 a deliberate change of model is saved (one PUT of that model) "
          "and the card re-shapes",
          d["pressed"]["writes"] == [{"method": "PUT",
                                      "body": {"handle": SONNET}}]
          and d["pressed"]["saved"] == {"handle": SONNET, "window": None}
          and _reshaped_once(d["pressed"])
          and d["pressed"]["pause_shown"]
          and f"Arriving on {SONNET}" in d["pressed"]["pause"]
          and d["pressed"]["station_row"]
              == f"station: prepped · saved model {SONNET} · the derived "
                 "window",
          json.dumps({k: d["pressed"][k] for k in
                      ("writes", "saved", "reshaped", "station_row")}))

    d = got["off_list"]
    check("A07 a saved model that has left the list: the selector keeps it as "
          "a selected placeholder, the note and the line under the name say "
          "so, and an untouched press does NOT delete it",
          d["typed"]["select"] == PRUNED
          and d["typed"]["target_note"]
              == f"saved target '{PRUNED}' is no longer on the curated list "
                 "— pick again"
          and d["typed"]["name_hint"]
              == f"Existing station — saved model {PRUNED} · window 150,000 "
                 "tokens."
          and _no_writes(d["pressed"])
          and d["pressed"]["saved"] == {"handle": PRUNED, "window": 150000}
          and d["pressed"]["pause_shown"],
          json.dumps({"typed": {k: d["typed"][k] for k in
                                ("select", "target_note", "name_hint")},
                      "pressed": {k: d["pressed"][k] for k in
                                  ("writes", "saved")}}))

    d = got["new_station"]
    check("A08 a NEW station still saves the model the Steward picked (one "
          "PUT, after the station is created) and runs to the pause",
          d["typed"]["name_hint"] == "" and d["created"] == 1
          and d["pressed"]["writes"] == [{"method": "PUT",
                                          "body": {"handle": GPT}}]
          and d["pressed"]["saved"] == {"handle": GPT, "window": None}
          and d["pressed"]["pause_shown"] and not d["pressed"]["stop_shown"]
          and f"Arriving on {GPT}" in d["pressed"]["pause"],
          json.dumps({"created": d["created"],
                      "pressed": {k: d["pressed"][k] for k in
                                  ("writes", "saved", "stop")}}))

    d = got["name_changes"]
    check("A09 leaving an adopted station for a new name drops ITS saved "
          "model from the selector; a model the Steward chose himself stays "
          "his and is saved to the new station only",
          d["adopted"] == GPT and d["left_untouched"] == ""
          and d["hint_new"] == "" and d["back"] == GPT
          and d["left_touched"] == SONNET
          and d["pressed"]["writes"] == [{"method": "PUT",
                                          "body": {"handle": SONNET}}]
          and d["pressed"]["saved"] == {"handle": SONNET, "window": None}
          and d["prepped_saved"] == {"handle": GPT, "window": 110000},
          json.dumps({k: d[k] for k in ("adopted", "left_untouched", "back",
                                        "left_touched", "prepped_saved")}
                     | {"writes": d["pressed"]["writes"]}))

    d = got["reshape_again"]

    def ran(n: int) -> dict:
        return {"emit": n, "trust": n, "rehearse": n}

    check("R01 a second and a third change of model in one page session each "
          "re-run emit, trust-check and rehearse (not only the first)",
          d["first"] == ran(1) and d["second"] == ran(2)
          and d["third"] == ran(3)
          and [w["method"] for w in d["writes"]] == ["PUT", "DELETE", "PUT"]
          and d["saved"] == {"handle": GPT, "window": None}
          and f"Arriving on {GPT}" in d["pause"],
          json.dumps({k: d[k] for k in ("first", "second", "third", "writes",
                                        "saved")}))
    check("R02 a press with nothing changed re-runs nothing — before any "
          "change, and again after one",
          d["untouched"] == ran(0) and d["idle"] == d["first"] == ran(1),
          json.dumps({k: d[k] for k in ("untouched", "first", "idle")}))

    # ── the "Window (tokens)" field ──────────────────────────────────────────
    up, down = fixture["previews"], fixture["previews_down"]

    def said(table, handle, window=None) -> dict:
        return table.get(f"{handle}|{'' if window is None else window}") or {}

    refusal_small = said(up, GPT, 2_000).get("refusal")
    warn_118 = said(up, GPT, 118_000).get("warnings") or []
    warn_150 = said(up, GPT, 150_000).get("warnings") or []
    check("W00 the router itself answered every choice the scenarios ask "
          "about (the scripted API serves ITS sentences)",
          all(isinstance(v, dict) for v in list(up.values())
              + list(down.values()))
          and bool(refusal_small) and "4,096" in str(refusal_small)
          and len(warn_118) == 1 and "134,384" in warn_118[0]
          and len(warn_150) == 2
          and said(up, GPT).get("derived_window") == 96_000
          and said(down, GPT).get("derived_window") is None,
          json.dumps({"refusal": refusal_small, "w118": warn_118,
                      "w150": warn_150, "derived": said(up, GPT)}))

    html = CONSOLE.read_text(encoding="utf-8")
    m = re.search(r'<input\b[^>]*\bid="card-window"[^>]*>', html, re.S)
    tag = m.group(0) if m else ""
    m = re.search(r'<p\b[^>]*\bid="card-window-hint"[^>]*>', html, re.S)
    hint_tag = m.group(0) if m else ""
    start = html.find('<section id="home-card">')
    card_html = html[start:html.find("</section>", start)] if start >= 0 else ""
    small = [x for x in re.findall(r"font-size:\s*([0-9.]+)px", card_html)
             if float(x) < 16]
    check("W01 the field exists, labelled 'Window (tokens)', a plain text "
          "input with a numeric keypad hint, described by its hint line, "
          "between the selector and the button; no inline small text",
          '<label class="field" for="card-window">Window (tokens)</label>'
          in html
          and 'type="text"' in tag and 'inputmode="numeric"' in tag
          and 'aria-describedby="card-window-hint"' in tag
          and 'class="help"' in hint_tag
          and 'class="said refused hidden" id="card-window-refusal"'
              in card_html
          and 'class="said warned hidden" id="card-window-warnings"'
              in card_html
          # the server's sentences are full-strength text at 16.5px
          and re.search(r"\.said li \{\s*color: var\(--ink\); "
                        r"font-size: 16\.5px;", html) is not None
          and not small
          and 0 < html.find('id="card-target"') < html.find('id="card-window"')
          < html.find('id="btn-home"'),
          f"input={tag!r} hint={hint_tag!r} small={small}")

    LOCAL = ("The local default keeps its 32K window. Choose a model to set "
             "one.")
    EMPTY = "Leave empty for the derived window: 96,000 tokens."
    GOOD = "Window at arrival: 110,000 tokens. The derived window is 96,000."
    NOT_WHOLE = "Whole numbers only — for example 110000."

    def quiet(s: dict) -> bool:
        return (s.get("refusal") == [] and s.get("warnings") == []
                and not s.get("refusal_shown") and not s.get("warnings_shown"))

    d = got["field_new"]
    check("W02 no model chosen: the field is off, empty, and says why — on a "
          "fresh page and again when the Steward goes back to Local default",
          all(s.get("off") is True and s.get("value") == ""
              and s.get("hint") == LOCAL and s.get("placeholder") == ""
              and quiet(s) for s in (d["fresh"], d["back_to_local"])),
          json.dumps({"fresh": d["fresh"], "back": d["back_to_local"]}))

    check("W03 a model, the field empty: the derived window is told (hint "
          "line and placeholder), asked of the server once, with no window",
          d["empty"].get("off") is False and d["empty"].get("value") == ""
          and d["empty"].get("hint") == EMPTY
          and d["empty"].get("placeholder") == "96,000"
          and quiet(d["empty"]) and d["empty"].get("button_off") is False
          and d["asks_empty"] == [{"handle": GPT}]
          and d["repicked"].get("hint") == EMPTY,
          json.dumps({"empty": d["empty"], "asks": d["asks_empty"]}))

    check("W04 a good value (110000): the arrival window and the derived "
          "window are told; nothing refused, nothing warned, the button "
          "armed — and until the server answers the page claims no number "
          "for it ('checking…')",
          d["good"].get("hint") == GOOD and quiet(d["good"])
          and d["good"].get("button_off") is False
          and d["pending"].get("hint") == "Window at arrival: checking…"
          and quiet(d["pending"]),
          json.dumps({"pending": d["pending"], "good": d["good"]}))

    check("W05 too small (2000): the server's own refusal, word for word, "
          "under the field; the button is off until the field is cleared",
          d["small"].get("refusal") == [refusal_small]
          and d["small"].get("lines") == [f"Refused: {refusal_small}"]
          and d["small"].get("refusal_shown") is True
          and d["small"].get("warnings") == []
          and d["small"].get("hint") == EMPTY
          and d["small"].get("button_off") is True
          and d["cleared"].get("hint") == EMPTY and quiet(d["cleared"])
          and d["cleared"].get("button_off") is False,
          json.dumps({"small": d["small"], "cleared": d["cleared"]}))

    check("W06 too large: 118000 shows the server's own overrun warning, word "
          "for word, and stays a warning (the button armed); 150000 shows the "
          "window it lands on (128,000) and both of the plan's sentences",
          d["large"].get("hint")
          == "Window at arrival: 118,000 tokens. The derived window is 96,000."
          and d["large"].get("warnings") == warn_118
          and d["large"].get("lines") == [f"Warning: {warn_118[0]}"]
          and d["over_max"].get("labels") == ["Warning:", "Warning:"]
          and d["large"].get("warnings_shown") is True
          and d["large"].get("refusal") == []
          and d["large"].get("button_off") is False
          and d["over_max"].get("hint")
          == "Window at arrival: 128,000 tokens. The derived window is 96,000."
          and d["over_max"].get("warnings") == warn_150
          and d["over_max"].get("button_off") is False,
          json.dumps({"large": d["large"], "over_max": d["over_max"]}))

    bad = {t: s for t, s in d["bad"].items()
           if not (s.get("refusal") == [NOT_WHOLE] and s.get("warnings") == []
                   and s.get("labels") == ["Refused:"]
                   and s.get("button_off") is True and s.get("value") == t
                   and s.get("hint") == EMPTY)}
    check("W07 not a whole number: the page says so (the derived window still "
          "on show), the button is off, and nothing is asked of the server; "
          "'110,000' reads as 110000",
          len(d["bad"]) == 7 and not bad and d["asks_for_bad"] == 0
          and d["comma"].get("hint") == GOOD and quiet(d["comma"])
          and d["comma"].get("button_off") is False
          and {"handle": GPT, "window": "110000"} in d["asks"]
          and not any("," in str(a.get("window", "")) for a in d["asks"]),
          json.dumps({"bad": bad, "asks_for_bad": d["asks_for_bad"],
                      "comma": d["comma"]}))

    check("W08 saving sends the window WITH the model — PUT {handle, window: "
          "110000} once the station exists — and the pause, the Station ready "
          "row and the line under the name all say it",
          d["pressed"]["writes"] == [{"method": "PUT",
                                      "body": {"handle": GPT,
                                               "window": 110000}}]
          and d["pressed"]["saved"] == {"handle": GPT, "window": 110000}
          and d["pressed"]["pause_shown"] and not d["pressed"]["stop_shown"]
          and ARRIVING in d["pressed"]["pause"]
          and d["pressed"]["station_row"] == f"station: newbie · {SAVED_WORDS}"
          and d["pressed"]["name_hint"] == f"Existing station — {SAVED_WORDS}.",
          json.dumps({k: d["pressed"][k] for k in
                      ("writes", "saved", "station_row", "name_hint", "stop")}))

    d = got["field_adopted"]
    check("W09 adoption fills the field with the station's saved window; a "
          "change of model empties it (that model's derived window is told); "
          "back on the saved model it returns",
          d["adopted"].get("value") == "110000"
          and d["adopted"].get("hint") == GOOD
          and d["other_model"].get("value") == ""
          and d["other_model"].get("hint")
          == "Leave empty for the derived window: 200,000 tokens."
          and d["back"].get("value") == "110000"
          and d["back"].get("hint") == GOOD,
          json.dumps({k: d[k] for k in ("adopted", "other_model", "back")}))

    check("W10 a change of the window alone is saved (PUT with the new "
          "window) and the card re-shapes for it",
          d["changed"].get("hint")
          == "Window at arrival: 100,000 tokens. The derived window is 96,000."
          and d["pressed_changed"]["writes"]
          == [{"method": "PUT", "body": {"handle": GPT, "window": 100000}}]
          and d["pressed_changed"]["saved"]
          == {"handle": GPT, "window": 100000}
          and _reshaped_once(d["pressed_changed"])
          and f"Arriving on {GPT} · window 100,000 tokens (the station's "
              "saved window)" in d["pressed_changed"]["pause"],
          json.dumps({k: d["pressed_changed"][k] for k in
                      ("writes", "saved", "reshaped", "stop")}))

    check("W11 clearing the field sends NO window (PUT {handle} only): the "
          "saved window is removed, the card re-shapes, and the pause says the "
          "derived window",
          d["emptied"].get("hint") == EMPTY
          and d["pressed_cleared"]["writes"][1:]
          == [{"method": "PUT", "body": {"handle": GPT}}]
          and d["pressed_cleared"]["saved"] == {"handle": GPT, "window": None}
          and d["pressed_cleared"]["reshaped"]
          == {"emit": 2, "trust": 2, "rehearse": 2}
          and f"Arriving on {GPT} · window 96,000 tokens (the derived window)"
              in d["pressed_cleared"]["pause"]
          and d["pressed_cleared"]["station_row"]
          == f"station: prepped · saved model {GPT} · the derived window",
          json.dumps({k: d["pressed_cleared"][k] for k in
                      ("writes", "saved", "reshaped", "station_row", "pause")}))

    d = got["pause_parity"]
    phrases = {"prepped": "window 110,000 tokens (the station's saved window)",
               "derived": "window 200,000 tokens (the derived window)",
               "unknown": "window unknown"}
    off = {n: d[n] for n, p in phrases.items()
           if not (p in d[n]["pause"] and p in d[n]["stage6"]
                   and d[n]["writes"] == 0)}
    check("W12 the one card's pause and the stage-by-stage move-in plan say "
          "the arrival window in the SAME words — saved, derived and unknown "
          "— from one function",
          # (the definition, the plan row, the pause — and no other wording)
          not off and block.count("arrivalWindowText(plan)") == 3
          and "function arrivalWindowText(plan)" in block
          and block.count("(the station's saved window)") == 1
          and block.count("(the derived window)") == 1,
          json.dumps({"off": off,
                      "calls": block.count("arrivalWindowText(plan)")}))

    d = got["field_registry_down"]
    check("W13 the registry cannot be read: no number is invented — the hint "
          "names none, the server's own sentence is shown, and a typed window "
          "is 'not known just now' (never refused)",
          d["empty"].get("hint") == "Leave empty for the derived window."
          and d["empty"].get("placeholder") == ""
          and d["empty"].get("warnings") == said(down, GPT).get("warnings")
          and len(d["empty"].get("warnings") or []) == 1
          and "model registry" in d["empty"]["warnings"][0]
          and d["typed"].get("hint") == "Window at arrival: not known just now."
          and d["typed"].get("warnings")
          == said(down, GPT, 110_000).get("warnings")
          and d["typed"].get("refusal") == []
          and d["typed"].get("button_off") is False,
          json.dumps(d))

    d = got["field_refused_put"]
    check("W14 the last backstop: the page could not ask, so it claims "
          "nothing — and when the Steward presses with a window the server "
          "refuses, nothing is saved and the stop says the server's sentence",
          d["empty"].get("hint") == "Leave empty for the derived window."
          and d["typed"].get("hint") == "Leave empty for the derived window."
          and d["typed"].get("refusal") == []
          and d["typed"].get("button_off") is False
          and d["pressed"]["writes"]
          == [{"method": "PUT", "body": {"handle": GPT, "window": 2000}}]
          and d["pressed"]["saved"] is None
          and d["pressed"]["stop_shown"] and not d["pressed"]["pause_shown"]
          and str(refusal_small) in d["pressed"]["stop"]
          and "The station now holds no saved model" in d["pressed"]["stop"],
          json.dumps({"typed": d["typed"],
                      "pressed": {k: d["pressed"][k] for k in
                                  ("writes", "saved", "stop")}}))

    d = got["unseen_window"]
    check("W16 the last guard counts the window too: the same model as the "
          "station holds but the Steward's own window, on a station the page "
          "could not show — the run stops, shows the saved 110,000, changes "
          "nothing; the next press goes on",
          d["typed"]["select"] == GPT
          and d["typed"]["field"].get("value") == "100000"
          and d["first"]["stop_shown"] and not d["first"]["pause_shown"]
          and SAVED_WORDS in d["first"]["stop"]
          and "Nothing was changed" in d["first"]["stop"]
          and d["first_field"].get("value") == "110000"
          and _no_writes(d["first"])
          and d["second"]["pause_shown"] and _no_writes(d["second"])
          and d["second"]["saved"] == {"handle": GPT, "window": 110000}
          and ARRIVING in d["second"]["pause"],
          json.dumps({"typed": d["typed"], "first_field": d["first_field"],
                      "first": {k: d["first"][k] for k in
                                ("writes", "stop", "saved")}}))

    d = got["off_list"]
    check("W17 a saved model the selector cannot show: the window field is "
          "off and says the saved window stays as it is (never 'the local "
          "default')",
          (d.get("field") or {}).get("off") is True
          and (d.get("field") or {}).get("value") == ""
          and (d.get("field") or {}).get("hint")
          == "The saved window stays as it is: 150,000 tokens.",
          json.dumps(d.get("field")))

    d = got["pause_withdrawn"]
    press_again = 'press "Bring prepped home" again'
    check("W18 the gate never outlives what it states: a window typed (or a "
          "model picked) AT the pause takes the typed-phrase gate away until "
          "the button is pressed again — which saves the change and states "
          "the arrival afresh",
          d["paused"]["shown"] and ARRIVING in d["paused"]["text"]
          and d["after_window"]["shown"] is False
          and d["after_window"]["text"] == ""
          and d["after_window"]["movein_state"] == "todo"
          and press_again in d["after_window"]["movein_row"]
          and d["repaused"]["shown"]
          and f"Arriving on {GPT} · window 100,000 tokens (the station's "
              "saved window)" in d["repaused"]["text"]
          and d["saved"] == {"handle": GPT, "window": 100000}
          and d["after_model"]["shown"] is False
          and press_again in d["after_model"]["movein_row"]
          and d["writes"] == [{"method": "PUT",
                               "body": {"handle": GPT, "window": 100000}}],
          json.dumps(d))

    d = got["other_stations_display"]
    check("A10 controls still showing ANOTHER station's saved model and "
          "window (untouched) are not a choice for a new station: pressing the "
          "button for the new name writes no target — it arrives on the local "
          "default, and the other station keeps what it holds",
          d["shown"] == {"select": GPT, "window": "110000"}
          and d["still"] == {"select": GPT, "window": "110000"}
          and _no_writes(d["pressed"])
          and d["pressed"]["saved"] is None
          and d["pressed"]["select"] == ""
          and d["pressed"]["pause_shown"]
          and "Arriving on the local default (32K window)."
              in d["pressed"]["pause"]
          and d["prepped_saved"] == {"handle": GPT, "window": 110000},
          json.dumps({"shown": d["shown"], "still": d["still"],
                      "pressed": {k: d["pressed"][k] for k in
                                  ("writes", "saved", "select")}}))

    numbers = [n for n in ("4096", "4,096", "12288", "12,288", "2048",
                           "200000", "200,000", "0.75", "32768", "32,768",
                           "16384", "16,384")
               if n in block]
    check("W15 the page holds none of the server's window numbers (no window "
          "arithmetic in JavaScript) and never says 'the model's default'",
          not numbers and "the model's default" not in html,
          f"numbers_in_script={numbers}")

    global _words
    _words = {"local": got["field_new"]["fresh"],
              "empty": got["field_new"]["empty"],
              "good": got["field_new"]["good"],
              "small": got["field_new"]["small"],
              "large": got["field_new"]["large"],
              "over_max": got["field_new"]["over_max"],
              "not_whole": got["field_new"]["bad"].get("110k"),
              "unknown": got["field_registry_down"]["empty"]}

    print()
    if _fails:
        print(f"FAIL — {_fails} Threshold page check(s) failed")
        return 1
    print("PASS — the Threshold card shows what a station holds before it "
          "writes, never loses it by default, and lets the Steward set the "
          "arrival window in the server's own words")
    return 0


_words: dict = {}


def _print_words() -> None:
    """The exact lines the Steward sees beside "Window (tokens)", as the page
    rendered them just now (model: GPT-4o 2024-11-20)."""
    if not _words:
        return
    print()
    print('What the Steward sees beside "Window (tokens)" (as rendered just '
          'now; model GPT-4o 2024-11-20):')
    for label, key, typed in (("no model chosen", "local", ""),
                              ("the field empty", "empty", ""),
                              ("a good value", "good", "110000"),
                              ("too small", "small", "2000"),
                              ("too large", "large", "118000"),
                              ("above the model's maximum", "over_max",
                               "150000"),
                              ("not a whole number", "not_whole", "110k"),
                              ("registry unreadable", "unknown", "")):
        s = _words.get(key) or {}
        print(f"  {label}" + (f" (typed {typed})" if typed else "") + ":")
        print(f"      under the field : {s.get('hint')}")
        for line in s.get("lines") or []:
            print(f"      then            : {line}")
        print(f"      the button      : "
              f"{'off' if s.get('button_off') else 'armed'}"
              + ("   (the field itself is off)" if s.get("off") else ""))


def main() -> int:
    print("Probe — Threshold page: a station's saved model and window are "
          "shown, never silently lost; the window field speaks the server's "
          "words")
    block = _script_block(CONSOLE.read_text(encoding="utf-8"))
    rc = run(block)
    _print_words()

    # ── T01 harness self-test: a page script that CRASHES under node must make
    # this probe FAIL — a nonzero node exit is a failed test, never "node
    # unavailable". Skipped only without node.
    if shutil.which("node"):
        crash = block + "\nthrow new Error('synthetic page crash');\n"
        with contextlib.redirect_stdout(io.StringIO()):
            crash_rc = run(crash)
        ok = crash_rc != 0
        print(f"  {'PASS' if ok else 'FAIL'}  T01 self-test: the same script "
              f"with a synthetic throw makes this probe fail (got {crash_rc})")
        if not ok:
            rc = 1
    else:
        print("  SKIP  T01 self-test — no `node` on PATH (dev-only)")
    return rc


if __name__ == "__main__":
    sys.exit(main())
