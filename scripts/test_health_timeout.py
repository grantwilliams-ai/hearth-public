#!/usr/bin/env python3
"""Hermetic test — /api/health's Letta-probe timeout (deep-scan BUG-11, FIXW8).

Pins that a wedged Letta can no longer hang the health surface: `server._probe_letta`
wraps the to-thread `agents.list()` in `asyncio.wait_for(_LETTA_PROBE_TIMEOUT_S)`, so
`server.health()` answers within the bound with `letta_reachable:false` while the rest
of the payload (`active_turns`, the voice booleans, `turn_soft_alert_seconds`) stays
intact. Deleting the `wait_for` (surgical un-fix) makes H01 fail — the Wave 8 report
carries the red proof against the unbounded probe.

Hermetic in the `test_converse_spine` / `probe_turn_registry_units` style: imports
`server.py` (the Letta client is lazy and never contacted for real), stubs the STT/TTS
probes, and drives the REAL `server.health()` coroutine directly — no live network, no
lifespan, no ASGI, no vault writes. The "stall" is a `threading.Event` released the
instant the timing assertion is taken, so the abandoned probe thread exits at once.

A single persistent event loop is used on purpose: `asyncio.run()` drains the default
executor on the way out and would block on the abandoned stall thread, masking the very
timing this test measures; `loop.run_until_complete()` returns the moment `health()` does.

Run:
    python scripts/test_health_timeout.py

Cases:
  H00 the shipped bound is 2.0s (the value the scan mandated)
  H01 hang path: a stalled agents.list() -> health returns under the bound+margin,
      letta_reachable False, active_turns still a dict, and a DISTINCT timeout warning
      is logged
  H02 control: a fast agents.list() -> letta_reachable True + real agent_count, and NO
      timeout warning (the wrapper never harms the happy path)
  H03 refusal path: agents.list() raises -> letta_reachable False, agent_count 0, and NO
      timeout warning (a refusal is logged distinctly from a stall — ruling 2)
  H04 offline_suite additive field (House Vitals, INN-01) is read-only + FAIL-OPEN:
      key present with value None when never recorded, a dict when a marker exists,
      and None (never a raise) on a malformed marker
  H05 watchers additive field (House Vitals, INN-01 Wave V, BUG-34/35): read-only +
      FAIL-OPEN; a live watcher reads alive True; a DEAD task reads alive False even
      with a fresh heartbeat; a WEDGED (stale-tick) watcher reads alive False; a
      raising status helper degrades that cell to None without breaking health; and
      the field carries only booleans/ages (§2.1 — no names, ids, or message text)
  H06 warnings additive field (House Vitals, INN-01 Wave V, BUG-69): read-only +
      FAIL-OPEN; a clean/unreadable ledger -> []; a populated ledger surfaces as
      name + count + at ONLY (the free-text message stays local — §2.1); a raising
      snapshot degrades to [] without breaking health
  H07 vault additive field (House Vitals, INSTRUMENTS-02 / K5): read-only +
      FAIL-OPEN; a real mount point + a present beings root -> both booleans True;
      a plain (unmounted) directory with no beings root -> both False; a raising
      check degrades the whole field to None without breaking health; the field
      carries booleans + one timestamp ONLY (§2.1) and is RECOMPUTED per call,
      so a late-appearing tree shows up. It also carries `required` — the declared
      mount POLICY for this host (HEARTH_VAULT_MOUNT_REQUIRED in .env.letta)
  H08 the start-up warning the lifespan logs off that field (_vault_warning_line):
      a missing beings root warns and names both the hazard and the mount state;
      a FAILED check says the check failed rather than asserting two facts it never
      measured; and `mounted` is graded ONLY where the host has declared a mount
      mandatory (required true × mounted false -> loud), so a deliberate
      plain-directory or symlinked vault stays silent exactly as before
  H09 standing_notes additive field (Stream N1, 2026-10-09): what the conversation
      path's standing notes loaded — read-only + FAIL-OPEN. "absent" when the reader
      never came up; `off:missing` for a file that was never there (quiet); "loaded"
      with the entry count and the NAMES of the entries with a note by handle (never
      a heading, a handle or a word of a note — §2.1); a malformed file is
      `off:malformed:<reason>` with ONE warning however often health is polled; a
      file that had loaded and then disappeared is `off:disappeared` and a WARNING,
      not the quiet line of a file that was never there; a raising read degrades the
      field to None without breaking health. The whole run points the reader at
      temp files: the Steward's live notes file is never read from here.
  H10 a notes read that cannot FINISH (fix round 1, the independent review's
      finding 4): H09's raising reader returns; a stuck one does not. Health waits
      a bounded time for the optional field and answers `standing_notes: null`;
      later polls are bounded too and start no second read behind the stuck one;
      the field answers again once the read comes back. And a FIFO where the file
      should be is refused as "not an ordinary file" instead of being opened (a
      plain open() of it never returns). Both workers are released in `finally`.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO))

import server  # noqa: E402 — lazy Letta client; agents.list is faked per case
import hearth_comfy as hc  # noqa: E402 — comfy watcher liveness module (INN-01)
import warnings_ledger as wl  # noqa: E402 — warnings ledger (INN-01)
import types  # noqa: E402

_fails = 0


def check(label: str, cond: bool, detail: str = "") -> None:
    global _fails
    if not cond:
        _fails += 1
    print(f"  {'PASS' if cond else 'FAIL'}  {label}" + (f"  — {detail}" if detail else ""))


class _Capture(logging.Handler):
    """Collect server.logger records so H01/H03 can assert the DISTINCT log line."""

    def __init__(self) -> None:
        super().__init__()
        self.records: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record.getMessage())

    def reset(self) -> None:
        self.records.clear()

    def has(self, needle: str) -> bool:
        return any(needle in m for m in self.records)


async def _false() -> bool:
    return False


# One loop for the whole run — see the module docstring (avoids asyncio.run's
# executor-drain blocking on the abandoned stall thread).
_LOOP = asyncio.new_event_loop()
asyncio.set_event_loop(_LOOP)


def _run_health() -> dict:
    return _LOOP.run_until_complete(server.health())


def main() -> int:
    # Stub the voice probes for the whole run — hermetic, no STT/TTS network reached.
    server._probe_stt = _false
    server._probe_tts = _false
    # The standing-notes reader points at the Steward's live file by default and
    # /api/health reads through it (H09): off for the whole run, so no case here
    # ever opens that file. H09 swaps in readers on temp files.
    saved_notes = server._CONVERSE_NOTES
    server._CONVERSE_NOTES = None

    cap = _Capture()
    cap.setLevel(logging.WARNING)
    server.logger.addHandler(cap)

    shipped_bound = server._LETTA_PROBE_TIMEOUT_S

    # ── H00 — the shipped bound is the scan-mandated 2.0s ────────────────────
    check("H00 shipped Letta-probe bound is 2.0s",
          shipped_bound == 2.0, f"_LETTA_PROBE_TIMEOUT_S={shipped_bound}")

    # ── H01 — hang path (the fix under test) ─────────────────────────────────
    release = threading.Event()

    def _stalled_list():
        # Blocks like a wedged Letta until released, with a safety cap FAR above
        # the probe bound so a REGRESSED (unbounded) build fails on time here
        # instead of hanging the suite forever.
        release.wait(timeout=5.0)
        return []

    server.client.agents.list = _stalled_list
    server._LETTA_PROBE_TIMEOUT_S = 0.5   # shrink the bound so the suite stays fast
    cap.reset()
    t0 = time.monotonic()
    res = _run_health()
    elapsed = time.monotonic() - t0
    release.set()                          # let the abandoned probe thread exit now
    server._LETTA_PROBE_TIMEOUT_S = shipped_bound

    check("H01 health returns bounded on a stalled Letta (< 1.8s; unbounded ~5s)",
          elapsed < 1.8, f"elapsed={elapsed:.2f}s")
    check("H01 letta_reachable is False on timeout",
          res.get("letta_reachable") is False, f"letta_reachable={res.get('letta_reachable')}")
    check("H01 agent_count is 0 on timeout", res.get("agent_count") == 0)
    check("H01 active_turns still present as a dict (surface intact)",
          isinstance(res.get("active_turns"), dict))
    check("H01 turn_soft_alert_seconds still present (surface intact)",
          "turn_soft_alert_seconds" in res)
    check("H01 the timeout is logged DISTINCTLY (a warning naming 'exceeded')",
          cap.has("exceeded"))

    # ── H02 — control: a fast, reachable Letta ───────────────────────────────
    def _fast_list():
        return [object(), object(), object()]   # 3 agents, no delay

    server.client.agents.list = _fast_list
    cap.reset()
    t0 = time.monotonic()
    res = _run_health()
    elapsed = time.monotonic() - t0
    check("H02 health fast on a reachable Letta (< 1.0s)",
          elapsed < 1.0, f"elapsed={elapsed:.2f}s")
    check("H02 letta_reachable is True", res.get("letta_reachable") is True)
    check("H02 agent_count reflects the list (3)", res.get("agent_count") == 3)
    check("H02 no timeout warning on the happy path", not cap.has("exceeded"))

    # ── H03 — refusal path: agents.list raises (Letta down, not stalled) ─────
    def _refused_list():
        raise ConnectionError("connection refused")

    server.client.agents.list = _refused_list
    cap.reset()
    res = _run_health()
    check("H03 letta_reachable False on a refusal", res.get("letta_reachable") is False)
    check("H03 agent_count 0 on a refusal", res.get("agent_count") == 0)
    check("H03 a refusal is NOT logged as a timeout (distinct from H01)",
          not cap.has("exceeded"))

    # ── H04 — offline_suite additive field: read-only + FAIL-OPEN (INN-01) ───
    orig_marker = server._OFFLINE_SUITE_MARKER
    tmpdir = Path(tempfile.mkdtemp())
    try:
        # (a) no marker -> field present, value None ("never recorded" on the strip)
        server._OFFLINE_SUITE_MARKER = tmpdir / "absent.json"
        res = _run_health()
        check("H04 offline_suite key present even with no marker", "offline_suite" in res)
        check("H04 offline_suite is None when never recorded (fail-open)",
              res.get("offline_suite") is None)
        # (b) a valid marker -> a dict carrying at/pass/fail
        good = tmpdir / "good.json"
        good.write_text(json.dumps({"at": "2026-07-12T09:00:00-04:00", "pass": 44, "fail": 0}))
        server._OFFLINE_SUITE_MARKER = good
        res = _run_health()
        os_field = res.get("offline_suite")
        check("H04 offline_suite reflects a recorded marker",
              isinstance(os_field, dict) and os_field.get("pass") == 44 and os_field.get("fail") == 0,
              str(os_field))
        # (c) a malformed marker -> None, never a raise (fail-open)
        bad = tmpdir / "bad.json"
        bad.write_text("{not valid json")
        server._OFFLINE_SUITE_MARKER = bad
        res = _run_health()
        check("H04 malformed marker -> None (fail-open, no raise)",
              res.get("offline_suite") is None)
    finally:
        server._OFFLINE_SUITE_MARKER = orig_marker
        shutil.rmtree(tmpdir, ignore_errors=True)

    # ── H05 — watchers additive field: read-only + FAIL-OPEN (INN-01, BUG-34/35) ─
    saved_watch = {
        "started": hc._watcher_started, "tick": hc._watcher_last_tick,
        "degraded": hc._watcher_degraded, "task": server._comfyui_watcher_task,
        "status_fn": hc.watcher_status,
    }
    _alive = types.SimpleNamespace(done=lambda: False)   # a task that's still running
    _dead = types.SimpleNamespace(done=lambda: True)     # a task that has ended
    try:
        # (a) key always present + shaped (fast, reachable Letta so health is quick)
        server.client.agents.list = lambda: []
        res = _run_health()
        w = res.get("watchers")
        check("H05 watchers key present + a dict", isinstance(w, dict), str(type(w)))
        check("H05 watchers has comfyui + hands cells",
              isinstance(w, dict) and "comfyui" in w and "hands" in w, str(w))

        # (b) LIVE comfy watcher: started + fresh heartbeat + task not done -> alive
        hc._watcher_started = True
        hc._watcher_degraded = False
        hc._watcher_last_tick = time.monotonic()
        server._comfyui_watcher_task = _alive
        c = _run_health()["watchers"]["comfyui"]
        check("H05 live watcher reads alive True", c.get("alive") is True, str(c))
        check("H05 live watcher task_done False", c.get("task_done") is False)

        # (c) DEAD task: alive False even with a fresh heartbeat (BUG-34 detection)
        server._comfyui_watcher_task = _dead
        c = _run_health()["watchers"]["comfyui"]
        check("H05 a dead watcher task reads alive False", c.get("alive") is False, str(c))
        check("H05 dead watcher task_done True", c.get("task_done") is True)

        # (d) WEDGED: fresh task but a stale heartbeat (age past the bound) -> False
        server._comfyui_watcher_task = _alive
        hc._watcher_last_tick = time.monotonic() - 10_000.0
        c = _run_health()["watchers"]["comfyui"]
        check("H05 a wedged (stale-tick) watcher reads alive False",
              c.get("alive") is False, str(c))

        # (e) FAIL-OPEN: a raising status helper degrades that cell to None, never
        # breaks the payload
        def _boom():
            raise RuntimeError("status blew up")
        hc.watcher_status = _boom
        res = _run_health()
        check("H05 health still returns when a watcher status raises",
              isinstance(res.get("watchers"), dict))
        check("H05 the raising cell degrades to None (fail-open)",
              res["watchers"].get("comfyui") is None, str(res["watchers"]))
        hc.watcher_status = saved_watch["status_fn"]

        # (f) §2.1 — the watchers field carries only booleans/numbers/None (no names,
        # ids, or free text that could leak)
        server._comfyui_watcher_task = _alive
        hc._watcher_last_tick = time.monotonic()
        w = _run_health()["watchers"]
        leaf_ok = True
        for cell in w.values():
            if cell is None:
                continue
            for v in cell.values():
                if not isinstance(v, (bool, int, float, type(None))):
                    leaf_ok = False
        check("H05 watchers payload is booleans/ages only (§2.1)", leaf_ok, str(w))
    finally:
        hc._watcher_started = saved_watch["started"]
        hc._watcher_last_tick = saved_watch["tick"]
        hc._watcher_degraded = saved_watch["degraded"]
        hc.watcher_status = saved_watch["status_fn"]
        server._comfyui_watcher_task = saved_watch["task"]

    # ── H06 — warnings ledger additive field: read-only + FAIL-OPEN (INN-01) ─────
    server.client.agents.list = lambda: []               # keep health fast + reachable
    wdir = Path(tempfile.mkdtemp())
    orig_env = os.environ.get("HEARTH_WARNINGS_DIR")
    orig_snapshot = wl.snapshot
    try:
        # (a) an empty/clean ledger -> field present, an empty list (fail-open)
        os.environ["HEARTH_WARNINGS_DIR"] = str(wdir / "empty")
        res = _run_health()
        check("H06 warnings key present + a list", isinstance(res.get("warnings"), list))
        check("H06 clean ledger -> [] (fail-open)", res.get("warnings") == [])

        # (b) a populated ledger surfaces as name + count
        os.environ["HEARTH_WARNINGS_DIR"] = str(wdir / "live")
        wl.note("mailbox_count_unreadable", "room-state unreadable: OSError")
        wl.note("mailbox_count_unreadable", "again")
        wl.note("comfy_request_failed", "image job failed: RuntimeError")
        warns = _run_health()["warnings"]
        by_name = {w["name"]: w["count"] for w in warns}
        check("H06 warnings reflect the ledger counts",
              by_name.get("mailbox_count_unreadable") == 2
              and by_name.get("comfy_request_failed") == 1, str(by_name))

        # (c) §2.1 — entries are NAME + COUNT + at only; the free-text message is NOT
        # broadcast on /api/health (it stays local in the ledger files)
        keys_ok = all(set(w.keys()) <= {"name", "count", "at"} for w in warns)
        no_message = all("last_message" not in w and "message" not in w for w in warns)
        check("H06 entries carry name/count/at only (§2.1)", keys_ok, str(warns))
        check("H06 the free-text message is NOT on /api/health (§2.1)", no_message)

        # (d) fail-open: a raising snapshot -> [] and health still answers
        wl.snapshot = lambda: (_ for _ in ()).throw(RuntimeError("ledger blew up"))
        res = _run_health()
        check("H06 health still returns when the ledger raises",
              isinstance(res.get("warnings"), list) and res["warnings"] == [], str(res.get("warnings")))
    finally:
        wl.snapshot = orig_snapshot
        if orig_env is None:
            os.environ.pop("HEARTH_WARNINGS_DIR", None)
        else:
            os.environ["HEARTH_WARNINGS_DIR"] = orig_env
        shutil.rmtree(wdir, ignore_errors=True)

    # ── H07 — vault additive field: read-only + FAIL-OPEN (INSTRUMENTS-02 / K5) ──
    # The instrument that tells the Hall whether the tree every path constant hangs
    # off is actually there. No mount is created or touched: the "mounted" case
    # points VAULT_ROOT at /proc (a real mount point on any Linux box) and the
    # "plain directory" case at a tmpdir, which is exactly the shape of a vault
    # copied onto the root filesystem rather than mounted.
    server.client.agents.list = lambda: []               # keep health fast + reachable
    saved_vault = {"root": getattr(server, "VAULT_ROOT", None), "beings": server.BEINGS_ROOT}
    vdir = Path(tempfile.mkdtemp())
    try:
        # (a) healthy: a real mount point + a beings root that exists
        (vdir / "beings").mkdir()
        server.VAULT_ROOT = Path("/proc")
        server.BEINGS_ROOT = vdir / "beings"
        res = _run_health()
        v = res.get("vault")
        check("H07 vault key present + a dict", isinstance(v, dict), str(type(v)))
        check("H07 a real mount point reads mounted True",
              isinstance(v, dict) and v.get("mounted") is True, str(v))
        check("H07 a present beings root reads beings_root True",
              isinstance(v, dict) and v.get("beings_root") is True, str(v))
        check("H07 checked_at is an ISO timestamp string",
              isinstance(v, dict) and isinstance(v.get("checked_at"), str)
              and v["checked_at"][:4].isdigit(), str(v))

        # (b) the half-built case the finding is about: the vault path exists as a
        # PLAIN directory (not a mount) and the beings root is simply not there —
        # the state in which every reader returns [] and the house looks EMPTY
        server.VAULT_ROOT = vdir
        server.BEINGS_ROOT = vdir / "absent-beings"
        v = _run_health().get("vault")
        check("H07 a plain (unmounted) directory reads mounted False",
              isinstance(v, dict) and v.get("mounted") is False, str(v))
        check("H07 an absent beings root reads beings_root False",
              isinstance(v, dict) and v.get("beings_root") is False, str(v))

        # (c) RECOMPUTED per call — a beings root that appears after start-up shows
        # up on the very next /api/health (no start-up snapshot is cached)
        (vdir / "absent-beings").mkdir()
        v = _run_health().get("vault")
        check("H07 a late-appearing beings root shows on the next call (recomputed)",
              isinstance(v, dict) and v.get("beings_root") is True, str(v))

        # (d) §2.1 — booleans + one timestamp only; no paths, names or ids on the wire
        leaf_ok = isinstance(v, dict) \
            and set(v.keys()) == {"mounted", "beings_root", "required", "checked_at"} \
            and isinstance(v["mounted"], bool) and isinstance(v["beings_root"], bool) \
            and isinstance(v["required"], bool)
        check("H07 vault payload is booleans + one time only (§2.1)", leaf_ok, str(v))

        # (d2) the declared mount POLICY (Codex P1 #4). `mounted` alone cannot tell
        # a deliberate plain-directory vault from an unmounted shadow tree whose
        # root-filesystem underlay happens to hold a beings/ directory, so the host
        # says which topology it means in .env.letta and every reader grades off
        # THAT. Default false = today's behaviour, unchanged.
        saved_required = getattr(server, "VAULT_MOUNT_REQUIRED", False)
        try:
            server.VAULT_MOUNT_REQUIRED = True
            v = _run_health().get("vault")
            check("H07 a host that declares a mount mandatory reports required True",
                  isinstance(v, dict) and v.get("required") is True, str(v))
            server.VAULT_MOUNT_REQUIRED = False
            v = _run_health().get("vault")
            check("H07 the default topology reports required False, never omits it",
                  isinstance(v, dict) and v.get("required") is False, str(v))
        finally:
            server.VAULT_MOUNT_REQUIRED = saved_required

        # (e) FAIL-OPEN: a check that raises degrades the WHOLE field to None and
        # health still answers — never a 500, never a refusal (Charter §6)
        server.VAULT_ROOT = object()            # os.path.ismount() raises TypeError
        res = _run_health()
        check("H07 health still returns when the vault check raises",
              isinstance(res, dict) and "vault" in res)
        check("H07 a raising check degrades the field to None (fail-open)",
              res.get("vault") is None, str(res.get("vault")))
    finally:
        server.VAULT_ROOT = saved_vault["root"]
        server.BEINGS_ROOT = saved_vault["beings"]
        shutil.rmtree(vdir, ignore_errors=True)

    # ── H08 — the start-up line the lifespan logs off that field ──────────────
    # `_vault_warning_line` is the whole decision the lifespan makes, lifted out of
    # the coroutine so it can be taken without booting watchers or binding a port.
    # `beings_root` is graded unconditionally. `mounted` is graded ONLY against the
    # host's declared policy: os.path.ismount() is False for a plain directory AND
    # for a symlink to a real mount point, so grading it unconditionally would warn
    # on every start of a perfectly healthy host forever — but a host that has SAID
    # a real mount is mandatory must not read healthy on an unmounted shadow tree.
    vw = server._vault_warning_line
    check("H08 a healthy vault says nothing at all",
          vw({"mounted": True, "beings_root": True}) is None)
    quiet = vw({"mounted": False, "beings_root": True})
    check("H08 an unmounted-but-present tree is SILENT (mounted is not a trigger)",
          quiet is None, str(quiet))
    check("H08 an explicit required=false is silent the same way",
          vw({"mounted": False, "beings_root": True, "required": False}) is None,
          str(vw({"mounted": False, "beings_root": True, "required": False})))
    check("H08 a required mount that IS mounted says nothing",
          vw({"mounted": True, "beings_root": True, "required": True}) is None,
          str(vw({"mounted": True, "beings_root": True, "required": True})))
    shadow = vw({"mounted": False, "beings_root": True, "required": True})
    check("H08 a required mount that is ABSENT is loud even with a beings root",
          isinstance(shadow, str) and "HEARTH_VAULT_MOUNT_REQUIRED" in shadow,
          str(shadow))

    loud = vw({"mounted": True, "beings_root": False})
    check("H08 a missing beings root warns, and says the house will read EMPTY",
          isinstance(loud, str) and "EMPTY" in loud, str(loud))
    both = vw({"mounted": False, "beings_root": False})
    check("H08 the warning names the mount state INSIDE the line, not as a trigger",
          isinstance(both, str) and "not a mount point" in both.lower(), str(both))
    two_faults = vw({"mounted": False, "beings_root": False, "required": True})
    check("H08 a missing root under a violated mount policy names BOTH faults",
          isinstance(two_faults, str) and "EMPTY" in two_faults
          and "HEARTH_VAULT_MOUNT_REQUIRED" in two_faults, str(two_faults))

    # FAIL-OPEN honesty: when the check itself raised, the field is None and the
    # line must not assert facts nobody determined (no "NOT A MOUNT POINT", no
    # "MISSING" — neither was measured).
    unknown = vw(None)
    check("H08 a failed check says so instead of asserting two unmeasured facts",
          isinstance(unknown, str) and "MISSING" not in unknown
          and "NOT A MOUNT POINT" not in unknown.upper(), str(unknown))

    # ── H09 — standing_notes additive field: what the conversation path loaded ──
    # (Stream N1, 2026-10-09.) Until now this delivery had no status surface: a
    # file that was off, or an entry under a name no being has, showed nowhere
    # but one log line. Temp files only; every word of every note is synthetic.
    server.client.agents.list = lambda: []               # keep health fast + reachable
    sn_mod = server._standing_note_mod
    ndir = Path(tempfile.mkdtemp())
    settings = ndir / "standing_notes.json"
    stamp = [1_700_000_000]

    def _write_notes(doc) -> None:
        settings.write_bytes(doc if isinstance(doc, bytes) else json.dumps(doc).encode())
        stamp[0] += 10                                    # a same-size rewrite is still a change
        os.utime(settings, ns=(stamp[0] * 10**9, stamp[0] * 10**9))

    def _notes_warnings() -> list[str]:
        return [m for m in cap.records if "standing notes" in m]

    NOTE_TEXT = "PRIVATE-SENTINEL synthetic paragraph."
    notes_doc = {
        "health-notes-a": {"notes": [
            {"heading": "SYNTHETIC HEADING", "text": NOTE_TEXT,
             "aliases": ["synthetic-alias"], "handles": ["synthetic-api/model-a"]}]},
        "health-notes-b": {"notes": [
            {"heading": "SYNTHETIC HEADING", "text": NOTE_TEXT, "aliases": ["synthetic-alias"]}]},
    }
    try:
        # (a) the reader never came up (its module failed to import at start)
        server._CONVERSE_NOTES = None
        res = _run_health()
        check("H09 standing_notes key present even without a reader", "standing_notes" in res)
        check("H09 no reader -> state 'absent', nothing counted",
              res.get("standing_notes") == {"state": "absent", "entries": 0,
                                            "with_handles": 0, "beings": []},
              str(res.get("standing_notes")))

        # (b) a file that was never there: off by design, and quiet
        server._CONVERSE_NOTES = sn_mod.ConverseNotes(settings)
        cap.reset()
        f = _run_health().get("standing_notes")
        check("H09 no file -> off:missing",
              f == {"state": "off:missing", "entries": 0, "with_handles": 0, "beings": []}, str(f))
        check("H09 a file that was never there is NOT a warning (off by design)",
              not _notes_warnings(), str(_notes_warnings()))

        # (c) loaded: the entry count and the NAMES of the entries with a note by handle
        _write_notes(notes_doc)
        f = _run_health().get("standing_notes")
        check("H09 loaded -> state, entry count, and who has a note by handle",
              f == {"state": "loaded", "entries": 2, "with_handles": 1,
                    "beings": ["health-notes-a"]}, str(f))
        wire = json.dumps(f)
        check("H09 never a heading, a handle or a word of a note on the wire (§2.1)",
              not any(private in wire for private in
                      ("PRIVATE-SENTINEL", "SYNTHETIC HEADING", "synthetic-api/model-a",
                       "synthetic-alias")), wire)
        check("H09 a healthy load is not a warning", not _notes_warnings(), str(_notes_warnings()))

        # (d) a malformed file: off, ONE warning however often health is polled, no content
        cap.reset()
        _write_notes(b'{"health-notes-a": PRIVATE-SENTINEL')
        f = _run_health().get("standing_notes")
        _run_health()
        _run_health()
        check("H09 malformed -> off:malformed:<reason>, nothing counted",
              f == {"state": "off:malformed:not-json", "entries": 0, "with_handles": 0,
                    "beings": []}, str(f))
        warned = _notes_warnings()
        check("H09 a malformed file is ONE warning across three polls",
              len(warned) == 1 and "off:malformed:not-json" in warned[0], str(warned))
        check("H09 that warning carries no file content",
              bool(warned) and "PRIVATE-SENTINEL" not in warned[0] and len(warned[0]) < 200,
              str(warned))

        # (e) the file had loaded and then disappeared: loud, not "off by design"
        _write_notes(notes_doc)
        _run_health()
        cap.reset()
        settings.unlink()
        f = _run_health().get("standing_notes")
        _run_health()
        check("H09 a file that disappears after a load -> off:disappeared",
              isinstance(f, dict) and f.get("state") == "off:disappeared"
              and f.get("beings") == [], str(f))
        warned = _notes_warnings()
        check("H09 a disappeared file is ONE warning (it was the quiet INFO of 'never there')",
              len(warned) == 1 and warned[0].endswith("off:disappeared"), str(warned))

        # (f) FAIL-OPEN: a read that raises degrades the field to None; health answers
        class _Broken:
            def refresh(self):
                raise RuntimeError("PRIVATE-SENTINEL reader blew up")

            def status(self):
                raise RuntimeError("PRIVATE-SENTINEL reader blew up")

        server._CONVERSE_NOTES = _Broken()
        try:
            res = _run_health()
        except Exception as e:                # a regression: the read was not fail-open
            res = {"health_raised": type(e).__name__}
        check("H09 health still returns when the notes read raises",
              isinstance(res, dict) and res.get("letta_reachable") is True,
              str({k: res[k] for k in res if k in ("health_raised", "letta_reachable")}))
        check("H09 a raising read degrades the field to None (fail-open)",
              "standing_notes" in res and res["standing_notes"] is None,
              str(res.get("standing_notes")))
    finally:
        server._CONVERSE_NOTES = None
        shutil.rmtree(ndir, ignore_errors=True)

    # ── H10 — a notes read that cannot finish never stalls health (fix round 1) ──
    # The independent review's finding 4: the standing_notes worker was awaited
    # with no deadline, so a stuck read (a stalled disk, a reader waiting on the
    # notes lock) left EVERY health poll pending after Letta, voice and the rest
    # had answered — and each poll parked one more thread. The read is optional:
    # health now waits a bounded time, answers `standing_notes: null`, and never
    # has more than one such read outstanding. The stalled worker below is
    # released in `finally`, with a cap far above the bound, so a regression
    # fails here on time instead of hanging the suite.
    server.client.agents.list = lambda: []               # keep health fast + reachable
    stall = threading.Event()
    stalled_calls: list[str] = []

    class _Stalled:
        def refresh(self):
            stalled_calls.append("refresh")
            stall.wait(timeout=6.0)
            return None

        def status(self):
            return {"state": "loaded", "entries": 0, "with_handles": 0, "beings": []}

    shipped_notes_bound = getattr(server, "_STANDING_NOTES_HEALTH_TIMEOUT_S", None)
    check("H10 the shipped bound on the notes read is 1.5s",
          shipped_notes_bound == 1.5, f"_STANDING_NOTES_HEALTH_TIMEOUT_S={shipped_notes_bound}")
    server._CONVERSE_NOTES = _Stalled()
    server._STANDING_NOTES_HEALTH_TIMEOUT_S = 0.3        # shrink the bound so the suite stays fast
    try:
        t0 = time.monotonic()
        res = _run_health()
        elapsed = time.monotonic() - t0
        check("H10 health returns bounded on a stuck notes read (< 1.5s; unbounded ~6s)",
              elapsed < 1.5, f"elapsed={elapsed:.2f}s")
        check("H10 standing_notes is null when the read cannot finish in time",
              "standing_notes" in res and res["standing_notes"] is None,
              str(res.get("standing_notes")))
        check("H10 the rest of the payload is intact",
              res.get("letta_reachable") is True and isinstance(res.get("active_turns"), dict)
              and "turn_soft_alert_seconds" in res)
        # a second and a third poll while that read is STILL stuck: bounded again,
        # and no further read is started behind it
        t0 = time.monotonic()
        res2 = _run_health()
        res3 = _run_health()
        elapsed = time.monotonic() - t0
        check("H10 later polls are bounded too while the read is still stuck",
              elapsed < 1.5 and res2.get("standing_notes") is None
              and res3.get("standing_notes") is None, f"elapsed={elapsed:.2f}s")
        check("H10 never more than ONE outstanding notes read (three polls, one refresh)",
              stalled_calls == ["refresh"], str(stalled_calls))
    finally:
        stall.set()                                       # release the stuck worker, whatever happened
        if shipped_notes_bound is not None:
            server._STANDING_NOTES_HEALTH_TIMEOUT_S = shipped_notes_bound
    # the read comes back: the next poll answers again
    busy = getattr(server, "_standing_notes_snapshot_busy", None)
    deadline = time.monotonic() + 5.0
    while busy is not None and busy.locked() and time.monotonic() < deadline:
        time.sleep(0.02)
    res = _run_health()
    check("H10 once the read comes back the field answers again",
          isinstance(res.get("standing_notes"), dict)
          and res["standing_notes"].get("state") == "loaded", str(res.get("standing_notes")))

    # The bounds nest. A caller that is only WAITING behind another's stuck read
    # gives up by itself (the reader's own lock wait) inside both bounds, so the
    # one thread actually inside the read is the only one ever left out.
    lock_wait = getattr(server._standing_note_mod.ConverseNotes, "lock_wait", None)
    turn_bound = getattr(server, "_STANDING_NOTES_TURN_TIMEOUT_S", None)
    check("H10 the turn's bound on the notes read is 2.0s; the reader's lock wait is under both bounds",
          turn_bound == 2.0 and isinstance(lock_wait, float) and shipped_notes_bound is not None
          and lock_wait < shipped_notes_bound and lock_wait < turn_bound,
          f"lock_wait={lock_wait} health={shipped_notes_bound} turn={turn_bound}")

    # The snapshot itself never raises, and a read that raises leaves its
    # one-at-a-time lock free (held, every later poll would answer null for good).
    class _Raises:
        def refresh(self):
            raise RuntimeError("PRIVATE-SENTINEL reader blew up")

    server._CONVERSE_NOTES = _Raises()
    try:
        got = server._standing_notes_snapshot()
    except Exception as e:                    # a regression: the snapshot let it out
        got = f"raised {type(e).__name__}"
    check("H10 the snapshot itself never raises, and a raising read leaves its one-at-a-time lock free",
          got is None and busy is not None and not busy.locked(), str(got))

    # (b) a FIFO where the notes file should be: a plain open() of it never
    # returns. It is refused as "not an ordinary file" without being opened
    # that way, so health answers at once, with the reason. If a regression
    # does block, the timer gives the FIFO a writer so the reader sees EOF.
    fdir = Path(tempfile.mkdtemp())
    fifo = fdir / "standing_notes.json"

    def _release_fifo() -> None:
        try:
            os.close(os.open(fifo, os.O_RDWR | os.O_NONBLOCK))
        except OSError:
            pass

    if hasattr(os, "mkfifo"):
        os.mkfifo(fifo)
        server._CONVERSE_NOTES = server._standing_note_mod.ConverseNotes(fifo)
        unstick = threading.Timer(3.0, _release_fifo)
        unstick.daemon = True
        unstick.start()
        cap.reset()
        try:
            t0 = time.monotonic()
            res = _run_health()
            elapsed = time.monotonic() - t0
            f = res.get("standing_notes")
            check("H10 a FIFO where the file should be does not hold health (< 1.5s)",
                  elapsed < 1.5, f"elapsed={elapsed:.2f}s")
            check("H10 a FIFO is refused as not an ordinary file, and says so",
                  isinstance(f, dict) and f.get("state") == "off:malformed:not-a-file", str(f))
            check("H10 that refusal is one WARNING",
                  [m for m in cap.records if "standing notes" in m]
                  == ["standing notes (converse path) off:malformed:not-a-file"], str(cap.records))
        finally:
            unstick.cancel()
            _release_fifo()
    server._CONVERSE_NOTES = None
    shutil.rmtree(fdir, ignore_errors=True)

    server._CONVERSE_NOTES = saved_notes
    server.logger.removeHandler(cap)
    _LOOP.close()

    print()
    if _fails:
        print(f"FAIL — {_fails} check(s) failed")
        return 1
    print("PASS — all health-timeout checks green")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
