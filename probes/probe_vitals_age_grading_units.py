#!/usr/bin/env python3
"""Probe — House Vitals grades the Suite and Warnings cells by AGE (INSTRUMENTS-03/07).

Hermetic: reads hearth-console.html off disk and exercises its embedded vBuild()
against SYNTHETIC /api/health payloads. No server, no network, no vault write.

The gap: the Hall's Suite cell keyed its colour on the fail count alone, so a marker
copied with the working tree renders a green "80/80, 92d ago" on a machine where the
suite has never run (INSTRUMENTS-03 / SECURITY-11 / ACCEPTANCE-09). Its Warnings cell
fetched each warning's `at` (server.py sends it) and then discarded it, so a counter
last touched months ago read exactly like one from ten minutes ago, and stayed amber
forever (INSTRUMENTS-07). Both are now graded the way their neighbours already grade
the Backup / Offsite / DB-dump cells.

Behavioural cases run under node when a `node` binary is on PATH — node is a dev-only
convenience here, NOT a declared dependency, so without it the static contract cases
still run and this probe still reports honestly.

  S01-S04 static contract: the two cells reference the age they render
  B01 fresh green suite            -> ok, not counted as an attend
  B02 green suite older than 14d   -> ATTEND and the value says "stale"
  B03 a failing suite (fresh)      -> ATTEND regardless of age (regression guard)
  B03b a failing suite gone stale  -> ATTEND and says stale too (both causes named)
  B04 a marker with no parsable at -> ok (fail-open; an unknown age is not a lie)
  B05 a recent warning             -> ATTEND and the value carries the age
  B06 a warning older than 7d      -> muted ok, says "old", not an attend
  B07 a warning with no `at`       -> ATTEND (fail-open, unchanged)
  B08 stale-and-big + fresh-and-small -> ATTEND, and the FRESH kind is the headline
  B09 two warnings, both stale     -> still muted ok, the bigger one named

Run:
    python probes/probe_vitals_age_grading_units.py
"""
from __future__ import annotations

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
CONSOLE = REPO / "hearth-console.html"

_fails = 0


def check(label: str, cond: bool, detail: str = "") -> None:
    global _fails
    if not cond:
        _fails += 1
    print(f"  {'PASS' if cond else 'FAIL'}  {label}" + (f"  — {detail}" if detail else ""))


def _script_block(html: str) -> str:
    """The console's single embedded <script> body (same extraction as
    scripts/check_index_js.sh does for index.html)."""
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


# A DOM/timer stand-in: the block's top-level lines wire up copy buttons and kick off
# one vRefresh(). fetch() never settles here, so vPaint never runs and vBuild is
# reached only through the harness below.
_PRELUDE = """\
globalThis.document = {
  querySelectorAll: function () { return []; },
  getElementById: function () { return null; },
  createElement: function () {
    return { style: {}, setAttribute: function () {}, select: function () {} };
  },
  body: { appendChild: function () {}, removeChild: function () {} },
};
globalThis.navigator = {};
globalThis.fetch = function () { return new Promise(function () {}); };
globalThis.setInterval = function () { return 0; };
"""

_HARNESS = """
function ago(days) { return new Date(Date.now() - days * 86400000).toISOString(); }

function healthy(extra) {
  var h = {
    uptime_seconds: 3600,
    letta_reachable: true,
    stt_reachable: true,
    tts_reachable: true,
    active_turns: {},
    watchers: { comfyui: { alive: true }, hands: { alive: true } },
    warnings: [],
  };
  for (var k in extra) h[k] = extra[k];
  return h;
}

function cellOf(built, label) {
  for (var i = 0; i < built.cells.length; i++) {
    var m = built.cells[i].match(
      /vcell vcell--([a-z]+)"><div class="vcell-label">([^<]*)<\\/div><div class="vcell-value">([^<]*)</);
    if (m && m[2] === label) return { state: m[1], value: m[3] };
  }
  return null;
}

function run(extra) {
  var built = vBuild({ ok: true, data: healthy(extra) }, { ok: false }, { ok: false });
  return {
    attend: built.attend,
    suite: cellOf(built, 'Suite'),
    warnings: cellOf(built, 'Warnings'),
  };
}

var fresh = { offline_suite: { at: ago(2), pass: 80, fail: 0 } };
console.log(JSON.stringify({
  b01: run(fresh),
  b02: run({ offline_suite: { at: ago(40), pass: 80, fail: 0 } }),
  b03: run({ offline_suite: { at: ago(2), pass: 78, fail: 2 } }),
  b03b: run({ offline_suite: { at: ago(40), pass: 78, fail: 2 } }),
  b04: run({ offline_suite: { at: null, pass: 80, fail: 0 } }),
  b05: run({ offline_suite: fresh.offline_suite,
             warnings: [{ name: 'comfy_request_failed', count: 52, at: ago(0.04) }] }),
  b06: run({ offline_suite: fresh.offline_suite,
             warnings: [{ name: 'comfy_request_failed', count: 52, at: ago(45) }] }),
  b07: run({ offline_suite: fresh.offline_suite,
             warnings: [{ name: 'comfy_request_failed', count: 52 }] }),
  b08: run({ offline_suite: fresh.offline_suite,
             warnings: [{ name: 'comfy_request_failed', count: 74, at: ago(45) },
                        { name: 'letta_stream_broken', count: 1, at: ago(0.003) }] }),
  b09: run({ offline_suite: fresh.offline_suite,
             warnings: [{ name: 'comfy_request_failed', count: 74, at: ago(45) },
                        { name: 'letta_stream_broken', count: 1, at: ago(30) }] }),
}));
"""


def _run_node(block: str) -> dict | None:
    node = shutil.which("node")
    if not node:
        return None
    root = Path(tempfile.mkdtemp(prefix="hearth-vitals-age-"))
    try:
        script = root / "vitals.js"
        script.write_text(_PRELUDE + block + _HARNESS, encoding="utf-8")
        proc = subprocess.run([node, str(script)], capture_output=True, text=True, timeout=60)
        if proc.returncode != 0:
            print(f"    (node exited {proc.returncode}: {proc.stderr.strip()[:400]})")
            return None
        return json.loads(proc.stdout.strip().splitlines()[-1])
    finally:
        shutil.rmtree(root, ignore_errors=True)


def main() -> int:
    print("Probe — House Vitals age grading (INSTRUMENTS-03 / INSTRUMENTS-07)")
    html = CONSOLE.read_text(encoding="utf-8")
    block = _script_block(html)

    # ── static contract: the cells must consult the ages they already receive ──
    check("S01 the Suite cell has a staleness word to render", "'Suite'" in block
          and "stale" in block)
    check("S02 the Warnings cell reads each warning's `at` (the payload carries it)",
          "x.at" in block or "top.at" in block)
    check("S03 the Suite cell no longer grades on the fail count alone",
          "failed ? 'attend' : 'ok'" not in block)
    check("S04 every cell value still goes through esc()", "esc(value)" in block)

    # ── behavioural: drive the real vBuild under node when it is available ─────
    data = _run_node(block)
    if data is None:
        print("  SKIP  B01-B09 behavioural cases — no `node` on PATH "
              "(dev-only; install with: .venv/bin/pip install nodejs-bin)")
        print()
        if _fails:
            print(f"FAIL — {_fails} vitals-age check(s) failed")
            return 1
        print("PASS — static vitals-age contract holds (behavioural cases skipped)")
        return 0

    b01 = data["b01"]
    check("B01 a fresh green suite reads ok and is not an attend",
          b01["suite"]["state"] == "ok" and b01["attend"] == 0
          and "80/80" in b01["suite"]["value"], json.dumps(b01))

    b02 = data["b02"]
    check("B02 a green suite older than ~14 days ATTENDS and says stale",
          b02["suite"]["state"] == "attend" and b02["attend"] == 1
          and "stale" in b02["suite"]["value"], json.dumps(b02["suite"]))

    b03 = data["b03"]
    check("B03 a failing suite still attends (fail count keeps its teeth)",
          b03["suite"]["state"] == "attend" and b03["attend"] == 1, json.dumps(b03["suite"]))

    b03b = data["b03b"]
    check("B03b a failing suite gone stale attends and names both causes",
          b03b["suite"]["state"] == "attend" and b03b["attend"] == 1
          and "stale" in b03b["suite"]["value"], json.dumps(b03b["suite"]))

    b04 = data["b04"]
    check("B04 a marker with no readable time reads ok, not stale (fail-open)",
          b04["suite"]["state"] == "ok" and b04["attend"] == 0
          and "stale" not in b04["suite"]["value"], json.dumps(b04["suite"]))

    b05 = data["b05"]
    check("B05 a recent warning attends and shows its age",
          b05["warnings"]["state"] == "attend" and b05["attend"] == 1
          and "ago" in b05["warnings"]["value"], json.dumps(b05["warnings"]))

    b06 = data["b06"]
    check("B06 a warning older than ~7 days is muted to ok and reads old",
          b06["warnings"]["state"] == "ok" and b06["attend"] == 0
          and "old" in b06["warnings"]["value"]
          and "45d ago" in b06["warnings"]["value"], json.dumps(b06["warnings"]))

    b07 = data["b07"]
    check("B07 a warning with no time still attends (fail-open, unchanged)",
          b07["warnings"]["state"] == "attend" and b07["attend"] == 1,
          json.dumps(b07["warnings"]))

    # A stale counter must not silence a live one. The mute is a property of the
    # WHOLE list — only when every warning is old — and the headline comes from
    # the warnings that are still current, not from whichever count is largest.
    b08 = data["b08"]
    check("B08 a minutes-old warning beside a stale bigger one attends, and is the headline",
          b08["warnings"]["state"] == "attend" and b08["attend"] == 1
          and "letta stream broken" in b08["warnings"]["value"]
          and "old" not in b08["warnings"]["value"], json.dumps(b08["warnings"]))

    b09 = data["b09"]
    check("B09 two warnings, both stale, still mute to ok with the bigger one named",
          b09["warnings"]["state"] == "ok" and b09["attend"] == 0
          and "comfy request failed" in b09["warnings"]["value"]
          and "old" in b09["warnings"]["value"], json.dumps(b09["warnings"]))

    print()
    if _fails:
        print(f"FAIL — {_fails} vitals-age check(s) failed")
        return 1
    print("PASS — the Suite and Warnings cells grade by age")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
