#!/usr/bin/env python3
"""Probe — the Lounge draws what the server now sends for two history/turn
facts (the page halves of O2-01 and O2-05):

  O2-01  /api/history returns a stored compaction summary as role "summary".
         The page draws it as its own labelled row — never as "You", never as
         the being, never where Replay would speak it.
  O2-05  the converse `error` event carries `explanation` (a fixed plain
         sentence). The page shows it in place of the bare "internal error
         during turn", keeps the "(ref: …)" token, and falls back to the old
         text when there is no explanation.

Hermetic: reads index.html off disk and drives the page's own functions under
node. No server, no network, no vault write. No loops beyond the fixed cases.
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
sys.path.insert(0, str(HERE))
from probe_lounge_history_send_units import _block  # noqa: E402 — the page-function cutter

_fails = 0


def check(label: str, cond: bool, detail: str = "") -> None:
    global _fails
    if not cond:
        _fails += 1
    print(f"  {'PASS' if cond else 'FAIL'}  {label}"
          + (f"  — {detail}" if detail and not cond else ""))


def _css_rule(src: str, selector: str) -> str:
    m = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", src)
    return m.group(1) if m else ""


def _font_px(rule: str) -> int:
    m = re.search(r"font-size:\s*(\d+)px", rule)
    return int(m.group(1)) if m else 0


_MARKERS = (
    "function makeTurnEl(",
    "function appendTurn(",
    "function prependTurn(",
    "function speakerForRole(",
    "function classForRole(",
    "function drawSummaryRow(",
    "function rememberOldest(",
    "function renderHistoryArray(",
    "function renderStreamError(",
    "function handleEvent(",
)

_PRELUDE = r"""
function mk(tag) {
  const n = {tag, className: '', textContent: '', children: [], parentElement: null,
             dataset: {}};
  n.appendChild = (c) => { c.parentElement = n; n.children.push(c); return c; };
  n.insertBefore = (c, ref) => {
    c.parentElement = n;
    const i = ref ? n.children.indexOf(ref) : -1;
    if (i < 0) n.children.push(c); else n.children.splice(i, 0, c);
    return c;
  };
  n.remove = () => {
    if (!n.parentElement) return;
    n.parentElement.children = n.parentElement.children.filter((c) => c !== n);
    n.parentElement = null;
  };
  Object.defineProperty(n, 'firstChild', {get() { return n.children[0] || null; }});
  Object.defineProperty(n, 'nextSibling', {get() {
    const sib = n.parentElement ? n.parentElement.children : [];
    return sib[sib.indexOf(n) + 1] || null;
  }});
  return n;
}
const document = {createElement: mk};
const elTranscript = mk('div');
Object.defineProperty(elTranscript, 'innerHTML', {
  set(v) { elTranscript.children = []; }, get() { return ''; }});
const elLoadEarlier = {classList: {remove() {}, add() {}}};
const HISTORY_PAGE_SIZE = 200;
let oldestMessageDate = null;
const agents = [{name: 'Alpha'}];
function selectedAgent() { return agents[0]; }
function beingNameFor(id) { return id; }
function formatMessageTime() { return ''; }
function normalizeAssistantText(t) { return t; }
function recallAssistantModel() { return 'Some Model'; }
function historyModelLabel(agentId, msg) { return msg.model || recallAssistantModel(agentId, msg.id); }
const imageCalls = [];
function attachTurnImages(el) { imageCalls.push(el.textContent); }
function attachSharedImages(el) { imageCalls.push(el.textContent); }
function scrollTranscriptToBottom() {}
"""

_HARNESS = r"""
function rows() {
  return elTranscript.children.map((w) => ({
    cls: w.className,
    speaker: w.children[0].children[0].textContent,
    metaCount: w.children[0].children.length,
    text: w.children[1].textContent,
  }));
}
const out = {};
renderHistoryArray([
  {role: 'summary', id: 'm0', content: 'EARLIER-SUMMARY', created_at: '2026-10-01T10:00:00Z'},
  {role: 'user', id: 'm1', content: 'hello', created_at: '2026-10-01T10:01:00Z'},
  {role: 'assistant', id: 'm2', content: 'hi back', created_at: '2026-10-01T10:02:00Z'},
  {role: 'tool', id: 'm3', content: 'never drawn'},
], 'Alpha');
out.reload = rows();
out.reloadImages = imageCalls.slice();
// What Replay would speak: the last row whose class is exactly an agent turn.
out.replay = elTranscript.children
  .filter((w) => w.className.split(' ').includes('agent'))
  .map((w) => w.children[1].textContent);

// The "Load earlier" path places the same row at the top.
drawSummaryRow({role: 'summary', content: 'OLDER-SUMMARY'}, prependTurn);
out.earlier = rows()[0];
drawSummaryRow({role: 'summary'}, appendTurn);          // no content: no throw
out.blank = rows()[rows().length - 1];

function errorCase(evt, streamed) {
  elTranscript.children = [];
  const bubble = mk('div'); const reply = mk('div');
  reply.textContent = streamed || '';
  bubble.appendChild(reply); elTranscript.appendChild(bubble);
  renderStreamError(evt, reply);
  return rows ? elTranscript.children.filter((w) => String(w.className).includes('error'))
    .map((w) => w.children[1].textContent) : [];
}
out.errBoth = errorCase({event_type: 'error',
  content: 'internal error during turn (ref: 0a1b2c3d)',
  explanation: 'The being\'s model did not answer. Your message was received.'});
out.errNoExpl = errorCase({event_type: 'error',
  content: 'internal error during turn (ref: 0a1b2c3d)'});
out.errBlankExpl = errorCase({event_type: 'error',
  content: 'internal error during turn (ref: 0a1b2c3d)', explanation: '   '});
out.errNotText = errorCase({event_type: 'error',
  content: 'internal error during turn (ref: 0a1b2c3d)', explanation: {a: 1}});
out.errNoRef = errorCase({event_type: 'error', content: 'something else',
  explanation: 'The turn was cancelled before the being finished.'});
out.errNothing = errorCase({event_type: 'error'});
out.errOther = errorCase({content: 'The turn did not reach a verified persisted result.'});

// Kimi M3: a failed turn sends an error event and then, always, a
// turn_result that is not "completed". One panel, not two.
function turnCase(events, streamed) {
  elTranscript.children = [];
  const bubble = mk('div'); const reply = mk('div');
  reply.textContent = streamed || '';
  bubble.appendChild(reply); elTranscript.appendChild(bubble);
  const terminal = events.map((e) => handleEvent(e, reply) === true);
  return {terminal, panels: elTranscript.children
    .filter((w) => String(w.className).includes('error'))
    .map((w) => w.children[1].textContent)};
}
const ERR = {event_type: 'error', is_complete: true,
  content: 'internal error during turn (ref: 0a1b2c3d)',
  explanation: 'The being\'s model did not answer. Your message was received.'};
const FAILED = {event_type: 'turn_result', status: 'failed', persisted: false};
out.m3Both = turnCase([ERR, FAILED]);
out.m3BothText = turnCase([ERR, FAILED], 'half a reply');
out.m3ResultOnly = turnCase([FAILED]);
out.m3NextTurn = turnCase([FAILED]);     // a fresh turn after a failed one
console.log(JSON.stringify(out));
"""


def _run(parts: list[str]) -> dict:
    node = shutil.which("node")
    if not node:
        return {"_missing_node": True}
    work = Path(tempfile.mkdtemp(prefix="hearth-lounge-sumerr-"))
    try:
        script = work / "lounge_sumerr.js"
        script.write_text(_PRELUDE + "\n" + "\n".join(parts) + "\n" + _HARNESS,
                          encoding="utf-8")
        proc = subprocess.run([node, str(script)], capture_output=True,
                              text=True, timeout=30)
        if proc.returncode != 0 or not proc.stdout.strip():
            return {"_error": f"rc={proc.returncode} stderr={proc.stderr[-400:]!r}"}
        return json.loads(proc.stdout.strip().splitlines()[-1])
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main() -> int:
    page = PAGE.read_text(encoding="utf-8")
    blocks = {m: _block(page, m) for m in _MARKERS}
    missing = [m for m, b in blocks.items() if not b]
    check("P00 the page has the functions this probe drives", not missing,
          f"missing: {missing}")
    label = re.search(r"const SUMMARY_SPEAKER = '([^']*)';", page)
    check("P01 the summary row has one plain label",
          bool(label) and "summary" in label.group(1).lower()
          and "compaction" not in label.group(1).lower(),
          label.group(1) if label else "no label")

    # ── static ──────────────────────────────────────────────────────────────
    rule = _css_rule(page, ".turn.summary")
    text_rule = _css_rule(page, ".turn.summary .text")
    speaker_rule = _css_rule(page, ".turn.summary .speaker")
    check("S01 the summary row is boxed, its text 16px or larger in full ink "
          "(AGENTS.md §2.14)",
          "border" in rule and _font_px(text_rule) >= 16
          and "var(--ink)" in text_rule and "var(--ink)" in speaker_rule
          and "opacity" not in rule + text_rule + speaker_rule,
          f"{rule!r} {text_rule!r} {speaker_rule!r}")
    earlier = _block(page, "async function loadEarlier(") or ""
    check("S02 the 'Load earlier' path draws a summary row too, at the top",
          "msg.role === 'summary'" in earlier
          and "drawSummaryRow(msg, prependTurn)" in earlier)
    check("S03 Replay still reads only the being's own turns",
          ".querySelectorAll('.turn.agent')" in page)

    if missing or not label:
        print()
        print(f"FAIL — {_fails} check(s) failed")
        return 1
    parts = [f"const SUMMARY_SPEAKER = {json.dumps(label.group(1))};"]
    parts += [blocks[m] for m in _MARKERS]
    data = _run(parts)
    if data.get("_missing_node"):
        print("  SKIP  behavioural cases — no `node` on PATH")
        print()
        if _fails:
            print(f"FAIL — {_fails} check(s) failed")
            return 1
        print("PASS — static contract holds (behavioural cases skipped)")
        return 0
    if "_error" in data:
        check("B00 the page's functions run under the harness", False, data["_error"])
        print()
        print(f"FAIL — {_fails} check(s) failed")
        return 1

    # ── O2-01 ───────────────────────────────────────────────────────────────
    r = data["reload"]
    check("B01 a reload draws the summary, then the two speakers, and nothing "
          "for any other role", [x["text"] for x in r]
          == ["EARLIER-SUMMARY", "hello", "hi back"], json.dumps(r))
    check("B02 the summary row carries the label, not 'You' and not the being",
          r[0]["speaker"] == label.group(1) and r[0]["cls"] == "turn summary"
          and r[1]["speaker"] == "You" and r[2]["speaker"] == "Alpha",
          json.dumps(r))
    check("B03 the summary row gets no model label and no images",
          r[0]["metaCount"] == 1 and "EARLIER-SUMMARY" not in data["reloadImages"]
          and r[2]["metaCount"] == 2, json.dumps([r, data["reloadImages"]]))
    check("B04 Replay's selector never reaches the summary",
          data["replay"] == ["hi back"], json.dumps(data["replay"]))
    e = data["earlier"]
    check("B05 'Load earlier' puts an older summary at the top, labelled the same",
          e["text"] == "OLDER-SUMMARY" and e["cls"] == "turn summary"
          and e["speaker"] == label.group(1), json.dumps(e))
    check("B06 a summary row with no text draws empty rather than failing",
          data["blank"]["text"] == "" and data["blank"]["cls"] == "turn summary",
          json.dumps(data["blank"]))

    # ── Kimi M3 ─────────────────────────────────────────────────────────────
    EXPL = ["The being's model did not answer. Your message was received. "
            "(ref: 0a1b2c3d)"]
    GENERIC = ["The turn did not reach a verified persisted result."]
    check("M3a a failed turn (error event, then its turn_result) draws ONE "
          "panel — the explanation — and still ends the turn",
          data["m3Both"] == {"terminal": [False, True], "panels": EXPL},
          json.dumps(data["m3Both"]))
    check("M3b the same when the being had streamed some text first",
          data["m3BothText"]["panels"] == EXPL, json.dumps(data["m3BothText"]))
    check("M3c a failed turn_result with NO error event before it still gets "
          "its panel — on that turn and on the next one",
          data["m3ResultOnly"] == {"terminal": [True], "panels": GENERIC}
          and data["m3NextTurn"]["panels"] == GENERIC,
          json.dumps([data["m3ResultOnly"], data["m3NextTurn"]]))

    # ── O2-05 ───────────────────────────────────────────────────────────────
    OLD = "internal error during turn (ref: 0a1b2c3d)"
    check("E01 an explanation replaces the bare error text and keeps the ref",
          data["errBoth"] == ["The being's model did not answer. Your message "
                              "was received. (ref: 0a1b2c3d)"],
          json.dumps(data["errBoth"]))
    check("E02 no explanation: the text is exactly what it was",
          data["errNoExpl"] == [OLD] and data["errBlankExpl"] == [OLD]
          and data["errNotText"] == [OLD],
          json.dumps([data["errNoExpl"], data["errBlankExpl"], data["errNotText"]]))
    check("E03 an explanation with no ref in the content stands alone",
          data["errNoRef"] == ["The turn was cancelled before the being finished."],
          json.dumps(data["errNoRef"]))
    check("E04 neither field: the old stand-in sentence",
          data["errNothing"] == ["The being could not respond just now. "
                                 "Please try again."], json.dumps(data["errNothing"]))
    check("E05 the page's own notices through the same panel are unchanged",
          data["errOther"] == ["The turn did not reach a verified persisted result."],
          json.dumps(data["errOther"]))

    print()
    if _fails:
        print(f"FAIL — {_fails} check(s) failed")
        return 1
    print("PASS — a compaction summary is drawn as a labelled record, and a "
          "failed turn says what kind of failure it was")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
