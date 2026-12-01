#!/usr/bin/env python3
"""Hermetic units for the embedding door (scripts/embed_router.py).

FAKE upstreams on 127.0.0.1 stand in for the Z13's llama-server (primary, with
/tokenize and /detokenize — the fake tokenizer is one token per character, so
cuts are exact and checkable) and the desktop's processor-only Ollama copy
(fallback); the door itself runs in-process on an ephemeral loopback port.

  E01 listen and upstream guards — the façade bridge rule decides the listen
      address; upstreams are plain http on loopback/private IPv4 only
  E02 inputs and fitting — 1-64 strings; an input over SAFE_BYTES is counted
      by the Z13's tokenizer and cut to exactly TOKEN_LIMIT tokens; dense
      Unicode (emoji) is counted, never assumed short; a malformed cut refused
  E03 answer check — count, width, finite, non-zero, row i at index i
  E04 the Z13 answers — side z13; Authorization never forwarded; long input
      cut on the wire
  E05 Z13 fails (500) — fallback with its own model; circuit open; after the
      window ONE concurrent request retries the Z13, the rest fall back; an
      older attempt's late answer never changes the circuit
  E06 Z13 answers badly (wrong width), slowly (timeout), with a trickled body
      or with headers that never finish — cut at the Z13's own budget, the
      fallback answers; nothing outlasts the whole-request deadline (502)
  E07 Z13 refuses the request (400) — caller gets 400, no fallback; a 429 is
      NOT a refusal — it falls back
  E08 neither answers — 502, a fixed sentence
  E09 bad requests — fixed sentences, never an echo of the request
  E10 the door's log — side, count, ms; never input text, a header value or
      exception text (handle_error included)
  E11 health — last attempt status, each side's state, reason and result age
  E12 no proxy, no redirect — an ambient http_proxy gets zero hits; a 307 from
      the Z13 is never followed

HERMETIC: loopback only, ephemeral ports, no Letta, no Ollama, no Z13.

Run:  .venv/bin/python probes/probe_embed_router_units.py
"""
from __future__ import annotations

import io
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))

import embed_router as er  # noqa: E402

_fails = 0
SECRET = "sk-unit-sentinel-never-forwarded"
CANARY = "canary-text-the-log-must-never-show"


def check(label: str, cond: bool, detail: str = "") -> None:
    global _fails
    if not cond:
        _fails += 1
    print(f"  {'PASS' if cond else 'FAIL'}  {label}" + (f"  — {detail}" if detail and not cond else ""))


def vec(seed: float, dim: int = er.EXPECTED_DIM) -> list[float]:
    return [seed] + [0.0] * (dim - 1)


class Upstream:
    """A fake embedder. mode: ok | 500 | 400 | 429 | narrow | slow | trickle |
    slowheaders | redirect. /tokenize gives one token per character; /detokenize joins them."""

    def __init__(self, redirect_to: str = ""):
        self.mode = "ok"
        self.seen: list[dict] = []
        self.tokenized = 0
        self.redirect_to = redirect_to
        self.gate: threading.Event | None = None
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, out: bytes, headers=()):
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                for k, v in headers:
                    self.send_header(k, v)
                self.end_headers()
                try:
                    self.wfile.write(out)
                except OSError:
                    pass

            def do_GET(self):
                outer.seen.append({"path": self.path, "headers": dict(self.headers), "body": None})
                self._send(200, b"{}")

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if self.path == "/tokenize":
                    outer.tokenized += 1
                    self._send(200, json.dumps({"tokens": [ord(c) for c in body["content"]]}).encode())
                    return
                if self.path == "/detokenize":
                    self._send(200, json.dumps({"content": "".join(chr(t) for t in body["tokens"])}).encode())
                    return
                outer.seen.append({"path": self.path, "headers": dict(self.headers), "body": body})
                if outer.gate is not None:
                    outer.gate.wait(5)
                if outer.mode == "redirect":
                    self._send(307, b"{}", [("Location", outer.redirect_to)])
                    return
                if outer.mode == "slow":
                    time.sleep(1.0)
                if outer.mode == "slowheaders":     # headers that never finish
                    try:
                        self.wfile.write(b"HTTP/1.1 200 OK\r\n")
                        for _ in range(40):
                            self.wfile.write(b"X-Slow: a\r\n")
                            self.wfile.flush()
                            time.sleep(0.1)
                    except OSError:
                        pass
                    self.close_connection = True
                    return
                if outer.mode in ("500", "400", "429"):
                    self._send(int(outer.mode), b'{"error":"upstream says no"}')
                    return
                dim = 8 if outer.mode == "narrow" else er.EXPECTED_DIM
                data = [{"object": "embedding", "index": i, "embedding": vec(1.0 + i, dim)}
                        for i in range(len(body["input"]))]
                out = json.dumps({"object": "list", "data": data, "model": body["model"]}).encode()
                if outer.mode == "trickle":
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(out)))
                    self.end_headers()
                    try:
                        for i in range(0, len(out), max(1, len(out) // 30)):
                            self.wfile.write(out[i:i + max(1, len(out) // 30)])
                            self.wfile.flush()
                            time.sleep(0.1)
                    except OSError:
                        pass
                    return
                self._send(200, out)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def embeds(self) -> list[dict]:
        return [s for s in self.seen if s["path"] == "/v1/embeddings"]

    def stop(self):
        self.srv.shutdown()
        self.srv.server_close()


def call(door: str, body, *, raw: bytes | None = None, auth: bool = True,
         path: str = "/v1/embeddings") -> tuple[int, dict]:
    data = raw if raw is not None else json.dumps(body).encode()
    headers = {"Content-Type": "application/json"}
    if auth:
        headers["Authorization"] = f"Bearer {SECRET}"
    req = urllib.request.Request(door + path, data=data, headers=headers)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=30) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def reset_circuit():
    er._primary_down_until = 0.0
    er._probe_in_flight = False
    er._generation += 1


def run_pure(z13: Upstream) -> None:
    print("E01 — listen and upstream guards")
    check("E01a loopback accepted by the bridge rule", er.check_listen("127.0.0.1") == "127.0.0.1")
    refused = 0
    for bad in ("0.0.0.0", "8.8.8.8", "::1", "localhost"):
        try:
            er.check_listen(bad)
        except SystemExit:
            refused += 1
    check("E01b 0.0.0.0, public, IPv6 and names refused", refused == 4)
    with mock.patch.object(er, "bridge_bind_refusal", lambda a: "not a docker bridge"):
        try:
            er.check_listen("172.20.0.5")
            ok = False
        except SystemExit:
            ok = True
    check("E01c a private address the bridge rule refuses is refused (no blanket 172.16/12)", ok)
    good = [er.check_upstream(u) for u in ("http://192.168.78.1:8730", "http://127.0.0.1:11434/")]
    check("E01d private and loopback http upstreams accepted",
          good == ["http://192.168.78.1:8730", "http://127.0.0.1:11434"])
    bad = 0
    for u in ("https://192.168.78.1:8730", "http://8.8.8.8:80", "http://example.com",
              "http://127.0.0.1:11434/v1"):
        try:
            er.check_upstream(u)
        except SystemExit:
            bad += 1
    check("E01e https, public, named or pathed upstreams refused", bad == 4)

    print("E02 — inputs and fitting")
    check("E02a a string becomes one input", er.clean_inputs({"input": "hi"}) == ["hi"])
    bad = 0
    for body in ({}, {"input": []}, {"input": ["a"] * (er.MAX_INPUTS + 1)},
                 {"input": [1, 2]}, {"input": 7}):
        try:
            er.clean_inputs(body)
        except er.BadRequest:
            bad += 1
    check("E02b empty, too many, non-string: refused", bad == 5)
    far = time.monotonic() + 30
    with mock.patch.object(er, "PRIMARY_BASE", z13.base):
        n0 = z13.tokenized
        short = "a" * er.SAFE_BYTES
        check("E02c within SAFE_BYTES: untouched, tokenizer not asked",
              er.fit(short, far) is short and z13.tokenized == n0)
        long = "b" * (er.TOKEN_LIMIT + 700)
        cut = er.fit(long, far)
        check("E02d past TOKEN_LIMIT tokens: cut to exactly TOKEN_LIMIT tokens",
              len(cut) == er.TOKEN_LIMIT and long.startswith(cut) and z13.tokenized == n0 + 1)
        emoji = "\U0001F642" * 2500             # 10,000 bytes, 2,500 characters
        check("E02e dense Unicode is counted by the tokenizer, not assumed short",
              er.fit(emoji, far) == emoji and z13.tokenized == n0 + 2)
        with mock.patch.object(er, "post", lambda *a, **k: {"tokens": [1] * (er.TOKEN_LIMIT + 1),
                                                            "content": "not a prefix"}):
            try:
                er.fit(long, far)
                ok = False
            except er.Refused:
                ok = True
        check("E02f a cut that is not a prefix of the text is refused", ok)

    print("E03 — answer check")
    good = {"data": [{"index": 0, "embedding": vec(1.0)}, {"index": 1, "embedding": vec(2.0)}]}
    check("E03a a good answer passes", er.validate(good, 2) is good)
    inf = vec(1.0)
    inf[5] = float("inf")
    huge = vec(1e308)
    boolean = vec(1.0)
    boolean[3] = True
    cases = {
        "count": ({"data": good["data"][:1]}, 2),
        "width": ({"data": [{"index": 0, "embedding": [1.0] * 8}]}, 1),
        "zero": ({"data": [{"index": 0, "embedding": [0.0] * er.EXPECTED_DIM}]}, 1),
        "permuted": ({"data": [{"index": 1, "embedding": vec(1.0)},
                               {"index": 0, "embedding": vec(2.0)}]}, 2),
        "infinity": ({"data": [{"index": 0, "embedding": inf}]}, 1),
        "overflow": ({"data": [{"index": 0, "embedding": huge}]}, 1),
        "boolean": ({"data": [{"index": 0, "embedding": boolean}]}, 1),
        "shape": ("not a dict", 1),
    }
    refused = []
    for k, (ans, n) in cases.items():
        try:
            er.validate(ans, n)
        except er.Refused:
            refused.append(k)
    check("E03b count / width / zero / permuted / infinity / overflow / boolean / shape refused",
          refused == list(cases), f"refused={refused}")


def run_door(door: str, z13: Upstream, desk: Upstream, elsewhere: Upstream,
             log: io.StringIO) -> None:
    print("E04 — the Z13 answers")
    reset_circuit()
    code, ans = call(door, {"model": "qwen3-embedding-8b", "input": [CANARY, "two"]})
    check("E04a 200 with two vectors", code == 200 and len(ans.get("data", [])) == 2)
    check("E04b answered by the Z13, fallback untouched", len(z13.embeds()) == 1 and not desk.embeds())
    hdrs = {k.lower(): v for k, v in z13.embeds()[0]["headers"].items()}
    check("E04c no Authorization forwarded, and the key appears nowhere upstream",
          "authorization" not in hdrs and SECRET not in json.dumps(z13.seen))
    check("E04d the caller's model name passed to the Z13",
          z13.embeds()[0]["body"]["model"] == "qwen3-embedding-8b")
    long = "w" * (er.TOKEN_LIMIT + 900)
    call(door, {"model": "m", "input": long})
    check("E04e a long save reaches the Z13 cut to exactly TOKEN_LIMIT tokens",
          z13.embeds()[-1]["body"]["input"] == ["w" * er.TOKEN_LIMIT])

    print("E05 — Z13 fails, fallback answers, circuit opens and recovers")
    z13.seen.clear()
    z13.mode = "500"
    code, ans = call(door, {"model": "m", "input": "a"})
    check("E05a 200 from the fallback", code == 200 and len(desk.embeds()) == 1)
    check("E05b fallback asked with its own model name",
          desk.embeds()[0]["body"]["model"] == er.FALLBACK_MODEL)
    hdrs = {k.lower() for k in desk.embeds()[0]["headers"]}
    check("E05c no Authorization to the fallback either", "authorization" not in hdrs)
    call(door, {"model": "m", "input": "b"})
    check("E05d the next request skips the Z13 (circuit open)",
          len(z13.embeds()) == 1 and len(desk.embeds()) == 2)
    z13.mode = "ok"
    z13.seen.clear()
    n_desk = len(desk.embeds())
    er._primary_down_until = time.monotonic() - 1      # the retry window has passed
    z13.gate = threading.Event()
    results: list = []
    threads = [threading.Thread(target=lambda: results.append(call(door, {"model": "m", "input": "c"})))
               for _ in range(3)]
    for t in threads:
        t.start()
    time.sleep(0.5)
    z13.gate.set()
    for t in threads:
        t.join(10)
    z13.gate = None
    check("E05e after the window, ONE concurrent request retries the Z13; the rest fall back",
          len(z13.embeds()) == 1 and len(desk.embeds()) == n_desk + 2
          and all(c == 200 for c, _ in results), f"z13={len(z13.embeds())} desk+={len(desk.embeds()) - n_desk}")
    call(door, {"model": "m", "input": "d"})
    check("E05f its success closes the circuit", len(z13.embeds()) == 2 and er._primary_down_until == 0.0)
    reset_circuit()
    a_ok, g_a, _ = er._admit_primary()
    b_ok, g_b, _ = er._admit_primary()
    er._primary_result(False, g_b, False)              # b fails: circuit opens
    er._primary_result(True, g_a, False)               # a's late success is stale
    check("E05g an older request's late success does not close a newly opened circuit",
          a_ok and b_ok and er._primary_down_until != 0.0)
    er._primary_down_until = time.monotonic() - 1
    p_ok, g_p, probing = er._admit_primary()
    n_ok, _g, _p = er._admit_primary()
    er._primary_result(True, g_a, False)               # still stale
    check("E05h while the one recovery try is out, nobody else reaches the Z13, "
          "and stale successes change nothing",
          p_ok and probing and not n_ok and er._probe_in_flight and er._primary_down_until != 0.0)
    er._primary_result(True, g_p, True)
    er._primary_result(False, g_b, False)              # a late failure from long ago
    check("E05i the recovery's success closes the circuit; a stale failure cannot reopen it",
          er._primary_down_until == 0.0 and not er._probe_in_flight)
    reset_circuit()

    print("E06 — bad, slow or trickling Z13 answers")
    z13.mode = "narrow"
    reset_circuit()
    n = len(desk.embeds())
    code, _ = call(door, {"model": "m", "input": "e"})
    check("E06a a 4096-wide check failure goes to the fallback",
          code == 200 and len(desk.embeds()) == n + 1)
    z13.mode = "slow"
    reset_circuit()
    with mock.patch.object(er, "PRIMARY_TIMEOUT_S", 0.2):
        code, _ = call(door, {"model": "m", "input": "f"})
    check("E06b a timeout goes to the fallback", code == 200 and len(desk.embeds()) == n + 2)
    for mode, label in (("trickle", "E06c a trickling body"),
                        ("slowheaders", "E06d headers that never finish")):
        z13.mode = mode
        reset_circuit()
        n = len(desk.embeds())
        t0 = time.monotonic()
        with mock.patch.object(er, "PRIMARY_BUDGET_S", 1.0):
            code, _ = call(door, {"model": "m", "input": "g"})
        took = time.monotonic() - t0
        check(f"{label} from the Z13 is cut at its own budget; the fallback answers",
              code == 200 and len(desk.embeds()) == n + 1 and took < 2.5,
              f"code={code} took={took:.1f}s")
    desk.mode = "slowheaders"
    reset_circuit()
    t0 = time.monotonic()
    with mock.patch.object(er, "TOTAL_DEADLINE_S", 1.0), \
            mock.patch.object(er, "PRIMARY_BUDGET_S", 0.5):
        code, _ = call(door, {"model": "m", "input": "g2"})
    took = time.monotonic() - t0
    check("E06e nothing outlasts the whole-request deadline: 502 on time",
          code == 502 and took < 2.5, f"code={code} took={took:.1f}s")
    z13.mode = desk.mode = "ok"
    reset_circuit()

    print("E07 — Z13 refuses the request itself")
    z13.mode = "400"
    n = len(desk.embeds())
    code, ans = call(door, {"model": "m", "input": "h"})
    check("E07a the caller gets 400 with a fixed sentence",
          code == 400 and ans == {"error": "the embedder refused the request (http 400)"})
    check("E07b the fallback is not asked and the circuit stays closed",
          len(desk.embeds()) == n and er._primary_down_until == 0.0)
    z13.mode = "429"
    code, _ = call(door, {"model": "m", "input": "i"})
    check("E07c a 429 is not a refusal: the fallback answers",
          code == 200 and len(desk.embeds()) == n + 1)
    z13.mode = "ok"
    reset_circuit()

    print("E08 — neither answers")
    z13.mode = "500"
    desk.mode = "500"
    code, ans = call(door, {"model": "m", "input": "j"})
    check("E08a 502, fixed sentence", code == 502 and ans == {"error": "no embedder answered"})
    check("E08b a failing fallback is never reported as a refused request",
          "refused by the embedder (http 500)" not in log.getvalue())
    z13.mode = desk.mode = "ok"
    reset_circuit()

    print("E09 — bad requests")
    sentences = {
        "non-json": (b"{not json " + CANARY.encode(), "body must be JSON"),
        "not-object": (b'["' + CANARY.encode() + b'"]', "body must be a JSON object"),
        "bad-input": (json.dumps({"input": [CANARY, 3]}).encode(), "every input must be a string"),
        "empty": (b"", "body missing or too large"),
    }
    got = {k: call(door, None, raw=raw) for k, (raw, _w) in sentences.items()}
    check("E09a each refused 400 with its fixed sentence",
          all(got[k] == (400, {"error": want}) for k, (_r, want) in sentences.items()),
          f"got={got}")
    check("E09b no reply echoes the request", CANARY not in json.dumps(got))
    code, _ = call(door, {"input": "x"}, path="/v1/other")
    check("E09c an unknown path is 404", code == 404)

    print("E12 — no proxy, no redirect")
    with mock.patch.dict(os.environ, {"http_proxy": elsewhere.base, "HTTP_PROXY": elsewhere.base,
                                      "no_proxy": "", "NO_PROXY": ""}):
        code, _ = call(door, {"model": "m", "input": "k"})
    check("E12a an ambient http_proxy is ignored (zero hits there)",
          code == 200 and not elsewhere.seen)
    z13.mode = "redirect"
    n = len(desk.embeds())
    code, _ = call(door, {"model": "m", "input": "l"})
    check("E12b a 307 from the Z13 is never followed; the fallback answers",
          code == 200 and not elsewhere.seen and len(desk.embeds()) == n + 1)
    z13.mode = "ok"
    reset_circuit()

    print("E10 — the log")
    try:
        raise ConnectionResetError(CANARY)
    except ConnectionResetError:
        er.DoorServer.handle_error(None, None, ("127.0.0.1", 1))
    text = log.getvalue()
    check("E10a the log names sides and counts", "z13 2 input(s)" in text and "desktop 1 input(s)" in text,
          text[-400:])
    check("E10b never input text, exception text or the key",
          CANARY not in text and SECRET not in text)
    check("E10c a fallback switch says why in a fixed form",
          "z13 not used (http 500)" in text and "z13 not used (wrong vector width)" in text)
    check("E10d handle_error logs the exception's class only",
          "request ended early (ConnectionResetError)" in text)

    print("E11 — health")

    def health():
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
                door + "/health", timeout=5) as r:
            return json.loads(r.read())

    h = health()
    check("E11a health names each side's last state and last-result age",
          h.get("status") == "ok"
          and set(h) == {"status", "primary", "fallback", "reason", "last_result_age_s"}
          and h["fallback"] == "up" and h["reason"] is None
          and h["last_result_age_s"] >= 0, f"h={h}")


def run_health_without_sockets() -> None:
    """Exercise embed() and the actual GET handler with canned upstream replies."""
    print("E11 — health transitions (no sockets)", flush=True)
    door = object.__new__(er.Door)
    door.path = "/health"
    replies = []
    door._reply = lambda code, body: replies.append((code, body))

    def health():
        door.do_GET()
        assert replies[-1][0] == 200
        return replies[-1][1]

    answer = {"data": [{"index": 0, "embedding": vec(1.0)}]}
    with mock.patch.multiple(er, _last={"primary": "unknown", "fallback": "unknown",
                                      "status": "degraded", "reason": "no embedding attempted"},
                             _last_result_at=None, _primary_down_until=0.0,
                             _probe_in_flight=False, _generation=0), \
            mock.patch.object(er, "print", create=True):
        h = health()
        check("E11b before any attempt, readiness is degraded and age is unknown",
              h["status"] == "degraded" and h["last_result_age_s"] is None
              and h["reason"] == "no embedding attempted")
        with mock.patch.object(er, "post", side_effect=[er.UpstreamStatus(500), answer]):
            _, side = er.embed(["health check"], "m")
        h = health()
        check("E11c fallback success reports ok/up", side == "desktop"
              and h["status"] == "ok" and h["fallback"] == "up")
        with mock.patch.object(er, "post", side_effect=er.UpstreamStatus(500)):
            try:
                er.embed(["health check"], "m")
                raised = False
            except er.UpstreamStatus:
                raised = True
        h = health()
        check("E11d fallback success followed by failure reports degraded/down",
              raised and h["status"] == "degraded" and h["fallback"] == "down"
              and h["reason"] == "UpstreamStatus" and h["last_result_age_s"] >= 0)
        with mock.patch.object(er, "_last_result_at", time.monotonic() - 30):
            h = health()
        check("E11e last-result age exposes an old result", h["last_result_age_s"] >= 30)
        reset_circuit()
        with mock.patch.object(er, "post", return_value=answer):
            _, side = er.embed(["health check"], "m")
        h = health()
        check("E11f primary recovery clears the failed last-result reason",
              side == "z13" and h["status"] == "ok" and h["reason"] is None
              and h["primary"] == "up")
        with mock.patch.object(er, "post", side_effect=er.UpstreamStatus(400)):
            try:
                er.embed(["health check"], "m")
            except er.UpstreamStatus:
                pass
        h = health()
        check("E11g a request the Z13 refused leaves the door ok (the embedder answered) and names the refusal",
              h["status"] == "ok" and h["reason"] == "last request refused (http 400)")
    print("E11 socket-free health checks complete", flush=True)


def main() -> int:
    run_health_without_sockets()
    elsewhere = Upstream()
    z13, desk = Upstream(redirect_to=elsewhere.base + "/v1/embeddings"), Upstream()
    run_pure(z13)
    log = io.StringIO()

    def door_print(*args, **_kw):   # the door's module-level print, captured
        log.write(" ".join(str(a) for a in args) + "\n")

    with mock.patch.object(er, "PRIMARY_BASE", z13.base), \
            mock.patch.object(er, "FALLBACK_BASE", desk.base), \
            mock.patch.object(er, "print", door_print, create=True):
        door_srv = er.DoorServer(("127.0.0.1", 0), er.Door)
        threading.Thread(target=door_srv.serve_forever, daemon=True).start()
        door = f"http://127.0.0.1:{door_srv.server_address[1]}"
        try:
            run_door(door, z13, desk, elsewhere, log)
        finally:
            door_srv.shutdown()
            door_srv.server_close()
            for u in (z13, desk, elsewhere):
                u.stop()
    print()
    if _fails:
        print(f"FAIL — {_fails} embedding-door check(s) failed")
        return 1
    print("PASS — all embedding-door checks green")
    return 0


if __name__ == "__main__":
    sys.exit(main())
