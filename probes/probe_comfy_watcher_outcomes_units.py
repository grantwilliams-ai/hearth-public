#!/usr/bin/env python3
"""Probe — ComfyUI watcher terminal-state outcomes (Track B: I-2, I-15, /free, base URL).

Hermetic. The installed ComfyUI is NEVER contacted and no model is ever loaded:
every check drives hearth_comfy.py in-process against a FAKE ComfyUI — a plain
http.server on an ephemeral loopback port that serves scripted /history, /prompt,
/view and /free replies. Vault paths are untouched (tmp dirs only) and the
warnings ledger is redirected for the whole run.

The sibling probe (probe_comfy_watcher_liveness_units.py) covers the watcher's
liveness and its file-queue behaviour; this one covers what the watcher concludes
from ComfyUI and what it is allowed to say about it:

  D01-D10  I-2 terminal-state detection in the REAL _poll_history (it was stubbed
           in every earlier test): absent -> queued -> success; an explicit error
           status beats even a partial image; interruption; a completed success
           with no image; a missing/null/wrong-type status keeps polling; a
           malformed body is tolerated a few times and then stops; the deadline
           stays an UNKNOWN outcome; only the exact prompt entry is read
  D20-D26  I-15 static error copy + safe logs: the being reads one of a small set
           of plain sentences, and a ComfyUI failure body's prompt text, traceback
           and current_inputs reach neither the result, nor a log record, nor the
           warnings ledger
  D30-D34  COMFYUI_FREE_AFTER_JOB: /free is called once after a known terminal
           state (success and error), never when the flag is off, never after an
           unknown timeout, and its own failure never changes the job's result
  D40      config.COMFYUI_BASE validation

Run:
    /mnt/vault/work/hearth-dev/.venv/bin/python3 probes/probe_comfy_watcher_outcomes_units.py
"""
from __future__ import annotations

import asyncio
import http.server
import importlib.util
import json
import logging
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import types
import urllib.parse
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO))

import config  # noqa: E402  (the two ComfyUI knobs this probe exercises)
import hearth_comfy as hc  # noqa: E402  (sys.path adjusted above)
import warnings_ledger as wl  # noqa: E402  (the comfy error path feeds it)

_fails = 0
_LOOP = asyncio.new_event_loop()
asyncio.set_event_loop(_LOOP)

# Canaries planted in every fake ComfyUI failure body. None of these may ever
# surface in a result file, a log record or the warnings ledger: a real ComfyUI
# error message carries the being's prompt, a traceback and the failing node's
# current_inputs (execution.py), and that is private text about a private wish.
CANARY_PROMPT = "CANARYPROMPT-a-secret-wish-nobody-else-may-read"
CANARY_TRACE = "CANARYTRACEBACK-File-nodes-py-line-42"
CANARY_INPUTS = "CANARYCURRENTINPUTS-latent-and-prompt-echo"
CANARIES = (CANARY_PROMPT, CANARY_TRACE, CANARY_INPUTS)


def check(label: str, cond: bool, detail: str = "") -> None:
    global _fails
    if not cond:
        _fails += 1
    print(f"  {'PASS' if cond else 'FAIL'}  {label}" + (f"  — {detail}" if detail else ""))


# ── the fake ComfyUI ──────────────────────────────────────────────────────────

class FakeComfy:
    """An in-process stand-in for ComfyUI's HTTP surface on an ephemeral port.

    `history_plan` is the list of replies GET /history/<id> serves, one per poll;
    the LAST reply repeats forever, so a test can park the fake in one state and
    let the watcher's own loop decide when to stop. Each reply is a dict:
    {"json": obj} | {"raw": bytes} (a malformed body) | {"status": code}.
    """

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.calls: list[dict] = []
        self.history_plan: list[dict] = [{"json": {}}]
        self.prompt_reply: dict = {"json": {"prompt_id": "pid-1"}}
        self.png_bytes = b"\x89PNG\r\n\x1a\nFAKE"
        self.free_reply: dict = {"status": 200}
        self.free_delay = 0.0
        self.free_trickle = None   # (gap_seconds, byte_count): a body that dribbles in
        self.server = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), self._handler_class())
        self.server.daemon_threads = True
        # A deliberate client-side timeout (D34b) leaves the fake writing to a
        # socket nobody is reading; that is the test working, not an error.
        self.server.handle_error = lambda request, addr: None
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def reset(self) -> None:
        with self.lock:
            self.calls.clear()

    def of(self, kind: str) -> list[dict]:
        with self.lock:
            return [c for c in self.calls if c["kind"] == kind]

    def _next_history(self) -> dict:
        with self.lock:
            n = len([c for c in self.calls if c["kind"] == "history"])
        plan = self.history_plan
        return plan[min(n - 1, len(plan) - 1)] if n else plan[0]

    def _handler_class(self):
        fake = self

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):   # keep the probe's output clean
                pass

            def _reply(self, spec: dict) -> None:
                if "raw" in spec:
                    body, status = spec["raw"], spec.get("status", 200)
                    ctype = "application/json; charset=utf-8"
                elif "json" in spec:
                    body = json.dumps(spec["json"]).encode()
                    status = spec.get("status", 200)
                    ctype = "application/json; charset=utf-8"
                elif "bytes" in spec:
                    body, status = spec["bytes"], spec.get("status", 200)
                    ctype = "image/png"
                else:
                    body, status = b"", spec.get("status", 200)
                    ctype = "text/plain"
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _record(self, kind: str, **detail) -> None:
                with fake.lock:
                    fake.calls.append({"kind": kind, "t": time.monotonic(), **detail})

            def do_GET(self):
                path = urllib.parse.urlsplit(self.path).path
                if path.startswith("/history/"):
                    self._record("history", prompt_id=path.split("/")[-1])
                    self._reply(fake._next_history())
                elif path == "/view":
                    self._record("view")
                    self._reply({"bytes": fake.png_bytes})
                else:
                    self._reply({"json": {"error": "not found"}, "status": 404})

            def do_POST(self):
                path = urllib.parse.urlsplit(self.path).path
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n else b""
                if path == "/prompt":
                    self._record("prompt", size=len(raw))
                    self._reply(fake.prompt_reply)
                elif path == "/free":
                    try:
                        body = json.loads(raw or b"{}")
                    except ValueError:
                        body = None
                    self._record("free", body=body)
                    if fake.free_trickle:
                        # Headers at once, then one byte at a time with a gap
                        # SHORTER than the client's per-phase timer — the reply
                        # that a phase timeout alone never gives up on.
                        gap, count = fake.free_trickle
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(count))
                        self.end_headers()
                        try:
                            for _ in range(count):
                                self.wfile.write(b" ")
                                self.wfile.flush()
                                time.sleep(gap)
                        except OSError:
                            pass
                        return
                    if fake.free_delay:
                        time.sleep(fake.free_delay)
                    self._reply(fake.free_reply)
                else:
                    self._reply({"json": {"error": "not found"}, "status": 404})

        return H


class LogTap(logging.Handler):
    """Captures every hearth.comfyui log record so a check can assert what the
    house wrote down — the other half of I-15 (the being's copy is only safe if
    the detail did not simply move into a log line instead)."""

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    def text(self) -> str:
        out = []
        for r in self.records:
            try:
                out.append(r.getMessage())
            except Exception:  # noqa: BLE001  (a bad format must not hide a leak)
                out.append(repr(r.args))
        return "\n".join(out)


# ── fixtures ──────────────────────────────────────────────────────────────────

def _image_outputs(filename: str = "ComfyUI_00001_.png") -> dict:
    return {"9": {"images": [{"filename": filename, "subfolder": "",
                              "type": "output"}]}}


def _error_status(*, completed: bool = False, interrupted: bool = False) -> dict:
    """An errored ComfyUI status block, canaries and all. Shape follows
    execution.py: status_str/completed/messages, messages being (event, payload)
    pairs whose payload carries the prompt text, the traceback and current_inputs."""
    event = "execution_interrupted" if interrupted else "execution_error"
    return {
        "status_str": "error",
        "completed": completed,
        "messages": [
            ["execution_start", {"prompt_id": "pid-1"}],
            [event, {
                "exception_message": f"OutOfMemoryError: {CANARY_TRACE}",
                "exception_type": "torch.cuda.OutOfMemoryError",
                "traceback": [CANARY_TRACE],
                "current_inputs": {"text": [CANARY_INPUTS]},
                "prompt": CANARY_PROMPT,
            }],
        ],
    }


# Deadlines in this probe are chosen by what the check EXPECTS, never by what
# is fast: a case whose right answer is "it resolved" gets a deadline so long
# that a loaded box cannot turn it into a false timeout, and only a case whose
# right answer IS a timeout gets a short one (where load can only make the
# expected outcome arrive sooner). Everything else asserts counts, not seconds.
POLL_DEADLINE = 30.0        # generous: the fixture, not the clock, ends the poll
TIMEOUT_DEADLINE = 0.08     # for the cases that must time out


def _poll(prompt_id: str, timeout: float = POLL_DEADLINE):
    """Run the REAL _poll_history and normalise its outcome to a comparable tuple."""
    try:
        entry = _LOOP.run_until_complete(hc._poll_history(prompt_id, timeout))
        return ("ok", entry)
    except TimeoutError:
        return ("timeout", None)
    except Exception as e:  # noqa: BLE001
        return ("fail", getattr(e, "category", None) or type(e).__name__)


def main() -> int:
    root = Path(tempfile.mkdtemp(prefix="hearth-comfy-outcomes-"))
    fake = FakeComfy()
    tap = LogTap()
    saved = {k: getattr(hc, k) for k in
             ("COMFYUI_BASE", "COMFYUI_POLL_INTERVAL", "COMFYUI_JOB_TIMEOUT")}
    prev_warnings_dir = os.environ.get("HEARTH_WARNINGS_DIR")
    os.environ["HEARTH_WARNINGS_DIR"] = str(root / "warnings")
    hc.COMFYUI_BASE = fake.base
    hc.COMFYUI_POLL_INTERVAL = 0.01          # the fake answers instantly
    hc.logger.addHandler(tap)
    hc.logger.setLevel(logging.DEBUG)
    try:
        # ── D01 — absent -> queued -> success is the ordinary life of a job ───
        fake.reset()
        fake.history_plan = [
            {"json": {}},                                   # not written yet
            {"json": {"pid-1": {"outputs": {}, "status": None}}},   # queued
            {"json": {"pid-1": {"outputs": _image_outputs(),
                                "status": {"status_str": "success",
                                           "completed": True, "messages": []}}}},
        ]
        out, entry = _poll("pid-1")
        check("D01 absent -> queued -> success returns the history entry",
              out == "ok", f"outcome={out}")
        check("D01 the returned entry carries the image",
              out == "ok" and hc._find_first_image(entry) is not None)
        check("D01 an absent entry and an empty one both kept polling",
              len(fake.of("history")) >= 3, f"polls={len(fake.of('history'))}")

        # ── D02 — an explicit error ends the wait NOW (I-2). ComfyUI writes
        #     completed=False on failure (main.py: completed=e.success), so
        #     completed is no help; status_str is.
        fake.reset()
        fake.history_plan = [
            {"json": {"pid-1": {"outputs": {}, "status": _error_status()}}}]
        out, cat = _poll("pid-1")
        check("D02 error status -> terminal failure (was: wait out the timeout)",
              (out, cat) == ("fail", "render_failed"), f"{out}/{cat}")
        # "At once" is counted, not timed: the loop raised on the FIRST reply
        # that said error, so it asked exactly once. A wall-clock assertion
        # here would only measure how busy the box is.
        check("D02 it gave up on the first reply, not at the deadline",
              len(fake.of("history")) == 1, f"polls={len(fake.of('history'))}")

        # ── D03 — an error with a PARTIAL image must NOT read as success ──────
        fake.reset()
        fake.history_plan = [
            {"json": {"pid-1": {"outputs": _image_outputs("partial.png"),
                                "status": _error_status()}}}]
        out, cat = _poll("pid-1")
        check("D03 error BEATS a partial image output (status checked first)",
              (out, cat) == ("fail", "render_failed"), f"{out}/{cat}")

        # ── D04 — an interrupted render is its own kind of ending ─────────────
        fake.reset()
        fake.history_plan = [
            {"json": {"pid-1": {"outputs": {},
                                "status": _error_status(interrupted=True)}}}]
        out, cat = _poll("pid-1")
        check("D04 an interruption is terminal and named as such",
              (out, cat) == ("fail", "interrupted"), f"{out}/{cat}")

        # ── D05 — a completed success with no image is terminal "no image" ────
        fake.reset()
        fake.history_plan = [
            {"json": {"pid-1": {"outputs": {"12": {"text": ["done"]}},
                                "status": {"status_str": "success",
                                           "completed": True, "messages": []}}}}]
        out, cat = _poll("pid-1")
        check("D05 completed success with no image -> terminal 'no image'",
              (out, cat) == ("fail", "no_image"), f"{out}/{cat}")

        # ── D06 — a missing / null / wrong-type status is NOT failure ─────────
        for label, status in (("missing", "__absent__"), ("null", None),
                              ("a string", "running"), ("a list", [])):
            fake.reset()
            entry_body: dict = {"outputs": {}}
            if status != "__absent__":
                entry_body["status"] = status
            fake.history_plan = [
                {"json": {"pid-1": entry_body}},
                {"json": {"pid-1": entry_body}},
                {"json": {"pid-1": {"outputs": _image_outputs(),
                                    "status": {"status_str": "success",
                                               "completed": True}}}},
            ]
            out, _ = _poll("pid-1")
            check(f"D06 status {label} keeps polling, then succeeds",
                  out == "ok", f"outcome={out}")
        # completed=false alone is silence, not failure
        fake.reset()
        fake.history_plan = [
            {"json": {"pid-1": {"outputs": {},
                                "status": {"completed": False, "messages": []}}}}]
        out, _ = _poll("pid-1", timeout=TIMEOUT_DEADLINE)
        check("D06 completed=false alone is NOT failure (it waits)",
              out == "timeout", f"outcome={out}")

        # ── D07 — a malformed body is tolerated a few times, then stops ───────
        fake.reset()
        fake.history_plan = [{"raw": b'{"pid-1": {"outputs"'}]   # truncated JSON
        out, cat = _poll("pid-1")
        check("D07 endless malformed replies stop at a bounded count",
              (out, cat) == ("fail", "bad_response"), f"{out}/{cat}")
        # The bound is the count, so count it: under a 30s deadline and a 0.01s
        # tick, "it stopped early" is exactly "it asked COMFYUI_MAX_BAD_HISTORY
        # times and no more", whatever the machine was doing at the time.
        check("D07 it stopped at the bound, not at the deadline",
              len(fake.of("history")) == hc.COMFYUI_MAX_BAD_HISTORY,
              f"polls={len(fake.of('history'))}")
        fake.reset()
        fake.history_plan = [                       # one blip is forgiven
            {"raw": b"not json at all"},
            {"json": {"pid-1": {"outputs": _image_outputs(),
                                "status": {"status_str": "success",
                                           "completed": True}}}},
        ]
        out, _ = _poll("pid-1")
        check("D07 a single malformed reply is tolerated (transient)",
              out == "ok", f"outcome={out}")
        fake.reset()
        fake.history_plan = [{"json": ["a", "list", "not", "a", "map"]}]
        out, cat = _poll("pid-1")
        check("D07 a wrong-type body is bounded too, never a fabricated success",
              (out, cat) == ("fail", "bad_response"), f"{out}/{cat}")

        # ── D08 — the deadline stays an UNKNOWN outcome, never a success ──────
        fake.reset()
        fake.history_plan = [{"json": {}}]
        out, _ = _poll("pid-1", timeout=TIMEOUT_DEADLINE)
        check("D08 an unresolved job times out (unknown, not failure/success)",
              out == "timeout", f"outcome={out}")

        # ── D09 — only the EXACT prompt entry counts ──────────────────────────
        fake.reset()
        fake.history_plan = [
            {"json": {"someone-elses-pid": {
                "outputs": _image_outputs("not-ours.png"),
                "status": {"status_str": "success", "completed": True}}}}]
        out, _ = _poll("pid-1", timeout=TIMEOUT_DEADLINE)
        check("D09 another prompt's success is never read as ours",
              out == "timeout", f"outcome={out}")

        # ── D10 — _find_first_image survives every wrong shape ────────────────
        shapes = [
            {}, {"outputs": None}, {"outputs": []},
            {"outputs": {"9": None}}, {"outputs": {"9": {"images": None}}},
            {"outputs": {"9": {"images": [None, 3, "x"]}}},
            {"outputs": {"9": {"images": [{"filename": ""}]}}},
            {"outputs": {"9": {"images": [{"filename": 7}]}}},
            {"outputs": {"9": {"text": ["no image here"]}}},
        ]
        bad = []
        for s in shapes:
            try:
                if hc._find_first_image(s) is not None:
                    bad.append(s)
            except Exception as e:  # noqa: BLE001
                bad.append(f"{s} raised {type(e).__name__}")
        check("D10 no wrong shape yields a fake image or raises", bad == [],
              str(bad)[:200])
        got = hc._find_first_image(
            {"outputs": {"9": {"images": [{"filename": "a.png"}]}}})
        check("D10 a bare filename row still works (subfolder/type defaulted)",
              got == ("a.png", "", "output"), str(got))

        # ── D20-D26 — I-15: static copy for the being, safe detail in the log ─
        #
        # Each case runs a WHOLE job through _process_request against the fake
        # (queue file in, result file out) and then asks three questions of the
        # same run: what did the being get, what did the house write down, and
        # what reached the cross-being warnings ledger.
        def _run_job(label: str, *, plan, prompt_reply=None, rid="rq-canary"):
            """One end-to-end job. Returns (result dict, log text, ledger snapshot)."""
            tap.records.clear()
            fake.reset()
            fake.history_plan = plan
            fake.prompt_reply = prompt_reply or {"json": {"prompt_id": "pid-1"}}
            beings_root = root / f"beings-{label}"
            qd = beings_root / "Ada" / "Images" / hc.QUEUE_DIR_NAME
            qd.mkdir(parents=True, exist_ok=True)
            (qd / f"{rid}.request.json").write_text(json.dumps({
                "schema_version": "1", "request_id": rid, "being": "Ada",
                "workflow": "flux_schnell", "prompt": CANARY_PROMPT,
                "title": "a quiet field",
            }), encoding="utf-8")
            saved_wf = hc._workflow_cache.get("flux_schnell")
            hc._workflow_cache["flux_schnell"] = {
                "3": {"inputs": {"seed": 0}}, "6": {"inputs": {"text": ""}}}
            try:
                _LOOP.run_until_complete(hc._process_request(
                    beings_root, "Ada", qd, qd / f"{rid}.request.json"))
            finally:
                if saved_wf is None:
                    hc._workflow_cache.pop("flux_schnell", None)
                else:
                    hc._workflow_cache["flux_schnell"] = saved_wf
            res_path = qd / f"{rid}.result.json"
            result = (json.loads(res_path.read_text(encoding="utf-8"))
                      if res_path.exists() else {})
            ledger = "\n".join(
                f"{r['name']} {r.get('last_message', '')}" for r in wl.snapshot())
            return result, tap.text(), ledger

        def _check_no_leak(tag: str, result: dict, log_text: str, ledger: str):
            body = json.dumps(result)
            leaked = [c for c in CANARIES
                      if c in body or c in log_text or c in ledger]
            check(f"{tag} no ComfyUI failure text reaches result, log or ledger",
                  leaked == [], f"leaked={leaked}")
            msg = result.get("error_message", "")
            check(f"{tag} the being's sentence is one of the static set",
                  msg in hc._ERROR_COPY.values(), repr(msg)[:120])
            bad = [needle for needle in
                   ("http://", "127.0.0.1", str(fake.port), "Traceback",
                    "Error:", "/history/", "/prompt")
                   if needle in msg]
            check(f"{tag} no URL, port, path or exception name in that sentence",
                  bad == [], f"found={bad}")

        # D20 — a failed render (the busy-card case the report opened on)
        res, logs, led = _run_job(
            "d20", plan=[{"json": {"pid-1": {
                "outputs": {}, "status": _error_status()}}}])
        check("D20 a failed render writes an error result",
              res.get("status") == "error", str(res)[:160])
        check("D20 the being is told the card is likely busy",
              res.get("error_message") == hc._ERROR_COPY["render_failed"])
        _check_no_leak("D20", res, logs, led)
        check("D20 the log names the category and the exception TYPE",
              "render_failed" in logs and "ComfyJobFailed" in logs,
              logs[-200:])
        check("D20 the log does not carry the being's own words",
              CANARY_PROMPT not in logs and "a quiet field" not in logs)

        # D21 — ComfyUI refuses the job at /prompt (a validation rejection there
        #       quotes the prompt straight back in node_errors)
        res, logs, led = _run_job("d21", plan=[{"json": {}}], prompt_reply={
            "status": 400, "json": {"error": {"message": CANARY_TRACE},
                                    "node_errors": {"6": {"text": CANARY_PROMPT}}}})
        check("D21 a refused job is named as refused, not as a raw 400",
              res.get("error_message") == hc._ERROR_COPY["refused"],
              repr(res.get("error_message"))[:120])
        _check_no_leak("D21", res, logs, led)

        # D21b — a 200 that carries no prompt_id is a refusal too, and its body
        #        (which echoes the prompt) must not travel
        res, logs, led = _run_job("d21b", plan=[{"json": {}}], prompt_reply={
            "json": {"error": "no free slots", "node_errors": {
                "6": {"text": CANARY_PROMPT}}}})
        check("D21b a /prompt reply with no prompt_id reads as refused",
              res.get("error_message") == hc._ERROR_COPY["refused"],
              repr(res.get("error_message"))[:120])
        _check_no_leak("D21b", res, logs, led)

        # D22 — ComfyUI is not there at all: the old message was
        #       "ConnectError: … 127.0.0.1:8188" verbatim in the being's context.
        #
        # The dead port is a socket we BIND and never listen on, rather than a
        # server we start and stop. A freed ephemeral port is not ours any more
        # — a second copy of this probe (or anything else on the box) can take
        # it in the gap and answer the connection we expect to be refused.
        # Bound-and-unlistened refuses every connection and cannot be taken.
        dead = socket.socket()
        dead.bind(("127.0.0.1", 0))
        dead_port = dead.getsockname()[1]
        hc.COMFYUI_BASE = f"http://127.0.0.1:{dead_port}"
        try:
            res, logs, led = _run_job("d22", plan=[{"json": {}}])
        finally:
            hc.COMFYUI_BASE = fake.base
            dead.close()
        check("D22 an unreachable ComfyUI is said plainly",
              res.get("error_message") == hc._ERROR_COPY["unreachable"],
              repr(res.get("error_message"))[:120])
        check("D22 the dead port is nowhere in the being's sentence",
              str(dead_port) not in res.get("error_message", ""))
        _check_no_leak("D22", res, logs, led)

        # D23 — an interruption and a no-image ending get their own sentences
        res, logs, led = _run_job(
            "d23", plan=[{"json": {"pid-1": {
                "outputs": {}, "status": _error_status(interrupted=True)}}}])
        check("D23 an interrupted render says it was stopped",
              res.get("error_message") == hc._ERROR_COPY["interrupted"])
        _check_no_leak("D23", res, logs, led)
        res, logs, led = _run_job(
            "d23b", plan=[{"json": {"pid-1": {
                "outputs": {"12": {"text": ["done"]}},
                "status": {"status_str": "success", "completed": True}}}}])
        check("D23b a finished render with no picture says exactly that",
              res.get("error_message") == hc._ERROR_COPY["no_image"])
        _check_no_leak("D23b", res, logs, led)

        # D24 — the warnings ledger counts the failure by CATEGORY only
        snap = {r["name"]: r for r in wl.snapshot()}
        row = snap.get("comfy_request_failed", {})
        check("D24 failed jobs are counted in the warnings ledger",
              row.get("count", 0) >= 5, str(row.get("count")))
        check("D24 the ledger message is a category + exception type only",
              "no_image" in str(row.get("last_message", "")),
              str(row.get("last_message"))[:120])
        check("D24 no canary ever reached the ledger",
              not any(c in json.dumps(snap) for c in CANARIES))

        # D25 — a malformed queue file is rejected without echoing its contents
        tap.records.clear()
        qd25 = root / "beings-d25" / "Ada" / "Images" / hc.QUEUE_DIR_NAME
        qd25.mkdir(parents=True, exist_ok=True)
        (qd25 / "rq25.request.json").write_text(json.dumps({
            "schema_version": CANARY_PROMPT, "request_id": "rq25",
            "being": "Ada", "workflow": "flux_schnell", "prompt": "hello",
        }), encoding="utf-8")
        _LOOP.run_until_complete(hc._process_request(
            root / "beings-d25", "Ada", qd25, qd25 / "rq25.request.json"))
        res25 = json.loads(
            (qd25 / "rq25.result.json").read_text(encoding="utf-8"))
        check("D25 an unreadable request gets the static 'could not be read'",
              res25.get("error_message") == hc._ERROR_COPY["request_invalid"],
              repr(res25.get("error_message"))[:120])
        check("D25 the rejection log names the field, never its value",
              "schema_version" in tap.text() and CANARY_PROMPT not in tap.text(),
              tap.text()[-200:])

        # D26 — every sentence in the table is plain and actionable
        offenders = []
        for cat, sentence in hc._ERROR_COPY.items():
            if (not sentence or not sentence[0].isupper()
                    or not sentence.rstrip().endswith(".")
                    or any(n in sentence for n in
                           ("http", "127.0.0.1", "8188", ":", "_", "Error"))):
                offenders.append(cat)
        check("D26 no sentence carries a URL, a port, a slug or a colon",
              offenders == [], str(offenders))
        check("D26 an unknown category falls back to a real sentence, not a slug",
              hc._being_copy("no-such-category") == hc._ERROR_COPY["house"])

        # ── D30-D34 — the optional post-job memory release ────────────────────
        #
        # No GPU and no real ComfyUI are involved: the fake records the POST.
        SUCCESS_PLAN = [{"json": {"pid-1": {
            "outputs": _image_outputs(),
            "status": {"status_str": "success", "completed": True}}}}]
        ERROR_PLAN = [{"json": {"pid-1": {
            "outputs": {}, "status": _error_status()}}}]
        saved_flag = getattr(config, "COMFYUI_FREE_AFTER_JOB", False)
        try:
            # D30 — ships ON since 2026-09-20 (measured after the GPU hold: a
            # being that made a picture and then looked at it waited 64 s
            # instead of 8 while ComfyUI held 17 GB). Switched OFF, nothing is
            # asked of ComfyUI.
            config.COMFYUI_FREE_AFTER_JOB = False
            res, _, _ = _run_job("d30", plan=SUCCESS_PLAN)
            check("D30 ships ON; switched off, a successful job asks for no release",
                  saved_flag is True
                  and fake.of("free") == [], str(fake.of("free")))
            check("D30 the picture itself still lands",
                  res.get("status") == "success", str(res)[:160])

            # D31 — ON: one release after a success, with ComfyUI's own body
            config.COMFYUI_FREE_AFTER_JOB = True
            res, _, _ = _run_job("d31", plan=SUCCESS_PLAN)
            frees = fake.of("free")
            check("D31 enabled: a finished job releases the card exactly once",
                  len(frees) == 1, f"calls={len(frees)}")
            check("D31 it asks for both unload_models and free_memory",
                  frees and frees[0]["body"] == {"unload_models": True,
                                                 "free_memory": True},
                  str(frees[:1]))
            check("D31 the picture still lands", res.get("status") == "success")

            # D32 — ON: a FAILED render releases too (the busy-card case is
            #       exactly when the next job needs the memory back)
            res, _, _ = _run_job("d32", plan=ERROR_PLAN)
            check("D32 a failed render releases the card too",
                  len(fake.of("free")) == 1, f"calls={len(fake.of('free'))}")
            check("D32 the being still gets the failure sentence",
                  res.get("error_message") == hc._ERROR_COPY["render_failed"])

            # D33 — an unknown TIMEOUT must NOT release: the render may still
            #       be running and /free is not a cancel
            saved_job_timeout = hc.COMFYUI_JOB_TIMEOUT
            hc.COMFYUI_JOB_TIMEOUT = TIMEOUT_DEADLINE
            try:
                res, _, _ = _run_job("d33", plan=[{"json": {}}])
            finally:
                hc.COMFYUI_JOB_TIMEOUT = saved_job_timeout
            check("D33 an unknown timeout releases nothing",
                  fake.of("free") == [], str(fake.of("free")))
            check("D33 the being is told it ran out of time",
                  res.get("error_message") == hc._ERROR_COPY["timed_out"],
                  repr(res.get("error_message"))[:120])

            # D34 — the release's own failure never changes the result
            fake.free_reply = {"status": 404, "json": {"error": "no such route"}}
            res, logs, _ = _run_job("d34", plan=SUCCESS_PLAN)
            check("D34 a 404 from the release leaves a success a success",
                  res.get("status") == "success" and res.get("image_filename"),
                  str(res)[:160])
            release_lines = [ln for ln in logs.splitlines()
                             if "memory release" in ln]
            check("D34 the failed release is logged by category, not by text",
                  len(release_lines) == 1 and "refused" in release_lines[0]
                  and "HTTPStatusError" in release_lines[0]
                  and "404" not in release_lines[0],
                  str(release_lines)[:220])
            fake.free_reply = {"status": 200}
            # A hundredfold margin, not a fourfold one: the client's budget has
            # to expire before the fake answers even on a badly loaded box, and
            # the fake's sleep can only ever get LONGER under load, never
            # shorter. The probe does not wait for it — the daemon thread is
            # abandoned the moment the client gives up.
            fake.free_delay = 5.0
            saved_free_timeout = hc.COMFYUI_FREE_TIMEOUT
            hc.COMFYUI_FREE_TIMEOUT = 0.05
            try:
                res, logs, _ = _run_job("d34b", plan=SUCCESS_PLAN)
            finally:
                hc.COMFYUI_FREE_TIMEOUT = saved_free_timeout
                fake.free_delay = 0.0
            check("D34b a timed-out release leaves a success a success",
                  res.get("status") == "success" and res.get("image_filename"),
                  str(res)[:160])
            check("D34b the timed-out release is logged, not raised",
                  "did not go through" in logs, logs[-200:])

            # D34c — a release that TRICKLES. Every byte re-arms the per-phase
            #        timer, so without a total ceiling this reply would hold
            #        the render lock for as long as it cared to (here: 6 s).
            #        It matters now that the release is the default.
            fake.free_trickle = (0.1, 60)
            saved_phase, saved_total = hc.COMFYUI_FREE_TIMEOUT, hc.COMFYUI_FREE_TOTAL
            hc.COMFYUI_FREE_TIMEOUT, hc.COMFYUI_FREE_TOTAL = 1.0, 0.5
            started_c = time.monotonic()
            try:
                res, logs, _ = _run_job("d34c", plan=SUCCESS_PLAN)
            finally:
                hc.COMFYUI_FREE_TIMEOUT, hc.COMFYUI_FREE_TOTAL = saved_phase, saved_total
                fake.free_trickle = None
            took_c = time.monotonic() - started_c
            check("D34c a trickling release is cut off by the TOTAL ceiling, "
                  "not waited out",
                  took_c < 4.0 and "did not go through" in logs,
                  f"took={took_c:.1f}s")
            check("D34c and the picture still lands",
                  res.get("status") == "success" and res.get("image_filename"),
                  str(res)[:160])

            # D35 — an UNREADABLE history is not an ending [defect 15]. Five
            #       malformed replies end this watcher's wait, but they say
            #       nothing about the render: it may still be holding the
            #       card, and /free would unload models out from under it.
            res, _, _ = _run_job(
                "d35", plan=[{"raw": b'{"pid-1": {"outputs"'}])
            check("D35 a broken history reply is not a confirmed ending",
                  res.get("error_message") == hc._ERROR_COPY["bad_response"],
                  repr(res.get("error_message"))[:120])
            check("D35 so nothing is unloaded under a possibly-running render",
                  fake.of("free") == [], str(fake.of("free")))
            check("D35 the confirmed set is exactly the endings ComfyUI reports",
                  hc.COMFYUI_CONFIRMED_TERMINAL
                  == {"render_failed", "interrupted", "no_image"},
                  str(sorted(hc.COMFYUI_CONFIRMED_TERMINAL)))
            # D35b — and an interruption, which ComfyUI DID report, still does
            res, _, _ = _run_job("d35b", plan=[{"json": {"pid-1": {
                "outputs": {}, "status": _error_status(interrupted=True)}}}])
            check("D35b a reported interruption still releases the card",
                  len(fake.of("free")) == 1, f"calls={len(fake.of('free'))}")

            # ── D36 — no request to ComfyUI may ride an ambient proxy ────────
            #
            # httpx reads HTTP_PROXY / ALL_PROXY from the environment by
            # default, so a proxy set on this host would receive the being's
            # prompt on its way to a service on our own loopback [defect 17].
            # Point every proxy variable at a socket that is bound and never
            # listened on (so a proxied request can only be REFUSED, never
            # answered or sent anywhere real), clear NO_PROXY so nothing
            # exempts us, and run a whole job: /prompt, /history, /view and
            # /free must all still land on the fake.
            proxy_sock = socket.socket()
            proxy_sock.bind(("127.0.0.1", 0))
            proxy_url = f"http://127.0.0.1:{proxy_sock.getsockname()[1]}"
            proxy_vars = ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy",
                          "HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy")
            saved_proxy_env = {k: os.environ.get(k) for k in proxy_vars}
            for k in proxy_vars:
                os.environ[k] = "" if k.lower() == "no_proxy" else proxy_url
            try:
                res, logs, _ = _run_job("d36", plan=SUCCESS_PLAN)
            finally:
                for k, v in saved_proxy_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v
                proxy_sock.close()
            check("D36 the picture is made with a proxy set in the environment",
                  res.get("status") == "success" and res.get("image_filename"),
                  str(res)[:160])
            check("D36 every call still reached ComfyUI itself, not the proxy",
                  len(fake.of("prompt")) == 1 and len(fake.of("view")) == 1
                  and len(fake.of("free")) == 1 and fake.of("history"),
                  f"prompt={len(fake.of('prompt'))} view={len(fake.of('view'))} "
                  f"free={len(fake.of('free'))} "
                  f"history={len(fake.of('history'))}")
            check("D36 every ComfyUI client opts out of the ambient proxy",
                  hc.NO_AMBIENT_PROXY is False
                  and open(REPO / "hearth_comfy.py", encoding="utf-8")
                  .read().count("trust_env=NO_AMBIENT_PROXY") == 4)
        finally:
            config.COMFYUI_FREE_AFTER_JOB = saved_flag

        # ── D40 — where ComfyUI is allowed to be ──────────────────────────────
        cfg_tap = LogTap()
        logging.getLogger("hearth.config").addHandler(cfg_tap)
        try:
            accepted = {
                None: config.COMFYUI_BASE_DEFAULT,
                "": config.COMFYUI_BASE_DEFAULT,
                "   ": config.COMFYUI_BASE_DEFAULT,
                "http://127.0.0.1:8188": "http://127.0.0.1:8188",
                "http://127.0.0.1:8188/": "http://127.0.0.1:8188",
                " http://localhost:8188 ": "http://localhost:8188",
                "http://192.168.1.40:8188": "http://192.168.1.40:8188",
                "http://10.0.0.7:9000": "http://10.0.0.7:9000",
                "http://172.16.3.9:8188": "http://172.16.3.9:8188",
                "http://127.0.0.1": "http://127.0.0.1",
            }
            wrong = {k: (config._resolve_comfyui_base(k), v)
                     for k, v in accepted.items()
                     if config._resolve_comfyui_base(k) != v}
            check("D40 loopback and private addresses are accepted and tidied",
                  wrong == {}, str(wrong)[:220])

            SECRET = "CANARYBASESECRET"
            refused = [
                "https://127.0.0.1:8188",                  # no https
                "http://example.com:8188",                 # a public name
                "http://8.8.8.8:8188",                     # a public address
                f"http://user:{SECRET}@127.0.0.1:8188",    # userinfo
                "http://127.0.0.1:8188/api",               # a path
                "http://127.0.0.1:8188?x=1",               # a query
                "http://127.0.0.1:8188#f",                 # a fragment
                "http://127.0.0.1:99999",                  # an impossible port
                "http://127.0.0.1:notaport",
                # Port zero parses, so the old truthiness test read it as NO
                # port and silently rebuilt the address on port 80 [defect 22].
                "http://127.0.0.1:0",
                "http://192.168.1.40:0",
                "http://[::1]:8188",                       # IPv6 is out of scope
                "ftp://127.0.0.1:8188",
                "127.0.0.1:8188",                          # no scheme
                "not a url at all",
            ]
            kept = [r for r in refused
                    if config._resolve_comfyui_base(r) != config.COMFYUI_BASE_DEFAULT]
            check("D40 anything else falls back to the built-in default",
                  kept == [], str(kept)[:220])
            warns = [r for r in cfg_tap.records if r.levelno >= logging.WARNING]
            check("D40 each refusal says so exactly once",
                  len(warns) == len(refused), f"{len(warns)} for {len(refused)}")
            check("D40 the refused value is never echoed into the log",
                  SECRET not in cfg_tap.text() and "example.com" not in cfg_tap.text(),
                  cfg_tap.text()[-200:])
            check("D40 the watcher reads its address from config",
                  saved["COMFYUI_BASE"] == config.COMFYUI_BASE,
                  f"{saved['COMFYUI_BASE']} vs {config.COMFYUI_BASE}")
            # A unit probe elsewhere injects a stub `config` module to keep the
            # house's real settings out of its run. The watcher must still
            # import and still point at the same default — load a second copy
            # of it against such a stub and check, so the two defaults cannot
            # quietly drift apart.
            stub = types.ModuleType("config")
            real_cfg = sys.modules.get("config")
            sys.modules["config"] = stub
            try:
                spec = importlib.util.spec_from_file_location(
                    "hearth_comfy_stubcfg", REPO / "hearth_comfy.py")
                stubbed = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(stubbed)
            finally:
                if real_cfg is not None:
                    sys.modules["config"] = real_cfg
                sys.modules.pop("hearth_comfy_stubcfg", None)
            check("D40 a stubbed config still leaves the watcher importable "
                  "and pointed at the same default",
                  stubbed.COMFYUI_BASE == config.COMFYUI_BASE_DEFAULT,
                  stubbed.COMFYUI_BASE)
        finally:
            logging.getLogger("hearth.config").removeHandler(cfg_tap)

        # ── E01-E04 — the second way a being is told "still working" ─────────
        #
        # The tool waits ~165s for <request_id>.result.json and then says the
        # image is on its way. Two paths used to return in silence, so that
        # sentence was a lie the being could not check: an unreadable request
        # was DELETED without a result, and a failed claim left the request to
        # be re-tried every tick with no answer until REQUEST_TTL.
        def _queue(tag: str) -> tuple[Path, Path]:
            beings_root = root / f"beings-{tag}"
            qd = beings_root / "Ada" / "Images" / hc.QUEUE_DIR_NAME
            qd.mkdir(parents=True, exist_ok=True)
            return beings_root, qd

        # E01 — a corrupt request file: answered, then removed
        tap.records.clear()
        br, qd = _queue("e01")
        rq = qd / "rq-e01.request.json"
        rq.write_text('{"prompt": "' + CANARY_PROMPT + '", broken',
                      encoding="utf-8")
        _LOOP.run_until_complete(hc._process_request(br, "Ada", qd, rq))
        res_path = qd / "rq-e01.result.json"
        check("E01 an unreadable request gets an answer, not silence",
              res_path.exists(), "the tool would have said 'still working'")
        body = json.loads(res_path.read_text(encoding="utf-8")) if res_path.exists() else {}
        check("E01 the answer is the static 'could not be read' sentence",
              body.get("status") == "error"
              and body.get("error_message") == hc._ERROR_COPY["request_invalid"],
              str(body)[:160])
        check("E01 the corrupt file's own contents do not travel",
              CANARY_PROMPT not in json.dumps(body))
        check("E01 the corrupt request is still removed", not rq.exists())

        # E02 — a request that cannot even be opened (a directory in its place)
        tap.records.clear()
        br, qd = _queue("e02")
        (qd / "rq-e02.request.json").mkdir()
        _LOOP.run_until_complete(hc._process_request(
            br, "Ada", qd, qd / "rq-e02.request.json"))
        res2 = qd / "rq-e02.result.json"
        check("E02 an unopenable request is answered too",
              res2.exists() and json.loads(res2.read_text(encoding="utf-8"))
              .get("error_message") == hc._ERROR_COPY["request_invalid"])

        # E03 — the claim write fails: answered as a house problem, and NOT
        #       left to be re-tried every tick with the being still waiting
        tap.records.clear()
        br, qd = _queue("e03")
        rq3 = qd / "rq-e03.request.json"
        rq3.write_text(json.dumps({
            "schema_version": "1", "request_id": "rq-e03", "being": "Ada",
            "workflow": "flux_schnell", "prompt": "a cat", "title": "t",
        }), encoding="utf-8")
        real_write_json = hc._atomic_write_json

        def _fail_claim(path, obj):
            if str(path).endswith(".processing.json"):
                raise OSError(28, "No space left on device")
            return real_write_json(path, obj)

        hc._atomic_write_json = _fail_claim
        try:
            _LOOP.run_until_complete(hc._process_request(br, "Ada", qd, rq3))
        finally:
            hc._atomic_write_json = real_write_json
        res3 = qd / "rq-e03.result.json"
        check("E03 a failed claim answers instead of waiting out the TTL",
              res3.exists(), "no result => the tool says 'still working'")
        body3 = json.loads(res3.read_text(encoding="utf-8")) if res3.exists() else {}
        check("E03 the being is told this side went wrong",
              body3.get("error_message") == hc._ERROR_COPY["house"],
              str(body3)[:160])
        check("E03 the answered request stops being re-tried every tick",
              not rq3.exists())

        # E04 — no usable id: nothing can be written where the tool would look,
        #       so it is a category-only warning plus a ledger note
        tap.records.clear()
        br, qd = _queue("e04")
        odd = qd / ".request.json"          # stem is empty
        odd.write_text("{}", encoding="utf-8")
        before = {r["name"]: r["count"] for r in wl.snapshot()}
        _LOOP.run_until_complete(hc._process_request(br, "Ada", qd, odd))
        after = {r["name"]: r["count"] for r in wl.snapshot()}
        check("E04 an id with no usable stem writes no stray result file",
              list(qd.glob("*result*")) == [], str(list(qd.glob('*'))))
        check("E04 it says so in one warning, by category",
              "no usable id" in tap.text(), tap.text()[-160:])
        check("E04 and it is counted in the warnings ledger",
              after.get("comfy_request_unanswerable", 0)
              > before.get("comfy_request_unanswerable", 0), str(after))

        # ── E05 — a request WITHDRAWN between the read and the claim ─────────
        #
        # At its 165s give-up the tool unlinks an unclaimed request and, still
        # seeing no claim, tells the being "nothing will come of it". The
        # watcher may already have READ that request. If it goes on to render,
        # the being was lied to. The watcher's own unlink is the atomic
        # decision: whoever gets it owns the job. Here the fake stands in for
        # the tool by removing the request in the instant the claim is being
        # published — the widest possible version of the window.
        tap.records.clear()
        fake.reset()
        fake.history_plan = [{"json": {"pid-1": {
            "outputs": _image_outputs(),
            "status": {"status_str": "success", "completed": True}}}}]
        br, qd = _queue("e05")
        images05 = br / "Ada" / "Images"
        rq5 = qd / "rq-e05.request.json"
        rq5.write_text(json.dumps({
            "schema_version": "1", "request_id": "rq-e05", "being": "Ada",
            "workflow": "flux_schnell", "prompt": "a cat", "title": "t",
        }), encoding="utf-8")
        real_write_json2 = hc._atomic_write_json

        def _withdraw_during_claim(path, obj):
            out = real_write_json2(path, obj)
            if str(path).endswith(".processing.json"):
                rq5.unlink(missing_ok=True)      # the tool withdraws it here
            return out

        saved_wf5 = hc._workflow_cache.get("flux_schnell")
        hc._workflow_cache["flux_schnell"] = {
            "3": {"inputs": {"seed": 0}}, "6": {"inputs": {"text": ""}}}
        hc._atomic_write_json = _withdraw_during_claim
        try:
            _LOOP.run_until_complete(hc._process_request(br, "Ada", qd, rq5))
        finally:
            hc._atomic_write_json = real_write_json2
            if saved_wf5 is None:
                hc._workflow_cache.pop("flux_schnell", None)
            else:
                hc._workflow_cache["flux_schnell"] = saved_wf5
        check("E05 a withdrawn request is never sent to ComfyUI",
              fake.of("prompt") == [], f"prompt calls={len(fake.of('prompt'))}")
        check("E05 no picture is written behind the being's back",
              not images05.is_dir() or list(images05.glob("*.png")) == [],
              str(list(images05.glob('*')) if images05.is_dir() else []))
        check("E05 no result file contradicts the answer already given",
              list(qd.glob("*.result.json")) == [], str(list(qd.glob('*'))))
        check("E05 the claim is taken back down (no stray .processing.json)",
              list(qd.glob("*.processing.json")) == [], str(list(qd.glob('*'))))
        check("E05 it is logged by category, without the being's words",
              "withdrawn" in tap.text() and "a cat" not in tap.text(),
              tap.text()[-160:])

    finally:
        hc.logger.removeHandler(tap)
        for k, v in saved.items():
            setattr(hc, k, v)
        if prev_warnings_dir is None:
            os.environ.pop("HEARTH_WARNINGS_DIR", None)
        else:
            os.environ["HEARTH_WARNINGS_DIR"] = prev_warnings_dir
        fake.stop()
        _LOOP.close()
        shutil.rmtree(root, ignore_errors=True)

    print()
    if _fails:
        print(f"FAIL — {_fails} comfy-watcher outcome check(s) failed")
        return 1
    print("PASS — all comfy-watcher outcome checks green")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
