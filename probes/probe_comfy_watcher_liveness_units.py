#!/usr/bin/env python3
"""Probe — ComfyUI watcher liveness + robustness units (BUG-34/35, Wave V).

Hermetic: exercises hearth_comfy.py in-process against tmp dirs — no live ComfyUI
(127.0.0.1:8188 is never contacted; the per-request coroutine is stubbed), no vault
writes. Pins the three robustness fixes:

  C01 watcher_status() shape/types — the read-only /api/health contract, at rest
  C02 BUG-34 degrade: a bad/missing workflow file makes _prewarm_workflows mark the
      watcher DEGRADED and return — it NEVER raises (the old code raised and the
      watcher died permanently); all-good workflows -> not degraded
  C03 BUG-35 strong ref: _scan_once dispatches a queued request as a task held in
      _request_tasks (so it can't be GC'd mid-run) and discards it on done
  C04 acceptance: with a BAD workflow, the real comfyui_watcher still STARTS, stays
      ALIVE (task not done), and stamps a monotonic heartbeat every tick
  C05 BUG-69/INN-01 adopter: a failed image job notes the warnings ledger
      (comfy_request_failed) AND still writes an error result to the queue
  C08 the "never contacted" above, enforced: building an HTTP client anywhere in
      this probe is counted and refused (C07's job once POSTed /free to the real
      ComfyUI, because its memory-release step was the one call left unstubbed)

Run:
    python probes/probe_comfy_watcher_liveness_units.py
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO))

import hearth_comfy as hc  # noqa: E402  (sys.path adjusted above)
import warnings_ledger as wl  # noqa: E402  (comfy error path adopts the ledger)

_fails = 0
_LOOP = asyncio.new_event_loop()
asyncio.set_event_loop(_LOOP)


def check(label: str, cond: bool, detail: str = "") -> None:
    global _fails
    if not cond:
        _fails += 1
    print(f"  {'PASS' if cond else 'FAIL'}  {label}" + (f"  — {detail}" if detail else ""))


def _reset_state() -> None:
    hc._watcher_last_tick = None
    hc._watcher_started = False
    hc._watcher_degraded = False
    hc._request_tasks = set()
    hc._inflight = set()
    hc._workflow_cache = {}


def _good_workflow(path: Path) -> None:
    path.write_text(json.dumps({"3": {"inputs": {}}, "6": {"inputs": {}}}), encoding="utf-8")


def main() -> int:
    root = Path(tempfile.mkdtemp(prefix="hearth-comfy-test-"))
    saved = {
        "WORKFLOW_PATHS": hc.WORKFLOW_PATHS,
        "WORKFLOW_ALLOWLIST": hc.WORKFLOW_ALLOWLIST,
        "WATCHER_TICK": hc.WATCHER_TICK,
        "_process_with_inflight": hc._process_with_inflight,
    }
    # INSTRUMENTS-07 — the warnings ledger is redirected to tmp for the WHOLE probe
    # and the caller's value is RESTORED on the way out. The old code set the var for
    # C05 and then POPPED it, which also discarded run_offline_tests.py's suite-wide
    # redirect, so every later failure path (C07's write-group failure) wrote a fake
    # comfy_request_failed counter into the LIVE /mnt/vault/orchestra/warnings tree
    # and the Hall's Warnings cell reported a ComfyUI outage that never happened.
    prev_warnings_dir = os.environ.get("HEARTH_WARNINGS_DIR")
    os.environ["HEARTH_WARNINGS_DIR"] = str(root / "warnings")
    # The docstring's promise, enforced for the WHOLE probe: hearth_comfy's only
    # way out is an httpx.AsyncClient, so building one here is counted and
    # refused. (C07 used to build one: the job's "give the card back" step was
    # not stubbed and POSTed /free to the real ComfyUI on 127.0.0.1:8188.)
    http_clients: list[str] = []
    real_async_client = hc.httpx.AsyncClient

    class _NoHttpClient:
        def __init__(self, *a, **k):
            http_clients.append("AsyncClient")
            raise RuntimeError("hermetic probe: no HTTP client may be built")

    hc.httpx.AsyncClient = _NoHttpClient
    try:
        # ── C01 — watcher_status() shape at rest ─────────────────────────────
        _reset_state()
        st = hc.watcher_status()
        check("C01 status has the health-contract keys",
              set(st) == {"started", "last_tick_age_s", "degraded", "inflight"}, str(st))
        check("C01 last_tick_age_s is None before any tick", st["last_tick_age_s"] is None)
        check("C01 started False / degraded False / inflight 0 at rest",
              st["started"] is False and st["degraded"] is False and st["inflight"] == 0)
        try:
            json.dumps(st); ser = True
        except TypeError:
            ser = False
        check("C01 status is JSON-serializable (health payload)", ser)

        # ── C02 — BUG-34 degrade: bad workflow must NOT raise ────────────────
        good = root / "good.api.json"; _good_workflow(good)
        missing = root / "does_not_exist.api.json"   # never created

        # (a) all-good -> not degraded, no raise
        _reset_state()
        hc.WORKFLOW_PATHS = {"ok": good}
        hc.WORKFLOW_ALLOWLIST = frozenset(hc.WORKFLOW_PATHS)
        raised = False
        try:
            hc._prewarm_workflows()
        except Exception as e:  # noqa: BLE001
            raised = True; print(f"    (unexpected raise: {e!r})")
        check("C02a all-good prewarm does not raise", not raised)
        check("C02a all-good prewarm -> not degraded", hc._watcher_degraded is False)

        # (b) a missing/bad file -> DEGRADED, still no raise (the BUG-34 fix)
        _reset_state()
        hc.WORKFLOW_PATHS = {"ok": good, "broken": missing}
        hc.WORKFLOW_ALLOWLIST = frozenset(hc.WORKFLOW_PATHS)
        raised = False
        try:
            hc._prewarm_workflows()
        except Exception as e:  # noqa: BLE001
            raised = True; print(f"    (unexpected raise: {e!r})")
        check("C02b bad-workflow prewarm does NOT raise (was: raise+die)", not raised)
        check("C02b bad-workflow prewarm marks DEGRADED", hc._watcher_degraded is True)
        check("C02b the good workflow still cached (independent attempts)",
              "ok" in hc._workflow_cache)

        # ── C03 — BUG-35 strong ref: dispatch holds the task ─────────────────
        _reset_state()
        hc.WORKFLOW_PATHS = {"ok": good}
        hc.WORKFLOW_ALLOWLIST = frozenset(hc.WORKFLOW_PATHS)
        beings = root / "beings"
        qdir = beings / "Ada" / "Images" / hc.QUEUE_DIR_NAME
        qdir.mkdir(parents=True, exist_ok=True)
        (qdir / "rid1.request.json").write_text("{}", encoding="utf-8")

        entered = asyncio.Event()
        release = asyncio.Event()

        async def _controlled(beings_root, being, queue_dir, req_path, request_id):
            entered.set()
            try:
                await release.wait()
            finally:
                hc._inflight.discard(request_id)

        hc._process_with_inflight = _controlled

        async def _c03():
            await hc._scan_once(beings)
            # create_task + set-add happen synchronously inside _scan_once
            in_set = len(hc._request_tasks)
            in_inflight = "rid1" in hc._inflight
            await asyncio.wait_for(entered.wait(), timeout=2.0)   # the task actually ran
            release.set()
            await asyncio.gather(*list(hc._request_tasks), return_exceptions=True)
            return in_set, in_inflight

        held, inflight_marked = _LOOP.run_until_complete(_c03())
        check("C03 dispatched task is held in _request_tasks (BUG-35 strong ref)",
              held >= 1, f"len={held}")
        check("C03 request_id marked in _inflight (re-entry guard intact)", inflight_marked)
        check("C03 done-callback discards the task (no leak)", len(hc._request_tasks) == 0,
              f"residual={len(hc._request_tasks)}")

        # ── C04 — acceptance: a bad workflow -> still alive + heartbeat ───────
        _reset_state()
        hc.WORKFLOW_PATHS = {"broken": missing}          # nothing loadable
        hc.WORKFLOW_ALLOWLIST = frozenset(hc.WORKFLOW_PATHS)
        hc.WATCHER_TICK = 0.02                            # fast ticks for the test
        empty_beings = root / "empty-beings"
        empty_beings.mkdir(parents=True, exist_ok=True)

        async def _c04():
            task = asyncio.create_task(hc.comfyui_watcher(empty_beings))
            await asyncio.sleep(0.15)                     # let it start + tick several times
            alive = not task.done()
            started = hc._watcher_started
            degraded = hc._watcher_degraded
            age = hc.watcher_status()["last_tick_age_s"]
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            return alive, started, degraded, age

        alive, started, degraded, age = _LOOP.run_until_complete(_c04())
        check("C04 watcher STARTED despite a bad workflow", started is True)
        check("C04 watcher DEGRADED (bad workflow noticed)", degraded is True)
        check("C04 watcher is STILL ALIVE — the BUG-34 fix (was: dead)", alive is True)
        check("C04 heartbeat is stamped + fresh (< 0.1s under 0.02s ticks)",
              isinstance(age, float) and age < 0.1, f"age={age}")

        # ── C05 — a failed image job notes the ledger (BUG-69/INN-01 adopter) ──
        _reset_state()
        hc.WORKFLOW_PATHS = {"sd15_basic": good}
        hc.WORKFLOW_ALLOWLIST = frozenset(hc.WORKFLOW_PATHS)
        q = root / "beings2" / "Ada" / "Images" / hc.QUEUE_DIR_NAME
        q.mkdir(parents=True, exist_ok=True)
        req = {"schema_version": "1", "request_id": "rq9", "being": "Ada",
               "workflow": "sd15_basic", "prompt": "a cat", "title": "t"}
        (q / "rq9.request.json").write_text(json.dumps(req), encoding="utf-8")
        orig_post = hc._post_prompt

        async def _boom_post(workflow):
            raise RuntimeError("comfyui down")   # job fails AFTER a valid claim

        hc._post_prompt = _boom_post
        try:
            _LOOP.run_until_complete(
                hc._process_request(root / "beings2", "Ada", q, q / "rq9.request.json"))
        finally:
            hc._post_prompt = orig_post
        snap = {r["name"]: r["count"] for r in wl.snapshot()}
        check("C05 failed image job notes comfy_request_failed",
              snap.get("comfy_request_failed") == 1, str(snap))
        check("C05 an error result is still written to the queue",
              (q / "rq9.result.json").exists())

        # ── C06 — GPT-NEW-015: stale cleanup must EXEMPT an owned in-flight claim
        #     (a job waiting behind the global _comfyui_lock ages past
        #     PROCESSING_TTL but is still ours), yet KEEP its teeth on a genuinely
        #     abandoned claim (post-crash/restart: no live _inflight entry). The
        #     RED is deterministic — the .processing.json mtime is backdated past
        #     the TTL, no timing race.
        def _stale_processing(qd: Path, rid: str) -> Path:
            qd.mkdir(parents=True, exist_ok=True)
            p = qd / f"{rid}.processing.json"
            p.write_text(json.dumps({"request_id": rid, "being": "Ada"}),
                         encoding="utf-8")
            old = time.time() - hc.PROCESSING_TTL - 100      # well past the TTL
            os.utime(p, (old, old))
            return p

        # (a) OWNED — request_id still tracked in _inflight -> NOT expired
        _reset_state()
        q6a = root / "b6a" / "Images" / hc.QUEUE_DIR_NAME
        owned = _stale_processing(q6a, "own1")
        hc._inflight = {"own1"}
        hc._cleanup_stale(q6a, "Ada")
        check("C06a owned in-flight .processing survives stale cleanup",
              owned.exists(), "expired a job we still own (the false-timeout bug)")
        check("C06a no false timeout result written for the owned job",
              not (q6a / "own1.result.json").exists())

        # (b) CONTROL — genuinely abandoned (not in _inflight) STILL expires
        _reset_state()
        q6b = root / "b6b" / "Images" / hc.QUEUE_DIR_NAME
        aband = _stale_processing(q6b, "gone1")
        hc._inflight = set()
        hc._cleanup_stale(q6b, "Ada")
        check("C06b abandoned .processing STILL expires (cleanup keeps teeth)",
              not aband.exists(), "an orphaned claim must not linger forever")
        _res = q6b / "gone1.result.json"
        _timed_out = False
        if _res.exists():
            # I-15: the message is now one of the static sentences in
            # hearth_comfy._ERROR_COPY, so read the STATUS rather than sniff
            # for the old free-text "expired after 900s".
            _body = json.loads(_res.read_text(encoding="utf-8"))
            _timed_out = (_body.get("status") == "timeout"
                          and _body.get("error_message")
                          == hc._ERROR_COPY["abandoned"])
        check("C06b abandoned job gets a timeout result with static copy",
              _timed_out)

        # ── C07 — F7/B9: provenance-sidecar write ordering. A crash mid write-
        #     group must never leave a PNG without its .meta.json (a browser of
        #     Images/ would then see an image with no provenance). Drive the
        #     happy path to the write group, fail the meta write, assert the
        #     invariant "a PNG on disk implies its .meta.json exists".
        _reset_state()
        q7 = root / "beings7" / "Ada" / "Images" / hc.QUEUE_DIR_NAME
        q7.mkdir(parents=True, exist_ok=True)
        images7 = root / "beings7" / "Ada" / "Images"
        req7 = {"schema_version": "1", "request_id": "rq7", "being": "Ada",
                "workflow": "sd15_basic", "prompt": "a cat", "title": "kitty"}
        (q7 / "rq7.request.json").write_text(json.dumps(req7), encoding="utf-8")

        s7 = {k: getattr(hc, k) for k in (
            "_load_workflow", "_post_prompt", "_poll_history",
            "_release_comfyui_memory",
            "_extract_first_image", "_fetch_image", "_atomic_write_bytes",
            "_validate_request")}

        async def _fake_post(wf):
            return "pid7"

        async def _fake_poll(pid, to):
            return {}

        released: list = []

        async def _fake_release(pid):
            # the job's "give the card back" step (POST /free to ComfyUI) — a
            # stub like every other outbound call, never the real service
            released.append(pid)

        async def _fake_fetch(fn, sf, ty):
            return b"PNGBYTES"

        real_bytes = s7["_atomic_write_bytes"]

        def _fail_meta(path, data):
            if str(path).endswith(".meta.json"):
                raise RuntimeError("disk full mid-group")
            return real_bytes(path, data)

        hc._validate_request = lambda *a, **k: None
        hc._load_workflow = lambda name: {"6": {"inputs": {"text": ""}},
                                          "3": {"inputs": {"seed": 0}}}
        hc._post_prompt = _fake_post
        hc._poll_history = _fake_poll
        hc._release_comfyui_memory = _fake_release
        hc._extract_first_image = lambda h: ("out.png", "", "output")
        hc._fetch_image = _fake_fetch
        hc._atomic_write_bytes = _fail_meta
        try:
            try:
                _LOOP.run_until_complete(hc._process_request(
                    root / "beings7", "Ada", q7, q7 / "rq7.request.json"))
            except Exception:
                pass
        finally:
            for k, v in s7.items():
                setattr(hc, k, v)
        pngs = sorted(images7.glob("*.png"))
        orphan = [p.name for p in pngs
                  if not p.with_name(p.name[:-4] + ".meta.json").exists()]
        check("C07 F7/B9: no PNG is left without its .meta.json (sidecars first)",
              orphan == [], f"orphan PNGs={orphan} "
              f"metas={[m.name for m in images7.glob('*.meta.json')]}")
        check("C07 the job's memory-release step ran against the stub, once",
              released == ["pid7"], f"released={released}")

        # ── C08 — the whole probe stayed off the network ─────────────────────
        check("C08 no HTTP client was built in the whole probe "
              "(ComfyUI on 127.0.0.1:8188 is never contacted)",
              http_clients == [], f"built {len(http_clients)} client(s)")

    finally:
        hc.httpx.AsyncClient = real_async_client
        if prev_warnings_dir is None:
            os.environ.pop("HEARTH_WARNINGS_DIR", None)
        else:
            os.environ["HEARTH_WARNINGS_DIR"] = prev_warnings_dir
        for k, v in saved.items():
            setattr(hc, k, v)
        _reset_state()
        _LOOP.close()
        shutil.rmtree(root, ignore_errors=True)

    print()
    if _fails:
        print(f"FAIL — {_fails} comfy-watcher check(s) failed")
        return 1
    print("PASS — all comfy-watcher liveness checks green")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
