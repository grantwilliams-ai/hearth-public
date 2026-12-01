"""Hearth ↔ ComfyUI filesystem queue watcher.

Beings drop a <request_id>.request.json into
/mnt/vault/beings/<being>/Images/.queue/ via the image_generate_comfyui_*
Letta tool. This module's asyncio task — started by server.py's lifespan
hook — picks up each request, calls ComfyUI's HTTP API on the loopback,
writes the resulting PNG (plus .prompt.md and .meta.json sidecars) into
Images/, and writes a <request_id>.result.json the tool polls for.

Design notes:
  - ComfyUI lives at config.COMFYUI_BASE — 127.0.0.1:8188 unless
    HEARTH_COMFYUI_BASE names another loopback/private http address (no
    bind change). Only this host-side process speaks to it.
  - One ComfyUI job at a time, globally — _comfyui_lock serializes.
  - Cross-tick re-entry avoided via _inflight set keyed by request_id.
  - All filesystem writes (queue and Images) are atomic via
    tempfile.mkstemp + os.replace, mirroring image_generate's pattern.
  - TTLs prevent residue: unclaimed requests time out at 10 min,
    in-flight at 15 min, finished results purge at 30 min, stale
    .comfy_tmp_* parts at 10 min.
"""
from __future__ import annotations

import asyncio
import copy
import datetime
import hashlib
import json
import logging
import os
import random
import re
import secrets
import tempfile
import time
from pathlib import Path

import httpx

import config  # repo-root; house settings (the ComfyUI knobs live in §ComfyUI)
import warnings_ledger  # repo-root; House Vitals warnings ledger (INN-01)

logger = logging.getLogger("hearth.comfyui")

# Where ComfyUI is, resolved and validated once in config (loopback or private
# IPv4 http only). Bound here as the module constant every request path already
# uses, so there is still exactly one place to look — and to point elsewhere in
# a test. Read with getattr because a unit probe may inject a stub `config`
# module to keep the house's real settings out of its run; the literal below is
# config.COMFYUI_BASE_DEFAULT, and the outcomes probe pins the two together.
COMFYUI_BASE = getattr(config, "COMFYUI_BASE", "http://127.0.0.1:8188")
WORKFLOW_DIR = Path("/mnt/vault/services/comfyui")
# Each allowlisted workflow name -> its ComfyUI API-format JSON. Every
# workflow MUST expose node "6" (positive CLIPTextEncode) and node "3"
# (sampler) — the two injection points _process_request writes into — so
# injection stays workflow-agnostic.
WORKFLOW_PATHS = {
    "sd15_basic": WORKFLOW_DIR
    / "sd15_basic_text_to_image_comfyui_workflow.api.json",
    "flux_schnell": WORKFLOW_DIR
    / "flux_schnell_text_to_image_comfyui_workflow.api.json",
}
QUEUE_DIR_NAME = ".queue"
WATCHER_TICK = 1.0
REQUEST_TTL = 600
PROCESSING_TTL = 900
RESULT_TTL = 1800
# Derived from WORKFLOW_PATHS so the allowlist and the path map can't drift.
WORKFLOW_ALLOWLIST = frozenset(WORKFLOW_PATHS)
COMFYUI_POLL_INTERVAL = 2.0
# The ceiling on ONE ComfyUI job. Flux.1 schnell finishes in ~8s, so this is
# headroom, not a target — it exists so a heavier checkpoint or a cold model
# load does not get cut off mid-render. The watcher is NOT sandboxed (unlike
# the being's tool, which Letta kills at 180s), so a job may legitimately
# outlive the call that asked for it: the tool returns "still working" and the
# PNG lands here when it lands. Must stay under PROCESSING_TTL so a genuinely
# wedged job is still reaped.
COMFYUI_JOB_TIMEOUT = 600
# A /history reply that is not JSON, or not the shape ComfyUI documents, is
# forgiven a few times (a truncated body, a proxy hiccup) and then treated as a
# terminal failure. Bounded on purpose: a garbage answer must produce neither an
# endless grind to COMFYUI_JOB_TIMEOUT nor a fabricated success.
COMFYUI_MAX_BAD_HISTORY = 5
# The optional post-job memory release (config.COMFYUI_FREE_AFTER_JOB) is a
# courtesy, not part of the job: it gets a few seconds and no more, because the
# watcher is holding the global ComfyUI lock while it waits.
COMFYUI_FREE_TIMEOUT = 5.0
# ...and that figure is per PHASE (every byte re-arms httpx's read timer), so a
# reply that trickles would hold the lock for as long as it cared to. Since the
# release became the default (2026-09-20) it gets a TOTAL ceiling as well.
COMFYUI_FREE_TOTAL = 10.0
# The endings ComfyUI itself CONFIRMED — the only ones the optional memory
# release may follow. "bad_response" is not among them [defect 15]: five
# unreadable history replies say nothing about the render, which may still be
# holding the card, and unloading models out from under a running job is not
# a courtesy. Nor is a timeout, which is handled separately (it never reaches
# this set).
COMFYUI_CONFIRMED_TERMINAL = frozenset(
    {"render_failed", "interrupted", "no_image"})
# Every request to ComfyUI is passed trust_env=this [defect 17]. httpx's
# default is to read HTTP_PROXY / ALL_PROXY from the environment, so with a
# proxy set on the host and no matching NO_PROXY the being's prompt — bound
# for a service on this machine's own loopback — would be handed to that proxy
# instead. The destination here is fixed, validated and local; nothing about
# it is any proxy's business. Named rather than written inline so the reason
# travels with all four call sites.
NO_AMBIENT_PROXY = False

_comfyui_lock = asyncio.Lock()
_inflight: set[str] = set()
_workflow_cache: dict[str, dict] = {}

# Watcher liveness [INN-01, Wave V]. The loop stamps _watcher_last_tick (monotonic)
# every tick so /api/health can report its age; _watcher_started marks that the loop
# was entered; _watcher_degraded is set when a workflow file failed to load at
# startup — the watcher then stays UP (BUG-34: it no longer raises and dies) and a
# request for a broken workflow gets an error RESULT instead of a silent forever-
# timeout. _request_tasks holds strong refs to the per-request tasks so a mid-run
# image job can't be GC'd (BUG-35) — the server._hands_monitor_tasks idiom.
_watcher_last_tick: float | None = None
_watcher_started: bool = False
_watcher_degraded: bool = False
_request_tasks: set[asyncio.Task] = set()


class ComfyJobFailed(Exception):
    """A ComfyUI job that reached a KNOWN terminal state without a usable image.

    `category` is a stable slug the watcher logs and (in the result it writes)
    turns into one plain sentence for the being. The exception deliberately
    carries no ComfyUI text: a failure message from ComfyUI can contain the
    being's own prompt, a traceback and the failing node's current_inputs
    (execution.py), and none of that may reach a being, a result file, the
    warnings ledger or a log line.
    """

    def __init__(self, category: str) -> None:
        super().__init__(category)
        self.category = category


def watcher_status() -> dict:
    """Read-only liveness snapshot for /api/health [INN-01]. In-memory, monotonic
    ages only — no being/agent data — and never raises. `last_tick_age_s` is None
    until the first stamp; `degraded` means a workflow file failed to load at startup
    (the watcher is still UP). server.py augments this with the task's done() state."""
    last = _watcher_last_tick
    age = round(max(0.0, time.monotonic() - last), 1) if last is not None else None
    return {
        "started": _watcher_started,
        "last_tick_age_s": age,
        "degraded": _watcher_degraded,
        "inflight": len(_request_tasks),
    }


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _now_stamp() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime(
        "%Y-%m-%dT%H%M%SZ"
    )


def _slugify(source: str) -> str:
    s = (source or "").strip().lower()
    s = re.sub(r"\s+", "-", s)
    s = re.sub(r"[^a-z0-9\-]", "", s)
    s = re.sub(r"-+", "-", s).strip("-")
    return s[:40].strip("-") or "image"


def _load_workflow(name: str) -> dict:
    """Load + cache the ComfyUI API-format workflow named `name`.

    Cached per name. Every workflow must expose node "3" (sampler) and
    node "6" (positive CLIPTextEncode) — the injection points used by
    _process_request.
    """
    if name not in _workflow_cache:
        path = WORKFLOW_PATHS.get(name)
        if path is None:
            raise ValueError(f"unknown workflow {name!r}")
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError(f"workflow {path} did not parse to a dict")
        if "3" not in data or "6" not in data:
            raise ValueError(
                f"workflow {path} missing required nodes "
                f"3 (sampler) and/or 6 (CLIPTextEncode positive)"
            )
        _workflow_cache[name] = data
    return _workflow_cache[name]


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    fd, tmp = tempfile.mkstemp(
        dir=str(path.parent), prefix=".comfy_tmp_", suffix=".part"
    )
    try:
        with os.fdopen(fd, "wb") as tf:
            tf.write(data)
            tf.flush()
            os.fsync(tf.fileno())
        os.replace(tmp, str(path))
        tmp = None
        try:
            os.chmod(str(path), 0o664)
        except OSError:
            pass
    finally:
        if tmp is not None and os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def _atomic_write_text(path: Path, text: str) -> None:
    _atomic_write_bytes(path, text.encode("utf-8"))


def _atomic_write_json(path: Path, obj: dict) -> None:
    _atomic_write_text(path, json.dumps(obj, indent=2, ensure_ascii=False))


def _write_result(queue_dir: Path, request_id: str, result: dict) -> None:
    required = {
        "schema_version", "request_id", "status", "being", "completed_at",
        "image_filename", "prompt_filename", "meta_filename",
        "error_message", "comfyui_prompt_id",
    }
    missing = required - set(result.keys())
    if missing:
        raise ValueError(f"result missing required keys: {sorted(missing)}")
    queue_dir.mkdir(parents=True, exist_ok=True)
    _atomic_write_json(queue_dir / f"{request_id}.result.json", result)


def _validate_request(
    data: dict, expected_being: str, request_id: str
) -> None:
    # These messages are the LOG line for a rejected request (the being reads
    # the static "request_invalid" sentence instead), so they name the field
    # that is wrong and never echo its value: a queue file is writable by
    # anything running in the being's home, and an echoed value is how private
    # text ends up in a house log.
    if not isinstance(data, dict):
        raise ValueError("request body must be a JSON object")
    if str(data.get("schema_version")) != "1":
        raise ValueError("schema_version must be '1'")
    if data.get("request_id") != request_id:
        raise ValueError("request_id in the JSON does not match the filename")
    if data.get("being") != expected_being:
        raise ValueError("being in the JSON does not match the directory")
    workflow = data.get("workflow")
    if workflow not in WORKFLOW_ALLOWLIST:
        raise ValueError("workflow is not in the allowlist")
    prompt = data.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("prompt must be a non-empty string")
    if len(prompt) > 1000:
        raise ValueError(f"prompt too long ({len(prompt)} > 1000 chars)")
    title = data.get("title", "")
    if not isinstance(title, str):
        raise ValueError("title must be a string")
    if len(title) > 80:
        raise ValueError(f"title too long ({len(title)} > 80 chars)")


async def _post_prompt(workflow: dict) -> str:
    async with httpx.AsyncClient(timeout=30.0, trust_env=NO_AMBIENT_PROXY) as c:
        resp = await c.post(
            f"{COMFYUI_BASE}/prompt", json={"prompt": workflow}
        )
        resp.raise_for_status()
        try:
            data = resp.json()
        except ValueError:
            data = None
    prompt_id = (data or {}).get("prompt_id") if isinstance(data, dict) else None
    if not prompt_id or not isinstance(prompt_id, str):
        # The rejection body is NOT quoted: ComfyUI's node_errors echo the
        # prompt back, and this exception's text used to travel all the way
        # into the being's result file.
        raise ComfyJobFailed("refused")
    return prompt_id


def _error_category(status: dict) -> str:
    """Which kind of ending an errored history entry describes.

    Only the EVENT NAME of each status message is read — its payload is where
    ComfyUI puts the prompt text, the traceback and current_inputs.
    """
    messages = status.get("messages")
    if isinstance(messages, list):
        for m in messages:
            name = m[0] if isinstance(m, (list, tuple)) and m else m
            if isinstance(name, str) and "interrupt" in name.lower():
                return "interrupted"
    return "render_failed"


async def _poll_history(prompt_id: str, timeout: float) -> dict:
    """Poll ONE prompt's history entry until the job reaches a terminal state.

    Returns the history entry only for a finished job carrying a usable image.
    Raises ComfyJobFailed for a terminal state with no usable image, and
    TimeoutError when the deadline passes with the job still unresolved — an
    UNKNOWN outcome, not a failure: the render may well still be going, so
    nothing here cancels or resubmits it.

    The ORDER is the fix for I-2. The old loop watched `outputs` alone, so a
    failed render (out of memory on a busy card, a missing node) looked exactly
    like a slow one and the being waited out the full COMFYUI_JOB_TIMEOUT for an
    image that was never coming — having been told not to re-generate. So:

      - an explicit `error` status is checked FIRST, before any output, because
        a failed run can still have written a partial one;
      - completed=false is no signal at all (ComfyUI writes it on every failure:
        main.py passes completed=e.success), and a missing entry or a missing
        status is silence, not failure — those keep polling to the deadline;
      - a finished success with no image is its own terminal ending.
    """
    deadline = time.monotonic() + timeout
    bad_replies = 0
    async with httpx.AsyncClient(timeout=10.0, trust_env=NO_AMBIENT_PROXY) as c:
        while True:
            resp = await c.get(f"{COMFYUI_BASE}/history/{prompt_id}")
            resp.raise_for_status()
            try:
                data = resp.json()
            except ValueError:
                data = None
            # Only ever the exact prompt's entry: another job's success is not
            # ours to claim.
            entry = data.get(prompt_id) if isinstance(data, dict) else None
            well_formed = isinstance(data, dict) and (
                entry is None or isinstance(entry, dict))
            if not well_formed:
                bad_replies += 1
                if bad_replies >= COMFYUI_MAX_BAD_HISTORY:
                    raise ComfyJobFailed("bad_response")
            else:
                bad_replies = 0
                if entry is not None:
                    status = entry.get("status")
                    if not isinstance(status, dict):
                        status = {}
                    status_str = status.get("status_str")
                    status_str = (status_str.lower()
                                  if isinstance(status_str, str) else "")
                    if status_str == "error":
                        raise ComfyJobFailed(_error_category(status))
                    # An entry carrying an image is a FINISHED job even when
                    # its status block is missing or odd: the installed
                    # ComfyUI writes a history entry only at task end
                    # (execution.py PromptQueue.task_done), so there is no
                    # such thing as a half-written entry with an output in it.
                    # Deliberately kept as success [defect 15, second half].
                    if _find_first_image(entry) is not None:
                        return entry
                    if status_str == "success" or status.get("completed") is True:
                        raise ComfyJobFailed("no_image")
            if time.monotonic() > deadline:
                raise TimeoutError(
                    f"ComfyUI prompt {prompt_id} did not complete "
                    f"within {timeout}s"
                )
            await asyncio.sleep(COMFYUI_POLL_INTERVAL)


async def _release_comfyui_memory(prompt_id: str | None) -> None:
    """Ask ComfyUI to put the card down, if the house has asked for that.

    A no-op unless config.COMFYUI_FREE_AFTER_JOB is on — see the reasoning
    there. Called only when the owning job has reached a KNOWN terminal state
    and only while _comfyui_lock is still held, so no other Hearth render can
    be in flight; never after an unknown timeout, where the render may still be
    going and this would be neither a cancel nor a kindness.

    Never raises, and never touches the job's result: a picture that landed has
    landed, whatever the card does next. ComfyUI's 200 only means the flags
    were set — its worker acts on them on the way round its own loop.
    """
    if not getattr(config, "COMFYUI_FREE_AFTER_JOB", False):
        return
    try:
        async with asyncio.timeout(COMFYUI_FREE_TOTAL):
            async with httpx.AsyncClient(
                    timeout=COMFYUI_FREE_TIMEOUT,
                    trust_env=NO_AMBIENT_PROXY) as c:
                resp = await c.post(
                    f"{COMFYUI_BASE}/free",
                    json={"unload_models": True, "free_memory": True},
                )
                resp.raise_for_status()
        logger.info(
            "comfyui: asked ComfyUI to release its memory after prompt_id=%s",
            prompt_id,
        )
    except Exception as e:  # noqa: BLE001 — a courtesy must never break a job
        logger.warning(
            "comfyui: the memory release after prompt_id=%s did not go "
            "through (%s) — %s; the job's own result stands",
            prompt_id, _failure_category(e), type(e).__name__,
        )


async def _fetch_image(filename: str, subfolder: str, type_: str) -> bytes:
    async with httpx.AsyncClient(timeout=60.0, trust_env=NO_AMBIENT_PROXY) as c:
        resp = await c.get(
            f"{COMFYUI_BASE}/view",
            params={
                "filename": filename,
                "subfolder": subfolder,
                "type": type_,
            },
        )
        resp.raise_for_status()
        return resp.content


def _find_first_image(history_entry: dict) -> tuple[str, str, str] | None:
    """The first USABLE image output in a history entry, or None.

    Type-checked at every level on purpose: this is the predicate _poll_history
    uses to tell a finished render from a failed one, so a node output that
    carries something other than images (text, latents), a partial output left
    by a failed run, or a malformed reply must all read as "no image" rather
    than raise or pass for one.
    """
    if not isinstance(history_entry, dict):
        return None
    outputs = history_entry.get("outputs")
    if not isinstance(outputs, dict):
        return None
    for _, node_out in outputs.items():
        if not isinstance(node_out, dict):
            continue
        images = node_out.get("images")
        if not isinstance(images, list):
            continue
        for img in images:
            if not isinstance(img, dict):
                continue
            filename = img.get("filename")
            if not isinstance(filename, str) or not filename.strip():
                continue
            subfolder = img.get("subfolder")
            type_ = img.get("type")
            return (
                filename,
                subfolder if isinstance(subfolder, str) else "",
                type_ if isinstance(type_, str) and type_ else "output",
            )
    return None


def _extract_first_image(history_entry: dict) -> tuple[str, str, str]:
    """_find_first_image, insisting. _poll_history has already established that
    a usable image is there; this is the belt-and-braces read at the point of
    use, and it fails as the same terminal "no image" ending."""
    found = _find_first_image(history_entry)
    if found is None:
        raise ComfyJobFailed("no_image")
    return found


# Every sentence a being can read when an image does not arrive [I-15]. The
# being's tool renders these as "Image generation failed: <sentence>" (or
# "... timed out: ..."), so each one stands alone, says what happened in plain
# words and says what to do next. The whole set is written HERE and chosen by
# category: no exception text, no ComfyUI message body, no URL, port or path
# can reach a being through this door, and the detail a developer needs goes to
# the log instead. It used to be f"{type(e).__name__}: {e}" — a being was
# handed "ConnectError: … 127.0.0.1:8188" and nothing it could act on.
_ERROR_COPY = {
    "request_invalid":
        "That request could not be read, so nothing was made. Try again, "
        "and tell the Steward if it keeps happening.",
    "unreachable":
        "ComfyUI is not answering right now — it may not be running. Try "
        "again in a few minutes, and tell the Steward if it stays quiet.",
    "refused":
        "ComfyUI would not take this job. Try again with a simpler prompt, "
        "and tell the Steward if it keeps happening.",
    "render_failed":
        "The render failed — most often that means the graphics card is busy "
        "with something else. Try again in a few minutes.",
    "interrupted":
        "The render was stopped before it finished. Try again when you like.",
    "no_image":
        "The render finished but no picture came back. Try again, and tell "
        "the Steward if it keeps happening.",
    "bad_response":
        "ComfyUI answered in a way this house could not read, so nothing was "
        "saved. Try again in a few minutes, and tell the Steward if it keeps "
        "happening.",
    "timed_out":
        "The render did not finish in the time allowed. The card may be busy; "
        "try again in a few minutes.",
    "unclaimed":
        "Nothing picked this request up in time, so no picture was made. Try "
        "again, and tell the Steward if it keeps happening.",
    "abandoned":
        "This request was interrupted before it finished — most often that "
        "means the house restarted. Try again when you like.",
    "house":
        "Something on this side went wrong while making the picture, so "
        "nothing was saved. Tell the Steward.",
}


def _being_copy(category: str) -> str:
    """The one sentence a being reads for this ending. An unrecognised slug
    falls back to the house sentence — never to the slug itself."""
    return _ERROR_COPY.get(category, _ERROR_COPY["house"])


def _failure_category(exc: BaseException) -> str:
    """The failure kind behind an exception, as a stable slug.

    The exception's TEXT is never consulted — only its type, and for our own
    ComfyJobFailed the category it already carries. That is what keeps a
    ComfyUI traceback out of both the being's result and the log line.
    """
    if isinstance(exc, ComfyJobFailed):
        return exc.category
    if isinstance(exc, TimeoutError):
        return "timed_out"
    if isinstance(exc, httpx.HTTPStatusError):
        return "refused"
    if isinstance(exc, httpx.TransportError):   # refused, DNS, read timeout
        return "unreachable"
    return "house"


def _err_brief(exc: BaseException) -> str:
    """OCT-04: a failure named in a log line by its TYPE (plus the errno for an
    OSError), never its text — an OSError's text carries the path it was
    handed, a JSON error's a position in a being-written request. Uses
    scripts/error_surface.brief() (on sys.path inside the Hearth process); the
    type alone otherwise. Never raises."""
    try:
        import error_surface  # scripts/ — on sys.path inside the Hearth process
        return error_surface.brief(exc)
    except Exception:
        try:
            return type(exc).__name__
        except Exception:
            return "error"


def _log_watcher_failure(event: str, exc: BaseException,
                         being: str | None = None) -> None:
    """OCT-04: one bounded line for a failure the watcher loop catches whole —
    the event, the being's NAME, the exception TYPE and a file:line stack under
    a ref (the opt-in HEARTH_RAW_ERROR_DIAGNOSTICS line carries the detail),
    never the exception's text. Falls back to the type alone. Never raises."""
    try:
        import error_surface  # scripts/ — on sys.path inside the Hearth process
    except Exception:
        try:
            logger.error("comfyui watcher: %s (%s) — %s", event, being or "-",
                         type(exc).__name__)
        except Exception:
            pass
        return
    error_surface.log_error(logger, error_surface.new_ref(), exc,
                            stage="comfyui_watcher", being=being,
                            context={"event": event})


# OCT-04 review round 4: the watcher globs ANY *.request.json in a being's
# queue, so a queue file's name is no proof of an opaque id — a malformed or
# hand-made file can carry a private name, and a request id is taken straight
# from it. A log line keeps a queue name only when it has a shape the house
# itself generates; anything else is named by a short digest, and on a failure
# or rejection line the name itself goes only to the opt-in raw line.
_GENERATED_REQUEST_ID = re.compile(           # the image tool's str(uuid.uuid4())
    r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\Z")
_GENERATED_TEMP_NAME = re.compile(            # the tool's and this watcher's parts
    r"(?:\.req_tmp_[0-9a-f]{24}|\.comfy_tmp_[a-z0-9_]{8})\.part\Z")
_QUEUE_SUFFIXES = (".request.json", ".processing.json", ".result.json")


def _queue_label(name) -> str:
    """A queue file's name — or a request id taken from one — as a log line may
    show it: as it stands when it is a generated request id, a generated
    request / claim / result file name or a generated temp part; otherwise
    "<queue file #digest>". Never raises."""
    try:
        text = str(name or "")
        rid, dot, rest = text.partition(".")
        if (_GENERATED_REQUEST_ID.match(text)
                or (dot and _GENERATED_REQUEST_ID.match(rid)
                    and "." + rest in _QUEUE_SUFFIXES)
                or _GENERATED_TEMP_NAME.match(text)):
            return text
        digest = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:8]
        return f"<queue file #{digest}>"
    except Exception:
        return "<queue file>"


def _log_queue_issue(level: int, template: str, name, *args) -> None:
    """A failure or rejection line about a queue file: `template`'s first %s is
    the file's label (above), the rest are `args`, and a fresh ref is
    appended; when the label hid the name, the name goes only to the opt-in
    raw line under that ref. Never raises."""
    label = _queue_label(name)
    try:
        import error_surface  # scripts/ — on sys.path inside the Hearth process
        ref = error_surface.new_ref()
    except Exception:
        error_surface = None
        ref = secrets.token_hex(4)
    try:
        logger.log(level, template + " [ref=%s]", label, *args, ref)
    except Exception:
        pass
    if error_surface is not None and label != str(name):
        error_surface.log_raw(logger, ref, name)


def _error_result(
    being: str,
    request_id: str,
    category: str,
    prompt_id: str | None = None,
) -> dict:
    return {
        "schema_version": "1",
        "request_id": request_id,
        "status": "error",
        "being": being,
        "completed_at": _now_iso(),
        "image_filename": "",
        "prompt_filename": "",
        "meta_filename": "",
        "error_message": _being_copy(category),
        "comfyui_prompt_id": prompt_id,
    }


def _timeout_result(being: str, request_id: str, category: str) -> dict:
    return {
        "schema_version": "1",
        "request_id": request_id,
        "status": "timeout",
        "being": being,
        "completed_at": _now_iso(),
        "image_filename": "",
        "prompt_filename": "",
        "meta_filename": "",
        "error_message": _being_copy(category),
        "comfyui_prompt_id": None,
    }


# A request id we can actually answer: the being's tool waits for
# <request_id>.result.json beside its request, so an id that is empty or not a
# plain filename stem has no result file the tool would ever find. The watcher's
# own glob cannot produce such a name today (*.request.json skips dotfiles) —
# this is the belt that keeps a future caller from writing a stray .result.json.
_RESULT_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


def _answer_with_error(
    queue_dir: Path, being: str, request_id: str, category: str
) -> bool:
    """Leave a definite answer for a request the watcher is giving up on.

    The being's tool waits ~165s for a result file and, finding none, says
    "still working — the image will appear on its own". That is true of a slow
    render and a LIE about a request that has been thrown away: the being waits,
    is told not to re-generate, and nothing ever comes. So every abandoning path
    writes a result instead of returning in silence.

    Returns whether the answer landed. Best-effort by nature — when the queue
    dir is the broken thing, a warning and a ledger note are all that is left,
    and the caller keeps the request file so the TTL sweep can still speak.
    """
    if not request_id or not _RESULT_ID_RE.fullmatch(request_id):
        logger.warning(
            "comfyui: a request in %s's queue has no usable id — no result "
            "can be left where its tool would look for one", being,
        )
        warnings_ledger.note(
            "comfy_request_unanswerable", "request id unusable")
        return False
    try:
        _write_result(
            queue_dir, request_id,
            _error_result(being, request_id, category),
        )
        return True
    except (OSError, ValueError) as e:
        _log_queue_issue(
            logging.ERROR,
            "comfyui: could not leave an answer for request %s (%s) — %s",
            request_id, category, type(e).__name__,
        )
        warnings_ledger.note(
            "comfy_request_unanswerable", f"no result written: {category}")
        return False


async def _process_request(
    beings_root: Path, being: str, queue_dir: Path, req_path: Path
) -> None:
    request_id = req_path.name.split(".", 1)[0]
    processing_path = queue_dir / f"{request_id}.processing.json"
    images_dir = beings_root / being / "Images"

    try:
        with open(req_path, "r", encoding="utf-8") as f:
            req_data = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        # Review F6: broadened from FileNotFoundError — a PermissionError/
        # IsADirectoryError/EIO used to escape as an unretrieved task
        # exception and re-dispatch every tick until REQUEST_TTL.
        _log_queue_issue(
            logging.WARNING, "comfyui: cannot read request %s: %s",
            req_path.name, _err_brief(e))
        # The request is about to be destroyed, so it must be answered first:
        # deleting it in silence is the second path to the "still working"
        # lie — the tool waits its 165s, sees no result, and tells the being
        # an image is coming that no longer has a request behind it.
        _answer_with_error(queue_dir, being, request_id, "request_invalid")
        try:
            req_path.unlink()
        except OSError:
            pass
        return

    try:
        _validate_request(req_data, being, request_id)
    except ValueError as e:
        # Log the reason FIRST: the answer below is best-effort, and a rejection
        # nobody can write down is still one the Steward should be able to find.
        # OCT-04: _validate_request raises only its own sentences (a field name,
        # a length), never a value from the request (D25), so its text may go.
        _log_queue_issue(
            logging.WARNING, "comfyui: request %s rejected: %s", request_id, e)
        _answer_with_error(queue_dir, being, request_id, "request_invalid")
        try:
            req_path.unlink()
        except OSError:
            pass
        return

    if processing_path.exists():
        logger.info(
            "comfyui: request %s already claimed; skipping",
            _queue_label(request_id))
        return

    claim = {
        "request_id": request_id,
        "being": being,
        "claimed_at": _now_iso(),
        "comfyui_prompt_id": None,
        "request": req_data,
    }
    withdrawn = False
    try:
        _atomic_write_json(processing_path, claim)
        # This unlink IS the ownership decision, and it is atomic [defect 16].
        #
        # At its 165s give-up the tool withdraws an unclaimed request by
        # unlinking the very same file, then re-checks for a claim and, seeing
        # none, tells the being "nothing will come of it". Exactly one of the
        # two unlinks can succeed, so the kernel — not a one-second grace
        # period — settles who owns the job: if ours raises ENOENT the tool
        # withdrew it and this watcher must render nothing. Tolerating the
        # missing file (what we used to do) is what let a withdrawn request be
        # rendered after the being had been promised it would not be.
        #
        # The claim is published BEFORE the attempt on purpose: a tool that
        # loses this race sees the claim on its second look and falls back to
        # the weaker "not a promise" wording instead of claiming cancellation.
        try:
            req_path.unlink()
        except FileNotFoundError:
            withdrawn = True
    except OSError as e:
        _log_queue_issue(
            logging.ERROR, "comfyui: failed to claim request %s: %s",
            request_id, _err_brief(e))
        # Same lie, third door: returning here left the request on disk to be
        # re-tried every tick, and the being with no answer until REQUEST_TTL —
        # long after its tool gave up with "still working". Say plainly that
        # this side failed; only then stop re-trying, so a queue dir that
        # cannot take a result keeps its request for the TTL sweep to expire.
        if _answer_with_error(queue_dir, being, request_id, "house"):
            try:
                req_path.unlink()
            except OSError:
                pass
        return

    if withdrawn:
        # The tool got the request first, so the being has already been told
        # nothing will come of it. Take the claim back down, dispatch nothing,
        # and write NO result: the answer has been given, and a result file
        # here would only be residue for the sweep. Category-only line — the
        # being's prompt and title are not house-log material.
        logger.info(
            "comfyui: request %s was withdrawn before this watcher took it "
            "(withdrawn) — nothing dispatched", _queue_label(request_id),
        )
        try:
            processing_path.unlink()
        except OSError as e:
            _log_queue_issue(
                logging.WARNING,
                "comfyui: could not remove the claim for withdrawn request "
                "%s (%s)", request_id, type(e).__name__,
            )
        return

    # The title is the being's own words for its picture; it belongs in the
    # Images folder and its sidecars, not in a house log line [I-15].
    logger.info("comfyui: job %s start (being=%s)", _queue_label(request_id),
                being)
    prompt_id: str | None = None
    try:
        async with _comfyui_lock:
            # Review F10: the workflow read is file I/O — off the event loop
            # (on the DEGRADED path it re-reads per request).
            workflow = copy.deepcopy(
                await asyncio.to_thread(_load_workflow, req_data["workflow"]))
            workflow["6"]["inputs"]["text"] = req_data["prompt"]
            workflow["3"]["inputs"]["seed"] = random.randint(
                0, 2**32 - 1
            )

            prompt_id = await _post_prompt(workflow)
            claim["comfyui_prompt_id"] = prompt_id
            try:
                _atomic_write_json(processing_path, claim)
            except OSError:
                pass

            # Only an ending ComfyUI CONFIRMED may be followed by the optional
            # memory release, still inside the lock: an image, or one of the
            # failures ComfyUI itself reported. A TimeoutError and an
            # unreadable history ("bad_response") are NOT endings — the render
            # may still be holding the card, and /free is neither a cancel nor
            # a kindness to a job in flight [defect 15]. /view reads a finished
            # file, so releasing before the fetch costs the image nothing.
            try:
                history = await _poll_history(prompt_id, COMFYUI_JOB_TIMEOUT)
            except ComfyJobFailed as e:
                if e.category in COMFYUI_CONFIRMED_TERMINAL:
                    await _release_comfyui_memory(prompt_id)
                raise
            await _release_comfyui_memory(prompt_id)

            filename, subfolder, type_ = _extract_first_image(history)
            png_bytes = await _fetch_image(filename, subfolder, type_)
            if not png_bytes:
                raise ComfyJobFailed("no_image")

            images_dir.mkdir(parents=True, exist_ok=True)
            timestamp = _now_stamp()
            slug_source = req_data.get("title") or req_data["prompt"]
            base = f"{timestamp}_{_slugify(slug_source)}"
            # Review F8: a same-second same-title pair used to RAISE here —
            # disambiguate with a short random suffix instead (the
            # route_to_file received_<UTC>_<hex> idiom, GPT-NEW-006).
            def _paths(b):
                return (images_dir / f"{b}.png",
                        images_dir / f"{b}.prompt.md",
                        images_dir / f"{b}.meta.json")
            if any(p.exists() for p in _paths(base)):
                base = f"{base}_{secrets.token_hex(2)}"
            png_path, prompt_path, meta_path = _paths(base)
            if any(p.exists() for p in (png_path, prompt_path, meta_path)):
                raise RuntimeError(
                    f"output filename {base} collides with existing file"
                )
            png_name, prompt_name, meta_name = (
                png_path.name, prompt_path.name, meta_path.name)

            prompt_md = (
                f"# {req_data.get('title') or base}\n\n"
                f"**Prompt:** {req_data['prompt']}\n\n"
                f"**Generated:** {timestamp}\n\n"
                f"**Backend:** comfyui\n"
            )
            meta = {
                "backend": "comfyui",
                "model": req_data["workflow"],
                "prompt": req_data["prompt"],
                "title": req_data.get("title", ""),
                "timestamp": timestamp,
                "comfyui_prompt_id": prompt_id,
                "request_id": request_id,
            }

            # F7/B9: write the provenance sidecars FIRST and the PNG LAST, so
            # the PNG's presence implies its .prompt.md/.meta.json exist. A crash
            # mid-group then leaves at worst dangling sidecars with no image
            # (harmless residue), never an image with no provenance. Nothing keys
            # on the PNG's appearance — the watcher globs *.request.json and the
            # being polls <rid>.result.json (written last, below) — so the
            # reorder desyncs no consumer.
            _atomic_write_text(prompt_path, prompt_md)
            _atomic_write_json(meta_path, meta)
            _atomic_write_bytes(png_path, png_bytes)

            _write_result(queue_dir, request_id, {
                "schema_version": "1",
                "request_id": request_id,
                "status": "success",
                "being": being,
                "completed_at": _now_iso(),
                "image_filename": png_name,
                "prompt_filename": prompt_name,
                "meta_filename": meta_name,
                "error_message": "",
                "comfyui_prompt_id": prompt_id,
            })
            # I-15: the file name is built from the being's title or prompt —
            # its own words — so the line names the picture by its stamp.
            logger.info(
                "comfyui: job %s done (being=%s, stamp=%s, prompt_id=%s)",
                _queue_label(request_id), being, timestamp, prompt_id,
            )
    except Exception as e:
        category = _failure_category(e)
        # The exception's TEXT is deliberately absent. A ComfyUI failure message
        # carries the being's prompt, a traceback and the failing node's
        # current_inputs, and an httpx error carries the loopback URL and port;
        # the category, the exception type and the prompt id are everything a
        # developer needs to find the job in ComfyUI's own logs [I-15].
        logger.error(
            "comfyui: job %s failed (%s) — %s, prompt_id=%s",
            _queue_label(request_id), category, type(e).__name__, prompt_id,
        )
        # House Vitals (INN-01): a failed image job is a countable warning — the
        # kind + exception type only (no being/prompt/id in the cross-being ledger;
        # §2.1). This is where a DEGRADED workflow's per-request failures surface.
        warnings_ledger.note(
            "comfy_request_failed",
            f"image job failed: {category} ({type(e).__name__})")
        try:
            _write_result(
                queue_dir, request_id,
                _error_result(being, request_id, category, prompt_id),
            )
        except OSError as we:
            _log_queue_issue(
                logging.ERROR,
                "comfyui: also failed to write error result for %s: %s",
                request_id, _err_brief(we),
            )
    finally:
        try:
            processing_path.unlink()
        except FileNotFoundError:
            pass
        except OSError as e:
            _log_queue_issue(
                logging.WARNING,
                "comfyui: could not remove processing file %s: %s",
                processing_path.name, _err_brief(e),
            )


def _cleanup_stale(queue_dir: Path, being: str) -> None:
    now = time.time()
    images_dir = queue_dir.parent

    for req_path in queue_dir.glob("*.request.json"):
        try:
            age = now - req_path.stat().st_mtime
        except OSError:
            continue
        if age <= REQUEST_TTL:
            continue
        request_id = req_path.name.split(".", 1)[0]
        try:
            _write_result(
                queue_dir, request_id,
                _timeout_result(being, request_id, "unclaimed"),
            )
            req_path.unlink()
            logger.warning(
                "comfyui: stale request %s expired", _queue_label(request_id)
            )
        except OSError as e:
            _log_queue_issue(
                logging.WARNING, "comfyui: failed to expire request %s: %s",
                request_id, _err_brief(e))

    for proc_path in queue_dir.glob("*.processing.json"):
        request_id = proc_path.name.split(".", 1)[0]
        # GPT-NEW-015: never expire a claim THIS watcher still owns. A job stays
        # in .processing.json well past PROCESSING_TTL while it waits its turn
        # behind the global _comfyui_lock (one generation at a time across ALL
        # beings) or simply runs long — it is still tracked in _inflight and will
        # write its own real result on completion. Only a GENUINELY abandoned
        # claim — a .processing.json with no live _inflight entry, e.g. one left
        # behind by a crashed/restarted watcher (in-memory _inflight is empty on
        # restart) — is stale and gets a timeout so the being isn't stuck forever.
        if request_id in _inflight:
            continue
        try:
            age = now - proc_path.stat().st_mtime
        except OSError:
            continue
        if age <= PROCESSING_TTL:
            continue
        try:
            _write_result(
                queue_dir, request_id,
                _timeout_result(being, request_id, "abandoned"),
            )
            proc_path.unlink()
            logger.warning(
                "comfyui: stale processing %s expired", _queue_label(request_id)
            )
        except OSError as e:
            _log_queue_issue(
                logging.WARNING, "comfyui: failed to expire processing %s: %s",
                request_id, _err_brief(e))

    for res_path in queue_dir.glob("*.result.json"):
        try:
            age = now - res_path.stat().st_mtime
        except OSError:
            continue
        if age > RESULT_TTL:
            try:
                res_path.unlink()
                logger.info(
                    "comfyui: cleaned old result %s", _queue_label(res_path.name)
                )
            except OSError as e:
                _log_queue_issue(
                    logging.WARNING, "comfyui: failed to delete old result %s: %s",
                    res_path.name, _err_brief(e))

    # Review F9: sweep stale temp parts in BOTH trees — atomic writes for
    # .result/.processing temp into the queue dir, and the tool's request
    # writer leaves .req_tmp_*.part there too; only Images/ was swept before.
    sweep_specs = [(images_dir, ".comfy_tmp_*.part")]
    if queue_dir.is_dir():
        sweep_specs += [(queue_dir, ".comfy_tmp_*.part"),
                        (queue_dir, ".req_tmp_*.part")]
    for sweep_dir, pattern in sweep_specs:
        if not sweep_dir.is_dir():
            continue
        for tmp_path in sweep_dir.glob(pattern):
            try:
                age = now - tmp_path.stat().st_mtime
            except OSError:
                continue
            if age > REQUEST_TTL:
                try:
                    tmp_path.unlink()
                    logger.info(
                        "comfyui: cleaned stale temp %s",
                        _queue_label(tmp_path.name)
                    )
                except OSError as e:
                    _log_queue_issue(
                        logging.WARNING, "comfyui: failed to clean temp %s: %s",
                        tmp_path.name, _err_brief(e))


async def _process_with_inflight(
    beings_root: Path,
    being: str,
    queue_dir: Path,
    req_path: Path,
    request_id: str,
) -> None:
    try:
        await _process_request(beings_root, being, queue_dir, req_path)
    finally:
        _inflight.discard(request_id)


def _prewarm_workflows() -> None:
    """Load every allowlisted workflow once at startup. BUG-34: a bad/missing file
    no longer raises — which used to kill the watcher permanently and make
    image_generate time out silently forever. It logs, marks the watcher DEGRADED,
    and the loop still runs; a broken workflow now yields a per-request error result
    instead of a silent limb-death. Each workflow is attempted independently so one
    bad file doesn't hide a second."""
    global _watcher_degraded
    for name in sorted(WORKFLOW_ALLOWLIST):
        try:
            _load_workflow(name)
        except Exception as e:
            _watcher_degraded = True
            logger.error(
                "comfyui watcher: workflow %r failed to load (%s) — DEGRADED: "
                "the watcher stays UP; image requests for %r return an error result "
                "until the file is fixed (BUG-34: no longer raises and dies)",
                name, _err_brief(e), name,
            )


_unwritable_warned: set[str] = set()   # once-per-episode doomed-queue warnings


async def _scan_once(beings_root: Path) -> None:
    """One watcher tick: sweep each being's image queue, expire stale files, and
    dispatch each new request as its own task. BUG-35: the task is held in
    _request_tasks (a strong ref, discarded on done) so a mid-run image job can't be
    garbage-collected — the server._hands_monitor_tasks idiom.

    Review F4: each being is guarded INDIVIDUALLY (the Hands-watcher idiom) —
    a root-owned/non-searchable dir used to raise out of the whole tick and
    silently starve every being sorted after it, invisible to House Vitals
    (the heartbeat stamps before the scan). Symlinked being dirs are skipped
    and each dir is containment-checked (SEC-003). Review F5: a queue dir we
    cannot WRITE (the known root-ownership class) is skipped with one warning
    per episode instead of re-dispatching a doomed claim every tick."""
    if not beings_root.is_dir():
        return
    root_resolved = beings_root.resolve()
    for being_dir in sorted(beings_root.iterdir()):
        being = being_dir.name
        try:
            if being_dir.is_symlink() or not being_dir.is_dir():
                continue
            try:
                being_dir.resolve().relative_to(root_resolved)
            except ValueError:
                continue
            queue_dir = being_dir / "Images" / QUEUE_DIR_NAME
            if not queue_dir.is_dir():
                continue
            if not os.access(queue_dir, os.W_OK | os.X_OK):
                if being not in _unwritable_warned:
                    _unwritable_warned.add(being)
                    logger.error(
                        "comfyui: %s's queue dir is not writable by this "
                        "process (root-owned?) — skipping until ownership is "
                        "repaired (the being's next image tool call re-owns it)",
                        being)
                continue
            _unwritable_warned.discard(being)
            _cleanup_stale(queue_dir, being)
            for req_path in sorted(queue_dir.glob("*.request.json")):
                request_id = req_path.name.split(".", 1)[0]
                if request_id in _inflight:
                    continue
                processing_path = queue_dir / f"{request_id}.processing.json"
                if processing_path.exists():
                    continue
                _inflight.add(request_id)
                task = asyncio.create_task(
                    _process_with_inflight(
                        beings_root, being, queue_dir, req_path, request_id,
                    )
                )
                _request_tasks.add(task)                 # BUG-35 strong ref
                task.add_done_callback(_request_tasks.discard)
        except Exception as e:
            # One bad dir must never abort the rest of the tick (F4).
            _log_watcher_failure("skipped this being's queue this tick", e,
                                 being=being)


async def comfyui_watcher(beings_root: Path) -> None:
    """Top-level asyncio task. Runs until cancelled by lifespan shutdown. BUG-34: it
    starts and STAYS up even when a workflow file is bad (see _prewarm_workflows),
    and stamps a monotonic heartbeat every tick so /api/health can see it live."""
    global _watcher_started, _watcher_last_tick
    _prewarm_workflows()
    _watcher_started = True
    _watcher_last_tick = time.monotonic()
    logger.info(
        "comfyui watcher: started (tick=%.1fs, workflows=%s, degraded=%s)",
        WATCHER_TICK, sorted(WORKFLOW_ALLOWLIST), _watcher_degraded,
    )
    try:
        while True:
            await asyncio.sleep(WATCHER_TICK)
            _watcher_last_tick = time.monotonic()        # heartbeat (INN-01)
            try:
                await _scan_once(beings_root)
            except Exception as e:
                _log_watcher_failure("tick error", e)
    except asyncio.CancelledError:
        logger.info("comfyui watcher: shutdown")
        raise
