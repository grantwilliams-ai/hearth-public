"""Hearth Threshold router — the Transporter's operator API (offline half).

Mounted by server.py at prefix /api/transporter (factory pattern, mirroring
ops_router / manage_router):

    from transporter.transporter_router import create_transporter_router
    app.include_router(create_transporter_router(), prefix="/api/transporter")
    # plus one console route:  GET /threshold → transporter-console.html

Self-contained: imports nothing from server.py. The OFFLINE half (stations,
source, parse, identity drafts, emit) is pure local-file work inside the
move-in stations tree (`transporter/stations/<being>/`) and touches no Letta
client. The live-runtime half of a move-in — donor provision, the import
itself, the verify table, the trust check, move-in — is implemented here too,
but reached ONLY through an injected client (create_transporter_router(
get_client=…); server.py injects the canonical Hearth client at mount). With
no client injected each box endpoint degrades to an honest 501 stub so the
offline half and the clientless smoke keep working — they are NOT permanent
stubs (see CLAUDE_CODE_HANDOFF.md). Offline code never pretends it can reach
the runtime.

Safety posture (AGENTS.md §2 / HEARTH_STATE.md §18):
  - Loopback-only by inheritance (server binds 127.0.0.1).
  - Script paths are MODULE CONSTANTS; subprocesses use argv lists (never
    shell=True); the only request inputs that reach a subprocess are
    validated enums, clamped ints, and plain filenames proven to exist
    inside the station (no separators, no traversal).
  - NO chat/corpus content ever crosses this API — parse previews are
    counts / titles / date-ranges / role-shapes only. The single deliberate
    exception is the four identity-block DRAFT files (Steward-authored text,
    not corpus): this console is their authoring surface, the same way the
    Lattice is a deliberate read/write surface. Block drafts are local
    files, not live agent blocks — no Letta block values, block IDs, or
    agent IDs appear anywhere here.
  - The emit step (writes the warm-start .af) follows the house
    gated-mutation shape: plan → typed phrase ("EMIT <being>") → apply →
    redacted result (counts/hashes + the backend's own counts-only stdout)
    → read-back inventory.
  - backend_af.py is the PROVEN engine and is invoked as-is, byte-identical
    (sha256 recorded in reports) — this router never reimplements or
    monkey-patches its import mechanics.
  - One emit at a time per being (threading lock); uploads capped.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import secrets
import subprocess
import sys
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

import backend_af  # same-dir engine module — count_donor_turns only (A-4)
import station as station_mod
from transporter_common import sha256_file, validate_intermediate

# Server-side diagnostics only (A-2/A-3): rollback trails and restore-point
# subprocess output land here under a ref token — NEVER in an HTTP response.
logger = logging.getLogger("hearth.transporter")

# ── Module constants — never request-derived ────────────────────────────────
KIT_DIR = Path(__file__).resolve().parent
STATIONS_ROOT = station_mod.STATIONS_ROOT
FRONTENDS = {
    "openwebui": KIT_DIR / "frontend_owui.py",
}
BACKEND = KIT_DIR / "backend_af.py"
REPO_ROOT = KIT_DIR.parent                 # box scripts live one level up
SCRIPTS_DIR = REPO_ROOT / "scripts"
EXPORT_AF_SNAPSHOT = SCRIPTS_DIR / "export_af_snapshot.py"
SNAPSHOT_CREATE = SCRIPTS_DIR / "snapshot_create.py"

BEING_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
FILENAME_RE = re.compile(r"^[A-Za-z0-9._ ()-]{1,120}$")   # plain names only
# Letta provider/model handle (the same shape parse validates fallback_handle
# against) and a plain OWUI model id (config, not a path — no separators).
#
# T1 (2026-10-08): the REAL handle grammar. The provider segment may carry a
# hyphen (`openai-proxy/<alias>` — every llama.cpp body) and the model part may
# run to further slash-separated segments (`openrouter/anthropic/claude-sonnet-5`,
# `ollama/hf.co/bartowski/Qwen2.5-32B-Instruct-GGUF:Q4_K_M`); the old one-slash,
# no-hyphen shape refused 28 of the 68 curated handles. Every segment must hold
# at least one character that is not a dot or a space, so an empty segment (a
# leading, doubled or trailing slash), a `.` segment and a whitespace-only
# segment are refused; `..` is refused anywhere; `\Z` (not `$`) so a trailing
# newline never rides along. Each segment is built so it can be read only one
# way (dots/spaces, then a required character), keeping the match linear on any
# input. Where a handle is SAVED as a choice, the curated list
# (model_options.json) stays the real gate.
HANDLE_RE = re.compile(
    r"^(?!.*\.\.)[a-z0-9_-]+(?:/(?:[ .]*[A-Za-z0-9_:\-])+[ .]*)+\Z")
OWUI_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._:+\-]{0,199}$")
UPLOAD_CAP_BYTES = 256 * 1024 * 1024
SUBPROCESS_TIMEOUT_S = 300
WINDOW_MIN, WINDOW_MAX = 10, 50            # mirrors transporter_common
REMAINDERS = ("present-not-in-context", "archival")
DONOR_TURNS = ("drop", "after")            # drop = proven default (§21)
BLOCK_LABELS = ("persona", "human", "self_state", "threads")

# BUG-18: the bundle statuses that mean "this floor bundle arrived healthy" —
# an ALLOWLIST derived from every producer that feeds result["equipped"]:
#   tool_manager.ensure_standard rows (its complete vocabulary):
#     "attached" / "already_attached" / "deferred" (capability-owned lattice);
#     its fourth possible row, "skipped" (bundle missing from TOOL_CATALOG),
#     and its fifth, "failed" (a built-in bundle member — the archival pair —
#     missing from Letta's registry), mean a floor member was NOT equipped and
#     must fail the verdict;
#   _equip_home_bundle below: "rendered+attached" (the lattice render).
# Other attach failures RAISE out of ensure_standard/_attach_custom_group and
# roll the arrival back — they never appear as a status. Any unknown/future
# string fails loud here rather than passing silently.
EQUIP_OK_STATUSES = frozenset(
    {"attached", "already_attached", "deferred", "rendered+attached"})

_emit_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()
# Wave T: one transporter step per being at a time — ACROSS steps. While any
# mutating step runs — the five box steps, and (HR-010) the station-INPUT
# mutations: parse, identity-draft saves, pin edits — the being's entry here
# names it; a second step overlapping (the Wave-2 ledger observation: an emit
# could rewrite out/<being>-warmstart.af mid-move-in) refuses an honest 409.
# Also the additive read-only `busy_step` truth on the station status (resume).
_station_busy: dict[str, str] = {}

# The step nouns, article included — the five box-step same-step 409 bodies
# below are byte-identical to the pre-Wave-T literals (pinned by the FIXW2
# harness); parse/blocks/pins are ADDITIVE HR-010 literals (pinned by the
# Wave-T harness S11).
_STEP_NOUN = {
    "emit": "an emit",
    "donor": "a donor provision",
    "trust": "a trust-check",
    "rehearse": "a rehearsal",
    "movein": "a move-in",
    # HR-010: the station-input mutations share the registry — a parse
    # rewrites intermediate/intermediate.json (the file a running emit
    # re-reads and hands its backend subprocess); blocks/pins feed the next
    # emit/parse. None may land mid-step, and no step may start mid-parse.
    "parse": "a parse",
    "blocks": "an identity-draft save",
    "pins": "a pin edit",
    # The target-model setting is an emit/move-in INPUT the same way pins are
    # a parse input — an edit must not land mid-emit or mid-move-in.
    "target": "a target-model edit",
}


def _emit_lock(key: str) -> threading.Lock:
    """One lock per box step × being. Keys are namespaced '<step>:<being>'
    (emit: / donor: / movein: / trust: / rehearse:) — ':' cannot appear in a
    being name (BEING_RE), so emit for a being literally named 'donor-x' can
    never contend with a donor provision for 'x' (BUG-71)."""
    with _locks_guard:
        return _emit_locks.setdefault(key, threading.Lock())


class _station_step:
    """Guard a mutating transporter step. Two layers:

    1. The per-step '<step>:<being>' lock (FIXW2 / BUG-71 / UI-37 —
       unchanged): a same-step double-fire meets the byte-identical 409 it
       always has.
    2. The per-being busy registry (Wave T — the Wave-2 emit-vs-movein lock
       observation): a DIFFERENT step overlapping for the same being refuses
       409 naming the step that is running, so an emit can never rewrite the
       warm-start mid-move-in (and vice versa across all five steps).
       HR-010 folds the station-INPUT mutations (parse / blocks / pins) into
       the same registry, so a parse can never rewrite the intermediate
       mid-emit either — fail closed, honest 409, never last-writer-wins.

    Registry entry and exit are atomic under _locks_guard; the entry is also
    what GET /stations/{being} serves as `busy_step`. Plain class (not
    @contextmanager) so a with-statement body's control flow stays ordinary.
    """

    def __init__(self, being: str, step: str):
        self.being, self.step = being, step
        self._lock = _emit_lock(f"{step}:{being}")

    def __enter__(self):
        if not self._lock.acquire(blocking=False):
            raise HTTPException(
                409, f"{_STEP_NOUN[self.step]} is already running for this "
                     "being")
        with _locks_guard:
            held = _station_busy.get(self.being)
            if held is not None:
                self._lock.release()
                raise HTTPException(
                    409, f"{_STEP_NOUN[held]} is already running for this "
                         "being — one transporter step at a time (the "
                         "station status shows busy_step)")
            _station_busy[self.being] = self.step
        return self

    def __exit__(self, exc_type, exc, tb):
        with _locks_guard:
            if _station_busy.get(self.being) == self.step:
                del _station_busy[self.being]
        self._lock.release()
        return False


# ── Validation helpers ───────────────────────────────────────────────────────
def _being_or_400(being: str) -> str:
    if not BEING_RE.match(being):
        raise HTTPException(400, "invalid being name")
    return being


def _home_present(being: str) -> bool:
    """True when this name already has a being manifest. Existence only —
    the file is not read, and a missing root is simply not home."""
    try:
        _ensure_scripts_path()
        import being_config
        return (being_config.BEINGS_ROOT / f"{being}.yaml").is_file()
    except Exception:
        return False


# Opaque attempt id written into the manifest at registration and copied
# into that arrival's report. 16 hex chars — not a Letta id. A saved
# report is evidence about the current home only when these match.
_ATTEMPT_RE = re.compile(r"^[0-9a-f]{16}$")


def _home_attempt(being: str):
    """This home's move-in attempt token, or None if the manifest recorded
    none. False if the file is there but cannot be read, or the value is
    not a token this path writes — a report must not be applied to a home
    we cannot bind. Nothing else from the manifest is returned."""
    try:
        _ensure_scripts_path()
        import being_config
        path = being_config.BEINGS_ROOT / f"{being}.yaml"
        if not path.is_file():
            return None
        data = being_config.load(being)
    except Exception:
        return False
    raw = data.get("movein_attempt") if isinstance(data, dict) else None
    if raw is None or raw == "":
        return None
    if isinstance(raw, str) and _ATTEMPT_RE.fullmatch(raw):
        return raw
    return False


def _station_or_404(being: str) -> Path:
    root = STATIONS_ROOT / _being_or_400(being)
    if not root.is_dir():
        raise HTTPException(404, f"no station for '{being}' — create it first")
    return root


def _plain_name_or_400(name: str) -> str:
    if not FILENAME_RE.match(name) or name in (".", ".."):
        raise HTTPException(400, "invalid filename")
    return name


def _existing_in(root: Path, sub: str, name: str) -> Path:
    p = (root / sub / _plain_name_or_400(name)).resolve()
    if not str(p).startswith(str((root / sub).resolve()) + "/") \
            and p != (root / sub).resolve():
        raise HTTPException(400, "path escapes the station")
    if not p.is_file():
        raise HTTPException(404, f"{sub}/{name} not found in the station")
    return p


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _atomic_write(path: Path, text: str) -> None:
    """Write text atomically, fsync before the rename (B3; the
    backend_af._atomic_write_text / OBS-e pattern). A hidden temp in the same
    dir, flush + os.fsync, then os.replace — a crash mid-write can never publish
    a truncated file under the final name. The temp is a dotfile, so it is
    invisible to any *.af / *.json station status glob."""
    _atomic_write_bytes(path, text.encode("utf-8"))


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    """Bytes sibling of _atomic_write — same fsync-before-rename crash safety
    (used by the raw-export upload writer)."""
    d = os.path.dirname(os.path.abspath(path)) or "."
    fd, tmp = tempfile.mkstemp(
        dir=d, prefix="." + os.path.basename(path) + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _run(argv: list[str]) -> tuple[int, str]:
    """Run one kit CLI. Returns (returncode, stdout). stdout from the kit
    CLIs is counts/hashes-only by design; stderr is NOT returned to the
    client (it can carry tracebacks with absolute paths) — only its length
    is reported on failure."""
    try:
        proc = subprocess.run(
            argv, capture_output=True, text=True,
            timeout=SUBPROCESS_TIMEOUT_S, cwd=str(KIT_DIR))
    except subprocess.TimeoutExpired:
        raise HTTPException(504, "kit tool timed out")
    out = proc.stdout or ""
    if proc.returncode != 0 and not out:
        out = (f"tool failed (exit {proc.returncode}; "
               f"{len(proc.stderr or '')} chars of stderr withheld — "
               "run the CLI by hand to see it)")
    return proc.returncode, out


# ── Request models ───────────────────────────────────────────────────────────
class CreateStationReq(BaseModel):
    being: str


class UploadSourceReq(BaseModel):
    filename: str
    content_b64: str = Field(description="base64 of the raw export file")


class ChatsReq(BaseModel):
    source_file: str
    provider: str


class ParseReq(BaseModel):
    source_file: str
    provider: str
    window: int = 30
    remainder: str = "present-not-in-context"
    chats: str | None = None           # comma list: indices / title substrings
    fallback_handle: str | None = None
    oversize_chars: int = 8000


class BlockPutReq(BaseModel):
    text: str


class HandlePinReq(BaseModel):
    owui_id: str
    handle: str


class TargetModelPutReq(BaseModel):
    handle: str | None = None
    summarizer: str | None = None
    # M3 (2026-10-08): the window to live at on that model, optional. Absent
    # = the derived default (the ratified per-kind rule). A PUT replaces the
    # whole setting, so a handle saved without a window clears any old one.
    window: int | None = None


# M3: the smallest window the Threshold will save — model_swap's own floor
# (the clamp raises anything lower anyway; refusing it here keeps the saved
# choice honest).
TARGET_WINDOW_MIN = 4096


class EmitPlanReq(BaseModel):
    donor_file: str | None = None      # default: the single .af in donor/
    donor_turns: str = "drop"
    window: int | None = None          # override intermediate if set
    remainder: str | None = None


class EmitApplyReq(EmitPlanReq):
    confirm_phrase: str


class DonorApplyReq(BaseModel):
    # Optional so a body-less POST still reaches the handler (which returns 501
    # when no client is injected, keeping the clientless smoke green).
    confirm_phrase: str | None = None


class MoveInApplyReq(BaseModel):
    confirm_phrase: str | None = None      # optional → body-less POST → 501


# ── Box-side endpoints — contracts + shared helpers ──────────────────────────
# The three prep/validation endpoints below are LIVE when a client is injected
# (see create_transporter_router(get_client=…)); with no client they degrade to
# the honest 501 stub so the offline half and the clientless smoke keep working.
# move-in is likewise LIVE when a client is injected (its own heaviest gate);
# with no client it too degrades to the honest 501 stub. Discipline: every
# box target is a disposable, torn down to 0/0; only counts/verdicts cross the
# wire — no message text, no raw agent/block/message ids.
DONOR_CONTRACT = {
    "does": "provision a FRESH disposable donor (hearth-probe-donor-<being>) "
            "with the canonical 4-block scaffold (STANDARD_BEING_BLOCKS), export "
            "its .af into donor/, tear the probe down (pure donor); report "
            "donor filename + sha256 only",
    "gate": "plan → typed 'DONOR <being>' → apply"}
TRUST_CONTRACT = {
    "does": "import a throwaway copy of out/<being>-warmstart.af, run a "
            "streaming smoke turn, delete the copy (blocks cascaded); return "
            "verdict + structural counts only — true zero-residue is proven by "
            "scripts/residue_report.py, not this verdict"}
REHEARSE_CONTRACT = {
    "does": "import out/<being>-warmstart.af as a disposable hearth-probe-*, run "
            "the Phase-2 verify table (present/ordered/roles/back-dated/tail-"
            "live-in-context, built from messages.list + agent.message_ids, NOT "
            "export), tear down to 0/0; return verdicts only"}
MOVEIN_CONTRACT = {
    "does": "the real first arrival: pre-flight (warm-start present and "
            "rehearsed — a passing rehearsal of its current bytes; no live "
            "agent of this name) → import_file → rename to the canonical name → "
            "register as a being → verify table → apply the station's target "
            "model (if set; the proven WBC swap + window sequence, with the "
            "station's saved window if one is set) → initial restore point. "
            "Heaviest gate: typed 'MOVE IN <being>'.",
    "note": "deliberate, per-being, human-led — never automatic; client-gated "
            "(501 with no client injected)"}


def _not_wired(step: str, contract: dict) -> JSONResponse:
    return JSONResponse(status_code=501, content={
        "wired": False, "step": step,
        "see": "transporter/CLAUDE_CODE_HANDOFF.md + "
               "transporter/MOVE_IN_RUNBOOK.md",
        "contract": contract})


# Letta identifiers are "<kind>-<uuid>"; a provider/SDK exception tail can carry
# one inside an otherwise safe reason string. AGENTS §2.1: no raw agent/block/
# run id in an API response.
_LETTA_ID_RE = re.compile(
    r"\b(?:agent|block|tool|run|step|message|identity|source|file|job|group|"
    r"passage|provider|sandbox|template)-[0-9a-fA-F-]{8,}\b")


# Secret-shaped material a provider/SDK exception can carry inside its own
# text: an Authorization header, a bare provider key, a credential written as
# key=value / key: value / "key": "value", or a user:password@ pair inside a
# URL. The LABEL survives (a Steward still learns it was an auth failure); the
# VALUE never does.
#
# Three review rounds (2026-09-06) broke successive cuts of this expression
# on the SAME credential — an Authorization header on the first line — so the
# shape of the key=value alternative is deliberate:
#   - its value tail runs to the END OF THE LINE. `Authorization: Bearer
#     <jwt>` matches HERE first (leftmost); a `\S+` tail stopped at the scheme
#     word and left the token on the wire with the scan resumed past it; a
#     tail that swallowed an optional scheme word stopped at a QUOTE (the
#     ordinary repr of an SDK exception carrying its headers); a tail that
#     allowed the quote still stopped at an unlisted scheme word, a bracket,
#     a `:=` separator or a list-valued repr. So the tail no longer stops at
#     all: everything after a credential-shaped key's separator is dropped
#     from the wire, and the ref token carries the full text in the log;
#   - the key name takes a word-char prefix (this repo's own
#     `LETTA_SERVER_PASSWORD=` is a key name) and an optional closing quote
#     (a JSON-quoted key is a key).
# Over-redaction is the accepted direction: a first line such as
# "ValueError: token: expected 3 parts" loses its tail, while the useful
# shapes (a model handle, an unreachable URL, a block limit) pass through
# untouched. probes/probe_transporter_wave_t_units.py D09-D17 pin both
# directions; an adversarial pass of 100+ shapes found no producible leak.
_SECRET_RE = re.compile(
    r"(?i)\b(?:bearer|basic)\s+\S+"
    r"|\b(?:sk|rk|pk|xox[abpsr]|ghp|gho|ghs|hf)[-_][A-Za-z0-9_\-]{6,}"
    r"|\bAIza[0-9A-Za-z_\-]{10,}"
    r"|(?<=://)[^\s/@:]+:[^\s@]+(?=@)"
    r"|\b[A-Za-z0-9_]*(?:api[-_ ]?key|apikey|secret[-_ ]?key|"
    r"access[-_ ]?token|refresh[-_ ]?token|auth[-_ ]?token|token|secret|"
    r"password|passwd|pwd|authorization|credential[s]?)\b[\"']?\s*[:=].*")


def _safe_reason(text: str | None, limit: int = 160) -> str:
    """A refusal reason fit for the wire (the Hearth's ERR-A shape).

    A ProvisionResult.error is raw `f"{type(exc).__name__}: {exc}"`, and a
    provider/SDK exception is not a single sentence: its tail can carry an
    Authorization header, a key, a whole response body, or the block text the
    call submitted. So the wire gets the FIRST LINE only — the class name and
    its one-line cause, which is what the Steward needs to tell a missing
    model from a real defect — with Letta ids and secret-shaped values
    redacted and the length capped. Everything else is dropped here; the
    caller (`_reason_with_ref`) logs the FULL text server-side under a
    reference token so the cause is never actually lost."""
    if not text:
        return "no reason reported"
    first = next((ln for ln in str(text).splitlines() if ln.strip()), "")
    if not first.strip():
        return "no reason reported"
    first = _LETTA_ID_RE.sub("<redacted>", first)
    first = _SECRET_RE.sub("<redacted>", first)
    return first.strip()[:limit]


def _log_withheld(ref: str, *, stage: str, being: str, what: str,
                  raw: str | None) -> None:
    """OCT-04: ONE bounded log line under `ref` — stage, station, what failed —
    with any raw text (a full error reason, a script's captured stdout/stderr,
    which can carry the Letta exception it died on) written ONLY on the opt-in
    HEARTH_RAW_ERROR_DIAGNOSTICS line (scripts/error_surface.log_failure).
    Never raises: a diagnostic must not become the failure."""
    try:
        _ensure_scripts_path()
        import error_surface   # scripts/ — stdlib only
        error_surface.log_failure(logger, ref, stage=stage, being=being,
                                  context={"what": what}, raw=raw)
    except Exception:
        try:
            logger.warning("%s [ref %s] station=%s (detail withheld)",
                           what, ref, being)
        except Exception:
            pass


def _reason_with_ref(text: str | None, *, what: str, being: str) -> str:
    """ERR-A (HEARTH_STATE §4/§13): the safe one-line reason plus a short
    reference token. The SERVER LOG carries the same token in one bounded line
    (OCT-04) — the full reason, whose tail can quote headers, keys or block
    text, is logged only while HEARTH_RAW_ERROR_DIAGNOSTICS is deliberately on.
    The Steward reads a real cause off the card; an operator correlates by the
    token. Never raises: a diagnostic must not become the failure."""
    safe = _safe_reason(text)
    if not text:
        return safe
    try:
        ref = secrets.token_hex(4)
    except Exception:
        return safe
    _log_withheld(ref, stage="transporter_reason", being=being, what=what,
                  raw=text)
    return f"{safe} [ref {ref}]"


# D1: move-in's two honest answers when the turn lease is refused for a reason
# other than "someone is mid-turn". Both are raised before anything is
# imported and after the locks are let go. The card matches on these words.
MOVEIN_UNRESOLVED_REASON = (
    "the house is checking an interrupted operation for '{being}' — an "
    "earlier turn under this name was cut off and has not been seen to end. "
    "Nothing was changed. It usually clears by itself within a few minutes; "
    "then try again. If it is still here after five minutes, the tech lead "
    "settles it with scripts/turn_reconcile.py --cancel-stuck {being} "
    "--confirm {being}")
MOVEIN_STORE_UNREADABLE_REASON = (
    "the house's turn record could not be read, so move-in cannot tell "
    "whether an earlier operation for '{being}' is still running. Nothing "
    "was changed")


# O1-08: the donor step, the trust-check and the rehearsal each run a local
# model on the graphics card, whatever the being's target is. With a resident
# in the house that card may be in use. Two things, both derived when asked:
# a refusal while another being is in a day or a turn on a DIFFERENT local
# model (the Conductor's own one-local-model rule, injected by server.py),
# and a small read the card makes to say so before it starts.
LOCAL_MODEL_BUSY = "the graphics card is in use"
# The local bodies, as scripts/conductor.py names them (llama.cpp, Ollama).
_LOCAL_BODY_PREFIXES = ("openai-proxy/", "ollama/")


def _other_local_residents(being: str) -> list:
    """[{name, model}] — every OTHER being in the house whose recorded model
    is a local one different from the local default the card's steps run on.
    From the manifests (runtime.model) only: no Letta call, nothing but a
    being's name and its model handle. A being with no recorded model is
    still on the local default it was made on, which is the same body — not
    listed. Never raises; unreadable is not listed."""
    out: list = []
    try:
        _ensure_scripts_path()
        import being_config
        import provisioner
        for path in sorted(being_config.BEINGS_ROOT.glob("*.yaml")):
            name = path.stem
            if name == being:
                continue
            try:
                runtime = being_config.load(name).get("runtime")
                model = runtime.get("model") if isinstance(runtime, dict) else None
            except Exception:
                continue
            if (isinstance(model, str) and model.startswith(_LOCAL_BODY_PREFIXES)
                    and model != provisioner.DEFAULT_CHAT_MODEL):
                out.append({"name": name, "model": model})
    except Exception:
        return []
    return out


def _ensure_scripts_path() -> None:
    """Box endpoints import the proven scripts/ modules lazily (never at module
    import time — the offline half + clientless smoke run under a plain python
    with no letta_client). Make scripts/ importable on first box use."""
    sp = str(SCRIPTS_DIR)
    if sp not in sys.path:
        sys.path.insert(0, sp)


def _run_script(argv: list[str], *, with_stderr: bool = False,
                pass_fds: tuple[int, ...] = ()):
    """Run a scripts/ CLI with the running interpreter (the server's venv, which
    carries letta_client). cwd is the repo root so .env.letta resolves. stdout
    only — stderr (may carry paths) is withheld from every HTTP-facing caller.
    with_stderr=True additionally returns stderr for the one caller class that
    logs it SERVER-SIDE ONLY under a ref token (the move-in restore-point
    diagnostics, ERR-A pattern) — the stderr return must never enter a
    response body. pass_fds hands the child descriptors it must inherit (the
    move-in's held turn lease, for the equip step's apply_capabilities.py)."""
    try:
        proc = subprocess.run(
            [sys.executable] + argv, capture_output=True, text=True,
            timeout=SUBPROCESS_TIMEOUT_S, cwd=str(REPO_ROOT),
            pass_fds=pass_fds)
    except subprocess.TimeoutExpired:
        raise HTTPException(504, "box tool timed out")
    if with_stderr:
        return proc.returncode, (proc.stdout or ""), (proc.stderr or "")
    return proc.returncode, (proc.stdout or "")


# Letta's default page can drop an exact hit when a name search returns more
# rows than that page. 1000 is the bound the house already uses for an agent
# list. Iterating still walks a later page if the SDK offers one.
_AGENT_NAME_LIST_LIMIT = 1000


def _agents_named(client, name: str) -> list:
    """Agents Letta lists under EXACTLY this name.

    agents.list(name=) is not trusted to mean the whole name: a longer name
    can come back (the same filter as being_lifecycle._agents_named). A
    station named for a prefix of a resident must not 409, export, or delete
    that resident. The list is asked for a generous page so an exact hit is
    not left off the end of the default page.
    """
    return [a for a in client.agents.list(name=name,
                                           limit=_AGENT_NAME_LIST_LIMIT)
            if getattr(a, "name", None) == name]


def _sweep_import_orphan(client, af_path: Path, step: str, being: str,
                         explicit_name: str | None = None,
                         lost: bool = False) -> tuple[bool, list[str]]:
    """BUG-52: import_file returned no parseable agent id — the import may
    still have created an agent this call can no longer address (every
    rollback path keys on the id). Best-effort: delete a just-created orphan
    by its EXPECTED name — the explicit import name when one was passed,
    else the .af agent's own name and its `_copy` form — but ONLY when that
    name is probe-shaped (§2.13: cleanup never deletes anything that could
    be a real being). Logs an 'import orphan' line either way (names/counts
    only). Never raises: the caller's 422 is the story."""
    candidates: list[str] = []
    if explicit_name:
        # T4 (review): the import that strands these orphans passes BOTH
        # name= and append_copy_suffix=True — sweep the suffixed form too,
        # or a server that honors the suffix leaks the orphan.
        candidates += [f"{explicit_name}_copy", explicit_name]
    else:
        try:
            doc = json.loads(af_path.read_text(encoding="utf-8"))
            base = ((doc.get("agents") or [{}])[0] or {}).get("name")
            if isinstance(base, str) and base:
                candidates += [f"{base}_copy", base]
        except Exception:
            pass
    swept = 0
    # True when a copy MAY remain — a name this sweep refuses to delete, a
    # list/delete that failed, or no name to look for at all. Block tokens
    # after a returned delete are residue, not a copy that may remain.
    unresolved = not candidates
    residue: list[str] = []
    for cand in candidates:
        if not cand.startswith("hearth-probe-"):
            logger.warning(
                "import orphan (%s) for %s: expected agent name is not "
                "probe-shaped — not deleting; check the substrate by hand",
                step, being)
            unresolved = True
            continue
        try:
            for ag in _agents_named(client, cand):
                # T3 (review): route through _delete_throwaway so the
                # core-block cascade runs on the orphan path too — a bare
                # agents.delete leaked the copy's 4 block rows (the same
                # residue class the Wave-T live leg measured).
                tokens = _delete_throwaway(client, ag.id)
                for token in tokens:
                    if token not in residue:
                        residue.append(token)
                swept += 1
        except Exception:
            unresolved = True
    logger.warning(
        "import orphan (%s) for %s: import_file %s; "
        "swept %d candidate agent(s) by expected name", step, being,
        "answer was lost" if lost else "returned no agent id", swept)
    return unresolved, residue


# Fix round 2: said to the Steward when a lost import answer may have left a
# copy that the sweep could not remove. Plain words, no identifiers.
IMPORT_MAY_EXIST_REASON = (
    "The arrival's import may already exist, but the answer never came back, "
    "so this could not tell. Do not import it again yet: look at the beings "
    "list first, and remove any copy of this arrival that you find.")


def _import_outcome_unknown(client, af_path: Path, step: str, being: str,
                            exc: BaseException,
                            explicit_name: str | None = None) -> None:
    """The import call raised. When its answer may have been lost after Letta
    took the file (a reset or timeout, a 5xx — never a refusal or a refused
    connection), an agent may now exist that this call can no longer address:
    run the same sweep the empty-id branch runs. Returns when the caller should
    re-raise the original error (nothing could remain, or the error is not a
    lost answer); raises 502 with plain words when a copy may remain that the
    sweep refused or failed to remove (a real arrival's name is never swept).
    Never adds a scanner: the sweep is the existing one."""
    _ensure_scripts_path()
    from letta_writes import write_outcome_unknown
    if not write_outcome_unknown(exc):
        return
    may_remain, _residue = _sweep_import_orphan(
        client, af_path, step, being, explicit_name=explicit_name, lost=True)
    if may_remain:
        raise HTTPException(502, IMPORT_MAY_EXIST_REASON) from exc


def _import_returned_no_id(client, af_path: Path, step: str, being: str,
                           message: str, explicit_name: str | None = None):
    """The import answered but named no agent: run the sweep, then raise. When
    the sweep says a copy may remain (a real arrival's name it will not delete,
    a list or delete that failed, no name to look for) the Steward gets the
    same 502 words as a lost answer and is told not to import again. Blocks
    left after the copy was deleted stay a 422 with a cleanup clause."""
    may_remain, residue = _sweep_import_orphan(
        client, af_path, step, being, explicit_name=explicit_name)
    if may_remain:
        raise HTTPException(502, IMPORT_MAY_EXIST_REASON)
    if residue:
        message = (f"{message} (cleanup incomplete: "
                   f"{','.join(residue)} — run the residue report)")
    raise HTTPException(422, message)


def _block_already_gone(exc: BaseException) -> bool:
    """A delete of a block that is already absent is zero residue, not a miss."""
    if type(exc).__name__ == "NotFoundError":
        return True
    return getattr(exc, "status_code", None) == 404


def _delete_throwaway(client, aid: str) -> list[str]:
    """Delete a THROWAWAY imported copy. Returns residue tokens (empty means
    the listed blocks were deleted). Letta's agent-delete does not cascade
    core blocks (HEARTH_STATE §19). List the copy's blocks first, delete the
    agent, then delete the now-orphaned rows. Import-created copies never
    share blocks, so the cascade is safe. An agent-delete failure still
    raises — the block sweep never masks it. A block list or delete that
    fails is collected, not swallowed: agent absence is not zero residue.
    A block that is already gone is success. scripts/residue_report.py is
    the authoritative zero-residue proof of record."""
    failures: list[str] = []
    block_ids: list = []
    try:
        block_ids = [b.id for b in client.agents.blocks.list(agent_id=aid)]
    except Exception:
        failures.append("block-inventory")
    client.agents.delete(agent_id=aid)
    for bid in block_ids:
        try:
            client.blocks.delete(bid)
        except Exception as e:
            if _block_already_gone(e):
                continue
            if "block-delete" not in failures:
                failures.append("block-delete")
    if failures:
        logger.warning("throwaway cleanup left %s for a probe copy",
                       ",".join(failures))
    return failures


def _throwaway_cleanup_note(residue: list[str]) -> str | None:
    """Plain words for what a throwaway cleanup actually left. A failed agent
    delete is not leftover blocks."""
    if not residue:
        return None
    blocks = any(token.startswith("block-") for token in residue)
    agent = "throwaway-delete" in residue
    if blocks and not agent:
        return ("The checks ran. The throwaway copy's memory blocks were "
                "not all removed — run the residue report.")
    if agent and not blocks:
        return ("The checks ran. The throwaway copy could not be confirmed "
                "gone — run the residue report.")
    return ("The checks ran. Cleanup did not finish — run the residue report.")


def _import_af(client, af_path: Path, name: str, *, being: str = "") -> str:
    """import_file a warm-start .af and return the new agent id (never logged)."""
    _ensure_scripts_path()
    from letta_writes import import_read_timeout, one_shot_client
    try:
        with open(af_path, "rb") as f:
            resp = one_shot_client(client).agents.import_file(
                file=f, append_copy_suffix=True, name=name,
                timeout=import_read_timeout())
    except Exception as exc:
        # A lost answer may still have created the copy: sweep it, then let
        # the original error rise (or 502 if a copy may remain).
        _import_outcome_unknown(client, af_path, "rehearse", being or name,
                                exc, explicit_name=name)
        raise
    ids = getattr(resp, "agent_ids", None) or []
    if not ids:
        _import_returned_no_id(client, af_path, "rehearse", being or name,
                               "import_file returned no agent id",
                               explicit_name=name)
    return ids[0]


# R08: verify pagination. A full page is 500; 20,000 unique messages is the
# honesty ceiling. The page bound is that many pages plus a little, so a
# cursor that keeps moving cannot spin past the ceiling either.
_VERIFY_PAGE = 500
_VERIFY_CEILING = 20_000
_VERIFY_PAGE_BOUND = _VERIFY_CEILING // _VERIFY_PAGE + 2
# O1-07: the turns are not the whole stream (the system head, and donor turns
# in 'after' mode, ride with them) — a history within this many turns of the
# ceiling is told so at parse, not first at the rehearsal.
_VERIFY_CEILING_HEADROOM = 10


def _over_message_ceiling(intermediate: dict) -> bool:
    """Will this parsed history meet the verify ceiling? From station status'
    intermediate facts (counts only). With the 'archival' tier only the
    recent window becomes messages; otherwise every turn does. Unknown or
    unreadable facts are False — the rehearsal still refuses honestly."""
    turns = intermediate.get("turns")
    if not isinstance(turns, int) or isinstance(turns, bool):
        return False
    window = intermediate.get("window")
    if intermediate.get("remainder") == "archival" and isinstance(window, int):
        turns = min(turns, window)
    return turns >= _VERIFY_CEILING - _VERIFY_CEILING_HEADROOM


def _af_block_values(doc: dict, af_agent: dict) -> dict:
    """{label: value} for the memory blocks the warm-start file gives its one
    agent: the top-level block rows the agent names by id (the AgentFile
    shape), else the rows embedded in the agent. Values stay in this process;
    callers compare them and report pass/fail only."""
    def rows(v):
        return [b for b in (v or []) if isinstance(b, dict)]
    top = rows(doc.get("blocks"))
    ids = af_agent.get("block_ids")
    if isinstance(ids, list) and ids:
        named = [b for b in top if b.get("id") in set(map(str, ids))]
        top = named or top
    out: dict = {}
    for b in top or rows(af_agent.get("blocks")):
        if isinstance(b.get("label"), str):
            out[b["label"]] = b.get("value") or ""
    return out


def _blocks_match(client, aid: str, expected: dict) -> bool:
    """O1-04: does the live agent hold every memory block of the warm-start
    file, by label, with the file's text? One read of the agent's blocks (the
    read trust-check and the throwaway clean-up already make). Blank space at
    the very start or end of a block is not compared; everything else is,
    character for character. A block the file has and the agent lacks, any
    differing text, or a read that fails is False — never a silent pass.
    Blocks the agent holds beyond the file's are not this row's business.
    Nothing is returned or logged but the answer."""
    try:
        live = {}
        for b in client.agents.blocks.list(agent_id=aid):
            label = getattr(b, "label", None)
            if isinstance(label, str):
                live[label] = getattr(b, "value", None) or ""
    except Exception:
        return False
    return all(label in live and live[label].strip() == value.strip()
               for label, value in expected.items())


def _verify_import(client, aid: str, af_path: Path) -> dict:
    """Phase-2 verify table: the LIVE agent against the EMITTED warm-start .af
    — the artifact this very call imported (BUG-10). Expectations are READ
    FROM THE FILE (messages + in_context_message_ids), never re-derived from
    window policy, so every emit-side shaping backend_af ships — oversize-turn
    demotion, live-tail token-budget demotion, donor boot turns kept in
    `after` mode, and the backfill that pulls an older turn live — is honored
    by construction: the file's own in-context set IS the expectation.

    File→live mapping is positional on the stable key (date, time, role) —
    the same second-resolution slices the proven back-dated check compares —
    stable-sorted on BOTH sides. Residual ties (same second, same role) are
    exchangeable: in-context membership inside a tie group is compared as a
    per-group COUNT, so the table is deterministic under timestamp ties and
    never depends on the server's list order. Live message text is never
    read; donor messages carrying tool_calls (reachable only via `after` mode
    on a stale donor, warned at plan time) fall to a count-only residual
    class — conservative: may fail, never silently passes.

    Live side stays messages.list + agent.message_ids (carry-matrix §10:
    NEVER re-export to count, export only serializes in-context messages).
    Returns counts + per-check pass/fail; no message text, no raw ids."""
    doc = json.loads(af_path.read_text(encoding="utf-8"))
    agents = doc.get("agents") or []
    if len(agents) != 1:
        raise HTTPException(422, "warm-start .af is not a single-agent file")
    af_agent = agents[0]
    af_msgs = af_agent.get("messages") or []
    af_ctx = set(af_agent.get("in_context_message_ids") or [])
    af_blocks = _af_block_values(doc, af_agent)

    def akey(m):
        ts = str(m.get("created_at") or "")
        return (ts[:10], ts[11:19], m.get("role"))

    af_sys = [m for m in af_msgs if m.get("role") == "system"]
    af_ua = [m for m in af_msgs
             if m.get("role") in ("user", "assistant")
             and not m.get("tool_calls")]
    af_ua_sorted = sorted(af_ua, key=akey)     # stable: array order in ties
    exp_sys_ctx = sum(1 for m in af_sys if m.get("id") in af_ctx)
    exp_ua_ctx = sum(1 for m in af_ua if m.get("id") in af_ctx)
    exp_other_ctx = len(af_ctx) - exp_sys_ctx - exp_ua_ctx

    def mtype(m):
        return getattr(m, "message_type", None)

    def mdate(m):
        d = getattr(m, "date", None)
        return d.isoformat() if d else ""

    def lkey(m):
        d = mdate(m)
        return (d[:10], d[11:19],
                "user" if mtype(m) == "user_message" else "assistant")

    # Wave-2 observation (1): a history over 500 messages must be read WHOLE
    # or the verify is dishonest at that size — page on the id-cursor until a
    # short page (the installed letta-client 1.10.3 list signature carries
    # after/limit — probed, not assumed). Dedupe by id defensively (the
    # tools.list duplicate-row precedent); a sanity ceiling refuses 422
    # rather than mis-verifying an absurd read. R08: a full page that adds
    # nothing, a cursor that does not move, or too many pages, is the same
    # content-free 422 — never a spin that holds the arrival lease.
    allm: list = []
    seen_ids: set = set()
    after = None
    _PAGE, _CEILING = _VERIFY_PAGE, _VERIFY_CEILING
    _PAGE_BOUND = _VERIFY_PAGE_BOUND
    pages = 0
    while True:
        if pages >= _PAGE_BOUND:
            raise HTTPException(
                422, "history pagination exceeded the page bound — "
                     "this verify cannot read it honestly")
        pages += 1
        # Default order selects the newest page; after its last row is empty.
        kwargs = {"agent_id": aid, "limit": _PAGE, "order": "asc"}
        if after is not None:
            kwargs["after"] = after
        # One page only. list() on the installed SyncArrayPage walks every
        # later page inside the SDK (iter_pages) before any guard below runs.
        raw = client.agents.messages.list(**kwargs)
        items = getattr(raw, "items", None)
        if items is not None and not isinstance(raw, (list, tuple)):
            page = items
        elif isinstance(raw, (list, tuple)):
            page = raw
        else:
            page = list(raw)
        added = 0
        for m in page:
            if m.id not in seen_ids:
                seen_ids.add(m.id)
                allm.append(m)
                added += 1
        if len(page) < _PAGE:
            break
        if len(allm) >= _CEILING:
            raise HTTPException(
                422, f"history exceeds {_CEILING} messages — too large for "
                     "this verify to read honestly")
        cursor = page[-1].id
        if added == 0 or cursor == after:
            raise HTTPException(
                422, "history pagination stopped advancing — "
                     "this verify cannot read it honestly")
        after = cursor
    sysm = [m for m in allm if mtype(m) == "system_message"]
    ua = [m for m in allm if mtype(m) in ("user_message", "assistant_message")]
    ua_sorted = sorted(ua, key=lkey)
    ag = client.agents.retrieve(agent_id=aid)
    inctx = set(getattr(ag, "message_ids", None) or [])
    sys_ids = {m.id for m in sysm}
    ua_ids = {m.id for m in ua}

    # In-context membership, compared per tie group (runs of one mapping key):
    # inside a group the members are exchangeable, so counts — not identities
    # — are the deterministic comparison.
    groups_ok = len(ua_sorted) == len(af_ua_sorted)
    i = 0
    while groups_ok and i < len(af_ua_sorted):
        k = akey(af_ua_sorted[i])
        j = i
        while j < len(af_ua_sorted) and akey(af_ua_sorted[j]) == k:
            j += 1
        grp_live = ua_sorted[i:j]
        exp_n = sum(1 for m in af_ua_sorted[i:j] if m.get("id") in af_ctx)
        got_n = sum(1 for m in grp_live if m.id in inctx)
        if any(lkey(m) != k for m in grp_live) or exp_n != got_n:
            groups_ok = False
        i = j

    checks = {
        "present": (len(allm) == len(af_msgs)
                    and len(sysm) == len(af_sys)
                    and len(ua) == len(af_ua)),
        "ordered": all(akey(af_ua[n])[:2] <= akey(af_ua[n + 1])[:2]
                       for n in range(len(af_ua) - 1)),
        "roles": ([lkey(m)[2] for m in ua_sorted]
                  == [m.get("role") for m in af_ua_sorted]),
        "back_dated": ([lkey(m)[:2] for m in ua_sorted]
                       == [akey(m)[:2] for m in af_ua_sorted]),
        "tail_live_in_context": (groups_ok
                                 and len(inctx & sys_ids) == exp_sys_ctx
                                 and len(inctx - sys_ids - ua_ids)
                                 == exp_other_ctx
                                 and len(inctx) == len(af_ctx)),
        "tiers_leading_present_not_in_context": (
            len(ua) - len(inctx & ua_ids) == len(af_ua) - exp_ua_ctx),
        # MOVE-IN-PATH-01: the agent ENVELOPE arrives too, not just the
        # messages. The being's own system prompt is the one string that
        # asserts who it is, so the live agent must hold exactly what the
        # emitted file carries. Compared as a boolean (None and "" read the
        # same); the text never enters the report, and a red row counts as
        # import-checks-failed like every other arrival row.
        "system": ((getattr(ag, "system", None) or "")
                   == (af_agent.get("system") or "")),
        # O1-04: and its memory blocks — the being's own words. The runbook
        # and the cheat sheet promised this row before it existed; a green
        # table used to say nothing about them. Pass/fail and a count only.
        "blocks": _blocks_match(client, aid, af_blocks),
    }
    return {
        "checks": {k: ("pass" if v else "fail") for k, v in checks.items()},
        "all_pass": all(checks.values()),
        "counts": {"total": len(allm), "authored": len(ua),
                   "in_context": len(inctx),
                   "leading_out_of_context": len(ua) - len(inctx & ua_ids),
                   "blocks_compared": len(af_blocks)},
    }


# O1-03: backend_af never puts a turn longer than its cap in live memory.
# This is the engine's own default (its --max-live-turn-chars default), which
# stands for an arrival on the 32K local default. Stated to the Steward
# wherever such turns were left out.
LIVE_TURN_CHAR_CAP = 8000


def _live_turn_char_cap(live_budget_tokens) -> int:
    """The longest single turn (characters) an emit lets ride in live memory.

    With no live budget override (an arrival on the 32K local default) it is
    the engine's default. When the emit sizes the live history for a bigger
    arrival window, one turn may take up to a quarter of that live budget —
    at the engine's 4 characters per token that is `live_budget_tokens`
    characters (55,000 on a 110K window, 100,000 on a 200K one). The 8,000
    cap on a window that size left ordinary long turns out as holes. Never
    below the engine's default; the budget still bounds the sum."""
    if (isinstance(live_budget_tokens, int)
            and not isinstance(live_budget_tokens, bool)
            and live_budget_tokens > LIVE_TURN_CHAR_CAP):
        return live_budget_tokens
    return LIVE_TURN_CHAR_CAP


def _left_out_warning(n: int, cap: int = LIVE_TURN_CHAR_CAP) -> str:
    """The pause/plan sentence for long turns left out of the live stretch.
    `cap` is the per-turn limit the warm-start was built under."""
    one = n == 1
    return (f"{n} long turn{'' if one else 's'} from the recent stretch "
            f"{'was' if one else 'were'} left out of live memory — a turn "
            f"over {cap:,} characters does not ride live on this arrival. "
            f"{'It stays' if one else 'They stay'} in the durable record, "
            "reachable with the being's own memory tools; the live "
            "conversation has a gap where "
            f"{'it was' if one else 'each one was'}")


def _live_tail_fit(af_path: Path, window_after: int | None) -> dict:
    """Rough will-it-fit readout for the move-in plan: the emitted warm-start's
    live in-context text vs the window the being will hold after arrival.

    Same conventions as the emit budget (backend_af): chars/4 token estimate,
    and "fits" means the live tail sits within HALF the window — the 0.5
    fraction that leaves room for system prompt, blocks, tool schemas and the
    reply. Counts only, plan-read-only-safe: any read/shape problem returns an
    honest unknown (fits None), never raises, and no message text or id leaves
    this function."""
    try:
        doc = json.loads(af_path.read_text(encoding="utf-8"))
        agents = doc.get("agents") or []
        if len(agents) != 1:
            raise ValueError("not a single-agent .af")
        agent = agents[0]
        ctx = set(agent.get("in_context_message_ids") or [])
        est = 0
        live_n = 0
        # O1-03: live_messages counts the system head too, so it cannot be
        # compared with the number of turns. live_turns is the turns alone;
        # long_turns_left_out is the turns NEWER than the oldest live turn
        # that are not live — the holes. Only an over-length turn makes one
        # (the emit trims the live stretch from its old end, never its middle).
        live_turns = 0
        left_out = 0
        for m in (agent.get("messages") or []):
            if not isinstance(m, dict):
                continue
            is_turn = m.get("role") != "system"
            if m.get("id") not in ctx:
                if is_turn and live_turns:
                    left_out += 1
                continue
            live_n += 1
            if is_turn:
                live_turns += 1
            for part in (m.get("content") or []):
                if isinstance(part, dict) and isinstance(part.get("text"),
                                                         str):
                    est += len(part["text"]) // 4
    except Exception:
        return {"live_tail_tokens_est": None, "live_messages": None,
                "live_turns": None, "long_turns_left_out": None,
                "window_after": window_after, "fits": None,
                "note": "warm-start unreadable — emit first"}
    counts = {"live_tail_tokens_est": est, "live_messages": live_n,
              "live_turns": live_turns, "long_turns_left_out": left_out}
    if not isinstance(window_after, int) or window_after <= 0:
        return {**counts,
                "window_after": None, "fits": None,
                "note": "target window unknown (registry unreadable) — "
                        "rough live-tail estimate only"}
    fits = est <= window_after // 2
    return {**counts,
            "window_after": window_after, "fits": fits,
            "note": ("roughly estimated at 4 chars/token; 'fits' means the "
                     "live history sits within half the window, leaving "
                     "room for memory blocks, tools and replies")}


# One qualifying sentence after a reply-allowance warning that rests on the
# model registry's allowance, shown as it stands (no donor facts exist yet).
_REGISTRY_ALLOWANCE_NOTE = (
    "That reply allowance is the model registry's, assumed until the donor "
    "is prepared; the being's own may differ.")


def _af_llm(af_path: Path) -> tuple:
    """(handle, context_window, max_tokens) from a donor or warm-start .af's
    single-agent llm_config — the model, window and reply allowance the
    arrival starts on, before its target-model swap (fix round 1, Codex
    finding 2; the allowance since fix round 2 — a same-handle swap keeps
    it). backend_af carries the donor's llm_config into the warm-start
    verbatim, so the emit plan (donor) and the move-in plan (warm-start) read
    the same values and predict one arrival window. (None, None, None) when
    it cannot be read; config only — no message content is read into the
    result. Never raises."""
    def _pos(v):
        return (v if isinstance(v, int) and not isinstance(v, bool) and v > 0
                else None)
    try:
        doc = json.loads(af_path.read_text(encoding="utf-8"))
        agents = doc.get("agents") if isinstance(doc, dict) else None
        agent = agents[0] if isinstance(agents, list) and agents else None
        llm = agent.get("llm_config") if isinstance(agent, dict) else None
        if not isinstance(llm, dict):
            return None, None, None
        h = llm.get("handle")
        return ((h if isinstance(h, str) and h else None),
                _pos(llm.get("context_window")), _pos(llm.get("max_tokens")))
    except Exception:
        return None, None, None


# T2 (CLAUDE_CODE_HANDOFF.md D.4, 2026-10-08): move-in crosses only the exact
# warm-start a rehearsal PASSED on. The token leads the reason the way the
# verdict vocabulary does (import-checks-failed, restore-point-failed, …), so
# the console can map it to its fix-action; the sentence is the Steward's.
REHEARSAL_STALE = "rehearsal-stale"
REHEARSAL_STALE_REASON = (
    f"{REHEARSAL_STALE}: this exact warm-start has no passing rehearsal (it "
    "was never rehearsed, its rehearsal failed, or it was re-emitted since) — "
    "run 'Rehearse and verify' on it, then move in")
REHEARSAL_CHANGED_REASON = (
    f"{REHEARSAL_STALE}: the warm-start changed while the move-in was "
    "starting (an emit finished in between) — nothing was imported; "
    "rehearse the new file, then move in")


def _passing_rehearsal(root: Path, af_sha: str) -> str | None:
    """The newest reports/rehearse-*.json whose verdict is "pass" for exactly
    this warm-start (its warmstart_sha256 == af_sha), or None. Reads verdicts
    and hashes only; a report that will not parse, or is not an object, is
    skipped (never a crash). Any passing rehearsal of these exact bytes counts
    — the handoff contract's rule ("a rehearsal has passed for the CURRENT
    warm-start sha256")."""
    for p in sorted((root / "reports").glob("rehearse-*.json"), reverse=True):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if (isinstance(d, dict) and d.get("verdict") == "pass"
                and d.get("warmstart_sha256") == af_sha):
            return p.name
    return None


# O1-01 (2026-10-11): a warm-start is only as current as what it was built
# from. A station prepared ahead used to cross its OLD warm-start after the
# history was parsed again or the identity blocks were edited, every row
# green. The emit report records the intermediate's hash and the block
# drafts' hash; the move-in plan and apply compare both with what the station
# holds now. Same token-led shape as rehearsal-stale, so the console can map
# it to its fix sentence.
WARMSTART_STALE = "warmstart-stale"
WARMSTART_STALE_REASON = (
    f"{WARMSTART_STALE}: the history or the identity blocks changed since "
    "this warm-start was built, or the station's donor was provisioned again "
    "— build it again, then rehearse it")
WARMSTART_UNTRACED_REASON = (
    f"{WARMSTART_STALE}: there is no record of what this warm-start was "
    "built from, so it cannot be shown to match the history and identity "
    "blocks the station holds now — build it again, then rehearse it")


def _blocks_sha256(root: Path) -> str:
    """One hash over the four identity-block drafts as an emit would inject
    them (a missing file reads as empty, exactly as the emit reads it).
    Label and byte length lead each draft, so text cannot slide between
    blocks unnoticed. A hash only — no draft text leaves this function."""
    h = hashlib.sha256()
    for label in BLOCK_LABELS:
        p = root / "blocks" / f"{label}.md"
        data = (p.read_text(encoding="utf-8") if p.is_file() else "") \
            .encode("utf-8")
        h.update(f"{label}:{len(data)}\n".encode("utf-8"))
        h.update(data)
    return h.hexdigest()


def _warmstart_head_problem(af: Path, being: str) -> str | None:
    """Why this warm-start's agent-level system line must not cross, or None.
    One check for the move-in PLAN and the move-in APPLY (K-S8: the apply
    used to trust the plan, so a warm-start naming another being could be
    applied from the Advanced surface). Reason only — the system text
    itself never leaves this function."""
    # MOVE-IN-PATH-01: the warm-start carries the DONOR's agent-level
    # system prompt verbatim, and nothing downstream rewrites it — a
    # donor provisioned as a plain probe would have the being wake
    # declaring itself a test probe. Boolean/reason only: the system
    # text itself never leaves this check.
    #
    # An agent record whose SHAPE this check cannot read is its own
    # refusal, not a silent pass: a non-dict agents[0] or a non-string
    # system used to raise inside the try and land on _sys=None, which
    # reads exactly like "the head is fine". A top level that parses to
    # something other than an object is the same kind of unreadable and
    # gets the same refusal. A file that will not parse as JSON at all,
    # and one that carries no agents, are still left to the emit +
    # verify checks that own those.
    _sys = None
    _unreadable = False
    try:
        _doc = json.loads(af.read_text(encoding="utf-8"))
    except Exception:
        _doc = None
    if isinstance(_doc, dict):
        _ags = _doc.get("agents")
        if _ags is None or (isinstance(_ags, list) and not _ags):
            _sys = None            # nothing to read here
        elif not isinstance(_ags, list) or not isinstance(_ags[0], dict):
            _unreadable = True
        else:
            _raw_sys = _ags[0].get("system")
            if _raw_sys is None:
                _sys = ""          # absent head — the S05 refusal
            elif isinstance(_raw_sys, str):
                _sys = _raw_sys
            else:
                _unreadable = True
    elif _doc is not None:
        # The file parsed, but its top level is not an agent record at
        # all (a bare list, a string, a number). That is a shape this
        # check cannot read, not a head it has cleared.
        _unreadable = True
    if _unreadable:
        return (
            "warm-start's agent record is unreadable — re-emit "
            "before moving in")
    elif _sys is not None and not _sys.strip():
        # Kimi L12: an absent or empty head is not a probe's head — say what
        # it is. Refused the same way.
        return (
            "warm-start has no system line — its donor was not made by "
            "this station's donor step; provision this station's donor "
            "again and build the warm-start again")
    elif _sys is not None and "test probe" in _sys.lower():
        return (
            "warm-start carries a probe system prompt — re-provision "
            "the donor and re-emit")
    elif _sys is not None and not _sys.lstrip().startswith(
            f"You are {being},"):
        # Kimi L12: anchored to the START of the system text — a head made
        # for another being that merely quotes "You are <being>," further
        # down is still another being's head.
        # K-S8: the donor step stamps "You are <being>, a being in
        # the Hearth." and the emit carries it verbatim. Another
        # being's donor dropped into this station passed every other
        # gate, and the being would wake each day under the wrong
        # name in a line no surface shows. The line must name THIS
        # being. Reason only — the text itself stays here.
        return (
            f"warm-start's system line does not name this being "
            f"('{being}') — its donor was made for another being or "
            "by hand; provision this station's donor again and build "
            "the warm-start again")
    return None


def _unparsed_exports_problem(root: Path) -> str | None:
    """None, or the plain reason a station holding several exports may not
    cross: at least one of them was added after the parse that wrote the
    history in use, so that history is not known to be the one the Steward
    means (a station prepared yesterday, a fresh export added today and never
    parsed — every other gate is green on yesterday's history). File names
    only; never raises."""
    newer = station_mod.exports_since_parse(root)
    if not newer:
        return None
    return ("this station holds more than one export, and "
            f"{', '.join(newer)} "
            f"{'was' if len(newer) == 1 else 'were'} added after the history "
            "in use was parsed — parse the export you mean under Advanced → "
            "2 · Parse, then build and rehearse again")


def _warmstart_stale(root: Path, af: Path) -> str | None:
    """None when the newest emit report describes exactly this warm-start
    file AND the intermediate, block drafts and donor file it was built from
    are the ones the station holds now; otherwise the plain reason to build
    it again.
    Fails closed: a missing or unreadable emit report, one about a different
    file, or one written before the drafts' hash was recorded cannot show the
    warm-start is current. Hashes only; never raises."""
    try:
        reports = sorted((root / "reports").glob("emit-*.json"))
        last = (json.loads(reports[-1].read_text(encoding="utf-8"))
                if reports else None)
        if (not isinstance(last, dict)
                or not last.get("out_sha256")
                or last.get("out_sha256") != sha256_file(str(af))):
            return WARMSTART_UNTRACED_REASON
        if not last.get("intermediate_sha256") or not last.get("blocks_sha256"):
            return WARMSTART_UNTRACED_REASON
        if (last["intermediate_sha256"] != sha256_file(
                str(root / "intermediate" / "intermediate.json"))
                or last["blocks_sha256"] != _blocks_sha256(root)):
            return WARMSTART_STALE_REASON
        # D6: and the donor it was built from is still that file in donor/.
        # Only when the emit report names the donor and its hash (every
        # report the emit route writes does); a donor provisioned again
        # since, or removed, makes the warm-start one to build again.
        d_file, d_sha = last.get("donor_file"), last.get("donor_sha256")
        if d_sha and isinstance(d_file, str) and d_file:
            d_path = root / "donor" / d_file
            if (os.path.basename(d_file) != d_file or not d_path.is_file()
                    or sha256_file(str(d_path)) != d_sha):
                return WARMSTART_STALE_REASON
    except (OSError, ValueError):
        return WARMSTART_UNTRACED_REASON
    return None


def _keep_replaced_donor(dest: Path, new_text: str):
    """D6 — called before the donor step writes `dest`. Returns False when
    `dest` already holds exactly `new_text` (leave it; write nothing), None
    when there is no earlier donor, otherwise the NAME the earlier donor is
    now also kept under: `<donor name>.replaced-<sha256, 12 hex>.old`, beside
    it. Kept by hard link (a copy where links are refused), so the earlier
    bytes exist under the kept name before the new donor replaces `dest` —
    a failure at any point loses neither. The kept name is derived from the
    content, so keeping the same bytes twice is one file. Raises OSError if
    the earlier donor cannot be read or kept: the caller then does not write,
    and the earlier donor stays where it was."""
    if not dest.is_file():
        return None
    old_sha = sha256_file(str(dest))
    if old_sha == hashlib.sha256(new_text.encode("utf-8")).hexdigest():
        return False
    kept = dest.with_name(f"{dest.name}.replaced-{old_sha[:12]}.old")
    if not (kept.is_file() and sha256_file(str(kept)) == old_sha):
        try:
            kept.unlink(missing_ok=True)
            os.link(dest, kept)
        except OSError:
            _atomic_write_bytes(kept, dest.read_bytes())
    return kept.name


def _register_being(being: str, agent_id: str,
                    context_window: dict | None = None,
                    attempt: str | None = None) -> str:
    """Write the canonical being manifest + scaffold folders for a moved-in
    being — the same shape and values provisioner.provision_being writes for a
    default prepared home, with ONE deliberate difference: the `hands` block
    below, which only the move-in path writes (MOVE-IN-PATH-08, Grant
    2026-09-06). Otherwise the moved-in being is indistinguishable from a
    freshly-provisioned one to being_config / being_lifecycle / the WBC.

    - context_window (M3, 2026-10-08): ONLY when the station saved a window
      for its target model — {"<handle>": <int>}, the per-model shape every
      swap surface resolves (model_swap.manifest_window_override). No saved
      window -> no key, exactly as before.

    - purpose_profile 'prepared_home' (the WBC eligibility gates in
      manage_router/server.py whitelist {prepared_home, probe}; any other value
      locks the being out of the Well-Being Center).
    - capabilities {web_search: False, lattice: True} mirrors provision_being's
      default-BEING_BUNDLE caps; the equip step then reconciles the lattice/
      web_search tools against these flags.
    - hands {enabled: False} closes the Hands gate at arrival (MOVE-IN-PATH-08,
      Grant 2026-09-06). `request_hands` stays in the floor bundle, but
      manage_router.hands_enabled() is default-ON — an absent block reads
      "enabled" — so the arriving being would otherwise hold a live launch
      trigger the Steward has been told is off. The explicit false is the only
      thing that closes it; the Steward opens Hands in the WBC Tools area.
      provision_being writes no `hands` block, so a freshly-provisioned being
      still arrives Hands-default-ON — the asymmetry is deliberate for now
      (the finding is about the move-in path) and is Grant's to settle.
    - sleeptime off, status active. Returns the manifest filename. The caller
      equips the BEING_BUNDLE floor (ensure_standard + apply_capabilities) after
      this; beyond-floor capabilities are the Steward's manual WBC step."""
    _ensure_scripts_path()
    import being_config
    import provisioner
    beings_root = being_config.BEINGS_ROOT
    being_dir = beings_root / being
    # The top-level home dir is created atomically by the sole caller
    # (movein_apply) under the step guard — mkdir(exist_ok=False) there is the
    # ownership guarantee (GPT-NEW-001). Here we only populate the sub-rooms
    # inside that already-created home.
    # D7: the same rooms, in the same modes, as a provisioned home — made by
    # the provisioner's own helper (each folder chmod 0o775 whatever the
    # process umask, and Hands/.queue, which this path used to leave out),
    # then the image queue as the image bundle's attach sets it (re-owned to
    # the Images folder's owner, setgid 0o2775) so the host watcher can
    # always write there.
    import tool_manager
    try:
        being_dir.chmod(provisioner.SCAFFOLD_MODE)
    except OSError:
        pass
    _made: list = []
    _shape = provisioner.ProvisionResult(status="ok", name=being, kind="being")
    provisioner._make_dirs([being_dir / sub for sub in provisioner.BEING_FOLDERS],
                           _made, _shape)
    provisioner._make_dirs([being_dir / "Hands" / ".queue"], _made, _shape)
    tool_manager._ensure_image_queue(being_dir / "Images")
    manifest = {"schema_version": 1, "purpose_profile": "prepared_home",
                "agent_id": agent_id, "status": "active",
                "capabilities": {"web_search": False, "lattice": True},
                "sleeptime": {"profile": "off"},
                "hands": {"enabled": False},
                "primary_conversation": {"mode": "implicit"}}
    if isinstance(attempt, str) and _ATTEMPT_RE.fullmatch(attempt):
        manifest["movein_attempt"] = attempt
    if context_window:
        manifest["context_window"] = dict(context_window)
    manifest_path = beings_root / f"{being}.yaml"
    # GPT-NEW-005: locked full-document create, serialized against every other
    # manifest writer (the atomic top-level home mkdir is the caller's — §GPT-NEW-001).
    being_config.write_manifest_locked(manifest_path, manifest)
    return manifest_path.name


def _equip_home_bundle(client, being: str, agent_id: str,
                       lease_fd: int | None = None,
                       created_tool_ids: list | None = None) -> dict:
    """Equip the moved-in being with the BEING_BUNDLE floor so it arrives able
    to use its rooms — the same canonical render→upsert→attach pipeline
    provisioning uses, run post-import against the existing agent:

      tool_manager.ensure_standard      → journal / chamber / stop_session
      provisioner._attach_custom_group  → lattice (RENDER + attach)
      apply_capabilities.py --being     → reconcile lattice / web_search per the
                                          just-written manifest caps

    Why the explicit lattice render: lattice is a capability-owned bundle, so
    tool_manager/repair refuse to render it and apply_capabilities can only
    ATTACH tools already in the registry — it never renders them. A fresh being
    gets its per-being lattice tools rendered at provision_being time via
    _attach_custom_group; move-in (no provision_being) must do the same, or the
    manifest's lattice:True would have no tools to attach. After the render the
    capability reconcile finds lattice in the registry and confirms it on.

    Floor is unconditional; beyond-floor caps (web_search, image, sleeptime,
    telegram, autonomous_sessions, Hands) are the Steward's manual WBC step.
    Counts-only summary; never raw tool ids.

    lease_fd: the move-in holds the being's turn lease across the arrival, and
    apply_capabilities.py takes that same lease — so the held descriptor is
    passed down (--lease-fd + pass_fds) for the reconcile to run under, verified.
    None (no lease held by the caller): the CLI takes the lease itself."""
    _ensure_scripts_path()
    import tool_manager
    import apply_capabilities
    import provisioner
    from types import SimpleNamespace
    ident = apply_capabilities.sanitize_being_identifier(being)
    # T2/B2: one created_tool_ids list threads through BOTH equip renders — the
    # standard bundles (ensure_standard: journal/chamber/stop_session/
    # request_hands/archival) AND the explicit lattice render — so a post-equip move-in
    # failure can roll back EVERY per-being tool row this equip created (HR-007
    # ownership: only names absent from the pre-upsert registry snapshot are
    # tracked). Before B2 only the lattice ids were captured, leaving the four
    # standard-bundle rows as permanent registry orphans on a failed move-in.
    # Ids are internal-only; the router pops them before any response (§2.1).
    # The caller allocates the list and passes it in, so an exception after a
    # render still leaves the ids where rollback can see them (finding 8).
    if created_tool_ids is None:
        created_tool_ids = []
    std = tool_manager.ensure_standard(client, agent_id, being, ident,
                                       created_tool_ids=created_tool_ids)
    bundles = {r["key"]: r["status"] for r in std.get("results", [])}
    # Render + attach the per-being lattice tools (the canonical provision path;
    # the station scaffold already created the Lattice/ dir these tools write to).
    _stub = SimpleNamespace(tools_attached=[], warnings=[])
    provisioner._attach_custom_group(
        client, agent_id, "lattice", being, ident, _stub, created_tool_ids)
    bundles["lattice"] = "rendered+attached"
    caps_argv = [str(SCRIPTS_DIR / "apply_capabilities.py"), "--being", being]
    if lease_fd is None:
        rc, _out = _run_script(caps_argv)
    else:
        rc, _out = _run_script(caps_argv + ["--lease-fd", str(lease_fd)],
                               pass_fds=(lease_fd,))
    tool_count = len({t.name for t in
                      client.agents.tools.list(agent_id=agent_id, limit=1000)})
    return {"bundles": bundles, "capabilities_rc": rc,
            "tool_count": tool_count, "created_tool_ids": created_tool_ids}


# ── Router factory ───────────────────────────────────────────────────────────
def create_transporter_router(get_client=None,
                              local_model_gate=None) -> APIRouter:
    """Build the Threshold router. `get_client` is an optional zero-arg callable
    returning the live Letta client; server.py injects the canonical Hearth
    client at mount. The offline endpoints never call it. A box endpoint with no
    client injected returns the honest 501 stub.

    `local_model_gate` (O1-08): local_model_gate(being, model) -> str | None,
    the plain reason a local model must not be started for `being` now
    (server.py injects conductor.model_switch_refusal — another being is in a
    day or a turn on a different local model). The donor step, the trust-check
    and the rehearsal answer 409 with it before they start anything. None
    (the default): no such check."""
    router = APIRouter()

    def _refuse_if_card_busy(being: str, model) -> None:
        """Raise the honest 409 when the gate names a reason; otherwise
        return. A gate that is absent, cannot look or raises refuses nothing
        (the Conductor's own rule for its gate)."""
        if local_model_gate is None or not isinstance(model, str) or not model:
            return
        try:
            why = local_model_gate(being, model)
        except Exception:
            return
        if why:
            raise HTTPException(
                409, f"{LOCAL_MODEL_BUSY}: this step runs on a local model "
                     f"({model}), and {why} Nothing was started.")

    # ---------- stations -----------------------------------------------------
    @router.get("/stations")
    def stations_list() -> JSONResponse:
        rows = []
        if STATIONS_ROOT.is_dir():
            for d in sorted(STATIONS_ROOT.iterdir()):
                if d.is_dir() and BEING_RE.match(d.name):
                    st = station_mod.build_status(d.name)
                    with _locks_guard:
                        busy = _station_busy.get(d.name)
                    rows.append({
                        "being": d.name,
                        "source_files": len(st["folders"]["source"]),
                        "intermediate": st["intermediate"],
                        "blocks": {k: v["state"] for k, v in
                                   st["blocks"].items()},
                        "donor_present": st["donor_present"],
                        "warmstart_present": st["warmstart_present"],
                        "busy_step": busy,
                    })
        return JSONResponse({"stations": rows})

    @router.post("/stations/create")
    def stations_create(req: CreateStationReq) -> JSONResponse:
        being = _being_or_400(req.being)
        if (STATIONS_ROOT / being).exists():
            raise HTTPException(409, "station already exists")
        rc = station_mod.init_station(being)
        if rc != 0:
            raise HTTPException(400, "station init refused (see server log)")
        return JSONResponse({"ok": True, "being": being,
                             "status": station_mod.build_status(being)})

    @router.get("/stations/{being}")
    def station_status(being: str) -> JSONResponse:
        root = _station_or_404(being)
        st = station_mod.build_status(being)
        # Wave T — ADDITIVE read-only field: which mutating step (if any) is
        # running for this being right now. The one-card console's resume
        # truth ("you are here"); never required by any existing client.
        with _locks_guard:
            st["busy_step"] = _station_busy.get(being)
        # Target-model wave — ADDITIVE read-only field: the station's saved
        # target handle (null = the local provision default end-to-end).
        st["target_model"] = _read_target_model(root)
        # Finding 10 — ADDITIVE: the live manifest, so a resume with no
        # move-in report can still see that the being is already home.
        # home_present is a boolean. home_attempt is the opaque token this
        # registration wrote, or null when it recorded none. The rest of
        # the manifest stays off this response.
        st["home_present"] = _home_present(being)
        st["home_attempt"] = (
            _home_attempt(being) if st["home_present"] else None)
        # O1-07 — ADDITIVE: the most messages a move-in's verify will read,
        # and whether the parsed history is at it. Known as soon as the
        # history is parsed; the rehearsal used to be the first to say.
        st["message_ceiling"] = _VERIFY_CEILING
        st["over_message_ceiling"] = _over_message_ceiling(st["intermediate"])
        return JSONResponse(st)

    # O1-08: the other beings living on a local model that is not the local
    # default (name + model handle only). Its own small read, asked by the
    # card at the moment it is about to load the local default on the
    # graphics card — not part of the polled status.
    @router.get("/stations/{being}/local-residents")
    def local_residents(being: str) -> JSONResponse:
        _station_or_404(being)
        return JSONResponse(
            {"being": being,
             "local_residents": _other_local_residents(being)})

    # ---------- source -------------------------------------------------------
    @router.post("/stations/{being}/source")
    def source_upload(being: str, req: UploadSourceReq) -> JSONResponse:
        root = _station_or_404(being)
        name = _plain_name_or_400(req.filename)
        if not name.lower().endswith(".json"):
            raise HTTPException(400, "source exports are .json files")
        # T6 (review): reject on the ENCODED length first — the cap is an
        # accident guard, and decoding a quarter-gigabyte body before
        # checking defeats its point (b64 is 4/3 the raw size).
        if len(req.content_b64) > UPLOAD_CAP_BYTES * 4 // 3 + 8:
            raise HTTPException(413, "export exceeds the upload cap")
        try:
            raw = base64.b64decode(req.content_b64, validate=True)
        except Exception:
            raise HTTPException(400, "content_b64 is not valid base64")
        if len(raw) > UPLOAD_CAP_BYTES:
            raise HTTPException(413, "export exceeds the upload cap")
        try:
            json.loads(raw.decode("utf-8"))
        except Exception:
            raise HTTPException(400, "file is not valid JSON")
        dest = root / "source" / name
        # BUG-53: the raw export is preserved exactly as received — a name
        # collision must never silently replace it. Same bytes → idempotent
        # OK (additive already_present:true); different bytes → honest 409.
        if dest.is_file():
            existing_sha = sha256_file(str(dest))
            if hashlib.sha256(raw).hexdigest() == existing_sha:
                return JSONResponse({"ok": True, "filename": name,
                                     "bytes": len(raw),
                                     "sha256": existing_sha,
                                     "already_present": True})
            raise HTTPException(
                409, f"a DIFFERENT export named '{name}' is already in this "
                     "station — raw exports are preserved as received, never "
                     "replaced. Rename the file you are uploading, or open "
                     "the station's existing export instead.")
        _atomic_write_bytes(dest, raw)
        return JSONResponse({"ok": True, "filename": name,
                             "bytes": len(raw),
                             "sha256": sha256_file(str(dest))})

    # ---------- chats listing (counts-only operator picker) ------------------
    @router.post("/stations/{being}/chats")
    def chats_list(being: str, req: ChatsReq) -> JSONResponse:
        root = _station_or_404(being)
        if req.provider not in FRONTENDS:
            raise HTTPException(400, "provider must be openwebui")
        src = _existing_in(root, "source", req.source_file)
        # D5: unique per request. _stamp() is to the second, and this route
        # runs in the threadpool — two listings in one second shared a name,
        # and whichever finished first deleted the other's report.
        tmp_report = (root / "reports"
                      / f"chats-{_stamp()}-{secrets.token_hex(4)}.json")
        try:
            rc, out = _run([sys.executable, str(FRONTENDS[req.provider]),
                            str(src), "--list-chats",
                            "--report-json", str(tmp_report)])
            if rc != 0:
                raise HTTPException(422, f"chat listing failed: {out[:400]}")
            data = json.loads(tmp_report.read_text(encoding="utf-8"))
            return JSONResponse(data)
        finally:
            tmp_report.unlink(missing_ok=True)  # transient — not a run report

    # ---------- parse ---------------------------------------------------------
    @router.post("/stations/{being}/parse")
    def parse(being: str, req: ParseReq) -> JSONResponse:
        root = _station_or_404(being)
        # Kimi M5: the parse's time is the moment it was ASKED FOR — taken
        # here, before the export is chosen or read, and handed to the front
        # end, which writes it as the intermediate's source.extracted_at. It
        # used to be stamped when the parse finished, so an export uploaded
        # while a parse ran was older than the stamp and was never named by
        # the "added after the history in use was parsed" check.
        parse_started_at = datetime.now(timezone.utc).isoformat()
        if req.provider not in FRONTENDS:
            raise HTTPException(400, "provider must be openwebui")
        if req.remainder not in REMAINDERS:
            raise HTTPException(400, "bad remainder policy")
        window = max(WINDOW_MIN, min(WINDOW_MAX, int(req.window)))
        oversize = max(1000, min(100_000, int(req.oversize_chars)))
        src = _existing_in(root, "source", req.source_file)
        inter = root / "intermediate" / "intermediate.json"
        report = root / "reports" / f"parse-{_stamp()}.json"

        # HR-010: a parse REWRITES intermediate/intermediate.json — the very
        # file a running emit re-reads and hands its backend subprocess — and
        # reads blocks/ + handle_map.json. Enter the same per-being registry
        # as the box steps BEFORE any argv is built, held across the
        # subprocess: a step mid-flight refuses this parse (and vice versa),
        # and a double-fired parse meets an honest same-step 409 instead of
        # silent last-writer-wins on the intermediate.
        with _station_step(being, "parse"):
            argv = [sys.executable, str(FRONTENDS[req.provider]), str(src),
                    "--being", being, "-o", str(inter),
                    "--window", str(window), "--remainder", req.remainder,
                    "--oversize-chars", str(oversize),
                    "--parse-started-at", parse_started_at,
                    "--report-json", str(report),
                    "--persona", str(root / "blocks" / "persona.md"),
                    "--human", str(root / "blocks" / "human.md"),
                    "--self-state", str(root / "blocks" / "self_state.md"),
                    "--threads", str(root / "blocks" / "threads.md")]
            if req.chats:
                if len(req.chats) > 500:
                    raise HTTPException(400, "chats selector too long")
                argv += ["--chats", req.chats]
            if req.fallback_handle:
                if not HANDLE_RE.match(req.fallback_handle):
                    raise HTTPException(400, "fallback handle is not a "
                                             "provider/model handle")
                argv += ["--fallback-handle", req.fallback_handle]
            # Ratified model-handle pins: if the station has a handle_map.json,
            # validate it and feed it to frontend_owui.py's --handle-map (exact
            # owui_id → handle, checked first in normalize_handle). The loader
            # takes a path to a persistent file — no temp needed. An
            # existing-but-invalid map is a 422 (never parse with a bad map).
            # Read under the step guard, so a pin edit can't land between this
            # validation and the subprocess re-reading the same file.
            hmap = root / "handle_map.json"
            if hmap.is_file():
                try:
                    pins = json.loads(hmap.read_text(encoding="utf-8"))
                except Exception:
                    raise HTTPException(422, "handle_map.json is not valid "
                                             "JSON — fix or clear the pins "
                                             "before parsing")
                if not isinstance(pins, dict) or not all(
                        isinstance(k, str) and isinstance(v, str)
                        for k, v in pins.items()):
                    raise HTTPException(422, "handle_map.json must be an "
                                             "object of string→string "
                                             "{owui_id: handle}")
                bad = sum(1 for v in pins.values() if not HANDLE_RE.match(v))
                if bad:
                    raise HTTPException(422, f"handle_map.json has {bad} "
                                             "invalid handle(s) — each must "
                                             "be a provider/model handle")
                argv += ["--handle-map", str(hmap)]

            rc, out = _run(argv)
            if rc != 0:
                raise HTTPException(422, f"parse failed: {out[:600]}")
            data = json.loads(report.read_text(encoding="utf-8"))
            data["report_file"] = report.name
            data["stdout"] = out
            # The length the parse counted "oversize_turns" against, so the
            # page states the number the server used (never its own copy).
            data["oversize_chars"] = oversize
            return JSONResponse(data)

    # ---------- transcript (the parsed turns) --------------------------------
    # The Steward's read surface for the being's own history on this loopback
    # console (the deliberate §2 exception, alongside the identity drafts):
    # read-only, offline (no client), reads the station's intermediate.json.
    @router.get("/stations/{being}/turns")
    def turns(being: str) -> JSONResponse:
        root = _station_or_404(being)
        inter = root / "intermediate" / "intermediate.json"
        if not inter.is_file():
            raise HTTPException(404, "no intermediate — parse first")
        doc = json.loads(inter.read_text(encoding="utf-8"))
        rows = [{
            "role": t.get("role"),
            "text": t.get("text", ""),
            "ts": t.get("ts"),
            "source_conv": t.get("source_conv"),
            "source_model": t.get("source_model"),
        } for t in doc.get("turns", [])]
        wp = doc.get("window_policy") or {}
        return JSONResponse({
            "being": being,
            "turns": rows,
            "window_policy": {
                "recent_in_context": wp.get("recent_in_context"),
                "remainder": wp.get("remainder"),
            },
        })

    # ---------- identity-block drafts (deliberate authoring surface) ---------
    @router.get("/stations/{being}/blocks")
    def blocks_get(being: str) -> JSONResponse:
        root = _station_or_404(being)
        out = {}
        for label in BLOCK_LABELS:
            p = root / "blocks" / f"{label}.md"
            text = p.read_text(encoding="utf-8") if p.is_file() else ""
            out[label] = {"text": text, "chars": len(text),
                          "limit": station_mod.BLOCK_LIMITS[label]}
        return JSONResponse({"blocks": out,
                             "note": "drafts are Steward/being-authored; "
                                     "empty keeps the donor placeholder"})

    @router.put("/stations/{being}/blocks/{label}")
    def blocks_put(being: str, label: str, req: BlockPutReq) -> JSONResponse:
        root = _station_or_404(being)
        if label not in BLOCK_LABELS:
            raise HTTPException(400, "unknown block label")
        if len(req.text) > 100_000:
            raise HTTPException(413, "draft unreasonably large")
        # HR-010: the drafts are step INPUTS (emit-apply re-injects the
        # CURRENT files) — a save landing mid-step would silently change what
        # the typed confirmation emits. Same registry, honest 409.
        with _station_step(being, "blocks"):
            p = root / "blocks" / f"{label}.md"
            _atomic_write(p, req.text)
            limit = station_mod.BLOCK_LIMITS[label]
            return JSONResponse({
                "ok": True, "label": label, "chars": len(req.text),
                "limit": limit,
                "warning": (f"over the {limit}-char limit — trim before emit"
                            if len(req.text) > limit else None)})

    # ---------- model-handle pins (light config, block-draft pattern) --------
    # Pins persist to stations/<being>/handle_map.json as {owui_id: handle};
    # parse reads them via --handle-map. A pin is low-risk reversible config —
    # it only changes how a FUTURE parse resolves a handle, shapes no identity,
    # writes no .af — so it uses the light save shape (direct PUT/DELETE, atomic
    # write, counts read-back), NOT the typed-phrase gate.
    def _read_handle_map(root: Path) -> dict:
        p = root / "handle_map.json"
        if not p.is_file():
            return {}
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return {}
        return d if isinstance(d, dict) else {}

    @router.get("/stations/{being}/handle-map")
    def handle_map_get(being: str) -> JSONResponse:
        root = _station_or_404(being)
        return JSONResponse({"handle_map": _read_handle_map(root)})

    @router.put("/stations/{being}/handle-map")
    def handle_map_put(being: str, req: HandlePinReq) -> JSONResponse:
        root = _station_or_404(being)
        owui_id = req.owui_id.strip()
        handle = req.handle.strip()
        if not OWUI_ID_RE.match(owui_id):
            raise HTTPException(400, "owui_id must be a plain model id "
                                     "(no path separators)")
        if not HANDLE_RE.match(handle):
            raise HTTPException(400, "handle must be a provider/model handle")
        # HR-010: pins are parse INPUTS (--handle-map) — the light save shape
        # stays (no typed-phrase gate), but an edit must not land mid-step;
        # the registry also serializes two concurrent pin edits' read-
        # modify-write of the map.
        with _station_step(being, "pins"):
            pins = _read_handle_map(root)
            pins[owui_id] = handle
            _atomic_write(root / "handle_map.json",
                          json.dumps(pins, ensure_ascii=False, indent=2)
                          + "\n")
            return JSONResponse({"ok": True, "pins": len(pins),
                                 "handle_map": pins})

    @router.delete("/stations/{being}/handle-map/{owui_id}")
    def handle_map_delete(being: str, owui_id: str) -> JSONResponse:
        root = _station_or_404(being)
        oid = owui_id.strip()
        if not OWUI_ID_RE.match(oid):
            raise HTTPException(400, "invalid owui_id")
        # HR-010: same registry as the PUT above — a pin removal is the same
        # station-input mutation.
        with _station_step(being, "pins"):
            pins = _read_handle_map(root)
            removed = oid in pins
            pins.pop(oid, None)
            if removed:
                if pins:
                    _atomic_write(root / "handle_map.json",
                                  json.dumps(pins, ensure_ascii=False,
                                             indent=2) + "\n")
                else:
                    (root / "handle_map.json").unlink(missing_ok=True)
            return JSONResponse({"ok": True, "removed": removed,
                                 "pins": len(pins), "handle_map": pins})

    # ---------- target model (light config, block-draft pattern) -------------
    # The model the being will LIVE on after move-in. Persists to
    # stations/<being>/target_model.json as {"handle": ..., "set_at": ...}
    # (+ an optional "window": <int> since 2026-10-08, M3).
    # Downstream consumers: emit (sizes the live-tail token budget for the
    # target's window instead of the 32K local donor's) and move-in (applies
    # the target via the proven WBC swap sequence before the initial restore
    # point). Absent file == today's behavior end-to-end: the local provision
    # default, donor-window budget, no swap. Like pins, this is low-risk
    # reversible config — light save shape (no typed-phrase gate), but it is
    # an emit/move-in INPUT, so edits serialize on the HR-010 step registry.
    # M3 (2026-10-08): an optional "window" beside the handle — the window to
    # live at on that model. Emit sizes the live tail for it, the move-in plan
    # shows it (window_source "saved"; "derived" when absent), and move-in
    # applies it through the same clamp the WBC and the Lounge use and records
    # it in the arrival's manifest per model (the shape
    # model_swap.manifest_window_override reads).
    # 2026-10-09: the console's "Window (tokens)" field. The GET takes two
    # optional query parameters, ?handle=<h>[&window=<n>], and then ALSO
    # answers a `preview` of that choice (_target_preview): the derived
    # window, the arrival window, the PUT's own refusal and the plan's own
    # warnings. Read-only; with no query the GET is the read it always was.
    def _read_target(root: Path) -> tuple:
        """(handle, window) from target_model.json; (None, None) when absent
        or unreadable. A window that is not a whole number of at least
        TARGET_WINDOW_MIN reads as None (the derived default)."""
        p = root / "target_model.json"
        if not p.is_file():
            return None, None
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return None, None
        if not isinstance(d, dict):
            return None, None
        h = d.get("handle")
        if not (isinstance(h, str) and HANDLE_RE.match(h)):
            return None, None
        w = d.get("window")
        if not (isinstance(w, int) and not isinstance(w, bool)
                and w >= TARGET_WINDOW_MIN):
            w = None
        return h, w

    def _read_summarizer(root: Path) -> str | None:
        try:
            doc = json.loads((root / "target_model.json").read_text(encoding="utf-8"))
            value = doc.get("summarizer")
            return value if isinstance(value, str) and value else None
        except (OSError, ValueError, AttributeError):
            return None

    def _read_target_model(root: Path) -> str | None:
        return _read_target(root)[0]

    def _target_refusal(handle: str, window) -> tuple | None:
        """(status, detail) the PUT refuses this choice with, or None when it
        would be saved. ONE rule, read by the PUT and by the preview the
        console shows beside its window field (2026-10-09), so the page can
        say the refusal before anything is written — in the PUT's own words.
        Order as the PUT has always checked: the handle's shape, the window's
        minimum, the list's readability, the list itself."""
        if not HANDLE_RE.match(handle):
            return 400, "target must be a provider/model handle"
        if window is not None and window < TARGET_WINDOW_MIN:
            return 400, (f"window must be at least "
                         f"{TARGET_WINDOW_MIN:,} tokens (leave it "
                         "out for the model's derived default)")
        _ensure_scripts_path()
        import model_swap
        allowed = model_swap.allowed_model_values()
        if not allowed:
            # Fail closed for a config WRITE: an unvalidatable handle is not
            # saved (contrast manage_router's read-side "allow-list
            # unavailable" null verdict).
            return 503, ("model list unavailable — "
                         "model_options.json unreadable")
        if handle not in allowed:
            return 400, ("target is not on the curated model list "
                         "(model_options.json)")
        return None

    def _target_preview(root: Path, handle: str, window) -> dict:
        """What `handle` (at `window`, None = the field left empty) would
        arrive as — the answer behind the console's "Window (tokens)" field
        (2026-10-09). Every number and sentence comes from the helpers the
        emit plan and the move-in plan already use, so the page never does
        window arithmetic and cannot disagree with the plan:

          refusal         the PUT's own sentence when it would refuse this
                          choice (_target_refusal), else None
          derived_window  the window the model gets with NO saved window
                          (model_swap.planned_window, no override)
          arrival_window  the window this choice lands on (the same call,
                          with the window as the override)
          warnings        the plan's own sentences for it: the saved-window
                          note (_saved_window_note) and the API overrun
                          warning (model_swap.window_overrun_warning) — and,
                          when the live registry could not tell the window,
                          one sentence saying so (a window is never guessed)

        The arrival starts from the donor's model and window, read exactly as
        the emit plan reads them (the single .af in donor/); with no station
        or no donor yet, from none. A donor-dependent answer without its facts
        is provisional, with no claimed window and a public explanation.
        Read-only: nothing is written, and no station is made. A window is claimed only for a choice the PUT would
        save; the derived window is still told when only the window is
        refused. Never raises."""
        _ensure_scripts_path()
        import model_swap
        refusal = _target_refusal(handle, window)
        out = {"handle": handle, "window": window,
               "window_min": TARGET_WINDOW_MIN,
               "refusal": refusal[1] if refusal else None,
               "kind": None, "derived_window": None, "arrival_window": None,
               "warnings": [], "provisional": False,
               "provisional_reason": None}
        if _target_refusal(handle, None) is not None:
            return out            # the model itself would be refused
        cur_h = cur_w = cur_mt = None
        try:
            donors = sorted((root / "donor").glob("*.af"))
        except OSError:
            donors = []
        if len(donors) == 1:
            cur_h, cur_w, cur_mt = _af_llm(donors[0])
        client = _live()

        def _planned(override):
            return model_swap.planned_window(
                client, handle, override=override, current_handle=cur_h,
                current_window=cur_w, current_max_tokens=cur_mt)

        base = _planned(None)
        out["kind"] = base["kind"]
        # Reduce-only Ollama arrival needs the donor's model and window.
        # A same-handle API donor keeps its reply allowance. Without a fixed
        # overlay, the registry default does not bound that allowance: a larger
        # donor allowance can raise both the derived and requested windows.
        # Wait for donor facts instead of claiming either number as certain.
        # llama.cpp needs donor facts only as fallback.
        api_needs_donor = (
            base["kind"] == "api" and not model_swap.corrected_max_output(handle)
            and (not cur_h or (cur_h == handle and not cur_mt)))
        donor_dependent = (
            (base["kind"] == "local" and (not cur_h or not cur_w))
            or api_needs_donor
            or (cur_h == handle and (
                (base["kind"] == "llamacpp" and not cur_w
                    and not base["model_max"]))))
        if donor_dependent:
            out["provisional"] = True
            out["provisional_reason"] = "An estimate until the station is prepared."
            return out             # no unconditional number without its facts
        out["derived_window"] = base["window"]
        if refusal is not None:
            return out            # only the window is refused
        pw = _planned(window) if window is not None else base
        out["arrival_window"] = pw["window"]
        if not pw["window"]:
            out["warnings"].append(
                f"could not read the window {handle} will hold from the live "
                "model registry (is Letta running?)")
            return out
        note = _saved_window_note(handle, window, pw)
        if note:
            out["warnings"].append(note)
        overrun = model_swap.window_overrun_warning(
            handle, pw["window"], pw["max_tokens"], pw["model_max"])
        if overrun:
            out["warnings"].append(overrun)
            # With no fixed overlay and no donor reply allowance on record,
            # the allowance in that warning is the registry's — an assumption
            # until the donor is prepared, so it is said as one.
            if (base["kind"] == "api"
                    and not model_swap.corrected_max_output(handle)
                    and (not cur_h or (cur_h == handle and not cur_mt))):
                out["warnings"].append(_REGISTRY_ALLOWANCE_NOTE)
        return out

    @router.get("/stations/{being}/target-model")
    def target_model_get(being: str, handle: str | None = None,
                         window: int | None = None) -> JSONResponse:
        _ensure_scripts_path()
        import model_swap
        if handle is None:
            if window is not None:
                raise HTTPException(400, "a window is previewed with a "
                                         "handle (?handle=…&window=…)")
            # The plain read — unchanged.
            root = _station_or_404(being)
            saved_handle, saved_window = _read_target(root)
        else:
            # 2026-10-09 — the preview: additive, read-only, and asked for a
            # choice that is not saved yet, so it needs no station (the one
            # card asks before it creates one). What the station holds, if
            # there is one, rides beside it under the same keys as the read.
            root = STATIONS_ROOT / _being_or_400(being)
            saved_handle, saved_window = (
                _read_target(root) if root.is_dir() else (None, None))
        body = {"target_model": saved_handle,
                "is_api": (model_swap.is_api_model(saved_handle)
                           if saved_handle else None)}
        summarizer = _read_summarizer(root)
        if summarizer is not None:
            body["summarizer"] = summarizer
        if saved_window is not None:
            body["window"] = saved_window   # additive: only when one is saved
        if handle is not None:
            body["preview"] = _target_preview(root, handle.strip(), window)
        return JSONResponse(body)

    @router.put("/stations/{being}/target-model")
    def target_model_put(being: str, req: TargetModelPutReq) -> JSONResponse:
        root = _station_or_404(being)
        handle = req.handle.strip() if req.handle is not None else None
        summarizer = req.summarizer.strip() if req.summarizer is not None else None
        if handle is None:
            if req.window is not None or not summarizer:
                raise HTTPException(400, "Choose a model for the window, or a summarizer.")
        else:
            refusal = _target_refusal(handle, req.window)
            if refusal:
                raise HTTPException(*refusal)
        if summarizer is not None:
            refusal = _target_refusal(summarizer, None)
            if refusal:
                raise HTTPException(refusal[0], "The summarizer could not be saved. "
                                    "Choose a model from the menu once the model list is available.")
        _ensure_scripts_path()
        import model_swap
        doc = {"handle": handle}
        if summarizer is not None:
            doc["summarizer"] = summarizer
        if req.window is not None:
            doc["window"] = int(req.window)
        doc["set_at"] = _now()
        with _station_step(being, "target"):
            _atomic_write(root / "target_model.json",
                          json.dumps(doc, ensure_ascii=False, indent=2) + "\n")
            body = {"ok": True, "target_model": handle,
                    "is_api": model_swap.is_api_model(handle) if handle else None}
            if summarizer is not None:
                body["summarizer"] = summarizer
            if req.window is not None:
                body["window"] = int(req.window)
            return JSONResponse(body)

    @router.delete("/stations/{being}/target-model")
    def target_model_delete(being: str) -> JSONResponse:
        root = _station_or_404(being)
        with _station_step(being, "target"):
            p = root / "target_model.json"
            removed = p.is_file()
            p.unlink(missing_ok=True)
            return JSONResponse({"ok": True, "removed": removed,
                                 "target_model": None})

    # ---------- emit (gated: plan → typed phrase → apply → read-back) --------
    def _live_budget(target_model: str, pw: dict,
                     saved_window: int | None = None) -> tuple:
        """(live_budget_tokens, live_budget_basis, warning-or-None) for an emit
        whose curated target is `target_model` and whose planned arrival is
        `pw` (model_swap.planned_window — the plan-time twin of what move-in
        applies, so the emit sizes the live tail for the window the being
        will REALLY hold; M1/T3, 2026-10-08). The emit plan and the move-in
        plan's staleness check both read it, so the two never disagree.

        A local (Ollama) target with no saved window lives at the §6 32K
        default — the donor's own window — so it keeps the donor budget (no
        override flag). An API or llama.cpp target whose window the live
        registry cannot tell keeps the donor budget too, loudly: never a
        guessed constant that could overrun the real window (the old 100,000
        ceiling did for a 128K-max body). `saved_window` is the station's M3
        window choice (already folded into pw)."""
        if pw["kind"] == "local" and saved_window is None:
            return (None, "donor context_window (local target lives at the "
                          "32K default)", None)
        if not pw["window"]:
            return (None,
                    "donor context_window (target window unknown — the live "
                    "model registry could not be read)",
                    f"could not read the window {target_model} will hold from "
                    "the live model registry (is Letta running?) — emitting "
                    "under the donor-window budget; re-emit with the box live "
                    "so the live history is sized for the target")
        budget = int(backend_af.LIVE_BUDGET_FRACTION * pw["window"])
        return (budget,
                f"{backend_af.LIVE_BUDGET_FRACTION:g} x the {pw['window']:,}-"
                f"token window {target_model} will hold at arrival"
                + (" (the station's saved window)" if saved_window else ""),
                None)

    def _saved_window_note(target_model: str, saved_window, pw: dict):
        """A plain warning when the station's saved window will not land as
        saved (fix round 1, Codex finding 2): an Ollama window can only be
        lowered at arrival, and every model's own limits cap or floor it.
        None when nothing was saved, the arrival window is unknown, or it
        lands as saved."""
        w = pw.get("window")
        if not saved_window or not w or w == saved_window:
            return None
        why = ("an Ollama window can only be lowered at arrival — raise it "
               "afterwards in the Well-Being Center if the model can serve "
               "it" if pw.get("kind") == "local"
               else "the model's own limits set it")
        return (f"the saved window {saved_window:,} arrives as {w:,} on "
                f"{target_model} ({why})")

    def _emit_plan_state(root: Path, being: str, req: EmitPlanReq) -> dict:
        st = station_mod.build_status(being)
        donors = [f["name"] for f in st["folders"]["donor"]
                  if f["name"].endswith(".af")]
        donor = req.donor_file or (donors[0] if len(donors) == 1 else None)
        if donor:
            _plain_name_or_400(donor)
        problems = []
        if not st["intermediate"].get("present"):
            problems.append("no intermediate — parse first")
        elif not st["intermediate"].get("valid"):
            problems.append("intermediate INVALID — re-parse")
        if not donor:
            problems.append(
                "no donor selected (place exactly one fresh-provision .af in "
                "donor/, or name one)")
        elif donor not in donors:
            problems.append(f"donor/{donor} not found")
        over = [l for l, b in st["blocks"].items()
                if b["state"] == "OVER LIMIT"]
        if over:
            problems.append(f"block(s) over limit: {over}")
        if req.donor_turns not in DONOR_TURNS:
            problems.append("donor_turns must be drop|after")
        if req.remainder and req.remainder not in REMAINDERS:
            problems.append("bad remainder override")
        window = req.window
        if window is not None:
            window = max(WINDOW_MIN, min(WINDOW_MAX, int(window)))
        # A-4 donor-freshness readout: a WARNING, never a refusal (the box
        # pattern is plan-shows-truth, apply-proceeds-on-confirm — the Steward
        # may have a deliberate reason). Counts only; a malformed donor reports
        # "unreadable" rather than raising (plan endpoints stay read-only-safe).
        warnings_out: list[str] = []
        donor_nonsystem = None
        if donor and donor in donors:
            try:
                _sys_n, donor_nonsystem = backend_af.count_donor_turns(
                    root / "donor" / donor)
            except ValueError:
                warnings_out.append(
                    "donor could not be read for freshness — verify it is a "
                    "fresh 0-turn export before emitting")
            else:
                if donor_nonsystem:
                    warnings_out.append(
                        f"donor is not a fresh 0-turn export — it carries "
                        f"{donor_nonsystem} non-system message(s); with "
                        f"donor_turns=drop they are dropped at emit")
        # Target-model wave: a target re-sizes the live-tail token budget for
        # the window the being will ACTUALLY live on, not the 32K local
        # donor's — the router passes backend_af's existing
        # --max-live-window-tokens override; the proven engine stays
        # byte-identical. M1/T3/T10 (2026-10-08): the budget is half the
        # target's REAL arrival window (model_swap.planned_window — the same
        # registry read and arithmetic move-in's plan and apply use), not a
        # 100,000 constant that overran a 128K-max body and ignored llama.cpp
        # bodies entirely. See _live_budget for the local / unreadable-
        # registry cases (donor budget; loud when unreadable). A target that
        # has since fallen off the curated list emits under the donor budget
        # with a loud warning (fail-open, never a crash).
        _ensure_scripts_path()
        import model_swap
        target_model, saved_window = _read_target(root)
        live_budget_tokens = None
        live_budget_basis = "donor context_window (no target set)"
        target_window = None
        window_source = None
        if target_model:
            allowed = model_swap.allowed_model_values()
            if not allowed:
                # Fix round 6 (Grok post-landing, finding 2): an EMPTY set is
                # "the list could not be read", never "off the list" — the
                # emit still lands (donor budget), but says so, so nobody
                # re-saves a target that is fine.
                warnings_out.append(
                    f"the curated model list (model_options.json) could not "
                    f"be read just now, so the target '{target_model}' "
                    "cannot be checked — emitting under the donor-window "
                    "budget; emit again once the list reads")
                live_budget_basis = ("donor context_window (the curated "
                                     "model list could not be read)")
            elif target_model not in allowed:
                warnings_out.append(
                    f"target model '{target_model}' is no longer on the "
                    "curated model list — emitting under the donor-window "
                    "budget; re-save the target before move-in")
                live_budget_basis = ("donor context_window (target off the "
                                     "curated list)")
            else:
                # Fix round 1 (Codex finding 2): start from the model and
                # window the arrival is on before its swap — the donor's.
                cur_h, cur_w, cur_mt = (
                    _af_llm(root / "donor" / donor)
                    if donor and donor in donors else (None, None, None))
                pw = model_swap.planned_window(
                    _live(), target_model, override=saved_window,
                    current_handle=cur_h, current_window=cur_w,
                    current_max_tokens=cur_mt)
                target_window = pw["window"]
                window_source = "saved" if saved_window else "derived"
                live_budget_tokens, live_budget_basis, _warn = _live_budget(
                    target_model, pw, saved_window)
                if _warn:
                    warnings_out.append(_warn)
                _note = _saved_window_note(target_model, saved_window, pw)
                if _note:
                    warnings_out.append(_note)
        return {
            "being": being,
            "ready": not problems,
            "problems": problems,
            "warnings": warnings_out,
            "donor_nonsystem_messages": donor_nonsystem,
            "donor_file": donor,
            "donor_sha256": (sha256_file(str(root / "donor" / donor))
                             if donor and donor in donors else None),
            "donor_turns": req.donor_turns,
            "intermediate": st["intermediate"],
            "window_override": window,
            "remainder_override": req.remainder,
            "blocks": {k: v["state"] for k, v in st["blocks"].items()},
            "target_model": target_model,
            "target_window": target_window,
            "window_source": window_source,
            "live_budget_tokens": live_budget_tokens,
            "live_budget_basis": live_budget_basis,
            "live_turn_char_cap": _live_turn_char_cap(live_budget_tokens),
            "out_file": f"{being}-warmstart.af",
            "backend_sha256": sha256_file(str(BACKEND)),
            "confirm_phrase_required": f"EMIT {being}",
            "note": ("apply re-injects the CURRENT block drafts into the "
                     "intermediate, then runs the proven backend as-is"),
        }

    @router.post("/stations/{being}/emit/plan")
    def emit_plan(being: str, req: EmitPlanReq) -> JSONResponse:
        root = _station_or_404(being)
        plan = _emit_plan_state(root, being, req)
        # Report history is capped and sorted by kind before timestamp. Resume
        # must still see the latest emit facts even when history omits that row.
        plan["latest_emit"] = None
        latest = sorted((root / "reports").glob("emit-*.json"), reverse=True)
        if latest:
            try:
                data = json.loads(latest[0].read_text(encoding="utf-8"))
                plan["latest_emit"] = {key: data[key] for key in
                                       ("target_model", "live_budget_tokens")}
            except (OSError, ValueError, KeyError, TypeError):
                pass  # unreadable/missing facts require conservative rebuilding
        # O1-01: is the warm-start in out/ still what the station's history
        # and block drafts would build? The one card derives its emit /
        # trust-check / rehearse rows from this at the moment it runs, so an
        # Advanced parse or block save needs no page memory to be noticed.
        _af = root / "out" / plan["out_file"]
        plan["warmstart_stale"] = (
            _warmstart_stale(root, _af) is not None if _af.is_file() else False)
        return JSONResponse(plan)

    @router.post("/stations/{being}/emit/apply")
    def emit_apply(being: str, req: EmitApplyReq) -> JSONResponse:
        root = _station_or_404(being)
        plan = _emit_plan_state(root, being, req)
        if req.confirm_phrase != plan["confirm_phrase_required"]:
            raise HTTPException(403, "typed confirmation phrase does not "
                                     f"match '{plan['confirm_phrase_required']}'")
        if not plan["ready"]:
            raise HTTPException(409, f"not ready to emit: {plan['problems']}")

        with _station_step(being, "emit"):
            inter_path = root / "intermediate" / "intermediate.json"
            doc = json.loads(inter_path.read_text(encoding="utf-8"))
            # Re-inject CURRENT drafts + overrides, validate, atomic-write.
            for label in BLOCK_LABELS:
                p = root / "blocks" / f"{label}.md"
                doc["memory_blocks"][label] = (
                    p.read_text(encoding="utf-8") if p.is_file() else "")
            # O1-01: the drafts just injected, as one hash (read under the
            # step guard — a block save cannot land in between).
            blocks_sha = _blocks_sha256(root)
            if plan["window_override"] is not None:
                doc["window_policy"]["recent_in_context"] = \
                    plan["window_override"]
            if plan["remainder_override"]:
                doc["window_policy"]["remainder"] = plan["remainder_override"]
            errs = validate_intermediate(doc)
            if errs:
                raise HTTPException(422, f"intermediate invalid after block "
                                         f"injection: {len(errs)} violation(s)")
            _atomic_write(inter_path,
                          json.dumps(doc, ensure_ascii=False, indent=2) + "\n")

            out_af = root / "out" / plan["out_file"]
            pkg = root / "out" / "history_package.md"
            # BUG-51: the PROVEN engine writes its outputs directly (plain
            # open-'w'); a crash / timeout-kill mid-write must never leave a
            # truncated .af under the final name (station status would read
            # it warmstart_present=True). The router points the engine at
            # temp names and promotes both artifacts only on rc==0 —
            # backend_af.py stays byte-identical. ('.emitting' does not match
            # the status *.af glob, so a partial is invisible to status.)
            tmp_af = out_af.with_name(out_af.name + ".emitting")
            tmp_pkg = pkg.with_name(pkg.name + ".emitting")
            argv = [sys.executable, str(BACKEND), str(inter_path),
                    "--donor", str(root / "donor" / plan["donor_file"]),
                    "-o", str(tmp_af),
                    "--donor-turns", plan["donor_turns"],
                    "--history-package", str(tmp_pkg)]
            if plan["live_budget_tokens"]:
                # API target: size the live tail for the window the being
                # will live on (see the plan-side derivation above).
                argv += ["--max-live-window-tokens",
                         str(plan["live_budget_tokens"])]
                # ...and let a single long turn ride live in proportion to
                # that window (the engine's own default is left alone and
                # still stands when no budget is passed).
                argv += ["--max-live-turn-chars",
                         str(plan["live_turn_char_cap"])]
            # MOVE-IN-PATH-06: the backend writes a history package only for a
            # non-empty archival tier (backend_af.py), and nothing clears out/.
            # After an archival emit, a default-tier re-emit left the EARLIER
            # package in place and the report hashed it as this emit's — the
            # Steward would stage a package built from a different window/tier.
            # Report only what THIS run promoted; never unlink the existing
            # file (that would discard a good archival package on re-emit).
            pkg_written = False
            try:
                rc, out = _run(argv)
                if rc != 0:
                    raise HTTPException(422, f"backend refused: {out[:800]}")
                if not tmp_af.is_file():
                    raise HTTPException(422, "backend reported success but "
                                             "wrote no warm-start")
                tmp_af.replace(out_af)
                if tmp_pkg.is_file():
                    tmp_pkg.replace(pkg)
                    pkg_written = True
            finally:
                tmp_af.unlink(missing_ok=True)
                tmp_pkg.unlink(missing_ok=True)

            result = {
                "ok": True,
                "being": being,
                "emitted_at": _now(),
                "out_file": plan["out_file"],
                "out_sha256": sha256_file(str(out_af)),
                "history_package": (
                    {"name": pkg.name, "sha256": sha256_file(str(pkg))}
                    if pkg_written else None),
                "intermediate_sha256": sha256_file(str(inter_path)),
                "blocks_sha256": blocks_sha,
                "donor_file": plan["donor_file"],
                "donor_sha256": plan["donor_sha256"],
                "target_model": plan["target_model"],
                "target_window": plan["target_window"],
                "window_source": plan["window_source"],
                "live_budget_tokens": plan["live_budget_tokens"],
                "live_budget_basis": plan["live_budget_basis"],
                "live_turn_char_cap": plan["live_turn_char_cap"],
                "backend_sha256": plan["backend_sha256"],
                "backend_report": out,        # counts/hashes-only by design
            }
            report = root / "reports" / f"emit-{_stamp()}.json"
            _atomic_write(report,
                          json.dumps(result, ensure_ascii=False, indent=2)
                          + "\n")
            result["report_file"] = report.name
            # Read-back: fresh inventory of out/.
            result["read_back"] = station_mod.build_status(being)["folders"]["out"]
            return JSONResponse(result)

    # ---------- reports -------------------------------------------------------
    @router.get("/stations/{being}/reports")
    def reports_list(being: str) -> JSONResponse:
        root = _station_or_404(being)
        paths = sorted((root / "reports").glob("*.json"), reverse=True)
        # The page is the newest 20, but a move-in report must not fall off
        # it: resume treats "no movein- row" as "the report was not saved".
        chosen = list(paths[:20])
        have = {p.name for p in chosen}
        for p in paths:
            if p.name.startswith("movein-"):
                if p.name not in have:
                    chosen.append(p)
                break
        rows = []
        for p in chosen:
            try:
                rows.append({"name": p.name,
                             "data": json.loads(p.read_text(encoding="utf-8"))})
            except Exception:
                rows.append({"name": p.name, "data": None})
        return JSONResponse({"reports": rows})

    # ---------- box-side stage — LIVE when a client is injected --------------
    # donor-provision / trust-check / rehearse / move-in are implemented here;
    # they reach the runtime only through the injected client. With no client
    # (offline half / clientless smoke) every one degrades to the honest 501
    # stub. move-in is the heaviest-gated — its own careful, human-led step
    # (typed 'MOVE IN <being>'), but still client-gated, not a permanent stub.
    def _live():
        return get_client() if get_client else None

    # ----- donor-provision: gated plan → typed 'DONOR <being>' → apply -------
    @router.post("/stations/{being}/donor/provision/plan")
    def donor_provision_plan(being: str) -> JSONResponse:
        if _live() is None:
            return _not_wired("donor-provision", DONOR_CONTRACT)
        _station_or_404(being)
        st = station_mod.build_status(being)
        existing = [f["name"] for f in st["folders"]["donor"]
                    if f["name"].endswith(".af")]
        return JSONResponse({
            "being": being, "step": "donor-provision",
            "confirm_phrase_required": f"DONOR {being}",
            "donor_already_present": existing,
            "will": "provision hearth-probe-donor-<being> with the canonical "
                    "4-block scaffold (STANDARD_BEING_BLOCKS), export its .af to "
                    "donor/, then tear the probe down (pure donor)",
            "note": "counts/hashes only; the probe is disposable, torn to 0/0"})

    @router.post("/stations/{being}/donor/provision")
    def donor_provision(being: str,
                        req: DonorApplyReq | None = None) -> JSONResponse:
        client = _live()
        if client is None:
            return _not_wired("donor-provision", DONOR_CONTRACT)
        root = _station_or_404(being)
        if not req or req.confirm_phrase != f"DONOR {being}":
            raise HTTPException(403, "typed confirmation phrase does not match "
                                     f"'DONOR {being}'")
        _ensure_scripts_path()
        import provisioner  # scripts/ — proven provisioner path

        name = f"hearth-probe-donor-{being}"
        cfg = {
            "name": name, "category": "api-behavior",
            "purpose": f"transporter disposable donor for {being} "
                       "(4-block scaffold)",
            "tools": [],
            "memory_blocks": [dict(b) for b in provisioner.STANDARD_BEING_BLOCKS],
            # MOVE-IN-PATH-01: the donor's agent-level system prompt travels
            # into the warm-start and becomes the ARRIVING BEING's own system
            # head — so it must be the being's line (the same one
            # provisioner.provision_being writes), not the probe's "I am a
            # Hearth test probe.". The being's name, never the donor's.
            "system": f"You are {being}, a being in the Hearth.",
        }
        _refuse_if_card_busy(being, provisioner._chosen_model(cfg))
        with _station_step(being, "donor"):
            res = provisioner.provision_probe(client, cfg)
            if res.status != "ok":
                # MOVE-IN-PATH-11: the donor is the first card step that needs
                # a live local model (default chat + embedding handles must be
                # served by Ollama). provisioner sets ProvisionResult.error on
                # every refusal and manage_router returns it to its callers;
                # collapsing it here left the Steward a reasonless stop four
                # steps into move-in day. Same contract — but that error is
                # raw exception text, so it crosses as the FIRST LINE only,
                # ids and secret-shaped values redacted, with the full text
                # server-log-only under a ref token (ERR-A).
                _why = _reason_with_ref(getattr(res, "error", None),
                                        what="donor provision refused",
                                        being=being)
                raise HTTPException(422, f"donor provision refused "
                                         f"(status {res.status}): {_why}")
            ags = _agents_named(client, name)
            if not ags:
                # tidy up before failing — never leave a stray agent
                _run_script([str(SCRIPTS_DIR / "probe_lifecycle.py"),
                             "delete", "--name", name])
                raise HTTPException(422, "donor not found after provision")
            aid = ags[0].id
            donor_name = f"{being}-donor.af"
            dest = root / "donor" / donor_name
            torn_down = False
            donor_kept = None
            try:
                af_str = client.agents.export_file(agent_id=aid)
                # D6: a donor an earlier emit was built from is never
                # silently replaced. Same bytes: left alone. Different bytes:
                # the old file is first kept beside the new one under a name
                # that carries its own hash (what an emit report's
                # donor_sha256 points at) and does NOT end in .af, so no
                # donor listing takes it for the station's donor.
                donor_kept = _keep_replaced_donor(dest, af_str)
                if donor_kept is not False:
                    _atomic_write(dest, af_str)
                donor_sha = sha256_file(str(dest))
            finally:
                # Pure donor: the probe's only job was to yield the .af. Tear it
                # down to 0/0 whether or not the export/write succeeded.
                rc, _out = _run_script(
                    [str(SCRIPTS_DIR / "probe_lifecycle.py"),
                     "delete", "--name", name])
                torn_down = (rc == 0)
            result = {
                # T5 (review): ok mirrors the teardown — a leftover live donor
                # probe blocks the NEXT donor provision with an opaque 422, so
                # a failed teardown must never read as an unqualified success.
                "ok": bool(torn_down), "being": being, "step": "donor-provision",
                "donor_file": donor_name, "donor_sha256": donor_sha,
                "torn_down": torn_down,
                # D6: the file name the earlier donor was kept under, when
                # this run replaced one (None: there was none, or it was
                # byte-identical and left alone).
                "previous_donor_kept_as": donor_kept or None,
                "blocks_scaffold": res.blocks_created,
                "read_back": station_mod.build_status(being)["folders"]["donor"],
            }
            if not torn_down:
                result["warning"] = (
                    "the donor probe's teardown FAILED — a live "
                    "hearth-probe-donor agent/manifest may remain and will "
                    "refuse the next donor provision; run "
                    "probe_lifecycle.py delete before retrying")
            report = root / "reports" / f"donor-{_stamp()}.json"
            _atomic_write(report, json.dumps(result, ensure_ascii=False,
                                             indent=2) + "\n")
            result["report_file"] = report.name
            return JSONResponse(result)

    # ----- trust-check: non-destructive structural soundness (no gate) -------
    @router.post("/stations/{being}/trust-check")
    def trust_check(being: str) -> JSONResponse:
        client = _live()
        if client is None:
            return _not_wired("trust-check", TRUST_CONTRACT)
        root = _station_or_404(being)
        af = root / "out" / f"{being}-warmstart.af"
        if not af.is_file():
            raise HTTPException(404, "no out/<being>-warmstart.af — emit first")
        _ensure_scripts_path()
        import check_af_import as cai  # scripts/ — reusable verify helpers
        from letta_writes import import_read_timeout, one_shot_client
        # O1-08: the smoke turn runs on the model the warm-start carries
        # (the donor's); a file that does not name it is taken to be on the
        # local default, which is what the donor step makes.
        import provisioner
        _refuse_if_card_busy(
            being, _af_llm(af)[0] or provisioner.DEFAULT_CHAT_MODEL)

        # UI-37: one trust-check at a time per being — a double-click must not
        # run two concurrent live imports + smoke turns.
        with _station_step(being, "trust"):
            # Wave T: record WHICH warm-start this verdict is about — the
            # resume story's staleness truth (a pass on a since-re-emitted
            # file must not read as current). The cross-step guard means the
            # file cannot be re-emitted mid-check.
            af_sha = sha256_file(str(af))
            aid = None
            caught = None
            try:
                try:
                    try:
                        with open(af, "rb") as f:
                            imported = one_shot_client(client).agents.import_file(
                                file=f, append_copy_suffix=True,
                                timeout=import_read_timeout())
                    except Exception as exc:
                        _import_outcome_unknown(client, af, "trust-check", being, exc)
                        raise
                    aid = cai.extract_imported_id(imported)
                    if not aid:
                        _import_returned_no_id(client, af, "trust-check", being,
                                               "could not resolve imported agent id")
                    blocks = cai.list_memory_blocks(client, aid)
                    tools = cai.list_attached_tools(client, aid)
                    msg_total, _ = cai.message_type_breakdown(client, aid)
                    # 2026-10-09: the smoke turn with ONE more attempt for a
                    # normal reply that merely lacks the marker (cai.wake_turn);
                    # the count is reported as it happened.
                    smoke_ok, _reason, smoke_attempts = cai.wake_turn(client, aid)
                except BaseException as exc:
                    caught = exc
                    raise
            finally:
                deleted = False
                residue: list[str] = []
                if aid:
                    try:
                        residue = _delete_throwaway(client, aid)
                        deleted = cai.verify_deletion(client, aid)
                    except Exception:
                        deleted = False
                        if "throwaway-delete" not in residue:
                            residue.append("throwaway-delete")
                if caught is not None and aid and (residue or not deleted):
                    if not deleted and "throwaway-delete" not in residue:
                        residue.append("throwaway-delete")
                    logger.warning(
                        "trust-check cleanup incomplete for %s: %s",
                        being, ",".join(residue))
                    if isinstance(caught, HTTPException) and isinstance(
                            getattr(caught, "detail", None), str):
                        caught.detail = (
                            f"{caught.detail} (cleanup incomplete: "
                            f"{','.join(residue)})")
            result = {
                "ok": True, "being": being, "step": "trust-check",
                "verdict": "pass" if (smoke_ok and deleted) else "fail",
                "smoke_ok": smoke_ok, "smoke_attempts": smoke_attempts,
                "deleted": deleted,
                "cleanup_incomplete": residue,
                "cleanup_note": _throwaway_cleanup_note(residue),
                "structural": {"blocks": len(blocks), "tools": len(tools),
                               "messages": msg_total},
                "warmstart_sha256": af_sha,
                "note": "no cloud model-swap here BY DESIGN — the warm-start "
                        "carries a valid local handle, so rehearsal stays "
                        "free and the history never leaves the box before "
                        "arrival; the station's target model (if set) is "
                        "applied at move-in"}
            # Wave T: a durable report, like the other four steps write — a
            # closed tab no longer forgets a finished trust-check (resume
            # re-derives it from GET /reports).
            report = root / "reports" / f"trust-{_stamp()}.json"
            _atomic_write(report, json.dumps(result, ensure_ascii=False,
                                             indent=2) + "\n")
            result["report_file"] = report.name
            return JSONResponse(result)

    # ----- rehearse: full verify table on a disposable probe (no gate) -------
    @router.post("/stations/{being}/rehearse")
    def rehearse(being: str) -> JSONResponse:
        client = _live()
        if client is None:
            return _not_wired("rehearse", REHEARSE_CONTRACT)
        root = _station_or_404(being)
        af = root / "out" / f"{being}-warmstart.af"
        if not af.is_file():
            raise HTTPException(404, "no out/<being>-warmstart.af — emit first")
        inter_path = root / "intermediate" / "intermediate.json"
        if not inter_path.is_file():
            raise HTTPException(404, "no intermediate — parse first")
        _ensure_scripts_path()
        import check_af_import as cai
        # O1-08: the wake turn runs on the model the warm-start carries
        # (the donor's); a file that does not name it is taken to be on the
        # local default, which is what the donor step makes.
        import provisioner
        _refuse_if_card_busy(
            being, _af_llm(af)[0] or provisioner.DEFAULT_CHAT_MODEL)

        # UI-37: one rehearsal at a time per being (same shape as trust-check).
        with _station_step(being, "rehearse"):
            aid = None
            caught = None
            try:
                try:
                    aid = _import_af(client, af, f"hearth-probe-movein-{being}",
                                     being=being)
                    table = _verify_import(client, aid, af)
                    # 2026-10-09: a normal reply that merely lacks the marker gets
                    # ONE more attempt (cai.wake_turn) — the wake turn proves the
                    # import can take a turn and answer, not that the donor model
                    # obeys. A stream error, no reply at all, a run that did not
                    # end normally and two marker-less replies still fail.
                    smoke_ok, smoke_reason, smoke_attempts = cai.wake_turn(
                        client, aid)
                except BaseException as exc:
                    caught = exc
                    raise
            finally:
                # Agent absence and zero residue are separate facts. A block
                # list or delete that failed is not "torn down to nothing".
                residue: list[str] = []
                agent_absent = False
                if aid:
                    try:
                        residue = _delete_throwaway(client, aid)
                        agent_absent = bool(cai.verify_deletion(client, aid))
                    except Exception:
                        agent_absent = False
                        if "throwaway-delete" not in residue:
                            residue.append("throwaway-delete")
                if caught is not None and residue:
                    logger.warning(
                        "rehearse cleanup incomplete for %s: %s",
                        being, ",".join(residue))
                    if isinstance(caught, HTTPException) and isinstance(
                            getattr(caught, "detail", None), str):
                        caught.detail = (
                            f"{caught.detail} (cleanup incomplete: "
                            f"{','.join(residue)})")
                zero_residue = agent_absent and not residue
            table["checks"]["wake_turn"] = "pass" if smoke_ok else "fail"
            all_pass = table["all_pass"] and smoke_ok
            # The STORED table tells one story: fold the wake turn into
            # all_pass before it is written (a failed report used to read
            # all_pass:true beside wake_turn:fail beside verdict:fail).
            table["all_pass"] = all_pass
            result = {
                "ok": True, "being": being, "step": "rehearse",
                "verify": table, "torn_down_0_0": zero_residue,
                "agent_absent": agent_absent,
                "warmstart_sha256": sha256_file(str(af)),
                # Leftover throwaway blocks stay a fact (torn_down_0_0) and a
                # warning. They do not fail the rehearsal, and so they do not
                # close the move-in gate — that barrier is for the checks.
                "verdict": "pass" if (all_pass and agent_absent) else "fail"}
            # How many wake-turn attempts were made (1, or 2 after a normal
            # reply without the marker) — in the answer and the report.
            result["wake_turn_attempts"] = smoke_attempts
            if not smoke_ok:
                # Say WHY, safely (a Steward must be able to tell a transient
                # flake from a real defect). check_af_import's authored reasons
                # are content-free and pass through; a stream error keeps only
                # the exception TYPE — the tail can carry hosts or the
                # throwaway's agent id. The server log gets ONE bounded line
                # under a reference token (OCT-04): the full reason — whose
                # exception text can quote the imported blocks or conversation
                # — is logged only while HEARTH_RAW_ERROR_DIAGNOSTICS is on,
                # and even then with the throwaway's id stripped.
                ref = secrets.token_hex(4)
                m = re.match(r"(stream error: [A-Za-z_][A-Za-z0-9_]*)",
                             smoke_reason or "")
                result["wake_turn_reason"] = (m.group(1) if m
                                              else (smoke_reason or "unknown"))
                result["wake_turn_ref"] = ref
                logged = (smoke_reason or "").replace(aid, "<probe>") \
                    if aid else (smoke_reason or "")
                _log_withheld(ref, stage="rehearse_wake_turn", being=being,
                              what="rehearse wake turn failed", raw=logged)
            report = root / "reports" / f"rehearse-{_stamp()}.json"
            _atomic_write(report, json.dumps(result, ensure_ascii=False,
                                             indent=2) + "\n")
            result["report_file"] = report.name
            return JSONResponse(result)

    # ----- move-in: the real first arrival (gated MOVE IN <being>) -----------
    @router.post("/stations/{being}/movein/plan")
    def movein_plan(being: str) -> JSONResponse:
        client = _live()
        if client is None:
            return _not_wired("move-in", MOVEIN_CONTRACT)
        root = _station_or_404(being)
        af = root / "out" / f"{being}-warmstart.af"
        _ensure_scripts_path()
        import being_config
        problems = []
        if not af.is_file():
            problems.append("no out/<being>-warmstart.af — emit first")
        else:
            _head = _warmstart_head_problem(af, being)
            if _head:
                problems.append(_head)
            # T2 (handoff contract D.4): the arrival must be the exact file a
            # rehearsal passed on — said here, before the gate, in the words
            # the apply refuses with (so the Advanced surface's apply button
            # stays disarmed instead of meeting the 409).
            try:
                _rehearsed = _passing_rehearsal(root, sha256_file(str(af)))
            except OSError:
                _rehearsed = None
            if _rehearsed is None:
                problems.append(REHEARSAL_STALE_REASON)
            # O1-01: and it must have been built from the history and the
            # identity blocks the station holds NOW.
            _stale = _warmstart_stale(root, af)
            if _stale:
                problems.append(_stale)
        # A fresher export added to the station and never parsed.
        _unparsed = _unparsed_exports_problem(root)
        if _unparsed:
            problems.append(_unparsed)
        if _agents_named(client, being):
            problems.append(f"a live agent named '{being}' already exists — "
                            "re-move-in is a separate flow (first arrival "
                            "only); if a prior move-in attempt failed, its "
                            "rollback may not have completed — check the "
                            "server log for 'move-in rollback' lines before "
                            "deleting anything"
                            # O1-05: a crash or restart mid-crossing writes
                            # no such lines; an agent under the name with no
                            # manifest is what it leaves. Say where to look.
                            + ("" if (being_config.BEINGS_ROOT
                                      / f"{being}.yaml").exists() else
                               "; with no manifest for this name, an earlier "
                               "move-in may have been cut off by a crash or "
                               "a restart, which leaves no log lines — see "
                               "the runbook, 'A crossing that was cut off'"))
        if (being_config.BEINGS_ROOT / f"{being}.yaml").exists():
            problems.append(f"being manifest already exists for '{being}' — "
                            "if a prior move-in attempt failed, its rollback "
                            "may not have completed; check the server log for "
                            "'move-in rollback' lines before deleting anything")
        # GPT-NEW-001: refuse a pre-existing OR symlinked home directory, the
        # same refusal provisioner.provision_being makes (is_symlink() catches a
        # dangling symlink that slips past exists()). Move-in must never ADOPT a
        # home it did not create — adoption + the rollback rmtree below could
        # otherwise erase pre-existing content.
        home_dir = being_config.BEINGS_ROOT / being
        if home_dir.exists() or home_dir.is_symlink():
            problems.append(f"a home directory already exists for '{being}' — "
                            "move-in refuses to adopt a pre-existing or "
                            "symlinked home (SEC-003); if a prior move-in "
                            "attempt failed, its rollback may not have "
                            "completed; check the server log for 'move-in "
                            "rollback' lines before deleting anything")
        # Target-model wave: the plan tells the window truth BEFORE the gate.
        # Which window will the being actually hold? API target → the live
        # generous clamp (registry-read; None → honest unknown); local target
        # or none → the §6 32K local default the donor carries. Then the
        # rough fit readout on the emitted warm-start. Warnings, never new
        # refusals (plan-shows-truth, apply-proceeds-on-confirm).
        warnings_out: list[str] = []
        target_model, saved_window = _read_target(root)
        import model_swap
        window_after: int | None = model_swap.LOCAL_DEFAULT_WINDOW
        window_source = None
        pw = None
        list_unreadable = False
        if target_model:
            allowed = model_swap.allowed_model_values()
            if not allowed:
                # Fix round 6 (Grok post-landing, finding 2): an EMPTY set is
                # allowed_model_values()'s "the list could not be read"
                # (unreadable or mid-replace), never "not on the list". A
                # move-in right now would swap nothing and say so (verdict
                # model-apply-failed, the target kept on record) — the plan
                # says exactly that, and nothing that diagnoses a changed
                # target (no "re-save", no re-emit advice).
                list_unreadable = True
                warnings_out.append(
                    f"the curated model list (model_options.json) could not "
                    f"be read just now, so the target '{target_model}' "
                    "cannot be checked — a move-in now would not swap to it "
                    "(the being would arrive on the model it was imported "
                    "on, and the verdict would read model-apply-failed); "
                    "plan again once the list reads")
                target_model = None
            elif target_model not in allowed:
                warnings_out.append(
                    f"target model '{target_model}' is no longer on the "
                    "curated model list — move-in would arrive on the local "
                    "default; re-save the target first")
                target_model = None
            else:
                # M1/T3/T10 (2026-10-08): the SAME plan-time helper the emit
                # sized the live tail with. API: the apply's own clamp_window
                # call WITH the apply's reply-allowance floor (T10 — the plan
                # used to pass none and could show a smaller window than the
                # apply writes); llama.cpp: the served window minus reply
                # headroom; local: the §6 32K default. Registry-read; None ->
                # honest unknown. Never raises. M3: the station's saved window
                # (if any) is the override, exactly as the apply will pass it.
                # Fix round 1 (Codex finding 2): from the model and window the
                # arrival starts on (the warm-start's — the donor's, verbatim),
                # so the emit and this plan predict one window.
                cur_h, cur_w, cur_mt = (_af_llm(af) if af.is_file()
                                        else (None, None, None))
                pw = model_swap.planned_window(
                    client, target_model, override=saved_window,
                    current_handle=cur_h, current_window=cur_w,
                    current_max_tokens=cur_mt)
                window_after = pw["window"]
                window_source = "saved" if saved_window else "derived"
                _note = _saved_window_note(target_model, saved_window, pw)
                if _note:
                    warnings_out.append(_note)
                # M3: an API window whose reply allowance would not fit under
                # the model's maximum is named before the gate — a warning,
                # never a refusal (the Steward may know the provider better).
                _overrun = model_swap.window_overrun_warning(
                    target_model, window_after, pw["max_tokens"],
                    pw["model_max"])
                if _overrun:
                    warnings_out.append(_overrun)
        fit = _live_tail_fit(af, window_after) if af.is_file() else None
        # O1-03: long turns left out of the live stretch are said before the
        # gate — the pause must never read as "the whole history rides live".
        if fit and fit.get("long_turns_left_out"):
            # The cap this warm-start was built under, from its own emit
            # record (one written before the cap was recorded used 8,000).
            _cap = LIVE_TURN_CHAR_CAP
            try:
                _emits = sorted((root / "reports").glob("emit-*.json"))
                _rec = json.loads(_emits[-1].read_text(encoding="utf-8"))
                if isinstance(_rec.get("live_turn_char_cap"), int):
                    _cap = _rec["live_turn_char_cap"]
            except Exception:
                pass  # plan endpoints stay read-only-safe
            warnings_out.append(
                _left_out_warning(fit["long_turns_left_out"], _cap))
        # (An unreadable list is a blip, not a changed target: no advice to
        # choose another target or to re-emit — fix round 6.)
        if fit and fit.get("fits") is False and not list_unreadable:
            warnings_out.append(
                "the emitted live history would NOT comfortably fit the "
                "arrival window — choose a target with a bigger window (an "
                "API model or a llama.cpp body; then re-emit so the live "
                "tail is sized for it), or expect the oldest imported turns "
                "to leave live memory on the first turns (they stay in the "
                "durable record)")
        # Staleness cross-check: the warm-start remembers which target — and,
        # since 2026-10-08, which live-tail budget — it was emitted under
        # (durable emit report); a mismatch means re-emit. The budget a fresh
        # emit would use comes from the same _live_budget rule, so a
        # warm-start emitted while the registry was unreadable, or before the
        # target's window changed, is named here before the gate.
        try:
            reports = sorted((root / "reports").glob("emit-*.json"))
            if reports and not list_unreadable:
                last_emit = json.loads(reports[-1].read_text(encoding="utf-8"))
                emitted_under = last_emit.get("target_model")
                if af.is_file() and emitted_under != target_model:
                    warnings_out.append(
                        f"the warm-start was emitted under target "
                        f"'{emitted_under or 'local default'}' but the "
                        f"station target is now "
                        f"'{target_model or 'local default'}' — re-emit so "
                        "the live history is sized for the right window")
                elif (af.is_file() and pw is not None and window_after
                        and last_emit.get("live_budget_tokens")
                        != _live_budget(target_model, pw, saved_window)[0]):
                    had = last_emit.get("live_budget_tokens")
                    warnings_out.append(
                        "the warm-start's live history was sized for "
                        + (f"a {had:,}-token budget" if isinstance(had, int)
                           else "the donor's 32K window")
                        + f", but {target_model} will hold {window_after:,} "
                        "tokens at arrival — re-emit so the live history is "
                        "sized for that window")
        except Exception:
            pass  # plan endpoints stay read-only-safe
        return JSONResponse({
            **({"summarizer": _read_summarizer(root)} if _read_summarizer(root) else {}),
            "being": being, "step": "move-in",
            "confirm_phrase_required": f"MOVE IN {being}",
            "ready": not problems, "problems": problems,
            "warnings": warnings_out,
            "target_model": target_model,
            "window_source": window_source,
            "fit": fit,
            "preservation": "this being's first arrival — no live copy of "
                            "this being to bracket; anyone already home is "
                            "left as they are. The station inputs "
                            "(source/intermediate/donor/warm-start) are the "
                            "retained provenance",
            "will": "import the warm-start → rename to the canonical name → "
                    "register as a being → verify table → apply the target "
                    "model (if set) → initial restore point",
        })

    @router.post("/stations/{being}/movein/apply")
    def movein_apply(being: str,
                     req: MoveInApplyReq | None = None) -> JSONResponse:
        client = _live()
        if client is None:
            return _not_wired("move-in", MOVEIN_CONTRACT)
        root = _station_or_404(being)
        if not req or req.confirm_phrase != f"MOVE IN {being}":
            raise HTTPException(403, "typed confirmation phrase does not match "
                                     f"'MOVE IN {being}'")
        # 1. pre-flight — first-arrival only.
        af = root / "out" / f"{being}-warmstart.af"
        if not af.is_file():
            raise HTTPException(404, "no out/<being>-warmstart.af — emit first")
        inter_path = root / "intermediate" / "intermediate.json"
        if not inter_path.is_file():
            raise HTTPException(404, "no intermediate — parse first")
        _ensure_scripts_path()
        import being_config
        from letta_writes import import_read_timeout, one_shot_client
        if _agents_named(client, being):
            raise HTTPException(409, f"'{being}' already present; re-move-in is "
                                     "a separate flow")
        if (being_config.BEINGS_ROOT / f"{being}.yaml").exists():
            raise HTTPException(409, f"being manifest already exists for "
                                     f"'{being}'")
        # GPT-NEW-001: refuse a pre-existing or symlinked home (mirrors
        # provisioner). The load-bearing guarantee is the atomic create-or-fail
        # under the step guard below; this preflight is the early, legible 409.
        if (being_config.BEINGS_ROOT / being).exists() or \
                (being_config.BEINGS_ROOT / being).is_symlink():
            raise HTTPException(409, f"a home directory already exists for "
                                     f"'{being}' — move-in refuses to adopt a "
                                     f"pre-existing or symlinked home (SEC-003)")
        # T2 (CLAUDE_CODE_HANDOFF.md D.4): refuse unless a rehearsal PASSED for
        # the warm-start about to cross — the CURRENT file's sha256. The
        # one-card flow always rehearses before its pause, so a normal crossing
        # is unchanged; this closes the Advanced surface, where MOVE IN could
        # be typed against a never-rehearsed or since-re-emitted file. Checked
        # here before any lock is taken (cheap, legible, nothing touched), and
        # the hash is re-checked under the step guard (step 0) — an emit that
        # finishes between here and the guard must not slip an unrehearsed
        # file through.
        try:
            af_sha = sha256_file(str(af))
        except OSError:
            af_sha = None
        if af_sha is None or _passing_rehearsal(root, af_sha) is None:
            raise HTTPException(409, REHEARSAL_STALE_REASON)
        # O1-01: refuse a warm-start built from an earlier history or earlier
        # identity blocks than the station holds now (a parse or a block save
        # since the emit). Checked again under the step guard below, where no
        # parse, block save or emit can run.
        _stale = _warmstart_stale(root, af)
        if _stale:
            raise HTTPException(409, _stale)
        # The plan's check for an export added since the parse — the apply
        # makes it itself, so a pause left on screen cannot cross past it.
        _unparsed = _unparsed_exports_problem(root)
        if _unparsed:
            raise HTTPException(409, _unparsed)
        # K-S8: the same system-line check the plan makes — the line must be
        # readable, not a probe's, and must name THIS being. Early and
        # legible here; made again under the step guard below.
        _head = _warmstart_head_problem(af, being)
        if _head:
            raise HTTPException(409, _head)

        # R2-001: hold the per-being LIFECYCLE lock across the WHOLE arrival —
        # preflight uniqueness (the step-0 recheck below) through creation and
        # rollback — so a concurrent provisioner / teardown of THIS being can never
        # interleave and destroy this call's work. Off the event loop (this route
        # is sync -> threadpool), so the wait never blocks the server; a genuine
        # refusal is an honest 409. Acquired BEFORE the step guard; if the step
        # guard then raises, the lock is released in the except below.
        try:
            _life_lock = being_config.lifecycle_lock(being, being_config.BEINGS_ROOT)
            _life_lock.__enter__()
        except being_config.LockUnavailable:
            raise HTTPException(409, "another creator or destroyer is working on "
                                     f"'{being}' — try again")
        try:
            step_guard = _station_step(being, "movein")
            step_guard.__enter__()   # same-step / cross-step 409s raise here
        except BaseException:
            _life_lock.__exit__(None, None, None)
            raise
        # Blocks in view, next steps item 1 (2026-09-30): hold the being's TURN
        # LEASE across the whole arrival too — before registration (step 4, where
        # the being becomes visible to the Lounge) through the restore point
        # (step 7) and any rollback. Every turn surface and WBC apply takes this
        # lease (non-blocking), so a message sent while move-in finishes meets an
        # honest 409 naming "move-in" instead of racing equip / model apply / view
        # refresh / the restore point. Acquired AFTER the lifecycle lock and step
        # guard, released before them (finally). The equip step's
        # apply_capabilities.py takes this same lease, so the held descriptor is
        # passed down to it (turn_lease.inherited_turn_lease — verified, not
        # skipped). Anything else run under this lease that ever takes the lease
        # itself must be handed it the same way, or it will refuse (review
        # 2026-09-30): export_af_snapshot.py, snapshot_create.py, model_swap,
        # tool_manager and the provisioner's renderers do not take it today.
        rolled_back = False
        try:
            from turn_lease import LeaseBusy, _lease_path, turn_lease
            lease_file = _lease_path(being)
            lease_file_existed = lease_file.exists()
            _lease_cm = turn_lease(being, "move-in", blocking=False)
            _lease = _lease_cm.__enter__()
        except BaseException as e:
            step_guard.__exit__(None, None, None)
            _life_lock.__exit__(None, None, None)
            # D1: by class NAME, over the whole class line — the import itself
            # may be what failed, and LeaseUnresolved is a LeaseBusy subclass
            # (matching only the exact name let it, and an unreadable turn
            # store, out as a bare 500).
            _kinds = {c.__name__ for c in type(e).__mro__}
            if "LeaseUnresolved" in _kinds:
                raise HTTPException(409, MOVEIN_UNRESOLVED_REASON.format(being=being))
            if "LeaseBusy" in _kinds:
                raise HTTPException(409, f"'{being}' is busy — its turn lease is "
                                         "held by another surface; try again")
            if "TurnStoreUnreadable" in _kinds:
                # The same status the Lounge's memory save answers with
                # (server.py). One bounded log line under the reference.
                _ref = secrets.token_hex(4)
                _log_withheld(_ref, stage="movein", being=being,
                              what="turn record unreadable at move-in",
                              raw=type(e).__name__)
                raise HTTPException(
                    500, MOVEIN_STORE_UNREADABLE_REASON.format(being=being)
                    + f" [ref {_ref}]")
            raise
        aid = None
        created_home = False   # set True ONLY when THIS call creates the home
        created_manifest = False  # R2-001: True ONLY when THIS call writes the manifest
        equip_tool_ids: list = []  # T2: per-being tool rows THIS call rendered
        attempt = None  # ties this registration to the report written below
        home_dir = being_config.BEINGS_ROOT / being
        try:
            # 0. Re-check under the step guard (GPT-NEW-001): a home could have
            #    raced in between the preflight above and here. Cheap early abort
            #    BEFORE a throwaway agent is imported; the atomic create-or-fail
            #    at step 4 remains the load-bearing guarantee for the narrower
            #    window between here and registration.
            if home_dir.exists() or home_dir.is_symlink():
                raise HTTPException(409, f"a home directory already exists for "
                                         f"'{being}' — move-in refuses to adopt "
                                         f"a pre-existing or symlinked home "
                                         f"(SEC-003)")
            # T2: the warm-start under the guard must still be the rehearsed
            # file (no emit can start now — the cross-step registry holds it).
            try:
                _same_file = sha256_file(str(af)) == af_sha
            except OSError:
                _same_file = False
            if not _same_file:
                raise HTTPException(409, REHEARSAL_CHANGED_REASON)
            _stale = _warmstart_stale(root, af)
            if _stale:
                raise HTTPException(409, _stale)
            _unparsed = _unparsed_exports_problem(root)
            if _unparsed:
                raise HTTPException(409, _unparsed)
            # K-S8: and its system line still names this being (the file
            # cannot change under the guard; this is the read that counts).
            _head = _warmstart_head_problem(af, being)
            if _head:
                raise HTTPException(409, _head)
            # 2. preservation: first arrival — nothing live to bracket; the
            #    station inputs are the provenance (recorded in the report).
            # 3. import → rename donor-derived copy to the canonical name.
            try:
                with open(af, "rb") as f:
                    resp = one_shot_client(client).agents.import_file(
                        file=f, append_copy_suffix=True,
                        timeout=import_read_timeout())
            except Exception as exc:
                # Fix round 2: a lost answer may have created the copy under
                # the .af's own name — sweep it (or say a copy may remain).
                _import_outcome_unknown(client, af, "move-in", being, exc)
                raise
            ids = getattr(resp, "agent_ids", None) or []
            if not ids:
                _import_returned_no_id(client, af, "move-in", being,
                                       "import_file returned no agent id")
            aid = ids[0]
            client.agents.update(agent_id=aid, name=being)
            live = client.agents.retrieve(agent_id=aid)
            named_ok = getattr(live, "name", None) == being
            if not named_ok:
                raise HTTPException(500, "rename to canonical being name failed")
            # 4. register as a being (manifest + scaffold). Atomic create-or-
            #    fail of the top-level home is the real ownership guarantee
            #    (GPT-NEW-001): a home that raced in after step 0 makes the
            #    mkdir(exist_ok=False) raise having created NOTHING, so the
            #    rollback below never removes a home this call did not make. The
            #    explicit exists()/is_symlink() check keeps the common case a
            #    clean 409 and refuses a (possibly dangling) symlink.
            if home_dir.exists() or home_dir.is_symlink():
                raise HTTPException(409, f"a home directory already exists for "
                                         f"'{being}' — move-in refuses to adopt "
                                         f"a pre-existing or symlinked home "
                                         f"(SEC-003)")
            try:
                home_dir.mkdir(parents=True, exist_ok=False)
            except FileExistsError:
                raise HTTPException(409, f"being home for '{being}' appeared "
                                         f"during move-in — refusing to adopt it")
            created_home = True
            # The station's model to live on, and (M3) the window to live at
            # on it — read once, under the step guard (no target edit can land
            # mid-move-in). A saved window is recorded in the arrival's
            # manifest per model at registration, so it is the being's own
            # setting from its first moment: step 6b applies it, and if 6b
            # stops after the swap, the settlement it leaves owed
            # (runtime.model_pending) lets a same-model WBC apply finish the
            # job — with this same saved window.
            _target, _tw = _read_target(root)
            # Fix round 3 (Grok 1): the curated-list gate the move-in PLAN
            # applies, applied here too. The grammar (HANDLE_RE, T1) also
            # reads handles that are on no list — planted by hand, or pruned
            # from model_options.json after they were saved — and for those
            # the plan says the arrival lands on the local default (target
            # null, a warning, still ready). The apply keeps that promise: no
            # swap, and no window recorded for the off-list handle; the being
            # stays on the model it was imported on. No new refusal — the
            # plan already told the Steward what would happen.
            # Fix round 6 (Grok post-landing, finding 2): an EMPTY list is
            # allowed_model_values()'s "could not be read" (unreadable or
            # mid-replace model_options.json), never "not on the list". Then
            # the target stays on record (requested, its saved window in the
            # manifest) but step 6b swaps nothing — swap-failed
            # (ModelListUnreadable), the arrival kept, the verdict
            # model-apply-failed — so a blip never passes as a silent change
            # of model. Still no new refusal of the crossing.
            import model_swap
            _allowed = model_swap.allowed_model_values()
            _list_unreadable = bool(_target) and not _allowed
            if _target and _allowed and _target not in _allowed:
                logger.warning(
                    "move-in: the station's target model is not on the "
                    "curated model list — %s stays on the model it was "
                    "imported on, as the plan said", being)
                _target, _tw = None, None
            attempt = secrets.token_hex(8)
            manifest_name = _register_being(
                being, aid,
                context_window=({_target: _tw} if (_target and _tw)
                                else None),
                attempt=attempt)
            created_manifest = True  # R2-001: WE wrote it -> rollback may delete it
            # 5. equip the BEING_BUNDLE floor (journal/chamber/lattice/
            #    stop_session) so the being arrives roomed — BEFORE the verify
            #    table + restore point, so the first restore point captures the
            #    fully-equipped being. Unconditional floor; beyond-floor caps are
            #    the Steward's manual WBC step.
            equip = _equip_home_bundle(
                client, being, aid, lease_fd=_lease.fd,
                created_tool_ids=equip_tool_ids)
            # T2: keep the rendered tool ids for the rollback ONLY — raw ids
            # never ride the response/report (§2.1). The same list was passed
            # in, so it is already populated if equip raised; pop so a normal
            # return does not put ids on the response.
            equip.pop("created_tool_ids", None)
            # 6. verify table — the live message store checked against the
            #    emitted .af itself (BUG-10: the file IS the expectation;
            #    messages.list + agent.message_ids on the live side, never a
            #    re-export — carry-matrix §10).
            #    NO conversational turn is injected here: a move-in must leave
            #    the being's real last imported message as its latest, so the
            #    step-7 restore point is pristine (no IMPORT_OK wake artifact).
            #    The conversational wake turn lives only on the disposable
            #    rehearse / trust-check probes, which are torn down to 0/0.
            table = _verify_import(client, aid, af)
            all_pass = table["all_pass"]
            # 6a. llm_config.parallel_tool_calls on. import_file brings the
            #     being in with it False (the .af's donor default), and Letta's
            #     loop then keeps only the first of several tool calls asked
            #     for in one step — Gemini 3.1 Pro's next step came back with
            #     no words (HEARTH_STATE §21, 2026-10-25). AFTER the verify
            #     table (it checks the import as emitted) and BEFORE 6b, whose
            #     swap carries the value through. Best-effort like 6c: the
            #     arrival is kept either way and the outcome is recorded.
            parallel_tool_calls = {"on": False, "reason": None}
            try:
                parallel_tool_calls["on"] = model_swap.ensure_parallel_tool_calls(
                    client, aid)
                if not parallel_tool_calls["on"]:
                    parallel_tool_calls["reason"] = "not-applied"
            except Exception as e:
                parallel_tool_calls["reason"] = (
                    f"set-failed ({type(e).__name__})")
            if not parallel_tool_calls["on"]:
                logger.warning(
                    "move-in parallel_tool_calls %s for %s — the arrival is "
                    "KEPT; set it True before the first conversation",
                    parallel_tool_calls["reason"], being)
            # 6b. apply the station's TARGET MODEL (if set) — the model the
            #     being will LIVE on — with the sequence every swapping
            #     surface runs: model_swap.two_step_model_swap, then the ONE
            #     shared post-swap step (model_swap.apply_post_swap_settings:
            #     the window rule for the body — the generous API clamp,
            #     served − 12,288 for llama.cpp, reduce-only for Ollama —
            #     with the station's saved window as the override; a
            #     llama.cpp body's card temperature; the overlay's reply cap;
            #     each written AND read back; then runtime.model recorded).
            #     Ordering is load-bearing: AFTER the verify table (the table
            #     checks the import against the .af as emitted) and BEFORE
            #     the restore point (the first restore point must capture the
            #     being on its real model + window). Failure semantics
            #     (Grant, 2026-07-18): KEEP the arrival — a healthy arrival is
            #     never destroyed over a config the WBC can fix in one click;
            #     the verdict reads model-apply-failed. Nothing in this step
            #     may raise outward.
            #     Fix round 3 (Grok 2): `applied` means the being is SETTLED
            #     on its target — the window the plan and the emit sized the
            #     history for was decided and read back, and so was every
            #     other part — never merely "the swap did not raise". The
            #     settlement marker (runtime.model_pending, Stream J3) goes
            #     into the manifest BEFORE the swap's first write and is
            #     cleared — in the write that records runtime.model — only
            #     when every part settled. So when the step stops after the
            #     swap (the registry unreadable, so no window is decided and
            #     none is invented; or a write that failed or did not stick),
            #     the settlement stays owed for the target, and the remedy
            #     the card names works: applying the SAME model again in the
            #     Well-Being Center finishes it (that route's same-model
            #     no-op gate lets an owed settlement through) — and, since
            #     fix round 4 (Codex confirm 3, finding 2), that apply
            #     answers by the settlement too: while the cause persists it
            #     reports the same part as still owed, never "Model changed".
            #     CONTEXT is a remedy for a WINDOW only: it applies no card
            #     temperature, records no model and clears no marker.
            model_applied = {"requested": None, "applied": False,
                             "window_after": None, "mrt_preserved": None,
                             "reason": None}
            if _target:
                model_applied["requested"] = _target
                if _tw:
                    # M3: additive, only when the station saved a window.
                    model_applied["window_requested"] = _tw
                _stage, _err = "swap", None
                if _list_unreadable:
                    # Fix round 6: the target cannot be checked, so nothing
                    # is swapped. Fix round 7 (Codex confirm 6 on J1): the
                    # settlement is still recorded as OWED for the target —
                    # the marker a swap writes first — because the arrival
                    # still owes its saved window and settings. When the
                    # imported model already IS the target (a same-model
                    # donor), the runbook's remedy — apply that model in the
                    # Well-Being Center once the list reads — is then a repair
                    # its no-op gate lets through (and a day or Session on the
                    # model finishes it too), never a healthy "no-op" 400. A
                    # marker that cannot be written is named in the reason;
                    # the arrival is kept either way (never a rollback).
                    _err = "ModelListUnreadable"
                    try:
                        model_swap.mark_settlement_pending(
                            being, _target, root=being_config.BEINGS_ROOT)
                    except Exception as e:
                        _err = f"ModelListUnreadable; marker {type(e).__name__}"
                else:
                    try:
                        model_swap.mark_settlement_pending(
                            being, _target, root=being_config.BEINGS_ROOT)
                        swap = model_swap.two_step_model_swap(client, aid,
                            _target, being=being,
                            manifest_root=being_config.BEINGS_ROOT)
                        model_applied["mrt_preserved"] = swap.get(
                            "mrt_preserved")
                    except Exception as e:
                        _err = type(e).__name__
                if _err is None:
                    # The arrival's manifest is the one _register_being
                    # wrote under this same lease: its only window entry is
                    # the station's saved window for _target (M3).
                    # Integration review I7: the swap's own verification of
                    # the reasoning budget (mrt_preserved) goes to the step —
                    # a budget that did not stick used to ride along in the
                    # result while `applied` read true and the marker was
                    # cleared. It is now "reasoning-failed": the arrival
                    # kept, the settlement owed.
                    post = model_swap.apply_post_swap_settings(
                        client, aid, _target,
                        ({"context_window": {_target: _tw}} if _tw
                         else None),
                        being=being, manifest_root=being_config.BEINGS_ROOT,
                        swap=swap)
                    try:
                        model_applied["window_after"] = getattr(
                            client.agents.retrieve(agent_id=aid).llm_config,
                            "context_window", None)
                    except Exception:
                        model_applied["window_after"] = post.get(
                            "context_window_after")
                    if post.get("settlement_complete"):
                        model_applied["applied"] = True
                    else:
                        _errs = post.get("errors") or {}
                        if "handle" in _errs:
                            # Integration review I1: the shared step found the
                            # being on another model than the target (the swap
                            # did not take) and settled nothing. That is the
                            # swap stage's own reason — the being may still be
                            # on the model it was imported on — with the
                            # marker written above left owed.
                            _stage, _err = "swap", _errs["handle"]
                        else:
                            _stage = next((p for p in ("window", "temperature",
                                                       "reasoning", "manifest")
                                           if p in _errs), "window")
                            _err = _errs.get(_stage) or "NotSettled"
                if _err is not None:
                    ref = secrets.token_hex(4)
                    model_applied["reason"] = (
                        f"{_stage}-failed ({_err}) [ref {ref}]")
                    if _err.startswith("ModelListUnreadable"):
                        logger.warning(
                            "move-in model apply swap-failed (%s) [ref %s] "
                            "for %s — the curated model list could not be "
                            "read, so the station's target was not applied "
                            "(nothing swapped; its settlement is %s); the "
                            "arrival is KEPT on the model it was imported "
                            "on: apply the chosen model in the Well-Being "
                            "Center once the list reads, before the first "
                            "conversation", _err, ref, being,
                            "recorded as owed" if _err == "ModelListUnreadable"
                            else "NOT recorded as owed — the marker write "
                                 "failed")
                    elif _stage == "swap" and _err == "HandleMismatch":
                        logger.warning(
                            "move-in model apply swap-failed (%s) [ref %s] "
                            "for %s — the arrival is KEPT; the being is not "
                            "on the target (asked for %s; read back %s): "
                            "apply the SAME model again in the Well-Being "
                            "Center before the first conversation",
                            _err, ref, being, _target,
                            post.get("model_after") or swap.get("after") or "unknown")
                    elif _stage == "swap":
                        logger.warning(
                            "move-in model apply swap-failed (%s) [ref %s] "
                            "for %s — the arrival is KEPT; the model change "
                            "did not finish, so the being may still be on "
                            "the model it was imported on: apply the chosen "
                            "model in the Well-Being Center before the first "
                            "conversation", _err, ref, being)
                    elif _stage == "window":
                        logger.warning(
                            "move-in model apply window-failed (%s) [ref %s] "
                            "for %s — the arrival is KEPT and the model "
                            "already changed, but its window did not settle: "
                            "apply the SAME model again in the Well-Being "
                            "Center (it finishes the window) or set the "
                            "window with CONTEXT, and hold the first "
                            "conversation until window_after matches the "
                            "plan", _err, ref, being)
                    else:
                        logger.warning(
                            "move-in model apply %s-failed (%s) [ref %s] for "
                            "%s — the arrival is KEPT and the model and its "
                            "window already changed, but its %s did not "
                            "settle: apply the SAME model again in the "
                            "Well-Being Center before the first conversation "
                            "— only that finishes it (CONTEXT cannot)",
                            _stage, _err, ref, being,
                            {"temperature": "card temperature",
                             "reasoning": "reasoning budget",
                             "manifest": "model record"}.get(_stage, _stage))
            # Optional per-being summarizer, AFTER model settlement and under
            # the arrival's held lease. Same partial write/read-back as WBC.
            # A failed choice never rolls back a verified arrival.
            summarizer_applied = None
            summarizer = _read_summarizer(root)
            if summarizer:
                summarizer_applied = {"requested": summarizer, "applied": False,
                                      "model_after": None, "reason": None}
                try:
                    from manage_router import apply_compaction_fields, _compaction_state_dict
                    if summarizer not in model_swap.allowed_model_values():
                        raise ValueError("summarizer unavailable")
                    after = apply_compaction_fields(client, aid, {"model": summarizer})
                    readback = _compaction_state_dict(after).get("model")
                    # Return only the chosen public handle; unrelated live settings
                    # stay private when the requested value did not stick.
                    if readback != summarizer:
                        raise RuntimeError("summarizer did not verify")
                    summarizer_applied["model_after"] = readback
                    summarizer_applied["applied"] = True
                except Exception as e:
                    ref = secrets.token_hex(4)
                    summarizer_applied["reason"] = (
                        "The being arrived. The summarizer was not set. "
                        "Set it in the Well-Being Center before the first conversation. "
                        f"[ref {ref}]")
                    logger.warning("move-in summarizer apply failed (%s) [ref %s] for %s; arrival kept",
                                   type(e).__name__, ref, being)
            # 6c. the being's OWN blocks into its system message. import_file
            #     keeps the .af's stored system message verbatim, and that is
            #     the DONOR's (backend_af swaps block values, never the system
            #     text): no <memory_blocks> at all, or the donor's placeholder
            #     blocks once the provisioner recompiles. Letta 0.16.8 rebuilds
            #     neither on import nor on a normal turn, so recompile once —
            #     AFTER 6b (the rendered form can follow the model) and BEFORE
            #     the restore point (so it captures the being as it will
            #     wake). Best-effort like 6b: the arrival is kept either way
            #     and the outcome is recorded, a failure with a ref token.
            system_message = {"recompiled": False, "reason": None}
            try:
                client.agents.recompile(agent_id=aid)
                system_message["recompiled"] = True
            except Exception as e:
                ref = secrets.token_hex(4)
                system_message["reason"] = (
                    f"recompile-failed ({type(e).__name__}) [ref {ref}]")
                logger.warning(
                    "move-in recompile failed (%s) [ref %s] for %s — the "
                    "arrival is KEPT, but its memory blocks are not in its "
                    "system message until a block save, memory edit or "
                    "compaction rebuilds it", type(e).__name__, ref, being)
            # 7. initial restore point on the DURABLE entities spine — two-step
            #    compose (recon (c)):
            #      a) export_af_snapshot.py writes a fresh .af into
            #         PROBES_ROOT/<being>/ (resolving agent_id from the manifest
            #         step 4 just wrote).
            #      b) snapshot_create.py --purpose prepared_home --af-path <that
            #         fresh .af> wraps it into SNAPSHOTS_ENTITIES_ROOT/<being>/
            #         <id>/ — the SAME durable writer POST /snapshots uses
            #         (af_source=fresh_export_explicit), so the restore point is
            #         on the preservation spine, not the sweepable probe dir.
            #    ORDERING: snapshot_create's prepared_home _purpose_guard passes
            #    ONLY because step 4 (_register_being) already wrote the active,
            #    non-probe being yaml — so this MUST stay after step 4 (it does).
            #    The fresh .af left in PROBES_ROOT/<being>/ is NOT cleaned up: for
            #    a real (non-probe) being that dir is its PRIVATE .af staging/
            #    history (snapshot_create._newest_existing_af reads it as the
            #    newest-existing source for later bare snapshots); it is not
            #    swept by probe teardown. The durable copy on the spine is
            #    byte-faithful (af_artifact.sha256 == this fresh .af's sha).
            restore_point = {"snapshot_id": None, "directory": None,
                             "af_sha256": None, "verification": None,
                             "source_af": None, "written": False,
                             "reason": None}

            def _rp_fail(reason: str, *outputs: str) -> None:
                """A-3: record WHY the restore point wasn't written — a fixed
                reason enum + rc + an 8-hex ref token in the response. The
                server log gets ONE bounded line under that token (OCT-04); the
                captured subprocess stdout/stderr — which carries the Letta
                exception the script died on — is logged only while
                HEARTH_RAW_ERROR_DIAGNOSTICS is deliberately on.
                Defensive by construction: diagnostics must never turn a live
                arrival into a rollback, so nothing here may raise."""
                try:
                    ref = secrets.token_hex(4)
                    restore_point["reason"] = f"{reason} [ref {ref}]"
                except Exception:
                    restore_point["reason"] = reason
                    return
                captured = "\n".join(o for o in outputs if o) or None
                _log_withheld(ref, stage="movein_restore_point", being=being,
                              what=f"move-in restore-point {reason}",
                              raw=captured)

            # T1 (review): the restore point is a DIAGNOSTIC safety net — the
            # _rp_fail contract above ("diagnostics must never turn a live
            # arrival into a rollback") was enforced only INSIDE _rp_fail,
            # while the code DRIVING the snapshot could still raise
            # (_run_script's 504 on a slow export, sha256_file's OSError on a
            # TOCTOU'd file) straight into the arrival rollback — destroying
            # a healthy, registered being over its own safety net, repeatably
            # for a being whose history makes the export slow. Everything
            # here now lands in _rp_fail; the verdict below reads
            # restore-point-failed on a KEPT arrival, exactly as designed.
            try:
                rc, out, err = _run_script([str(EXPORT_AF_SNAPSHOT),
                                            "--being", being,
                                            "--label", "initial-restore"],
                                           with_stderr=True)
                fresh_af = None
                if rc == 0:
                    for line in out.splitlines():
                        if line.strip().startswith("output:"):
                            fresh_af = Path(line.split("output:", 1)[1].strip())
                            break
                if rc != 0:
                    _rp_fail(f"export-failed (rc {rc})", out, err)
                elif fresh_af is None:
                    # The fragile-parse canary: rc=0 but no "output:" line means
                    # export_af_snapshot.py's print contract changed.
                    _rp_fail("export-output-unparsed", out, err)
                elif not fresh_af.is_file():
                    _rp_fail("export-file-missing", out, err)
                else:
                    restore_point["source_af"] = fresh_af.name
                    restore_point["af_sha256"] = sha256_file(str(fresh_af))
                    rc2, out2, err2 = _run_script([str(SNAPSHOT_CREATE),
                                                   "--name", being,
                                                   "--purpose", "prepared_home",
                                                   "--reason", "manual",
                                                   "--af-path", str(fresh_af)],
                                                  with_stderr=True)
                    if rc2 != 0:
                        _rp_fail(f"snapshot-failed (rc {rc2})", out2, err2)
                    else:
                        fields = {}
                        for line in out2.splitlines():
                            k, sep, v = line.partition(":")
                            if sep:
                                fields[k.strip()] = v.strip()
                        restore_point["snapshot_id"] = fields.get("snapshot_id")
                        restore_point["directory"] = fields.get("directory")
                        restore_point["verification"] = fields.get("verification")
                        # GPT-NEW-014: "written" means VERIFIED-written, not merely
                        # "an id came back". snapshot_create still returns rc 0 for
                        # an INCOMPLETE snapshot (e.g. af NONE — the very artifact a
                        # restore needs); that snapshot IS written to the durable
                        # entities-spine as evidence, but it is NOT a valid restore
                        # point. Count it written ONLY with BOTH a durable
                        # snapshot_id AND verification == "ok"; a missing/unreadable
                        # verification is treated as NOT ok (fail closed). The
                        # snapshot is never deleted — it just isn't COUNTED here, so
                        # the not-written path + the verdict (restore-point-failed)
                        # below tell the truth. (Other snapshot_create callers —
                        # POST /snapshots, restore_point_apply, _snapshot_gate's
                        # supplied path — already apply this same overall=="ok"
                        # check at their layer; this brings the move-in in line.)
                        if not restore_point["snapshot_id"]:
                            restore_point["written"] = False
                            _rp_fail("snapshot-output-unparsed", out2, err2)
                        elif restore_point["verification"] != "ok":
                            restore_point["written"] = False
                            _rp_fail(
                                "snapshot-incomplete "
                                f"({restore_point['verification'] or 'verification-missing'})",
                                out2, err2)
                        else:
                            restore_point["written"] = True
            except Exception as e:
                _rp_fail(f"restore-point-error ({type(e).__name__})")
        except BaseException as exc:
            rolled_back = True   # the rollback below runs under the turn lease
            # Self-created-orphan cleanup (AGENTS §2.10): this call just made the
            # agent + manifest; roll them back so a failed arrival leaves nothing.
            # A-2: a FAILED rollback is no longer silent — each cleanup step logs
            # a "move-in rollback" line (exception TYPE NAME + being NAME only;
            # never IDs, never str(e)) so an orphan agent / stray manifest has an
            # operator-visible trail. The rollback still deletes ONLY what this
            # call created; visibility added, deletion scope unchanged.
            rollback_failed: list[str] = []
            if aid:
                try:
                    for token in _delete_throwaway(client, aid):
                        if token not in rollback_failed:
                            rollback_failed.append(token)
                except Exception as e:
                    rollback_failed.append("agent-delete")
                    logger.warning(
                        "move-in rollback: agent-delete cleanup failed (%s) "
                        "for %s", type(e).__name__, being)
            # T2 (review): the equip step RENDERED per-being lattice tool rows
            # into the registry — delete the ones THIS call created (the
            # provisioner._rollback idiom; the ids were captured for exactly
            # this) so a failed arrival leaves no orphan tool definitions.
            # HR-007 (same guard as provisioner._rollback): tools.delete is a
            # GLOBAL delete — skip any id still attached to a live agent (our
            # throwaway was deleted above), and if the attachment inventory
            # cannot be read, retain ALL of them (fail closed; stray rows are
            # sweep_orphan_tools' job, a live agent's tool is nobody's).
            _attached: set | None = set()
            if equip_tool_ids:
                try:
                    import probe_lifecycle
                    _attached = probe_lifecycle._attached_tool_ids(client)
                except Exception as e:
                    _attached = None
                    rollback_failed.append("tool-inventory")
                    logger.warning(
                        "move-in rollback: tool attachment inventory unreadable "
                        "(%s) for %s — rendered-tool defs retained",
                        type(e).__name__, being)
            for _tid in (equip_tool_ids if _attached is not None else []):
                if _tid in _attached:
                    logger.warning(
                        "move-in rollback: a rendered tool def is still "
                        "attached to a live agent — retained for %s", being)
                    continue
                try:
                    client.tools.delete(_tid)
                except Exception as e:
                    if "tool-delete" not in rollback_failed:
                        rollback_failed.append("tool-delete")
                    logger.warning(
                        "move-in rollback: rendered-tool cleanup failed (%s) "
                        "for %s", type(e).__name__, being)
            try:
                # R2-001: delete the manifest ONLY if THIS call wrote it
                # (created_manifest) AND an ownership readback confirms it is still
                # OURS — its agent_id matches the agent we imported. A foreign
                # manifest (someone else's being — which the lifecycle lock already
                # keeps from racing in) is left byte-intact and never deleted; a
                # missing one is nothing to delete. Defense in depth behind the lock.
                if created_manifest:
                    _manifest = being_config.BEINGS_ROOT / f"{being}.yaml"
                    if _manifest.is_file():
                        _owns = False
                        try:
                            _owns = str(being_config.load(being).get(
                                "agent_id", "")) == str(aid)
                        except Exception:
                            _owns = False   # unreadable -> do NOT delete
                        if _owns:
                            try:
                                being_config.delete_manifest_locked(being)
                            except Exception as e:
                                if "manifest-delete" not in rollback_failed:
                                    rollback_failed.append("manifest-delete")
                                logger.warning(
                                    "move-in rollback: manifest-delete cleanup "
                                    "failed (%s) for %s", type(e).__name__, being)
                        else:
                            logger.warning(
                                "move-in rollback: manifest for %s is not "
                                "confirmed ours (ownership readback) — left "
                                "in place", being)
                            if "manifest-left" not in rollback_failed:
                                rollback_failed.append("manifest-left")
                bd = being_config.BEINGS_ROOT / being
                # GPT-NEW-001 + R2-001: remove the home ONLY when THIS invocation
                # created it (the atomic mkdir set created_home). With the lifecycle
                # lock held across the WHOLE arrival, no concurrent creator can have
                # populated a home we created — so created_home now means exactly
                # what it claims (the old comment asserted a guarantee the code did
                # not have; the lock provides it). This rmtree removes only our work.
                # A remove that fails, or that returns with the directory still
                # there, is residue — not a silent success.
                if created_home and bd.is_dir() and not bd.is_symlink():
                    import shutil
                    try:
                        shutil.rmtree(bd)
                    except Exception as e:
                        if "scaffold-remove" not in rollback_failed:
                            rollback_failed.append("scaffold-remove")
                        logger.warning(
                            "move-in rollback: scaffold-remove cleanup failed "
                            "(%s) for %s", type(e).__name__, being)
                    if bd.exists() or bd.is_symlink():
                        if "scaffold-remove" not in rollback_failed:
                            rollback_failed.append("scaffold-remove")
                        logger.warning(
                            "move-in rollback: home for %s still present "
                            "after remove", being)
            except Exception as e:
                if "scaffold-remove" not in rollback_failed:
                    rollback_failed.append("scaffold-remove")
                logger.warning(
                    "move-in rollback: scaffold-remove cleanup failed (%s) "
                    "for %s", type(e).__name__, being)
            if rollback_failed:
                logger.warning(
                    "move-in rollback incomplete for %s: %s — the next "
                    "movein_plan's 'already exists' may be this residue",
                    being, ",".join(rollback_failed))
                # Surface it in the HTTP error ONLY when the original failure
                # is already an HTTPException — never wrap an arbitrary
                # exception (its type is load-bearing for the re-raise).
                if isinstance(exc, HTTPException) and isinstance(
                        getattr(exc, "detail", None), str):
                    exc.detail = (f"{exc.detail} (rollback incomplete: "
                                  f"{','.join(rollback_failed)} — see the "
                                  f"server log's 'move-in rollback' lines)")
                elif isinstance(exc, Exception) and not isinstance(
                        exc, HTTPException):
                    # One reference, on the wire and on the cleanup line.
                    # The sentence does not claim the agent is gone: deletion
                    # is allowed to fail. Re-raising would mint a second
                    # reference that does not name what was left.
                    ref = None
                    try:
                        _ensure_scripts_path()
                        import error_surface
                        ref = error_surface.new_ref()
                        error_surface.log_error(
                            logger, ref, exc, stage="movein", being=being,
                            context={"cleanup": ",".join(rollback_failed)})
                    except Exception:
                        ref = None
                    if ref:
                        raise HTTPException(
                            500, error_surface.with_ref(
                                "the move-in failed; cleanup was incomplete "
                                "— an import or files may remain",
                                ref)) from None
            raise
        finally:
            if rolled_back and not lease_file_existed:
                # A rolled-back arrival leaves no being: remove the lease file
                # THIS call created, so the failure leaves no stray *.lease —
                # WHILE STILL HOLDING the lease (review 2026-09-30). The flock is
                # per inode: released first, another caller could take the old
                # inode just before the unlink and then share "the lease" with
                # whoever opens the path next. Unlinked while held, the old inode
                # is ours until the release below, and every later opener gets a
                # fresh file (and a fresh lock).
                try:
                    lease_file.unlink()
                except OSError:
                    pass
            _lease_cm.__exit__(None, None, None)    # item 1: the turn lease, first
            step_guard.__exit__(None, None, None)
            _life_lock.__exit__(None, None, None)   # R2-001: release the lifecycle lock

        # A-3: verdict_reason makes a "fail" triageable at a glance — a healthy
        # arrival with a failed safety-net snapshot reads restore-point-failed,
        # distinct from a genuinely broken arrival (import-checks-failed) and
        # from a healthy arrival missing part of its floor (equip-failed:
        # nonzero capabilities reconcile rc, or a bundle row outside
        # EQUIP_OK_STATUSES — BUG-18; fix = re-run the equip step, NOT
        # rollback). Reasons join in this fixed order.
        failed = []
        if not all_pass:
            failed.append("import-checks-failed")
        equip_ok = (equip.get("capabilities_rc") == 0
                    and all(s in EQUIP_OK_STATUSES
                            for s in equip.get("bundles", {}).values()))
        if not equip_ok:
            failed.append("equip-failed")
        # A requested-but-unapplied target model fails the verdict LOUDLY
        # (the arrival itself is kept — see step 6b); no target requested
        # keeps the pre-wave three-reason vocabulary byte-identical.
        if model_applied["requested"] and not model_applied["applied"]:
            failed.append("model-apply-failed")
        if summarizer_applied is not None and not summarizer_applied["applied"]:
            failed.append("summarizer-apply-failed")
        if not restore_point["written"]:
            failed.append("restore-point-failed")
        result = {
            "ok": True, "being": being, "step": "move-in",
            "agent_named_canonically": named_ok,
            "registered": True, "manifest": manifest_name,
            "attempt": attempt,
            "equipped": equip,
            "verify": table, "all_pass": all_pass,
            "model": model_applied,
            "parallel_tool_calls": parallel_tool_calls,
            "system_message": system_message,
            "restore_point": restore_point,
            "verdict": "pass" if not failed else "fail",
            "verdict_reason": "+".join(failed) if failed else None,
        }
        if summarizer_applied is not None:
            result["summarizer"] = summarizer_applied
        # Finding 10: this write is outside the kept-arrival boundary. A
        # failure here (full disk, I/O) must not turn a finished arrival into
        # an error the card reads as "refused before touching anything".
        # Same shape as _rp_fail: the arrival stands, a plain note + ref,
        # bounded log only. Verdict values are unchanged.
        report = root / "reports" / f"movein-{_stamp()}.json"
        try:
            _atomic_write(report, json.dumps(result, ensure_ascii=False,
                                             indent=2) + "\n")
        except Exception as e:
            ref = secrets.token_hex(4)
            result["report_written"] = False
            result["report_note"] = (
                f"arrived; the report could not be saved [ref {ref}]")
            _log_withheld(ref, stage="movein_report", being=being,
                          what=("move-in report could not be saved ("
                                f"{type(e).__name__})"),
                          raw=None)
        else:
            result["report_file"] = report.name
            result["report_written"] = True
        return JSONResponse(result)

    return router
