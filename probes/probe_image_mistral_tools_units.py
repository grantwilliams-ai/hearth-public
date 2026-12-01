#!/usr/bin/env python3
"""Hermetic units for the Mistral image tools (the `image_mistral` group).

scripts/register_image_mistral_tools.py holds the hosted Mistral pair. They
are rendered with the REAL render_source (the per-being Images path baked in),
repointed at a tmp Images dir, exec'd, and aimed at an IN-PROCESS FAKE
api.mistral.ai through the test-only HEARTH_MISTRAL_TEST_URL door. The fake's
shapes are the ones the lead live-verified on 2026-09-20, including the trap
that the provider labelled a JPEG `png`.

  M01 shape — one self-contained top-level def per tool, the being name baked
      into the source, no repo imports, zero coupling to the conversation
      (ingress H03a) and exactly one hosted address (ingress H03c)
  M02 no key — zero spend and zero network; the refusal names the free local
      tool
  M03 describe happy path — exact method, path, Bearer header and body, the
      image_url given as a plain data-URL STRING, and a saved record in the
      house format (Backend: mistral)
  M04 the documented list-of-chunks content form is read too
  M05 an unrecognised answer shape is said plainly, never crashed on
  M06 a saved description is returned with no key and no network
  M07 the describer's OWN 50/day ledger — reserved BEFORE dispatch, refused at
      the cap naming the free local tool, and never the Google describer's file
  M08 HTTP 401 / 429 / 500 each become one plain sentence, and the attempt
      stays counted (a provider may already have billed it)
  M09 a timeout AFTER dispatch returns the uncertain copy, sends nothing a
      second time, and keeps the reservation
  M10 the key never appears in anything a being reads or anything written to
      the Images folder
  M11 the test door is loopback-only — any other shape is ignored and the real
      hosted address is used
  M12 the describe prompt is word for word the one the other describers send
  M13 the 12 MiB input cap refuses before spending
  M14 a picture replaced while the model was looking is not written beside
  M15 make happy path — two requests to ONE host for one picture, the
      live-verified conversation body, provenance written BEFORE the picture,
      and the provider's copy tidied away afterwards
  M16 ONLY the sniffed bytes choose the extension: the live trap where the
      provider labelled a JPEG `png` saves a .jpg, and anything that is not a
      PNG/JPEG/WebP is refused rather than stored under a made-up name
  M17 the maker spends from the SHARED 20/day ledger — one reservation for
      the whole two-request call, durable before dispatch, cross-tool proven
      against a count the OpenAI and Google makers left behind
  M18 a text-only answer hands the being the model's own words, bounded and
      stripped of control characters
  M19 a file id that is not a plain name is refused before it reaches a URL
  M20 the 20 MiB download ceiling, and an empty file
  M21 a picture that cannot be collected is its own plain sentence, distinct
      from "the service didn't answer"
  M28 the maker creates nothing until it has checked where: a linked or
      missing home refuses with nothing made at the far end, a file or link
      where the Images folder belongs refuses untouched, and a real home
      still gets its room made by name against the home's own descriptor
  M27 the total deadline is ENFORCED, not merely consulted: a provider that
      never sends headers, or that sends a chunk and then stalls, is waited
      out on one clock shared by both of the maker's legs; the cleanup
      DELETE is bounded, body-less, and skipped when the clock is nearly out
  M26 ledger parity with the other makers: the day is decided only once the
      lock is HELD, a date that is not a real canonical day (or is in the
      future) fails closed instead of granting a fresh allowance, and the
      directory entry is fsynced before dispatch
  M24 an over-full room never costs a being a look at a named picture: the
      same bounded-scan semantics as the other two describers — a direct,
      filename-bound saved answer still opens, an unfinished scan treats
      legacy ownership as ambiguous, and only a NEW saved answer gives way

HERMETIC + SAFE: the fake binds 127.0.0.1 on an ephemeral port in this
process; the key is a per-run sentinel; nothing under /mnt/vault is read or
written; no Letta, no docker, no services, no provider.

Run:  .venv/bin/python probes/probe_image_mistral_tools_units.py
"""
from __future__ import annotations

import ast
import base64
import datetime
import hashlib
import http.server
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import threading
import time
import types
import uuid
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "scripts"))

sys.modules.setdefault("config", types.ModuleType("config"))

import httpx  # noqa: E402
import register_image_mistral_tools as rim  # noqa: E402
import register_image_tools as rit  # noqa: E402

_fails = 0

BEING = "probe-being"
IDENT = "probe_being"
REAL_IMAGES = f"/mnt/vault/beings/{BEING}/Images"
# A per-run sentinel standing in for MISTRAL_API_KEY. The real value is never
# read by this probe, and this one never leaves the process.
CANARY = "sentinel-mistral-" + uuid.uuid4().hex
DESCRIBE_LEDGER = ".image_mistral_describe_spend.json"
GOOGLE_DESCRIBE_LEDGER = ".image_describe_spend.json"
MAKER_LEDGER = ".image_spend.json"
PNG = b"\x89PNG\r\n\x1a\n" + b"synthetic fixture"
# The live trap: the provider called this a "png". It is a JPEG.
JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"synthetic fixture" + b"\xff\xd9"
WEBP = b"RIFF\x24\x00\x00\x00WEBPVP8 synthetic fixture"
FILE_ID = "file_probe_9wQx-2"
DESCRIPTION = "A blue square with a small orange triangle."
BASE_PROMPT = (
    "Describe only what is clearly visible in this image: "
    "composition, subjects, colors, mood, style, and any readable "
    "text. Do not add, infer, or guess objects that are not present; "
    "if something is unclear, say so rather than resolving it."
)
# Everything a being was handed, so M10 can scan the lot in one place.
REPLIES: list[str] = []
# The tool's real ceiling, shortened so a stall can be waited out in a unit.
# Substituting THIS rather than an httpx phase timeout is the point: the
# deadline is what has to hold, whatever the phases do.
CLOCK = "overall_deadline = time.monotonic() + 150.0"
SHORT_CLOCK = (CLOCK, "overall_deadline = time.monotonic() + 1.5", 1)


def check(label: str, cond: bool, detail: str = "") -> None:
    global _fails
    if not cond:
        _fails += 1
    print(f"  {'PASS' if cond else 'FAIL'}  {label}"
          + (f"  — {detail}" if detail and not cond else ""))


# ── the fake api.mistral.ai ─────────────────────────────────────────────────

class FakeMistral:
    """In-process stand-in for the provider. `set(path, status, body, delay)`
    programmes one route; `body` is a dict (sent as JSON) or raw bytes.
    `on_request` runs inside the handler, so a test can change the world
    while the tool is still waiting for its answer."""

    def __init__(self):
        self.calls: list[dict] = []
        self.lock = threading.Lock()
        self.routes: dict[str, tuple] = {}
        self.on_request = None
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def _serve(self, method: str) -> None:
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n else b""
                try:
                    parsed = json.loads(raw.decode("utf-8"))
                except ValueError:
                    parsed = None
                with fake.lock:
                    fake.calls.append({
                        "method": method, "path": self.path,
                        "auth": self.headers.get("Authorization"),
                        "ctype": self.headers.get("Content-Type"),
                        "json": parsed, "raw_len": len(raw),
                    })
                    route = fake.routes.get(self.path)
                    hook = fake.on_request
                if hook is not None:
                    hook(method, self.path)
                status, payload, delay, trickle = route or (
                    404, {"error": "no route"}, 0.0, 0.0)
                if delay:
                    time.sleep(delay)
                if isinstance(payload, (bytes, bytearray)):
                    data, ctype = bytes(payload), "application/octet-stream"
                else:
                    data = json.dumps(payload).encode("utf-8")
                    ctype = "application/json"
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    if trickle:
                        half = max(1, len(data) // 2)
                        self.wfile.write(data[:half])
                        self.wfile.flush()
                        time.sleep(trickle)
                        self.wfile.write(data[half:])
                    else:
                        self.wfile.write(data)
                except OSError:
                    pass   # the client already gave up (the timeout case)

            def do_POST(self):    # noqa: N802
                self._serve("POST")

            def do_GET(self):     # noqa: N802
                self._serve("GET")

            def do_DELETE(self):  # noqa: N802
                self._serve("DELETE")

            def log_message(self, *args):   # quiet
                pass

        class Server(http.server.ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, request, client_address):   # quiet
                pass

        self.server = Server(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def set(self, path: str, status: int, body, delay: float = 0.0,
            trickle: float = 0.0) -> None:
        """`delay` stalls BEFORE the response line — the client is left
        waiting for headers, which no chunk loop can ever notice. `trickle`
        sends headers and half the body, then stalls: the shape that re-arms
        httpx's read timeout and used to buy another two minutes."""
        with self.lock:
            self.routes[path] = (status, body, delay, trickle)

    def reset(self) -> None:
        with self.lock:
            self.calls.clear()
            self.on_request = None

    def seen(self) -> list[dict]:
        with self.lock:
            return list(self.calls)

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def chat_reply(content) -> dict:
    """The live-verified /v1/chat/completions envelope."""
    return {"id": "cmpl-probe", "model": "mistral-medium-latest",
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": content}}]}


def conversation_reply(file_id: str = FILE_ID, file_type: str = "png",
                       text: str = "Here is the picture you asked for.",
                       with_file: bool = True) -> dict:
    """The live-verified /v1/conversations envelope: a tool.execution entry
    whose content is null, then a message.output entry whose content is a
    LIST holding a text chunk and a tool_file chunk."""
    content: list = [{"type": "text", "text": text}]
    if with_file:
        content.append({"type": "tool_file", "tool": "image_generation",
                        "file_name": "image_generated_0",
                        "file_type": file_type, "file_id": file_id})
    return {
        "object": "conversation.response",
        "conversation_id": "conv_probe",
        "outputs": [
            {"object": "entry", "type": "tool.execution",
             "name": "image_generation", "content": None},
            {"object": "entry", "type": "message.output",
             "role": "assistant", "content": content},
        ],
        "usage": {"connectors": {"image_generation": 1}},
    }


# ── rendering ───────────────────────────────────────────────────────────────

PIC_PATH = ("/images/example/0000/0000/image.jpg"
            "?se=2000-01-01T00%3A00%3A00Z&sp=r&sig=FAKE")


def url_conversation_reply(address: str, text: str = "Here is your image:",
                           with_info: bool = True,
                           with_link: bool = True) -> dict:
    """The shape live-captured 2026-11-02 (after a resident's first picture came
    back as words): NO tool_file chunk. The tool.execution entry carries the
    picture's address as `info.result` (a JSON STRING holding {"url": ...})
    and the message content is a plain STRING ending in a markdown image link
    to the same address."""
    first = {"object": "entry", "type": "tool.execution",
             "name": "image_generation", "function": "generate_image",
             "arguments": "{\"prompt\": \"a lighthouse\"}"}
    if with_info:
        first["info"] = {"result": json.dumps({"url": address})}
    body = text + (f"\n\n![A lighthouse]({address})" if with_link else "")
    return {
        "object": "conversation.response",
        "conversation_id": "conv_probe",
        "outputs": [first,
                    {"object": "entry", "type": "message.output",
                     "role": "assistant", "content": body}],
        "usage": {"connectors": {"image_generation": 1}},
    }


def load_tool(func, images_dir: Path, replace: tuple = ()):
    """Render a tool template with the REAL render_source and exec it.

    Byte-identical to what a being would run, except the Images path (pointed
    at a tmp dir) and any explicitly named substitution. Each substitution
    states how many times it must match, so a rewritten body cannot silently
    skip a test — or, in the maker's case, leave one of its two requests
    still on the real ceiling.
    """
    src = rim.render_source(func, BEING, IDENT)
    if REAL_IMAGES not in src:
        raise AssertionError(f"expected {REAL_IMAGES!r} in rendered {func.__name__}")
    src = src.replace(REAL_IMAGES, str(images_dir))
    for old, new, expected in replace:
        if src.count(old) != expected:
            raise AssertionError(
                f"{old!r} appears {src.count(old)} times in {func.__name__}, "
                f"expected {expected}")
        src = src.replace(old, new)
    ns: dict = {}
    exec(compile(src, f"<rendered {func.__name__}>", "exec"), ns)
    return ns[f"{func.__name__}_{IDENT}"]


def load_image_tool(func, images_dir: Path):
    """The same, for a template that lives in the ORIGINAL image registrar
    (used to prove the saved record format is genuinely shared)."""
    src = rit.render_source(func, BEING, IDENT)
    src = src.replace(REAL_IMAGES, str(images_dir))
    ns: dict = {}
    exec(compile(src, f"<rendered {func.__name__}>", "exec"), ns)
    return ns[f"{func.__name__}_{IDENT}"]


def describe(tool, *args, **kwargs) -> str:
    out = tool(*args, **kwargs)
    REPLIES.append(out)
    return out


def base_prompt_of(src: str) -> str:
    """The `base_prompt` a describer actually sends.

    It is written as adjacent string literals across several lines, so the
    prompt cannot be compared as a substring of the source — it has to be
    read back off the assignment.
    """
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "base_prompt"
                for t in node.targets):
            try:
                return ast.literal_eval(node.value)
            except ValueError:
                return ""
    return ""


def read_json(path: Path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def today() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")


def fresh(root: Path, name: str, image: bytes = PNG) -> Path:
    """A tmp Images folder holding one picture."""
    images = root / name / "Images"
    images.mkdir(parents=True)
    (images / "sample.png").write_bytes(image)
    return images


# ── M01 — shape ─────────────────────────────────────────────────────────────

def shape_checks() -> None:
    print()
    print("M01 — self-contained bodies, baked identity, one hosted address")
    coupling = ("import letta", "letta_client", "Letta(", "messages.create",
                "agent_id")
    for func in rim.TOOL_FUNCS:
        src = rim.render_source(func, "hearth-probe-mistral", "hearth_probe_mistral")
        tree = ast.parse(src)
        # PROVEN against the installed Letta 0.16.8: a tool's name and JSON
        # schema come from the LAST function definition found ANYWHERE in the
        # submitted source — the walk descends into nested scopes. A body
        # holding a nested `def worker():` is rejected outright when that def
        # has no docstring, and, far worse, registers SILENTLY as a
        # parameterless tool named `worker` when it has one, replacing the
        # being's tool with a broken one. So: exactly one def in the whole
        # rendered source, and no class either. Lambdas are fine, and a
        # worker that must run on a thread is an exec'd source STRING.
        defs = [n for n in ast.walk(tree)
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
        classes = [n.name for n in ast.walk(tree)
                   if isinstance(n, ast.ClassDef)]
        check(f"M01a {func.__name__} renders as exactly one function "
              "anywhere in its source — a nested def would take this tool's "
              "name and leave the being a parameterless stub",
              len(defs) == 1 and not classes,
              f"defs={[d.name for d in defs]} classes={classes}")
        check(f"M01b {func.__name__} is renamed for the being",
              defs and defs[0].name == f"{func.__name__}_hearth_probe_mistral")
        check(f"M01c {func.__name__} bakes the being name in, never takes it "
              "as an argument",
              "/mnt/vault/beings/hearth-probe-mistral/Images" in src
              and rim.BEING_PLACEHOLDER not in src)
        # Every import must live inside the body: the Letta sandbox has no
        # repo on its path, so a module-level or repo import is a dead tool.
        imports = [n for n in ast.walk(tree)
                   if isinstance(n, (ast.Import, ast.ImportFrom))]
        inside = [n for n in ast.walk(defs[0])
                  if isinstance(n, (ast.Import, ast.ImportFrom))]
        names = set()
        for node in imports:
            if isinstance(node, ast.Import):
                names.update(a.name.split(".")[0] for a in node.names)
            else:
                names.add((node.module or "").split(".")[0])
        # PIL is the one import that may be MISSING where the tool runs (it is
        # in today's Letta container, in no contract). So it is allowed only
        # under a try whose handler catches everything: without it the tool
        # must send the file as it is, never die on the import.
        guarded = set()
        for t in ast.walk(defs[0]):
            if isinstance(t, ast.Try) and any(
                    h.type is None or (isinstance(h.type, ast.Name)
                                       and h.type.id == "Exception")
                    for h in t.handlers):
                for stmt in t.body:
                    guarded.update(id(n) for n in ast.walk(stmt))
        optional_ok = all(
            id(n) in guarded for n in imports
            if "PIL" in ([a.name.split(".")[0] for a in n.names]
                         if isinstance(n, ast.Import)
                         else [(n.module or "").split(".")[0]]))
        check(f"M01d {func.__name__} imports only inside the body, and only "
              "stdlib plus httpx (PIL only under a catch-all try)",
              len(imports) == len(inside) and optional_ok
              and names <= {"base64", "datetime", "fcntl", "hashlib", "io",
                            "json", "os", "pathlib", "re", "secrets", "stat",
                            "threading", "time", "unicodedata", "httpx",
                            "PIL"},
              f"imports={sorted(names)}")
        check(f"M01e {func.__name__} keeps zero coupling to the conversation "
              "(ingress H03a)",
              not [term for term in coupling if term in src])
        hosts = re.findall(r"https?://[^\s\"']+", src)
        offsite = [h for h in hosts if not h.startswith("https://api.mistral.ai")
                   and not h.startswith("http://127.0.0.1:")]
        check(f"M01f {func.__name__} talks to one hosted address only, the "
              "other being the loopback test door (ingress H03c)",
              hosts and not offsite, f"offsite={offsite}")
        check(f"M01g {func.__name__} never renders the key into its source",
              "MISTRAL_API_KEY" in src
              and 'os.environ.get("MISTRAL_API_KEY"' in src)

    # A mirror of the house probe's S20b for this group. The image tools are
    # separate opt-ins on purpose: a being may carry the Mistral pair and
    # nothing else, so a refusal that says "use image_generate_comfyui" sends
    # it after a tool it was never given. Naming another group's tool is fine
    # — OFFERING it is the whole point — but only ever inside an "if you
    # carry" condition. Docstrings are exempt, as they are in the house check.
    own = {f.__name__ for f in rim.TOOL_FUNCS}
    # Built from the REAL tool names, longest first, exactly as the house
    # check does — a loose `image_[a-z_]+` pattern would trip over ledger
    # filenames and the provider's own `image_url` / `image_generation`
    # fields, none of which are tools a being could be sent to.
    foreign = {f.__name__ for f in rit.TOOL_FUNCS + rit.FILE_TOOL_FUNCS}
    tool_word = re.compile(
        r"\b(" + "|".join(sorted(foreign | own, key=len, reverse=True)) + r")\b")
    for func in rim.TOOL_FUNCS:
        tree = ast.parse(rim.render_source(func, BEING, IDENT))
        doc = ast.get_docstring(tree.body[0], clean=False)
        # An f-string's pieces are Constants of their own, so they are
        # gathered as one joined text and then excluded individually —
        # otherwise a sentence split across a {spent} would never be seen
        # whole and its condition could be missed.
        inside = {id(part) for n in ast.walk(tree)
                  if isinstance(n, ast.JoinedStr) for part in n.values}
        texts = ["".join(part.value for part in n.values
                         if isinstance(part, ast.Constant)
                         and isinstance(part.value, str))
                 for n in ast.walk(tree) if isinstance(n, ast.JoinedStr)]
        texts += [n.value for n in ast.walk(tree)
                  if isinstance(n, ast.Constant) and isinstance(n.value, str)
                  and id(n) not in inside and n.value != doc]
        assuming = [text[:70] for text in texts
                    if {m for m in tool_word.findall(text)} - own
                    and "if you carry" not in text.lower()]
        check(f"M01i {func.__name__}: a tool from another group is only ever "
              "offered (\"if you carry …\"), never assumed",
              not assuming, f"assuming={assuming}")

    check("M01h the group's tools are exactly the ones the lead will wire",
          {f.__name__ for f in rim.TOOL_FUNCS} <= {"image_describe_mistral",
                                                   "image_generate_mistral"},
          f"got={sorted(f.__name__ for f in rim.TOOL_FUNCS)}")
    house = {base_prompt_of(rit.render_source(f, BEING, IDENT))
             for f in (rit.image_describe, rit.image_describe_google)}
    mine = base_prompt_of(rim.render_source(rim.image_describe_mistral,
                                            BEING, IDENT))
    check("M12 the describe prompt is word for word the one the local and "
          "Google describers send",
          house == {BASE_PROMPT} and mine == BASE_PROMPT,
          f"house={house} mine={mine!r}")


# ── the describer ───────────────────────────────────────────────────────────

def describe_checks(root: Path, fake: FakeMistral) -> None:
    chat_path = "/v1/chat/completions"

    print()
    print("M02 — no key: nothing sent, nothing spent")
    images = fresh(root, "nokey")
    fake.reset()
    tool = load_tool(rim.image_describe_mistral, images)
    out = describe(tool, "sample.png")
    check("M02a the refusal is plain and names the free local tool",
          out.startswith("Error:") and "image_describe" in out
          and "nothing was spent" in out, f"got={out[:120]!r}")
    check("M02b no request left the tool",
          fake.seen() == [], f"calls={fake.seen()}")
    check("M02c no ledger was written",
          not (images / DESCRIBE_LEDGER).exists())

    print()
    print("M03 — the happy path, and the record the house already reads")
    images = fresh(root, "happy")
    fake.reset()
    fake.set(chat_path, 200, chat_reply(DESCRIPTION))
    tool = load_tool(rim.image_describe_mistral, images)
    with mock.patch.dict(os.environ, {"MISTRAL_API_KEY": CANARY,
                                      "HEARTH_MISTRAL_TEST_URL": fake.url}):
        out = describe(tool, "sample.png")
    seen = fake.seen()
    call = seen[0] if seen else {}
    body = call.get("json") or {}
    content = ((body.get("messages") or [{}])[0].get("content") or [])
    data_url = content[1].get("image_url") if len(content) > 1 else None
    check("M03a exactly one POST to /v1/chat/completions with the Bearer key",
          len(seen) == 1 and call.get("method") == "POST"
          and call.get("path") == chat_path
          and call.get("auth") == f"Bearer {CANARY}"
          and call.get("ctype") == "application/json",
          f"seen={[(c['method'], c['path']) for c in seen]}")
    check("M03b the body is the live-verified shape: model, a 2048 ceiling, "
          "one user message, text then image",
          body.get("model") == "mistral-medium-latest"
          and body.get("max_tokens") == 2048
          and len(body.get("messages") or []) == 1
          and (body.get("messages") or [{}])[0].get("role") == "user"
          and len(content) == 2
          and content[0] == {"type": "text", "text": BASE_PROMPT}
          and content[1].get("type") == "image_url",
          f"body={json.dumps(body)[:200]}")
    check("M03c image_url is a plain data-URL STRING carrying the real bytes",
          isinstance(data_url, str)
          and data_url.startswith("data:image/png;base64,")
          and base64.b64decode(data_url.split(",", 1)[1]) == PNG,
          f"image_url={str(data_url)[:60]!r}")
    record = images / "sample.png.description.md"
    text = record.read_text() if record.is_file() else ""
    check("M03d the answer comes back and is saved in the house record format",
          DESCRIPTION in out and "Saved as:" in out
          and "**Backend:** mistral\n" in text
          and "**Model:** mistral-medium-latest\n" in text
          and "**Filename:** sample.png\n" in text
          and f"**Source SHA-256:** {hashlib.sha256(PNG).hexdigest()}\n" in text
          and "**Timestamp:**" in text and DESCRIPTION in text,
          f"record={text[:160]!r}")
    check("M03e the shared 20/day maker ledger is untouched by a description",
          not (images / MAKER_LEDGER).exists())

    # M03u — a picture stored sideways is stood up before it goes out. The
    # provider ignores the orientation note a phone writes (measured
    # 2026-09-20). The imaging library lives in the Letta container, not in
    # this venv, so a stand-in is planted. It is a truthful one: the turned
    # picture is a DIFFERENT object with its own bytes, so a body that forgot
    # to turn it would send "ASIS", and it notes what the budget file held at
    # the moment the picture was opened.
    import types as _types
    opened_at: dict = {}

    def _fake_pil(orientation: int, fmt: str, frames: int = 1):
        class _Pic:
            def __init__(self, tag):
                self.size, self.format, self.tag = (3000, 4000), fmt, tag
                self.n_frames = frames
                self.info = {"exif": b"II*"}

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def getexif(self):
                return {0x0112: orientation}

            def convert(self, mode):
                return self

            def save(self, out, format=None, quality=None, compress_level=None):
                out.write(self.tag.encode() + b":" + format.encode())

        image_mod = _types.ModuleType("PIL.Image")

        def _open(stream):
            ledger_file = images / DESCRIBE_LEDGER
            opened_at["ledger"] = (ledger_file.read_text()
                                   if ledger_file.exists() else None)
            return _Pic("ASIS")
        image_mod.open = _open
        ops_mod = _types.ModuleType("PIL.ImageOps")
        ops_mod.exif_transpose = lambda pic: _Pic("UPRIGHT")
        pil = _types.ModuleType("PIL")
        pil.Image, pil.ImageOps = image_mod, ops_mod
        return {"PIL": pil, "PIL.Image": image_mod, "PIL.ImageOps": ops_mod}

    for label, orientation, fmt, frames, want_prefix, want_bytes, want_note in (
        ("a sideways JPEG goes out upright, labelled as the JPEG it now is",
         6, "JPEG", 1, "data:image/jpeg;base64,", b"UPRIGHT:JPEG", True),
        ("a sideways PNG goes out upright, labelled as a PNG",
         8, "PNG", 1, "data:image/png;base64,", b"UPRIGHT:PNG", True),
        ("an upright picture goes out exactly as the file is",
         1, "PNG", 1, "data:image/png;base64,", PNG, False),
        ("an animation goes out exactly as the file is",
         6, "PNG", 9, "data:image/png;base64,", PNG, False),
    ):
        before = len(fake.seen())
        ledger_before = ((images / DESCRIBE_LEDGER).read_text()
                         if (images / DESCRIBE_LEDGER).exists() else None)
        with mock.patch.dict(os.environ, {"MISTRAL_API_KEY": CANARY,
                                          "HEARTH_MISTRAL_TEST_URL": fake.url}), \
                mock.patch.dict(sys.modules, _fake_pil(orientation, fmt, frames)):
            tool("sample.png", overwrite=True)
        sent = (fake.seen()[before:] or [{}])[-1].get("json") or {}
        sent_url = (((sent.get("messages") or [{}])[0].get("content") or [{}, {}])[1]
                    .get("image_url") or "")
        saved = (images / "sample.png.description.md").read_text()
        check(f"M03u {label}",
              sent_url.startswith(want_prefix)
              and base64.b64decode(sent_url.split(",", 1)[1]) == want_bytes
              and ("**Seen as:** turned upright" in saved) is want_note
              and f"**Source SHA-256:** {hashlib.sha256(PNG).hexdigest()}" in saved,
              f"image_url={sent_url[:48]!r}")
        check(f"M03u …and the picture was prepared BEFORE the look was reserved ({fmt}/{orientation})",
              opened_at.get("ledger") == ledger_before
              and (images / DESCRIBE_LEDGER).read_text() != ledger_before,
              f"at_open={opened_at.get('ledger')!r} before={ledger_before!r}")
    # The record format is only worth having if the catalogue already reads
    # it; image_list belongs to the other registrar and gets no change.
    listing = load_image_tool(rit.image_list, images)(query="orange triangle")
    check("M03f image_list finds and excerpts the Mistral record with no "
          "change of its own",
          "sample.png" in listing and "total matching 1" in listing
          and "Saved description:" in listing, f"listing={listing[:160]!r}")

    print()
    print("M04/M05 — the other answer shapes")
    images = fresh(root, "chunks")
    fake.reset()
    fake.set(chat_path, 200, chat_reply(
        [{"type": "text", "text": DESCRIPTION},
         {"type": "reference", "reference_ids": [1]},
         {"type": "text", "text": "The triangle sits lower right."}]))
    tool = load_tool(rim.image_describe_mistral, images)
    with mock.patch.dict(os.environ, {"MISTRAL_API_KEY": CANARY,
                                      "HEARTH_MISTRAL_TEST_URL": fake.url}):
        out = describe(tool, "sample.png")
    check("M04a a list of chunks is read, text chunks only, in order",
          DESCRIPTION in out and "lower right" in out
          and "reference_ids" not in out, f"got={out[:160]!r}")
    for label, payload in (
        ("a content object nobody documented", chat_reply({"parts": ["hi"]})),
        ("no choices at all", {"id": "cmpl-probe"}),
        ("choices that are not a list", {"choices": "surprise"}),
    ):
        images = fresh(root, "odd-" + label.split()[1])
        fake.reset()
        fake.set(chat_path, 200, payload)
        tool = load_tool(rim.image_describe_mistral, images)
        with mock.patch.dict(os.environ, {"MISTRAL_API_KEY": CANARY,
                                          "HEARTH_MISTRAL_TEST_URL": fake.url}):
            out = describe(tool, "sample.png")
        check(f"M05 {label} is said plainly, with no crash and nothing saved",
              out.startswith("Error:") and "form I don't understand" in out
              and not list(images.glob("*.description*.md")),
              f"got={out[:120]!r}")

    print()
    print("M06 — a saved description needs neither key nor network")
    images = fresh(root, "cache")
    fake.reset()
    fake.set(chat_path, 200, chat_reply(DESCRIPTION))
    tool = load_tool(rim.image_describe_mistral, images)
    with mock.patch.dict(os.environ, {"MISTRAL_API_KEY": CANARY,
                                      "HEARTH_MISTRAL_TEST_URL": fake.url}):
        describe(tool, "sample.png")
    first = len(fake.seen())
    spent_before = read_json(images / DESCRIBE_LEDGER)
    out = describe(tool, "sample.png")          # no key in the environment now
    check("M06a the saved answer comes back with the hash verified",
          "hash verified" in out and DESCRIPTION in out, f"got={out[:120]!r}")
    check("M06b nothing was sent and nothing more was spent",
          len(fake.seen()) == first
          and read_json(images / DESCRIBE_LEDGER) == spent_before,
          f"calls={len(fake.seen())} ledger={read_json(images / DESCRIBE_LEDGER)}")

    print()
    print("M07 — the describer's OWN 50/day fence, reserved before dispatch")
    images = fresh(root, "fence")
    fake.reset()
    fake.set(chat_path, 200, chat_reply(DESCRIPTION))
    at_dispatch: list = []
    fake.on_request = lambda method, path: at_dispatch.append(
        read_json(images / DESCRIBE_LEDGER))
    (images / DESCRIBE_LEDGER).write_text(
        json.dumps({"date": today(), "count": 49}))
    tool = load_tool(rim.image_describe_mistral, images)
    with mock.patch.dict(os.environ, {"MISTRAL_API_KEY": CANARY,
                                      "HEARTH_MISTRAL_TEST_URL": fake.url}):
        describe(tool, "sample.png")
    check("M07a the 50th look is reserved on disk BEFORE one byte goes out",
          at_dispatch == [{"date": today(), "count": 50}],
          f"at_dispatch={at_dispatch}")
    fake.reset()
    with mock.patch.dict(os.environ, {"MISTRAL_API_KEY": CANARY,
                                      "HEARTH_MISTRAL_TEST_URL": fake.url}):
        out = describe(tool, "sample.png", focus="What is in the corner?")
    check("M07b the 51st is refused, names the free local tool, and sends "
          "nothing",
          out.startswith("Error:") and "daily limit" in out
          and "image_describe tool" in out and fake.seen() == [],
          f"got={out[:140]!r}")
    check("M07c the cap did not move the count past fifty",
          read_json(images / DESCRIBE_LEDGER) == {"date": today(), "count": 50},
          f"ledger={read_json(images / DESCRIBE_LEDGER)}")
    check("M07d the Google describer's ledger was never touched",
          not (images / GOOGLE_DESCRIBE_LEDGER).exists())
    # A full Google ledger must not close the Mistral door: different
    # accounts, different budgets.
    images = fresh(root, "otherledger")
    (images / GOOGLE_DESCRIBE_LEDGER).write_text(
        json.dumps({"date": today(), "count": 50}))
    fake.reset()
    fake.set(chat_path, 200, chat_reply(DESCRIPTION))
    tool = load_tool(rim.image_describe_mistral, images)
    with mock.patch.dict(os.environ, {"MISTRAL_API_KEY": CANARY,
                                      "HEARTH_MISTRAL_TEST_URL": fake.url}):
        out = describe(tool, "sample.png")
    check("M07e a spent Google budget does not close the Mistral door",
          "Saved as:" in out and len(fake.seen()) == 1,
          f"got={out[:120]!r}")

    print()
    print("M08 — every provider refusal is one plain sentence, still counted")
    for status in (401, 429, 500):
        images = fresh(root, f"http{status}")
        fake.reset()
        fake.set(chat_path, status, {"error": {"message": "nope"}})
        tool = load_tool(rim.image_describe_mistral, images)
        with mock.patch.dict(os.environ, {"MISTRAL_API_KEY": CANARY,
                                          "HEARTH_MISTRAL_TEST_URL": fake.url}):
            out = describe(tool, "sample.png")
        # Word for word the Google describer's sentence: one line, the status
        # and nothing else — no URL, no provider prose, no exception class.
        check(f"M08a HTTP {status} becomes one plain sentence with no "
              "internals in it",
              out == f"Error from vision backend (HTTP {status}).",
              f"got={out!r}")
        check(f"M08b HTTP {status} sent exactly once — never retried",
              len(fake.seen()) == 1, f"calls={len(fake.seen())}")
        check(f"M08c HTTP {status} keeps the attempt counted (the provider "
              "may already have billed it)",
              read_json(images / DESCRIBE_LEDGER) == {"date": today(), "count": 1},
              f"ledger={read_json(images / DESCRIBE_LEDGER)}")

    print()
    print("M09 — a slow answer AFTER dispatch is uncertain, never re-sent")
    images = fresh(root, "slow")
    fake.reset()
    fake.set(chat_path, 200, chat_reply(DESCRIPTION), delay=4.0)
    tool = load_tool(rim.image_describe_mistral, images, replace=(SHORT_CLOCK,))
    with mock.patch.dict(os.environ, {"MISTRAL_API_KEY": CANARY,
                                      "HEARTH_MISTRAL_TEST_URL": fake.url}):
        out = describe(tool, "sample.png")
    check("M09a the being is told plainly that it may have been counted",
          out.startswith("Error:") and "didn't answer in time" in out
          and "image_describe" in out, f"got={out[:160]!r}")
    check("M09b the request went out exactly once and was not repeated",
          len(fake.seen()) == 1, f"calls={len(fake.seen())}")
    check("M09c the reservation is kept, not refunded",
          read_json(images / DESCRIBE_LEDGER) == {"date": today(), "count": 1},
          f"ledger={read_json(images / DESCRIBE_LEDGER)}")
    check("M09d nothing was saved beside the picture",
          not list(images.glob("*.description*.md")))

    print()
    print("M13/M14 — the input cap, and a picture that changed while looking")
    images = root / "toobig" / "Images"
    images.mkdir(parents=True)
    (images / "sample.png").write_bytes(PNG + b"\x00" * (12 * 1024 * 1024))
    fake.reset()
    tool = load_tool(rim.image_describe_mistral, images)
    with mock.patch.dict(os.environ, {"MISTRAL_API_KEY": CANARY,
                                      "HEARTH_MISTRAL_TEST_URL": fake.url}):
        out = describe(tool, "sample.png")
    check("M13 an image over 12 MiB is refused before any spend or network",
          out.startswith("Error:") and "12 MiB" in out and fake.seen() == []
          and not (images / DESCRIBE_LEDGER).exists(), f"got={out[:120]!r}")

    images = fresh(root, "swapped")
    fake.reset()
    fake.set(chat_path, 200, chat_reply(DESCRIPTION))

    def swap(method, path):
        # The being's picture is replaced while the model is still looking.
        # Written aside and renamed over, never unlinked first: a freed inode
        # can be handed straight back, and then the swap the tool must notice
        # would be invisible to the probe as well.
        spare = images / "spare.png"
        spare.write_bytes(PNG + b"a different picture entirely")
        os.replace(spare, images / "sample.png")

    fake.on_request = swap
    tool = load_tool(rim.image_describe_mistral, images)
    with mock.patch.dict(os.environ, {"MISTRAL_API_KEY": CANARY,
                                      "HEARTH_MISTRAL_TEST_URL": fake.url}):
        out = describe(tool, "sample.png")
    fake.on_request = None
    check("M14 the answer is still handed over, but never filed beside a name "
          "that now holds a different picture",
          DESCRIPTION in out and "Not saved:" in out
          and not list(images.glob("*.description*.md")), f"got={out[:160]!r}")


def crowded_checks(root: Path, fake: FakeMistral) -> None:
    """M24 — the bounded scan the other two describers already use.

    A room past the outer bound used to refuse outright, which took a look at
    a NAMED picture away from a being for something it had not done. What has
    to hold instead: a saved answer bound to this filename still opens, a
    first general description still works, an unfinished count only stops a
    NEW focused answer, and nothing is ever tied to the wrong picture.
    """
    print()
    print("M24 — an over-full room, and what still works inside it")
    images = fresh(root, "crowded")
    chat_path = "/v1/chat/completions"
    fake.reset()
    fake.set(chat_path, 200, chat_reply(DESCRIPTION))
    tool = load_tool(rim.image_describe_mistral, images)
    with mock.patch.dict(os.environ, {"MISTRAL_API_KEY": CANARY,
                                      "HEARTH_MISTRAL_TEST_URL": fake.url}):
        describe(tool, "sample.png")
    # A stem-named record from before the full-filename era, plus a second
    # picture that could own it once the room is too big to check.
    (images / "sample.description.md").write_text("an old headerless note")
    (images / "sample").write_bytes(PNG)
    for index in range(20001):
        (images / f"entry-{index}").touch()
    ledger_before = read_json(images / DESCRIBE_LEDGER)
    fake.reset()
    with mock.patch.dict(os.environ, {"MISTRAL_API_KEY": CANARY,
                                      "HEARTH_MISTRAL_TEST_URL": fake.url}):
        out = describe(tool, "sample.png")
    check("M24a past the bound a record bound to this filename still opens, "
          "with no call and no spend",
          "hash verified" in out and DESCRIPTION in out and fake.seen() == []
          and read_json(images / DESCRIBE_LEDGER) == ledger_before,
          f"got={out[:140]!r}")
    check("M24b the old stem-named note is never handed over as this "
          "picture's — unknown ownership reads as ambiguous",
          "an old headerless note" not in out)
    fake.reset()
    with mock.patch.dict(os.environ, {"MISTRAL_API_KEY": CANARY,
                                      "HEARTH_MISTRAL_TEST_URL": fake.url}):
        out = describe(tool, "sample.png", focus="What is in the corner?")
    check("M24c only a NEW saved answer gives way, and it says so plainly "
          "before any key, spend or call",
          out.startswith("Error:") and "count through" in out
          and "nothing was sent or spent" in out
          and "if you carry the filing tools" in out and fake.seen() == []
          and read_json(images / DESCRIBE_LEDGER) == ledger_before,
          f"got={out[:200]!r}")
    # A picture with no record at all, in the same over-full room.
    (images / "newcomer.png").write_bytes(PNG + b"newcomer")
    fake.reset()
    fake.set(chat_path, 200, chat_reply("A newcomer, plainly described."))
    with mock.patch.dict(os.environ, {"MISTRAL_API_KEY": CANARY,
                                      "HEARTH_MISTRAL_TEST_URL": fake.url}):
        out = describe(tool, "newcomer.png")
    check("M24d a first general description of a picture still works in an "
          "over-full room",
          "Saved as:" in out and len(fake.seen()) == 1
          and (images / "newcomer.png.description.md").is_file(),
          f"got={out[:140]!r}")
    check("M24e the room is never refused for its size alone",
          "5000-file scan limit" not in out)


# ── the maker ───────────────────────────────────────────────────────────────

def arm_maker(fake: FakeMistral, *, file_type: str = "png",
              blob: bytes = JPEG, text: str = "Here is the picture you asked for.",
              with_file: bool = True, file_id: str = FILE_ID,
              conv_status: int = 200, dl_status: int = 200,
              delay: float = 0.0, trickle: float = 0.0,
              dl_delay: float = 0.0, dl_trickle: float = 0.0,
              del_delay: float = 0.0) -> None:
    fake.reset()
    fake.set("/v1/conversations", conv_status,
             conversation_reply(file_id, file_type, text, with_file),
             delay, trickle)
    fake.set(f"/v1/files/{file_id}/content", dl_status, blob,
             dl_delay, dl_trickle)
    fake.set(f"/v1/files/{file_id}", 200, {"id": file_id, "deleted": True},
             del_delay)


def generate_checks(root: Path, fake: FakeMistral) -> None:
    print()
    print("M15 — two requests, one picture, provenance first, then tidying up")
    images = root / "make" / "Images"
    images.mkdir(parents=True)
    arm_maker(fake)
    at_dispatch: list = []
    fake.on_request = lambda method, path: at_dispatch.append(
        (path, read_json(images / MAKER_LEDGER)))
    tool = load_tool(rim.image_generate_mistral, images)
    with mock.patch.dict(os.environ, {"MISTRAL_API_KEY": CANARY,
                                      "HEARTH_MISTRAL_TEST_URL": fake.url}):
        out = describe(tool, "a lighthouse at dusk", title="lighthouse")
    fake.on_request = None
    seen = fake.seen()
    body = seen[0].get("json") if seen else {}
    check("M15a the conversation is asked first, with the live-verified body",
          len(seen) >= 1 and seen[0]["method"] == "POST"
          and seen[0]["path"] == "/v1/conversations"
          and seen[0]["auth"] == f"Bearer {CANARY}"
          and body.get("model") == "mistral-medium-latest"
          and body.get("inputs") == "Generate an image: a lighthouse at dusk"
          and body.get("tools") == [{"type": "image_generation"}]
          and body.get("completion_args") == {"temperature": 0.3}
          and body.get("stream") is False and body.get("store") is False,
          f"body={json.dumps(body)[:200]}")
    check("M15b then the file is collected, then the provider's copy is "
          "tidied away — three requests, one host, in that order",
          [(c["method"], c["path"]) for c in seen] == [
              ("POST", "/v1/conversations"),
              ("GET", f"/v1/files/{FILE_ID}/content"),
              ("DELETE", f"/v1/files/{FILE_ID}")],
          f"seen={[(c['method'], c['path']) for c in seen]}")
    made = sorted(p.name for p in images.iterdir() if not p.name.startswith("."))
    picture = [n for n in made if n.endswith(".jpg")]
    base = picture[0][:-4] if picture else ""
    check("M15c three files are written together, named for the title",
          len(made) == 3 and picture
          and sorted(made) == sorted([f"{base}.jpg", f"{base}.meta.json",
                                      f"{base}.prompt.md"])
          and base.endswith("_lighthouse"), f"made={made}")
    meta = read_json(images / f"{base}.meta.json") or {}
    check("M15d the metadata records the backend, the model and the engine",
          meta.get("backend") == "mistral"
          and meta.get("model") == "mistral-medium-latest"
          and "image" in (meta.get("engine") or "").lower()
          and meta.get("prompt") == "a lighthouse at dusk"
          and meta.get("returned_mime") == "image/jpeg",
          f"meta={meta}")
    check("M15e the being is told plainly what was written, and what the "
          "model said alongside it",
          out.startswith("Image generated.") and f"{base}.jpg" in out
          and "Here is the picture" in out, f"got={out[:160]!r}")
    check("M15f the reservation was durable before the FIRST request, and "
          "the two-request call reserved exactly once",
          at_dispatch and at_dispatch[0] == (
              "/v1/conversations", {"date": today(), "count": 1})
          and read_json(images / MAKER_LEDGER) == {"date": today(), "count": 1},
          f"at_dispatch={at_dispatch} ledger={read_json(images / MAKER_LEDGER)}")
    # A picture that appeared before its story could lose that story to a
    # failed write; image_list and the Lounge both key off the image file.
    src = rim.render_source(rim.image_generate_mistral, BEING, IDENT)
    order = re.search(
        r"for target_name, blob in \(\s*\((\w+), \w+\),\s*\((\w+), \w+\),"
        r"\s*\((\w+), \w+\),", src)
    check("M15g the two sidecars are published BEFORE the picture",
          order is not None
          and order.groups() == ("prompt_name", "meta_name", "img_name"),
          f"order={order.groups() if order else None}")
    check("M15h the Mistral describer's ledger is untouched by a picture",
          not (images / DESCRIBE_LEDGER).exists())

    print()
    print("M16 — only the bytes choose the extension")
    for label, blob, declared, ext, mime in (
        ("a JPEG the provider called png", JPEG, "png", ".jpg", "image/jpeg"),
        ("a real PNG", PNG, "png", ".png", "image/png"),
        ("a WebP labelled jpeg", WEBP, "jpeg", ".webp", "image/webp"),
    ):
        images = root / f"sniff-{ext.strip('.')}-{declared}" / "Images"
        images.mkdir(parents=True)
        arm_maker(fake, blob=blob, file_type=declared)
        tool = load_tool(rim.image_generate_mistral, images)
        with mock.patch.dict(os.environ, {"MISTRAL_API_KEY": CANARY,
                                          "HEARTH_MISTRAL_TEST_URL": fake.url}):
            describe(tool, "a quiet room")
        saved = [p for p in images.iterdir() if p.suffix == ext]
        meta_files = list(images.glob("*.meta.json"))
        meta = read_json(meta_files[0]) if meta_files else {}
        check(f"M16a {label} is saved as {ext} with the matching mime",
              len(saved) == 1 and saved[0].read_bytes() == blob
              and meta.get("returned_mime") == mime,
              f"saved={[p.name for p in images.iterdir()]}")
        check(f"M16b {label} keeps the provider's own label as evidence",
              meta.get("declared_file_type") == declared,
              f"declared={meta.get('declared_file_type')!r}")
    images = root / "sniff-junk" / "Images"
    images.mkdir(parents=True)
    arm_maker(fake, blob=b"<!doctype html><html>not a picture</html>")
    tool = load_tool(rim.image_generate_mistral, images)
    with mock.patch.dict(os.environ, {"MISTRAL_API_KEY": CANARY,
                                      "HEARTH_MISTRAL_TEST_URL": fake.url}):
        out = describe(tool, "a quiet room")
    left = [p.name for p in images.iterdir() if not p.name.startswith(".")]
    check("M16c bytes that are no kind of picture are refused, never stored "
          "under a made-up name",
          out.startswith("Error:") and "isn't a kind of picture" in out
          and not left, f"got={out[:120]!r} left={left}")

    print()
    print("M29 — the picture arrives as a signed address, not a file name")

    def arm_url(address: str, *, blob: bytes = JPEG, with_info: bool = True,
                with_link: bool = True, text: str = "Here is your image:") -> None:
        fake.reset()
        fake.set("/v1/conversations", 200,
                 url_conversation_reply(address, text, with_info, with_link))
        fake.set(PIC_PATH, 200, blob)

    for label, info, link in (("the tool.execution entry", True, True),
                              ("the tool.execution entry alone", True, False),
                              ("the markdown link alone", False, True)):
        images = root / f"url-{label.replace(' ', '-').replace('.', '')}" / "Images"
        images.mkdir(parents=True)
        arm_url(fake.url + PIC_PATH, with_info=info, with_link=link)
        tool = load_tool(rim.image_generate_mistral, images)
        with mock.patch.dict(os.environ, {"MISTRAL_API_KEY": CANARY,
                                          "HEARTH_MISTRAL_TEST_URL": fake.url}):
            out = describe(tool, "a lighthouse at dusk", title="lighthouse")
        seen = fake.seen()
        made = sorted(p.name for p in images.iterdir() if not p.name.startswith("."))
        meta_files = list(images.glob("*.meta.json"))
        meta = read_json(meta_files[0]) if meta_files else {}
        check(f"M29a {label}: the picture is collected from the address and "
              "saved with its sidecars",
              out.startswith("Image generated.") and len(made) == 3
              and any(n.endswith(".jpg") for n in made)
              and [p for p in images.iterdir() if p.suffix == ".jpg"][0]
              .read_bytes() == JPEG, f"got={out[:140]!r} made={made}")
        check(f"M29b {label}: exactly two requests — ask, then fetch the "
              "address — and no DELETE for a file that was never on the account",
              [(c["method"], c["path"]) for c in seen] == [
                  ("POST", "/v1/conversations"), ("GET", PIC_PATH)],
              f"seen={[(c['method'], c['path']) for c in seen]}")
        check(f"M29c {label}: the key is sent to the conversation and NEVER to "
              "the picture's address",
              seen and seen[0]["auth"] == f"Bearer {CANARY}"
              and len(seen) > 1 and seen[1]["auth"] is None,
              f"auth={[c['auth'] for c in seen]}")
        check(f"M29d {label}: the being is not handed the signed address, and "
              "the model's words still come through",
              "sig=" not in out and PIC_PATH not in out and "/images/" not in out
              and "Here is your image" in out, f"got={out[:200]!r}")
        check(f"M29e {label}: the record says how the picture arrived",
              meta.get("delivery") == "signed_url"
              and meta.get("returned_mime") == "image/jpeg", f"meta={meta}")
    # A tool_file chunk, if the provider ever brings it back, is read first.
    images = root / "url-and-file" / "Images"
    images.mkdir(parents=True)
    arm_maker(fake)
    both = conversation_reply()
    both["outputs"][0]["info"] = {"result": json.dumps(
        {"url": fake.url + PIC_PATH})}
    fake.set("/v1/conversations", 200, both)
    tool = load_tool(rim.image_generate_mistral, images)
    with mock.patch.dict(os.environ, {"MISTRAL_API_KEY": CANARY,
                                      "HEARTH_MISTRAL_TEST_URL": fake.url}):
        out = describe(tool, "a quiet room")
    check("M29f a file name, when one is given, wins over an address",
          out.startswith("Image generated.")
          and [(c["method"], c["path"]) for c in fake.seen()][1:2] == [
              ("GET", f"/v1/files/{FILE_ID}/content")],
          f"seen={[(c['method'], c['path']) for c in fake.seen()]}")

    for label, bad in (
        ("another host", "https://elsewhere.invalid/image.jpg"),
        ("the right name as a sub-label of another host",
         "https://mistralaiblackforestprod.blob.core.windows.net.elsewhere.invalid/i.jpg"),
        ("the right name as a username",
         "https://mistralaiblackforestprod.blob.core.windows.net@elsewhere.invalid/i.jpg"),
        ("the right name on an odd port",
         "https://mistralaiblackforestprod.blob.core.windows.net:8443/i.jpg"),
        ("the right name over plain http",
         "http://mistralaiblackforestprod.blob.core.windows.net/i.jpg"),
        ("a loopback address that is not the test door",
         "http://127.0.0.1:1/i.jpg"),
        ("a file path", "file:///etc/passwd"),
        ("something enormous", "https://elsewhere.invalid/" + "a" * 2100),
    ):
        images = root / f"badurl-{abs(hash(label))}" / "Images"
        images.mkdir(parents=True)
        arm_url(bad, with_link=False)
        tool = load_tool(rim.image_generate_mistral, images)
        with mock.patch.dict(os.environ, {"MISTRAL_API_KEY": CANARY,
                                          "HEARTH_MISTRAL_TEST_URL": fake.url}):
            out = describe(tool, "a lighthouse")
        left = [p.name for p in images.iterdir() if not p.name.startswith(".")]
        check(f"M29g {label}: refused in one plain sentence, never fetched, "
              "nothing saved, the attempt still counted",
              out.startswith("Error:") and "can't use" in out
              and [c["path"] for c in fake.seen()] == ["/v1/conversations"]
              and not left
              and read_json(images / MAKER_LEDGER) == {"date": today(), "count": 1},
              f"got={out[:140]!r} seen={[c['path'] for c in fake.seen()]} left={left}")
    # The words-only case is unchanged: no file name, no address.
    images = root / "url-words" / "Images"
    images.mkdir(parents=True)
    arm_maker(fake, with_file=False, text="I would rather describe it.")
    tool = load_tool(rim.image_generate_mistral, images)
    with mock.patch.dict(os.environ, {"MISTRAL_API_KEY": CANARY,
                                      "HEARTH_MISTRAL_TEST_URL": fake.url}):
        out = describe(tool, "a lighthouse")
    check("M29h an answer with neither a file name nor an address is still "
          "reported as words",
          out.startswith("Error:") and "words instead of a picture" in out
          and "I would rather describe it." in out, f"got={out[:160]!r}")

    print()
    print("M30 — odd replies and bounded scans (from the independent review)")

    def run_case(tag: str, conv: dict, routes=(), deep: str = "") -> tuple:
        images = root / f"m30-{tag}" / "Images"
        images.mkdir(parents=True)
        fake.reset()
        fake.set("/v1/conversations", 200, conv)
        fake.set(f"/v1/files/{FILE_ID}/content", 200, JPEG)
        fake.set(f"/v1/files/{FILE_ID}", 200, {"id": FILE_ID, "deleted": True})
        for path, blob in routes:
            fake.set(path, 200, blob)
        tool = load_tool(rim.image_generate_mistral, images)
        real_loads = json.loads

        def picky_loads(text, *args, **kwargs):
            # The Letta container runs Python 3.11, where a 2,000-deep array
            # raises RecursionError; the 3.12 this probe may run on parses it.
            # So the 3.11 behaviour is simulated, for exactly that one string.
            if deep and text == deep:
                raise RecursionError("maximum recursion depth exceeded "
                                     "while decoding a JSON array from a "
                                     "unicode string")
            return real_loads(text, *args, **kwargs)

        t0 = time.monotonic()
        with mock.patch.object(json, "loads", picky_loads), \
                mock.patch.dict(os.environ, {"MISTRAL_API_KEY": CANARY,
                                             "HEARTH_MISTRAL_TEST_URL": fake.url}):
            out = describe(tool, "a lighthouse at dusk", title="lighthouse")
        took = time.monotonic() - t0
        made = sorted(p.name for p in images.iterdir() if not p.name.startswith("."))
        metas = list(images.glob("*.meta.json"))
        meta = read_json(metas[0]) if metas else {}
        return out, made, meta, took

    good = fake.url + PIC_PATH
    bad_first = {"object": "entry", "type": "tool.execution",
                 "name": "image_generation",
                 "info": {"result": json.dumps({"url": " "})}}
    conv = url_conversation_reply(good)
    conv["outputs"].insert(0, bad_first)
    out, made, meta, _ = run_case("bad-first-info", conv, [(PIC_PATH, JPEG)])
    check("M30a an unusable first address in the tool record does not hide a "
          "usable second one",
          out.startswith("Image generated.") and len(made) == 3
          and meta.get("delivery") == "signed_url", f"got={out[:120]!r}")
    conv = url_conversation_reply(good, with_info=False, with_link=False,
                                  text="![a](https://elsewhere.invalid/x.jpg) "
                                       f"![b]({good})")
    out, made, meta, _ = run_case("bad-first-link", conv, [(PIC_PATH, JPEG)])
    check("M30b an off-host first link does not hide a usable second link",
          out.startswith("Image generated.") and len(made) == 3,
          f"got={out[:120]!r}")
    nested = "[" * 2000 + "]" * 2000
    conv = conversation_reply()
    conv["outputs"][0]["info"] = {"result": nested}
    out, made, meta, _ = run_case("nested-with-file", conv, deep=nested)
    check("M30c a deeply nested tool record cannot defeat a valid file name",
          out.startswith("Image generated.") and len(made) == 3
          and meta.get("delivery") == "tool_file", f"got={out[:120]!r}")
    conv = url_conversation_reply(good, with_info=False)
    conv["outputs"][0]["info"] = {"result": nested}
    out, made, meta, _ = run_case("nested-with-link", conv, [(PIC_PATH, JPEG)],
                                  deep=nested)
    check("M30d a deeply nested tool record is skipped, and the link is used",
          out.startswith("Image generated.") and len(made) == 3,
          f"got={out[:120]!r}")
    conv = url_conversation_reply(good, with_link=False, text="")
    conv["outputs"][0]["info"] = {"result": json.dumps(
        {"error": {"message": "quota exceeded"}})}
    out, made, meta, _ = run_case("error-result", conv)
    check("M30e an error result is reported as the picture tool's problem, "
          "nothing is fetched, and the raw payload is not passed on",
          out.startswith("Error:") and "reported a problem" in out
          and "quota exceeded" not in out and not made
          and [c["path"] for c in fake.seen()] == ["/v1/conversations"],
          f"got={out[:160]!r}")
    # No closing bracket anywhere: every "![" must scan to the end to find out.
    conv = url_conversation_reply(good, with_link=False,
                                  text="![" * 250000 + " Here is your image:")
    out, made, meta, took = run_case("scan-bomb", conv, [(PIC_PATH, JPEG)])
    check("M30f a reply built to make a prose scan crawl (a half-megabyte of "
          "open brackets; the first draft needed about 45 s) is bounded: the "
          "picture still arrives, fast",
          out.startswith("Image generated.") and len(made) == 3 and took < 3.0,
          f"took={took:.1f}s got={out[:100]!r}")
    paren_path = "/images/a(b).jpg?se=1&sig=SECRET%2Fx"
    paren = fake.url + paren_path
    conv = url_conversation_reply(paren, with_info=False)
    out, made, meta, _ = run_case("paren-link", conv, [(paren_path, JPEG)])
    check("M30g a link whose address holds parentheses is collected whole, "
          "and none of it reaches the being",
          out.startswith("Image generated.") and len(made) == 3
          and "SECRET" not in out and "sig=" not in out and ".jpg?" not in out,
          f"got={out[:200]!r}")
    conv = url_conversation_reply(paren, with_link=False,
                                  text=f"Here: {paren} and [the picture]({paren}) "
                                       f"and ![x]({paren})")
    out, made, meta, _ = run_case("paren-bare", conv, [(paren_path, JPEG)])
    check("M30h the address leaves the being's note wherever the model "
          "repeated it — bare, in an ordinary link, or in an image link",
          out.startswith("Image generated.") and "SECRET" not in out
          and "sig=" not in out and "/images/" not in out and "](" not in out,
          f"got={out[:220]!r}")

    long_alt = "A luminous hearth in soft darkness, " * 14
    conv = url_conversation_reply(good, with_info=False, with_link=False,
                                  text=f"Here is your image: ![{long_alt}]({good})")
    out, made, meta, _ = run_case("long-alt", conv, [(PIC_PATH, JPEG)])
    check("M30i a picture link with a long description (500 characters) is "
          "still found, and leaves no empty shell in the being's note",
          out.startswith("Image generated.") and len(made) == 3
          and "](" not in out and "[]" not in out and "sig=" not in out,
          f"got={out[:200]!r}")
    conv = url_conversation_reply(good, with_link=False,
                                  text=f"Here is your image: [{long_alt}]({good})")
    out, made, meta, _ = run_case("long-alt-plain", conv, [(PIC_PATH, JPEG)])
    check("M30j an ordinary link with long words keeps its words and loses "
          "its empty shell once the address is taken out",
          out.startswith("Image generated.") and "A luminous hearth" in out
          and "](" not in out and "()" not in out, f"got={out[:200]!r}")

    print()
    print("M31 — the real allowed host, no test door, every destination recorded")
    host = "mistralaiblackforestprod.blob.core.windows.net"
    addr = f"https://{host}/images/blackforest/x/image.jpg?se=1&sig=abc%2F"
    real_client = httpx.Client

    def prod_case(tag: str, conv_addr: str, blob_response) -> tuple:
        images = root / f"m31-{tag}" / "Images"
        images.mkdir(parents=True)
        log: list = []

        def handler(request):
            log.append((request.method, request.url.host, request.url.path,
                        request.headers.get("authorization")))
            if (request.method == "POST" and request.url.host == "api.mistral.ai"
                    and request.url.path == "/v1/conversations"):
                return httpx.Response(200, json=url_conversation_reply(conv_addr))
            if request.url.host == host:
                return blob_response
            return httpx.Response(404, json={"error": "no route"})

        def factory(**kw):
            return real_client(transport=httpx.MockTransport(handler), **kw)

        tool = load_tool(rim.image_generate_mistral, images)
        with mock.patch.object(httpx, "Client", factory), \
                mock.patch.dict(os.environ, {"MISTRAL_API_KEY": CANARY,
                                             "HEARTH_MISTRAL_TEST_URL": ""}):
            out = describe(tool, "a lighthouse at dusk", title="lighthouse")
        made = sorted(p.name for p in images.iterdir() if not p.name.startswith("."))
        return out, made, log

    out, made, log = prod_case("ok", addr, httpx.Response(200, content=JPEG))
    check("M31a the provider's real picture host is accepted: ask api.mistral.ai "
          "with the key, then fetch the picture with NO key, and nothing else",
          out.startswith("Image generated.") and len(made) == 3
          and log == [("POST", "api.mistral.ai", "/v1/conversations",
                       f"Bearer {CANARY}"),
                      ("GET", host, "/images/blackforest/x/image.jpg", None)],
          f"log={log} got={out[:100]!r}")
    out, made, log = prod_case(
        "redirect", addr, httpx.Response(
            302, headers={"location": "https://elsewhere.invalid/x.jpg"}))
    check("M31b a redirect from the picture host is not followed — two requests, "
          "no third — and nothing is saved",
          out.startswith("Error:") and "couldn't collect" in out and not made
          and len(log) == 2 and all(h in ("api.mistral.ai", host) for _, h, _, _ in log),
          f"log={log} got={out[:100]!r}")
    out, made, log = prod_case("offsite", "https://elsewhere.invalid/i.jpg",
                               httpx.Response(200, content=JPEG))
    check("M31c an off-host address is never contacted",
          out.startswith("Error:") and "can't use" in out and not made
          and [h for _, h, _, _ in log] == ["api.mistral.ai"], f"log={log}")

    print()
    print("M17 — the SHARED 20/day budget, however the picture was made")
    images = root / "shared" / "Images"
    images.mkdir(parents=True)
    # Nineteen already spent by the OpenAI and Google makers today.
    (images / MAKER_LEDGER).write_text(json.dumps({"date": today(), "count": 19}))
    arm_maker(fake)
    tool = load_tool(rim.image_generate_mistral, images)
    with mock.patch.dict(os.environ, {"MISTRAL_API_KEY": CANARY,
                                      "HEARTH_MISTRAL_TEST_URL": fake.url}):
        out = describe(tool, "the twentieth picture")
    check("M17a at nineteen the twentieth picture is made, and the shared "
          "count reaches twenty",
          out.startswith("Image generated.")
          and read_json(images / MAKER_LEDGER) == {"date": today(), "count": 20},
          f"got={out[:100]!r} ledger={read_json(images / MAKER_LEDGER)}")
    arm_maker(fake)
    with mock.patch.dict(os.environ, {"MISTRAL_API_KEY": CANARY,
                                      "HEARTH_MISTRAL_TEST_URL": fake.url}):
        out = describe(tool, "the twenty-first picture")
    check("M17b at twenty it is refused, the refusal names the free local "
          "tool, and nothing is sent",
          out.startswith("Error:") and "daily limit" in out
          and "image_generate_comfyui" in out and fake.seen() == [],
          f"got={out[:140]!r} calls={len(fake.seen())}")
    check("M17c the cap did not move the shared count past twenty",
          read_json(images / MAKER_LEDGER) == {"date": today(), "count": 20})

    print()
    print("M18/M19 — words instead of a picture, and an unusable file name")
    images = root / "words" / "Images"
    images.mkdir(parents=True)
    arm_maker(fake, with_file=False,
              text="I can't make that one.\x07 Try describing the light\x00.")
    tool = load_tool(rim.image_generate_mistral, images)
    with mock.patch.dict(os.environ, {"MISTRAL_API_KEY": CANARY,
                                      "HEARTH_MISTRAL_TEST_URL": fake.url}):
        out = describe(tool, "something it will not draw")
    check("M18a the model's own words reach the being, so it knows why",
          out.startswith("Error:") and "I can't make that one." in out
          and "Try describing the light" in out, f"got={out[:180]!r}")
    check("M18b control characters are stripped out of the provider's prose",
          "\x07" not in out and "\x00" not in out)
    check("M18c only the conversation was called — nothing was collected, "
          "nothing was saved, and the attempt is still counted",
          [c["path"] for c in fake.seen()] == ["/v1/conversations"]
          and not [p for p in images.iterdir() if not p.name.startswith(".")]
          and read_json(images / MAKER_LEDGER) == {"date": today(), "count": 1},
          f"seen={[c['path'] for c in fake.seen()]}")
    long_text = "x" * 900
    images = root / "wordy" / "Images"
    images.mkdir(parents=True)
    arm_maker(fake, with_file=False, text=long_text)
    tool = load_tool(rim.image_generate_mistral, images)
    with mock.patch.dict(os.environ, {"MISTRAL_API_KEY": CANARY,
                                      "HEARTH_MISTRAL_TEST_URL": fake.url}):
        out = describe(tool, "a very talkative refusal")
    check("M18d a long answer is bounded at 300 characters",
          "x" * 300 in out and "x" * 301 not in out,
          f"len={len(out)}")
    for label, bad in (("a path", "../../etc/passwd"),
                       ("a query", "abc?x=1"),
                       ("a full URL", "http://elsewhere.invalid/f"),
                       ("something enormous", "a" * 101),
                       ("empty", "")):
        images = root / f"badid-{label.replace(' ', '-')}" / "Images"
        images.mkdir(parents=True)
        arm_maker(fake, file_id=bad or "unused")
        fake.set("/v1/conversations", 200,
                 conversation_reply(bad, "png", "here", True))
        tool = load_tool(rim.image_generate_mistral, images)
        with mock.patch.dict(os.environ, {"MISTRAL_API_KEY": CANARY,
                                          "HEARTH_MISTRAL_TEST_URL": fake.url}):
            out = describe(tool, "a picture with a strange name")
        check(f"M19 a file id that is {label} never reaches a URL",
              out.startswith("Error:")
              and [c["path"] for c in fake.seen()] == ["/v1/conversations"]
              and not [p for p in images.iterdir() if not p.name.startswith(".")],
              f"got={out[:120]!r} seen={[c['path'] for c in fake.seen()]}")

    print()
    print("M20/M21 — the download ceiling, an empty file, and a lost picture")
    images = root / "toobig-dl" / "Images"
    images.mkdir(parents=True)
    arm_maker(fake, blob=JPEG + b"\x00" * (20 * 1024 * 1024))
    tool = load_tool(rim.image_generate_mistral, images)
    with mock.patch.dict(os.environ, {"MISTRAL_API_KEY": CANARY,
                                      "HEARTH_MISTRAL_TEST_URL": fake.url}):
        out = describe(tool, "an enormous picture")
    check("M20a a download over 20 MiB stops cleanly and saves nothing",
          out.startswith("Error:") and "larger than" in out
          and not [p for p in images.iterdir() if not p.name.startswith(".")],
          f"got={out[:120]!r}")
    images = root / "empty-dl" / "Images"
    images.mkdir(parents=True)
    arm_maker(fake, blob=b"")
    tool = load_tool(rim.image_generate_mistral, images)
    with mock.patch.dict(os.environ, {"MISTRAL_API_KEY": CANARY,
                                      "HEARTH_MISTRAL_TEST_URL": fake.url}):
        out = describe(tool, "an empty picture")
    check("M20b an empty file is said plainly and saves nothing",
          out.startswith("Error:") and "empty file" in out
          and not [p for p in images.iterdir() if not p.name.startswith(".")],
          f"got={out[:120]!r}")
    images = root / "lost" / "Images"
    images.mkdir(parents=True)
    arm_maker(fake, dl_status=500)
    tool = load_tool(rim.image_generate_mistral, images)
    with mock.patch.dict(os.environ, {"MISTRAL_API_KEY": CANARY,
                                      "HEARTH_MISTRAL_TEST_URL": fake.url}):
        out = describe(tool, "a picture that got away")
    check("M21a a picture that cannot be collected gets its own sentence, "
          "distinct from 'the service didn't answer'",
          out.startswith("Error:") and "couldn't collect it" in out
          and "didn't answer in time" not in out, f"got={out[:160]!r}")
    check("M21b it was asked for exactly once, and the provider's copy is "
          "left alone rather than deleted unsaved",
          [c["path"] for c in fake.seen()] == [
              "/v1/conversations", f"/v1/files/{FILE_ID}/content"],
          f"seen={[c['path'] for c in fake.seen()]}")
    check("M21c the attempt stays counted — the picture was already billed",
          read_json(images / MAKER_LEDGER) == {"date": today(), "count": 1})

    print()
    print("M25 — a local failure hands over the exception TYPE, never its text")
    images = root / "unwritable" / "Images"
    images.mkdir(parents=True)
    arm_maker(fake)
    # The room is made read-only while the picture is being collected, so the
    # publish fails for real and the outer handler is what answers.
    fake.on_request = lambda method, path: (
        os.chmod(images, 0o555) if method == "GET" else None)
    tool = load_tool(rim.image_generate_mistral, images)
    with mock.patch.dict(os.environ, {"MISTRAL_API_KEY": CANARY,
                                      "HEARTH_MISTRAL_TEST_URL": fake.url}):
        out = describe(tool, "a picture with nowhere to land")
    fake.on_request = None
    os.chmod(images, 0o755)
    check("M25a the outer handler names the kind of failure and nothing else",
          re.fullmatch(r"Error generating image: [A-Za-z]+\.", out) is not None,
          f"got={out!r}")
    check("M25b no path, temporary filename or errno reaches the being",
          ".part" not in out and "/" not in out and "Errno" not in out
          and "Images" not in out, f"got={out!r}")
    # Nothing in either tool may hand over a formatted exception VALUE.
    for func in rim.TOOL_FUNCS:
        src = rim.render_source(func, BEING, IDENT)
        raw_value = re.findall(r"\{e\}|\{exc\}|str\(e\)", src)
        check(f"M25c {func.__name__} never formats an exception's text into "
              "anything a being reads",
              not raw_value, f"found={raw_value}")

    print()
    print("M22/M23 — no key, provider refusals, and a slow answer")
    images = root / "make-nokey" / "Images"
    images.mkdir(parents=True)
    fake.reset()
    tool = load_tool(rim.image_generate_mistral, images)
    out = describe(tool, "a picture nobody paid for")
    check("M22a with no key nothing is sent and nothing is spent",
          out.startswith("Error:") and "image_generate_comfyui" in out
          and "nothing was spent" in out and fake.seen() == []
          and not (images / MAKER_LEDGER).exists(), f"got={out[:140]!r}")
    for status in (401, 429, 500):
        images = root / f"make-http{status}" / "Images"
        images.mkdir(parents=True)
        arm_maker(fake, conv_status=status)
        tool = load_tool(rim.image_generate_mistral, images)
        with mock.patch.dict(os.environ, {"MISTRAL_API_KEY": CANARY,
                                          "HEARTH_MISTRAL_TEST_URL": fake.url}):
            out = describe(tool, "a refused picture")
        check(f"M22b HTTP {status} becomes one plain sentence, sent once, "
              "still counted",
              out == f"Error from image backend (HTTP {status})."
              and len(fake.seen()) == 1
              and read_json(images / MAKER_LEDGER) == {"date": today(), "count": 1},
              f"got={out!r}")
    images = root / "make-slow" / "Images"
    images.mkdir(parents=True)
    arm_maker(fake, delay=4.0)
    tool = load_tool(rim.image_generate_mistral, images, replace=(SHORT_CLOCK,))
    with mock.patch.dict(os.environ, {"MISTRAL_API_KEY": CANARY,
                                      "HEARTH_MISTRAL_TEST_URL": fake.url}):
        out = describe(tool, "a slow picture")
    check("M23a a timeout after dispatch says it may have been billed and "
          "points at image_list",
          out.startswith("Error:") and "didn't answer in time" in out
          and "image_list" in out, f"got={out[:160]!r}")
    check("M23b it went out exactly once, was never repeated, and the "
          "reservation is kept",
          len(fake.seen()) == 1
          and read_json(images / MAKER_LEDGER) == {"date": today(), "count": 1}
          and not [p for p in images.iterdir() if not p.name.startswith(".")],
          f"calls={len(fake.seen())}")


def home_checks(root: Path, fake: FakeMistral) -> None:
    """M28 — the maker checks WHERE before it creates anything.

    os.makedirs ran first and the containment check came after, so a being's
    home that was itself a link got an Images folder at the far end — made by
    root — and was then refused on the very next line. The house makers were
    fixed; this one was still carrying it.
    """
    print()
    print("M28 — nothing is created until the place has been checked")
    env = {"MISTRAL_API_KEY": CANARY, "HEARTH_MISTRAL_TEST_URL": fake.url}

    elsewhere = root / "elsewhere"
    elsewhere.mkdir()
    linked_home = root / "linked-home"
    linked_home.symlink_to(elsewhere)
    arm_maker(fake)
    tool = load_tool(rim.image_generate_mistral, linked_home / "Images")
    with mock.patch.dict(os.environ, env):
        out = describe(tool, "a picture in a linked home")
    check("M28a a linked home refuses, and NOTHING is made at the far end",
          out.startswith("Error:") and "is a link" in out
          and not list(elsewhere.iterdir()) and fake.seen() == [],
          f"got={out[:120]!r} made={[p.name for p in elsewhere.iterdir()]}")

    missing_home = root / "missing-home"
    arm_maker(fake)
    tool = load_tool(rim.image_generate_mistral, missing_home / "Images")
    with mock.patch.dict(os.environ, env):
        out = describe(tool, "a picture with no home")
    check("M28b a home that does not exist refuses and is NOT created — a "
          "root tool can no longer make a being's home",
          out.startswith("Error:") and not missing_home.exists()
          and fake.seen() == [], f"got={out[:120]!r}")

    odd_home = root / "odd-home"
    odd_home.mkdir()
    (odd_home / "Images").write_text("not a folder at all")
    arm_maker(fake)
    tool = load_tool(rim.image_generate_mistral, odd_home / "Images")
    with mock.patch.dict(os.environ, env):
        out = describe(tool, "a picture where a file sits")
    check("M28c a file where the Images folder belongs refuses, untouched",
          out.startswith("Error:") and "not a folder" in out
          and (odd_home / "Images").read_text() == "not a folder at all"
          and fake.seen() == [], f"got={out[:120]!r}")

    aliased = root / "aliased-home"
    aliased.mkdir()
    alias_target = root / "alias-target"
    alias_target.mkdir()
    (aliased / "Images").symlink_to(alias_target)
    arm_maker(fake)
    tool = load_tool(rim.image_generate_mistral, aliased / "Images")
    with mock.patch.dict(os.environ, env):
        out = describe(tool, "a picture down an alias")
    check("M28d a link where the Images folder belongs refuses, and nothing "
          "lands at the far end",
          out.startswith("Error:") and "symlink" in out
          and not list(alias_target.iterdir()) and fake.seen() == [],
          f"got={out[:120]!r} made={[p.name for p in alias_target.iterdir()]}")

    good_home = root / "good-home"
    good_home.mkdir()
    arm_maker(fake)
    tool = load_tool(rim.image_generate_mistral, good_home / "Images")
    with mock.patch.dict(os.environ, env):
        out = describe(tool, "the first picture in a new room")
    room = good_home / "Images"
    check("M28e in a real home a missing Images is made and the picture lands",
          out.startswith("Image generated.") and room.is_dir()
          and not room.is_symlink() and len(list(room.glob("*.jpg"))) == 1,
          f"got={out[:120]!r}")
    check("M28f the room it had to make is left usable by the account that "
          "owns the home",
          stat.S_IMODE(room.stat().st_mode) == 0o2775,
          f"mode={oct(stat.S_IMODE(room.stat().st_mode))}")
    # The word still appears in the comment explaining why it went; the CALL
    # is what must not be there.
    check("M28g the maker no longer calls os.makedirs at all",
          "os.makedirs(" not in rim.render_source(rim.image_generate_mistral,
                                                  BEING, IDENT))


def ledger_checks(root: Path, fake: FakeMistral) -> None:
    """M26 — the two accounting defects the other makers still carry.

    Both reservations must decide the day only under the lock, refuse a date
    that is not a real canonical past-or-present day rather than treating it
    as expired, and make the ledger's NEW NAME durable before dispatch.
    """
    chat_path = "/v1/chat/completions"
    env = {"MISTRAL_API_KEY": CANARY, "HEARTH_MISTRAL_TEST_URL": fake.url}

    print()
    print("M26 — the day is decided under the lock, not before the wait")
    for func in rim.TOOL_FUNCS:
        tree = ast.parse(rim.render_source(func, BEING, IDENT))
        flock_at = [n.lineno for n in ast.walk(tree)
                    if isinstance(n, ast.Call)
                    and isinstance(n.func, ast.Attribute)
                    and n.func.attr == "flock"]
        today_at = [n.lineno for n in ast.walk(tree)
                    if isinstance(n, ast.Assign)
                    and any(isinstance(t, ast.Name) and t.id == "today"
                            for t in n.targets)]
        check(f"M26a {func.__name__} reads the day only after taking the "
              "lock, so a call queued across UTC midnight cannot roll a "
              "record another caller already advanced back to yesterday",
              flock_at and today_at and min(today_at) > max(flock_at),
              f"flock@{flock_at} today@{today_at}")

    print()
    print("M26 — a date that is not a real day fails closed, not open")
    for label, stamp in (("text where a date should be", "garbage"),
                         ("a date written another way", "2026-9-1"),
                         ("a date in the future", "2999-01-01"),
                         ("no date at all", ""),
                         ("a timestamp, not a day", "2026-09-20T10:00:00Z")):
        tag = re.sub(r"[^a-z]", "-", label)
        body = json.dumps({"date": stamp, "count": 3})
        images = fresh(root, f"date-look-{tag}")
        (images / DESCRIBE_LEDGER).write_text(body)
        fake.reset()
        fake.set(chat_path, 200, chat_reply(DESCRIPTION))
        tool = load_tool(rim.image_describe_mistral, images)
        with mock.patch.dict(os.environ, env):
            out = describe(tool, "sample.png")
        check(f"M26b the describer refuses {label} and leaves the record "
              "exactly as it found it",
              out.startswith("Error:") and "can't be read" in out
              and fake.seen() == []
              and (images / DESCRIBE_LEDGER).read_text() == body,
              f"got={out[:120]!r}")
        images = root / f"date-make-{tag}" / "Images"
        images.mkdir(parents=True)
        (images / MAKER_LEDGER).write_text(body)
        arm_maker(fake)
        maker = load_tool(rim.image_generate_mistral, images)
        with mock.patch.dict(os.environ, env):
            out = describe(maker, "a picture on a broken day")
        check(f"M26c the maker refuses {label} on the shared ledger and "
              "sends nothing",
              out.startswith("Error:") and "can't be read" in out
              and fake.seen() == []
              and (images / MAKER_LEDGER).read_text() == body,
              f"got={out[:120]!r}")
    # A real earlier day is still an expired day: strictness must not freeze
    # the count at whatever yesterday left behind.
    images = fresh(root, "rollover")
    (images / DESCRIBE_LEDGER).write_text(
        json.dumps({"date": "2020-01-01", "count": 50}))
    fake.reset()
    fake.set(chat_path, 200, chat_reply(DESCRIPTION))
    tool = load_tool(rim.image_describe_mistral, images)
    with mock.patch.dict(os.environ, env):
        out = describe(tool, "sample.png")
    check("M26d a real earlier day still rolls over to a fresh allowance",
          "Saved as:" in out
          and read_json(images / DESCRIBE_LEDGER) == {"date": today(), "count": 1},
          f"got={out[:120]!r} ledger={read_json(images / DESCRIBE_LEDGER)}")

    print()
    print("M26 — the reservation's NAME is durable before anything is sent")
    real_fsync = os.fsync
    synced: list = []

    def recording_fsync(fd):
        try:
            synced.append(stat.S_ISDIR(os.fstat(fd).st_mode))
        except OSError:
            synced.append(None)
        return real_fsync(fd)

    def refusing_fsync(fd):
        # Only the DIRECTORY sync fails: the file's own flush must still work,
        # so what is under test is the durability of the new name alone.
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(5, "simulated durability failure")
        return real_fsync(fd)

    for name, func, ledger, arm in (
        ("describer", rim.image_describe_mistral, DESCRIBE_LEDGER,
         lambda: fake.set(chat_path, 200, chat_reply(DESCRIPTION))),
        ("maker", rim.image_generate_mistral, MAKER_LEDGER, lambda: None),
    ):
        images = root / f"fsync-{name}" / "Images"
        images.mkdir(parents=True)
        (images / "sample.png").write_bytes(PNG)
        arm_maker(fake)
        arm()
        synced.clear()
        at_dispatch: list = []
        fake.on_request = lambda method, path: at_dispatch.append(list(synced))
        tool = load_tool(func, images)
        args = ("sample.png",) if name == "describer" else ("a durable picture",)
        with mock.patch("os.fsync", recording_fsync), \
                mock.patch.dict(os.environ, env):
            describe(tool, *args)
        fake.on_request = None
        check(f"M26e the {name} fsyncs the containing directory before one "
              "byte goes to the provider",
              at_dispatch and any(at_dispatch[0]),
              f"at_dispatch={at_dispatch}")

        images = root / f"fsync-fails-{name}" / "Images"
        images.mkdir(parents=True)
        (images / "sample.png").write_bytes(PNG)
        arm_maker(fake)
        arm()
        tool = load_tool(func, images)
        with mock.patch("os.fsync", refusing_fsync), \
                mock.patch.dict(os.environ, env):
            out = describe(tool, *args)
        check(f"M26f the {name} fails CLOSED when the spend cannot be made "
              "durable — nothing is sent",
              out.startswith("Error:") and "could not record" in out
              and fake.seen() == [], f"got={out[:140]!r}")


def deadline_checks(root: Path, fake: FakeMistral) -> None:
    """M27 — the deadline is ENFORCED, not merely consulted.

    Two shapes defeat a chunk-loop clock check. A provider that never sends
    response headers leaves the client waiting where no loop is running at
    all; one that sends a chunk and then stalls re-arms httpx's read timeout
    and buys another two minutes. Both used to run past Letta's 180-second
    kill. Each tool now runs its exchange on a daemon thread and waits on it
    against one clock, so both must answer inside it.
    """
    chat_path = "/v1/chat/completions"
    env = {"MISTRAL_API_KEY": CANARY, "HEARTH_MISTRAL_TEST_URL": fake.url}
    # The injected clock is 1.5s; a stall of 8s is far past anything the
    # per-phase timeouts would catch, and the margin below is generous
    # enough that a loaded machine cannot make this flap.
    ceiling = 6.0

    print()
    print("M27 — a stalled provider cannot outlive the clock")
    for label, kwargs in (("never sends headers", {"delay": 8.0}),
                          ("sends a chunk, then stalls", {"trickle": 8.0})):
        images = fresh(root, f"stall-look-{label.split()[1]}")
        fake.reset()
        fake.set(chat_path, 200, chat_reply(DESCRIPTION), **kwargs)
        tool = load_tool(rim.image_describe_mistral, images,
                         replace=(SHORT_CLOCK,))
        started = time.monotonic()
        with mock.patch.dict(os.environ, env):
            out = describe(tool, "sample.png")
        elapsed = time.monotonic() - started
        check(f"M27a the describer answers inside its clock when the service "
              f"{label}",
              elapsed < ceiling and out.startswith("Error:")
              and "didn't answer in time" in out,
              f"elapsed={elapsed:.1f}s got={out[:100]!r}")
        check(f"M27b nothing is saved and the look stays counted ({label})",
              not list(images.glob("*.description*.md"))
              and read_json(images / DESCRIBE_LEDGER) == {"date": today(),
                                                          "count": 1})
        images = root / f"stall-make-{label.split()[1]}" / "Images"
        images.mkdir(parents=True)
        arm_maker(fake, **kwargs)
        tool = load_tool(rim.image_generate_mistral, images,
                         replace=(SHORT_CLOCK,))
        started = time.monotonic()
        with mock.patch.dict(os.environ, env):
            out = describe(tool, "a stalled picture")
        elapsed = time.monotonic() - started
        check(f"M27c the maker answers inside its clock when the service "
              f"{label}",
              elapsed < ceiling and out.startswith("Error:")
              and "didn't answer in time" in out,
              f"elapsed={elapsed:.1f}s got={out[:100]!r}")
        check(f"M27d it was asked exactly once, never retried ({label})",
              len(fake.seen()) == 1
              and not [p for p in images.iterdir() if not p.name.startswith(".")],
              f"calls={len(fake.seen())}")

    # The deadline is SHARED. A conversation that eats most of it must not
    # hand the download a fresh ceiling — the old failure was exactly this.
    images = root / "stall-second-leg" / "Images"
    images.mkdir(parents=True)
    arm_maker(fake, delay=0.8, dl_trickle=8.0)
    tool = load_tool(rim.image_generate_mistral, images,
                     replace=(SHORT_CLOCK,))
    started = time.monotonic()
    with mock.patch.dict(os.environ, env):
        out = describe(tool, "a picture whose second leg stalls")
    elapsed = time.monotonic() - started
    check("M27e the download inherits what is LEFT of the clock, never a "
          "fresh one",
          elapsed < ceiling and out.startswith("Error:")
          and "didn't answer in time" in out,
          f"elapsed={elapsed:.1f}s got={out[:100]!r}")
    check("M27f both legs were tried once each and nothing was saved",
          [c["path"] for c in fake.seen()] == [
              "/v1/conversations", f"/v1/files/{FILE_ID}/content"]
          and not [p for p in images.iterdir() if not p.name.startswith(".")],
          f"seen={[c['path'] for c in fake.seen()]}")

    print()
    print("M27 — the cleanup can never cost a picture that is already saved")
    images = root / "slow-delete" / "Images"
    images.mkdir(parents=True)
    arm_maker(fake, del_delay=20.0)
    tool = load_tool(rim.image_generate_mistral, images)
    started = time.monotonic()
    with mock.patch.dict(os.environ, env):
        out = describe(tool, "a picture whose tidying hangs")
    elapsed = time.monotonic() - started
    check("M27g a cleanup that hangs is let go of after five seconds, and "
          "the picture is still reported as saved",
          out.startswith("Image generated.") and elapsed < 9.0
          and len(list(images.glob("*.jpg"))) == 1,
          f"elapsed={elapsed:.1f}s got={out[:100]!r}")
    # With almost no clock left the cleanup must not be attempted at all.
    images = root / "no-room-to-delete" / "Images"
    images.mkdir(parents=True)
    arm_maker(fake)
    tool = load_tool(rim.image_generate_mistral, images,
                     replace=((CLOCK, "overall_deadline = time.monotonic() + 4.0", 1),))
    with mock.patch.dict(os.environ, env):
        out = describe(tool, "a picture with no time left to tidy")
    check("M27h with under six seconds left the cleanup is skipped outright, "
          "and the picture still lands",
          out.startswith("Image generated.")
          and [c["method"] for c in fake.seen()] == ["POST", "GET"]
          and len(list(images.glob("*.jpg"))) == 1,
          f"seen={[(c['method'], c['path']) for c in fake.seen()]}")
    src = rim.render_source(rim.image_generate_mistral, BEING, IDENT)
    check("M27i the cleanup never reads the reply body",
          "resp.read()" not in src and ".read()" not in src)
    for func, legs in ((rim.image_describe_mistral, 1),
                       (rim.image_generate_mistral, 3)):
        body = rim.render_source(func, BEING, IDENT)
        check(f"M27j {func.__name__} runs every provider exchange on a "
              "daemon thread it can stop waiting for",
              body.count("daemon=True") == legs
              and body.count("worker.join(") == legs
              and body.count(CLOCK) == 1,
              f"daemon={body.count('daemon=True')} "
              f"join={body.count('worker.join(')}")


# ── M11 — the test door ─────────────────────────────────────────────────────

def door_checks(root: Path, fake: FakeMistral) -> None:
    print()
    print("M11 — the test door is loopback-only")
    images = fresh(root, "door")
    tool = load_tool(rim.image_describe_mistral, images)
    opened: list[str] = []
    real_stream = httpx.Client.stream

    def capture(self, method, url, **kwargs):
        # Record where the tool WOULD have gone and stop there: a rejected
        # door falls back to the real hosted address, which this probe must
        # never actually contact.
        opened.append(str(url))
        raise httpx.ConnectError("blocked by the unit test")

    with mock.patch.object(httpx.Client, "stream", capture):
        for shape in ("http://example.com:443", "http://127.0.0.1:1@example.com",
                      "http://127.0.0.1:1/elsewhere", "https://127.0.0.1:1",
                      "http://127.0.0.1:", "http://127.0.0.1:８８", "not a url",
                      "http://127.0.0.1:123456"):
            opened.clear()
            with mock.patch.dict(os.environ, {"MISTRAL_API_KEY": CANARY,
                                              "HEARTH_MISTRAL_TEST_URL": shape}):
                describe(tool, "sample.png", focus=f"door {shape}")
            check(f"M11a {shape!r} is ignored — the real hosted address is used",
                  opened == ["https://api.mistral.ai/v1/chat/completions"],
                  f"opened={opened}")
        opened.clear()
        with mock.patch.dict(os.environ, {"MISTRAL_API_KEY": CANARY}):
            os.environ.pop("HEARTH_MISTRAL_TEST_URL", None)
            describe(tool, "sample.png", focus="door unset")
        check("M11b with no override the tool targets api.mistral.ai",
              opened == ["https://api.mistral.ai/v1/chat/completions"],
              f"opened={opened}")
        opened.clear()
        with mock.patch.dict(os.environ, {"MISTRAL_API_KEY": CANARY,
                                          "HEARTH_MISTRAL_TEST_URL": "http://127.0.0.1:65000/"}):
            describe(tool, "sample.png", focus="door loopback")
        check("M11c a plain loopback override is honoured",
              opened == ["http://127.0.0.1:65000/v1/chat/completions"],
              f"opened={opened}")
        # The maker carries the same door, and the same fallback.
        maker_dir = root / "door-make" / "Images"
        maker_dir.mkdir(parents=True)
        maker = load_tool(rim.image_generate_mistral, maker_dir)
        opened.clear()
        with mock.patch.dict(os.environ, {"MISTRAL_API_KEY": CANARY,
                                          "HEARTH_MISTRAL_TEST_URL": "http://127.0.0.1:1/elsewhere"}):
            describe(maker, "a picture through a bad door")
        check("M11d the maker ignores a rejected door and uses api.mistral.ai",
              opened == ["https://api.mistral.ai/v1/conversations"],
              f"opened={opened}")
        opened.clear()
        with mock.patch.dict(os.environ, {"MISTRAL_API_KEY": CANARY,
                                          "HEARTH_MISTRAL_TEST_URL": "http://127.0.0.1:65000"}):
            describe(maker, "a picture through a good door")
        check("M11e the maker honours a plain loopback override",
              opened == ["http://127.0.0.1:65000/v1/conversations"],
              f"opened={opened}")


# ── M10 — the key never escapes ─────────────────────────────────────────────

def canary_checks(root: Path) -> None:
    print()
    print("M10 — the key never reaches a being or the Images folder")
    check(f"M10a none of the {len(REPLIES)} replies carries the key",
          REPLIES and all(CANARY not in reply for reply in REPLIES))
    leaked = []
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        try:
            blob = path.read_bytes()
        except OSError:
            continue
        if CANARY.encode("utf-8") in blob:
            leaked.append(path.name)
    check("M10b no file written under any Images folder carries the key",
          not leaked, f"leaked={leaked}")


def main() -> int:
    root = Path(tempfile.mkdtemp(prefix="hearth-mistral-probe-"))
    # The real key is never read by this probe. Pop it (and the test door) so
    # a populated environment cannot turn a unit into a live call.
    saved = {k: os.environ.pop(k, None)
             for k in ("MISTRAL_API_KEY", "HEARTH_MISTRAL_TEST_URL")}
    fake = FakeMistral()
    try:
        shape_checks()
        describe_checks(root, fake)
        crowded_checks(root, fake)
        generate_checks(root, fake)
        home_checks(root, fake)
        ledger_checks(root, fake)
        deadline_checks(root, fake)
        door_checks(root, fake)
        canary_checks(root)
    finally:
        fake.stop()
        for key, value in saved.items():
            if value is not None:
                os.environ[key] = value
        shutil.rmtree(root, ignore_errors=True)

    print()
    if _fails:
        print(f"FAIL — {_fails} Mistral image-tool check(s) failed")
        return 1
    print("PASS — all Mistral image-tool checks green")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
