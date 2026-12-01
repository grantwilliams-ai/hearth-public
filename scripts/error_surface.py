"""error_surface — what a failure may say, and where (OCT-04).

The Hearth's rule for errors (HEARTH_STATE §4, AGENTS.md §2.1): a failure is
accessible for care, never leaked by accident. Exception text from the Letta
SDK, a model provider, the OS, Docker or a subprocess can carry a raw agent or
run id, a credential, a provider response body, a memory-block passage or a
transcript line. So:

  * the wire (an HTTP body, an SSE frame, a management result) gets a STABLE
    message for the stage plus a short reference token — public_error();
  * the routine log gets ONE line under that same token: the stage, the
    exception TYPE, the being's NAME (never an id) and a bounded stack summary
    (file:line function, from the traceback) — log_error(). Never the
    exception's message; a line that only mentions a failure in passing (a
    warning, a CLI refusal, a line a captured child prints) names it with
    brief(): the type, plus the errno for an OSError;
  * a troubleshooting session can switch on HEARTH_RAW_ERROR_DIAGNOSTICS=1 in
    .env.letta (off by default; server.py reads it at start-up), or — when
    .env.letta does not set it — in the process environment, so a CLI run can
    turn it on for one run; .env.letta wins when both are set
    (configure_raw_diagnostics). That adds a second, deliberate log line
    carrying repr() of the exception under the same token — the intentional
    care operation. Nothing raw is written unless it is on, and there is no
    separate debug log file.

Text the Hearth itself authored may still reach the wire: a sentence raised as
the explicit SafeValidationError (validation_text), or a provisioning
'validation: ...' refusal. Anything else — including a plain ValueError, which
can wrap a parser's quote of a file — is classified, never quoted.

Standard library only — imported by server.py, the management router, the
provisioner and (lazily) letta_proxy.py. Every function here is fail-safe: a
diagnostic must never become the failure.
"""

from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import re
import secrets
import sys
import traceback
from pathlib import Path

RAW_DIAGNOSTICS_KNOB = "HEARTH_RAW_ERROR_DIAGNOSTICS"
_TRUTHY = frozenset({"1", "true", "yes", "on"})
_raw_diagnostics = False

# The stable, non-sensitive wire text for each stage. A stage is a fixed key
# chosen at the call site — never derived from the exception.
STAGE_MESSAGES: dict[str, str] = {
    "converse": "internal error during turn",            # ERR-A's text, unchanged
    "memory_save": "internal error while saving the memory block",
    "model_update": "model change failed partway; re-run to converge",
    "being_config": "the being's settings file could not be read",
    "profile_write": "the conversation settings could not be recorded",
    "session_start": "could not start the session runner",
    "session_stop": "could not record the stop request",
    "session_logs": "could not read the session logs",
    "session_log": "could not read the session log",
    "hands_run_dir": "could not create the Hands run folder",
    "hands_run_logs": "could not open the Hands run logs",
    "hands_launch": "could not launch Hands",
    "tts": "voice synthesis failed",                     # R09: /api/tts's catch-all
    "export": "export failed",
    "export_readback": "the export finished but its file could not be read",
    # The house could not read its own turn records, so it could not prove
    # that no turn of this being is still running. Said BEFORE anything ran.
    "turn_store": "the house could not read its turn records, so nothing was "
                  "started or changed",
    "uncaught": "internal error",
    "request_validation": "invalid request",
}
GENERIC_MESSAGE = "internal error"

MAX_FRAMES = 6          # stack summary: the first 2 frames + the innermost 4
MAX_RAW_CHARS = 16000   # cap on the opt-in raw line
_MAX_FIELD = 80         # cap on a being name / context value in the log line

# Letta identifiers are "<kind>-<uuid>"; one passed where a name belongs is
# redacted, never logged (AGENTS.md §2.1).
_LETTA_ID_RE = re.compile(
    r"\b(?:agent|block|tool|run|step|message|conv|conversation|identity|source|"
    r"file|job|group|passage|provider|sandbox|template)-[0-9a-fA-F-]{8,}\b")


# ── the opt-in raw line ──────────────────────────────────────────────────────
def set_raw_diagnostics(value) -> bool:
    """Turn the raw diagnostics line on or off. Accepts a bool, or the knob's
    string value from .env.letta: only 1/true/yes/on (any case) turn it on.
    Returns the new state."""
    global _raw_diagnostics
    if isinstance(value, bool):
        flag = value
    else:
        flag = str(value if value is not None else "").strip().lower() in _TRUTHY
    _raw_diagnostics = flag
    return flag


def raw_diagnostics_enabled() -> bool:
    return _raw_diagnostics


def configure_raw_diagnostics(env_file_value=None, environ=None) -> bool:
    """Set the switch from its two sources; returns the new state.

    .env.letta wins: pass the value server.py's own loader read for the knob
    (None, or an empty value, means .env.letta does not set it). Otherwise the
    process environment decides, so a CLI run can turn the raw line on for one
    run: `HEARTH_RAW_ERROR_DIAGNOSTICS=1 .venv/bin/python …`. Neither: off."""
    if env_file_value is not None and str(env_file_value).strip():
        return set_raw_diagnostics(env_file_value)
    env = os.environ if environ is None else environ
    return set_raw_diagnostics(env.get(RAW_DIAGNOSTICS_KNOB, ""))


# A process that never loads .env.letta (a CLI probe, a one-off script) still
# honours the environment; server.py re-runs this with .env.letta's value.
configure_raw_diagnostics()


def configure_raw_diagnostics_from_file(env_file) -> bool:
    """For a worker the Hearth launches (a Session, an Orchestra day): the same
    switch the Hearth uses — `env_file`'s (.env.letta's) value wins, else this
    process's environment. Lenient: a missing or unreadable file just falls
    back. Reads only the one knob, never echoes the file, never raises."""
    value = None
    try:
        path = Path(env_file)
        if path.is_file():
            for raw in path.read_text(encoding="utf-8",
                                      errors="replace").splitlines():
                key, sep, val = raw.strip().partition("=")
                if sep and key.strip() == RAW_DIAGNOSTICS_KNOB:
                    value = val.strip().strip('"').strip("'")
    except Exception:
        value = None
    return configure_raw_diagnostics(value)


# ── what the wire may say ────────────────────────────────────────────────────
def new_ref() -> str:
    """A short random reference token (8 hex chars) tying a wire message to
    its log line."""
    return secrets.token_hex(4)


def public_error(e: BaseException | None, stage: str) -> tuple[str, str]:
    """(message, ref) for the wire. `e` is accepted so every call site reads
    the same, and is deliberately NOT used: the message depends on the stage
    alone, so nothing the exception carries can reach the client."""
    return STAGE_MESSAGES.get(stage, GENERIC_MESSAGE), new_ref()


def with_ref(message: str, ref: str) -> str:
    """The one wire shape for a message and its token: '<message> (ref: <ref>)'
    — the shape the converse SSE error frame has carried since ERR-A."""
    return f"{message} (ref: {ref})"


def classified(e: BaseException, ref: str) -> str:
    """'<ExceptionType> (ref: <ref>)' — a bounded classification for a result
    field that must say what kind of failure happened without quoting it
    (ProvisionResult.error)."""
    return with_ref(type(e).__name__, ref)


def step_failure(step: str, e: BaseException, ref: str, *,
                 model: str | None = None) -> str:
    """'<step> failed (model <handle>): <ExceptionType> (ref: <ref>)' — the
    bounded classification that still says WHICH step and WHICH model handle
    failed. `step` and `model` are the caller's own values (a fixed step name;
    the handle it chose from the request or its defaults) — never anything
    taken from the exception — rendered one-line, id-redacted and bounded."""
    head = f"{_clean(step, 60)} failed"
    if model:
        head += f" (model {_clean(model, 120)})"
    return f"{head}: {classified(e, ref)}"


class SafeValidationError(ValueError):
    """A Hearth-authored validation sentence that may reach the Steward word for
    word — the ONE exception type validation_text() passes through. Raise it
    only with fixed, content-free text the Hearth wrote ("a conversation
    profile with that label already exists"): never a value read from a file,
    never another exception's text, never the rejected input. It subclasses
    ValueError so every existing `except ValueError` keeps working."""


def validation_text(e: BaseException) -> str | None:
    """The message of an explicit Hearth-authored validation error, else None.

    Only SafeValidationError counts. A plain ValueError is NOT proof of safe
    text: the manifest loader, for one, wraps a YAML parser's message — which
    can quote the document (an undefined alias, an unknown tag) — in exactly
    that type, and the subclasses quote foreign input (UnicodeDecodeError,
    json.JSONDecodeError, pydantic's ValidationError). None of them pass."""
    if not isinstance(e, SafeValidationError):
        return None
    try:
        return str(e)
    except Exception:
        return None


# ── what the log may say ─────────────────────────────────────────────────────
def _type_name(e: BaseException) -> str:
    t = type(e)
    mod = getattr(t, "__module__", "") or ""
    name = getattr(t, "__qualname__", None) or t.__name__
    return name if mod in ("builtins", "") else f"{mod}.{name}"


def brief(e: BaseException) -> str:
    """The metadata-only name of a failure, for a line that mentions one in
    passing (a warning, a CLI refusal, a line a captured child prints): the
    exception's class name, plus the errno for an OSError —
    "PermissionError [EACCES]". Never its message: an SDK error's message
    carries a response body, an OSError's the path it was handed (which can
    be a being's or a request's file name), a parser's a quote of the
    document. Never raises."""
    try:
        name = type(e).__name__
        code = getattr(e, "errno", None) if isinstance(e, OSError) else None
        if isinstance(code, int):
            sym = errno.errorcode.get(code)
            return f"{name} [{sym}]" if sym else f"{name} [errno {code}]"
        return name
    except Exception:
        return "error"


def file_label(name, generated=None, suffixes: tuple = (),
               kind: str = "file") -> str:
    """A file name FOUND on disk — a queue file, a temp part — as a log line
    may show it (OCT-04 review round 4). A watcher that globs a directory can
    meet any name, and a malformed or hand-made file can carry a private one,
    so the name stands only when it has a shape the house itself generates:
    `generated` (a compiled pattern) fullmatches it, or matches it once one of
    `suffixes` is taken off. Anything else is "<{kind} #digest>" — a short
    sha-256 prefix that tells two files apart without saying either name.
    Never raises."""
    try:
        text = str(name or "")
        if generated is not None:
            if generated.fullmatch(text):
                return text
            for sfx in suffixes:
                if text.endswith(sfx) and generated.fullmatch(text[:-len(sfx)]):
                    return text
        digest = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:8]
        return f"<{kind} #{digest}>"
    except Exception:
        return f"<{kind}>"


def _clean(value, limit: int = _MAX_FIELD) -> str:
    """A log-safe rendering of a Hearth-authored field: ids redacted, one line,
    bounded."""
    try:
        text = str(value)
    except Exception:
        return "<unprintable>"
    text = _LETTA_ID_RE.sub("<redacted>", text)
    text = re.sub(r"[\r\n\t]+", " ", text).strip()
    if len(text) > limit:
        text = text[:limit] + "…"
    return text or "-"


def _chain(e: BaseException, limit: int = 3) -> list[BaseException]:
    """The exception's explicit or implicit causes, nearest first, bounded."""
    out: list[BaseException] = []
    seen = {id(e)}
    cur = e
    while len(out) < limit:
        nxt = cur.__cause__
        if nxt is None and not cur.__suppress_context__:
            nxt = cur.__context__
        if nxt is None or id(nxt) in seen:
            break
        seen.add(id(nxt))
        out.append(nxt)
        cur = nxt
    return out


def stack_summary(e: BaseException, max_frames: int = MAX_FRAMES) -> str:
    """'file.py:12 func > file.py:34 func …' from the exception's traceback —
    file basename, line number and function name only (source lines are never
    read). Keeps the outermost two frames (where the Hearth entered) and the
    innermost frames (where it was raised); '…' marks the cut."""
    tb = getattr(e, "__traceback__", None)
    if tb is None:
        return "-"
    frames = traceback.StackSummary.extract(traceback.walk_tb(tb),
                                            lookup_lines=False)
    parts = [f"{os.path.basename(f.filename)}:{f.lineno} {f.name}"
             for f in frames]
    if len(parts) > max_frames:
        head = max(1, min(2, max_frames - 1))
        parts = parts[:head] + ["…"] + parts[-(max_frames - head):]
    return " > ".join(parts) if parts else "-"


def _bounded_repr(obj) -> str:
    try:
        text = repr(obj)
    except Exception as exc:   # a broken __repr__ must not break the diagnostic
        text = f"<repr failed: {type(exc).__name__}>"
    if len(text) > MAX_RAW_CHARS:
        text = text[:MAX_RAW_CHARS] + "…[truncated]"
    return text


def log_raw(logger: logging.Logger, ref: str, raw) -> None:
    """The opt-in second line: `raw` (an exception, or captured subprocess
    output) under the ref — written ONLY while HEARTH_RAW_ERROR_DIAGNOSTICS is
    on. Never raises."""
    if not _raw_diagnostics or raw is None:
        return
    try:
        if isinstance(raw, BaseException):
            text = _bounded_repr(raw)
            for cause in _chain(raw):
                text += " <- " + _bounded_repr(cause)
        else:
            text = _bounded_repr(raw)
        logger.error("error detail [ref=%s] (%s is on): %s",
                     ref, RAW_DIAGNOSTICS_KNOB, text)
    except Exception:
        pass


def _context_text(context) -> str:
    if not context:
        return ""
    try:
        return " ".join(f"{_clean(k, 32)}={_clean(v)}" for k, v in context.items())
    except Exception:
        return ""


def log_error(logger: logging.Logger, ref: str, e: BaseException, *,
              stage: str, being=None, context: dict | None = None,
              raw: bool = True) -> None:
    """ONE routine log line for a failure: ref, stage, the being's NAME (an
    id-shaped value is redacted), the exception TYPE and its causes' types,
    any Hearth-authored context (a block label, a model handle — never
    content), and a bounded stack summary. Never the exception's message.
    With HEARTH_RAW_ERROR_DIAGNOSTICS on, a second line carries repr(e) —
    unless raw=False (a destination that is not a log). Never raises."""
    try:
        parts = [f"error [ref={ref}] stage={_clean(stage, 40)} "
                 f"being={_clean(being) if being is not None else '-'} "
                 f"type={_type_name(e)}"]
        causes = _chain(e)
        if causes:
            parts.append("cause=" + ",".join(_type_name(c) for c in causes))
        ctx = _context_text(context)
        if ctx:
            parts.append(ctx)
        parts.append(f"at={stack_summary(e)}")
        logger.error("%s", " ".join(parts))
    except Exception:
        try:
            logger.error("error [ref=%s] stage=%s (diagnostic line failed)",
                         ref, _clean(stage, 40))
        except Exception:
            pass
    if raw:
        log_raw(logger, ref, e)


def log_failure(logger: logging.Logger, ref: str, *, stage: str, being=None,
                context: dict | None = None, raw=None) -> None:
    """ONE routine log line for a failure that is not an exception (a
    subprocess's exit code): ref, stage, being name and Hearth-authored
    context. `raw` (e.g. a captured stderr tail) goes ONLY to the opt-in raw
    line. Never raises."""
    try:
        line = (f"error [ref={ref}] stage={_clean(stage, 40)} "
                f"being={_clean(being) if being is not None else '-'}")
        ctx = _context_text(context)
        if ctx:
            line += " " + ctx
        logger.error("%s", line)
    except Exception:
        pass
    log_raw(logger, ref, raw)


def public_detail(logger: logging.Logger, e: BaseException, *, stage: str,
                  being=None, context: dict | None = None) -> str:
    """public_error + log_error in one call: logs the bounded line under a new
    ref and returns the wire text '<stable message> (ref: <ref>)'."""
    message, ref = public_error(e, stage)
    log_error(logger, ref, e, stage=stage, being=being, context=context)
    return with_ref(message, ref)


def validation_detail(logger: logging.Logger, e: BaseException, *, stage: str,
                      being=None, context: dict | None = None) -> str:
    """The wire text for a route that may pass the Hearth's own validation
    sentence: that sentence when validation_text() accepts it, otherwise the
    stage's stable message + ref with the bounded line logged."""
    text = validation_text(e)
    if text is not None:
        return text
    return public_detail(logger, e, stage=stage, being=being, context=context)


class StderrLog:
    """A logger-shaped stand-in for a worker whose stdout/stderr the Hearth
    captures into a durable run log: each call writes ONE line to the CURRENT
    sys.stderr, prefixed "ERROR: " like the workers' own die() lines."""

    def error(self, msg, *args) -> None:
        try:
            text = (msg % args) if args else str(msg)
        except Exception:
            text = str(msg)
        try:
            print(f"ERROR: {text}", file=sys.stderr, flush=True)
        except Exception:
            pass

    warning = error


def _stderr_is_terminal() -> bool:
    try:
        return bool(sys.stderr.isatty())
    except Exception:
        return False


def worker_entry(main, *, context: dict, env_file=None,
                 raw_line: bool = True) -> int:
    """The entry-point boundary for a child the Hearth launches with its
    stdout/stderr captured — into a durable log (a Session's
    Memory/session_run_<id>.log, an Orchestra day's run log, a Hands run's
    stderr.log) or back into a response (a snapshot or chat-export refusal).

    Applies the raw switch (env_file's value wins, else the environment), then
    runs main(). SystemExit passes through: die() and argparse chose their own
    content-free words and exit code. Any other Exception becomes ONE bounded
    line on stderr — the stage and being from `context`, the type and its
    causes, a file:line stack, a ref — instead of Python's traceback, whose
    last line is the exception's own text; the worker exits 1. The raw detail
    follows only on the opt-in line, and only where stderr is a log:
    raw_line=False for a child whose stderr a route can hand back. A person
    running the script at a terminal (stderr is a TTY — never so under the
    Hearth, whose children write to pipes and files) gets Python's own
    traceback: that is their screen, not an automatic surface."""
    if env_file is not None:
        configure_raw_diagnostics_from_file(env_file)
    try:
        rc = main()
    except SystemExit:
        raise
    except Exception as e:
        if _stderr_is_terminal():
            raise
        ref = new_ref()
        log_error(StderrLog(), ref, e,
                  stage=str(context.get("stage") or "worker"),
                  being=context.get("being"), raw=raw_line)
        return 1
    return rc if isinstance(rc, int) else 0


_FIELD_PART_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")


def validation_fields(errors) -> list[str]:
    """The field locations of request-validation errors that are safe to name:
    at most the first two levels ("body.label", "query.tail_bytes"), each a
    plain identifier — never a rejected value, never the body, never a deeper
    (possibly user-chosen) dictionary key or a list index. Deduplicated, at
    most ten."""
    out: list[str] = []
    for err in errors or []:
        loc = err.get("loc") if isinstance(err, dict) else None
        if not isinstance(loc, (list, tuple)):
            continue
        parts: list[str] = []
        for part in list(loc)[:2]:
            if isinstance(part, str) and _FIELD_PART_RE.fullmatch(part):
                parts.append(part)
            else:
                break
        name = ".".join(parts)
        if name and name not in out:
            out.append(name)
    return out[:10]


NO_ROUTE = "(no matched route)"


def route_template(scope) -> str:
    """The registered route TEMPLATE a request matched (for example
    "/api/session-logs/{being}/{filename}") — never the concrete path, whose
    segments can carry a private filename. FastAPI records the matched route
    in the ASGI scope; a fixed placeholder when none matched."""
    try:
        route = scope.get("route") if isinstance(scope, dict) else None
        template = (getattr(route, "path_format", None)
                    or getattr(route, "path", None))
        if isinstance(template, str) and template:
            return template
    except Exception:
        pass
    return NO_ROUTE


def request_validation_detail(logger: logging.Logger, errors, *,
                              method=None, route=None) -> tuple[str, list[str]]:
    """The wire text for a request that failed framework validation, and the
    field locations it names. FastAPI's default answer echoes the errors —
    Pydantic's `input` is the rejected value, or the WHOLE body for a missing
    field. This says "invalid request: <fields> (ref: …)" instead, logs one
    bounded line (method, the route TEMPLATE, field locations), and writes the
    errors themselves only on the opt-in raw line."""
    ref = new_ref()
    fields = validation_fields(errors)
    log_failure(logger, ref, stage="request_validation",
                context={"method": method, "route": route or NO_ROUTE,
                         "fields": ",".join(fields) or "-"},
                raw=errors)
    message = STAGE_MESSAGES["request_validation"]
    if fields:
        message += ": " + ", ".join(fields)
    return with_ref(message, ref), fields


class UncaughtErrorBoundary:
    """ASGI middleware — the last line of the error surface.

    Any exception a route did not catch (an SDK, provider, OS or code failure)
    answers the stable 500 + ref, with ONE bounded log line, and is NOT
    re-raised. That matters because Starlette's ServerErrorMiddleware re-raises
    whatever reaches it and uvicorn then logs "Exception in ASGI application"
    with the full traceback — whose last line is the exception's own text.

    Install it with app.add_middleware(UncaughtErrorBoundary, logger=...): it
    then sits inside ServerErrorMiddleware and outside ExceptionMiddleware, so
    HTTPException and every registered exception handler still answer first.
    Only Exception is caught — a cancellation (client gone, shutdown) still
    propagates. Once a response has started (a stream mid-flight) nothing more
    can be sent: the failure is logged bounded and the stream simply ends. The
    stream's own error handling, which runs inside it, is untouched."""

    def __init__(self, app, logger: logging.Logger | None = None) -> None:
        self.app = app
        self.logger = logger or logging.getLogger("hearth")

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        started = False

        async def _send(message) -> None:
            nonlocal started
            if message.get("type") == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, receive, _send)
        except Exception as e:
            message, ref = public_error(e, "uncaught")
            # The route TEMPLATE, never scope["path"] (a filename can ride in it).
            log_error(self.logger, ref, e, stage="uncaught",
                      context={"method": scope.get("method"),
                               "route": route_template(scope)})
            if started:
                return
            # Rendered the way Starlette's JSONResponse renders every other
            # error body: {"detail":"…"}.
            body = json.dumps({"detail": with_ref(message, ref)},
                              ensure_ascii=False,
                              separators=(",", ":")).encode("utf-8")
            try:
                await send({"type": "http.response.start", "status": 500,
                            "headers": [
                                (b"content-type", b"application/json"),
                                (b"content-length",
                                 str(len(body)).encode("ascii"))]})
                await send({"type": "http.response.body", "body": body})
            except Exception:
                pass   # the client is gone; nothing more to tell it
