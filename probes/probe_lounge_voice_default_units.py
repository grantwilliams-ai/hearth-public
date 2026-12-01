#!/usr/bin/env python3
"""Probe — Lounge on Piper (2026-10-12): the Lounge's stock voice is the
default for every being, the other engine's profiles are kept but not offered,
and a reply that cannot be read aloud is said so on screen.

What is pinned:

  A  config._lounge_voices — the two optional settings in the voice file
     ("lounge_engine", "lounge_default"). Absent = exactly the old behaviour.
     Nothing falls back to the other engine, whatever is mistyped.
  B  GET /api/voices carries the default key; the health probe asks only the
     offered engine.
  C  the conversation relay (the REAL relay, a canned Letta stream, a stand-in
     for tts_synthesize): a voice that is not answering is told ONCE under the
     finished reply, is not asked for the remaining sentences, no other voice
     is tried and the turn is sent exactly once. A caller that sends no voice
     key (the phone, Telegram, the façade) sees nothing new.
  D  the page (index.html's own functions under node): the default is selected
     for a being with no saved voice; a saved voice that is no longer offered
     is replaced, remembered and SAID; a saved "(no voice)" is kept; the fixed
     sentences; the notice sits under its reply and sends nothing.

Hermetic: no speech engine, no model, no network, no vault write. The relay
cases reuse scripts/test_converse_spine.py's fakes; tts_synthesize, AudioCache,
the hashing, pysbd, clean_for_tts, /api/audio and the Web Audio queue are not
changed by this work and are only called or stubbed here.

Runner: .venv/bin/python probes/probe_lounge_voice_default_units.py
"""
from __future__ import annotations

import contextlib
import json
import logging
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(HERE))

import test_converse_spine as spine  # noqa: E402 — imports server under the synthetic env
from fastapi import HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from probe_lounge_history_send_units import _block  # noqa: E402

server = spine.server
config = server.config
PAGE = REPO / "index.html"

_fails = 0
_total = 0


def check(label: str, cond: bool, detail: str = "") -> None:
    global _fails, _total
    _total += 1
    if not cond:
        _fails += 1
    print(f"  {'PASS' if cond else 'FAIL'}  {label}"
          + (f"  — {detail}" if detail and not cond else ""))


# Synthetic profiles: two engines, generic names, addresses that are never
# called (tts_synthesize is a stand-in in every case that could reach one).
LEGACY_URL = "http://legacy-engine.invalid:1"
STOCK_URL = "http://stock-engine.invalid:2"
FILE = {
    "_comment": "synthetic",
    "profiles": [
        {"_section": "legacy"},
        {"key": "old_one", "name": "Old One", "engine": "chatterbox",
         "tts_url": LEGACY_URL, "voice": "one.wav", "model": "tts-1"},
        {"key": "old_two", "name": "Old Two", "engine": "chatterbox",
         "tts_url": LEGACY_URL, "voice": "two.wav", "model": "tts-1"},
        "not-a-profile",
        {"key": "stock_a", "name": "Stock A", "engine": "piper",
         "tts_url": STOCK_URL, "voice": "a", "model": "tts-1"},
        {"key": "stock_b", "name": "Stock B", "engine": "piper",
         "tts_url": STOCK_URL, "voice": "b", "model": "tts-1"},
    ],
}


def _keys(profiles) -> list[str]:
    return [p["key"] for p in profiles]


class _Warnings:
    def __enter__(self):
        self.lines: list[str] = []
        outer = self

        class _H(logging.Handler):
            def emit(self, record):
                outer.lines.append(record.getMessage())
        self._h = _H()
        config.log.addHandler(self._h)
        return self

    def __exit__(self, *a):
        config.log.removeHandler(self._h)
        return False


# ── A: the voice file's two settings ───────────────────────────────────────
def config_cases() -> None:
    profiles, default = config._lounge_voices(dict(FILE))
    check("A1 no settings: every profile is offered and there is no default "
          "(exactly as before)",
          _keys(profiles) == ["old_one", "old_two", "stock_a", "stock_b"]
          and default is None, f"{_keys(profiles)} {default}")

    profiles, default = config._lounge_voices({**FILE, "lounge_engine": "piper"})
    check("A2 lounge_engine: only that engine's profiles are offered, in file order",
          _keys(profiles) == ["stock_a", "stock_b"] and default is None,
          f"{_keys(profiles)} {default}")
    check("A2b no offered profile points at the other engine's address",
          all(p["tts_url"] == STOCK_URL for p in profiles))

    profiles, default = config._lounge_voices(
        {**FILE, "lounge_engine": "piper", "lounge_default": "stock_b"})
    check("A3 lounge_default names an offered profile: it is the default",
          default == "stock_b" and _keys(profiles) == ["stock_a", "stock_b"],
          f"{_keys(profiles)} {default}")

    with _Warnings() as w:
        profiles, default = config._lounge_voices(
            {**FILE, "lounge_engine": "piper", "lounge_default": "old_one"})
    check("A4 a default that names a profile which is not offered is NO default "
          "(never the other engine), and the log says so",
          default is None and _keys(profiles) == ["stock_a", "stock_b"]
          and any("lounge_default" in line for line in w.lines),
          f"{default} {w.lines}")

    with _Warnings() as w:
        profiles, default = config._lounge_voices(
            {**FILE, "lounge_engine": "pipper", "lounge_default": "stock_a"})
    check("A5 an engine name that matches nothing offers NO voice — it does not "
          "fall back to the full list — and the log says so",
          profiles == [] and default is None
          and any("lounge_engine" in line for line in w.lines),
          f"{_keys(profiles)} {default} {w.lines}")

    profiles, default = config._lounge_voices(
        {**FILE, "lounge_engine": 7, "lounge_default": ["stock_a"]})
    check("A6 settings that are not text are ignored (old behaviour)",
          len(profiles) == 4 and default is None, f"{_keys(profiles)} {default}")

    profiles, default = config._lounge_voices({**FILE, "lounge_default": "old_two"})
    check("A7 the default works without lounge_engine (rollback keeps one line)",
          len(profiles) == 4 and default == "old_two", f"{default}")

    check("A8 an empty or odd file offers nothing and has no default",
          config._lounge_voices({}) == ([], None)
          and config._lounge_voices({"profiles": "x"}) == ([], None)
          and config._lounge_voices({"profiles": None}) == ([], None))

    example = json.loads((REPO / "voice_profiles.example.json")
                         .read_text(encoding="utf-8"))
    profiles, default = config._lounge_voices(example)
    check("A9 the committed example file turns nothing on: all its profiles, "
          "no default",
          len(profiles) == len([p for p in example["profiles"] if p.get("key")])
          and default is None and "lounge_engine" not in example
          and "lounge_default" not in example, f"{_keys(profiles)} {default}")
    check("A10 the legacy profiles are still IN the file after the filter "
          "(kept for the way back)",
          _keys([p for p in FILE["profiles"]
                 if isinstance(p, dict) and p.get("engine") == "chatterbox"])
          == ["old_one", "old_two"])


# ── B: the list the page reads, and the health probe ───────────────────────
def route_cases() -> None:
    offered, default = config._lounge_voices(
        {**FILE, "lounge_engine": "piper", "lounge_default": "stock_a"})
    asked: list[str] = []

    async def _probe(url, *a, **k):
        asked.append(url)
        return False

    with mock.patch.object(server.config, "PROFILES", offered), \
            mock.patch.object(server.config, "LOUNGE_DEFAULT_VOICE", default), \
            mock.patch.object(server, "_probe_url", _probe):
        data = TestClient(server.app).get("/api/voices").json()
        import asyncio
        up = asyncio.run(server._probe_tts())
    check("B1 /api/voices lists only the offered profiles",
          _keys(data.get("profiles", [])) == ["stock_a", "stock_b"], json.dumps(data))
    check("B2 /api/voices carries the default key", data.get("default") == "stock_a",
          json.dumps(data.get("default")))
    check("B3 the health probe asks only the offered engine, and a silent one "
          "reads as down", asked == [STOCK_URL] and up is False, f"{asked} {up}")

    with mock.patch.object(server.config, "PROFILES", FILE["profiles"][1:3]), \
            mock.patch.object(server.config, "LOUNGE_DEFAULT_VOICE", None):
        data = TestClient(server.app).get("/api/voices").json()
    check("B4 with no default set the field is null (the page shows no voice)",
          "default" in data and data["default"] is None, json.dumps(data))


# ── C: the conversation relay ──────────────────────────────────────────────
REPLY = "First line here. Second line here. Third line here."
PROFILE = {"key": "stock_a", "name": "Stock A", "engine": "piper",
           "tts_url": STOCK_URL, "voice": "a", "model": "tts-1"}


class _Voice:
    """Stand-in for server.tts_synthesize. `plan` maps a 1-based call number to
    a maker of the exception to raise (`always`: every call); every other call
    answers."""

    def __init__(self, plan=None, always=None):
        self.plan, self.always = plan or {}, always
        self.calls: list[tuple] = []

    async def __call__(self, *args, **kwargs):
        self.calls.append(args)
        make = self.always or self.plan.get(len(self.calls))
        if make is not None:
            raise make()   # a fresh exception each time, as a real call raises
        return b"AUDIO"


def _down():
    return HTTPException(status_code=502, detail="the voice service is unreachable")


def _turn(tag: str, voice: _Voice, *, profile_key="stock_a", offered=None):
    """One real converse turn over a canned stream. Returns (events, fake)."""
    being, agent = f"voice-{tag}", f"agent-voice-{tag}"
    run = spine.FakeStream([spine.assistant(REPLY)], post=spine.tail_events())
    fake, lease = spine.FakeLetta([run]), spine.CountingLease()
    lease.run = run
    payload = {"being": being, "message": "hi", "skip_temporal_gap_note": True}
    if profile_key is not None:
        payload["profile_key"] = profile_key
    with contextlib.ExitStack() as st:
        for p in spine.make_patches({being: agent}, fake, lease):
            st.enter_context(p)
        st.enter_context(mock.patch.object(
            server.config, "PROFILES",
            [PROFILE, FILE["profiles"][1]] if offered is None else offered))
        st.enter_context(mock.patch.object(server, "tts_synthesize", voice))
        r = TestClient(server.app).post(
            "/api/converse", content=json.dumps(payload).encode(),
            headers={"content-type": "application/json"})
    return spine.sse_events_from_text(r.text), fake, r


def _notices(events):
    return [e for e in events if e.get("event_type") == "system_notice"
            and e.get("notice") == "voice_unavailable"]


def _audio(events):
    return [e.get("sentence_n") for e in events if e.get("event_type") == "audio"]


def _done(events) -> int:
    for i, e in enumerate(events):
        if e.get("event_type") == "turn_result":
            return i if (e.get("status") == "completed"
                         and e.get("persisted") is True) else -1
    return -1


def relay_cases() -> None:
    # C0 — positive control: a voice that answers.
    v = _Voice()
    ev, fake, r = _turn("c0", v)
    check("C0 a voice that answers: three sentences spoken, no notice",
          r.status_code == 200 and _audio(ev) == [1, 2, 3] and not _notices(ev)
          and len(v.calls) == 3, f"audio={_audio(ev)} notices={_notices(ev)}")

    # C1 — not answering from the first sentence.
    v = _Voice(always=_down)
    ev, fake, r = _turn("c1", v)
    n = _notices(ev)
    check("C1 a voice that is not answering: the reply still completes and is saved",
          r.status_code == 200 and _done(ev) >= 0, r.text[-300:])
    check("C1a the listener is told ONCE, after the finished reply",
          len(n) == 1 and n[0].get("reason") == "not_answering"
          and n[0].get("spoken") == 0 and n[0].get("voice_name") == "Stock A"
          and ev.index(n[0]) > _done(ev), json.dumps(n))
    check("C1b it is asked once, not once per sentence, and nothing is spoken",
          len(v.calls) == 1 and _audio(ev) == [], f"calls={len(v.calls)}")
    check("C1c the turn was sent exactly once — a speech failure re-runs nothing",
          fake.create_calls == 1, f"create_calls={fake.create_calls}")
    check("C1d no other voice was tried: every call went to the chosen profile",
          all(c[1:] == ("a", "tts-1", STOCK_URL) for c in v.calls),
          f"{[c[1:] for c in v.calls]}")
    check("C1e the notice carries a reason, a count and the voice's display "
          "name — no words of the reply, no address",
          len(n) == 1 and set(n[0]) == {"event_type", "notice", "reason", "spoken", "voice_name",
                        "delta", "message_id", "is_complete"}
          and "line here" not in json.dumps(n[0])
          and "invalid" not in json.dumps(n[0]) and n[0]["is_complete"] is False,
          json.dumps(n))

    # C2 — stops answering part-way.
    v = _Voice(plan={2: _down})
    ev, fake, r = _turn("c2", v)
    n = _notices(ev)
    check("C2 a voice that stops part-way: what was spoken is counted, the rest "
          "is not asked for, one notice",
          _audio(ev) == [1] and len(v.calls) == 2 and len(n) == 1
          and n[0].get("reason") == "not_answering" and n[0].get("spoken") == 1
          and fake.create_calls == 1, f"audio={_audio(ev)} n={json.dumps(n)}")

    # C3 — one sentence fails for another reason; the rest carry on (as before).
    v = _Voice(plan={1: lambda: RuntimeError(
        "private diagnostic about First line here")})
    ev, fake, r = _turn("c3", v)
    n = _notices(ev)
    check("C3 one sentence fails for another reason: the others are still "
          "spoken (unchanged), and it is said once",
          _audio(ev) == [2, 3] and len(v.calls) == 3 and len(n) == 1
          and n[0].get("reason") == "error" and n[0].get("spoken") == 0
          and "diagnostic" not in r.text, f"audio={_audio(ev)} n={json.dumps(n)}")

    # C4 — the engine answers every sentence with an error.
    v = _Voice(always=lambda: HTTPException(
        status_code=500, detail="the voice service returned an error"))
    ev, fake, r = _turn("c4", v)
    n = _notices(ev)
    check("C4 an engine that answers with errors: every sentence is still "
          "tried (unchanged), ONE notice, the turn sent once",
          _audio(ev) == [] and len(v.calls) == 3 and len(n) == 1
          and n[0].get("reason") == "error" and fake.create_calls == 1,
          f"calls={len(v.calls)} n={json.dumps(n)}")

    # C5 — a voice key the Lounge does not offer (a page loaded before the change).
    v = _Voice()
    ev, fake, r = _turn("c5", v, profile_key="old_two", offered=[PROFILE])
    n = _notices(ev)
    check("C5 a voice that is not offered: nothing is spoken in another voice, "
          "and it is said once under the finished reply",
          v.calls == [] and _audio(ev) == [] and len(n) == 1
          and n[0].get("reason") == "not_offered" and n[0].get("voice_name") == ""
          and _done(ev) >= 0 and ev.index(n[0]) > _done(ev)
          and fake.create_calls == 1, json.dumps(n))

    # C6 — no voice key at all: the phone, Telegram and the façade.
    v = _Voice(always=_down)
    ev, fake, r = _turn("c6", v, profile_key=None)
    check("C6 a caller that asks for no voice sees nothing new: no notice, no "
          "speech call, the same completed reply",
          v.calls == [] and not _notices(ev) and _audio(ev) == []
          and _done(ev) >= 0
          and not any(e.get("event_type") == "system_notice" for e in ev),
          json.dumps([e.get("event_type") for e in ev]))


# ── D: the page ────────────────────────────────────────────────────────────
def _node(label: str, script: str) -> dict:
    node = shutil.which("node")
    if not node:
        check(label + " (node present)", False, "no node on PATH")
        return {}
    work = Path(tempfile.mkdtemp(prefix="hearth-lounge-voice-"))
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


def _parts(page: str, label: str, markers: tuple[str, ...]) -> str | None:
    found, missing = [], []
    for m in markers:
        b = _block(page, m)
        (found if b else missing).append(b or m)
    check(label + " page code extracts", not missing, f"missing={missing}")
    return None if missing else "\n".join(found)


_PAGE_ENV = r"""
const store = {};
const writes = [];
const sent = [];
const localStorage = {
  getItem(k) { return k in store ? store[k] : null; },
  setItem(k, v) { store[k] = String(v); writes.push([k, String(v)]); },
};
function fetch(url) { sent.push(String(url)); return Promise.reject(new Error('no network')); }
function mkEl() {
  return {id: '', className: '', textContent: '', dataset: {}, attrs: {}, children: [],
    parentElement: null,
    setAttribute(k, v) { this.attrs[k] = v; },
    appendChild(c) { c.parentElement = this; this.children.push(c); return c; },
    remove() { const p = this.parentElement;
      if (p) p.children = p.children.filter(x => x !== this); this.parentElement = null; },
    insertBefore(c, ref) { c.parentElement = this;
      const i = ref ? this.children.indexOf(ref) : -1;
      if (i < 0) this.children.push(c); else this.children.splice(i, 0, c); return c; },
    get nextSibling() { const p = this.parentElement; if (!p) return null;
      return p.children[p.children.indexOf(this) + 1] || null; },
  };
}
const cell = mkEl();
const elProfile = {value: '', parentElement: cell, onchange: null,
  options: [{value: '', textContent: '(no voice)'},
            {value: 'stock_a', textContent: 'Stock A'},
            {value: 'stock_b', textContent: 'Stock B'}],
  addEventListener(ev, fn) { if (ev === 'change') this.onchange = fn; },
  appendChild(o) { this.options.push(o); }};
const document = {
  createElement() { return mkEl(); },
  getElementById(id) { return cell.children.find(c => c.id === id) || null; },
};
let selectedAgentId = 'Alpha';
let synced = 0;
function syncPlaybackRow() { synced += 1; }
function note() { const n = document.getElementById('voice-note'); return n ? n.textContent : null; }
"""


def page_choice_cases(page: str) -> None:
    parts = _parts(page, "D-choice", (
        "function voiceKeyFor(",
        "function clearVoiceNote(",
        "function showVoiceNote(",
        "function restoreVoiceProfileFor(",
        "elProfile.addEventListener('change', () => {",
    ))
    decl = "let loungeDefaultVoice = '';" in page
    check("D-choice the page declares the default voice empty until the list loads",
          decl)
    if not parts or not decl:
        return
    script = _PAGE_ENV + "let loungeDefaultVoice = '';\n" + parts + r"""
const out = {};
try {
  // D1 — a house default, a being with nothing saved.
  loungeDefaultVoice = 'stock_a';
  restoreVoiceProfileFor('Alpha');
  out.d1 = {value: elProfile.value, writes: writes.length, note: note()};

  // D2 — a saved voice the Lounge no longer offers.
  store[voiceKeyFor('Beta')] = 'old_two';
  restoreVoiceProfileFor('Beta');
  out.d2 = {value: elProfile.value, saved: store[voiceKeyFor('Beta')],
            writes: writes.slice(), note: note(),
            role: (document.getElementById('voice-note') || {attrs: {}}).attrs.role,
            cls: (document.getElementById('voice-note') || {}).className};
  // … a second restore for the same being keeps the sentence on screen,
  restoreVoiceProfileFor('Beta');
  out.d2again = {value: elProfile.value, note: note(), writes: writes.length};
  // … and selecting another being takes it away.
  restoreVoiceProfileFor('Alpha');
  out.d2switch = {note: note(), value: elProfile.value};

  // D3 — a saved "(no voice)" is a choice.
  store[voiceKeyFor('Gamma')] = '';
  const before = writes.length;
  restoreVoiceProfileFor('Gamma');
  out.d3 = {value: elProfile.value, note: note(), wrote: writes.length - before};

  // D4 — a saved voice that IS offered is kept, default or not.
  store[voiceKeyFor('Delta')] = 'stock_b';
  restoreVoiceProfileFor('Delta');
  out.d4 = {value: elProfile.value, note: note()};

  // D5 — no house default: an unlisted saved voice falls to (no voice), and
  // the saved value is left alone (the behaviour before this change).
  loungeDefaultVoice = '';
  store[voiceKeyFor('Eps')] = 'old_one';
  const b5 = writes.length;
  restoreVoiceProfileFor('Eps');
  out.d5 = {value: elProfile.value, saved: store[voiceKeyFor('Eps')],
            wrote: writes.length - b5, note: note()};
  restoreVoiceProfileFor('Zeta');
  out.d5none = elProfile.value;

  // D6 — a default the list does not contain (the list failed to load).
  loungeDefaultVoice = 'stock_missing';
  store[voiceKeyFor('Eta')] = 'old_one';
  const b6 = writes.length;
  restoreVoiceProfileFor('Eta');
  out.d6 = {value: elProfile.value, saved: store[voiceKeyFor('Eta')],
            wrote: writes.length - b6, note: note()};

  // D7 — choosing in the list clears the sentence and saves the choice.
  loungeDefaultVoice = 'stock_a';
  store[voiceKeyFor('Theta')] = 'old_one';
  restoreVoiceProfileFor('Theta');
  out.d7before = note();
  selectedAgentId = 'Theta';
  elProfile.value = 'stock_b';
  elProfile.onchange();
  out.d7 = {note: note(), saved: store[voiceKeyFor('Theta')], synced};
  out.sent = sent.length;
} catch (e) { out.error = String(e && e.stack || e); }
console.log(JSON.stringify(out));
"""
    d = _node("D-choice", script)
    if not d:
        return
    check("D-choice the case ran", not d.get("error"), str(d.get("error")))
    check("D1 a being with no saved voice gets the house's default voice, with "
          "nothing written and nothing to say",
          d.get("d1") == {"value": "stock_a", "writes": 0, "note": None},
          json.dumps(d.get("d1")))
    want = ("The voice saved in this browser for Beta is no longer offered in "
            "the Lounge. The Lounge now uses Stock A for Beta. You can choose "
            "another voice in this list.")
    d2 = d.get("d2") or {}
    check("D2 a saved voice that is no longer offered is replaced by the default",
          d2.get("value") == "stock_a", json.dumps(d2))
    check("D2a … and that is SAID, in the exact sentence, in a status line",
          d2.get("note") == want and d2.get("role") == "status"
          and d2.get("cls") == "voice-note", json.dumps(d2))
    check("D2b … and remembered, so it is said once and not at every visit",
          d2.get("saved") == "stock_a"
          and d2.get("writes") == [["voice_profile_Beta", "stock_a"]],
          json.dumps(d2))
    check("D2c a second restore for the same being keeps the sentence and "
          "writes nothing more",
          d.get("d2again") == {"value": "stock_a", "note": want, "writes": 1},
          json.dumps(d.get("d2again")))
    check("D2d the sentence leaves when another being is selected",
          d.get("d2switch") == {"note": None, "value": "stock_a"},
          json.dumps(d.get("d2switch")))
    check("D3 a saved (no voice) is kept: silence someone chose is not undone",
          d.get("d3") == {"value": "", "note": None, "wrote": 0},
          json.dumps(d.get("d3")))
    check("D4 a saved voice that is offered is kept",
          d.get("d4") == {"value": "stock_b", "note": None}, json.dumps(d.get("d4")))
    check("D5 with no house default an unlisted saved voice is (no voice) and "
          "the saved value is untouched (as before)",
          d.get("d5") == {"value": "", "saved": "old_one", "wrote": 0, "note": None}
          and d.get("d5none") == "", json.dumps(d.get("d5")))
    check("D6 a default the list does not hold selects nothing and rewrites nothing",
          d.get("d6") == {"value": "", "saved": "old_one", "wrote": 0, "note": None},
          json.dumps(d.get("d6")))
    check("D7 choosing in the list clears the sentence and saves that choice",
          d.get("d7before") is not None
          and (d.get("d7") or {}).get("note") is None
          and (d.get("d7") or {}).get("saved") == "stock_b", json.dumps(d.get("d7")))
    check("D-choice nothing in the voice choice asks the server for anything",
          d.get("sent") == 0, str(d.get("sent")))


KEPT = " The reply above is complete and saved. Nothing was sent again."
LATER = " When the voice is running again, the replay button (⟲) reads it aloud."
SENTENCES = {
    "down0": "Stock A is not answering, so this reply was not read aloud." + KEPT + LATER,
    "down1": ("Stock A stopped answering, so only the first 1 sentence of this "
              "reply was read aloud." + KEPT + LATER),
    "down2": ("Stock A stopped answering, so only the first 2 sentences of this "
              "reply were read aloud." + KEPT + LATER),
    "error": "Stock A could not read part of this reply aloud." + KEPT,
    "gone": ("The voice chosen for this reply is no longer offered in the Lounge, "
             "so it was not read aloud." + KEPT
             + " Reload this page, then choose a voice in the Voice profile list."),
    "noname": "The voice is not answering, so this reply was not read aloud." + KEPT + LATER,
}


def page_notice_cases(page: str) -> None:
    parts = _parts(page, "D-notice", (
        "function voiceUnavailableText(",
        "function handleEvent(",
    ))
    if not parts:
        return
    script = _PAGE_ENV + parts + r"""
const elTranscript = mkEl();
let scrolled = 0;
function maybeAutoScroll() { scrolled += 1; }
function makeTurnEl(speaker, text, cssClass) {
  const wrap = mkEl(); wrap.speaker = speaker; wrap.text = text; wrap.cls = cssClass;
  return {wrap, tx: wrap};
}
function reply() {
  const bubble = mkEl(); const tx = mkEl(); bubble.appendChild(tx);
  elTranscript.appendChild(bubble); return {bubble, tx};
}
const out = {};
try {
  const n = (reason, spoken, name) => ({event_type: 'system_notice',
    notice: 'voice_unavailable', reason, spoken, voice_name: name});
  out.text = {
    down0: voiceUnavailableText(n('not_answering', 0, 'Stock A')),
    down1: voiceUnavailableText(n('not_answering', 1, 'Stock A')),
    down2: voiceUnavailableText(n('not_answering', 2, 'Stock A')),
    error: voiceUnavailableText(n('error', 0, 'Stock A')),
    gone: voiceUnavailableText(n('not_offered', 0, '')),
    noname: voiceUnavailableText(n('not_answering', 0, '')),
  };
  // The notice goes UNDER its own reply, above whatever came after.
  const a = reply(); const later = mkEl(); elTranscript.appendChild(later);
  const ret = handleEvent(n('not_answering', 0, 'Stock A'), a.tx);
  const i = elTranscript.children.indexOf(a.bubble);
  const placed = elTranscript.children[i + 1];
  out.place = {terminal: !!ret, count: elTranscript.children.length,
    under: !!placed && placed !== later && placed.cls === 'system-notice'
      && placed.speaker === 'System' && placed.text === out.text.down0,
    laterLast: elTranscript.children[elTranscript.children.length - 1] === later,
    scrolled};
  // A reply that is no longer on screen (the being was switched): draw nothing.
  const gone = mkEl(); const goneTx = mkEl(); gone.appendChild(goneTx);
  const before = elTranscript.children.length;
  handleEvent(n('not_answering', 0, 'Stock A'), goneTx);
  out.detached = elTranscript.children.length - before;
  out.sent = sent.length;
} catch (e) { out.error = String(e && e.stack || e); }
console.log(JSON.stringify(out));
"""
    d = _node("D-notice", script)
    if not d:
        return
    check("D-notice the case ran", not d.get("error"), str(d.get("error")))
    for key, want in SENTENCES.items():
        check(f"D8 the exact sentence ({key})",
              (d.get("text") or {}).get(key) == want,
              json.dumps((d.get("text") or {}).get(key), ensure_ascii=False))
    place = d.get("place") or {}
    check("D9 the notice is a persistent System line directly under its reply",
          place.get("under") is True and place.get("laterLast") is True
          and place.get("count") == 3, json.dumps(place))
    check("D9a it does not end or fail the turn (the reply stays as it is)",
          place.get("terminal") is False, json.dumps(place))
    check("D9b a reply that is no longer on screen gets no stray line",
          d.get("detached") == 0, str(d.get("detached")))
    check("D9c showing the notice sends nothing — no turn, no retry, no other "
          "voice", d.get("sent") == 0, str(d.get("sent")))
    check("D10 the page takes the default key from /api/voices",
          "loungeDefaultVoice = (typeof j.default === 'string') ? j.default : '';"
          in (_block(page, "async function loadProfiles(") or ""))
    check("D11 the note line is legible: 16px, full ink (AGENTS §2.14)",
          ".voice-note { font-size: 16px; color: var(--ink); }" in page)


def main() -> int:
    page_path = PAGE
    if len(sys.argv) >= 3 and sys.argv[1] == "--page":
        page_path = Path(sys.argv[2])
    print("Probe — Lounge on Piper: the stock voice by default, and a plain "
          "sentence when it cannot speak")
    page = page_path.read_text(encoding="utf-8")
    config_cases()
    route_cases()
    relay_cases()
    page_choice_cases(page)
    page_notice_cases(page)
    print()
    if _fails:
        print(f"FAIL — {_fails} of {_total} check(s) failed")
        return 1
    print(f"PASS — all {_total} checks")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
