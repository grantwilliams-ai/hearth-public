#!/usr/bin/env python3
"""Probe — the Orchestra console reads llama.cpp models as local and follows the
runner's day past midnight (review findings O4 + O7, 2026-10-08).

Hermetic: reads orchestra-console.html off disk and exercises its embedded
script against SYNTHETIC state. No server, no network, no vault write.

The gaps:
  O4  isLocal() matched only `ollama/`, so every llama.cpp body the Helm serves
      (`openai-proxy/*`, all local and free) showed "$0.00 spent" instead of
      "Free · local model".
  O7  a day keeps ledgering (and logging) under the date it BEGAN. The console's
      log peek asked for the clock's date, so after midnight "View today's log"
      showed an empty log for a day still running. (The counts half of O7 lives
      in the Conductor's state assembly — scripts/test_conductor.py — which now
      publishes the runner's date as `day_date`; this probe pins that the
      console asks for that date.)

Behavioural cases run under node when a `node` binary is on PATH — node is a
dev-only convenience here (the probe_vitals_age_grading_units pattern), NOT a
declared dependency, so without it the static contract cases still run and this
probe still reports honestly. ONLY a missing node skips: a script that node
cannot run (a syntax error, a throw) is a FAILED case, B00 (Codex on J3,
finding 6).

  S01 isLocal() names the llama.cpp prefix `openai-proxy/`
  S02 the log peek reads the being's `day_date` from the published state
  B00 the console script runs under node (exit 0, one JSON result line)
  B01 isLocal: openai-proxy/* and ollama/* are local; an API handle is not
  B02 a running day on an openai-proxy model renders "Free · local model", not $
  B03 the log peek asks for the runner's date when the state carries one, and
      the plain (today) path when it does not
  T01 self-test: the same script with a synthetic throw makes this probe fail

The cost tile (review of N2c, finding 4, 2026-10-09). A day's status now names
the model the being is ON, so a day that spent money on a paid model and was
then moved to a local one arrives here as "local" with dollars on its ledger —
and the tile said "Free" from the model alone, before it looked at either the
dollars or the unknown-cost flag. The tile now reads the flag first, and says
"Free" only for a local model with nothing spent and a known cost:

  S03 the tile tests cost_estimate_unknown BEFORE it can say "Free", and "Free"
      also requires nothing spent
  B04 a local-only day with nothing spent still reads "Free · local model"
  B05 paid -> local: the day's positive spend is shown, not "Free"
  B06 unpriced paid -> local: "cost not tracked" is kept, not "Free" (with or
      without dollars beside it)
  B07 unchanged: a paid model's spend, and its "cost not tracked", read as before

Run:
    python probes/probe_orchestra_console_units.py
"""
from __future__ import annotations

import contextlib
import io
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
CONSOLE = REPO / "orchestra-console.html"

_fails = 0


def check(label: str, cond: bool, detail: str = "") -> None:
    global _fails
    if not cond:
        _fails += 1
    print(f"  {'PASS' if cond else 'FAIL'}  {label}" + (f"  — {detail}" if detail else ""))


def _script_block(html: str) -> str:
    """The console's single embedded <script> body."""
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


# A DOM/timer stand-in. The block's last line calls init(), whose first fetch
# never settles here, so nothing renders on its own; the harness below calls the
# functions under test directly. getElementById hands back an inert element so
# loadLog() reaches its request.
_PRELUDE = """\
function _el() {
  return { style: {}, textContent: '', innerHTML: '', value: '', hidden: false,
           className: '', disabled: false, placeholder: '',
           classList: { add: function () {}, remove: function () {},
                        toggle: function () {} },
           setAttribute: function () {}, appendChild: function () {},
           remove: function () {}, querySelectorAll: function () { return []; },
           scrollIntoView: function () {}, closest: function () { return _el(); } };
}
globalThis.document = {
  getElementById: function () { return _el(); },
  querySelectorAll: function () { return []; },
  createElement: function () { return _el(); },
  body: _el(),
};
globalThis.fetch = function () { return new Promise(function () {}); };
globalThis.setInterval = function () { return 0; };
globalThis.setTimeout = function () { return 0; };
globalThis.clearTimeout = function () {};
globalThis.confirm = function () { return false; };
"""

_HARNESS = """
var _paths = [];
api = function (path) { _paths.push(path); return new Promise(function () {}); };
lastState = { conductor: {}, beings: {
  cedar: { running: true, day_date: '2026-10-07' },
  birch: { running: false } } };
loadLog(slugFor('cedar'));
loadLog(slugFor('birch'));
var _card = cardInner('cedar', { running: true, model: 'openai-proxy/j3-console-body',
                                 turns_today: 3, tokens_today: 120,
                                 cost_today_usd: 0 }, {});
// The cost tile (N2c review, finding 4): what one running day's card says
// about money, for a model and the two facts the day publishes with it.
var _FREE = '<div class="val">Free</div><div class="lab">local model</div>';
var _UNTRACKED = '<div class="val">—</div><div class="lab">cost not tracked</div>';
var _tile = function (model, cost, unknown) {
  var c = cardInner('cedar', { running: true, model: model, turns_today: 3,
                               tokens_today: 120, cost_today_usd: cost,
                               cost_estimate_unknown: unknown }, {});
  return { free: c.indexOf(_FREE) !== -1, untracked: c.indexOf(_UNTRACKED) !== -1,
           spent: c.indexOf('<div class="lab">spent</div>') !== -1,
           two_dollars: c.indexOf('$2.00') !== -1 };
};
var _LOCAL = 'openai-proxy/j3-console-body', _PAID = 'anthropic/claude-haiku-4-5';
// O3-02: the wake-time-passed helper, against a pinned clock (15:04 UTC).
var _RealDate = Date;
conductorTz = 'UTC';
Date = function () { return new _RealDate('2026-10-12T15:04:00Z'); };
var _wake = { past: wakePassedToday('09:00'), now: wakePassedToday('15:04'),
              later: wakePassedToday('16:00'), none: wakePassedToday(null),
              junk: wakePassedToday('soon') };
// W3a 4: the "late" words after a save, by what the published state says.
var _lateFor = function (st, armed) {
  lastState = { conductor: { armed: armed !== false }, beings: { birch: st } };
  return lateNotice('birch', '09:00');
};
var _late = {
  idle: _lateFor({ running: false }),
  closed: _lateFor({ running: false }, false),
  running: _lateFor({ running: true }),
  held: _lateFor({ running: false, held: { other: 'cedar', model: 'ollama/x', how: 'day', by: 'schedule' } }),
  woke_today: _lateFor({ running: false, last_woken_date: '2026-10-12' }),
  woke_yesterday: _lateFor({ running: false, last_woken_date: '2026-10-11' }),
  not_yet: (function () { lastState = { conductor: { armed: true }, beings: { birch: {} } };
                          return lateNotice('birch', '16:00'); })(),
  other_being_held: (function () {
    lastState = { conductor: { armed: true }, beings: {
      cedar: { held: { other: 'birch', model: 'ollama/x', how: 'day', by: 'schedule' } },
      birch: { running: false } } };
    return lateNotice('birch', '09:00'); })(),
};
Date = _RealDate;
// K-S1: the one-local-model hold, as the card says it.
var _heldCard = function (held, running) {
  return cardInner('birch', { running: !!running, held: held }, {});
};
var _hd = { other: 'cedar', model: 'openai-proxy/j3-console-body', how: 'day', by: 'schedule' };
  var _held = {
  sched: _heldCard(_hd),
  turn_start: _heldCard({ other: 'cedar', model: 'ollama/x', how: 'turn', by: 'start' }),
  session: _heldCard({ other: 'cedar', model: 'ollama/x', how: 'session', by: 'schedule' }),
  none: _heldCard(null),
  running: _heldCard(_hd, true),
  hostile: _heldCard({ other: '<img src=x>', model: '<b>', how: 'day', by: 'schedule' }),
  floor: _heldCard({ other: 'birch', how: 'floor', by: 'start', until: '18:42' }),
  paused: _heldCard({ other: 'birch', how: 'paused', by: 'start', until: '09:15' }),
  missed_day: cardInner('birch', { running: false, missed: { other: 'cedar', how: 'day' } }, {}),
  missed_session: cardInner('birch', { running: false, missed: { other: 'cedar', how: 'session' } }, {}),
};
console.log(JSON.stringify({
  held: _held,
  wake: _wake,
  late: _late,
  local_proxy: isLocal('openai-proxy/j3-console-body'),
  local_ollama: isLocal('ollama/qwen3:32b'),
  local_api: isLocal('anthropic/claude-haiku-4-5'),
  card_free: _card.indexOf('<div class="val">Free</div><div class="lab">local model</div>') !== -1,
  card_money: _card.indexOf('$0.00') !== -1,
  log_paths: _paths,
  tile_local_free: _tile(_LOCAL, 0, false),
  tile_local_spent: _tile(_LOCAL, 2, false),
  tile_local_unknown: _tile(_LOCAL, 0, true),
  tile_local_unknown_spent: _tile(_LOCAL, 2, true),
  tile_paid_spent: _tile(_PAID, 2, false),
  tile_paid_unknown: _tile(_PAID, 0, true),
}));
"""


def _run_node(block: str) -> tuple[str, dict | None, str]:
    """(status, result, detail) for the console script + harness under node.
    status "no-node": no `node` on PATH — the ONLY skip. "failed": node exited
    nonzero (a syntax error, a runtime throw) or printed no JSON result — a
    FAILED test (Codex on J3, finding 6), never a skip. "ok": the result."""
    node = shutil.which("node")
    if not node:
        return "no-node", None, ""
    root = Path(tempfile.mkdtemp(prefix="hearth-orchestra-console-"))
    try:
        script = root / "console.js"
        script.write_text(_PRELUDE + block + _HARNESS, encoding="utf-8")
        proc = subprocess.run([node, str(script)], capture_output=True, text=True,
                              timeout=60)
        if proc.returncode != 0:
            return ("failed", None,
                    f"node exited {proc.returncode}: {proc.stderr.strip()[:400]}")
        try:
            return "ok", json.loads(proc.stdout.strip().splitlines()[-1]), ""
        except (IndexError, ValueError):
            return "failed", None, "node printed no JSON result line"
    finally:
        shutil.rmtree(root, ignore_errors=True)


def run(block: str) -> int:
    """Every case against one extracted console script; 0 = pass, 1 = fail."""
    global _fails
    _fails = 0
    is_local = next((ln for ln in block.splitlines()
                     if ln.strip().startswith("function isLocal(")), "")

    # ── static contract ──────────────────────────────────────────────────────
    check("S01 isLocal() names the llama.cpp prefix openai-proxy/",
          "'openai-proxy/'" in is_local, repr(is_local.strip()))
    check("S02 the log peek reads the being's day_date from the state",
          "day_date" in block[block.find("async function loadLog"):]
          .split("function formatLog")[0])
    # The cost tile's own code: from its declaration to the metrics markup.
    tile = block[block.find("let costMetric"):].split("class=\"metrics\"")[0]
    free_line = next((ln for ln in tile.splitlines()
                      if '<div class="val">Free</div>' in ln), "")
    i_unknown = tile.find("st.cost_estimate_unknown")
    i_free = tile.find('<div class="val">Free</div>')
    open_fn = block[block.find("async function onOpenClose"):] \
        .split("async function onStopAll")[0]
    check("S04 O3-02: the Open confirm says a wake time already passed today "
          "is not started now, and how to start it",
          "already passed today is not started now" in open_fn
          and "Start their day" in open_fn)
    armed = open_fn.split("if(c.armed)")[1].split("if(!confirm('Open the Orchestra")[0]
    check("S05 Close the Orchestra asks before it disarms",
          "confirm(" in armed and "Close the Orchestra?" in armed
          and armed.find("confirm(") < armed.find("/disarm"))
    check("S03 the cost tile tests cost_estimate_unknown BEFORE it can say "
          "'Free', and 'Free' also requires nothing spent",
          0 <= i_unknown < i_free and "cost_today_usd" in free_line,
          f"unknown@{i_unknown} free@{i_free} free_line={free_line.strip()[:90]!r}")

    # ── behavioural: drive the real functions under node when available ──────
    status, data, detail = _run_node(block)
    if status == "no-node":
        print("  SKIP  B00-B07 behavioural cases — no `node` on PATH (dev-only)")
        print()
        if _fails:
            print(f"FAIL — {_fails} console check(s) failed")
            return 1
        print("PASS — static console contract holds (behavioural cases skipped)")
        return 0
    check("B00 the console script runs under node (exit 0, one JSON result line)",
          status == "ok" and isinstance(data, dict), detail)
    if not isinstance(data, dict):
        print()
        print(f"FAIL — {_fails} console check(s) failed")
        return 1

    check("B01 isLocal: openai-proxy/* and ollama/* are local; an API handle is not",
          data["local_proxy"] is True and data["local_ollama"] is True
          and data["local_api"] is False, json.dumps(data))
    check("B02 a running day on an openai-proxy model reads 'Free · local model', "
          "not $0.00",
          data["card_free"] is True and data["card_money"] is False,
          json.dumps({k: data[k] for k in ("card_free", "card_money")}))
    check("B03 the log peek asks for the runner's date when the state has one; the "
          "plain (today) path otherwise",
          data["log_paths"] == ["/api/orchestra/runlog/cedar?date=2026-10-07",
                                "/api/orchestra/runlog/birch"],
          json.dumps(data["log_paths"]))

    # The cost tile (N2c review, finding 4). Each case: which of the three
    # readings the card shows, and whether the $2.00 on the ledger is on it.
    def tile(free=False, untracked=False, spent=False, two_dollars=False):
        return {"free": free, "untracked": untracked, "spent": spent,
                "two_dollars": two_dollars}

    check("B04 a local-only day with nothing spent still reads 'Free · local "
          "model'",
          data["tile_local_free"] == tile(free=True),
          json.dumps(data["tile_local_free"]))
    check("B05 paid -> local: a day now on a local model that spent $2.00 "
          "earlier shows the spend, not 'Free'",
          data["tile_local_spent"] == tile(spent=True, two_dollars=True),
          json.dumps(data["tile_local_spent"]))
    check("B06 unpriced paid -> local: 'cost not tracked' is kept, not 'Free' "
          "— with or without dollars beside it",
          data["tile_local_unknown"] == tile(untracked=True)
          and data["tile_local_unknown_spent"] == tile(untracked=True),
          json.dumps({k: data[k] for k in ("tile_local_unknown",
                                           "tile_local_unknown_spent")}))
    check("B07 unchanged: a paid model's $2.00 reads as spent, and its unknown "
          "cost as 'cost not tracked'",
          data["tile_paid_spent"] == tile(spent=True, two_dollars=True)
          and data["tile_paid_unknown"] == tile(untracked=True),
          json.dumps({k: data[k] for k in ("tile_paid_spent",
                                           "tile_paid_unknown")}))

    held = data["held"]
    check("B09 K-S1: a held day's card says who has a day running on a "
          "different local model (never 'is awake' — a paused day holds the "
          "model too), that only one runs at a time, and that it starts on "
          "its own afterwards",
          "Waiting to start." in held["sched"]
          and "cedar has a day running" in held["sched"]
          and "is awake" not in held["sched"]
          and "on a different local model (openai-proxy/j3-console-body)" in held["sched"]
          and "Only one local model can run at a time." in held["sched"]
          and "starts on its own once that has finished" in held["sched"],
          held["sched"][:400])
    check("B10 K-S1: a held Start says 'Not started' and to press Start "
          "again; a turn in flight reads as mid-turn",
          "Not started." in held["turn_start"]
          and "cedar is in the middle of a turn" in held["turn_start"]
          and "again once that has finished" in held["turn_start"],
          held["turn_start"][:400])
    check("B09b a Session hold names that being's Session and Stop on the "
          "Sessions page, not a day",
          "cedar has a Session running" in held["session"]
          and "Stop that Session on the Sessions page" in held["session"]
          and "has a day running" not in held["session"],
          held.get("session", "")[:400])
    check("B11 a Lounge floor says the being was in the Lounge and when to "
          "press Start again",
          "Not started:" in held["floor"]
          and "birch was in the Lounge a few minutes ago" in held["floor"]
          and "after 18:42" in held["floor"]
          and "Start their day" in held["floor"]
          and "has a day running" not in held["floor"],
          held.get("floor", "")[:400])
    check("B12 a pause says the day is paused, not that they were in the Lounge",
          "Not started:" in held["paused"]
          and "day is paused" in held["paused"]
          and "after 09:15" in held["paused"]
          and "Lounge" not in held["paused"],
          held.get("paused", "")[:400])
    check("B14 a dropped hold says the day did not start because that "
          "being's day or Session held the local model, and Start their "
          "day will start it now",
          "The day did not start because cedar's day held the local model, "
          "and Start their day will start it now." in held["missed_day"]
          and "cedar's Session held the local model" in held["missed_session"]
          and "Start their day will start it now." in held["missed_session"],
          (held.get("missed_day") or "")[:400])
    check("B11 K-S1: no hold, no line; a running day never shows one; the "
          "names are escaped",
          "held-line" not in held["none"] and "held-line" not in held["running"]
          and "<img" not in held["hostile"] and "(<b>)" not in held["hostile"],
          json.dumps({k: ("held-line" in v) for k, v in held.items()}))
    check("B08 O3-02: a wake time is 'already passed today' on the "
          "Orchestra's own clock only when it is at or before now; none or "
          "unreadable is never 'passed'",
          data["wake"] == {"past": True, "now": True, "later": False,
                           "none": False, "junk": False},
          json.dumps(data["wake"]))

    late = data["late"]
    said = "has not started on its own within a couple of minutes"
    check("B12 after a save, a passed wake says to press Start their day if "
          "it has not started within a couple of minutes — an idle day with "
          "the Orchestra open (also when it last woke yesterday, or when "
          "only ANOTHER being is held)",
          all(said in late[k] and "09:00" in late[k]
              for k in ("idle", "woke_yesterday", "other_being_held")),
          json.dumps({k: bool(v) for k, v in late.items()}))
    check("B13 W3a 4: ... and never for a day that is running, has already "
          "woken today, or is waiting on another being's local model (that "
          "one starts by itself today); nor with the Orchestra closed or the "
          "wake time still ahead",
          all(late[k] == "" for k in ("running", "held", "woke_today",
                                      "closed", "not_yet")),
          json.dumps({k: bool(v) for k, v in late.items()}))

    print()
    if _fails:
        print(f"FAIL — {_fails} console check(s) failed")
        return 1
    print("PASS — the Orchestra console reads llama.cpp as local, follows the day, "
          "and its cost tile never says Free over paid or untracked spend")
    return 0


def main() -> int:
    print("Probe — Orchestra console: llama.cpp is local; the runner's day (O4/O7)")
    block = _script_block(CONSOLE.read_text(encoding="utf-8"))
    rc = run(block)

    # ── T01 harness self-test (Codex on J3, finding 6): a console script that
    # CRASHES under node must make this probe FAIL — a nonzero node exit is a
    # failed test, never "node unavailable". Skipped only without node.
    if shutil.which("node"):
        crash = block + "\nthrow new Error('synthetic console crash');\n"
        with contextlib.redirect_stdout(io.StringIO()):
            crash_rc = run(crash)
        ok = crash_rc != 0
        print(f"  {'PASS' if ok else 'FAIL'}  T01 self-test: the same script with "
              f"a synthetic throw makes this probe fail (got {crash_rc})")
        if not ok:
            rc = 1
    else:
        print("  SKIP  T01 self-test — no `node` on PATH (dev-only)")
    return rc


if __name__ == "__main__":
    sys.exit(main())
