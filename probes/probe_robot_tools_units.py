#!/usr/bin/env python3
"""Hermetic units for the desk-robot tool packets [ROBOT-01].

Five packets, one tool each (scripts/register_robot_tools.py): robot_move,
robot_light, robot_face, robot_pictures, robot_status. The first three POST
{being, <field>} to the Robot Line with a Bearer token read from
ROBOT_LINE_TOKEN at call time, and hand the Robot Line's one kind sentence
("said") back to the being as plain text. Pictures and status never forward
`said`: they map the host's fixed `outcome` / `state` + `screen` vocabularies
to static sentences of the tool's own.

The tools are rendered with the REAL render_source (the per-being name baked
in) and exec'd, then pointed at an in-process FAKE Robot Line through the
test-only HEARTH_ROBOT_LINE_TEST_URL door. The bundle manager runs against a
fake Letta client with a tmp BEINGS_ROOT.

  R01 shape — one tool per packet; def renamed per being; the being name is
      baked into the source (never an argument); unsafe names refused; one def
      per source (Letta walks every def); stdlib-only imports; the three bodies
      share byte-identical call logic; timeout inside Letta's 180s kill;
      docstrings short, plain, listing every allowed value
  R02 no secret in tool source — a token present at render time never lands
      in the source; the tool reads it from os.environ at call time
  R03 ok path per tool — exact method / path / Bearer / JSON body
      {being, field}; the reply is the Robot Line's `said`, verbatim
  R04 kind paths — not_assigned / offline / not_allowed / busy / off /
      rate_limited, as 200-ok:false AND as HTTP errors with a JSON body, and
      the per-state fallbacks when `said` is absent; non-JSON bodies; a long
      or messy `said` becomes one short clean line
  R05 missing token — the setup sentence, and NO request is sent
  R06 timeout — the "asleep" sentence, promptly
  R07 connection refused — the "asleep" sentence
  R08 invalid value — refused locally with the allowed set; no request sent;
      forgiving about case / spaces / hyphens
  R09 proxy env vars are ignored — the call always goes direct
  R10 the test door is loopback-only — any other shape (userinfo, path,
      https, another host) is ignored and the default door is used
  R11 the token never appears in any reply
  R12 bundle wiring — separate CUSTOM_GROUPS + catalog rows, off by default
      (never in BEING_BUNDLE / PROBE_TOOLS), WBC-manageable
  R13 bundle manager — attach / detach each packet INDEPENDENTLY, manifest
      desired state per packet, detach never deletes a registry row,
      ensure-standard never attaches a robot tool
  R14 kit text — the quickref's desk-robot section appears only while a robot
      packet is attached, one paragraph per attached packet
  R16 pictures — exact bytes/clear payloads, bounded safe file access, the
      host's `outcome` vocabulary mapped to static sentences (only a refusal
      says nothing happened, only not_confirmed/unknown leaves it open),
      privacy canaries in every reply field, and independent WBC attachment
  R15 the registrar CLI — --dry-run names only the chosen packets and makes
      no calls; --packet is required; unsafe --being refused
  R17 no redirects — a second fake server stands where a 30x points; no tool
      follows one, so neither the token nor the body ever crosses; an ambient
      proxy gets zero hits too
  R18 robot_status — the read-only fifth packet: no arguments, one GET, static
      sentences from state + a coarse screen clause (never the author, the
      label or another being's name), and `said` never forwarded

HERMETIC + SAFE: the fake binds 127.0.0.1 on an ephemeral port in this process;
the token is a per-run sentinel; nothing under /mnt/vault is read or written;
no Letta, no docker, no services.

Run:  .venv/bin/python probes/probe_robot_tools_units.py
"""
from __future__ import annotations

import ast
import contextlib
import http.server
import io
import json
import os
import re
import shutil
import socket
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO))

import being_config  # noqa: E402
import provisioner as prov  # noqa: E402
import register_robot_tools as rrt  # noqa: E402
import render_orientation as ro  # noqa: E402
import tool_manager as tm  # noqa: E402

_fails = 0


def check(label: str, cond: bool, detail: str = "") -> None:
    global _fails
    if not cond:
        _fails += 1
    print(f"  {'PASS' if cond else 'FAIL'}  {label}" + (f"  — {detail}" if detail and not cond else ""))


BEING = "unit-home-01"
IDENT = "unit_home_01"
TOKEN = "sentinel-" + uuid.uuid4().hex          # never a real token
TOOLS = {  # packet key -> (endpoint, field, one valid value)
    "robot_move": ("/hearth/v1/move", "action", "nod"),
    "robot_light": ("/hearth/v1/light", "color", "blue"),
    "robot_face": ("/hearth/v1/face", "expression", "happy"),
}
ALLOWED = {
    "robot_move": ["look_at_grant", "look_center", "look_left", "look_right",
                   "look_up", "look_down", "nod", "shake", "tilt", "bow"],
    "robot_light": ["red", "orange", "yellow", "green", "blue", "white", "off"],
    "robot_face": ["neutral", "happy", "sad", "angry", "sleepy", "doubtful"],
}
ASLEEP = ("The robot didn't answer — it may be asleep. "
          "Grant can tap it to wake it.")
UNSURE = "The robot didn't answer in time; it may still be finishing."
NOT_SET_UP = "The robot isn't set up for tools yet — Grant can switch this on."
CALL_MARKER = "# ---- the call (identical in all three robot tools) ----"
# move/light/face wait out the host's worst-case gesture (~16 s); the picture
# tool also waits for host conversion. Anything not named here uses the tail's.
TIMEOUTS = {"robot_pictures": "timeout_s = 50.0", "robot_status": "timeout_s = 10.0"}
ENV_KEYS = ("ROBOT_LINE_TOKEN", "HEARTH_ROBOT_LINE_TEST_URL",
            "http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY",
            "all_proxy", "ALL_PROXY", "no_proxy", "NO_PROXY")
REPLIES: list[str] = []   # every string a tool returned (R11 scans these)


# ── the fake Robot Line ──────────────────────────────────────────────────────

class FakeRobotLine:
    """In-process stand-in for the Robot Line's Hearth door. `reply` is
    (status, body, delay_seconds); body is a dict (sent as JSON) or raw bytes.
    `location` adds a Location header, so one fake can play a redirecting door
    and a second fake the place a tool must never follow it to (R17)."""

    def __init__(self):
        self.calls: list[dict] = []
        self.lock = threading.Lock()
        self.reply: tuple = (200, {"ok": True, "said": "Done nicely.",
                                   "robot": "Stack-chan 1", "state": "idle"}, 0.0)
        self.location: str | None = None
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def _serve(self, method: str) -> None:
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n else b""
                try:
                    parsed = json.loads(body.decode("utf-8"))
                except ValueError:
                    parsed = None
                with fake.lock:
                    fake.calls.append({
                        "method": method, "path": self.path,
                        "auth": self.headers.get("Authorization"),
                        "ctype": self.headers.get("Content-Type"),
                        "json": parsed, "raw_len": len(body),
                    })
                    status, payload, delay = fake.reply
                    location = fake.location
                if delay:
                    time.sleep(delay)
                if isinstance(payload, (bytes, bytearray)):
                    data, ctype = bytes(payload), "text/html"
                else:
                    data, ctype = json.dumps(payload).encode("utf-8"), "application/json"
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(data)))
                    if location:
                        self.send_header("Location", location)
                    self.end_headers()
                    self.wfile.write(data)
                except OSError:
                    pass   # the client already gave up (the timeout case)

            def do_POST(self):  # noqa: N802
                self._serve("POST")

            def do_GET(self):   # noqa: N802  (301/302/303 arrive here if followed)
                self._serve("GET")

            def log_message(self, *args):   # quiet
                pass

        class Server(http.server.ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, request, client_address):   # quiet
                pass

        self.server = Server(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def set(self, status: int, body, delay: float = 0.0,
            location: str | None = None) -> None:
        with self.lock:
            self.reply = (status, body, delay)
            self.location = location
            self.calls.clear()

    def seen(self) -> list[dict]:
        with self.lock:
            return list(self.calls)

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def load_tool(key: str, *, timeout: float | None = None):
    """Render with the REAL render_source and exec — byte-identical to what a
    being would run, except (optionally) a shorter timeout for R06."""
    func = rrt.PACKETS[key]
    src = rrt.render_source(func, being=BEING, being_ident=IDENT)
    if timeout is not None:
        needle = TIMEOUTS.get(key, "timeout_s = 20.0")
        if src.count(needle) != 1:
            raise AssertionError(f"{needle!r} not found exactly once in {key}")
        src = src.replace(needle, f"timeout_s = {timeout!r}")
    ns: dict = {}
    exec(compile(src, f"<rendered {key}>", "exec"), ns)
    return ns[f"{func.__name__}_{IDENT}"]


def call(tool, value):
    out = tool(value)
    REPLIES.append(out)
    return out


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


# ── fake Letta client for the bundle manager (R13) ──────────────────────────

class FakeLetta:
    def __init__(self):
        self.registry: dict[str, SimpleNamespace] = {}
        self.attached: dict[str, list[str]] = {}
        self.deleted: list[str] = []
        self._n = 0
        self.tools = SimpleNamespace(upsert=self._upsert, list=self._list,
                                     delete=self._delete)
        self.agents = SimpleNamespace(tools=SimpleNamespace(
            list=self._alist, attach=self._attach, detach=self._detach))

    def _upsert(self, source_code: str, **_kw):  # **_kw: OCT-06 return_char_limit
        name = re.search(r"^def (\w+)\(", source_code, re.M).group(1)
        t = self.registry.get(name)
        if t is None:
            self._n += 1
            t = SimpleNamespace(id=f"tool-fake-{self._n:04d}", name=name,
                                source_code=source_code)
            self.registry[name] = t
        else:
            t.source_code = source_code
        return t

    def _list(self, **_kw):
        return list(self.registry.values())

    def _delete(self, tool_id):          # must never be called by detach
        self.deleted.append(tool_id)

    def _alist(self, agent_id, limit=None, **_kw):
        by_id = {t.id: t for t in self.registry.values()}
        return [by_id[i] for i in self.attached.get(agent_id, [])]

    def _attach(self, tool_id, agent_id):
        lst = self.attached.setdefault(agent_id, [])
        if tool_id not in lst:
            lst.append(tool_id)

    def _detach(self, tool_id, agent_id):
        lst = self.attached.setdefault(agent_id, [])
        if tool_id in lst:
            lst.remove(tool_id)

    def names(self, agent_id) -> set[str]:
        return {t.name for t in self._alist(agent_id)}


def main() -> int:
    saved_env = {k: os.environ.pop(k, None) for k in ENV_KEYS}
    fake = FakeRobotLine()
    tmp = Path(tempfile.mkdtemp(prefix="hearth-robot-units-"))
    try:
        run_all(fake, tmp)
    finally:
        fake.stop()
        shutil.rmtree(tmp, ignore_errors=True)
        for k in ENV_KEYS:
            os.environ.pop(k, None)
        for k, v in saved_env.items():
            if v is not None:
                os.environ[k] = v

    print()
    if _fails:
        print(f"FAIL — {_fails} robot-tool check(s) failed")
        return 1
    print("PASS — all robot-tool checks green")
    return 0


def run_all(fake: FakeRobotLine, tmp: Path) -> None:
    # ── R01 ──────────────────────────────────────────────────────────────
    print("R01 — shape: one tool per packet, per-being, self-contained")
    check("R01a exactly five packets, one tool each, in a stable order",
          list(rrt.PACKETS) == ["robot_move", "robot_light", "robot_face",
                                "robot_pictures", "robot_status"]
          and [f.__name__ for f in rrt.TOOL_FUNCS] == [
              "robot_move", "robot_light", "robot_face", "robot_picture",
              "robot_status"])
    sources = {k: rrt.render_source(f, being=BEING, being_ident=IDENT)
               for k, f in rrt.PACKETS.items() if k in TOOLS}
    for key, src in sources.items():
        tree = ast.parse(src)
        defs = [n for n in ast.walk(tree)
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
        check(f"R01b {key}: exactly one def, renamed {key}_{IDENT}",
              [d.name for d in defs] == [f"{key}_{IDENT}"],
              f"defs={[d.name for d in defs]}")
        check(f"R01c {key}: the being name is baked in as a literal, "
              "placeholder gone", f'being = "{BEING}"' in src
              and rrt.BEING_PLACEHOLDER not in src)
        fn = defs[0]
        args = [a.arg for a in fn.args.args]
        check(f"R01d {key}: the only argument is the value — the being is "
              "never model-supplied", args == [TOOLS[key][1]], f"args={args}")
        imports = set()
        for n in ast.walk(tree):
            if isinstance(n, ast.Import):
                imports |= {a.name for a in n.names}
            elif isinstance(n, ast.ImportFrom):
                imports.add(n.module or "")
        check(f"R01e {key}: stdlib-only imports inside the body",
              imports == {"json", "os", "urllib.error", "urllib.request"},
              f"imports={sorted(imports)}")
        m = re.search(r"timeout_s = ([0-9.]+)", src)
        check(f"R01f {key}: the timeout sits inside Letta's 180s tool kill",
              m is not None and 0 < float(m.group(1)) < 180.0)
        check(f"R01f' {key}: 20 s covers the host's ~16 s worst-case gesture, "
              "with the arithmetic written beside the constant",
              m is not None and float(m.group(1)) == 20.0
              and "16 s" in src and "180 s" in src, f"timeout={m and m.group(1)}")
        check(f"R01g {key}: the default door is the docker-bridge Robot Line",
              'base_url = "http://host.docker.internal:8814"' in src
              and f'endpoint = "{TOOLS[key][0]}"' in src)
        allowed = ast.literal_eval(re.search(
            r"allowed = (\(.*?\))\n", src, re.S).group(1))
        check(f"R01h {key}: the allowed values are exactly the approved set",
              list(allowed) == ALLOWED[key], f"allowed={allowed}")
        doc = rrt.PACKETS[key].__doc__ or ""
        first = doc.strip().splitlines()[0]
        check(f"R01i {key}: the docstring's first line says what it does AND "
              "when it works", "awake" in first and "assigned to you" in first,
              first)
        check(f"R01j {key}: the docstring lists every allowed value and stays "
              "short (context economics)",
              all(v in doc for v in ALLOWED[key]) and len(doc) < 450,
              f"len={len(doc)}")
    tails = {src.split(CALL_MARKER, 1)[1] for src in sources.values()
             if src.count(CALL_MARKER) == 1}
    check("R01k the three tools share byte-identical call logic (no drift)",
          len(tails) == 1)
    for bad in ('x"y', "x\ny", "../x", "", " lead", "a\\b", "x;y"):
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                rrt.render_source(rrt.robot_move, being=bad, being_ident="x")
            refused = False
        except SystemExit:
            refused = True
        check(f"R01l an unsafe being name is refused before rendering: {bad!r}",
              refused)

    # ── R02 ──────────────────────────────────────────────────────────────
    print()
    print("R02 — no secret in tool source")
    os.environ["ROBOT_LINE_TOKEN"] = TOKEN          # present AT RENDER TIME
    rendered_now = [rrt.render_source(f, being=BEING, being_ident=IDENT)
                    for f in rrt.TOOL_FUNCS]
    registrar_text = (REPO / "scripts" / "register_robot_tools.py").read_text()
    check("R02a a token present at render time never lands in any source",
          all(TOKEN not in s for s in rendered_now))
    check("R02b every tool reads ROBOT_LINE_TOKEN from os.environ at call time",
          all('os.environ.get("ROBOT_LINE_TOKEN", "")' in s for s in rendered_now))
    def _opens_files(s: str) -> bool:
        return any(isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                   and n.func.id == "open" for n in ast.walk(ast.parse(s)))

    check("R02c no tool source opens a file (no env-file read) or carries a "
          "literal Bearer value",
          all(not _opens_files(s) and ".env.letta" not in s
              and '"Bearer ' not in s.replace('"Bearer " + token', "")
              for s in rendered_now))
    check("R02c' positive control: the open() detector does see an open() call",
          _opens_files("def f():\n    open('x')\n"))
    check("R02d the registrar itself never reads ROBOT_LINE_TOKEN outside the "
          "tool bodies", registrar_text.count('os.environ.get("ROBOT_LINE_TOKEN"')
          == len(rrt.PACKETS))
    os.environ.pop("ROBOT_LINE_TOKEN", None)

    # ── R03 ──────────────────────────────────────────────────────────────
    print()
    print("R03 — ok path: exact request, the Robot Line's sentence back")
    os.environ["ROBOT_LINE_TOKEN"] = TOKEN
    os.environ["HEARTH_ROBOT_LINE_TEST_URL"] = fake.url
    tools = {k: load_tool(k) for k in TOOLS}
    for key, (endpoint, field, value) in TOOLS.items():
        said = f"Stack-chan 1 did the {value} thing."
        fake.set(200, {"ok": True, "said": said, "robot": "Stack-chan 1",
                       "state": "idle"})
        out = call(tools[key], value)
        seen = fake.seen()
        check(f"R03a {key}: returns the Robot Line's sentence verbatim",
              out == said, f"got={out!r}")
        check(f"R03b {key}: exactly one POST to {endpoint}",
              len(seen) == 1 and seen[0]["path"] == endpoint,
              f"seen={[(c['method'], c['path']) for c in seen]}")
        if seen:
            c = seen[0]
            check(f"R03c {key}: Bearer token from the environment, JSON body",
                  c["auth"] == f"Bearer {TOKEN}"
                  and (c["ctype"] or "").startswith("application/json"))
            check(f"R03d {key}: body is exactly {{being, {field}}} with the "
                  "BAKED being name", c["json"] == {"being": BEING, field: value},
                  f"json={c['json']}")
    fake.set(200, {"ok": True, "said": "ok", "robot": None, "state": "idle"})
    for key, given, sent in (("robot_move", "Look At Grant", "look_at_grant"),
                             ("robot_move", "look-left", "look_left"),
                             ("robot_light", " RED ", "red"),
                             ("robot_face", "Sleepy", "sleepy")):
        fake.set(200, {"ok": True, "said": "ok", "robot": None, "state": "idle"})
        call(tools[key], given)
        seen = fake.seen()
        check(f"R03e {key}: forgiving input {given!r} is sent as {sent!r}",
              len(seen) == 1 and seen[0]["json"].get(TOOLS[key][1]) == sent,
              f"seen={seen[:1]}")

    # ── R04 ──────────────────────────────────────────────────────────────
    print()
    print("R04 — kind paths: every refusal is one plain sentence")
    move = tools["robot_move"]
    cases = [
        ("not_assigned, 200 ok:false", 200,
         {"ok": False, "said": "Stack-chan 1 is with another being right now.",
          "robot": "Stack-chan 1", "state": "not_assigned"},
         "Stack-chan 1 is with another being right now."),
        ("not_assigned, HTTP 403 + JSON", 403,
         {"ok": False, "said": "That robot isn't yours at the moment.",
          "robot": None, "state": "not_assigned"},
         "That robot isn't yours at the moment."),
        ("offline, HTTP 503 + JSON", 503,
         {"ok": False, "said": "Stack-chan 1 is asleep. Grant can tap it.",
          "robot": "Stack-chan 1", "state": "offline"},
         "Stack-chan 1 is asleep. Grant can tap it."),
        ("rate_limited, HTTP 429 + JSON", 429,
         {"ok": False, "said": "Easy — one move at a time.",
          "robot": "Stack-chan 1", "state": "rate_limited"},
         "Easy — one move at a time."),
        ("busy, HTTP 409 + JSON", 409,
         {"ok": False, "said": "Stack-chan 1 is speaking; try in a moment.",
          "robot": "Stack-chan 1", "state": "busy"},
         "Stack-chan 1 is speaking; try in a moment."),
    ]
    for label, status, body, want in cases:
        fake.set(status, body)
        out = call(move, "nod")
        check(f"R04a {label}: the `said` sentence comes back", out == want,
              f"got={out!r}")
    fallbacks = {
        "not_assigned": "The robot isn't assigned to you right now.",
        "offline": ASLEEP,
        "off": "The robot is switched off for now.",
        "not_allowed": "The robot can't do that right now.",
        "busy": "The robot is busy just now — try again in a moment.",
        "rate_limited": ("The robot needs a short pause between requests — "
                         "try again in a moment."),
    }
    for state, want in fallbacks.items():
        fake.set(200, {"ok": False, "robot": None, "state": state})
        out = call(move, "nod")
        check(f"R04b no `said`, state {state!r}: a kind fallback", out == want,
              f"got={out!r}")
    shapes = [
        ("ok:true with no said", 200, {"ok": True, "state": "idle"}, "Done."),
        ("ok:false, unknown state, no said", 200,
         {"ok": False, "state": "mystery"}, "The robot couldn't do that just now."),
        ("200 with a non-JSON body", 200, b"<html>hi</html>",
         "The robot answered, but its reply wasn't clear."),
        ("500 with an HTML body", 500, b"<html>Internal Error</html>",
         "The robot couldn't do that just now."),
        ("401 with no body", 401, b"", NOT_SET_UP),
        ("429 with no JSON", 429, b"slow down",
         fallbacks["rate_limited"]),
        ("a JSON list, not an object", 200, [1, 2, 3],
         "The robot answered, but its reply wasn't clear."),
        ("said is not a string", 200,
         {"ok": False, "said": 42, "state": "busy"}, fallbacks["busy"]),
    ]
    for label, status, body, want in shapes:
        fake.set(status, body)
        out = call(move, "nod")
        check(f"R04c {label}: {want[:40]!r}…", out == want, f"got={out!r}")
    fake.set(200, {"ok": True, "said": "Line one.\n\n  Line\ttwo. " + "x" * 600,
                   "state": "idle"})
    out = call(move, "nod")
    check("R04d a long multi-line `said` comes back as ONE line, capped at 300",
          "\n" not in out and "\t" not in out and len(out) <= 300
          and out.startswith("Line one. Line two. x"), f"len={len(out)}")
    fake.set(200, {"ok": True, "said": "Nodded\x1b[0m\x00 gently.", "state": "idle"})
    out = call(move, "nod")
    check("R04e control characters are stripped from `said`",
          "\x1b" not in out and "\x00" not in out and "gently." in out,
          f"got={out!r}")
    check("R04f no reply anywhere is a raw JSON dump or a traceback",
          not [r for r in REPLIES if r.lstrip().startswith(("{", "["))
               or "Traceback" in r or "Error:" in r])

    # ── R05 ──────────────────────────────────────────────────────────────
    print()
    print("R05 — missing token: the setup sentence, nothing sent")
    for tok in (None, "", "   "):
        if tok is None:
            os.environ.pop("ROBOT_LINE_TOKEN", None)
        else:
            os.environ["ROBOT_LINE_TOKEN"] = tok
        fake.set(200, {"ok": True, "said": "should never be seen", "state": "idle"})
        outs = [call(tools[k], TOOLS[k][2]) for k in TOOLS]
        check(f"R05a token {tok!r}: every tool says the robot isn't set up",
              all(o == NOT_SET_UP for o in outs), f"got={outs}")
        check(f"R05b token {tok!r}: no request reached the Robot Line",
              fake.seen() == [])
    os.environ["ROBOT_LINE_TOKEN"] = TOKEN

    # ── R06 ──────────────────────────────────────────────────────────────
    print()
    print("R06 — a hung Robot Line: the outcome is uncertain, not 'asleep'")
    slow = load_tool("robot_light", timeout=0.5)
    fake.set(200, {"ok": True, "said": "too late", "state": "idle"}, delay=3.0)
    t0 = time.monotonic()
    out = call(slow, "green")
    took = time.monotonic() - t0
    check("R06a the request was sent and the answer ran out of time: the being "
          "is told it may still be finishing, never that the robot is asleep",
          out == UNSURE, f"got={out!r}")
    check("R06b it gives up promptly (no hang past the timeout)", took < 2.5,
          f"took={took:.2f}s")
    check("R06c no retry — the door saw exactly one request",
          len(fake.seen()) == 1, f"seen={len(fake.seen())}")

    # ── R07 ──────────────────────────────────────────────────────────────
    print()
    print("R07 — nothing listening: the 'asleep' sentence")
    os.environ["HEARTH_ROBOT_LINE_TEST_URL"] = f"http://127.0.0.1:{free_port()}"
    outs = [call(tools[k], TOOLS[k][2]) for k in TOOLS]
    check("R07a a refused connection reads as 'asleep' for all three tools — "
          "nothing was sent, so it is NOT the uncertain sentence",
          all(o == ASLEEP for o in outs) and UNSURE not in outs, f"got={outs}")
    os.environ["HEARTH_ROBOT_LINE_TEST_URL"] = fake.url

    # ── R08 ──────────────────────────────────────────────────────────────
    print()
    print("R08 — invalid values are refused locally, with the allowed set")
    fake.set(200, {"ok": True, "said": "should never be seen", "state": "idle"})
    for key, bad in (("robot_move", "wave"), ("robot_light", "purple"),
                     ("robot_light", "light blue"), ("robot_face", "confused")):
        out = call(tools[key], bad)
        check(f"R08a {key}({bad!r}) names the value and lists every allowed one",
              f"'{bad}'" in out and all(v in out for v in ALLOWED[key]),
              f"got={out!r}")
    for key, bad in (("robot_move", ""), ("robot_light", None),
                     ("robot_face", 7)):
        out = call(tools[key], bad)
        check(f"R08b {key}({bad!r}) still answers with the allowed set",
              out.startswith("Choose one of:") and all(v in out for v in ALLOWED[key]),
              f"got={out!r}")
    out = call(tools["robot_move"], "\x07" + "x" * 500)
    check("R08c an oversized value is echoed back short and printable",
          len(out) < 260 and "\x07" not in out, f"len={len(out)}")
    check("R08d no invalid value reached the Robot Line", fake.seen() == [])

    # ── R09 ──────────────────────────────────────────────────────────────
    print()
    print("R09 — proxy env vars never reroute the call")
    dead = f"http://127.0.0.1:{free_port()}"
    for k in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"):
        os.environ[k] = dead
    fake.set(200, {"ok": True, "said": "direct", "state": "idle"})
    out = call(tools["robot_face"], "neutral")
    check("R09a with a dead proxy configured, the call still goes direct",
          out == "direct" and len(fake.seen()) == 1, f"got={out!r}")
    for k in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"):
        os.environ.pop(k, None)

    # ── R10 ──────────────────────────────────────────────────────────────
    print()
    print("R10 — the test door is loopback-only")
    opened: list[str] = []

    def _capture(self, fullurl, data=None, timeout=None):
        opened.append(fullurl.full_url if isinstance(fullurl, urllib.request.Request)
                      else str(fullurl))
        raise urllib.error.URLError("blocked by the unit test")

    with mock.patch.object(urllib.request.OpenerDirector, "open", _capture):
        for shape in ("http://example.com:8814", "http://127.0.0.1:1@example.com",
                      "http://127.0.0.1:1/elsewhere", "https://127.0.0.1:1",
                      "http://127.0.0.1:", "http://127.0.0.1:８８", "not a url"):
            opened.clear()
            os.environ["HEARTH_ROBOT_LINE_TEST_URL"] = shape
            out = call(tools["robot_move"], "bow")
            check(f"R10a {shape!r} is ignored — the default bridge door is used",
                  opened == ["http://host.docker.internal:8814/hearth/v1/move"]
                  and out == ASLEEP, f"opened={opened}")
        opened.clear()
        os.environ.pop("HEARTH_ROBOT_LINE_TEST_URL", None)
        call(tools["robot_light"], "red")
        check("R10b with no override the tool targets host.docker.internal:8814",
              opened == ["http://host.docker.internal:8814/hearth/v1/light"],
              f"opened={opened}")
        opened.clear()
        os.environ["HEARTH_ROBOT_LINE_TEST_URL"] = "http://127.0.0.1:65000/"
        call(tools["robot_face"], "sad")
        check("R10c a plain loopback override is honoured",
              opened == ["http://127.0.0.1:65000/hearth/v1/face"],
              f"opened={opened}")
    os.environ["HEARTH_ROBOT_LINE_TEST_URL"] = fake.url

    # ── R11 ──────────────────────────────────────────────────────────────
    print()
    print("R11 — the token never appears in a reply")
    check(f"R11a none of the {len(REPLIES)} replies carries the token",
          REPLIES and all(TOKEN not in r for r in REPLIES))

    # ── R12 ──────────────────────────────────────────────────────────────
    print()
    print("R12 — bundle wiring: separate packets, off by default")
    # The bundle maps live in provisioner / tool_manager, which this track does
    # not own: `keys` is what is wired today, so a newly added packet joins
    # every check below the moment the lead wires it, and R12a' names the only
    # packet allowed to be waiting (it passes once nothing is waiting).
    keys = [k for k in rrt.PACKETS if k in prov.CUSTOM_GROUPS]
    pending = [k for k in rrt.PACKETS if k not in prov.CUSTOM_GROUPS]
    groups = {k: prov.CUSTOM_GROUPS.get(k) for k in keys}
    check("R12a every wired packet is its own CUSTOM_GROUPS entry, and the four "
          "shipped packets are all wired",
          all(groups[k] is not None for k in keys)
          and {"robot_move", "robot_light", "robot_face", "robot_pictures"}
          <= set(keys), f"wired={keys}")
    check("R12a' the only packet that may still be waiting for its bundle row "
          "is robot_status", set(pending) <= {"robot_status"}, f"pending={pending}")
    for k in keys:
        g = groups[k] or (None, (), ("?",))
        check(f"R12b {k}: exactly ONE tool, from the robot registrar, correct folder",
              g[0] is rrt and [f.__name__ for f in g[1]] == [rrt.PACKETS[k].__name__]
              and g[2] == (("Images",) if k == "robot_pictures" else ()))
    others = {f.__name__ for kk, g in prov.CUSTOM_GROUPS.items()
              if kk not in keys for f in g[1]}
    check("R12c no robot tool rides in any other group",
          not (others & {f.__name__ for f in rrt.TOOL_FUNCS}))
    check("R12d none is in the default being bundle (off by default)",
          not (set(keys) & set(prov.BEING_BUNDLE)), f"bundle={prov.BEING_BUNDLE}")
    check("R12e none is requestable by a probe", not (set(keys) & set(prov.PROBE_TOOLS)))
    for k in keys:
        m = tm.TOOL_CATALOG.get(k, {})
        check(f"R12f {k}: an optional, per-being, WBC-manageable catalog row",
              m.get("category") == "C_optional" and m.get("scope") == "per_being"
              and m.get("manageable") is True and m.get("persist_manifest") is True
              and m.get("always_on") is False and m.get("defer_to") is None
              and m.get("capability_flag") is None
              and str(m.get("label", "")).startswith("Desk robot — "),
              f"meta={m}")
    check("R12g the packet labels are distinct",
          len({tm.TOOL_CATALOG[k]["label"] for k in keys}) == len(keys))
    import manage_router as mr  # noqa: E402
    ok_route = True
    for k in keys:
        try:
            mr._require_manageable_bundle(k)
        except Exception:
            ok_route = False
    check("R12h the tools routes accept each packet key", ok_route)
    refused = 0
    for bad in ("robot", "robot_all", "robot_picture"):
        try:
            mr._require_manageable_bundle(bad)
        except Exception:
            refused += 1
    check("R12i the tools routes refuse a key that is not a packet", refused == 3)
    decisions, _ = tm.classify_bundles(tm.TOOL_CATALOG, set(), set(), IDENT)
    by_key = {d["key"]: d for d in decisions}
    check("R12j a fresh being reads each packet as 'available' (not attached)",
          all(by_key[k]["status"] == tm.ST_AVAILABLE for k in keys))
    check("R12k the catalog computes the per-being tool name for each",
          all(by_key[k]["expected_tools"] == [f"{rrt.PACKETS[k].__name__}_{IDENT}"] for k in keys))
    tmap = ro.build_token_map(IDENT)
    check("R12l the kit's token map knows every wired tool",
          all(tmap.get(rrt.PACKETS[k].__name__) == f"{rrt.PACKETS[k].__name__}_{IDENT}" for k in keys))

    # ── R13 ──────────────────────────────────────────────────────────────
    print()
    print("R13 — bundle manager: attach / detach each packet independently")
    root = tmp / "beings"
    root.mkdir()
    (root / f"{BEING}.yaml").write_text(
        'schema_version: 1\nagent_id: "unit-agent-never-echo"\n', encoding="utf-8")
    (root / BEING).mkdir()
    client = FakeLetta()
    agent = "unit-agent-never-echo"
    os.environ["ROBOT_LINE_TOKEN"] = TOKEN      # present during every render

    def statuses() -> dict:
        st = tm.read_state(client, BEING, agent, IDENT)
        return {d["key"]: d["status"] for d in st["bundles"] if d["key"] in keys}

    def manifest_bundles() -> dict:
        return (being_config.load(BEING).get("tool_bundles") or {})

    with mock.patch.object(being_config, "BEINGS_ROOT", root), \
         mock.patch.object(tm, "BEINGS_ROOT", root), \
         mock.patch.object(tm.logger, "disabled", True):
        r1 = tm.attach_bundle(client, agent, BEING, IDENT, "robot_light")
        check("R13a attach robot_light: ok, exactly its one tool",
              r1.get("status") == "ok" and r1.get("attached") == [f"robot_light_{IDENT}"],
              f"r1={r1}")
        check("R13b only robot_light is on the agent",
              client.names(agent) == {f"robot_light_{IDENT}"},
              f"names={client.names(agent)}")
        check("R13c desired state recorded for that packet alone",
              r1.get("manifest_persisted") is True
              and manifest_bundles() == {"robot_light": True},
              f"manifest={manifest_bundles()}")
        expected = {k: ("attached" if k == "robot_light" else "available")
                    for k in keys}
        check("R13d live state: light attached, every other packet still available",
              statuses() == expected, f"state={statuses()}")
        src = client.registry[f"robot_light_{IDENT}"].source_code
        check("R13e the registered source bakes the being and carries no token",
              f'being = "{BEING}"' in src and TOKEN not in src)
        tm.attach_bundle(client, agent, BEING, IDENT, "robot_move")
        check("R13f attach robot_move alongside it",
              client.names(agent) == {f"robot_light_{IDENT}", f"robot_move_{IDENT}"})
        r3 = tm.detach_bundle(client, agent, BEING, IDENT, "robot_light")
        check("R13g detach robot_light: only it goes; robot_move stays",
              r3.get("detached") == [f"robot_light_{IDENT}"]
              and client.names(agent) == {f"robot_move_{IDENT}"},
              f"names={client.names(agent)}")
        check("R13h desired state per packet: light False, move True",
              manifest_bundles() == {"robot_light": False, "robot_move": True},
              f"manifest={manifest_bundles()}")
        tm.detach_bundle(client, agent, BEING, IDENT, "robot_move")
        check("R13i detach robot_move: no robot tool left on the agent",
              not any(n.startswith("robot_") for n in client.names(agent)))
        check("R13j detach never deletes a registry row",
              client.deleted == [] and {f"robot_light_{IDENT}", f"robot_move_{IDENT}"}
              <= set(client.registry))
        tm.attach_bundle(client, agent, BEING, IDENT, "robot_face")
        rr = tm.repair_bundle(client, agent, BEING, IDENT, "robot_face")
        check("R13k repairing a fully attached packet is a no-op",
              rr.get("status") == "ok" and rr.get("repaired") == [])
        results = [r1, r3, rr]
        check("R13l no result carries a tool id or the agent id",
              not any("tool-fake-" in json.dumps(r) or agent in json.dumps(r)
                      for r in results))
        client2 = FakeLetta()
        tm.ensure_standard(client2, "agent-two", BEING, IDENT)
        check("R13m ensure-standard (the default equip) attaches NO robot tool",
              not any(n.startswith("robot_") for n in client2.names("agent-two"))
              and client2.names("agent-two"),
              f"names={sorted(client2.names('agent-two'))}")
        check("R13n positive control: the equip's folders landed in the TMP "
              "root, so the BEINGS_ROOT patches held",
              (root / BEING / "Memory").is_dir()
              and (root / BEING / "Chamber").is_dir())

        before = client.names(agent)
        picture_result = tm.attach_bundle(client, agent, BEING, IDENT, "robot_pictures")
        check("R13o picture alone adds its one tool and Images folder",
              picture_result.get("attached") == [f"robot_picture_{IDENT}"]
              and client.names(agent) == before | {f"robot_picture_{IDENT}"}
              and (root / BEING / "Images").is_dir())
        tm.detach_bundle(client, agent, BEING, IDENT, "robot_pictures")
        check("R13p detaching pictures preserves other packets and Images",
              client.names(agent) == before and (root / BEING / "Images").is_dir())

    # ── R14 ──────────────────────────────────────────────────────────────
    print()
    print("R14 — kit text: shown only while a packet is attached")

    def quickref(attached: set[str]):
        decs, _ = tm.classify_bundles(tm.TOOL_CATALOG, attached, set(), IDENT)
        return ro.build_quickref(decs, IDENT)

    journal = {f"journal_read_{IDENT}", f"journal_write_{IDENT}"}
    heading = f"## {ro.ROBOT_SECTION_HEADING}"
    text0, _ = quickref(journal)
    check("R14a no robot packet attached -> no desk-robot section",
          heading not in text0 and "desk robot" not in text0.lower().split(
              "## not attached today")[0])
    text1, warn1 = quickref(journal | {f"robot_light_{IDENT}"})
    check("R14b light only -> the section, the intro, and ONLY the light "
          "paragraph", heading in text1 and ro.ROBOT_SECTION_INTRO in text1
          and ro.ROBOT_PACKET_NOTES["robot_light"] in text1
          and ro.ROBOT_PACKET_NOTES["robot_move"] not in text1
          and ro.ROBOT_PACKET_NOTES["robot_face"] not in text1)
    check("R14c the tool line uses its hand-authored sentence (no warning)",
          f"`robot_light_{IDENT}` — {ro.TOOL_SENTENCES['robot_light']}" in text1
          and not [w for w in warn1 if "robot" in w], f"warnings={warn1}")
    check("R14d the other two packets are offered under 'Not attached today'",
          "Desk robot — move" in text1 and "Desk robot — face" in text1)
    text3, warn3 = quickref(journal | {f"{rrt.PACKETS[k].__name__}_{IDENT}" for k in keys})
    paras = [ro.ROBOT_PACKET_NOTES[k] for k in keys if k in ro.ROBOT_PACKET_NOTES]
    pos = [text3.find(p) for p in paras]
    check("R14e every attached packet -> its paragraph, in order",
          all(p >= 0 for p in pos) and pos == sorted(pos), f"pos={pos}")
    check("R14e' a wired packet also needs its kit paragraph and its quickref "
          "sentence (add both beside the bundle row)",
          [k for k in keys if k not in ro.ROBOT_PACKET_NOTES] == []
          and [k for k in keys
               if rrt.PACKETS[k].__name__ not in ro.TOOL_SENTENCES] == [],
          f"wired={keys}")
    check("R14f the section sits after the tool list, before 'Always with you'",
          text3.find("## Optional tools you have") < text3.find(heading)
          and (text3.find("## Always with you") == -1
               or text3.find(heading) < text3.find("## Always with you")))
    intro = ro.ROBOT_SECTION_INTRO
    light = ro.ROBOT_PACKET_NOTES["robot_light"]
    face = ro.ROBOT_PACKET_NOTES["robot_face"]
    check("R14g the intro: Grant's desk companion; only awake + assigned",
          "Grant" in intro and "desk" in intro and "companion" in intro
          and "awake" in intro and "assigned to you" in intro)
    check("R14h the light note: strong colours, easy to tell apart, "
          "meanings are theirs to agree", "strong colours" in light
          and all(c in light.lower() for c in ALLOWED["robot_light"])
          and "you and Grant to agree" in light)
    check("R14i the face note: sleepy lowers the head; meanings theirs to settle",
          "lowers its head" in face and "yours and Grant's" in face
          and all(e in face.lower() for e in ALLOWED["robot_face"]))
    partial = [{"key": "robot_move", "category": "C_optional", "always_on": False,
                "status": "partial", "present_tools": [], "label": "Desk robot — move"}]
    check("R14j a packet with no tool present shows no section",
          ro.build_robot_section(partial) == [])

    # ── R15 ──────────────────────────────────────────────────────────────
    print()
    print("R15 — the registrar CLI")

    def run_cli(argv: list[str]) -> tuple[int, str]:
        buf, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "argv", ["register_robot_tools.py"] + argv), \
             contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err), \
             mock.patch.object(rrt, "Letta", side_effect=AssertionError("no Letta")), \
             mock.patch.object(rrt, "load_env", side_effect=AssertionError("no env")):
            try:
                rc = rrt.main()
            except SystemExit as e:
                rc = int(e.code) if isinstance(e.code, int) else 2
        return rc, buf.getvalue() + err.getvalue()

    rc, out = run_cli(["--being", BEING, "--packet", "robot_light", "--dry-run"])
    check("R15a --dry-run exits 0, names only the chosen packet, makes no calls",
          rc == 0 and f"robot_light_{IDENT}" in out and "robot_move_" not in out
          and "robot_face_" not in out and "no changes made" in out, out[-300:])
    rc, out = run_cli(["--being", BEING, "--packet", "robot_move",
                       "--packet", "robot_face", "--packet", "robot_move", "--dry-run"])
    check("R15b repeated --packet: each chosen packet once, in order",
          rc == 0 and out.count(f"would upsert + attach robot_move_{IDENT}") == 1
          and out.count(f"would upsert + attach robot_face_{IDENT}") == 1
          and out.find(f"attach robot_move_{IDENT}")
          < out.find(f"attach robot_face_{IDENT}")
          and "robot_light_" not in out, out[-400:])
    rc, _ = run_cli(["--being", BEING, "--dry-run"])
    check("R15c --packet is required (nothing attaches by default)", rc == 2)
    rc, _ = run_cli(["--being", BEING, "--packet", "robot_all", "--dry-run"])
    check("R15d an unknown packet is refused", rc == 2)
    rc, _ = run_cli(["--being", "../x", "--packet", "robot_move", "--dry-run"])
    check("R15e an unsafe --being is refused", rc == 2)
    rc, out = run_cli(["--being", BEING, "--packet", "robot_status", "--dry-run"])
    check("R15f the status packet is selectable by name and names only its "
          "own tool", rc == 0 and f"robot_status_{IDENT}" in out
          and "robot_move_" not in out and "robot_picture_" not in out, out[-300:])

    run_picture_units(tmp)
    run_redirect_units(fake, tmp)
    run_status_units(fake)


def run_redirect_units(fake: FakeRobotLine, tmp: Path) -> None:
    """R17 — no tool follows a redirect, so the token and the body stay put.

    urllib's default opener copies the Authorization header (and, for 307/308,
    the body) onto the redirect target. A second in-process fake stands in for
    that target: it must never be reached, by any of the five tools, for any
    redirect status, and not through an ambient proxy either."""
    print()
    print("R17 — no redirects anywhere: the token and the body stay put")
    elsewhere = FakeRobotLine()          # the place no tool may ever reach
    elsewhere.set(200, {"ok": True, "said": "a redirect was followed",
                        "robot": None, "state": "idle"})
    try:
        home = tmp / "redirect-home"
        (home / "Images").mkdir(parents=True)
        # 'face' needs no image file, so the picture tool joins this round
        # without reading anything; the home is redirected anyway.
        psrc = rrt.render_source(rrt.robot_picture, being=BEING, being_ident=IDENT) \
            .replace(f"/mnt/vault/beings/{BEING}", str(home))
        pns: dict = {}
        exec(compile(psrc, "<rendered picture>", "exec"), pns)
        every = {k: (load_tool(k), (TOOLS[k][2],)) for k in TOOLS}
        every["robot_pictures"] = (pns[f"robot_picture_{IDENT}"], ("face",))
        every["robot_status"] = (load_tool("robot_status"), ())

        def ring(entry) -> str:
            tool, args = entry
            out = tool(*args)
            REPLIES.append(out)
            return out

        os.environ["ROBOT_LINE_TOKEN"] = TOKEN
        os.environ["HEARTH_ROBOT_LINE_TEST_URL"] = fake.url
        target = elsewhere.url + "/hearth/v1/move"
        for key, entry in every.items():
            outs = []
            for status in (301, 302, 303, 307, 308):
                fake.set(status, b"", location=target)
                outs.append(ring(entry))
                hits = elsewhere.seen()
                check(f"R17a {key}: a {status} pointing elsewhere is not followed",
                      hits == [] and len(fake.seen()) == 1,
                      f"elsewhere={hits} door={len(fake.seen())}")
            check(f"R17b {key}: each redirect reads as one kind sentence — no "
                  "host text, no token, no raw dump",
                  all(o and TOKEN not in o and "redirect" not in o.lower()
                      and not o.lstrip().startswith(("{", "[")) for o in outs),
                  f"outs={outs}")
        check("R17c the second server never saw a request at all, so no "
              "Authorization header and no body could have crossed",
              elsewhere.seen() == [])

        proxy_keys = ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY",
                      "all_proxy", "ALL_PROXY")
        for k in proxy_keys:
            os.environ[k] = elsewhere.url
        try:
            for key, entry in every.items():
                fake.set(200, {"ok": True, "said": "direct", "robot": None,
                               "state": "idle", "outcome": "face",
                               "screen": "face"})
                out = ring(entry)
                check(f"R17d {key}: a live proxy in the environment gets zero hits",
                      elsewhere.seen() == [] and len(fake.seen()) == 1,
                      f"elsewhere={elsewhere.seen()} out={out!r}")
        finally:
            for k in proxy_keys:
                os.environ.pop(k, None)

        for func in rrt.TOOL_FUNCS:
            s = rrt.render_source(func, being=BEING, being_ident=IDENT)
            check(f"R17e {func.__name__}: builds a bare OpenerDirector — no "
                  "build_opener, no redirect handler",
                  "urllib.request.OpenerDirector()" in s
                  and "build_opener" not in s
                  and "HTTPRedirectHandler" not in s)
    finally:
        elsewhere.stop()


def run_status_units(fake: FakeRobotLine) -> None:
    """R18 — robot_status: a read-only fifth packet that says how the robot is
    and, coarsely, what is on its screen. Static sentences only: `said` is
    never forwarded, and no author, label or other being's name may appear."""
    print()
    print("R18 — robot_status: how the robot is, in static sentences")
    src = rrt.render_source(rrt.robot_status, being=BEING, being_ident=IDENT)
    tree = ast.parse(src)
    defs = [n for n in ast.walk(tree)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    fn = defs[0]
    check("R18a one standalone renamed function taking no arguments at all",
          [d.name for d in defs] == [f"robot_status_{IDENT}"]
          and not fn.args.args and not fn.args.kwonlyargs
          and fn.args.vararg is None and fn.args.kwarg is None,
          f"defs={[d.name for d in defs]}")
    imports = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            imports |= {a.name for a in n.names}
        elif isinstance(n, ast.ImportFrom):
            imports.add(n.module or "")
    check("R18b stdlib-only imports inside the body; the being is baked in, "
          "never an argument",
          imports == {"json", "os", "urllib.error", "urllib.parse", "urllib.request"}
          and f'being = "{BEING}"' in src and rrt.BEING_PLACEHOLDER not in src,
          f"imports={sorted(imports)}")
    doc = rrt.robot_status.__doc__ or ""
    m = re.search(r"timeout_s = ([0-9.]+)", src)
    check("R18c the docstring stays short and says it changes nothing "
          "(context economics)",
          0 < len(doc) < 450 and "Nothing moves" in doc, f"len={len(doc)}")
    check("R18d a 10 s read — no gesture to wait out — well inside the 180 s kill",
          m is not None and float(m.group(1)) == 10.0
          and 'endpoint = "/hearth/v1/status"' in src
          and 'base_url = "http://host.docker.internal:8814"' in src)

    canary = TOKEN + "|by:ember|resting-picture-label"
    tool = load_tool("robot_status")
    replies: list[str] = []

    def ask() -> str:
        out = tool()
        replies.append(out)
        REPLIES.append(out)
        return out

    def loaded(**fields) -> dict:
        """Every field the host could send, canary-loaded, then overridden."""
        body = {"ok": True, "said": canary, "robot": canary, "by": canary,
                "label": canary, "extra": canary}
        body.update(fields)
        return body

    os.environ["HEARTH_ROBOT_LINE_TEST_URL"] = fake.url
    os.environ.pop("ROBOT_LINE_TOKEN", None)
    fake.set(200, loaded(state="idle", screen="face"))
    check("R18e no token: the setup sentence, and nothing is asked of the door",
          ask() == NOT_SET_UP and fake.seen() == [])
    os.environ["ROBOT_LINE_TOKEN"] = TOKEN

    fake.set(200, loaded(state="idle", screen="face"))
    ask()
    seen = fake.seen()
    check("R18f exactly one GET to the status door, carrying the baked being "
          "name and the Bearer token, with no body",
          len(seen) == 1 and seen[0]["method"] == "GET"
          and seen[0]["path"] == f"/hearth/v1/status?being={BEING}"
          and seen[0]["auth"] == f"Bearer {TOKEN}" and seen[0]["raw_len"] == 0,
          f"seen={seen}")

    for screen, expect in (("face", "showing its face"),
                           ("picture", "showing a picture"),
                           ("resting_picture", "showing its resting picture"),
                           ("unknown", "isn't known right now"),
                           ("", "isn't known right now"),
                           (None, "isn't known right now"),
                           (42, "isn't known right now"),
                           ("picture by:ember", "isn't known right now")):
        fake.set(200, loaded(state="idle", screen=screen))
        out = ask()
        check(f"R18g screen {screen!r}: the coarse clause only — never an "
              "author, a label, or another being's name",
              "awake and assigned to you" in out and expect in out
              and canary not in out and TOKEN not in out and "ember" not in out,
              f"got={out!r}")

    # listening is the robot waiting for Grant to speak — ready, not busy
    for state, busy in (("idle", False), ("listening", False),
                        ("thinking", True), ("speaking", True)):
        fake.set(200, loaded(state=state, screen="picture"))
        out = ask()
        check(f"R18h state {state}: awake and assigned, 'busy' only when it is",
              "awake and assigned to you" in out and ("busy" in out) == busy
              and "showing a picture" in out, f"got={out!r}")

    # The host ANSWERED "offline", so the sentence is definite; "may be asleep"
    # stays the sentence for a door that never answered at all.
    for state, expect in (("offline", "is asleep or offline"),
                          ("off", "switched off"),
                          ("not_assigned", "isn't assigned to you"),
                          ("not_allowed", "isn't available to you"),
                          ("busy", "is busy just now"),
                          ("rate_limited", "short pause")):
        fake.set(200, loaded(ok=False, state=state, screen="resting_picture"))
        out = ask()
        check(f"R18i state {state}: its own sentence, and the screen is NOT "
              "reported when the robot isn't yours and awake",
              expect in out and "screen" not in out.lower()
              and "resting picture" not in out, f"got={out!r}")

    for status, label, body, expect in (
            (401, "no body", b"", NOT_SET_UP),
            (403, "no body", b"", NOT_SET_UP),
            (429, "plain text", b"slow down", "short pause"),
            (500, "an HTML page of canary", b"<html>" + canary.encode(),
             "couldn't say how it is"),
            (200, "a non-JSON body of canary", b"not json " + canary.encode(),
             "reply wasn't clear"),
            (200, "a state from a future host", loaded(state="brand_new_state"),
             "reply wasn't clear")):
        fake.set(status, body)
        out = ask()
        check(f"R18j HTTP {status} with {label}: a kind sentence",
              expect in out, f"got={out!r}")

    slow = load_tool("robot_status", timeout=0.5)
    fake.set(200, loaded(state="idle", screen="face"), delay=3.0)
    out = slow()
    replies.append(out)
    REPLIES.append(out)
    check("R18k a read timeout: how the robot is isn't known — one request, "
          "never retried", "isn't known now" in out and len(fake.seen()) == 1,
          f"got={out!r} seen={len(fake.seen())}")
    os.environ["HEARTH_ROBOT_LINE_TEST_URL"] = f"http://127.0.0.1:{free_port()}"
    check("R18l nothing listening reads as 'asleep', as in the other tools",
          ask() == ASLEEP)
    os.environ["HEARTH_ROBOT_LINE_TEST_URL"] = fake.url

    check(f"R18m none of the {len(replies)} status replies forwarded host text, "
          "the token, or a raw dump",
          replies and all(r and canary not in r and TOKEN not in r
                          and "ember" not in r and "Traceback" not in r
                          and not r.lstrip().startswith(("{", "[")) for r in replies))


def run_picture_units(tmp: Path) -> None:
    """No socket needed: execute rendered picture source against a fake opener."""
    import base64
    print("R16 — pictures: safe reads, exact contract, clear, privacy and uncertainty")
    home = tmp / "picture-home"
    images = home / "Images"
    images.mkdir(parents=True)
    original = b"synthetic-image-bytes-not-a-real-private-image"
    (images / "sample.png").write_bytes(original)
    src = rrt.render_source(rrt.robot_picture, being=BEING, being_ident=IDENT)
    tree = ast.parse(src)
    defs = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]
    check("R16a one standalone renamed function, filename and keep only",
          [n.name for n in defs] == [f"robot_picture_{IDENT}"]
          and [a.arg for a in defs[0].args.args] == ["filename", "keep"]
          and defs[0].args.defaults[0].value is False)
    check("R16b fixed bridge endpoint and 50-second timeout, no baked secret",
          'base_url = "http://host.docker.internal:8814"' in src
          and 'endpoint = "/hearth/v1/picture"' in src
          and "timeout_s = 50.0" in src and TOKEN not in src)
    src = src.replace(f'/mnt/vault/beings/{BEING}', str(home))
    namespace = {}
    exec(compile(src, "<rendered picture>", "exec"), namespace)
    picture = namespace[f"robot_picture_{IDENT}"]
    # One string holding everything a reply must never reflect back: the token,
    # the image bytes, and the caller's own filename.
    canary = TOKEN + "|" + base64.b64encode(original).decode() + "|sample.png"
    response: dict = {}
    captured = []

    def reply(**fields) -> None:
        """Fill EVERY field the host could send with the canary, then set the
        ones this case is about. Only `outcome` and `state` may be read, so a
        canary anywhere else must never reach the being."""
        response.clear()
        response.update({"ok": True, "said": canary, "robot": canary,
                         "state": canary, "outcome": canary, "extra": canary})
        response.update(fields)

    class Reply(io.BytesIO):
        status = 200

    def opened(req, timeout):
        captured.append((req, timeout))
        return Reply(json.dumps(response).encode())

    opener = SimpleNamespace(open=mock.Mock(side_effect=opened), add_handler=mock.Mock())
    with mock.patch.dict(os.environ, {"ROBOT_LINE_TOKEN": TOKEN,
                                     "HEARTH_ROBOT_LINE_TEST_URL": "https://elsewhere.invalid"}), \
         mock.patch("urllib.request.OpenerDirector", return_value=opener):
        for keep, outcome, expect, resting in (
                (False, "shown", "showing your picture", False),
                (True, "shown_kept", "showing your picture", True),
                (True, "shown_not_kept", "couldn't be saved", False)):
            captured.clear()
            reply(outcome=outcome)
            out = picture("sample.png", keep)
            req, deadline = captured[-1]
            check(f"R16c show keep={keep}: exact original bytes and fixed contract",
                  json.loads(req.data) == {"being": BEING, "filename": "sample.png",
                    "data_b64": base64.b64encode(original).decode(), "set_default": keep}
                  and req.full_url == "http://host.docker.internal:8814/hearth/v1/picture"
                  and req.get_header("Authorization") == "Bearer " + TOKEN
                  and deadline == 50.0 and len(captured) == 1)
            check(f"R16d outcome {outcome}: a static sentence, nothing reflected, "
                  "and the resting picture claimed only when the host kept it",
                  expect in out and canary not in out and TOKEN not in out
                  and ("resting picture now" in out) == resting, f"got={out!r}")
        handlers = [c.args[0] for c in opener.add_handler.call_args_list]
        check("R16e proxy environment and redirects cannot reroute picture bytes",
              any(isinstance(h, urllib.request.ProxyHandler) and h.proxies == {} for h in handlers)
              and not any(isinstance(h, urllib.request.HTTPRedirectHandler) for h in handlers))
        for keep, outcome, forgotten in ((False, "face", False),
                                         (True, "face_forgot", True),
                                         (True, "face_not_forgotten", False)):
            captured.clear()
            reply(outcome=outcome)
            with mock.patch("os.open", side_effect=AssertionError("clear must not read files")):
                out = picture("face", keep)
            check(f"R16f face keep={keep} outcome={outcome}: clear only, no image "
                  "read, and forgetting claimed only when the host forgot",
                  json.loads(captured[-1][0].data) == {"being": BEING, "clear": True,
                                                                   "set_default": keep}
                  and "face again" in out and canary not in out
                  and ("has been forgotten" in out) == forgotten, f"got={out!r}")
        reply(outcome="shown")
        for invalid in ("../sample.png", "/tmp/sample.png", "sample.png\n", "a\\b.png",
                        "sample.svg", ".hidden.png", "two..dots.png", "a\x07b.png", None, "a" * 200 + ".png"):
            captured.clear()
            out = picture(invalid)
            check(f"R16g invalid filename refused: {invalid!r}",
                  not captured and "Please use" in out)
        for valid in ("family photo.png", "庭の花.webp"):
            (images / valid).write_bytes(original)
            captured.clear()
            out = picture(valid)
            check(f"R16g' spaces and Unicode filename accepted: {valid!r}",
                  "showing your picture" in out and len(captured) == 1
                  and json.loads(captured[0][0].data)["filename"] == valid)
        captured.clear()
        check("R16h keep must be a boolean", "true or false" in picture("face", "yes")
              and not captured)
        with mock.patch.dict(os.environ, {"ROBOT_LINE_TOKEN": ""}), \
             mock.patch("os.open", side_effect=AssertionError("missing token must not read")):
            check("R16i missing token: no filesystem or request",
                  picture("sample.png") == NOT_SET_UP and not captured)
        outside = tmp / "outside.png"
        outside.write_bytes(b"outside-private-sentinel")
        (images / "linked.png").symlink_to(outside)
        (images / "empty.png").touch()
        (images / "directory.png").mkdir()
        os.mkfifo(images / "pipe.png")
        with (images / "huge.png").open("wb") as f:
            f.truncate(8 * 1024 * 1024 + 1)
        for name, expected in (("linked.png", "safely"), ("empty.png", "empty"),
                               ("directory.png", "safely"), ("pipe.png", "regular"),
                               ("huge.png", "too large")):
            captured.clear()
            check(f"R16j unsafe/empty/oversized {name}: no upload",
                  expected in picture(name) and not captured)
        for index in range(7):
            (images / f"recent-{index}.webp").write_bytes(b"image")
        captured.clear()
        out = picture("missing.png")
        check("R16k missing file gives at most five valid contained recent names",
              "Recent image names:" in out and out.count(".webp") == 5
              and "linked.png" not in out and not captured)
        # Hide the original Images temporarily, then check root-link rejection.
        images.rename(home / "SavedImages")
        images.symlink_to(home / "SavedImages", target_is_directory=True)
        captured.clear()
        check("R16l symlinked Images root is rejected even inside this home",
              "safely" in picture("sample.png") and not captured)
        images.unlink()
        (home / "SavedImages").rename(images)
        real_fdopen = os.fdopen
        requested_sizes = []

        class GrowingFile:
            def __init__(self, fd): self.file = real_fdopen(fd, "rb")
            def __enter__(self): return self
            def __exit__(self, *args): self.file.close()
            def fileno(self): return self.file.fileno()
            def read(self, size):
                requested_sizes.append(size)
                return b"x" * size

        with mock.patch("os.fdopen", side_effect=lambda fd, mode: GrowingFile(fd)):
            captured.clear()
            check("R16m raced growth stays bounded and is rejected",
                  "too large" in picture("sample.png") and not captured
                  and requested_sizes == [8 * 1024 * 1024 + 1])
        # A read timeout means the request was on the wire — uncertain. A
        # URLError means nothing was reached (refused, unreachable, a send that
        # never finished) — the same "didn't answer" sentence the move, light
        # and face tools use, never "it may still have completed".
        for error, expect, forbid in (
                (TimeoutError(), "may still have completed", "may be asleep"),
                (urllib.error.URLError("network-private-sentinel"),
                 "may be asleep", "may still have completed")):
            with mock.patch.object(opener, "open", side_effect=error) as failed:
                out = picture("face")
                check(f"R16n {type(error).__name__}: the honest sentence for it, "
                      "no retry or exception leakage",
                      expect in out and forbid not in out
                      and failed.call_count == 1
                      and "network-private-sentinel" not in out, f"got={out!r}")
        for status, expected in ((401, "isn't set up"), (403, "isn't set up"),
                                 (413, "too large"), (429, "short pause"),
                                 (302, "part of it may have completed")):
            error = urllib.error.HTTPError("http://unit.invalid", status, "private-message",
                                           {}, io.BytesIO(TOKEN.encode()))
            with mock.patch.object(opener, "open", side_effect=error):
                out = picture("face")
                check(f"R16q HTTP {status}: safe bounded response",
                      expected in out and TOKEN not in out and "private-message" not in out)

        class Exploding(io.BytesIO):
            def read(self, *args):      # an error body that cannot be read
                raise OSError("body-read-private-sentinel")

        error = urllib.error.HTTPError("http://unit.invalid", 401, "private-message",
                                       {}, Exploding())
        with mock.patch.object(opener, "open", side_effect=error):
            out = picture("face")
            check("R16q' an unreadable error body keeps the status mapping "
                  "(guarded read, like the other three tools)",
                  out == NOT_SET_UP and "body-read-private-sentinel" not in out,
                  f"got={out!r}")
        with (images / "exact.png").open("wb") as f:
            f.truncate(8 * 1024 * 1024)
        captured.clear()
        reply(outcome="shown")
        out = picture("exact.png")
        check("R16r exactly 8 MiB is accepted without truncating bytes",
              "showing your picture" in out and len(captured) == 1
              and len(base64.b64decode(json.loads(captured[0][0].data)["data_b64"]))
                  == 8 * 1024 * 1024)

        # The whole outcome vocabulary, with every other field canary-loaded.
        shown_codes = ("shown", "shown_kept", "shown_not_kept",
                       "face", "face_forgot", "face_not_forgotten")
        refused_codes = ("refused_not_image", "refused_too_big",
                         "refused_convert", "refused_pictures_off")
        sentences: dict[str, str] = {}
        for code in shown_codes + refused_codes + ("not_confirmed",):
            reply(outcome=code)
            out = picture("face", True)
            sentences[code] = out
            check(f"R16s outcome {code}: one static sentence; only a refusal "
                  "says nothing happened, only not_confirmed leaves it open",
                  bool(out) and canary not in out and TOKEN not in out
                  and "sample.png" not in out
                  and not out.lstrip().startswith(("{", "["))
                  and ("nothing was sent" in out) == (code in refused_codes)
                  and ("may still have completed" in out) == (code == "not_confirmed"),
                  f"got={out!r}")
        check("R16s' every outcome code has its own distinct sentence",
              len(set(sentences.values())) == len(sentences),
              f"sentences={sentences}")
        check("R16s'' no outcome sends the being to look at a screen it cannot see",
              not any("check its screen" in s.lower() for s in sentences.values()))

        reply(ok=False, state="not_assigned")      # outcome stays a canary
        out = picture("face")
        check("R16o a state-gate refusal still reads, with an unrecognisable "
              "outcome and a canary in every other field",
              "isn't assigned" in out and canary not in out and TOKEN not in out,
              f"got={out!r}")
        # A Robot Line that predates the outcome field: its ok:true on a 2xx
        # is the only success signal it has, and must still read as success.
        for label, name, keep, expect, absent in (
                ("shows a picture", "sample.png", False,
                 "showing your picture", "resting picture now"),
                ("shows and keeps one", "sample.png", True,
                 "resting picture now", None),
                ("returns to the face", "face", False, "face again", "forgotten"),
                ("faces and forgets", "face", True, "has been forgotten", None)):
            response.clear()
            response.update({"ok": True, "said": canary, "robot": canary,
                             "state": "idle"})
            out = picture(name, keep)
            check(f"R16o'' an old host with no outcome field {label}: still "
                  "read as success, with none of its words in the sentence",
                  expect in out and "didn't say what happened" not in out
                  and canary not in out and TOKEN not in out
                  and (absent is None or absent not in out), f"got={out!r}")
        for label, body in (
                ("an outcome code this tool doesn't know (a newer host)",
                 {"ok": True, "said": canary, "state": "idle", "outcome": canary}),
                ("an unknown outcome even with ok:true and a known state",
                 {"ok": True, "said": canary, "state": "offline", "outcome": "brand_new"}),
                ("ok:false carrying only a turn state",
                 {"ok": False, "said": canary, "state": "idle"})):
            response.clear()
            response.update(body)
            out = picture("face", True)
            check(f"R16o' {label}: never read as success — the state if it has "
                  "one, otherwise honest uncertainty",
                  ("didn't say what happened" in out or "asleep or offline" in out)
                  and canary not in out and TOKEN not in out
                  and "face again" not in out and "forgotten" not in out,
                  f"got={out!r}")
        error = urllib.error.HTTPError(
            "http://unit.invalid", 500, "private-message", {},
            io.BytesIO(json.dumps({"ok": True, "said": canary,
                                   "state": "idle"}).encode()))
        with mock.patch.object(opener, "open", side_effect=error):
            out = picture("face", True)
            check("R16o''' ok:true on a NON-2xx reply is not success either",
                  "didn't say what happened" in out and canary not in out
                  and "face again" not in out, f"got={out!r}")
        with mock.patch.object(opener, "open",
                               return_value=Reply(b"not json " + canary.encode())):
            out = picture("face")
            check("R16p a malformed reply cannot leak text",
                  canary not in out and TOKEN not in out
                  and "didn't say what happened" in out, f"got={out!r}")


if __name__ == "__main__":
    raise SystemExit(main())
