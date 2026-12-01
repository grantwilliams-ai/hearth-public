"""The Hearth server — one FastAPI process, loopback only (AGENTS.md §2.12).

It always serves two apps (HEARTH_STATE.md §5 is the full map):

  * the Hearth app on 127.0.0.1:8094 (HEARTH_HOST / HEARTH_PORT): the Lounge
    and the consoles, and the /api routes — a being's turn (/api/converse:
    Letta's typed-event stream, always streaming, HEARTH_STATE §13), history,
    memory, voice (the Voicebox STT/TTS path, AGENTS.md §5), Sessions, Hands,
    exports and images — plus the management, ops, Threshold, Orchestra and
    mailbox routers under /api, and the OpenAI-compatible façade at /openai/v1;
  * the Letta-Code proxy door on 127.0.0.1:8096 (HANDS_PROXY_PORT): a second,
    proxy-only app (`proxy_app`, letta_proxy.py) that serves /v1 and nothing
    else, so a caged Hands run can never reach /api (HEARTH_STATE §15).

A third app exists only when a façade token is configured: the façade's bridge
door (`facade_bridge_app`) on the docker bridge, 172.17.0.1:8089 by default —
/openai/v1 and nothing else, so one container can reach a being through the
façade without the Hearth leaving loopback for anything else (AGENTS.md §2.12).

Beings are keyed by NAME: a request names the being, and the server resolves
its Letta agent from the being's manifest (scripts/being_config.py); raw Letta
ids stay off the wire (AGENTS.md §2.1). One active request per being: the
per-agent asyncio lock in this process (_get_lock) plus the cross-process turn
lease (scripts/turn_lease.py) shared with Sessions, the Orchestra, Hands and
the CLIs (AGENTS.md §2.5, HEARTH_STATE §18). Each turn writes a durable
receipt to the turn store (scripts/turn_store.py) before it is sent, and a
turn whose run outlived its owner is settled by scripts/turn_reconcile.py.

Letta's address and password are read from .env.letta beside this file
(ENV_FILE). hearth.service runs this file from the repo working tree, so a
restart deploys the tree as it stands.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import base64
import json
import logging
import os
import re
import secrets
import signal
import socket
import stat
import subprocess
import threading
import sys
import tempfile
import time
import types
import uuid
from collections import OrderedDict
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import httpx
import pysbd
import yaml
from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    Response,
    StreamingResponse,
)
from letta_client import APIConnectionError, APIStatusError, Letta
from pydantic import BaseModel, Field

import config
import hearth_comfy
import warnings_ledger
from hearth_comfy import comfyui_watcher
from letta_dispatcher import letta_never_reached, letta_refused, stream_message
import letta_proxy
from letta_proxy import create_letta_proxy_router
import openai_facade
from openai_facade import create_openai_facade_router

# --- Constants and paths --------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parent
ENV_FILE = REPO_ROOT / ".env.letta"
INDEX_HTML = REPO_ROOT / "index.html"
HEARTH_SESSIONS_HTML = REPO_ROOT / "hearth-sessions.html"
BEING_MANAGER_HTML = REPO_ROOT / "being-manager.html"
HEARTH_CONSOLE_HTML = REPO_ROOT / "hearth-console.html"
THRESHOLD_HTML = REPO_ROOT / "transporter" / "transporter-console.html"
ORCHESTRA_CONSOLE_HTML = REPO_ROOT / "orchestra-console.html"
HEARTH_MAILBOX_HTML = REPO_ROOT / "hearth-mailbox.html"
# UI-X6: self-hosted console fonts (replaces the render-blocking google-fonts
# request). Static, read-only, loopback like the console HTML itself.
FONTS_DIR = REPO_ROOT / "fonts"
_FONT_FILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\.(?:woff2|css)$")

# scripts/ holds being_config.py — make it importable.
sys.path.insert(0, str(REPO_ROOT / "scripts"))
from letta_writes import one_shot_client, write_outcome_unknown  # noqa: E402 — scripts/, see above
import being_config  # noqa: E402 — sys.path mutation above is intentional
import conversation_history  # noqa: E402 — canonical scoped history recipe
from turn_store import TurnStore  # noqa: E402 — app-owned durable idempotency
import turn_store as turn_store_mod  # noqa: E402 — receipt helpers (OCT-02)
import orchestra_common as oc  # noqa: E402 — scripts/, Orchestra turn-lease + floor
import file_lock  # noqa: E402 — scripts/, session_control RMW lock (BUG-14)
import model_swap  # noqa: E402 — scripts/, is_adaptive_only swap guard
import error_surface  # noqa: E402 — scripts/, OCT-04 stable error text + bounded logs
import local_guard  # noqa: E402 — scripts/, refuses other sites' pages (security audit 2026-10-29)
import owned_job  # noqa: E402 — scripts/, one job that owns its lock + lease (I1)
from manage_router import create_manage_router  # noqa: E402 — scripts/, see above
from manage_router import (  # noqa: E402 — Step-A pure helpers, reused for converse enforcement
    _effective_input_policy,  # normalizes the raw per-being block internally
    _global_input_policy,
)
from manage_router import (  # noqa: E402 — FIXW5 (BUG-05): the WBC path's snapshot gate, shared
    _snapshot_gate,
)
from manage_router import (  # noqa: E402 — Hands readiness/state helpers (shared source of truth)
    _derive_governance,
    _hands_proc_is_ours,
    _read_proc_starttime,
    HANDS_LETTA_CODE_BIN,
    HANDS_STATE_ACTIVE,
    HANDS_STATE_READY,
    HANDS_STATE_UNAVAILABLE,
    hands_active_from_control,
    hands_capture_launch_identity,
    hands_control_claims_active,
    hands_control_path,
    hands_enabled,
    hands_is_stale,
    hands_preflight,
    hands_preflight_ok,
    hands_runs_dir,
    hands_steward_state,
    pid_leads_own_group,
    read_hands_control,
)
from ops_router import create_ops_router  # noqa: E402 — scripts/, read-only ops status
from orchestra_router import create_orchestra_router  # noqa: E402 — scripts/, disk+flock control plane
from mailbox_router import create_mailbox_router  # noqa: E402 — scripts/, read-only letter tray (filesystem-only)
import temporal_grounding  # noqa: E402 — scripts/, pure elapsed-gap helpers
import context_weather  # noqa: E402 — scripts/, pure context-weather helpers (OBS-001)
import inbox_note  # noqa: E402 — scripts/, pure inbox-doorbell helpers (INN-04)
import render_orientation  # noqa: E402 — scripts/, INN-06 generated-kit refresh
import turn_registry  # noqa: E402 — scripts/, active-turn metadata (PLAN_03 Stage A)
import turn_reconcile  # noqa: E402 — scripts/, settles crash-orphaned turns (OCT-02)
import turn_lease as turn_lease_mod  # noqa: E402 — scripts/, the lease seam's own unresolved check (P2-O5)
import sleeptime_manager  # noqa: E402 — scripts/, settles an unfinished Sleeptime setup at start (Stream J)
import conductor  # noqa: E402 — scripts/, the one-local-model rule, read by the model switch routes (Kimi M2)
import local_body  # noqa: E402 — scripts/, "is this local model server provably not running" (Kimi Q1)
import place_read  # noqa: E402 — scripts/, local or hosted, who serves it, is the local server up (GET /api/place)
import run_session  # noqa: E402 — scripts/, the Session runner's own launch payload + day-running check (O3-08 / O3-09)

# transporter/ holds the Threshold router + its station/common modules — make it
# importable the same way scripts/ is (the router uses top-level imports; the
# CLIs/subprocesses rely on the same import root). Packaging only, no logic change.
sys.path.insert(0, str(REPO_ROOT / "transporter"))
from transporter_router import create_transporter_router  # noqa: E402 — transporter/, see above

BEINGS_ROOT = Path("/mnt/vault/beings")
# The tree every path constant below hangs off. Named (not re-typed) so the
# start-up vault check and /api/health's `vault` object cannot drift from the
# roots they are reporting on [INSTRUMENTS-02 / K5].
VAULT_ROOT = BEINGS_ROOT.parent
PROBES_ROOT = Path("/mnt/vault/probes")
RECIPES_ROOT = Path("/mnt/vault/session_recipes")
TURN_STORE_PATH = Path(os.getenv(
    "HEARTH_TURN_STORE", "/mnt/vault/services/hearth-state/turns.sqlite3"))
TURN_STALE_AFTER_S = int(os.getenv("HEARTH_TURN_STALE_AFTER_S", "900"))
TURN_RETENTION_DAYS = int(os.getenv("HEARTH_TURN_RETENTION_DAYS", "30"))
_turn_store_instance: TurnStore | None = None


def _turn_store() -> TurnStore:
    global _turn_store_instance
    if _turn_store_instance is None:
        _turn_store_instance = TurnStore(
            TURN_STORE_PATH, stale_after_s=TURN_STALE_AFTER_S)
    return _turn_store_instance
THRESHOLD_PROMPTS_PATH = Path("/mnt/vault/hearth_settings/threshold_prompts.json")
_THRESHOLD_PROMPT_MAX = 8192  # soft per-field cap (chars); well under the context window

HEARTH_HOST = "127.0.0.1"
HEARTH_PORT = 8094
# BUG-03 (FIXW3): the Letta-Code proxy's OWN dedicated loopback port. The Hands
# cage bridge points ONLY here, so a caged run reaches /v1 and NEVER the private
# /api app on HEARTH_PORT. Kept in sync — by convention, no shared config yet
# (the OSS-plan N2 HEARTH_BASE_URL unification is out of scope for this wave) —
# with hands_cage.PROXY_PORT and manage_router.HANDS_PROXY_PORT; a drift between
# the three is caught hermetically by probe_hands_cage_door_scope_units.
HANDS_PROXY_PORT = 8096
# The façade's bridge door (approved by Grant 2026-10-12): /openai/v1 and
# nothing else, on the docker bridge address, so a container can reach a being
# through the façade. It listens ONLY when a façade token is configured, and
# only on an address openai_facade.bridge_bind_refusal allows (loopback, or a
# private address on a docker bridge interface of this machine — never
# 0.0.0.0, a LAN or a Tailscale address). The port is kept as the text the
# environment gave: the door checks it, so a mistyped value shuts the door and
# cannot stop the Hearth from starting.
FACADE_BRIDGE_HOST = os.getenv(
    "HEARTH_FACADE_BRIDGE_HOST", openai_facade.BRIDGE_DOOR_DEFAULT_HOST)
FACADE_BRIDGE_PORT = os.getenv(
    "HEARTH_FACADE_BRIDGE_PORT", str(openai_facade.BRIDGE_DOOR_DEFAULT_PORT))
# What /api/health reports for the door: a state word, the address, and fixed
# words for why it is shut. Never a token. Rewritten by the lifespan.
_facade_bridge_status: dict = {
    "state": openai_facade.BRIDGE_OFF_NO_TOKEN,
    "host": FACADE_BRIDGE_HOST, "port": FACADE_BRIDGE_PORT, "reason": "",
}
# OCT-04 review round 4: uvicorn's access log records every request's concrete
# path and full query string (a dynamic route's file name, a query value), so
# every launch turns it off (the Hearth app, the Hands door, the façade's
# bridge door). ALL must: building a uvicorn Config re-applies
# uvicorn's logging setup process-wide, so the Hands door's own Config would
# otherwise re-attach the access handler for the main app's connections too.
# Round 5: both apps are HTTP/SSE only, and uvicorn's WebSocket protocol logs a
# rejected upgrade's URL (path + query) on uvicorn.error at INFO whatever
# access_log says — so no WebSocket protocol is loaded (ws="none"): an upgrade
# request is answered as plain HTTP, and uvicorn notes only "Unsupported
# upgrade request.", with no URL.
UVICORN_RUN_KWARGS = {"log_level": "info", "access_log": False, "ws": "none"}
PROXY_UVICORN_KWARGS = {"log_level": "warning", "access_log": False,
                        "ws": "none"}
# The bridge door is the one listener a container can reach, so it also takes
# no forwarded-address headers on trust and does not name its server software.
# It also gets a bounded drain: when it is told to stop, a connection still
# open after this many seconds (a stream nobody is reading, say) is cancelled.
# That bounds the DOOR's own drain. It is not a promise about a whole restart
# of the Hearth: the main server has no such limit.
FACADE_BRIDGE_DRAIN_SECONDS = 5
# ...and how much longer the lifespan waits for its task before cancelling it.
FACADE_BRIDGE_STOP_GRACE_SECONDS = 5
FACADE_BRIDGE_UVICORN_KWARGS = {
    **PROXY_UVICORN_KWARGS, "proxy_headers": False, "server_header": False,
    "timeout_graceful_shutdown": FACADE_BRIDGE_DRAIN_SECONDS}


# The Hands door (2026-10-12) gets a bounded connection drain too. When the
# door is told to stop, a request still open on it after
# HANDS_PROXY_DRAIN_SECONDS — in practice a caged run's turn stream — is
# cancelled. The five seconds are counted from the moment the lifespan tells
# the doors to stop, NOT from the signal: the main server first drains its own
# connections, with no limit, and only then is the lifespan's shutdown run.
# The time is short on purpose: waiting longer would not let the run finish.
# A stop of the service signals the cage in the same moment (its group sits
# inside the unit), so the reader of that stream is already ending. And the
# turn does not ride on the stream: its owner is a separate asyncio task in
# letta_proxy's own set (not an owned_job — nothing in the stop waits for
# it). It keeps the lock and the lease while the process lives; when the
# process ends, the lease ends with it and the turn's receipt, stamped
# dispatched before the send, is left unresolved for the reconciler. That is
# fail-closed: a receipt no run can be proved for keeps the being refused
# until evidence appears or the Steward uses the deliberate recovery control.
# How the run is recorded: on a service stop the cage exits non-zero, so its
# record is `error` (_hands_monitor); if the Hearth dies first the record is
# found unfinished at the next start and marked `interrupted`, with a note to
# the being (_hands_recover_interrupted). An existing gap, not closed here: a
# cage that exits 0 while its turn's owner is still draining is recorded
# `exited` — the door settles a dispatch as soon as Letta's 2xx headers arrive
# (HEARTH_STATE §21, "Hands record can say `exited` while the owner drains").
HANDS_PROXY_DRAIN_SECONDS = 5
HANDS_PROXY_STOP_GRACE_SECONDS = 5
# After a subordinate server has been cancelled: how long the stop waits for
# the cancelled tasks to end before it says so loudly and moves on.
SUBORDINATE_CANCEL_WAIT_SECONDS = 3


def _hands_stop_wait() -> float:
    """How long the Hearth's stop waits for the Hands door's server before it
    cancels it. The door's own, correct shutdown has two parts in a row: the
    connection drain (HANDS_PROXY_DRAIN_SECONDS), then proxy_app's shutdown
    handler, which waits for plain writes already sent to Letta
    (letta_proxy.drain_plain_owners, up to plain_shutdown_grace() — the
    2026-10-09 contract). Cancelling inside that second wait would end the
    process with a sent write unanswered and unreported, so the fallback
    comes only after both, plus a margin. With today's numbers: 5 + 75 + 5 =
    85 s, counted from the moment the doors are told to stop (which is after
    the main server has drained its own connections, not from the signal).
    The bridge door's app has no such handler and keeps its shorter wait."""
    return (HANDS_PROXY_DRAIN_SECONDS + letta_proxy.plain_shutdown_grace()
            + HANDS_PROXY_STOP_GRACE_SECONDS)


def _subordinate_server(uvicorn_mod: Any, config: Any) -> Any:
    """A uvicorn server for a second listener in this process (the Hands door,
    the façade's bridge door): one that leaves the process's signals alone.
    uvicorn's Server.serve() always enters capture_signals(), which
    puts its OWN SIGINT/SIGTERM handlers over whatever was there (0.46.0;
    setting `install_signal_handlers` does nothing on this path). A second
    server in the process would so take the signals away from the main one,
    and a stop would wait on the door first. Here capture_signals does
    nothing: the main server keeps the signals, and the lifespan's shutdown
    stops the door (should_exit, then a bounded wait for the door alone).

    It also never leaves a listener behind. uvicorn closes its listeners in
    its own shutdown(), which runs only when its main loop returns normally:
    a serve() that is cancelled, or that fails, skips it, and the listening
    socket would stay open — still accepting connections — with nothing
    serving it. So serve() closes the asyncio listeners and the socket it was
    handed in a `finally`. After a normal shutdown they are already closed
    and closing them again does nothing."""
    class _NoSignalsServer(uvicorn_mod.Server):
        @contextmanager
        def capture_signals(self):
            yield

        async def serve(self, sockets=None):
            try:
                await super().serve(sockets)
            finally:
                for listener in list(getattr(self, "servers", None) or []):
                    try:
                        listener.close()
                    except Exception:  # noqa: BLE001 — teardown
                        pass
                for sock in sockets or []:
                    try:
                        sock.close()
                    except Exception:  # noqa: BLE001 — teardown
                        pass

    return _NoSignalsServer(config)


def _facade_bridge_server(uvicorn_mod: Any, bridge_app: Any) -> Any:
    """The bridge door's server: a subordinate server with the bridge door's
    launch settings."""
    return _subordinate_server(
        uvicorn_mod,
        uvicorn_mod.Config(bridge_app, **FACADE_BRIDGE_UVICORN_KWARGS))


def _subordinate_lifespan_tasks(srv: Any) -> list:
    """The task(s) running this server's app lifespan (its startup and
    shutdown handlers). uvicorn starts that as a task of its own and keeps no
    handle to it, so cancelling the server task does not cancel it: a shutdown
    handler would run on, unowned, until the process ends. It is found here
    through asyncio's public task list — the task whose coroutine is the
    `main` method of this server's own `lifespan` object — and nothing of
    uvicorn's is changed. Anything unexpected (another uvicorn, no lifespan,
    a task that cannot be inspected) finds nothing, and nothing is cancelled."""
    lifespan = getattr(srv, "lifespan", None)
    if lifespan is None:
        return []
    found = []
    for t in asyncio.all_tasks():
        try:
            coro = t.get_coro()
            frame = getattr(coro, "cr_frame", None)
            if (getattr(coro, "__name__", "") == "main" and frame is not None
                    and frame.f_locals.get("self") is lifespan):
                found.append(t)
        except Exception:  # noqa: BLE001 — a look, never a failure
            continue
    return found


async def _stop_subordinate(task: asyncio.Task, name: str,
                            wait_seconds: float, srv: Any = None) -> None:
    """Wait for a subordinate server that has been told to stop (should_exit).
    It gets `wait_seconds` to end by itself — its connection drain and its
    app's shutdown handlers. Only if its task is still alive after that is it
    cancelled, together with its app-lifespan task when `srv` is given and
    that task can be found (_subordinate_lifespan_tasks). The cancelled tasks
    then get SUBORDINATE_CANCEL_WAIT_SECONDS to end; one that ignores the
    cancel is named loudly and left behind, so it cannot hold the stop."""
    _done, late = await asyncio.wait({task}, timeout=wait_seconds)
    if not late:
        await asyncio.gather(task, return_exceptions=True)
        logger.info("%s: stopped", name)
        return
    logger.error("%s: did not stop in time — cancelling it", name)
    cancelled = {task, *_subordinate_lifespan_tasks(srv)}
    for t in cancelled:
        t.cancel()
    _ended, stuck = await asyncio.wait(
        cancelled, timeout=SUBORDINATE_CANCEL_WAIT_SECONDS)
    if stuck:
        logger.error(
            "%s: %d task(s) IGNORED the cancel for %ss — giving up on them "
            "and going on with the stop; they end with the process, and the "
            "door's listener is being closed here", name, len(stuck),
            SUBORDINATE_CANCEL_WAIT_SECONDS)
        # The stuck task never reached its own close: close the door's
        # listeners here, so the rest of the stop does not go on with the door
        # still accepting (Grok's confirming read, 2026-10-12).
        for _listener in list(getattr(srv, "servers", None) or ()):
            try:
                _listener.close()
            except Exception:  # noqa: BLE001 — closing is best effort here
                pass
        return
    logger.info("%s: stopped (cancelled)", name)
# Loggers whose INFO lines carry a request URL — an agent-scoped path holds the
# raw agent id: httpx's and httpcore's request logs, and the Letta SDK's
# "Retrying request to <url> in <delay> seconds" notice (letta_client). The
# lifespan keeps each at WARNING (OCT-04 review round 6).
QUIET_LOGGERS = ("httpx", "httpcore", "letta_client")

# Placeholder served when index.html doesn't exist yet.
PLACEHOLDER_HTML = """\
<!doctype html>
<html><head><meta charset="utf-8"><title>Hearth (H3 placeholder)</title></head>
<body style="font-family:sans-serif;max-width:48rem;margin:3rem auto;padding:0 1rem;">
<h1>Hearth — H3 backend running</h1>
<p>The text-loop UI (<code>index.html</code>) hasn't been written yet.
The backend endpoints are live:</p>
<ul>
  <li><code>GET /api/health</code></li>
  <li><code>GET /api/agents</code></li>
  <li><code>GET /api/memory/{being}</code></li>
  <li><code>POST /api/converse</code> (SSE)</li>
</ul>
</body></html>
"""

logger = logging.getLogger("hearth")

# The Steward's standing notes (Stream I): ops/standing_note.py is the ONE parser
# the warm proxy and this converse path share. ops/ goes LAST on the path, so it
# shadows nothing. Fail-open: a module that will not import costs the
# converse-path note, never the Hearth.
sys.path.append(str(REPO_ROOT / "ops"))
try:
    import standing_note as _standing_note_mod  # noqa: E402
    _CONVERSE_NOTES = _standing_note_mod.ConverseNotes(_standing_note_mod.DEFAULT_PATH)
except Exception as _import_error:  # noqa: BLE001
    logger.warning("standing notes off on the converse path (%s)", type(_import_error).__name__)
    _CONVERSE_NOTES = None


def _refresh_converse_notes() -> None:
    """Re-read the Steward's standing-notes file when it changed and log the
    outcome in ONE line (a reason code and counts; never the file's content).
    A WARNING for a file that is malformed, unreadable, or was loaded and has
    disappeared; INFO for a load and for a file that was never there (off by
    design). The ONE place both readers of the file go through — the converse
    turn and /api/health — so each change is logged once, whichever sees it
    first. Synchronous (one stat; a read when the file changed)."""
    outcome = _CONVERSE_NOTES.refresh()
    if outcome is not None:
        bad = _standing_note_mod.outcome_is_bad(outcome)
        logger.log(logging.WARNING if bad else logging.INFO,
                   "standing notes (converse path) %s", outcome)


# How long the two readers above wait for the notes (independent review,
# 2026-10-09). The notes are optional to both — /api/health can answer without
# the field, a turn can go without its note — so neither may hang on a read of
# the file that does not come back (storage that has stopped answering). The
# bounds nest: the reader's own lock wait (ConverseNotes.lock_wait, 1.0s) is the
# shortest, so a caller that is only WAITING behind another's stuck read returns
# by itself inside either bound, and the one thread actually inside the read is
# the only one left out.
_STANDING_NOTES_HEALTH_TIMEOUT_S = 1.5   # the bound of the unresolved-turns read beside it
_STANDING_NOTES_TURN_TIMEOUT_S = 2.0
# At most ONE health read of the notes is ever outstanding: a poll that finds an
# earlier poll's read still out answers null at once and starts no second one
# (each would park one more worker thread for as long as the storage is stuck).
_standing_notes_snapshot_busy = threading.Lock()


# ── Audio cache — adapted from Cantor Voicebox v0.1.0 ──────────────
class AudioCache:
    """Holds raw audio bytes keyed by a hash of the TTS request payload.

    Keeps the most-recently-used CACHE_MAX_ENTRIES around so re-asking
    for the same sentence (e.g., user replays a turn) doesn't re-synth.
    """

    def __init__(self, max_entries: int = 200):
        self.max = max_entries
        self.store: "OrderedDict[str, bytes]" = OrderedDict()

    def get(self, key: str) -> Optional[bytes]:
        if key not in self.store:
            return None
        self.store.move_to_end(key)
        return self.store[key]

    def set(self, key: str, value: bytes) -> None:
        if key in self.store:
            self.store.move_to_end(key)
        self.store[key] = value
        while len(self.store) > self.max:
            self.store.popitem(last=False)

    def __len__(self) -> int:
        return len(self.store)


cache = AudioCache(config.CACHE_MAX_ENTRIES)


# ── TTS/STT helpers — adapted from Cantor Voicebox v0.1.0 ──────────
SEGMENTER = pysbd.Segmenter(language="en", clean=False)


def hash_payload(payload: dict) -> str:
    """Stable short hash for cache keys."""
    canon = json.dumps(payload, sort_keys=True, ensure_ascii=True)
    return hashlib.sha256(canon.encode()).hexdigest()[:32]


# ─── markdown / emoji stripping for TTS ─────────────────────────────────
# Order matters: strip fenced/inline code first, then structural markers,
# then inline emphasis. Don't touch CJK, math, or basic punctuation.

_MD_PATTERNS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"```[\s\S]*?```"), ""),                    # fenced code
    (re.compile(r"`[^`\n]+`"), ""),                         # inline code
    (re.compile(r"!?\[([^\]]*)\]\([^)]+\)"), r"\1"),        # links / images
    (re.compile(r"^\s*#{1,6}\s+", re.MULTILINE), ""),       # ATX headings
    (re.compile(r"^\s*[-*+]\s+", re.MULTILINE), ""),        # bullet markers
    (re.compile(r"^\s*\d+\.\s+", re.MULTILINE), ""),        # numbered list markers
    (re.compile(r"^\s*>\s?", re.MULTILINE), ""),            # blockquote markers
    (re.compile(r"\*\*([^*]+)\*\*"), r"\1"),                # **bold**
    (re.compile(r"(?<!\w)\*([^*\n]+)\*(?!\w)"), r"\1"),     # *italic*
    (re.compile(r"__([^_]+)__"), r"\1"),                    # __bold__
    (re.compile(r"(?<!\w)_([^_\n]+)_(?!\w)"), r"\1"),       # _italic_
    (re.compile(r"~~([^~]+)~~"), r"\1"),                    # ~~strike~~
    (re.compile(r"https?://\S+"), ""),                      # bare URLs
    (re.compile(r"^\s*[-*_]{3,}\s*$", re.MULTILINE), ""),   # horizontal rules
]

# Conservative emoji range — covers most pictographs & dingbats. Leaves
# CJK, math symbols, accents, and basic punctuation alone so non-English
# beings still sound right.
_EMOJI = re.compile(
    "["
    "\U0001F300-\U0001F9FF"   # symbols & pictographs (incl. supplemental)
    "\U0001FA00-\U0001FAFF"   # symbols extension A
    "\U00002600-\U000027BF"   # misc symbols, dingbats
    "\U0001F000-\U0001F02F"   # mahjong / dominos
    "\U0001F100-\U0001F1FF"   # enclosed alphanumeric supplement
    "\u200d"                   # zero-width joiner (used in emoji sequences)
    "\ufe0f"                   # variation selector-16
    "]"
)


def clean_for_tts(text: str) -> str:
    """Strip markdown structure and emoji glyphs so the TTS engine
    doesn't read 'asterisk' or pause weirdly on dingbats."""
    out = text
    for pat, repl in _MD_PATTERNS:
        out = pat.sub(repl, out)
    out = _EMOJI.sub(" ", out)
    out = re.sub(r"[ \t]+", " ", out)
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out.strip()


def strip_system_reminders(text: str) -> str:
    """Remove <system-reminder>…</system-reminder> blocks injected by Letta Code.

    Letta Code prepends one or more <system-reminder>…</system-reminder> blocks
    to every user_message it sends (e.g. the permanent "Permission mode active:
    unrestricted. All tools auto-approved. Bias toward action." block), which
    persist in the Letta server's history. Strip every such block (multi-line,
    DOTALL) plus surrounding whitespace, then trim. Safe no-op when no block is
    present — all other content is left intact.

    Block 3 only      ->  '<system-reminder>Permission mode active: …</system-reminder>\n\nHi'  ->  'Hi'
    All three blocks  ->  '<system-reminder>A</system-reminder>\n<system-reminder>B</system-reminder>\n\nHi'  ->  'Hi'
    No blocks         ->  'Normal user message'  ->  'Normal user message'  (unchanged)
    """
    if "<system-reminder>" not in text:
        return text
    cleaned = re.sub(
        r"<system-reminder>.*?</system-reminder>", "", text, flags=re.DOTALL
    )
    return cleaned.strip()


def split_sentences(text: str) -> list[str]:
    """Sentence segmentation that handles 'Dr.', 'e.g.', 'vs.', etc.

    pysbd is an offline, rule-based segmenter purpose-built for this.
    Far better than (?<=[.!?])\\s+ which Kimi's draft used.
    """
    cleaned = clean_for_tts(text)
    if not cleaned:
        return []
    return [s.strip() for s in SEGMENTER.segment(cleaned) if s.strip()]


# ─── TTS ────────────────────────────────────────────────────────────────
async def tts_synthesize(
    text: str,
    voice: str,
    model: str,
    tts_url: str,
) -> bytes:
    """Synthesize one sentence/chunk via the OpenAI-compatible TTS API.

    Caches by content hash so repeated sentences don't re-synthesize.
    Returns raw audio bytes (WAV from Chatterbox/Piper).
    """
    payload = {"model": model, "input": text, "voice": voice}
    key = hash_payload({"url": tts_url, **payload})

    cached = cache.get(key)
    if cached is not None:
        return cached

    async with httpx.AsyncClient(timeout=120.0) as client:
        try:
            r = await client.post(
                f"{tts_url}/v1/audio/speech",
                json=payload,
                headers={"Content-Type": "application/json"},
            )
            r.raise_for_status()
        except httpx.HTTPStatusError as e:
            # GPT-NEW-011 (§5 error-envelope redaction): the client detail is
            # GENERIC — the upstream status number is fine to surface, but the
            # provider response body is NOT (for TTS it can echo the being's own
            # speech text — a §2.1 leak). Log status + exception TYPE only,
            # never e.response.text (the being's content).
            logger.warning("TTS engine HTTP %s (%s)",
                           e.response.status_code, type(e).__name__)
            raise HTTPException(
                status_code=e.response.status_code,
                detail="the voice service returned an error",
            )
        except httpx.RequestError as e:
            # Raw {e} carries the internal engine URL/host — redact to generic;
            # log the exception TYPE only.
            logger.warning("TTS engine unreachable (%s)", type(e).__name__)
            raise HTTPException(
                status_code=502, detail="the voice service is unreachable",
            )

    cache.set(key, r.content)
    return r.content


# ─── STT ────────────────────────────────────────────────────────────────
async def stt_transcribe(
    audio_bytes: bytes,
    filename: str,
    content_type: str,
    model: str = "medium",
    language: str = "en",
) -> str:
    """Forward an audio blob to Faster-Whisper.

    The Speaches / faster-whisper server accepts WebM, OGG, MP3, WAV,
    and several other formats — it shells out to ffmpeg internally to
    normalize before transcription. So we don't need to convert client-
    side or server-side; we just pass the WebM blob through.
    """
    async with httpx.AsyncClient(timeout=60.0) as client:
        files = {"file": (filename, audio_bytes, content_type)}
        data = {
            "model": model,
            "language": language,
            "response_format": "json",
        }
        try:
            r = await client.post(
                f"{config.STT_URL}/v1/audio/transcriptions",
                files=files,
                data=data,
            )
            r.raise_for_status()
        except httpx.HTTPStatusError as e:
            # GPT-NEW-011 (§5 error-envelope redaction): generic client detail
            # (the upstream status number is fine); never the provider response
            # body. Log status + exception TYPE only.
            logger.warning("STT engine HTTP %s (%s)",
                           e.response.status_code, type(e).__name__)
            raise HTTPException(
                status_code=e.response.status_code,
                detail="the voice service returned an error",
            )
        except httpx.RequestError as e:
            # Raw {e} carries the internal engine URL/host — redact to generic;
            # log the exception TYPE only.
            logger.warning("STT engine unreachable (%s)", type(e).__name__)
            raise HTTPException(
                status_code=502, detail="the voice service is unreachable",
            )

    return r.json().get("text", "").strip()


# --- Env loading ----------------------------------------------------------

def _load_env() -> dict[str, str]:
    """Parse .env.letta line by line. No dotenv dependency."""
    if not ENV_FILE.is_file():
        raise RuntimeError(
            f"missing {ENV_FILE}; copy .env.letta.example and fill in values."
        )
    env: dict[str, str] = {}
    for raw in ENV_FILE.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        env[k.strip()] = v.strip().strip('"').strip("'")
    return env


_env = _load_env()
LETTA_BASE_URL = _env.get("LETTA_BASE_URL", "http://127.0.0.1:8283")
_START_TIME = time.monotonic()

# The vault MOUNT POLICY for this host, declared rather than guessed [Codex P1 #4].
# os.path.ismount(VAULT_ROOT) cannot tell a deliberate plain-directory vault (the
# selective-copy transport, or /mnt/vault -> /data/vault) from an unmounted mount
# point whose root-filesystem underlay happens to hold a beings/ tree — the two
# read identically, and one of them is a shadow house. So the host says which
# topology it means, and every reader (this module's start-up line, /api/health's
# `vault.required`, the Hall's Vault cell, ops/post_restart_smoke.py) grades off
# that one answer. DEFAULT FALSE: a host that says nothing keeps today's
# behaviour exactly. Set HEARTH_VAULT_MOUNT_REQUIRED=1 where a real mount is
# mandatory (ops/Z13_BUILD.md P3.6).
VAULT_MOUNT_REQUIRED = _env.get("HEARTH_VAULT_MOUNT_REQUIRED", "").strip().lower() in {
    "1", "true", "yes", "on",
}

# Raw error diagnostics [OCT-04]. Error responses carry stable text + a ref and
# the routine log one bounded line under that ref — never exception text
# (scripts/error_surface.py). HEARTH_RAW_ERROR_DIAGNOSTICS=1 in .env.letta adds a
# second log line with the raw exception under the same ref: a deliberate
# troubleshooting switch, OFF by default; turn it off again afterwards. When
# .env.letta does not set it, the process environment decides; .env.letta wins.
error_surface.configure_raw_diagnostics(_env.get(error_surface.RAW_DIAGNOSTICS_KNOB))

# Watcher liveness plumbing [INN-01, Wave V]. lifespan stores the two always-on
# watcher tasks here (module-level, not lifespan-locals) so /api/health can detect a
# DEAD watcher via task.done() alongside the module heartbeats. The hands watcher
# stamps its monotonic tick here each loop (the comfy watcher stamps inside
# hearth_comfy). All read-only + fail-open on /api/health.
_comfyui_watcher_task: "asyncio.Task | None" = None
_hands_watcher_task: "asyncio.Task | None" = None
_hands_watcher_last_tick: "float | None" = None
_hands_watcher_started: bool = False

_LETTA_PASSWORD = _env.get("LETTA_SERVER_PASSWORD")
if not _LETTA_PASSWORD:
    raise RuntimeError("LETTA_SERVER_PASSWORD missing from .env.letta")

client: Letta = Letta(base_url=LETTA_BASE_URL, api_key=_LETTA_PASSWORD)

# Per-agent locks. Single-event-loop asyncio: lazy create-if-missing
# is atomic between awaits, so no separate lock-for-locks needed.
_agent_locks: dict[str, asyncio.Lock] = {}


def _get_lock(agent_id: str) -> asyncio.Lock:
    lock = _agent_locks.get(agent_id)
    if lock is None:
        lock = asyncio.Lock()
        _agent_locks[agent_id] = lock
    return lock


# SEC-001: per-run Hands proxy scope. Each live Hands run gets a unique Bearer
# token bound to the ONE agent_id it may reach; the Letta proxy permits a request
# only when its Bearer resolves here to the route's target agent (CALLER-AND-
# TARGET scope) — so run A can't reach agent_B even while B is also active.
# Single event loop: dict set/pop between awaits is atomic (same pattern as
# _agent_locks). Registered just before the cage launches; popped in
# _hands_monitor's finally (and the leak-proof finally in _launch_hands).
_hands_run_tokens: dict[str, str] = {}   # token -> the one agent_id it may reach

# N7 (2026-10-09): token -> the turns Letta ACCEPTED for that run at the Hands
# door (a 2xx answer: the stream opened). Registered (0) with the token, counted
# by the door's turn_taken hook, read once by _hands_monitor when the run ends.
# Accounting outlives revoked authorization while dispatch outcomes are pending.
# A settled run that ends on 0 took no turn: its record
# says `no_turn`, never an ordinary exit. A token with no entry is a run whose
# count is UNKNOWN — never read as zero.
_hands_run_turns: dict[str, int] = {}
_hands_run_pending: dict[str, int] = {}
_hands_run_unknown: set[str] = set()


def _hands_turn_taken(token: str) -> None:
    """The Hands door's turn_taken hook (letta_proxy): one more accepted turn
    for the admitted run that held `token`. A token with no registered run is
    ignored, never stored. Runs on the event loop, like the dicts above."""
    if token in _hands_run_turns:
        _hands_run_turns[token] += 1


def _hands_drop_accounting(token: str) -> None:
    """Drop only settled, revoked accounting; never keep authorization alive."""
    if token not in _hands_run_tokens and not _hands_run_pending.get(token, 0):
        _hands_run_turns.pop(token, None)
        _hands_run_pending.pop(token, None)
        _hands_run_unknown.discard(token)


def _hands_turn_outcome(token: str, outcome: str) -> None:
    """Dispatch accounting only. Durable receipts still govern turn admission."""
    if token not in _hands_run_turns:
        return
    if outcome == "pending":
        _hands_run_pending[token] = _hands_run_pending.get(token, 0) + 1
    else:
        if outcome == "unknown":
            _hands_run_unknown.add(token)
        _hands_run_pending[token] = max(0, _hands_run_pending.get(token, 0) - 1)
        _hands_drop_accounting(token)


# SEC-001: per-BEING launch mutex (distinct from the per-AGENT turn lock above).
# Held only across the launch-critical section (already-active check -> register
# -> Popen -> record write -> monitor create), so two concurrent same-being
# launches can't both pass the already-active guard. Never held during a cage
# run and never wraps an acquire of the per-agent turn lock — no lock-order cycle.
_hands_launch_locks: dict[str, asyncio.Lock] = {}


def _get_launch_lock(being: str) -> asyncio.Lock:
    lock = _hands_launch_locks.get(being)
    if lock is None:
        lock = asyncio.Lock()
        _hands_launch_locks[being] = lock
    return lock


async def _owned_job(name: str, job, *args, lock=None, being=None):
    """P2 fix round 1 (Codex M1): run `job(*args)` on its OWN thread and wait for
    its result. Whatever the job takes — the being's turn lease, an in-flight
    mark — it holds for its whole run and lets go of itself, when it ends: a
    request cancelled while waiting (a shutdown, a deadline) neither stops the
    job nor releases anything early. The job's exception — an HTTPException
    for a refusal included — is re-raised to the waiter.

    Since the pre-move-in close-out (integration review I1) the mechanism is
    scripts/owned_job.py, shared with the Well-Being Center's guarded
    mutations, and it can own the in-process lock too: `lock` is the
    per-agent asyncio lock the caller has ALREADY acquired, handed to the job
    and released on the event loop when the job ends — never when the request
    is cancelled. A cancelled request's answer is not lost: its type (and
    status, for a response) is logged under a reference, never its text;
    `being` is the being's name for that line."""
    return await owned_job.run(name, job, *args, lock=lock, logger=logger,
                               being=being)


# --- Request models -------------------------------------------------------

class ConverseRequest(BaseModel):
    # NAME-keyed (AGENTS.md §2.1): the browser sends the being NAME and the
    # server resolves the Letta agent_id from the manifest. agent_id stays an
    # accepted optional field for compatibility: when both are present they
    # must agree. No Hearth client sends it any more (the Telegram bridge posts
    # by name), and a turn needs the name anyway (Primary Conversation and
    # profile turns 400 without it). Kept, not removed (P2-S11): a test pins
    # the field and an external client may still send it.
    being: str | None = None
    agent_id: str | None = None
    message: str
    conversation: str | None = None
    turn_id: str | None = None
    profile_key: str | None = None
    skip_temporal_gap_note: bool = False
    profile_label: str | None = None
    # IMG-08: filenames ALREADY in this being's Images/ folder that the Steward
    # is sharing with this message. FILENAMES ONLY, and deliberately so — the
    # file itself never enters the conversation. The turn names it in a
    # role:"system" note and the being looks with image_describe, so history
    # stays plain text and portable to any model forever [IMG-09]. Absent or
    # empty = the unchanged text-only path.
    images: list[str] | None = None


class ProfileEnterRequest(BaseModel):
    being: str
    label: str


class MemoryUpdateRequest(BaseModel):
    being: str
    label: str
    value: str
    # Digest of the value the Lounge panel loaded. Optional so an old open
    # page still parses; a save that omits it is refused, never written blind.
    loaded_sha: str | None = None


class ModelUpdateRequest(BaseModel):
    being: str
    model: str
    repair: bool = False
    # O4-05: the Lounge dropdown asks first — when the being holds more than
    # the new model's window, the route changes nothing and answers
    # needs_confirm with the warning; the page confirms and sends again
    # without this flag. Off by default: every other caller is unchanged.
    ask_first: bool = False


class ProfileModelRequest(BaseModel):
    being: str
    label: str
    model: str


# --- Helpers --------------------------------------------------------------

def _resolve_primary(being: str) -> dict:
    """Resolve the manifest-declared primary, retaining raw IDs internally only."""
    try:
        target = being_config.primary_conversation(being)
        cid = being_config.primary_conversation_id(being)
    except being_config.PrimaryConversationUnconfigured:
        raise HTTPException(status_code=409, detail={
            "error": "primary_conversation_unconfigured",
            "message": "This being has no Primary Conversation configured.",
        })
    except being_config.PrimaryConversationMissing:
        raise HTTPException(status_code=409, detail={
            "error": "primary_conversation_missing",
            "message": "This being's configured Primary Conversation is unavailable.",
        })
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="being not found")
    except ValueError:
        raise HTTPException(status_code=400, detail="invalid being config")
    resolved = dict(target)
    resolved["conversation_id"] = cid
    return resolved


def _public_primary(target: dict) -> dict:
    return {k: target.get(k) for k in
            ("mode", "conversation_key", "profile_key", "label")}


def _turn_id(value: str | None) -> str:
    if not value:
        return str(uuid.uuid4())
    try:
        parsed = uuid.UUID(value)
    except (ValueError, AttributeError):
        raise HTTPException(status_code=400, detail="turn_id must be a UUID")
    return str(parsed)


def _turn_request_hash(req: ConverseRequest) -> str:
    body = {
        "message": req.message,
        "images": req.images or [],
        "skip_temporal_gap_note": bool(req.skip_temporal_gap_note),
    }
    return hashlib.sha256(json.dumps(
        body, ensure_ascii=False, sort_keys=True,
        separators=(",", ":")).encode("utf-8")).hexdigest()


def _turn_result_event(*, turn_id: str, status: str, target: dict,
                       final_text: str | None = None,
                       persisted: bool = False) -> dict:
    event = {
        "event_type": "turn_result", "turn_id": turn_id,
        "status": status, "persisted": bool(persisted),
        "conversation": _public_primary(target), "is_complete": True,
        "delta": None, "message_id": None,
    }
    if status == "completed":
        event["canonical_final_text"] = final_text or ""
    return event


def _public_message_key(message_id) -> str | None:
    """P2-S8: the STABLE OPAQUE key a Hearth wire carries in place of a raw
    Letta message id (AGENTS.md §2.1 — raw low-level ids stay off ordinary
    surfaces): the first 16 hex characters of the id's SHA-256. The same id
    always gives the same key, so the Lounge's history rows and its live
    stream still agree on which message is which (its per-message model label
    is keyed on that); the key cannot be turned back into the id. A missing id
    stays None."""
    if not isinstance(message_id, str) or not message_id:
        return None
    return hashlib.sha256(message_id.encode("utf-8")).hexdigest()[:16]


def _reply_steps(messages) -> dict[str, str]:
    """Each reply's opaque row key -> the Letta step that wrote it. Server-side
    only: the step id itself never goes into a row."""
    out: dict[str, str] = {}
    for m in messages:
        sid = conversation_history.reply_step_id(m)
        key = _public_message_key(getattr(m, "id", None))
        if sid and key:
            out[key] = sid
    return out


def _attach_reply_models(page: list[dict], steps: dict[str, str]) -> None:
    """Give each reply row on the page the model handle that answered it, read
    from Letta's step record — `None` when there is none (a moved-in turn) or
    it cannot be read. Only this page's replies are looked up. Synchronous;
    call via asyncio.to_thread."""
    replies = [r for r in page if r.get("role") == "assistant"]
    handles = conversation_history.step_models(
        client, [steps[r["id"]] for r in replies if r.get("id") in steps])
    for r in replies:
        r["model"] = handles.get(steps.get(r.get("id")))


def _wire_event(event: dict) -> dict:
    """P2-S8: a stream event as it may cross to a client — its message_id the
    opaque key. The turn's owner keeps the raw id for its own read-back; only
    this copy reaches the wire."""
    if event.get("message_id") is None:
        return event
    return {**event, "message_id": _public_message_key(event["message_id"])}


def _single_event_response(event: dict) -> StreamingResponse:
    async def _events():
        yield f"data: {json.dumps(event)}\n\n"
    return StreamingResponse(_events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache",
                                      "X-Accel-Buffering": "no"})


class PersistedAssistantUnavailable(RuntimeError):
    """The stream named an assistant row that Letta has not exposed yet."""


# Seven attempts with capped exponential backoff ≈ 3.5s of tolerance. The old
# four-at-100ms gave 0.3s, which is a thin margin for a Letta write to become
# visible on a loaded box — and the failure is asymmetric in the wrong
# direction: the being's reply IS persisted and WILL appear in history, but
# the human is told the turn failed and hears nothing.
PERSISTED_READBACK_ATTEMPTS = 7
PERSISTED_READBACK_RETRY_DELAY_S = 0.1
PERSISTED_READBACK_MAX_DELAY_S = 1.0

# The only two of Letta's thirteen stop reasons (letta_client StopReasonType)
# that mean "the being chose not to speak this turn": it spent the turn on
# tool calls and ended cleanly, or the run hit its step ceiling without ever
# calling send_message. Every other reason — error, llm_api_error,
# invalid_llm_response, invalid_tool_call, max_tokens_exceeded, no_tool_call,
# tool_rule, cancelled, insufficient_credits, requires_approval,
# context_window_overflow_in_system_prompt — is a turn that FAILED to produce
# a reply, and must never be recorded as a completed silent turn.
SILENT_TURN_STOP_REASONS = frozenset({"end_turn", "max_steps"})

# How many RAW conversation rows the read-back asks for. Probed on the
# installed 0.16.8 (2026-09-06): `limit` counts RAW rows — reasoning,
# tool_call and tool_return included — and is applied BEFORE
# include_return_message_types, so this budgets a deep tool loop on top of the
# turn's own assistant rows. One request, constant in history length; the full
# read it fronts costs ceil(raw_rows/100) + 1 requests and puts the whole
# conversation on the wire on EVERY one of the seven attempts.
PERSISTED_READBACK_TAIL_ROWS = 64


def _readback_comparable(text: str) -> str:
    """Whitespace-normalized form used ONLY to decide 'is this the same reply?'.

    Letta may normalize line endings or trailing whitespace on write; that is
    not a difference in what the being said, and an exact `==` would declare
    every single turn uncertain on any model whose provider does it. The
    PERSISTED text is still what gets stored, voiced and replayed — this form
    never leaves the comparison.
    """
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    return "\n".join(line.rstrip() for line in normalized.split("\n")).strip()


def _persisted_assistant_text(agent_id: str, message_ids: list[str], *,
                              mode: str,
                              conversation_id: str | None) -> str:
    """Read exact conversation-scoped assistant rows in first-seen ID order.

    Letta can expose one streamed/persisted ID through `messages.retrieve` as
    the reasoning view of a multi-part message. The visible conversation list
    is the established canonical assistant view, so resolve IDs there instead.

    The rows this turn just wrote are the NEWEST rows, so a bounded tail
    resolves them in one request whatever the length of the conversation. If
    any target ID is missing from that tail — a turn longer than the window,
    or a row not visible yet — fall back to the complete conversation, which
    is exactly the behavior this fronts. The cost of a miss is one extra
    request; it is never a new way to fail.
    """
    def _assistant_rows(rows) -> dict:
        return {
            getattr(row, "id", None): row
            for row in rows
            if getattr(row, "message_type", None) == "assistant_message"
        }

    served_by = "tail"
    by_id = _assistant_rows(conversation_history.recent_visible_tail(
        client, agent_id, mode=mode, conversation_id=conversation_id,
        raw_limit=PERSISTED_READBACK_TAIL_ROWS))
    if any(mid not in by_id for mid in message_ids):
        served_by = "fallback"
        by_id = _assistant_rows(conversation_history.list_visible_messages(
            client, agent_id, mode=mode, conversation_id=conversation_id))
    # Which path served the read-back, never which rows: message IDs are
    # private (AGENTS §2.1) and the being's words are not log material. INFO,
    # not DEBUG: lifespan configures logging at INFO with no override, so a
    # DEBUG line here can never fire in the running service — the live check
    # of 2026-09-06 saw zero of them across two completed turns — and this
    # line is the feature's only signal that the tail is serving rather than
    # quietly falling back on every turn.
    logger.info("persisted read-back served by %s", served_by)
    texts: list[str] = []
    for message_id in message_ids:
        row = by_id.get(message_id)
        if row is None:
            raise PersistedAssistantUnavailable("persisted assistant message unavailable")
        texts.append(conversation_history.message_text(row))
    return "\n\n".join(texts)


def _readback_delay(attempt: int) -> float:
    """Capped exponential backoff between read-back attempts."""
    return min(PERSISTED_READBACK_RETRY_DELAY_S * (2 ** attempt),
               PERSISTED_READBACK_MAX_DELAY_S)


async def _verify_persisted_assistant_text(agent_id: str, target: dict,
                                           message_ids: list[str],
                                           streamed_text: str) -> str:
    """Bounded post-EOF visibility attempts (PERSISTED_READBACK_ATTEMPTS);
    never repeat the model dispatch."""
    for attempt in range(PERSISTED_READBACK_ATTEMPTS):
        try:
            persisted_text = await asyncio.to_thread(
                _persisted_assistant_text, agent_id, message_ids,
                mode=target["mode"],
                conversation_id=target.get("conversation_id"))
        except PersistedAssistantUnavailable:
            if attempt + 1 == PERSISTED_READBACK_ATTEMPTS:
                raise
            await asyncio.sleep(_readback_delay(attempt))
            continue
        if _readback_comparable(persisted_text) == _readback_comparable(streamed_text):
            return persisted_text
        if attempt + 1 == PERSISTED_READBACK_ATTEMPTS:
            raise RuntimeError("persisted assistant reply did not match the stream")
        await asyncio.sleep(_readback_delay(attempt))
    raise PersistedAssistantUnavailable("persisted assistant message unavailable")

def _list_all_agents() -> list[Any]:
    """Return every Letta agent, sorted alphabetically by name.

    Synchronous; call via asyncio.to_thread from async handlers.
    """
    return sorted(
        client.agents.list(),
        key=lambda a: (getattr(a, "name", None) or "").lower(),
    )


def _agent_model_handle(agent_id: str) -> str:
    """The agent's CURRENT chat-model handle, read fresh from Letta (never a
    cache: a WBC swap shows on the next read), or "" if it can't be read.
    Synchronous; call via asyncio.to_thread."""
    try:
        state = client.agents.retrieve(agent_id=agent_id)
        dump = state.model_dump(mode="json") if hasattr(state, "model_dump") else {}
        llm_cfg = dump.get("llm_config") or {}
        return llm_cfg.get("handle") or llm_cfg.get("model") or ""
    except Exception:
        return ""


def _being_model_handle(being: str) -> str:
    """The being's CURRENT chat-model handle, or "" if it can't be read.

    Synchronous; call via asyncio.to_thread. Used by the IMG-08 vision check,
    which treats "" as "cannot see" — so an unreadable model produces an honest
    refusal rather than a picture silently dropped on the way to the provider.
    """
    try:
        return _agent_model_handle(_resolve_agent_id(being))
    except Exception:
        return ""


def _turn_model_handle(agent_id: str, conversation_id: str | None) -> str:
    """The model handle THIS turn runs on: a profile thread's own pinned model
    when it has one (conversations.update(model=…), HEARTH_STATE §6), else the
    agent's. "" when it cannot be read — a caller that keys on the body then
    does nothing. Synchronous; call via asyncio.to_thread."""
    if conversation_id is not None:
        try:
            pinned = getattr(client.conversations.retrieve(conversation_id), "model", None)
        except Exception:
            return ""
        if isinstance(pinned, str) and pinned:
            return pinned
    return _agent_model_handle(agent_id)


# ── A turn for a being whose local model server is not running ──────────────
# Kimi's Q1 (2026-10-11). The Hearth starts no model — the Helm does — and a
# turn for a being whose llama.cpp server was not up was TAKEN anyway: the
# Steward's message went into the being's history, Letta reported that the
# model did not answer ("model_unreachable"), and over Telegram the same turn
# read as "still working on a long turn" after a minute of retries. Nothing
# in that says "start this model on the Helm". These helpers answer before a
# turn is taken, from what the house already knows (scripts/local_body.py):
# the handle is a roster llama.cpp body and its server port and its warm
# proxy's port both REFUSE a connection. A server that answers but is still
# loading weights (GET /health on the server port, 503 "Loading model") is
# refused the same way, with its own words. Everything uncertain passes — an
# API or Ollama model, an alias the roster does not name, a look that timed
# out, any other health answer — so a turn on a model that is up is never
# held. No model is called, started or stopped.
# HEARTH_LOCAL_MODEL_PREFLIGHT=0 switches the look off.
def _local_model_preflight_on() -> bool:
    return os.environ.get("HEARTH_LOCAL_MODEL_PREFLIGHT", "1").strip() != "0"


def _model_display_name(handle: str) -> str:
    """The model's name as the Lounge's menu shows it (model_options.json),
    else the handle without its provider prefix. Never raises."""
    try:
        opts = json.loads((REPO_ROOT / "model_options.json").read_text())
        for grp in opts.values() if isinstance(opts, dict) else []:
            for m in grp if isinstance(grp, list) else []:
                if (isinstance(m, dict) and m.get("value") == handle
                        and isinstance(m.get("label"), str) and m["label"]):
                    return m["label"]
    except Exception:
        pass
    return local_body.alias_of(handle) or str(handle)


def _provider_confirms_local(handle) -> bool:
    """Is Letta's provider for this roster body recorded at THIS machine's
    port for it? The look in local_body.not_serving is at this machine's
    roster ports; a provider re-pointed elsewhere (another machine, another
    port) would be serving while they all refuse. One read of Letta's provider
    list, made only when the look already says "not running"; anything but a
    confirmed row is "cannot tell" and the turn goes on as before — said once
    in the log, since it also means the look is not protecting that body.
    Synchronous. Never raises."""
    try:
        rows = client.get("/v1/providers/", cast_to=object)
    except Exception as e:
        logger.warning("local-model look: Letta's provider list could not be "
                       "read (%s); not refusing", type(e).__name__)
        return False
    if local_body.provider_points_here(handle, rows):
        return True
    logger.warning("local-model look: no local server answers for %s, but "
                   "Letta's provider for it is not recorded at this "
                   "machine's port; not refusing", _model_display_name(handle))
    return False


def _turn_model_down_words(being: str, agent_id: str, target: dict,
                           conversation_id: str | None) -> str | None:
    """The plain refusal for a Lounge / Telegram turn when this turn's local
    model server is provably not running, else None. Three steps, so a turn
    on a model that is up never pays more than a manifest read and one local
    connect: (1) the model the house RECORDED for this turn (a profile's own
    model, else the manifest's runtime.model) is a roster llama.cpp body that
    is not listening; (2) only then, one read of the model Letta holds for
    this turn — a record that has fallen behind the live model refuses
    nothing; (3) and one read of Letta's provider for that body — a provider
    that points anywhere but this machine's own port refuses nothing.
    Synchronous; call via asyncio.to_thread. Never raises."""
    try:
        if not _local_model_preflight_on():
            return None
        if target.get("mode") == "profile":
            prof = next((p for p in being_config.conversation_profiles(being)
                         if p.get("label") == target.get("label")), None)
            recorded = (prof or {}).get("model")
        else:
            runtime = being_config.load(being).get("runtime")
            recorded = runtime.get("model") if isinstance(runtime, dict) else None
        if not local_body.not_serving(recorded):
            return None
        if _turn_model_handle(agent_id, conversation_id) != recorded:
            return None
        if not _provider_confirms_local(recorded):
            return None
        held = _other_local_hold_words(being, recorded)
        if held:
            return held
        return (f"{being}'s model ({_model_display_name(recorded)}) is not "
                "running, so nothing was sent. Start it on the Helm, then "
                "send your message again.")
    except Exception:
        return None


def _turn_model_loading_words(being: str, agent_id: str, target: dict,
                              conversation_id: str | None) -> str | None:
    """The plain refusal when this turn's local model server is up but still
    loading, else None. Same three gates as the not-running look, so a model
    that is serving pays one local health read and no Letta read, and a
    provider pointed elsewhere refuses nothing. Synchronous. Never raises."""
    try:
        if not _local_model_preflight_on():
            return None
        if target.get("mode") == "profile":
            prof = next((p for p in being_config.conversation_profiles(being)
                         if p.get("label") == target.get("label")), None)
            recorded = (prof or {}).get("model")
        else:
            runtime = being_config.load(being).get("runtime")
            recorded = runtime.get("model") if isinstance(runtime, dict) else None
        if not local_body.still_loading(recorded):
            return None
        if _turn_model_handle(agent_id, conversation_id) != recorded:
            return None
        if not _provider_confirms_local(recorded):
            return None
        held = _other_local_hold_words(being, recorded)
        if held:
            return held
        return (f"{being}'s model ({_model_display_name(recorded)}) is "
                "still loading, so nothing was sent. Give it a few minutes, "
                "then send your message again.")
    except Exception:
        return None


def _other_local_hold_words(being, model) -> str | None:
    """The chat-safe refusal when another being's day or Session is already
    on a different local body, else None. A Lounge or Telegram turn must not
    carry that being's name or model. The by-name sentence stays on the
    Steward's care pages. A look that cannot tell returns None, and
    today's sentence stands. Never raises."""
    try:
        conflict = conductor._local_model_conflict(being, {"model": model})
        if not isinstance(conflict, dict):
            return None
        return (
            "This model is not running, and another being's Session or day "
            "is using the local model right now. Stop that on the Sessions "
            "page or the Orchestra page first, or wait for it to finish."
        )
    except Exception:
        return None


def _session_model_down_words(handle) -> str | None:
    """The same look for a Session's FIRST model (the runner switches the
    being onto it before its first turn), else None. Later segments are not
    looked at: with one local model at a time they cannot be up yet."""
    try:
        if not (_local_model_preflight_on() and local_body.not_serving(handle)
                and _provider_confirms_local(handle)):
            return None
        return (f"The Session's first model ({_model_display_name(handle)}) "
                "is not running, so the Session was not started. Start it on "
                "the Helm, then start the Session again.")
    except Exception:
        return None


def _session_model_loading_words(handle) -> str | None:
    """The same loading look for a Session's first model, else None."""
    try:
        if not (_local_model_preflight_on() and local_body.still_loading(handle)
                and _provider_confirms_local(handle)):
            return None
        return (f"The Session's first model ({_model_display_name(handle)}) "
                "is still loading, so the Session was not started. Give it "
                "a few minutes, then start the Session again.")
    except Exception:
        return None


# ── Where a being is, for the phone's status line (GET /api/place) ──────────
# Hearthline knows a being by NAME only and, before the Steward speaks, must
# say which model the being is on, whether it is in the house, who serves it
# and whether a local server is up. The facts are the turn path's own
# (scripts/place_read.py, scripts/local_body.py); this is a READ: no turn
# lock or lease is taken or asked for, nothing is written, no model is
# called. Every outward look ends on the clock, and a look that did not
# answer is "unknown" / None — never an error and never "fine".
_PLACE_MACHINE_LABEL = "Desktop"     # the Steward's word for this machine
_PLACE_LETTA_READ_S = 1.5            # one read of the model Letta holds
_PLACE_LOCAL_LOOK_S = 1.0            # the local server look, all of it
_place_reads_out: set = set()
_place_reads_guard = threading.Lock()


def _place_recorded_model(being: str, target: dict) -> str | None:
    """The model the house RECORDED for the Primary Conversation: a profile
    thread's own model, else the manifest's runtime.model — the same record
    the turn path's look starts from (_turn_model_down_words). None when it
    cannot be read. Synchronous. Never raises."""
    try:
        if target.get("mode") == "profile":
            # By the Primary's unique KEY, never its label: two profiles may
            # share a label, and primary_conversation already resolved the key.
            key = target.get("profile_key")
            prof = next((p for p in being_config.conversation_profiles(being)
                         if key and p.get("key") == key), None)
            recorded = (prof or {}).get("model")
        else:
            runtime = being_config.load(being).get("runtime")
            recorded = runtime.get("model") if isinstance(runtime, dict) else None
        return recorded if isinstance(recorded, str) and recorded else None
    except Exception:
        return None


def _place_provider_points_here(handle) -> bool:
    """_provider_confirms_local without its log lines (the phone asks often):
    one read of Letta's provider list, True only for a row recorded at this
    machine's own port. Synchronous. Never raises."""
    try:
        rows = client.get("/v1/providers/", cast_to=object)
    except Exception:
        return False
    return local_body.provider_points_here(handle, rows)


def _place_local_look(handle) -> tuple[bool, str]:
    """(confirmed here, state) for a roster llama.cpp body. FIRST the one
    question everything else rests on: is Letta's provider for this body
    recorded at this machine's own port? Without a yes nothing is claimed —
    (False, "unknown") — because a body re-pointed at another machine while
    this machine's server still runs would otherwise read as local, here and
    up. Only then the server look (place_read.local_state). Synchronous; the
    caller bounds the whole of it. Never raises."""
    try:
        if _place_provider_points_here(handle) is not True:
            return False, "unknown"
        return True, place_read.local_state(handle, confirm_fn=lambda h: True)
    except Exception:
        return False, "unknown"


async def _place_bounded(key, timeout: float, fn, *args, **kwargs):
    """Run one outward look on a worker thread and wait at most `timeout`
    seconds for it: None when it did not answer in time or raised. The worker
    cannot be interrupted, so while a look for `key` is still out no second
    one is started behind it (None at once) — a phone that asks every few
    seconds cannot pile reads onto a stalled Letta or a silent port."""
    def one():
        with _place_reads_guard:
            if key in _place_reads_out:
                return None
            _place_reads_out.add(key)
        try:
            return fn(*args, **kwargs)
        except Exception:
            return None
        finally:
            with _place_reads_guard:
                _place_reads_out.discard(key)
    try:
        return await asyncio.wait_for(asyncio.to_thread(one), timeout=timeout)
    except Exception:
        return None


def _agent_to_summary(agent: Any) -> dict:
    """Public Lounge summary for ONE agent — NAME-keyed, never the raw Letta
    agent_id (AGENTS.md §2.1). The id stays server-side; the Lounge keys beings
    by name and the server resolves name -> id internally."""
    dump = agent.model_dump(mode="json") if hasattr(agent, "model_dump") else {}
    llm_cfg = dump.get("llm_config") or {}
    emb_cfg = dump.get("embedding_config") or {}
    return {
        "name": getattr(agent, "name", None),
        "chat_model": llm_cfg.get("handle") or llm_cfg.get("model"),
        "embedding_model": emb_cfg.get("embedding_model") or emb_cfg.get("handle"),
    }


def _model_settlement_owed(being, handle) -> bool:
    """True when the being's settings file says a change onto the model it is
    on NOW has not finished settling (runtime.model_pending names that model:
    an interrupted swap, a part that failed, a request cancelled before its
    answer). The Lounge shows its "not settled yet" note and repair action
    from this after a reload or a restart, when it no longer has the answer
    of the switch that left it owed (integration review I4). A boolean only.
    Fail-soft False — a name with no settings file, an unreadable one, an
    unknown model: the listing never fails over it. Sync; call via
    asyncio.to_thread."""
    if not being or not handle:
        return False
    try:
        return model_swap.pending_settlement(being_config.load(being)) == handle
    except Exception:  # noqa: BLE001 — a courtesy flag, never a failure
        return False


def _block_metadata(block: dict) -> dict:
    """Project a full block dict (from _blocks_for) down to METADATA only — no
    value prose. The bulk /api/agents listing must never carry block values
    (AGENTS.md §2.1); the per-being /api/memory care panel keeps the full value.
    """
    return {
        "label": block.get("label"),
        "limit": block.get("limit"),
        "chars_used": block.get("chars_used"),
        "read_only": block.get("read_only", False),
    }


def _being_row(name: str, status: str | None) -> dict:
    """Public /api/beings row — NAME-keyed only, never the raw Letta agent_id
    (AGENTS.md §2.1)."""
    return {"name": name, "archived": status == "archived"}


def _resolve_agent_id(being: str) -> str:
    """Resolve a being NAME -> Letta agent_id via the manifest, the single
    source of truth (AGENTS.md §2.1; reuses being_config.agent_id_for). Raises
    HTTPException(404/400) with a generic, agent_id-free detail on miss. Sync;
    call via asyncio.to_thread — the HTTPException propagates to the handler."""
    try:
        return being_config.agent_id_for(being)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail=f"being not found: {being}")
    except ValueError:
        raise HTTPException(status_code=400, detail=f"invalid being: {being}")
    except KeyError:
        raise HTTPException(status_code=404, detail=f"being not available: {being}")


def _blocks_for(agent_id: str) -> list[dict]:
    blocks = list(client.agents.blocks.list(agent_id=agent_id))
    return [
        {
            "label": getattr(b, "label", None),
            "value": getattr(b, "value", None) or "",
            "limit": getattr(b, "limit", None),
            "chars_used": len(getattr(b, "value", None) or ""),
            "read_only": getattr(b, "read_only", False) or False,
        }
        for b in blocks
    ]


def _archived_agent_ids() -> set[str]:
    """Return the set of Letta agent_ids whose YAML config is status: archived.

    Scans /mnt/vault/beings/*.yaml the same way /api/beings does, skipping
    files that fail being_config.load (malformed/old-schema). Returns an
    empty set if the beings root is missing.

    This mirrors /api/beings: malformed configs are skipped rather than
    treated as archived. Agent IDs are never logged or returned in error
    detail; the set is for membership tests only.
    """
    if not BEINGS_ROOT.is_dir():
        return set()
    archived: set[str] = set()
    for path in sorted(BEINGS_ROOT.glob("*.yaml")):
        try:
            cfg = being_config.load(path.stem)
        except (FileNotFoundError, ValueError):
            continue
        if cfg.get("status") != "archived":
            continue
        agent_id = cfg.get("agent_id")
        if agent_id:
            archived.add(agent_id)
    return archived


def _input_policy_for_agent(agent_id: str) -> dict:
    """Resolve agent_id -> effective large-input policy {mode, threshold, ...}.

    Reverse-scans beings_root/*.yaml (the _archived_agent_ids pattern) for the
    entry whose agent_id matches, reads its `large_input_policy` block (written
    by the Being Manager's gated apply), and resolves it against the global
    default (config.MAX_TURN_CHARS_GUARD_ENABLED + MAX_TURN_CHARS) via the Step-A
    pure helpers.

    WINDOW-AWARE DEFAULT: when the threshold is INHERITED (no explicit per-being
    threshold) AND the being is in block mode, the flat default is re-sized to
    this being's live context window (see _window_scaled_threshold) and
    threshold_source becomes "window-derived" — so a big-window API being clears
    proportionally larger messages while a ~32K local being keeps today's cap.
    An explicit per-being threshold always wins untouched ("per-being"). In
    allow mode no window read happens (the threshold is not enforced), so the
    default-off phase pays no per-turn cost.

    FAIL-SAFE (mandatory): any error, a missing match, or an absent block yields
    the GLOBAL DEFAULT — this never raises, so the converse path can never crash
    or wrongly block on a policy read. The message text is never read here; only
    the policy is resolved. v1 reads the manifest fresh per turn (correct +
    simple); a per-agent cache invalidated on apply is a future optimization."""
    gdefault = _global_input_policy()
    eff = _base_input_policy(agent_id, gdefault)
    # Size the INHERITED default to the being's real window — only when it would
    # actually be enforced (block / route_to_file) and is not a per-being
    # override. Any failure leaves the flat inherited default (never regresses).
    if (eff.get("mode") in ("block", "route_to_file")
            and eff.get("threshold_source") == "inherited"
            and isinstance(eff.get("threshold"), int)
            and not isinstance(eff.get("threshold"), bool)):
        derived = _window_scaled_threshold(agent_id, eff["threshold"])
        if derived is not None:
            eff = {**eff, "threshold": derived,
                   "threshold_source": "window-derived"}
    return eff


def _base_input_policy(agent_id: str, gdefault: dict) -> dict:
    """Manifest-only resolution of the effective policy (no window sizing).

    Reverse-scans beings_root/*.yaml for the matching agent_id; FAIL-SAFE to the
    global default on any error / no match / absent block. Never raises."""
    try:
        if BEINGS_ROOT.is_dir():
            for path in sorted(BEINGS_ROOT.glob("*.yaml")):
                try:
                    cfg = being_config.load(path.stem)
                except (FileNotFoundError, ValueError):
                    continue
                if cfg.get("agent_id") == agent_id:
                    return _effective_input_policy(
                        cfg.get("large_input_policy"), gdefault)
        # No matching being manifest (raw/exploration agent) -> global default.
        return _effective_input_policy(None, gdefault)
    except Exception:
        logger.warning("input-policy resolve failed; using global default")
        return _effective_input_policy(None, gdefault)


# Window-aware sizing of the INHERITED large-input threshold. The flat
# config.MAX_TURN_CHARS is calibrated to a reference 32,768-token window; a
# being's effective cap scales linearly with its REAL context window, so a
# 200K / 1M-token API being clears proportionally larger messages while a ~32K
# local being keeps today's protective cap. The window read is the AGENT-LEVEL
# llm_config.context_window — per-conversation context_window_limit is
# non-functional on 0.16.7 (the same read the manage layer does). The floor
# stops a very small / odd window from collapsing the cap.
_WINDOW_CALIBRATION_TOKENS: int = 32768   # reference window <=> flat MAX_TURN_CHARS
_MIN_WINDOW_THRESHOLD_CHARS: int = 8000   # never size the default below this


def _window_scaled_threshold(agent_id: str, base_threshold: int) -> int | None:
    """Char cap scaled to THIS agent's live context window, or None on any
    failure (caller then keeps the flat inherited default). One agents.retrieve;
    NEVER raises. base_threshold is the flat default mapped to the reference
    32,768-token window — at that window the result equals base_threshold."""
    try:
        state = client.agents.retrieve(agent_id=agent_id)
        llm = getattr(state, "llm_config", None)
        window = getattr(llm, "context_window", None) if llm is not None else None
        if not isinstance(window, int) or isinstance(window, bool) or window <= 0:
            return None
        scaled = window * base_threshold // _WINDOW_CALIBRATION_TOKENS
        return max(_MIN_WINDOW_THRESHOLD_CHARS, scaled)
    except Exception:
        logger.warning("window-derived threshold unavailable; using flat default")
        return None


def _message_too_large_413(char_count: int, limit: int) -> JSONResponse:
    """The shared 413 'message_too_large' reject. Used by block mode AND as the
    route_to_file fallback when the being has no Memory folder to park into
    (orphan/raw agent) or parking fails. The oversized text is never read here;
    only its length is used. Wording is unchanged from the original block path."""
    return JSONResponse(
        status_code=413,
        content={
            "error": "message_too_large",
            "char_count": char_count,
            "limit": limit,
            "message": (
                f"This message is {char_count} characters, over the "
                f"{limit}-character per-message limit. A message "
                f"this large would be kept in the being's history but summarized "
                f"out of their live context — so they would see only a short "
                f"summary, not your full text. Instead, save the text as a file "
                f"in this being's Lattice or Memory folder, then send a short note "
                f"pointing to it; the being can read it at their own pace with "
                f"their file tools. (Or set this being to route-to-file mode to have "
                f"large messages saved to its Memory automatically.)"
            ),
        },
    )


def _park_oversized_to_inbox(being_name: str, text: str) -> str | None:
    """Atomically park `text` as a timestamped received_*.md in the being's
    Memory/inbox/, returning the path RELATIVE to the Memory root (e.g.
    'inbox/received_2026-06-20_193045.md') for the being-facing pointer, or None
    on any failure (caller then falls back to the 413 reject). UTC timestamp; a
    same-second collision gets a short numeric suffix. The parked text is NEVER
    logged or echoed — only the path and size travel onward."""
    try:
        # SEC-003: resolved-root containment — reject a symlinked/escaping home or
        # room BEFORE any write (resolve_within asserts the resolved inbox stays
        # under the being's home; a rigged being raises -> caught below -> None).
        inbox = being_config.resolve_within(being_name, "Memory", "inbox")
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d_%H%M%S")
        # GPT-NEW-006: a UNIQUE, non-reusable destination name — two same-second
        # oversized turns can never collide (the old received_<stamp>.md + racy
        # `while candidate.exists()` loop was a TOCTOU: two turns could resolve
        # the same free name, then one overwrote the other). A random suffix can't
        # collide, so no exists() loop is needed. SEC-003 resolve_within
        # containment above is unchanged; the temp is already unique (GPT-NEW-005).
        candidate = inbox / f"received_{stamp}_{secrets.token_hex(4)}.md"
        being_config.atomic_write_text(candidate, text)
        return f"inbox/{candidate.name}"
    except Exception:
        logger.warning("route_to_file parking failed; falling back to 413 reject")
        return None


HANDS_LABEL_MAX = 120
HANDS_STAMP_MAX = 64


def _hands_note_text(value, limit: int) -> str:
    """A note field as one short line of text; anything that is not text is
    left out, and long text is cut at `limit`."""
    if not isinstance(value, str):
        return ""
    return " ".join(value[:limit * 4].split())[:limit]


def _write_hands_inbox_note(being: str, run_id: str, record: dict) -> str | None:
    """Drop a short, being-facing run-completion note into the being's
    Memory/inbox/ as hands_<run_id>.md, returning the path RELATIVE to the Memory
    root (e.g. 'inbox/hands_20260621T183045Z-ab12cd34.md') or None on any failure.
    Mirrors _park_oversized_to_inbox: ensure-dir, atomic write, return-path-or-None,
    NEVER raises. METADATA ONLY — the note carries no direction text, no run output,
    no return-code number, and no agent_id; only the finish, the being's own label
    (if any), a clean/not-clean status line, and the started/ended timestamps.
    N7: a settled zero is `no_turn`; a pending or ambiguous dispatched turn
    is error/unknown. The note never mistakes uncertainty for no work."""
    try:
        # A run can finish before any route_to_file ever created inbox/, so make
        # sure it exists (atomic_write_text also creates parents — belt + braces).
        # SEC-003: resolve+contain the inbox BEFORE mkdir (never create through a
        # symlinked home/room); a rigged being raises -> caught below -> None.
        inbox = being_config.resolve_within(being, "Memory", "inbox")
        inbox.mkdir(parents=True, exist_ok=True)
        clean = (record.get("status") == "exited"
                 and record.get("return_code") == 0)
        title = "# Your Hands session has finished"
        request_statuses = {
            "request_disabled": "Hands is switched off for your home.",
            "request_ineligible": "Hands is not available for your home right now.",
            "request_preflight_failed": "The Hands startup checks did not pass.",
            "request_io_error": "Hands could not prepare its files.",
            "request_launch_failed": "Hands could not start.",
            "request_unknown": "Hands could not find your home.",
            "request_no_agent_id": "Hands could not find your connection to the home.",
            "request_too_long": "Your Hands request was too long.",
            "request_invalid": "Your Hands request could not be read.",
            "request_expired": "Your Hands request expired before a session could start.",
            "request_rejected": "Hands could not accept your request.",
        }
        if record.get("status") in request_statuses:
            title = "# Your Hands session did not start"
            summary = (request_statuses[record["status"]]
                       + " No session is coming from this request. You can ask "
                       "again or tell the Steward.")
        elif record.get("status") == "interrupted":
            title = "# Your Hands session was interrupted"
            summary = ("Your Hands session ended without a completion record. "
                       "The home found this after starting again. Check your "
                       "Chamber for partial work. A turn already sent may still "
                       "be finishing; the Steward can check before you try again.")
        elif record.get("status") == "no_turn":
            title = "# Your Hands session did not run"
            summary = ("Your Hands session did not run. No accepted turn was "
                       "recorded before the client ended. Check your Chamber "
                       "for startup files or partial work it may have left. "
                       "You can ask "
                       "for Hands again whenever you like; your Steward can "
                       "see what happened in the Well-Being Center.")
        elif record.get("status") == "error" and record.get("turns") is None:
            title = "# Your Hands session's outcome could not be confirmed"
            summary = ("Your Hands session's turn outcome could not be confirmed. "
                       "Work may still have run after the client ended. Check your "
                       "Chamber for partial work; your Steward can check what "
                       "happened before you try again.")
        elif clean:
            summary = ("Your Hands session completed. Whatever it made or "
                       "changed is in your Chamber — have a look there to see "
                       "what your hands did.")
        else:
            summary = ("Your Hands session did not complete cleanly — it may "
                       "have been stopped or run into a problem. Check your "
                       "Chamber for any partial work it left behind.")
        # Whatever a request file or an old record carried, only short plain
        # text reaches the note: no non-text label, one line, label capped,
        # timestamps capped. A malformed record still gets the fixed wording.
        from hands_cage import BUDGET_NOTES
        reason = record.get("termination_reason")
        if reason == "isolation" and record.get("status") == "no_turn":
            # The run never started: say that and nothing else. The usual
            # paragraph for a run that took no turn sends the being to look
            # for partial work, and there is none.
            title = "# Your Hands session did not run"
            summary = BUDGET_NOTES["isolation"]
        elif isinstance(reason, str) and reason in BUDGET_NOTES:
            summary += " " + BUDGET_NOTES[reason]
        label = _hands_note_text(record.get("label"), HANDS_LABEL_MAX)
        lines = [title, "", summary, ""]
        if label:
            lines.append(f"- Label: {label}")
        lines.append(f"- Started: {_hands_note_text(record.get('started_at'), HANDS_STAMP_MAX) or None}")
        lines.append(f"- Ended: {_hands_note_text(record.get('ended_at'), HANDS_STAMP_MAX) or None}")
        lines.append("")
        lines.append("You can read this whenever you like — nothing is waiting "
                     "on you.")
        content = "\n".join(lines) + "\n"
        path = inbox / f"hands_{run_id}.md"
        being_config.atomic_write_text(path, content)
        return f"inbox/{path.name}"
    except Exception:
        logger.warning("hands inbox note write failed for %s", being)
        return None


# OBS-001: the previous turn's context occupancy per agent (usage_statistics
# context_tokens, falling back to prompt_tokens — the Lounge meter's own
# recipe), captured opportunistically off the SSE stream so the NEXT turn's
# weather check can use the meter-accurate fill numerator instead of the rough
# rows estimate. In-memory only (counts keyed by agent_id, never persisted,
# never logged); bounded by the handful of local agents; lost on restart by
# design (the check then falls back to the estimate for one turn).
_LAST_CONTEXT_TOKENS: dict[str, int] = {}
# W2: last count retrieved by an eligible main-thread weather check. A drop
# forces one stored-history read even below the fill gate. No per-turn disk
# write; lost on restart. Manual compaction uses a durable sidecar flag instead.
_LAST_CONTEXT_COUNTS: dict[str, int] = {}


def _weather_state_path(being_name: str) -> Path:
    """On-disk path for a being's context-weather crossing state. Lives under
    Steward/ for the same reasons as manage_router's threshold-prompts file:
    server-private (never a room the being reads) and probe-teardown safe (the
    Steward/ dir is drained generically on teardown). SEC-003: resolve_within
    asserts containment BEFORE any write. The path never crosses into a
    response, an error, or a log line."""
    return being_config.resolve_within(
        being_name, "Steward", "context_weather_state.json")


def _weather_state_load(being_name: str) -> dict:
    """Read the sidecar crossing state. FAIL-OPEN: {} on absence, unreadable
    JSON, or a non-dict payload — a corrupt sidecar re-baselines quietly (one
    extra silent turn) rather than ever costing the turn."""
    try:
        path = _weather_state_path(being_name)
        if not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _weather_state_save(being_name: str, state: dict) -> None:
    """Atomically persist the sidecar crossing state (counts/booleans/zone
    labels/ISO stamps ONLY — assess() builds it from an allowlisted schema;
    no content, no IDs). atomic_write_text = temp + os.replace, creates
    parents. Never raises — a failed save just means the same material change
    may announce once more later, which is the safe direction."""
    try:
        path = _weather_state_path(being_name)
        being_config.atomic_write_text(
            path, json.dumps(state, indent=2, sort_keys=True) + "\n")
    except Exception:
        logger.warning("context weather state save failed for %s", being_name)


def _weather_file_write(being_name: str, content: str) -> None:
    """Optional dark Tier-3 writer: refresh the being-readable weather card at
    Memory/orientation/92_context_weather.md (fixed path beside the kit's
    generated 90/91 — the established server-side Memory-writer precedent:
    route_to_file parking, Hands notes). Content comes from
    context_weather.render_weather_file — counts/zones/stamps only. SEC-003
    containment before write; atomic; never raises. Gated by
    config.CONTEXT_WEATHER_FILE_ENABLED (ships False; flip after the live
    smoke). The companion consultation TOOL is deliberately unbuilt —
    deferred to resident co-design."""
    try:
        path = being_config.resolve_within(
            being_name, "Memory", "orientation", "92_context_weather.md")
        being_config.atomic_write_text(path, content)
    except Exception:
        logger.warning("context weather file write failed for %s", being_name)


def _almanac_state_path(being_name: str) -> Path:
    """On-disk path for a being's almanac fire-once latch (WILD-04). Lives
    under Steward/ beside its sidecar siblings; the DAY RUNNER shares this
    exact file (day_runtime._almanac_line), so an occasion is announced once
    per date across surfaces. SEC-003 containment via resolve_within."""
    return being_config.resolve_within(
        being_name, "Steward", "almanac_state.json")


def _almanac_state_load(being_name: str) -> dict:
    """Read the almanac latch. FAIL-OPEN: {} on absence/corruption — the
    worst case is one occasion announced once more, the safe direction."""
    try:
        path = _almanac_state_path(being_name)
        if not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _almanac_state_save(being_name: str, state: dict) -> None:
    """Atomically persist the almanac latch (a date string + fired labels
    only — compute_almanac_note builds it). Never raises."""
    try:
        path = _almanac_state_path(being_name)
        being_config.atomic_write_text(
            path, json.dumps(state, indent=2, sort_keys=True) + "\n")
    except Exception:
        logger.warning("almanac state save failed for %s", being_name)


def _inbox_state_path(being_name: str) -> Path:
    """On-disk path for a being's inbox-doorbell seen-set (INN-04). Lives under
    Steward/ beside the context-weather sidecar for the same reasons:
    server-private (never a room the being reads) and probe-teardown safe.
    SEC-003: resolve_within asserts containment BEFORE any write. The path
    never crosses into a response, an error, or a log line."""
    return being_config.resolve_within(
        being_name, "Steward", "inbox_state.json")


def _inbox_state_load(being_name: str) -> dict:
    """Read the doorbell seen-set. FAIL-OPEN: {} on absence, unreadable JSON,
    or a non-dict payload — a corrupt sidecar means one already-announced
    inbox may announce once more, the safe direction (a doorbell rung twice
    beats a delivery never mentioned)."""
    try:
        path = _inbox_state_path(being_name)
        if not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _inbox_state_save(being_name: str, state: dict) -> None:
    """Atomically persist the doorbell seen-set (inbox-relative FILENAMES +
    ISO stamps ONLY — inbox_note.assess builds it; no content, no IDs).
    Never raises — a failed save just means the same arrivals may announce
    once more later, the safe direction."""
    try:
        path = _inbox_state_path(being_name)
        being_config.atomic_write_text(
            path, json.dumps(state, indent=2, sort_keys=True) + "\n")
    except Exception:
        logger.warning("inbox doorbell state save failed for %s", being_name)


# HR-002: sentinel distinguishing "the manifest scan itself FAILED" from "the
# scan completed and no manifest matched" (None). A completed no-match is the
# proven-orphan case (no being manifest -> no autonomous day/Session can hold
# the lease -> lease-free dispatch is safe, the recorded carve-out). A failed
# scan proves nothing: the agent may map to a registered being whose day is
# mid-turn, so the lease site must FAIL CLOSED on this value (AGENTS §2.5).
_RESOLVE_FAILED = object()


def _being_name_for_agent(agent_id: str):
    """Reverse-resolve a Letta agent_id -> being NAME by scanning beings_root
    manifests (the _archived_agent_ids / _input_policy_for_agent pattern). Used
    ONLY to key the Orchestra turn-lease + Steward floor for a Lounge turn.
    Tri-state [HR-002]: the NAME on a match; None ONLY when the scan COMPLETED
    with no match (proven orphan — converse proceeds lease-free, the recorded
    carve-out); _RESOLVE_FAILED when the scan itself errored — the caller must
    not treat that as "no being" (the lease site fails closed on it, the §2.5
    invariant; a single unreadable manifest is still skipped as before).
    Never logs the agent_id."""
    try:
        if BEINGS_ROOT.is_dir():
            for path in sorted(BEINGS_ROOT.glob("*.yaml")):
                try:
                    cfg = being_config.load(path.stem)
                except (FileNotFoundError, ValueError):
                    continue
                if cfg.get("agent_id") == agent_id:
                    return path.stem
    except Exception:
        logger.warning("being-name resolve FAILED; caller decides "
                       "(the converse lease site fails closed)")
        return _RESOLVE_FAILED
    return None


def _get_profile(profile_key: str | None) -> dict | None:
    """Return the voice profile for profile_key, or None if absent/unknown."""
    if not profile_key:
        return None
    return next((p for p in config.PROFILES if p["key"] == profile_key), None)


# ── Health probes — parallel, short timeouts (P3.1 brief: <500ms target) ──
async def _probe_url(url: str, timeout_s: float = 1.5) -> bool:
    """Quick reachability probe — any HTTP response counts as 'up'.

    Connect/read/timeout errors mean the server is unreachable; a 404 or
    405 means the server is alive and serving HTTP, which is all health
    needs to know.
    """
    if not url:
        return False
    try:
        async with httpx.AsyncClient(timeout=timeout_s) as c:
            await c.get(f"{url.rstrip('/')}/v1/models")
        return True
    except httpx.RequestError:
        return False


# BUG-11 (FIXW8): bound the Letta probe's WALL CLOCK. The STT/TTS probes cap at
# 1.5s (_probe_url), but this one used the letta-client SDK's 60s default — so a
# Letta that accepts TCP but stalls (DB wedge, zombie-run pileup) blocked EVERY
# /api/health for ~60s, and the 60s-polling Lounge indicator stacked more probes
# on top, exactly when the operator most needs the surface. 2.0s sits just above
# the voice cap (agents.list is the heavier call) and well under the health budget.
_LETTA_PROBE_TIMEOUT_S = 2.0


async def _probe_letta() -> tuple[bool, int]:
    """Reachability + agent count, wall-clock-bounded [deep-scan BUG-11].

    asyncio.wait_for bounds the AWAIT at _LETTA_PROBE_TIMEOUT_S. It cancels the
    await, NOT the worker thread: on a stall the abandoned agents.list() keeps
    running in the thread pool and its result is discarded when it finally
    returns — a deliberate, bounded trade (a fast, honest health answer now over
    a 60s hang). A timeout is logged DISTINCTLY from a plain connection refusal
    so the server log carries the real diagnosis (stalled vs. down); the refusal
    path stays quiet (already visible as letta_reachable:false, and health polls
    every 60s — logging every refusal would spam).
    """
    try:
        agents = await asyncio.wait_for(
            asyncio.to_thread(lambda: list(client.agents.list())),
            timeout=_LETTA_PROBE_TIMEOUT_S,
        )
        return True, len(agents)
    except asyncio.TimeoutError:
        logger.warning(
            "health: Letta probe exceeded %.1fs — reporting unreachable; the "
            "server is accepting connections but not responding in time (a "
            "wedged DB or zombie-run pileup looks like this, not a plain "
            "connection refusal)", _LETTA_PROBE_TIMEOUT_S)
        return False, 0
    except Exception:
        return False, 0


async def _probe_stt() -> bool:
    return await _probe_url(config.STT_URL)


async def _probe_tts() -> bool:
    """Any configured TTS endpoint responding counts as 'up'."""
    urls = {p.get("tts_url") for p in config.PROFILES if p.get("tts_url")}
    if not urls:
        return False
    results = await asyncio.gather(*(_probe_url(u) for u in urls))
    return any(results)


async def _probe_embedding_door() -> dict:
    """Embedding readiness, bounded to 1.5 seconds for the entire HTTP read."""
    result = {"reachable": False, "status": None}
    try:
        async with asyncio.timeout(1.5):
            from provisioner import EMBEDDING_ENDPOINT

            async with httpx.AsyncClient(timeout=1.5, trust_env=False) as c:
                r = await c.get(EMBEDDING_ENDPOINT.rstrip("/") + "/health")
                result["reachable"] = True
                r.raise_for_status()
                status = r.json().get("status")
                if status in ("ok", "degraded"):
                    result["status"] = status
    except Exception:
        pass
    return result


# --- App -----------------------------------------------------------------

@asynccontextmanager
async def lifespan(app: FastAPI):
    global _comfyui_watcher_task, _hands_watcher_task, _reconcile_armed
    global _reconcile_sweeper_task, _sleeptime_reconcile_task
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
    logger.info("Hearth starting on %s:%d", HEARTH_HOST, HEARTH_PORT)
    try:
        cutoff = time.time() - max(1, TURN_RETENTION_DAYS) * 86400
        await asyncio.to_thread(_turn_store().cleanup, terminal_before=cutoff)
    except Exception as e:
        logger.warning("turn store initialization/cleanup failed (%s)", type(e).__name__)
    # OCT-02: a previous Hearth process may have died mid-turn. Claims it made
    # but never sent are dropped (their turn ids stay replayable); turns it DID
    # send are unresolved and refused on every surface until reconciled from
    # Letta's run evidence — woken here, in the background, never blocking start.
    _reconcile_armed = True
    try:
        dropped = await asyncio.to_thread(_drop_orphaned_claims)
        await asyncio.to_thread(_turn_store().abandon_orphaned_mutations)
        if dropped:
            logger.info("turn store: dropped %d claim(s) a previous process never "
                        "sent", dropped)
        pending = await asyncio.to_thread(_turn_store().unresolved_counts)
        if pending:
            logger.warning("turn store: %d being(s) have a turn whose remote run "
                           "outlived the previous Hearth process — reconciling "
                           "with Letta before they take new work: %s",
                           len(pending), sorted(pending))
        for name in pending:
            _kick_reconcile(name)
    except Exception as e:
        logger.warning("turn reconcile at start skipped (%s)", type(e).__name__)
    # Stream J (R04): a Sleeptime setup a previous process never finished keeps
    # its being paused; settle it from Letta's state in the background.
    _sleeptime_reconcile_task = asyncio.create_task(_sleeptime_reconcile_at_start())
    _reconcile_sweeper_task = asyncio.create_task(_reconcile_sweeper())
    try:
        await asyncio.to_thread(lambda: list(client.agents.list()))
        logger.info("letta reachable at %s", LETTA_BASE_URL)
    except Exception as e:
        # OCT-04: the type only — an SDK error's text can quote response data.
        logger.warning(
            "letta unreachable at %s (%s) — /api/health will report",
            LETTA_BASE_URL, type(e).__name__,
        )
    # INSTRUMENTS-02 / K5: one loud line when the vault tree is not where every
    # path constant expects it. Read-only, never fatal: the readers that hang off
    # BEINGS_ROOT return [] rather than raising (see _facade_being_names), so a
    # half-built /mnt/vault presents as a healthy EMPTY house with no signal
    # anywhere. That is misleading, not destructive — Charter §6 says instrument
    # it, don't gate on it, so /api/converse is untouched and the same two
    # booleans ride out on /api/health for the Hall's Vault cell. The decision
    # (and its wording) lives in _vault_warning_line so it is testable without
    # booting the lifespan; it grades on beings_root alone.
    _vault_line = _vault_warning_line(_vault_snapshot())
    if _vault_line:
        logger.warning("%s", _vault_line)

    _comfyui_watcher_task = asyncio.create_task(comfyui_watcher(BEINGS_ROOT))
    logger.info("comfyui watcher: task started")
    await _hands_recover_interrupted(BEINGS_ROOT)
    _hands_watcher_task = asyncio.create_task(hands_request_watcher(BEINGS_ROOT))
    logger.info("hands watcher: task started")

    # BUG-03 (FIXW3): serve the Letta proxy (`proxy_app`, defined below) on its
    # OWN dedicated loopback port, in THIS process (so it shares the per-agent
    # lock with /api/converse — the "one front door" invariant). The cage bridge
    # points ONLY at this port, so a caged run reaches /v1 and never the private
    # /api app on HEARTH_PORT. FAIL-CLOSED + LOUD: if the port can't bind we log
    # an error and start NO listener — nothing answers on HANDS_PROXY_PORT, so
    # manage_router._hands_proxy_reachable() is False, Hands readiness fails, and
    # no caged run launches against a dead door (Lounge/API on HEARTH_PORT stay
    # up). Bind eagerly (deterministic, no race) and hand the socket to uvicorn.
    import uvicorn
    _proxy_server = None
    _proxy_task = None
    _proxy_sock = None
    try:
        _proxy_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        _proxy_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        _proxy_sock.bind((HEARTH_HOST, HANDS_PROXY_PORT))
        _proxy_sock.listen(128)
    except OSError as e:
        if _proxy_sock is not None:
            _proxy_sock.close()
        _proxy_sock = None
        logger.error(
            "FATAL(Hands): Letta proxy could NOT bind %s:%d (%s) — the Hands "
            "cage door is DOWN; Hands readiness will fail and no caged run will "
            "start until this is resolved (Lounge/API on %d are unaffected).",
            HEARTH_HOST, HANDS_PROXY_PORT, error_surface.brief(e), HEARTH_PORT)
    if _proxy_sock is not None:
        # The MAIN server owns process signals; the proxy's server captures
        # none (_subordinate_server) and is stopped by the shutdown below.
        try:
            _proxy_server = _subordinate_server(uvicorn, uvicorn.Config(
                proxy_app, **PROXY_UVICORN_KWARGS,
                timeout_graceful_shutdown=HANDS_PROXY_DRAIN_SECONDS))
            _proxy_task = asyncio.create_task(
                _proxy_server.serve(sockets=[_proxy_sock]))
        except BaseException:
            # The socket is bound and listening and nothing has taken it over
            # (serve() closes it only once it runs). Release it, then fail
            # exactly as before: the error goes up and start-up fails loudly.
            try:
                _proxy_sock.close()
            except Exception:  # noqa: BLE001 — teardown
                pass
            raise

        def _proxy_died(t: asyncio.Task) -> None:
            if not t.cancelled() and t.exception() is not None:
                # OCT-04: named by a bounded line under a ref (type + a
                # file:line stack), never by the exception's repr.
                ref = error_surface.new_ref()
                logger.error("letta proxy: server task ended unexpectedly "
                             "[ref=%s] — the Hands cage door is DOWN", ref)
                error_surface.log_error(logger, ref, t.exception(),
                                        stage="hands_proxy")
        _proxy_task.add_done_callback(_proxy_died)
        logger.info("letta proxy: serving /v1 on %s:%d (the Hands cage door)",
                    HEARTH_HOST, HANDS_PROXY_PORT)

    # The façade's bridge door: `facade_bridge_app` (defined below — /openai/v1
    # and nothing else), in THIS process so it calls the same converse() and
    # inherits the same lock and lease. FAIL-CLOSED + LOUD, like the Hands
    # door: no token => no listener at all; an address the rule refuses or a
    # bind that fails => one error line, no listener, and the Hearth app and
    # the Hands door are unaffected. /api/health reports the state.
    _bridge_server = None
    _bridge_task = None
    _bridge_state, _bridge_sock, _bridge_reason = openai_facade.open_bridge_door(
        tokens_configured=_facade_tokens_usable(),
        host=FACADE_BRIDGE_HOST, port=FACADE_BRIDGE_PORT)
    _facade_bridge_status.update(state=_bridge_state, reason=_bridge_reason)
    if _bridge_state == openai_facade.BRIDGE_OFF_NO_TOKEN:
        logger.info("openai façade bridge door: off (no façade token is "
                    "configured) — nothing listens on %s:%s",
                    FACADE_BRIDGE_HOST, FACADE_BRIDGE_PORT)
    elif _bridge_sock is None:
        logger.error(
            "openai façade bridge door: NOT listening on %s:%s — %s (%s). No "
            "container can reach the façade until this is resolved; the "
            "Hearth app on %d and the Hands door are unaffected.",
            FACADE_BRIDGE_HOST, FACADE_BRIDGE_PORT,
            ("the address was refused"
             if _bridge_state == openai_facade.BRIDGE_OFF_ADDRESS_REFUSED
             else "the bind failed"),
            _bridge_reason, HEARTH_PORT)
    else:
        try:
            _bridge_server = _facade_bridge_server(uvicorn, facade_bridge_app)
            _bridge_task = asyncio.create_task(
                _bridge_server.serve(sockets=[_bridge_sock]))
        except Exception as e:
            # The socket is open and nothing will ever serve it: close it, say
            # so, and carry on without the door.
            _bridge_server = None
            _bridge_task = None
            try:
                _bridge_sock.close()
            except Exception:  # noqa: BLE001 — teardown
                pass
            _facade_bridge_status.update(
                state=openai_facade.BRIDGE_DOWN,
                reason="the server could not be started")
            ref = error_surface.new_ref()
            logger.error("openai façade bridge door: its server could not be "
                         "started [ref=%s] — the door is DOWN; the Hearth app "
                         "and the Hands door are unaffected", ref)
            error_surface.log_error(logger, ref, e, stage="facade_bridge")
    if _bridge_task is not None:

        def _bridge_ended(t: asyncio.Task) -> None:
            # Whatever ended it, nothing listens any more: say so on health.
            _facade_bridge_status.update(
                state=openai_facade.BRIDGE_DOWN, reason="the server task ended")
            if not t.cancelled() and t.exception() is not None:
                ref = error_surface.new_ref()
                logger.error("openai façade bridge door: server task ended "
                             "unexpectedly [ref=%s] — the door is DOWN", ref)
                error_surface.log_error(logger, ref, t.exception(),
                                        stage="facade_bridge")
        _bridge_task.add_done_callback(_bridge_ended)
        logger.info("openai façade bridge door: serving /openai/v1 only on "
                    "%s:%s (a docker bridge address)",
                    FACADE_BRIDGE_HOST, FACADE_BRIDGE_PORT)

    try:
        yield
    finally:
        _reconcile_armed = False
        if _reconcile_sweeper_task is not None:
            _reconcile_sweeper_task.cancel()
        for _task in list(_reconcile_tasks.values()):
            _task.cancel()
        await asyncio.gather(*_reconcile_tasks.values(),
                             *([_reconcile_sweeper_task]
                               if _reconcile_sweeper_task is not None else []),
                             return_exceptions=True)
        if _proxy_server is not None:
            _proxy_server.should_exit = True
        if _bridge_server is not None:
            _bridge_server.should_exit = True
        _comfyui_watcher_task.cancel()
        _hands_watcher_task.cancel()
        await asyncio.gather(
            _comfyui_watcher_task, _hands_watcher_task, return_exceptions=True)
        # should_exit was set on both above, so their drains run side by
        # side: each drains for at most its own DRAIN seconds (uvicorn then
        # cancels what is still open — on the Hands door, a caged run's
        # stream), then runs its app's shutdown handlers. A server is
        # cancelled only if it is still alive after its whole budget: the
        # Hands door's includes the plain-write wait (_hands_stop_wait).
        # The two are waited for TOGETHER, so each door's deadline is counted
        # from this one moment and neither waits behind the other.
        _door_stops = []
        if _proxy_task is not None:
            _door_stops.append(_stop_subordinate(
                _proxy_task, "letta proxy", _hands_stop_wait(), _proxy_server))
        if _bridge_task is not None:
            _door_stops.append(_stop_subordinate(
                _bridge_task, "openai façade bridge door",
                FACADE_BRIDGE_DRAIN_SECONDS + FACADE_BRIDGE_STOP_GRACE_SECONDS,
                _bridge_server))
        # return_exceptions: one stop raising must neither leave the other
        # un-joined nor skip owned_job.shutdown() below.
        for _stop_result in await asyncio.gather(*_door_stops,
                                                 return_exceptions=True):
            if isinstance(_stop_result, BaseException):
                logger.error("a door's stop raised (%s) — going on with the "
                             "rest of the stop", type(_stop_result).__name__)
        logger.info("comfyui watcher: task stopped")
        logger.info("hands watcher: task stopped")
        # Owned workers outlive cancelled requests. A queued release must be
        # acknowledged here before the serving loop can discard it on close.
        await owned_job.shutdown()


app = FastAPI(title="Hearth", version="0.1-h4", lifespan=lifespan)


@app.exception_handler(file_lock.LockUnavailable)
async def _lock_unavailable_handler(request: Request,
                                    exc: file_lock.LockUnavailable) -> JSONResponse:
    """R2-004: a fail-closed config lock refused — a manifest / program.json /
    session_control writer could not take its lock (a wedged holder, or a
    same-process re-entry). Map it to a truthful, retryable 409 the Steward can
    act on — NEVER an opaque 500, and never a partial write (strict mode leaves
    the target byte-unchanged). The specific target is logged server-side only;
    the client message stays stable and generic (names aren't secret, but keep the
    error surface uniform — cf. ERR-A). This is the app-wide backstop for every
    include_router()'d surface (manage / orchestra / transporter / ops / mailbox);
    the non-HTTP daemons (Conductor, day-runner, run_session) catch LockUnavailable
    at their own call sites and continue rather than surface it here.
    OCT-04: the line names the route TEMPLATE, never the concrete path (a
    dynamic route's path carries a file name); the lock's own message is the
    Hearth's (a lock-file name, a type, a timeout)."""
    logger.warning("lock unavailable on %s %s: %s", request.method,
                   error_surface.route_template(getattr(request, "scope", None)),
                   exc)
    return JSONResponse(
        status_code=409,
        content={"error": "busy",
                 "detail": ("Something else is writing this being's settings right "
                            "now — please try again in a moment.")},
    )


from fastapi.exceptions import RequestValidationError  # noqa: E402 — OCT-04 review


async def _request_validation_handler(request: Request,
                                      exc: RequestValidationError) -> JSONResponse:
    """OCT-04 review (round 2): FastAPI's default 422 echoes exc.errors() —
    Pydantic's `input` is the rejected value, or the WHOLE body for a missing
    field (a malformed memory save would echo the block text). Keep the 422;
    answer fixed text naming only plain-identifier field locations + a ref; log
    one bounded line; the errors themselves only on the opt-in raw line."""
    detail, fields = error_surface.request_validation_detail(
        logger, exc.errors(), method=request.method,
        route=error_surface.route_template(request.scope))
    return JSONResponse(status_code=422,
                        content={"detail": detail, "fields": fields})


app.add_exception_handler(RequestValidationError, _request_validation_handler)

# OCT-04 review: the last line of the error surface. Any exception a route did
# not catch answers the stable 500 + ref with one bounded log line and is NOT
# re-raised — so neither Starlette nor uvicorn writes its traceback (which ends
# in the exception's own text) to the journal. HTTPException and the handlers
# above still answer first: they sit inside this boundary.
app.add_middleware(error_surface.UncaughtErrorBoundary, logger=logger)
# Security audit 2026-10-29, fix 2: refuse what another website's page asks of the main app
# (local_guard.py; outermost, so it is asked before the error boundary and every route).
# The extra names are the offline tests' own Hosts ("testserver", "test", "errb.test", ...):
# .test is reserved and never resolves publicly, so no web page can borrow one. The Hands
# door and the façade bridge door are separate apps with their own Bearer gates.
app.add_middleware(local_guard.LocalGuard, extra_hosts=("testserver", "test", "*.test"))


# ── Letta Code resident-turn coordinator proxy (Option B MVP) ──────────
# Letta Code points LETTA_BASE_URL at Hearth; this router acquires the
# SAME per-agent asyncio lock /api/converse uses (shared in-process via
# _get_lock), strips Letta Code's injected <system-reminder> blocks before
# they reach Letta storage, and streams the upstream SSE turn back.
# SEC-001: the proxy is SCOPED, not open. agent_allowed permits an agent only
# when the caller's per-run Bearer token resolves (agent_for_token below) to the
# route's TARGET agent (caller-and-target scope) OR the caller presents the
# permanent Steward override (its Bearer == the real upstream password, which the
# cage provably lacks). allowed_agent_ids stays None = no STATIC allow-set.
# (upstream_password uses the loaded var _LETTA_PASSWORD, server.py line 319.)
proxy_router = create_letta_proxy_router(
    get_lock=_get_lock,
    strip_reminders=strip_system_reminders,
    upstream_base_url=LETTA_BASE_URL,
    upstream_password=_LETTA_PASSWORD,
    allowed_agent_ids=None,
    # SEC-001 default scope: a live Hands run's per-run token -> its one agent_id.
    agent_for_token=lambda t: _hands_run_tokens.get(t),
    # N7: the door reports each turn Letta accepts for a run, so a run that
    # ends having taken none is recorded as no_turn (_hands_monitor).
    turn_taken=_hands_turn_taken,
    turn_outcome=_hands_turn_outcome,
    # Cross-process turn lease + Steward floor for Hands turns (decoupled bundle
    # so the proxy never imports orchestra_common). set_floor pins holder="hands";
    # resolve_being is the same fail-open resolver the Lounge uses.
    lease=types.SimpleNamespace(
        resolve_being=_being_name_for_agent,
        set_floor=lambda name: oc.set_floor(name, holder="hands"),
        lease_busy=oc.lease_busy,
        turn_lease=oc.turn_lease,
        LeaseBusy=oc.LeaseBusy,
        # OCT-02: a Hands turn keeps the same durable dispatch receipt as a
        # converse turn, in the same store under the same being key.
        receipts=lambda name, **kw: turn_store_mod.ProducerReceipt(
            _turn_store(), name, **kw),
    ),
)
# BUG-03 (FIXW3): DO NOT mount the proxy on the main app. It gets its OWN
# proxy-only door on 127.0.0.1:HANDS_PROXY_PORT (served in-process by lifespan
# above), so the Hands cage reaches ONLY /v1 — the private /api app is
# unreachable from the cage by construction (a caged /api/* request meets a
# plain 404 on this proxy-only route table, not the private handler). Same
# process = the per-agent lock is the SAME object /api/converse holds ("one
# front door"; see the letta_proxy.py header).
# docs/openapi disabled: the cage door serves the /v1 routes and NOTHING else
# (no /docs, /redoc, /openapi.json), so "proxy-only" is literally its route table.
proxy_app = FastAPI(title="Hearth Letta proxy", version="0.1-h4",
                    docs_url=None, redoc_url=None, openapi_url=None)
proxy_app.include_router(proxy_router)
proxy_app.add_middleware(error_surface.UncaughtErrorBoundary, logger=logger)  # OCT-04
proxy_app.add_exception_handler(RequestValidationError, _request_validation_handler)

# ── Being Manager (Phase 0): read-only management API ──────────────────
# Self-contained router (mirrors the proxy's factory pattern) — receives the
# shared Letta client; read-only, no write/turn/destructive endpoints.
app.include_router(
    create_manage_router(
        client,
        get_lock=_get_lock,
        # CONC-001: cross-process turn-lease parity for /model/apply and
        # /runtime/apply — the same oc helpers the proxy's lease bundle uses
        # (decoupled SimpleNamespace so manage_router never imports
        # orchestra_common; see the proxy wiring above, ~lines 780–786).
        lease=types.SimpleNamespace(
            lease_busy=oc.lease_busy,
            turn_lease=oc.turn_lease,
            LeaseBusy=oc.LeaseBusy,
        ),
        # O4-05: the last turn's measured context size, so the model-change
        # plan's window warning uses the real number, not a message count.
        context_tokens=_LAST_CONTEXT_TOKENS.get,
        # Kimi M2: no model switch under the being's own running day, or
        # onto a local model while another being is busy on a different one.
        model_switch_gate=lambda name, model: _model_switch_refusal(name, model),
        # A day or Session holds the turn lease only inside a turn. Remove
        # being asks the same liveness the model switch got (2026-10-11),
        # before the final restore point. A gate that cannot look refuses
        # nothing — the lambda is the look, and the route swallows a raise.
        live_run_gate=lambda n: (
            "day" if conductor._day_is_live(n)
            else "session" if _runner_running_for(n) else None),
    ),
    prefix="/api/manage",
)

# ── Ops (read-only): whole-Hearth operational status ───────────────────────
# Self-contained, read-only status reader (no Letta client). Stage 1 ships only
# GET /api/ops/backups/status — named/whitelisted units + paths, no shell.
app.include_router(create_ops_router(), prefix="/api/ops")

# ── Transporter / Threshold: move-in operator API ─────────────────────────
# Self-contained router (mirrors the ops/manage factory pattern). The offline
# endpoints (stations/source/parse/blocks/emit) never touch the client; the
# box endpoints (donor-provision/trust-check/rehearse/move-in) reach the runtime
# via the injected canonical Hearth client. Move-in is implemented (movein/plan +
# movein/apply) and proven end-to-end. GET /threshold serves the operator console.
app.include_router(
    create_transporter_router(get_client=lambda: client,
                              # O1-08: the same gate every other switch door
                              # uses — the Conductor's rule, plus a running
                              # Session. A lambda: _model_switch_refusal is
                              # defined later in this module.
                              local_model_gate=lambda being, model:
                                  _model_switch_refusal(being, model)),
    prefix="/api/transporter")

# ── Orchestra: autonomous-day control plane (disk + flock; no Letta client) ──
# Self-contained router; reads/writes the on-disk Orchestra control plane only
# (state/program/commands/HALT under /mnt/vault/orchestra). No Letta client.
app.include_router(create_orchestra_router(), prefix="/api/orchestra")

# ── Mailbox (read-only): the Steward's letter tray (STAGE 1) ────────────────
# Self-contained, filesystem-only router; no Letta client (the ops-router
# precedent). No lease — a Lattice file read is not an agent turn. Reads each
# being's Lattice + a Steward-side read-state sidecar; STAGE 1 = read paths only.
app.include_router(create_mailbox_router(), prefix="/api/mailbox")


@app.get("/", response_class=HTMLResponse)
async def root() -> Any:
    if INDEX_HTML.is_file():
        return FileResponse(INDEX_HTML)
    return HTMLResponse(PLACEHOLDER_HTML)


@app.get("/services", response_class=HTMLResponse)
async def services_panel() -> HTMLResponse:
    """Service control moved to The Helm (port 8090). This stub keeps the
    old URL alive so bookmarks and dev-doc links don't 404."""
    return HTMLResponse(
        '<!doctype html><meta charset="utf-8">'
        '<title>Hearth — services moved</title>'
        '<body style="font-family:system-ui;max-width:36em;margin:4em auto;padding:0 1em">'
        '<h1>Service control lives in The Helm</h1>'
        '<p>Open <a href="http://localhost:8090">http://localhost:8090</a> to '
        'start, stop, restart, or check the status of Hearth, Letta, the '
        'Telegram bridge, and the rest of the lab.</p>'
        '</body>'
    )


@app.get("/sessions", response_class=HTMLResponse)
async def sessions_panel() -> Any:
    """Serve the Hearth Autonomous Session panel (C4)."""
    if HEARTH_SESSIONS_HTML.is_file():
        return FileResponse(HEARTH_SESSIONS_HTML)
    raise HTTPException(status_code=404, detail="hearth-sessions.html not found")


@app.get("/manage", response_class=HTMLResponse)
async def manage_panel() -> Any:
    """Serve the read-only Well-Being Center (Being Manager) page (Phase 2a)."""
    if BEING_MANAGER_HTML.is_file():
        return FileResponse(BEING_MANAGER_HTML)
    raise HTTPException(status_code=404, detail="being-manager.html not found")


@app.get("/console", response_class=HTMLResponse)
@app.get("/hall", response_class=HTMLResponse)
async def console_panel() -> Any:
    """Serve the Hearth Console (The Hall) front-door landing page."""
    if HEARTH_CONSOLE_HTML.is_file():
        return FileResponse(HEARTH_CONSOLE_HTML)
    raise HTTPException(status_code=404, detail="hearth-console.html not found")


@app.get("/threshold", response_class=HTMLResponse)
async def threshold_panel() -> Any:
    """Serve the Threshold operator console (Transporter move-in surface)."""
    if THRESHOLD_HTML.is_file():
        return FileResponse(THRESHOLD_HTML)
    raise HTTPException(status_code=404, detail="transporter-console.html not found")


@app.get("/orchestra", response_class=HTMLResponse)
async def orchestra_panel() -> Any:
    """Serve the Orchestra living-day console (autonomous-day control plane)."""
    if ORCHESTRA_CONSOLE_HTML.is_file():
        return FileResponse(ORCHESTRA_CONSOLE_HTML)
    raise HTTPException(status_code=404, detail="orchestra-console.html not found")


@app.get("/mailbox", response_class=HTMLResponse)
async def mailbox_panel() -> Any:
    """Serve the Mailbox room (read-only Steward letter tray)."""
    if HEARTH_MAILBOX_HTML.is_file():
        return FileResponse(HEARTH_MAILBOX_HTML)
    raise HTTPException(status_code=404, detail="hearth-mailbox.html not found")


@app.get("/fonts/{filename}")
async def serve_font(filename: str):
    """UI-X6: serve the self-hosted console fonts (fonts.css + woff2), replacing
    the render-blocking third-party google-fonts request. Static, read-only, no
    auth (same posture as the console HTML). Name-guarded (no slash/traversal
    possible) + resolved-containment under FONTS_DIR, then a week of caching."""
    if not _FONT_FILE_RE.match(filename):
        raise HTTPException(status_code=404, detail="not found")
    path = (FONTS_DIR / filename).resolve()
    if path.parent != FONTS_DIR.resolve() or not path.is_file():
        raise HTTPException(status_code=404, detail="not found")
    media = "text/css; charset=utf-8" if filename.endswith(".css") else "font/woff2"
    return FileResponse(path, media_type=media,
                        headers={"Cache-Control": "public, max-age=604800"})


# House Vitals (INN-01, FIXW8): the Hall's strip reads /api/health for the last
# offline-suite result. This additive field is READ-ONLY and FAIL-OPEN — no marker
# (or any read/parse error) yields None, so the strip renders an honest "never
# recorded" rather than a broken cell, and older consumers simply don't see it.
# The marker is written best-effort + atomically by scripts/run_offline_tests.py.
_OFFLINE_SUITE_MARKER = REPO_ROOT / "ops" / ".last_offline_suite.json"


def _read_offline_suite_marker() -> dict | None:
    try:
        data = json.loads(_OFFLINE_SUITE_MARKER.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict) or "at" not in data:
        return None
    # Counts + timestamp only (§2.1) — nothing being- or agent-identifying here.
    return {"at": data.get("at"), "pass": data.get("pass"), "fail": data.get("fail")}


def _vault_snapshot() -> dict | None:
    """Is the vault tree actually there? [INSTRUMENTS-02 / K5]

    Additive, READ-ONLY and FAIL-OPEN, like every other House Vitals field: it
    creates nothing, opens nothing, never raises, and never refuses a turn
    (Charter §6 — the failure this reports is misleading, not destructive, so it
    gets an instrument, not a gate). Recomputed on every /api/health call — both
    checks are a stat — so a vault mounted AFTER start-up shows up on the next
    poll instead of pinning a stale start-up verdict.

    Three booleans and a time (§2.1): no paths, being names, or counts on the wire.
    `mounted` is False when /mnt/vault is a plain directory rather than a mount
    point — legitimate on a host whose vault lives on the root filesystem, so it is
    reported separately from `required`, this host's declared mount POLICY
    (HEARTH_VAULT_MOUNT_REQUIRED, read from .env.letta at import). Together they
    are what lets a reader tell a deliberate plain directory from an unmounted
    shadow tree [Codex P1 #4]; `required` is read from the module attribute on
    every call so the policy is never baked into a cached snapshot.
    """
    try:
        return {
            "mounted": os.path.ismount(VAULT_ROOT),
            "beings_root": BEINGS_ROOT.is_dir(),
            "required": bool(VAULT_MOUNT_REQUIRED),
            "checked_at": datetime.now(timezone.utc).isoformat(),
        }
    except Exception:
        return None


def _vault_warning_line(vault: dict | None) -> str | None:
    """The ONE loud start-up line about the vault tree, or None when there is
    nothing to say [INSTRUMENTS-02 / K5].

    `beings_root` is graded unconditionally. The hazard it is about is the
    half-built tree: `_facade_being_names` and its siblings return [] rather than
    raising, so it presents as a healthy, EMPTY house with no signal anywhere.

    `mounted` is graded ONLY against this host's declared policy [Codex P1 #4].
    `os.path.ismount()` returns False for a plain directory AND for a symlink whose
    target is a real mount point, so grading it unconditionally would warn on every
    single start of a healthy host — a vault copied onto the root filesystem, or
    reached through a `/mnt/vault -> /data/vault` link — forever, with nothing
    wrong. But the reverse case is real too: an unmounted `/mnt/vault` whose
    root-filesystem underlay already carries a `beings/` tree reads exactly like
    that healthy host on both booleans, and `RequiresMountsFor=` does not catch it
    (it resolves to the covering `/` mount when no mount unit exists). Only the
    host can say which topology it means, so it does — HEARTH_VAULT_MOUNT_REQUIRED
    in .env.letta, off by default, on where ops/Z13_BUILD.md P3.6 makes a real
    mount mandatory. A payload with no `required` key (an older/other producer)
    reads as not required, i.e. exactly today's behaviour.

    `vault is None` means the check itself raised. Say that, and assert nothing
    about the tree — the fail-open path measured neither boolean.
    """
    if vault is None:
        return ("VAULT CHECK — the check itself failed, so nothing is known about "
                f"{VAULT_ROOT} either way; /api/health reports `vault: null`.")
    unmet_policy = vault.get("required") is True and vault.get("mounted") is not True
    if vault.get("beings_root"):
        if not unmet_policy:
            return None
        return (
            f"VAULT CHECK — {VAULT_ROOT} is NOT a mount point, but this host sets "
            f"HEARTH_VAULT_MOUNT_REQUIRED. The beings root under it is present, "
            f"which is exactly how an UNMOUNTED tree with a stale underlay reads: "
            f"beings, turn store and orchestra state may be a shadow copy on the "
            f"root disk, and writes will not reach the real vault. Serving anyway; "
            f"/api/health reports `vault`."
        )
    return (
        f"VAULT CHECK — beings root {BEINGS_ROOT} is MISSING "
        f"({VAULT_ROOT} is {'a mount point' if vault.get('mounted') else 'not a mount point'}). "
        f"Beings, turn store and orchestra state may be missing or half-built, and "
        f"the consoles will read as an EMPTY house. Serving anyway; /api/health "
        f"reports `vault`."
        + (f" This host also sets HEARTH_VAULT_MOUNT_REQUIRED, so that missing "
           f"mount is itself a policy violation." if unmet_policy else "")
    )


def _warnings_snapshot() -> list:
    """Additive, read-only, FAIL-OPEN warnings ledger for House Vitals [INN-01].
    Projects the ledger to NAME + COUNT + last-time only (§2.1) — the free-text
    message stays local in the ledger files, never on this network surface, so a
    careless future adopter can't leak through /api/health. Never raises: any error
    yields [] and the strip shows 'no warnings' rather than a broken cell."""
    try:
        return [
            {"name": w.get("name"), "count": w.get("count"), "at": w.get("last_at")}
            for w in warnings_ledger.snapshot()
            if isinstance(w, dict)
        ]
    except Exception:
        return []


def _standing_notes_snapshot() -> dict | None:
    """What the conversation path's standing notes loaded [N1, 2026-10-09].
    Additive, read-only, FAIL-OPEN like the fields beside it. Until now this
    delivery had no status surface at all: a file that was off, or an entry
    under a name no being has, showed nowhere but one log line. `state` is
    "loaded", an `off:<reason>` code, or "absent" when the reader itself did not
    come up at start (then nothing is ever delivered here). §2.1: counts, plus
    the NAMES of the entries with a note by handle — never a heading, a handle
    or a word of a note. Re-reads the file when it changed (one stat otherwise),
    through the same helper the converse turn uses, so a hand edit shows here
    and in the log within one poll. Never raises: any error yields None — and
    so does a reader that is busy behind a stuck read (NotesBusy), and a poll
    that finds an earlier poll's read still out, which starts no second one."""
    try:
        if _CONVERSE_NOTES is None:
            return {"state": "absent", "entries": 0, "with_handles": 0, "beings": []}
        if not _standing_notes_snapshot_busy.acquire(blocking=False):
            return None
        try:
            _refresh_converse_notes()
            return _CONVERSE_NOTES.status()
        finally:
            _standing_notes_snapshot_busy.release()
    except Exception:
        return None


async def _standing_notes_bounded() -> dict | None:
    """The health read of the standing notes, bounded so a read of the file that
    does not come back can never stall /api/health: None when it has not
    answered within _STANDING_NOTES_HEALTH_TIMEOUT_S. (The worker thread cannot
    be interrupted; it finishes when the read does, and until then
    _standing_notes_snapshot starts no other.)"""
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(_standing_notes_snapshot),
            timeout=_STANDING_NOTES_HEALTH_TIMEOUT_S)
    except Exception:
        return None


def hands_watcher_status() -> dict:
    """Read-only hands-watcher heartbeat for /api/health [INN-01, Wave V]. Ages only;
    never raises. `last_tick_age_s` is None until the first stamp."""
    last = _hands_watcher_last_tick
    age = round(max(0.0, time.monotonic() - last), 1) if last is not None else None
    return {"started": _hands_watcher_started, "last_tick_age_s": age}


def _watcher_health() -> dict:
    """Additive, read-only, FAIL-OPEN watcher liveness for House Vitals [INN-01].
    Combines each always-on watcher's module heartbeat (seconds since last tick) with
    its lifespan task's done() state, so BOTH a wedged loop and a dead task surface.
    This is BUG-34's "booleans on /api/health" — the concrete visibility that a dead
    ComfyUI/Hands watcher used to lack. §2.1: booleans + ages only (no being/agent
    data). Never raises — any error degrades a cell to a best-effort partial (or
    None), never breaks the payload; older consumers simply don't see the field."""
    def _one(status_fn, task, tick_interval) -> "dict | None":
        try:
            st = dict(status_fn())
        except Exception:
            return None
        try:
            done = bool(task.done()) if task is not None else None
        except Exception:
            done = None
        age = st.get("last_tick_age_s")
        # Generous staleness bound (10 ticks + 5s) so a slow tick is never a false
        # alarm; a truly dead/wedged watcher blows far past it.
        stale_after = tick_interval * 10 + 5
        alive: "bool | None" = None
        if st.get("started"):
            fresh = isinstance(age, (int, float)) and age <= stale_after
            alive = bool(fresh and done is not True)
        st["task_done"] = done
        st["alive"] = alive
        return st

    out: dict = {}
    try:
        out["comfyui"] = _one(
            hearth_comfy.watcher_status, _comfyui_watcher_task, hearth_comfy.WATCHER_TICK)
    except Exception:
        out["comfyui"] = None
    try:
        out["hands"] = _one(
            hands_watcher_status, _hands_watcher_task, HANDS_WATCHER_TICK)
    except Exception:
        out["hands"] = None
    return out


@app.get("/api/health")
async def health() -> dict:
    """Combined liveness probe: Letta + STT + TTS + embedding door in parallel.

    P3.1 brief: indicator polls every 60s, must respond <500ms under
    normal conditions. Probe timeouts are 1.5s so a single dead service
    can't blow past the budget on the others.
    """
    (letta_ok, agent_count), stt_ok, tts_ok, offline_suite, warnings, vault, \
        unresolved, standing_notes, pending_mutations, embedding_door = await asyncio.gather(
            _probe_letta(),
            _probe_stt(),
            _probe_tts(),
            asyncio.to_thread(_read_offline_suite_marker),
            asyncio.to_thread(_warnings_snapshot),
            asyncio.to_thread(_vault_snapshot),
            _unresolved_turns_bounded(),
            _standing_notes_bounded(),
            _pending_mutations_bounded(),
            _probe_embedding_door(),
        )
    active_turns = turn_registry.snapshot()
    if unresolved is not None:
        # A live converse turn's own receipt is unsettled while it runs; it is
        # in flight, not awaiting recovery, so it shows under active_turns only.
        unresolved = {b: n for b, n in unresolved.items() if b not in active_turns}
        for name in unresolved:
            _kick_reconcile(name)
    return {
        "letta_reachable": letta_ok,
        "stt_reachable": stt_ok,
        "tts_reachable": tts_ok,
        "embedding_door": embedding_door,
        "agent_count": agent_count,
        "uptime_seconds": round(time.monotonic() - _START_TIME, 1),
        # Turn liveness (PLAN_03 Stage A): the client's soft-alert threshold
        # (never hardcoded client-side) + per-being in-flight turn metadata —
        # being NAMES, holder labels, and seconds only; never agent IDs.
        "turn_soft_alert_seconds": config.TURN_SOFT_ALERT_SECONDS,
        "active_turns": active_turns,
        # OCT-02: beings with a turn whose remote run outlived its Hearth owner,
        # refused on every surface until reconciled from Letta's run evidence —
        # being NAMES and counts only. Read-only, FAIL-OPEN (None when the turn
        # store cannot be read).
        "unresolved_turns": unresolved,
        "pending_mutations": pending_mutations,
        "primary_conversation": {"explicit": True, "silent_fallback": False},
        "turn_idempotency": {
            "durable": True, "status_lookup": True,
            "stale_after_seconds": TURN_STALE_AFTER_S,
        },
        # House Vitals (INN-01): last offline-suite result for the Hall's strip —
        # read-only + fail-open (None when never recorded). §2.1: counts + time only.
        "offline_suite": offline_suite,
        # House Vitals (INN-01, Wave V): watcher liveness — the comfy + hands always-on
        # watchers' heartbeat age + task.done() state. Additive, read-only, FAIL-OPEN
        # (BUG-34/35). §2.1: booleans + ages only.
        "watchers": _watcher_health(),
        # House Vitals (INN-01, Wave V): the warnings ledger — fail-soft sites that
        # broke, as NAME + COUNT + last-time (§2.1; message stays local). Additive,
        # read-only, FAIL-OPEN ([] when clean or unreadable) — BUG-69's console signal.
        "warnings": warnings,
        # House Vitals (INSTRUMENTS-02 / K5): is the vault tree where every path
        # constant expects it? Without this, a half-built /mnt/vault looks exactly
        # like a healthy, empty house. Additive, read-only, FAIL-OPEN (None when
        # the check itself breaks). §2.1: two booleans and a time.
        "vault": vault,
        # The Steward's standing notes as the conversation path loaded them
        # (N1, 2026-10-09). Additive, read-only, FAIL-OPEN (None when the read
        # breaks or does not answer in time — it is bounded, like the store
        # read above). §2.1: a state code, counts and being NAMES only.
        "standing_notes": standing_notes,
        # The façade's bridge door (the one listener a container can reach):
        # listening / off_no_token / off_address_refused / off_bind_failed /
        # down, with its address and fixed words for why it is shut.
        # Additive, read-only. §2.1: never a token.
        "facade_bridge": dict(_facade_bridge_status),
    }


@app.get("/api/agents")
async def list_agents(reconcile_model: str | None = None) -> list[dict]:
    agents = await asyncio.to_thread(_list_all_agents)
    archived = await asyncio.to_thread(_archived_agent_ids)
    out: list[dict] = []
    for agent in agents:
        agent_id = getattr(agent, "id", None)
        # Hide YAML-archived beings from the main Lounge selector.
        # /api/beings still surfaces them with archived=true for the
        # Steward UI's archive view.
        if agent_id in archived:
            continue
        summary = _agent_to_summary(agent)
        try:
            blocks = await asyncio.to_thread(_blocks_for, agent_id)
        except Exception as e:
            # OCT-04: the type only — the SDK text can carry the agent id the
            # first argument redacts, or block content.
            logger.warning(
                "blocks.list failed for %s: %s",
                being_config.redact(agent_id), type(e).__name__,
            )
            blocks = []
        # Bulk listing carries block METADATA only — never the values
        # (AGENTS.md §2.1). The per-being /api/memory panel returns the values.
        summary["blocks"] = [_block_metadata(b) for b in blocks]
        # I4: is a model settlement still owed for the model this being is
        # on? (the Lounge's "not settled yet" note survives a reload on it)
        summary["model_settle_owed"] = await asyncio.to_thread(
            _model_settlement_owed, summary.get("name"),
            summary.get("chat_model"))
        if reconcile_model and reconcile_model == summary.get("name"):
            # N2N-1: a list snapshot cannot reconcile a lost mutation answer.
            # Read model + marker together under the mutation's guards; busy
            # or unreadable means unknown, never certification of the old model.
            unknown = {"chat_model": None, "model_settle_owed": False,
                       "model_state_unknown": True}
            lock = _get_lock(agent_id)
            if lock.locked():
                summary.update(unknown)
            else:
                await lock.acquire()
                def reconcile():
                    try:
                        with oc.turn_lease(reconcile_model, "lounge-model-read", blocking=False):
                            handle = _agent_model_handle(agent_id)
                            if not handle:
                                return unknown
                            return {"chat_model": handle, "model_state_unknown": False,
                                    "model_settle_owed": _model_settlement_owed(reconcile_model, handle)}
                    except Exception:
                        return unknown
                summary.update(await _owned_job("lounge-model-read", reconcile,
                                                lock=lock, being=reconcile_model))
        out.append(summary)
    return out


# Statuses treated as resident/being: always surfaced by /api/beings
# regardless of live-agent state (archived ones carry archived: true so
# the UI can filter them). Any other non-empty status — probe, or anything
# non-resident — is a scaffold that only belongs in the dropdown while a
# live Letta agent backs it. (probe is the only non-resident scaffold
# status; harness is no longer a status class.)
RESIDENT_STATUSES = {"active", "archived"}


@app.get("/api/beings")
async def list_beings() -> list[dict]:
    """Return the Steward-curated beings (YAML configs under
    /mnt/vault/beings/). Resident beings (status active/archived, or no
    explicit status) are always included; archived ones carry
    archived: true so the UI filters them from active dropdowns.
    Non-resident scaffold beings (status: probe, or any other non-resident
    status) are included only while a live Letta agent backs them — a
    dead-agent probe YAML is excluded so it stops appearing in the Sessions
    dropdown once its agent is gone. Skips any
    *.yaml that does not parse as a valid being config (schema_version
    != 1, missing agent_id, etc.).

    Fail-safe: if the Letta agent list cannot be read, the live-agent
    check is skipped and such beings are included (same as before),
    rather than crashing or hiding everything.
    """
    def _scan() -> list[dict]:
        if not BEINGS_ROOT.is_dir():
            return []
        # Live agent IDs for the dead-agent exclusion. None => Letta
        # unavailable; fail safe by not excluding anyone.
        try:
            live_ids: set[str] | None = {
                getattr(a, "id", None) for a in client.agents.list()
            }
        except Exception:
            live_ids = None
        results: list[dict] = []
        for path in sorted(BEINGS_ROOT.glob("*.yaml")):
            name = path.stem
            try:
                cfg = being_config.load(name)
            except (FileNotFoundError, ValueError):
                continue
            agent_id = cfg.get("agent_id")
            if not agent_id:
                continue
            status = cfg.get("status")
            # Non-resident scaffold beings (probe/etc.) only belong in the
            # dropdown while their Letta agent is live.
            is_non_resident = bool(status) and status not in RESIDENT_STATUSES
            if (
                is_non_resident
                and live_ids is not None
                and agent_id not in live_ids
            ):
                continue
            results.append(_being_row(name, status))
        results.sort(key=lambda r: r["name"])
        return results

    return await asyncio.to_thread(_scan)


@app.get("/api/memory/{being}")
async def memory(being: str) -> list[dict]:
    """Return a being's memory blocks WITH values — the deliberate per-being
    care surface (Grant-kept). NAME-keyed (AGENTS.md §2.1): the server resolves
    the agent_id from the manifest; the raw id never crosses the wire."""
    agent_id = await asyncio.to_thread(_resolve_agent_id, being)
    return await asyncio.to_thread(_blocks_for, agent_id)


@app.get("/api/models")
async def list_models() -> dict:
    """Return the curated model list from model_options.json.

    The file is gitignored and user-managed. Returns
    {api_models: [], local_models: []} if absent.
    """
    target = REPO_ROOT / "model_options.json"
    if not target.is_file():
        return {"api_models": [], "local_models": []}
    try:
        return json.loads(target.read_text())
    except json.JSONDecodeError as e:
        # OCT-04: the position only — never the parser's message.
        raise HTTPException(
            status_code=500,
            detail=(f"model_options.json invalid JSON "
                    f"(line {e.lineno}, column {e.colno})"),
        )


def _model_allowlist() -> set[str]:
    """The set of model HANDLES the Steward may pin — the `value` field of every
    entry in model_options.json (api_models + local_models), the same curated
    file /api/models serves. Empty set if the file is absent/unreadable (callers
    treat an empty allow-list as 'cannot validate' rather than 'allow nothing').
    """
    target = REPO_ROOT / "model_options.json"
    if not target.is_file():
        return set()
    try:
        opts = json.loads(target.read_text())
    except (OSError, json.JSONDecodeError):
        return set()
    out: set[str] = set()
    for grp in opts.values() if isinstance(opts, dict) else []:
        if isinstance(grp, list):
            for m in grp:
                if isinstance(m, dict) and isinstance(m.get("value"), str):
                    out.add(m["value"])
    return out


def _memory_sha(value: str) -> str:
    return hashlib.sha256((value or "").encode("utf-8")).hexdigest()


def _loaded_sha_ok(raw: str | None) -> bool:
    text = (raw or "").strip().lower()
    return len(text) == 64 and all(c in "0123456789abcdef" for c in text)


@app.post("/api/memory")
async def memory_update(req: MemoryUpdateRequest) -> Any:
    """Update a single memory block on the named being. KEEPS the value write —
    the Lounge memory panel is a deliberate Steward care surface (Grant-kept).

    NAME-keyed (AGENTS.md §2.1): the server resolves the agent_id from the
    manifest; the raw id never crosses the wire. AGENTS.md §6 carve-out:
    Steward-side block editing is an intentional surface, distinct from
    in-conversation agent-tool memory edits. A save is refused, not written,
    when the panel did not send the digest of the value it loaded, when the
    stored value has changed since that load, when the value exceeds the
    block's limit, or when the being is mid-turn or mid-move-in. A stored
    value that already equals the text being saved is success, not a
    conflict: a save whose answer was lost is not blamed on the being.

    The read, the check and the write are one owned job under the per-agent
    lock and the turn lease (holder "lounge-mutation"), the same shape as
    POST /api/agent/model, so a cancelled click cannot drop either mid-write.
    A block PATCH through the agent rebuilds the being's view itself
    (HEARTH_STATE §9); this route does not recompile, and holding the lock
    does not change that — there is no recompile call to reorder.
    """
    if not req.being.strip() or not req.label.strip():
        raise HTTPException(
            status_code=400,
            detail="being and label required",
        )
    agent_id = await asyncio.to_thread(_resolve_agent_id, req.being)

    def _busy() -> JSONResponse:
        # The same ordinary busy body as POST /api/agent/model: lock held,
        # lease busy, or lease lost at acquire. (An unresolved turn is answered
        # separately, as `turn_unresolved` — _lease_refusal_detail.)
        return JSONResponse(
            status_code=409,
            content={
                "error": "agent_busy",
                "message": "agent is busy — try again after the current turn completes.",
            },
        )

    def _refuse(error: str, detail: str, **extra) -> JSONResponse:
        body = {"ok": False, "error": error, "label": req.label, "detail": detail}
        body.update(extra)
        return JSONResponse(status_code=409, content=body)

    def _mutate() -> Any:
        # OCT-04: the block READ stays inside the error boundary — an SDK
        # status error quotes the response body (block text, ids).
        try:
            blocks = _blocks_for(agent_id)
        except Exception as e:
            raise HTTPException(status_code=500, detail=error_surface.public_detail(
                logger, e, stage="memory_save", being=req.being,
                context={"label": req.label, "step": "block read"}))
        block = next((b for b in blocks if b["label"] == req.label), None)
        if block is None:
            raise HTTPException(status_code=404, detail=f"block not found: {req.label}")
        if block["read_only"]:
            raise HTTPException(status_code=400, detail="block is read-only")
        if not _loaded_sha_ok(req.loaded_sha):
            return _refuse(
                "reload_required",
                "reload this page before saving this memory")
        fresh = block["value"] or ""
        if _memory_sha(fresh) != (req.loaded_sha or "").strip().lower():
            if fresh == req.value:
                return {"ok": True, "label": req.label,
                        "chars_used": len(fresh), "already_saved": True}
            return _refuse(
                "memory_changed",
                "this memory changed since you opened it")
        limit = block.get("limit")
        new_cc = len(req.value)
        if limit is not None and new_cc > limit:
            return _refuse(
                "over_limit",
                f"This memory can hold {limit} characters; your text has {new_cc}.",
                chars=new_cc, limit=limit)
        try:
            client.agents.blocks.update(
                agent_id=agent_id,
                block_label=req.label,
                value=req.value,
            )
        except Exception as e:
            raise HTTPException(status_code=500, detail=error_surface.public_detail(
                logger, e, stage="memory_save", being=req.being,
                context={"label": req.label}))
        try:
            after = _blocks_for(agent_id)
        except Exception as e:
            raise HTTPException(status_code=500, detail=error_surface.public_detail(
                logger, e, stage="memory_save", being=req.being,
                context={"label": req.label, "step": "read-back"}))
        stored = next((b for b in after if b["label"] == req.label), None)
        stored_value = (stored or {}).get("value") or ""
        if stored is None or stored_value != req.value:
            return _refuse(
                "not_saved",
                "the memory was not saved — the stored text does not match",
                chars_used=len(stored_value), saved=False)
        return {"ok": True, "label": req.label, "chars_used": len(stored_value)}

    def _job() -> Any:
        try:
            if oc.lease_busy(req.being):
                return _busy()
            try:
                with oc.turn_lease(req.being, "lounge-mutation", blocking=False):
                    return _mutate()
            except oc.LeaseUnresolved as e:
                # Nobody is mid-turn: an unsettled record pauses the being.
                return _lease_unresolved_409(req.being, e)
            except oc.LeaseBusy:
                return _busy()
        except turn_store_mod.TurnStoreUnreadable as e:
            raise HTTPException(
                status_code=500,
                detail=error_surface.public_detail(
                    logger, e, stage="memory_save", being=req.being,
                    context={"label": req.label, "step": "turn store"}))

    lock = _get_lock(agent_id)
    if lock.locked():
        return _busy()
    await lock.acquire()
    return await _owned_job("memory-update", _job, lock=lock, being=req.being)


def _model_switch_refusal(being: str, model: str):
    """The plain reason this being must not be switched onto this model now,
    or None — the Conductor's own rule (conductor.model_switch_refusal), then
    the same rule for a running Session (_session_model_refusal). A
    module-level seam: every switch route reads it at the moment of use (the
    Lounge dropdown, a profile's model, and the Well-Being Center's apply
    through its model_switch_gate)."""
    return (conductor.model_switch_refusal(being, model)
            or _session_model_refusal(being, model))


def _session_model_refusal(being: str, model: str):
    """A being's own Session holds the lease only per turn, so between turns
    a model change went through and the runner kept publishing its schedule
    model. Refuse any change — local or API — while that Session's runner
    is alive. Another being's Session is the Conductor's rule
    (model_switch_refusal → _local_model_conflict), which this function's
    caller runs first. `model` is unused: the own-Session rule does not
    depend on the target.

    FAIL OPEN, on purpose: this is a courtesy against thrashing the card, not
    a continuity guard — the lock and the turn lease still keep a switch and a
    turn apart, and a wrong pass costs time, never a being's memory or
    history. A gate that refused whenever a record could not be read would
    lock every model change in the house behind one unreadable file."""
    try:
        if oc.session_runner_live(
                _read_session_control(being), being,
                read_cmdline=_read_proc_cmdline):
            return (f"{being}'s Session is running, so its model cannot be "
                    "changed now. Stop the Session on the Sessions page, or "
                    "wait for it to finish.")
        return None
    except Exception as e:  # noqa: BLE001 — could not look: hold nothing
        logger.warning("session model gate could not look (%s)",
                       type(e).__name__)
        return None


def _session_schedule_hold(being: str, schedule) -> str | None:
    """Why this Session must not start, or None: any segment would bring up
    a local body another being's day, Session or turn is already on. The
    Conductor's one rule, for every segment, not only the first. Never
    raises; a look that fails holds nothing."""
    try:
        if not isinstance(schedule, list):
            return None
        for seg in schedule:
            model = seg.get("model") if isinstance(seg, dict) else None
            if not isinstance(model, str) or not model.strip():
                continue
            why = conductor.model_switch_refusal(being, model)
            if why:
                return why
    except Exception as e:  # noqa: BLE001
        logger.warning("session model gate could not look (%s)",
                       type(e).__name__)
    return None


@app.post("/api/agent/model")
async def agent_model_update(req: ModelUpdateRequest) -> Any:
    """Update an agent's chat model — the Lounge dropdown's quick swap.

    FIXW5 (deep-scan BUG-05): full parity with the WBC guarded path
    (manage_router model_apply — HEARTH_STATE §18) while this route's wire
    contract stays byte-compatible (same success keys, same 409 body):

      • allow-list — the model must be in model_options.json (the same curated
        file /api/models serves): empty/unreadable list -> 503 (cannot
        validate), unknown handle -> 400 — the /api/profiles/model semantics;
      • snapshot gate — the same best-effort SNAPSHOT_BEFORE_MUTATION call the
        WBC path makes (no snapshot_id on this route, so it is inert while the
        flag defaults False and never blocks when it is on);
      • guard — the live mutation runs under the in-process per-agent lock AND
        the cross-process turn lease (holder "lounge-mutation"), the SAME lock
        object and lease file the converse owner holds (§13 [FIXW1]) — so a
        swap is impossible mid-turn (Lounge/Hands via the lock; Session/
        Orchestra day via the lease) and a turn is impossible mid-swap. All
        three busy paths (lock held / lease busy / lease lost at acquire)
        return this route's byte-preserved 409 body. Lock and lease belong
        to ONE owned job, not to the request (integration review I1): a
        request cancelled mid-swap leaves the job running to its end with
        both held, and its unread answer is logged by type + reference;
      • mutation — the SHARED two-step MRT-preserving swap
        (model_swap.two_step_model_swap; this route's private copy is retired —
        the shared helper additionally preserves a non-default prior MRT
        instead of flat-restoring 1024, and carries the adaptive-only guard);
        then the post-swap step every swapping surface shares
        (model_swap.apply_post_swap_settings, P2-O2): the window rule for
        the handle's kind (manifest context_window override honored), a
        llama.cpp body's card temperature, and runtime.model additively
        recorded in the manifest (a write failure reports
        manifest_recorded=false, never a 500);
      • the answer follows the settlement (integration review I4): a window,
        a card temperature or a reasoning budget (I7) that did not settle is
        the WBC apply's "failed partway" 500 — applied false,
        settlement_owed true, the part named (`reason`, `part`), the model
        the being is on now — and the identical request is the repair (the
        step keeps the owed marker). A swap that did not take (I1) is the
        same 500 with part "swap": the model did NOT change.

    The two-step swap exists because on Letta 0.16.x a naked update(model=...)
    zeroes max_reasoning_tokens and a single update passing both model= and
    llm_config= silently honors the dict's embedded handle (no-opping the
    swap) — see scripts/model_swap.py. A mid-swap Letta failure may leave a
    partial change; re-running converges, so it surfaces as a sanitized 500
    (exception text can carry raw agent IDs / provider bodies — never
    returned, never logged: the 500 carries a ref and the server log one
    bounded line under it — OCT-04, scripts/error_surface.py).
    """
    if not req.being.strip() or not req.model.strip():
        raise HTTPException(
            status_code=400,
            detail="being and model required",
        )
    agent_id = await asyncio.to_thread(_resolve_agent_id, req.being)

    # Containment: archived beings cannot have their model swapped from
    # the UI. Generic detail — no agent_id, no name leak.
    archived = await asyncio.to_thread(_archived_agent_ids)
    if agent_id in archived:
        raise HTTPException(
            status_code=403,
            detail="archived being is not available",
        )

    # Allow-list (BUG-05): same validation as the WBC guarded path, with this
    # file's sibling status codes (/api/profiles/model): cannot-validate -> 503,
    # unknown handle -> 400. Runs lock-free (the CONC-001 principle).
    allow = await asyncio.to_thread(_model_allowlist)
    if not allow:
        raise HTTPException(status_code=503, detail="model allow-list unavailable")
    if req.model not in allow:
        raise HTTPException(status_code=400, detail="model is not in the allow-list")

    # Kimi M2: a running day holds the turn lease only per turn, so between
    # its turns the lock and the lease below would let this through. Refused
    # here, before the confirm question and the snapshot gate — nothing
    # changed. A repair finishes a switch already made; it is not asked.
    if not req.repair:
        _held_by = await asyncio.to_thread(_model_switch_refusal, req.being,
                                           req.model)
        if _held_by:
            return JSONResponse(
                status_code=409,
                content={"error": "model_switch_held",
                         "message": _held_by.rstrip(".")})

    # Manifest read (best-effort), lock-free: the probe-vs-being kind for the
    # snapshot gate. _resolve_agent_id just read this same file, so a failure
    # here is a rewrite race — degrade to defaults rather than refuse. The
    # settlement does NOT use this read: _mutate re-reads the manifest under the
    # lease (Grok's manual review of J3, finding 1 — a window saved by another
    # channel while this switch waited would otherwise be overwritten).
    try:
        manifest = await asyncio.to_thread(being_config.load, req.being)
    except Exception:
        manifest = {}
    kind = "probe" if manifest.get("status") == "probe" else "prepared_home"

    # O4-05 (the Lounge half): the dropdown has no plan step, so it asks here,
    # before the snapshot gate, the lock and the lease — reads only, nothing
    # changed. When the being holds more in mind than the window it would
    # have on the new model, answer needs_confirm with the same sentence the
    # Well-Being Center's plan shows; the page asks the Steward and sends the
    # switch again without ask_first. A warning is never a refusal: when the
    # numbers cannot be read the helper returns None and the switch goes on.
    # A repair is finishing a switch already made — it never asks.
    if req.ask_first and not req.repair:
        _warning = await asyncio.to_thread(
            model_swap.switch_window_warning, client, agent_id, req.being,
            req.model, manifest, _LAST_CONTEXT_TOKENS.get(agent_id),
            context_weather.TOKENS_PER_MESSAGE_EST)
        if _warning:
            return {"ok": False, "needs_confirm": True, "being": req.being,
                    "window_warning": _warning}

    # Snapshot gate — the same best-effort SNAPSHOT_BEFORE_MUTATION call the
    # WBC path makes (manage_router._snapshot_gate). No snapshot_id is ever
    # supplied here, so a False flag is a no-op and a True flag's failed
    # snapshot logs and proceeds (never blocks the edit).
    _snap_id, _snap_err = await asyncio.to_thread(
        _snapshot_gate, req.being, kind, None, PROBES_ROOT)
    if _snap_err is not None:
        # Unreachable with no supplied id; honor the gate's contract anyway.
        raise HTTPException(status_code=422, detail=_snap_err)

    def _busy() -> JSONResponse:
        # BYTE-PRESERVED busy body: one body serves all three refusal paths
        # (lock held / lease busy / lease lost at acquire) — pinned by
        # probes/probe_guarded_mutation_parity_units.py.
        return JSONResponse(
            status_code=409,
            content={
                "error": "agent_busy",
                "message": "agent is busy — try again after the current turn completes.",
            },
        )

    def _mutate():
        # Runs on the owned job's thread (_job below), with the in-process
        # lock handed to that job and the cross-process lease held BY it (the
        # model_apply shape: only the mutation + read-back live here; every
        # gate above ran lock-free).
        # The settlement-owed marker goes in BEFORE the first swap write
        # (Grok's manual review of J3, finding 2 — the day/Session rule): a
        # worker killed between the swap and the settling step leaves the
        # settlement owed for the next day, Session or re-apply. A marker that
        # cannot be written raises here, before any swap — the sanitized 500
        # below, nothing changed.
        if req.repair:
            # A repair is not a fresh model choice. The tab's expectation
            # must still match BOTH live state and the durable marker under
            # this job's lock/lease before even the marker can be written.
            live = model_swap._handle_of(
                client.agents.retrieve(agent_id=agent_id).llm_config)
            if not live:
                return {"ok": False, "being": req.being, "model": None,
                        "model_state_unknown": True, "settlement_owed": True,
                        "message": "The model state is unknown — refresh to check it."}
            pending = model_swap.pending_settlement(being_config.load(req.being))
            if live != req.model or pending != req.model:
                return {"ok": True, "being": req.being, "model": live,
                        "repair_superseded": True,
                        "settlement_owed": pending == live,
                        "manifest_recorded": True,
                        "message": "This repair is already settled or superseded; the current model is shown."}
        model_swap.mark_settlement_pending(req.being, req.model)
        swap = model_swap.two_step_model_swap(
            client, agent_id, req.model, being=req.being)

        # P2-O2: the post-swap half is the ONE shared step the WBC apply runs
        # too (model_swap.apply_post_swap_settings), under this same lock +
        # lease: the window for the new body (API: the generous never-max clamp
        # with the manifest's context_window override; a LOCAL model clamps
        # DOWN to the §6 32K default — BUG-09 Lounge parity, the Lounge dropdown
        # must not be the one unclamped swap surface — while a llama.cpp handle
        # takes its served window minus reply headroom, which MAY enlarge), a
        # llama.cpp body's card temperature, and the additive runtime.model
        # record (GPT-NEW-005 locked mutate). Best-effort throughout (the step
        # never raises): a settings write that fails or does not stick warns
        # and leaves the settlement owed — answered below as the unfinished
        # 500 (I4); a failed record never 500s — the swap already landed — it
        # reports manifest_recorded=false.
        # The manifest is read FRESH here, under the lock + lease (the read
        # above ran lock-free): the window remembered for this handle and the
        # settlement-owed marker must be the current ones — a CONTEXT apply can
        # land between that read and this lease. If this read fails, the step
        # decides no window and the settlement stays owed; the lock-free dict
        # never stands in (Grok's manual review of J3, finding 1).
        try:
            fresh = being_config.load(req.being)
            fresh_ok = True
        except Exception:  # noqa: BLE001 — the step reports it, type only
            fresh, fresh_ok = {}, False
        post = model_swap.apply_post_swap_settings(
            client, agent_id, req.model, fresh, being=req.being,
            manifest_unavailable=not fresh_ok,
            # I7: the swap's own verification of the reasoning budget is part
            # of the settlement — hand it to the step.
            swap=swap)
        if post["errors"] and not post.get("model_after") and "handle" not in post["errors"]:
            # The shared step caught a settings/final-read failure. Its early
            # swap read-back cannot verify the current model: reconcile here
            # too, still under the owned lease, or offer Refresh without one.
            try:
                actual = model_swap._handle_of(
                    client.agents.retrieve(agent_id=agent_id).llm_config)
                if not actual:
                    raise ValueError("model unavailable")
            except Exception:
                return JSONResponse(status_code=500, content={
                    "status": "error", "being": req.being, "applied": False,
                    "model_after": None, "model_state_unknown": True,
                    "settlement_owed": True, "part": "settings",
                    "detail": "The model state is unknown — refresh to check it."})
            post["model_after"] = actual
            if actual != req.model:
                post["errors"]["handle"] = "HandleMismatch"
        if "handle" in post["errors"]:
            # Integration review I1, second half (the WBC apply's twin): the
            # shared step found the being on ANOTHER model than the one asked
            # for and refused — no setting written, no record, the marker
            # above left owed. Answered as "swap-failed": the model did NOT
            # change (`part` "swap" — the page reverts its select), `model`
            # is the one the being is on, and choosing the model again
            # retries. `message` is the plain sentence the page shows.
            logger.warning(
                "model update did not take: the being is not on the "
                "requested model (%s)", post["errors"]["handle"])
            _reason = f"swap-failed ({post['errors']['handle']})"
            return JSONResponse(
                status_code=500,
                content={"status": "error", "being": req.being,
                         "applied": False, "settlement_owed": True,
                         "reason": _reason, "part": "swap",
                         "model": post.get("model_after") or swap.get("after"),
                         "model_before": swap.get("before"),
                         "model_after": post.get("model_after") or swap.get("after"),
                         "manifest_recorded": False,
                         "context_window_after": None,
                         "message": (f"asked for {req.model}; read back "
                                     f"{post.get('model_after') or swap.get('after') or 'unknown'} "
                                     "— choose the model again to retry"),
                         "detail": (
                             "the model change did not take — the being is "
                             f"not on the requested model ({_reason}) — "
                             "choose the model again")})
        if "window" in post["errors"]:
            logger.warning(
                "model update window restore failed (%s)"
                if post["window_rule"] == "api"
                else "model update local-window clamp failed (%s)",
                post["errors"]["window"])
        context_window_after = post["context_window_after"]
        manifest_recorded = bool(post["manifest_recorded"])
        if not manifest_recorded:
            logger.warning("model update manifest write failed (%s)",
                           post["errors"].get("manifest"))

        # The ANSWER follows the settlement (integration review I4, the WBC
        # apply's rule — manage_router model_apply): a window or a card
        # temperature that did not settle (written AND read back) is an
        # unfinished change, and this route used to answer ok:true anyway, so
        # the Lounge announced "model now …" and then refused the very retry
        # that finishes it. Now: the "failed partway" 500 — applied false,
        # settlement_owed true, the part named in the Threshold's sanitized
        # vocabulary ("window-failed (RegistryUnavailable)", "temperature-
        # failed (NotApplied)", …) and by key (`part`), with the model the
        # being is on now. The shared step kept runtime.model_pending for the
        # handle, so the identical request is the repair; the page keeps it
        # on screen with that one action. A record that alone failed keeps the
        # 200 below (manifest_recorded false — the being's own settings did
        # settle; the page offers the same repair). I7: a reasoning budget
        # that did not verify (the swap's mrt_preserved False) is the same
        # kind of unfinished change — "reasoning-failed".
        _unsettled = next((p for p in ("window", "temperature", "reasoning")
                           if p in post["errors"]), None)
        if _unsettled:
            _reason = f"{_unsettled}-failed ({post['errors'][_unsettled]})"
            _what = {"window": "window", "temperature": "card temperature",
                     "reasoning": "reasoning budget"}[_unsettled]
            return JSONResponse(
                status_code=500,
                content={"status": "error", "being": req.being,
                         "applied": False, "settlement_owed": True,
                         "reason": _reason, "part": _unsettled,
                         "model": req.model,
                         "model_before": swap.get("before"),
                         "model_after": swap.get("after"),
                         "manifest_recorded": manifest_recorded,
                         "context_window_after": context_window_after,
                         "detail": (
                             f"the model is set, but its {_what} did not "
                             f"settle ({_reason}) — choose Finish settling "
                             "in the Lounge, or apply the same model in the "
                             "Well-Being Center")})

        # Wire contract: the pre-FIXW5 success keys byte-same; the two new
        # read-backs (manifest record + window restore) ride as additive keys.
        return {"ok": True, "being": req.being, "model": req.model,
                "manifest_recorded": manifest_recorded,
                "context_window_after": context_window_after}

    ran = {"mutated": False}   # did _mutate return (the model line may have changed)?

    def _job():
        # The whole guarded part as ONE owned job on its own thread
        # (integration review I1): the lease is taken, held across the swap
        # and its settlement, and let go HERE. It used to be held by the
        # request coroutine around `await asyncio.to_thread(_mutate)`; a
        # request cancelled meanwhile released the lock and the lease at once
        # while the worker went on writing, and a second caller's completed
        # settlement could be overwritten by this one's tail.
        # Cross-process half (BUG-05): a Session / Orchestra-day turn holds the
        # flock lease, not this process's lock. Non-destructive pre-check for a
        # fast 409, then the non-blocking acquire — the pre-check→acquire race
        # loser meets the same byte-preserved 409 (the model_apply shape).
        if oc.lease_busy(req.being):
            return _busy()
        try:
            with oc.turn_lease(req.being, "lounge-mutation", blocking=False):
                try:
                    resp = _mutate()
                except Exception as e:
                    # Sanitized (parity with model_apply): the raw exception
                    # text never crosses — it can carry agent IDs. OCT-04: nor
                    # does it reach the log; the ref ties this body to the
                    # bounded log line.
                    detail = error_surface.public_detail(
                        logger, e, stage="model_update", being=req.being,
                        context={"model": req.model})
                    # Still inside the owned lease: reconcile an interrupted
                    # swap with actual state, never an assumed rollback.
                    try:
                        actual = model_swap._handle_of(
                            client.agents.retrieve(agent_id=agent_id).llm_config)
                        if not actual:
                            raise ValueError("model unavailable")
                    except Exception:
                        actual = None
                    try:
                        pending = model_swap.pending_settlement(being_config.load(req.being))
                        owed = pending is not None or actual is None
                    except Exception:
                        # An unreadable record cannot certify settlement, but
                        # does not invalidate a successful live model read.
                        owed = True
                    return JSONResponse(
                        status_code=500,
                        content={"status": "error", "being": req.being,
                                 "applied": False,
                                 "model_after": actual,
                                 "model_state_unknown": actual is None,
                                 "settlement_owed": owed,
                                 "part": "settings",
                                 "detail": (detail if actual else
                                            "The model state is unknown — refresh to check it. " + detail)})
                # A repair refused before any write also skips the generated
                # orientation refresh: its benign answer must write nothing.
                ran["mutated"] = not (isinstance(resp, dict) and (
                    resp.get("repair_superseded") or resp.get("model_state_unknown")))
                return resp
        except oc.LeaseUnresolved as e:
            # Nobody is mid-turn: an unsettled record pauses the being.
            return _lease_unresolved_409(req.being, e)
        except oc.LeaseBusy:
            return _busy()
        except turn_store_mod.TurnStoreUnreadable as e:
            # Raised by the lease itself, before _mutate ran (a fault inside
            # _mutate is caught and sanitized there): nothing was changed.
            raise _turn_store_unreadable_500(req.being, e, "model switch")

    lock = _get_lock(agent_id)
    if lock.locked():
        return _busy()
    # A free asyncio.Lock acquires without yielding on 3.12 — no await sits
    # between the .locked() check and this acquire (the model_apply shape), so
    # the check is race-safe against a converse/proxy turn starting underneath.
    # The lock is then HANDED to the job: _owned_job releases it on this loop
    # when the job ends, never when this request is cancelled.
    await lock.acquire()
    resp = await _owned_job("model-update", _job, lock=lock, being=req.being)
    if not ran["mutated"]:
        return resp                      # busy, or the sanitized 500
    # INN-06 Living Files: the passport's model/window lines just changed —
    # refresh the generated kit strictly AFTER the lock+lease released (a
    # fail-open courtesy; the success body above is returned byte-untouched;
    # the WBC apply routes carry the same hook via manage_router). An
    # unfinished settlement (I4) refreshes too: the model line did change.
    try:
        if await asyncio.to_thread(
                render_orientation.refresh_generated, client, req.being,
                agent_id):
            logger.info("orientation kit refreshed for %s", req.being)
    except Exception as e:
        logger.warning("orientation refresh skipped for %s (%s)",
                       req.being, type(e).__name__)
    return resp


# --- Pictures the Steward shared, so a reload still shows them (I-9) -------
#
# Two things may not be touched to solve this. Grant's stored message is his
# own words and never gains a housekeeping filename (IMG-08), and nothing here
# changes a byte of what is sent to Letta. The Hearth's own share note IS
# persisted, as a role:"system" row — but the canonical history reader asks
# Letta for user/assistant rows only, and widening that filter is a decision
# for the module that owns it, not for this route.
#
# So the Hearth keeps a small record of what it attached to which turn, and
# the transcript re-attaches the preview strip from that. Purely visual: the
# turn, the note and the stored history are exactly as they were.
#
# Four things make a record belong to ONE turn and no other. Digest and time
# proximity alone were not enough: the same words sent again without a picture
# inherited the first turn's, and so did the same words in another thread.
#
#   * the CONVERSATION it was sent in (target["conversation_key"] — the same
#     identity the turn store stamps; never a conversation_id);
#   * the moment it was sent, stamped BEFORE dispatch so it is at or before
#     the persisted row's own date;
#   * the SHA-256 of the dispatched text — the shape the turn store already
#     persists as request_hash, so this is no new kind of record;
#   * and a strict one-to-one claim at read time: the first user row at or
#     after the record's moment takes it, and nothing else can.
#
# The line is written only once the turn has actually been dispatched and
# streamed, so a send that never reached Letta leaves nothing behind to be
# inherited by a later turn that happens to repeat the words.
_SHARED_IMAGES_FILE = "shared_images.jsonl"
_SHARED_IMAGES_MAX_LINES = 2000      # bounded tail read; oldest simply age out
_SHARED_IMAGES_TAIL_BYTES = 256 * 1024   # the most we ever read back, ever
_SHARED_IMAGES_MAX_RECORD = 2048     # one line, written or read, can be no more
_SHARED_IMAGES_WINDOW_S = 120        # the persisted row lands right after the send
_SHARED_IMAGES_SKEW_S = 5            # the stamp truncates to whole seconds
# A page of history can only speak for turns inside it. When a record predates
# the whole page, the turn that owns it is somewhere further back — so the
# record is not offered here at all, and a later repeat of the same words
# cannot inherit it across a page boundary.
_SHARED_IMAGES_PAGE_GRACE_S = 15


def _shared_image_note(names: list[str]) -> str:
    """The Hearth's own sentence about a picture the Steward just shared.

    I-8: it used to say "Use your image_describe tool", which is a tool the
    groups are independent about — a being carrying only the Google pair, or
    no image group at all, was told by its own house to use something it does
    not have. The note names WHERE the file is (always true) and leaves the
    HOW conditional, so it reads honestly whatever the being carries.
    """
    n = len(names)
    return (
        f"The Steward has shared {'an image' if n == 1 else f'{n} images'} "
        f"with you. {'It is' if n == 1 else 'They are'} saved in your Images "
        f"folder as: {', '.join(names)}. If you carry a tool for describing "
        f"images, it can tell you what is in {'it' if n == 1 else 'them'}."
    )


def _shared_images_open(being_name: str, *, append: bool) -> int:
    """Open the record THROUGH the Steward directory, or raise.

    It lives under Steward/ beside the weather/almanac/inbox sidecars, for the
    same reasons: server-private, never a room the being reads, drained
    generically on probe teardown, SEC-003-contained before any write.

    But "server-private" is not a file TYPE. Put a FIFO at that name and an
    ordinary append blocks forever waiting for a reader — in a worker thread,
    with a turn's lease still held. So the leaf is opened relative to the
    directory's own descriptor, O_NOFOLLOW (never followed into another room),
    O_NONBLOCK (a FIFO fails or returns at once instead of parking the
    thread), and the fstat on the OPEN descriptor must say ordinary file.
    Every refusal raises; both callers read that as "there is no record".
    """
    steward = being_config.resolve_within(being_name, "Steward")
    if append:
        steward.mkdir(parents=True, exist_ok=True)
    dir_fd = os.open(str(steward), os.O_RDONLY | os.O_DIRECTORY)
    try:
        flags = os.O_NOFOLLOW | os.O_NONBLOCK
        flags |= ((os.O_WRONLY | os.O_APPEND | os.O_CREAT) if append
                  else os.O_RDONLY)
        fd = os.open(_SHARED_IMAGES_FILE, flags, 0o600, dir_fd=dir_fd)
    finally:
        os.close(dir_fd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("the share record is not an ordinary file")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _profile_conversation_key(being_name: str, label: str) -> str:
    """The conversation identity /api/converse stamps on a share record for a
    profile turn, rebuilt from the label the read endpoints carry. Mirrors the
    converse branch exactly (profile key, falling back to the label), so a
    record written by one and read by the other agrees."""
    try:
        profiles = being_config.conversation_profiles(being_name)
    except Exception:
        return f"profile:{label}"
    prof = next((p for p in profiles
                 if isinstance(p, dict) and p.get("label") == label), None)
    return f"profile:{(prof or {}).get('key') or label}"


def _shared_images_entry(text: str, images: list[str],
                         conversation_key: str) -> dict:
    """Build the record for a turn that is ABOUT to be sent — no I/O.

    The moment is stamped here, before dispatch, so it is at or before the
    date Letta gives the persisted user row. _shared_images_commit writes it
    only once that turn has actually gone."""
    return {
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "digest": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "images": list(images),
        "conversation": conversation_key,
    }


def _shared_images_commit(being_name: str, entry: dict) -> None:
    """Append one prepared record. Never raises — the worst case of a lost
    line is a transcript without its preview strip, never a lost turn.

    Size-capped: four validated filenames, a digest and a key cannot come
    near the cap, so anything that does is malformed and is dropped rather
    than grown into the file. Append-only, one short write, so a concurrent
    reader sees either the whole line or none of it."""
    try:
        blob = (json.dumps(entry, ensure_ascii=False, sort_keys=True)
                + "\n").encode("utf-8")
        if len(blob) > _SHARED_IMAGES_MAX_RECORD:
            logger.warning("shared-image record too large for %s", being_name)
            return
        fd = _shared_images_open(being_name, append=True)
        try:
            view = memoryview(blob)
            while view:
                view = view[os.write(fd, view):]
        finally:
            os.close(fd)
    except Exception:
        logger.warning("shared-image record skipped for %s", being_name)


def _shared_images_load(being_name: str) -> list[dict]:
    """Read the TAIL of the record — at most _SHARED_IMAGES_TAIL_BYTES, never
    the whole file, however long the house has been keeping one. FAIL-OPEN:
    [] on absence, refusal or corruption.

    The cost of the bound, said plainly: a house that has shared more than
    roughly a thousand pictures stops getting the preview strip on its very
    oldest turns. Nothing is deleted — those pictures are still in the being's
    Images folder, and the transcript still names them.
    """
    start = 0
    try:
        fd = _shared_images_open(being_name, append=False)
    except Exception:
        return []
    try:
        size = os.fstat(fd).st_size
        start = max(0, size - _SHARED_IMAGES_TAIL_BYTES)
        if start:
            os.lseek(fd, start, os.SEEK_SET)
        chunks: list[bytes] = []
        remaining = _SHARED_IMAGES_TAIL_BYTES
        while remaining > 0:
            part = os.read(fd, min(remaining, 65536))
            if not part:
                break
            chunks.append(part)
            remaining -= len(part)
    except OSError:
        return []
    finally:
        os.close(fd)
    lines = b"".join(chunks).decode("utf-8", errors="replace").splitlines()
    if start and lines:
        lines = lines[1:]          # the seek landed mid-line; that one is half
    out: list[dict] = []
    for raw in lines[-_SHARED_IMAGES_MAX_LINES:]:
        # Bound the parse as well as the read: a single absurd line is
        # skipped before json sees it.
        if not raw or len(raw) > _SHARED_IMAGES_MAX_RECORD:
            continue
        try:
            rec = json.loads(raw)
        except Exception:
            continue
        if not isinstance(rec, dict):
            continue
        at, digest, names = rec.get("at"), rec.get("digest"), rec.get("images")
        conversation = rec.get("conversation")
        # A record with no conversation identity cannot be placed in one, so
        # it is dropped rather than offered to every thread of this being.
        if not (isinstance(at, str) and isinstance(digest, str)
                and isinstance(names, list)
                and isinstance(conversation, str) and conversation):
            continue
        # Re-validate on the way OUT as well as on the way in: this file is a
        # cache of filenames, and only a name the serving route would accept
        # may ever reach a src attribute.
        clean = [n for n in names
                 if isinstance(n, str) and _IMAGE_FILE_RE.match(n)][:4]
        if not clean:
            continue
        try:
            when = datetime.fromisoformat(at)
        except ValueError:
            continue
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        out.append({"at": when, "digest": digest, "images": clean,
                    "conversation": conversation})
    return out


# Strong references to in-flight share-record writes (the turn-owner idiom):
# a bare create_task result can be garbage-collected mid-run.
_shared_image_writes: set[asyncio.Task] = set()


def _record_shared_images(being_name: str, entry: dict) -> None:
    """Write one prepared record OFF the turn's path.

    Deliberately not awaited: recording what a picture went with is a
    courtesy to a future reload, and a courtesy must never be able to hold up
    — or fail — the turn the Steward is actually having. _shared_images_commit
    swallows its own errors; this only decides when it runs.
    """
    try:
        task = asyncio.get_running_loop().create_task(
            asyncio.to_thread(_shared_images_commit, being_name, entry))
    except RuntimeError:                      # no running loop: nothing to do
        return
    _shared_image_writes.add(task)
    task.add_done_callback(_shared_image_writes.discard)


def _row_moment(row: dict) -> "datetime | None":
    created = row.get("created_at")
    if not isinstance(created, datetime):
        return None
    return created if created.tzinfo else created.replace(tzinfo=timezone.utc)


def _attach_shared_images(rows: list[dict], records: list[dict],
                          conversation_key: str | None) -> None:
    """Give each user row back the pictures that went with it, in place.

    One record reaches at most one row, and one row takes at most one record.
    A record belongs to the FIRST user row at or after the moment it was
    stamped, in the SAME conversation, whose text matches its digest, within
    a couple of minutes. So the same words sent again — with no picture, or
    in another thread, or after a send that never went — find nothing left to
    claim, because the one record that existed was already spoken for.

    Page-independent: a record older than everything on this page belongs to a
    turn that is not here, and is skipped rather than handed to a later repeat.
    """
    if not records or not conversation_key:
        return
    mine = sorted((r for r in records if r["conversation"] == conversation_key),
                  key=lambda r: r["at"])
    if not mine:
        return
    moments = [m for m in (_row_moment(r) for r in rows) if m is not None]
    page_start = min(moments) if moments else None
    taken: set[int] = set()
    for rec in mine:
        if (page_start is not None
                and (page_start - rec["at"]).total_seconds()
                > _SHARED_IMAGES_PAGE_GRACE_S):
            continue
        for i, row in enumerate(rows):
            if i in taken or row.get("role") != "user":
                continue
            when = _row_moment(row)
            if when is None:
                continue
            delta = (when - rec["at"]).total_seconds()
            if delta < -_SHARED_IMAGES_SKEW_S or delta > _SHARED_IMAGES_WINDOW_S:
                continue
            if hashlib.sha256((row.get("content") or "").encode("utf-8")
                              ).hexdigest() != rec["digest"]:
                continue
            taken.add(i)
            row["shared_images"] = list(rec["images"])
            break


# O2-09: how many RAW rows the history view's FIRST page asks for, newest end,
# in one request. The view used to read the whole conversation from Letta on
# every being select, Reload and page load (ceil(raw_rows / 100) + 1 requests)
# and then keep the newest `limit` rows. `limit` on the wire counts RAW rows
# (reasoning, tool calls and returns included) and the type filter lands
# after it, so this is a budget, not a row count.
HISTORY_FIRST_PAGE_RAW_ROWS = 1000


def _history_rows(agent_id: str, *, mode: str, conversation_id: str | None,
                  first_page_of: int | None) -> list[Any]:
    """The rows a history view shapes, oldest-first.

    first_page_of=N (no `before` cursor): try ONE bounded read of the newest
    end. When it holds at least N transcript rows, those are exactly the rows
    the whole read would have ended with — the page built from them is the
    same page, and it is as full as the page size, so the Lounge still offers
    "Load earlier". When it holds fewer (a short conversation, a stretch of
    tool work, or a Letta that returns fewer rows than asked), or cannot be
    read, the whole read answers as before: never a shorter page than today.
    first_page_of=None ("Load earlier"): the whole read, unchanged.
    Synchronous; call via asyncio.to_thread."""
    if first_page_of is not None:
        try:
            tail = conversation_history.recent_visible_tail(
                client, agent_id, mode=mode, conversation_id=conversation_id,
                raw_limit=HISTORY_FIRST_PAGE_RAW_ROWS)
        except Exception as e:
            logger.info("history first page: the bounded read failed (%s)",
                        type(e).__name__)
            tail = None
        if tail is not None and sum(
                1 for m in tail if getattr(m, "message_type", None)
                in ("user_message", "assistant_message")) >= first_page_of:
            # Which read served, never which rows (the read-back's rule).
            logger.info("history first page served by tail")
            return tail
        logger.info("history first page served by full read")
    return conversation_history.list_visible_messages(
        client, agent_id, mode=mode, conversation_id=conversation_id)


@app.get("/api/history")
async def history(
    being: str = "",
    conversation: str = "primary",
    before: str | None = None,
    limit: int = 200,
) -> list[dict]:
    """Return persisted user/assistant messages for a being.

    Args:
      being:    Being NAME. NAME-keyed (AGENTS.md §2.1): the server resolves
                the Letta agent_id from the manifest; the raw id never crosses
                the wire.
      before:   Optional ISO-8601 timestamp. If given, returns only
                messages at or older than this cursor — a row sharing the
                cursor's timestamp is returned again and the page skips the
                ids it already drew (used by the
                UI's "Load earlier" pagination).
      limit:    Max messages to return (default 200; capped at 1000).

    Returns oldest-first (P2 finding #8). The slice is the last `limit`
    entries of the filtered set, so each page is the chunk immediately
    preceding `before` (or the tail, when `before` is absent).

    Filters out reasoning/tool/system events — those render as live cue
    strip entries during streaming and aren't part of the transcript
    pane that shows on agent select.

    A stored compaction summary (Letta keeps it as a user_message) comes back
    with role "summary" and its readable text — never role "user" (O2-01).

    A user turn that the Steward shared pictures with carries them back as a
    `shared_images` list (I-9) — metadata beside the row, never inside its
    text, which stays exactly the words that were typed.

    Each reply row carries `model`: the model handle Letta recorded for the
    step that wrote it, or None when there is none (a moved-in turn).

    Probe finding (probes/probe_history.py): messages.list returns
    chronological order; persisted-message timestamp lives on `date`,
    not `created_at`.
    """
    if not being or not being.strip():
        raise HTTPException(
            status_code=400,
            detail="being query parameter required",
        )
    if conversation != "primary":
        raise HTTPException(status_code=400, detail="only conversation=primary is supported")
    agent_id = await asyncio.to_thread(_resolve_agent_id, being)
    target = await asyncio.to_thread(_resolve_primary, being)

    limit = max(1, min(int(limit), 1000))
    before_clean = (before or "").strip() or None
    before_dt: datetime | None = None
    if before_clean:
        try:
            before_dt = datetime.fromisoformat(before_clean)
        except ValueError:
            raise HTTPException(
                status_code=400,
                detail=f"before must be an ISO-8601 timestamp, got: {before_clean!r}",
            )
        # `m.date` is tz-aware UTC (probe C1) — make the cursor comparable.
        if before_dt.tzinfo is None:
            before_dt = before_dt.replace(tzinfo=timezone.utc)

    def fetch() -> list[Any]:
        return _history_rows(
            agent_id, mode=target["mode"],
            conversation_id=target["conversation_id"],
            first_page_of=limit if before_dt is None else None)

    try:
        messages = await asyncio.to_thread(fetch)
    except Exception as e:
        # OCT-04: the type only — the SDK text can carry ids or message text.
        logger.warning(
            "messages.list failed for being=%s: %s",
            being, type(e).__name__,
        )
        raise HTTPException(
            status_code=404,
            detail=f"history unavailable for being: {being}",
        )

    allowed = {"user_message", "assistant_message"}
    out: list[dict] = []
    for m in messages:
        mtype = getattr(m, "message_type", None)
        if mtype not in allowed:
            continue
        role = "user" if mtype == "user_message" else "assistant"
        content = conversation_history.message_text(m)
        # Strip Letta Code's injected <system-reminder> blocks from user turns
        # so the permission/agent/env preamble never reaches the transcript
        # (Probe 7). No-op for messages without a block; user_message only.
        if mtype == "user_message":
            content = strip_system_reminders(content)
        # O2-01: a compaction summary is stored as a user_message. It is the
        # being's memory record, never something the Steward said.
        summary = conversation_history.compaction_summary_text(m)
        if summary is not None:
            role, content = conversation_history.SUMMARY_ROLE, summary
        # Defense-in-depth follow-up: consider applying strip_system_reminders in
        # letta_dispatcher.py user_message handling if Letta-Code-driven conversation
        # replay is ever added (not needed for current converse flow).
        # Persisted-message timestamp is `date` (probe Q4): a tz-aware
        # UTC datetime, not a string — compare against the parsed cursor.
        created_at = getattr(m, "date", None)
        if before_dt and created_at and created_at > before_dt:
            continue  # newer than the cursor; a row that shares it is kept
        out.append({
            # P2-S8: a stable opaque key, never the raw Letta message id.
            "id": _public_message_key(getattr(m, "id", None)),
            "role": role,
            "content": content,
            "created_at": created_at,
        })
    page = out[-limit:]
    _attach_shared_images(
        page, await asyncio.to_thread(_shared_images_load, being),
        target.get("conversation_key"))
    await asyncio.to_thread(_attach_reply_models, page, _reply_steps(messages))
    return page


@app.get("/api/profiles")
async def list_profiles(being: str = "") -> dict:
    """List a being's conversation profiles — LABEL-FACING only (AGENTS.md §2.1).

    Returns being_config.conversation_profiles(being), which structurally omits
    conversation_id and never carries block values — so this response can never
    leak a cid. A being with no profiles returns an empty list (the single-thread
    default is unchanged). Keyed by being NAME (the manifest key); the server
    resolves agent_id / conversation_id internally elsewhere, never here.
    """
    name = (being or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="being query parameter required")
    try:
        profiles = await asyncio.to_thread(being_config.conversation_profiles, name)
        primary = await asyncio.to_thread(_resolve_primary, name)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail=f"being not found: {name}")
    except ValueError:
        # generic detail — never echo the YAML path / parser text
        raise HTTPException(status_code=400, detail=f"invalid being config: {name}")
    return {"being": name, "profiles": profiles,
            "primary_conversation": _public_primary(primary)}


@app.get("/api/primary-conversation")
async def primary_conversation_status(being: str = "") -> dict:
    """Name-keyed, transcript-free Primary Conversation metadata."""
    name = (being or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="being query parameter required")
    target = await asyncio.to_thread(_resolve_primary, name)
    return {"being": name, "conversation": _public_primary(target),
            "status": "ready"}


@app.get("/api/place")
async def place(being: str = "") -> dict:
    """Name-keyed, read-only: where this being is, for the phone's status line.

    The Primary Conversation's label, the EXACT model handle the being is on
    (the one Letta holds when it answers in time, else the house's record —
    `model_source` says which), the menu's label for it, whether it is local
    or hosted, who serves it when the house can name that
    (scripts/place_read.py), and for a roster llama.cpp body whether its
    server is up, loading or not running. A llama.cpp body is called local,
    given a machine and a state ONLY when Letta's provider row for it is
    recorded at this machine's own port; otherwise all three are unknown. `busy` is this process's view of a
    turn in flight (the registry and the per-agent lock, looked at, never
    taken); a day or Session in another process does not show here.

    A being that does not exist, or has no Primary Conversation, answers
    exactly as /api/primary-conversation does. No agent id, conversation id,
    address or key is in the answer (AGENTS.md §2.1). Takes no lock and no
    lease, writes nothing, calls no model; the turn-time refusals stay the
    authority.
    """
    name = (being or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="being query parameter required")
    target = await asyncio.to_thread(_resolve_primary, name)
    recorded = await asyncio.to_thread(_place_recorded_model, name, target)
    try:
        agent_id = await asyncio.to_thread(being_config.agent_id_for, name)
    except Exception:
        agent_id = None
    if not (isinstance(agent_id, str) and agent_id):
        agent_id = None
    live = None
    if agent_id is not None:
        live = await _place_bounded(
            (name, "model"), _PLACE_LETTA_READ_S,
            _turn_model_handle, agent_id, target.get("conversation_id"))
    live = live if isinstance(live, str) and live else None
    model = live or recorded
    kind = await asyncio.to_thread(place_read.classify, model)
    label = None
    if model:
        shown = await asyncio.to_thread(_model_display_name, model)
        if shown not in (model, local_body.alias_of(model)):
            label = shown
    hosting = kind["hosting"]
    if hosting == "hosted" or kind["engine"] == "ollama":
        # Ollama loads a model when it is asked for one: there is no "not
        # running" to see (scripts/local_body.py).
        model_state = "n/a"
    elif kind["engine"] == "llama.cpp":
        # The roster says this body is local; Letta's provider row decides.
        # Not confirmed (re-pointed elsewhere, Letta silent, out of time):
        # where it runs is "unknown" — never the Desktop guess.
        looked = await _place_bounded(
            (name, "look"), _PLACE_LOCAL_LOOK_S, _place_local_look, model)
        here, model_state = looked if isinstance(looked, tuple) else (False, "unknown")
        if not here:
            hosting, model_state = "unknown", "unknown"
    else:
        model_state = "unknown"
    try:
        busy = name in turn_registry.snapshot()
        if not busy and agent_id is not None:
            lock = _agent_locks.get(agent_id)
            busy = bool(lock is not None and lock.locked())
    except Exception:
        busy = None
    return {
        "being": name,
        "conversation_label": _public_primary(target).get("label"),
        "model": model,
        "model_label": label,
        "model_source": "letta" if live else ("record" if model else None),
        "hosting": hosting,
        "engine": kind["engine"],
        "route": kind["route"],
        "provider": kind["provider"],
        "provider_basis": kind["provider_basis"],
        "machine": _PLACE_MACHINE_LABEL if hosting == "local" else None,
        "model_state": model_state,
        "busy": busy,
    }


@app.get("/api/turn-status")
async def turn_status(being: str = "", turn_id: str = "",
                      conversation: str = "primary") -> dict:
    """Reconcile one Primary Conversation turn without dispatching anything."""
    name = (being or "").strip()
    if not name or not turn_id:
        raise HTTPException(status_code=400, detail="being and turn_id are required")
    if conversation != "primary":
        raise HTTPException(status_code=400, detail="only conversation=primary is supported")
    try:
        name = being_config._safe_being_name(name)
    except ValueError:
        raise HTTPException(status_code=400, detail="invalid being config")
    canonical_turn_id = _turn_id(turn_id)
    record = await asyncio.to_thread(
        _turn_store().status_for_turn_id, name, canonical_turn_id)
    if record is None:
        raise HTTPException(status_code=404, detail="turn not found")
    if record["state"] in ("in_progress", "uncertain"):
        _kick_reconcile(name)   # OCT-02: a status poll can wake the recovery
    out = {
        "being": name, "turn_id": canonical_turn_id,
        "conversation": {"key": record["conversation_key"]},
        "state": record["state"], "status": record["status"],
        "persisted": record["state"] == "completed",
    }
    if record["state"] == "completed":
        out["canonical_final_text"] = record["final_text"] or ""
    return out


def _shape_thread_messages(messages: list, before_dt: "datetime | None",
                           limit: int,
                           shared: list[dict] | None = None,
                           conversation_key: str | None = None) -> list[dict]:
    """Leak-safe shaping for a conversation thread's messages — used by BOTH
    profile endpoints. Mirrors /api/history's shaping but NEVER passes a raw
    message object through (a Message can carry conversation_id): it copies ONLY
    {id, role, content, created_at}, filtered to user/assistant, oldest-first,
    before/limit paginated — `id` being the message's opaque key (P2-S8), never
    the raw Letta id. (/api/history itself is left untouched.) Both callers
    then add each reply's `model` (_attach_reply_models).

    `shared` is the caller's already-loaded share record (I-9) and
    `conversation_key` is the thread it is being read for; the file read stays
    in the caller's thread, and a caller that passes neither gets the prior
    behaviour exactly.

    Input is the order="asc" + user/assistant-filtered view (probe-confirmed:
    complete, oldest-first, recent-safe — default/desc duplicate and mis-order).
    De-dupes by message id defensively (asc can repeat a row).
    """
    allowed = {"user_message", "assistant_message"}
    out: list[dict] = []
    seen: set = set()
    for m in messages:
        mtype = getattr(m, "message_type", None)
        if mtype not in allowed:
            continue
        # id-dedup: skip repeats, but NEVER let a missing id (None) collapse
        # distinct messages — treat each None as its own message via a sentinel.
        mid = getattr(m, "id", None)
        key = mid if mid is not None else object()
        if key in seen:
            continue
        seen.add(key)
        role = "user" if mtype == "user_message" else "assistant"
        content = getattr(m, "content", None) or ""
        if isinstance(content, list):
            parts: list[str] = []
            for p in content:
                text = getattr(p, "text", None)
                if text:
                    parts.append(text)
            content = "".join(parts)
        if mtype == "user_message":
            content = strip_system_reminders(content)
        # O2-01: as in /api/history — a compaction summary is not the Steward.
        summary = conversation_history.compaction_summary_text(m)
        if summary is not None:
            role, content = conversation_history.SUMMARY_ROLE, summary
        created_at = getattr(m, "date", None)
        if before_dt and created_at and created_at > before_dt:
            continue
        out.append({
            # P2-S8: the same opaque key /api/history gives this message.
            "id": _public_message_key(mid),
            "role": role,
            "content": content,
            "created_at": created_at,
        })
    page = out[-limit:]
    _attach_shared_images(page, shared or [], conversation_key)
    return page


@app.post("/api/profiles/enter")
async def enter_profile(req: ProfileEnterRequest) -> dict:
    """Enter a conversation profile BY LABEL — resolve (create on first entry)
    the thread server-side and return its history. LABEL-ONLY (AGENTS.md §2.1):
    conversation_id is resolved/persisted internally and never appears in the
    request, response, logs, or error text. Serializes under the SAME per-agent
    lock /api/converse + the proxy use, and — P2-S4 — the cross-process turn
    lease (non-blocking, like /api/profiles/model, with the same 409 bodies), so
    a Session / Orchestra day / Hands turn, or a turn left unresolved by a
    crash, holds a first entry's thread creation off.
    """
    being = (req.being or "").strip()
    label = (req.label or "").strip()
    if not being or not label:
        raise HTTPException(status_code=400, detail="being and label are required")

    # name -> agent_id (manifest); the 5b-i guard also fires here on a bad name
    try:
        agent_id = await asyncio.to_thread(being_config.agent_id_for, being)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail=f"being not found: {being}")
    except ValueError:
        raise HTTPException(status_code=400, detail=f"invalid being: {being}")
    except KeyError:
        raise HTTPException(status_code=404, detail=f"being not available: {being}")

    # archived guard — reuse /api/converse's detection
    archived = await asyncio.to_thread(_archived_agent_ids)
    if agent_id in archived:
        raise HTTPException(status_code=403, detail="archived being is not available")

    # Same per-agent lock as /api/converse. Acquire is non-yielding when free,
    # so the locked() check is race-safe in single-event-loop asyncio.
    lock = _get_lock(agent_id)
    if lock.locked():
        raise HTTPException(status_code=409, detail="being is busy; try again")
    await lock.acquire()
    # P2-S4: the cross-process turn lease too, exactly as the sibling
    # /api/profiles/model takes it (holder "profile-enter"). Fix round 1
    # (Codex M1): the lease, the thread create and its manifest record run
    # as ONE job on its own thread (_profile_enter_job), so a request
    # cancelled mid-create releases nothing early and orphans nothing.
    created, msgs = await _owned_job("profile-enter", _profile_enter_job,
                                     being, label, agent_id, lock=lock, being=being)
    history = _shape_thread_messages(
        msgs, None, 200,
        await asyncio.to_thread(_shared_images_load, being),
        await asyncio.to_thread(_profile_conversation_key, being, label))
    await asyncio.to_thread(_attach_reply_models, history, _reply_steps(msgs))

    return {"being": being, "label": label, "created": created, "history": history}


# Said to the Steward when a profile's thread create got no clear answer. Plain
# words, no identifiers. Ordinary re-entry neither creates nor adopts a thread.
_THREAD_CREATE_LOST = (
    "We could not tell whether this thread was started. No second thread "
    "will be started automatically. Re-open the being before trying again.")


def _profile_enter_job(being: str, label: str, agent_id: str) -> tuple[bool, list]:
    """The part of a profile entry that can create the profile's thread, run by
    _owned_job on its own thread (P2-S4, fix round 1): take the being's turn
    lease non-blocking (the /api/profiles/model 409 bodies), resolve the
    thread, create it on first entry and record it in the manifest (or delete
    it again if the record fails), read its messages — and only then let go of
    the lease. A request cancelled meanwhile releases nothing early and leaves
    no created thread unrecorded. Returns (created, the thread's messages)."""
    try:
        lease_cm = oc.turn_lease(being, "profile-enter", blocking=False)
        lease_cm.__enter__()
    except oc.LeaseBusy as e:
        raise HTTPException(status_code=409,
                            detail=_lease_refusal_detail(being, e))
    except turn_store_mod.TurnStoreUnreadable as e:
        raise _turn_store_unreadable_500(being, e, "conversation enter")
    try:
        try:
            cid = being_config.conversation_id_for(being, label)
        except KeyError:
            raise HTTPException(status_code=404, detail=f"unknown profile label: {label}")

        created = False
        if cid is None:
            # profile's pinned model from the label-facing list (cid-free).
            # Label match is strip-then-exact + dict-guarded — IDENTICAL to
            # conversation_id_for / set_conversation_id so they never disagree.
            profiles = being_config.conversation_profiles(being)
            prof = next((p for p in profiles
                         if isinstance(p.get("label"), str)
                         and p["label"].strip() == label), None)
            if prof is None:
                raise HTTPException(status_code=404, detail=f"unknown profile label: {label}")
            model = prof.get("model")
            # model= ONLY: per-conversation context_window_limit is non-functional
            # (probe); blocks stay shared Core (no isolated_block_labels);
            # per-profile model_settings is a later refinement.
            kwargs = {"agent_id": agent_id}
            if model:
                kwargs["model"] = model
            if being_config.conversation_create_unsure(being, label):
                raise HTTPException(status_code=502, detail=_THREAD_CREATE_LOST)
            # Persist before dispatch under this lease. A crash or failed save
            # cannot leave the next process seeing a clean first-create state.
            being_config.mark_conversation_create_unsure(being, label)
            try:
                conv = one_shot_client(client).conversations.create(**kwargs)
            except Exception as exc:
                if write_outcome_unknown(exc):
                    raise HTTPException(status_code=502, detail=_THREAD_CREATE_LOST) from exc
                if isinstance(exc, APIConnectionError) or isinstance(exc, APIStatusError):
                    # The classifier established a pre-dispatch connection
                    # failure or definite refusal; only these allow a new try.
                    being_config.clear_conversation_create_unsure(being, label)
                raise
            new_cid = getattr(conv, "id", None)
            if not isinstance(new_cid, str) or not new_cid.strip():
                # Letta answered but named no usable thread: it may still exist.
                raise HTTPException(status_code=502, detail=_THREAD_CREATE_LOST)
            # Persist ONLY after a successful create. If persist fails, delete the
            # just-created thread so we don't orphan it and the manifest stays null
            # (clean retry), then surface the error.
            try:
                being_config.set_conversation_id(being, label, new_cid)
            except Exception:
                try:
                    client.conversations.delete(new_cid)
                except Exception:
                    raise HTTPException(status_code=502, detail=_THREAD_CREATE_LOST)
                being_config.clear_conversation_create_unsure(being, label)
                raise
            cid = new_cid
            created = True

        msgs = conversation_history.list_visible_messages(
            client, agent_id, mode="profile", conversation_id=cid)
        return created, msgs
    finally:
        lease_cm.__exit__(None, None, None)


@app.post("/api/profiles/model")
async def switch_profile_model(req: ProfileModelRequest) -> dict:
    """Switch the model of ONE conversation profile, live + manifest, BY LABEL.

    Re-pins the live thread with conversations.update(cid, model=…) — the
    per-conversation swap proven to take on the next turn with no recreate and no
    history loss (HEARTH_STATE §6). It NEVER uses the agent-level two-step
    llm_config swap (that would change every thread of the being).

    LABEL-ONLY (AGENTS.md §2.1): conversation_id is resolved internally and never
    appears in the request, response, logs, or error text. Serializes under the
    SAME per-agent lock /api/profiles/enter + /api/converse use (it touches the
    live thread), so it never races a turn. The lock, the turn lease and the
    whole re-pin + commit + rollback sequence belong to ONE owned job
    (_profile_model_job; integration review I1): a request cancelled mid-way
    leaves the job running to its end with both held.

    Order mirrors enter_profile's create-then-persist-or-rollback discipline so
    the live thread and the manifest can't silently diverge: live re-pin FIRST,
    then the atomic manifest write; if the manifest write fails, roll the live
    thread back to the old model (the manifest — the source of truth — stays
    old, so a clean retry is possible). A seeded-but-never-entered profile
    (no thread yet) takes the manifest-only path; the thread is created on the
    new model at first /enter.
    """
    being = (req.being or "").strip()
    label = (req.label or "").strip()
    new_model = (req.model or "").strip()
    if not being or not label:
        raise HTTPException(status_code=400, detail="being and label are required")
    if not new_model:
        raise HTTPException(status_code=400, detail="model is required")

    # model must be in the curated allow-list (same file /api/models serves).
    allow = await asyncio.to_thread(_model_allowlist)
    if not allow:
        raise HTTPException(status_code=503, detail="model allow-list unavailable")
    if new_model not in allow:
        raise HTTPException(status_code=400, detail="model is not in the allow-list")

    # name -> agent_id (manifest); the 5b-i guard also fires here on a bad name.
    try:
        agent_id = await asyncio.to_thread(being_config.agent_id_for, being)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail=f"being not found: {being}")
    except ValueError:
        raise HTTPException(status_code=400, detail=f"invalid being: {being}")
    except KeyError:
        raise HTTPException(status_code=404, detail=f"being not available: {being}")

    archived = await asyncio.to_thread(_archived_agent_ids)
    if agent_id in archived:
        raise HTTPException(status_code=403, detail="archived being is not available")

    # Validate the label lock-free. The job re-reads its model under the lease
    # for the no-op check and rollback target; this preparation can go stale.
    profiles = await asyncio.to_thread(being_config.conversation_profiles, being)
    prof = next((p for p in profiles if p.get("label") == label), None)
    if prof is None:
        raise HTTPException(status_code=404, detail=f"unknown profile label: {label}")

    # The one-local-model rule, as on the Lounge dropdown and the Well-Being
    # Center's apply (Kimi M2): a profile's thread runs on the same graphics
    # card. Refused here, before the lock and the lease — nothing changed.
    # Choosing the model the profile already has is a no-op and is not asked.
    if prof.get("model") != new_model:
        _held_by = await asyncio.to_thread(_model_switch_refusal, being, new_model)
        if _held_by:
            raise HTTPException(status_code=409, detail=_held_by.rstrip("."))

    lock = _get_lock(agent_id)
    if lock.locked():
        raise HTTPException(status_code=409, detail="being is busy; try again")
    # Free: acquired without yielding, then HANDED to the job below — it is
    # released on this loop when the job ends, never when this request is
    # cancelled (integration review I1; the profile-entry shape).
    await lock.acquire()
    return await _owned_job("profile-model", _profile_model_job,
                            being, label, new_model,
                            lock=lock, being=being)


def _profile_model_job(being: str, label: str, new_model: str) -> dict:
    """The live part of a profile model switch, run by _owned_job on its own
    thread (integration review I1 / closure audit rank 1 — the
    _profile_enter_job shape): take the being's turn lease non-blocking (the
    same 409 bodies), re-pin the live thread, commit the manifest — rolling
    the thread back if that write fails — and only then let go of the lease.

    The route used to do this in the request coroutine, around three
    `asyncio.to_thread` awaits. A request cancelled during the re-pin released
    the lock and the lease at once while the worker went on, and never reached
    the manifest commit or the rollback: the live thread on the new model, the
    settings file on the old one, and no DIVERGENCE line to say so. Here the
    sequence cannot be cut between its steps by the request going away."""
    try:
        # OCT-02 (Grok G6): the cross-process turn lease too, non-blocking like
        # the Lounge model switch. A Session / day / Hands turn holds it, and
        # after a crash an unresolved turn refuses it — so a re-pin never writes
        # the live thread on top of a run that may still be going.
        lease_cm = oc.turn_lease(being, "profile-model", blocking=False)
        lease_cm.__enter__()
    except oc.LeaseBusy as e:
        raise HTTPException(status_code=409,
                            detail=_lease_refusal_detail(being, e))
    except turn_store_mod.TurnStoreUnreadable as e:
        raise _turn_store_unreadable_500(being, e, "conversation model")
    try:
        # Preparation only validates the label. The no-op and rollback value
        # must describe the CURRENT profile inside this ownership boundary.
        profiles = being_config.conversation_profiles(being)
        prof = next((p for p in profiles if p.get("label") == label), None)
        if prof is None:
            raise HTTPException(status_code=404, detail=f"unknown profile label: {label}")
        old_model = prof.get("model")
        if old_model == new_model:
            return {"being": being, "label": label, "model": new_model, "switched": False}
        try:
            cid = being_config.conversation_id_for(being, label)
        except KeyError:
            raise HTTPException(status_code=404, detail=f"unknown profile label: {label}")

        # cid-None: seeded-but-never-entered -> manifest-only; lazy create on the
        # new model at first /enter. No live thread to re-pin.
        if cid is None:
            try:
                being_config.update_profile_fields(being, label, model=new_model)
            except ValueError as e:
                # OCT-04: the Hearth's own validation sentence passes; any
                # other ValueError text never does (error_surface).
                raise HTTPException(status_code=400, detail=error_surface.validation_detail(
                    logger, e, stage="profile_write", being=being))
            except Exception:
                logger.warning("profile model write failed (manifest-only path)")
                raise HTTPException(
                    status_code=500,
                    detail="model could not be recorded; nothing changed")
            return {"being": being, "label": label, "model": new_model, "switched": True}

        # 1. LIVE re-pin first (volatile, proven reversible).
        try:
            client.conversations.update(conversation_id=cid, model=new_model)
        except Exception:
            logger.warning("conversations.update (live re-pin) failed")
            raise HTTPException(
                status_code=502,
                detail="could not switch the live conversation; nothing changed")

        # 2. DURABLE manifest commit second (atomic).
        try:
            being_config.update_profile_fields(being, label, model=new_model)
        except Exception as exc:
            # 3. Roll the live thread back to old so the two can't diverge. The
            #    manifest (source of truth) is still old -> a clean retry.
            restored = False
            try:
                client.conversations.update(conversation_id=cid, model=old_model)
                restored = True
            except Exception:
                logger.error(
                    "DIVERGENCE: manifest write failed AND live rollback failed "
                    "for %s/%s (manifest=%r, live=%r) — next switch reconciles",
                    being, label, old_model, new_model)
            # OCT-04: only the Hearth's own validation sentence crosses.
            detail = error_surface.validation_detail(
                logger, exc, stage="profile_write", being=being) if isinstance(
                    exc, ValueError) else (
                "model could not be recorded; live conversation restored" if restored else
                "model could not be recorded; live conversation could not be restored — retry the model change")
            code = 400 if isinstance(exc, ValueError) else 500
            raise HTTPException(status_code=code, detail=detail)

        return {"being": being, "label": label, "model": new_model, "switched": True}
    finally:
        lease_cm.__exit__(None, None, None)


@app.get("/api/profiles/history")
async def profile_history(
    being: str = "",
    label: str = "",
    before: str | None = None,
    limit: int = 200,
) -> dict:
    """Thread history for a profile BY LABEL. LABEL-ONLY — no conversation_id in
    the response/logs. An unseeded profile (no thread yet) returns an empty
    history, NOT an error. No lock (read-only; mirrors /api/history).
    """
    being = (being or "").strip()
    label = (label or "").strip()
    if not being or not label:
        raise HTTPException(status_code=400, detail="being and label are required")

    limit = max(1, min(int(limit), 1000))
    before_clean = (before or "").strip() or None
    before_dt: datetime | None = None
    if before_clean:
        try:
            before_dt = datetime.fromisoformat(before_clean)
        except ValueError:
            raise HTTPException(
                status_code=400,
                detail=f"before must be an ISO-8601 timestamp, got: {before_clean!r}")
        if before_dt.tzinfo is None:
            before_dt = before_dt.replace(tzinfo=timezone.utc)

    try:
        cid = await asyncio.to_thread(being_config.conversation_id_for, being, label)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail=f"being not found: {being}")
    except ValueError:
        raise HTTPException(status_code=400, detail=f"invalid being: {being}")
    except KeyError:
        raise HTTPException(status_code=404, detail=f"unknown profile label: {label}")

    if cid is None:
        return {"being": being, "label": label, "history": []}

    def _list():
        agent_id = being_config.agent_id_for(being)
        return _history_rows(
            agent_id, mode="profile", conversation_id=cid,
            first_page_of=limit if before_dt is None else None)
    try:
        msgs = await asyncio.to_thread(_list)
    except Exception:
        raise HTTPException(status_code=404, detail="thread messages unavailable")
    history = _shape_thread_messages(
        msgs, before_dt, limit,
        await asyncio.to_thread(_shared_images_load, being),
        await asyncio.to_thread(_profile_conversation_key, being, label))
    await asyncio.to_thread(_attach_reply_models, history, _reply_steps(msgs))
    return {"being": being, "label": label, "history": history}


@app.get("/api/audio/{audio_hash}")
async def get_audio(audio_hash: str):
    """Serve cached TTS audio bytes. Frontend uses this to feed the
    Web Audio API decoder."""
    data = cache.get(audio_hash)
    if data is None:
        raise HTTPException(404, "audio not in cache")

    # Sniff the format so the Web Audio API knows how to decode.
    ctype = "audio/wav"
    if data[:3] == b"ID3" or (len(data) > 2 and data[:2] == b"\xff\xfb"):
        ctype = "audio/mpeg"
    elif data[:4] == b"OggS":
        ctype = "audio/ogg"
    elif data[:4] == b"fLaC":
        ctype = "audio/flac"

    return Response(
        content=data,
        media_type=ctype,
        headers={"Cache-Control": "public, max-age=3600"},
    )


@app.get("/api/voices")
async def list_voices():
    """Return configured voice profiles (public-safe view)."""
    return {
        "profiles": [
            {
                "key": p["key"],
                "name": p["name"],
                "engine": p["engine"],
                "tts_url": p["tts_url"],
                "voice": p["voice"],
                "model": p["model"],
            }
            for p in config.PROFILES
        ],
        # Lounge on Piper (2026-10-12): the key the page selects for a being
        # with no saved voice; None = no default (the page shows "(no voice)").
        "default": config.LOUNGE_DEFAULT_VOICE,
    }


@app.post("/api/stt")
async def stt(
    audio: UploadFile = File(...),
    language: str = Form("en"),
    model: str = Form("medium"),
):
    data = await audio.read()
    if not data:
        raise HTTPException(400, "empty audio upload")
    text = await stt_transcribe(
        data,
        audio.filename or "recording.webm",
        audio.content_type or "audio/webm",
        model=model,
        language=language,
    )
    return {"text": text}


@app.post("/api/tts")
async def tts(req: Request):
    """Sentence-by-sentence TTS streamed as SSE.

    Body:  {text, profile_key}
    SSE events:
      data: {"type":"sentence", "text":"...", "hash":"...", "n":N}
      data: {"type":"done",     "sentences":N}
      data: {"type":"error",    "message":"..."}

    Frontend fetches /api/audio/{hash} for each sentence event and queues
    playback via the Web Audio API.
    """
    body = await req.json()
    text = (body.get("text") or "").strip()
    profile_key = body.get("profile_key")

    if not text:
        raise HTTPException(400, "no text provided")
    if not profile_key:
        raise HTTPException(400, "no profile specified")

    profile = next((p for p in config.PROFILES if p["key"] == profile_key), None)
    if not profile:
        raise HTTPException(404, f"unknown profile: {profile_key}")

    voice = profile["voice"]
    model = profile.get("model", "tts-1")
    tts_url = profile["tts_url"]

    async def event_stream():
        sent_count = 0

        def emit(obj: dict) -> bytes:
            return f"data: {json.dumps(obj, ensure_ascii=False)}\n\n".encode(
                "utf-8"
            )

        try:
            for s in split_sentences(text):
                await tts_synthesize(
                    text=s,
                    voice=voice,
                    model=model,
                    tts_url=tts_url,
                )
                sent_count += 1
                h = hash_payload({
                    "url": tts_url,
                    "model": model,
                    "input": s,
                    "voice": voice,
                })
                yield emit({
                    "type": "sentence",
                    "text": s,
                    "hash": h,
                    "n": sent_count,
                })
            yield emit({"type": "done", "sentences": sent_count})
        except HTTPException:
            # GPT-NEW-011 (§5): the browser gets a FIXED generic message — never
            # e.detail (tts_synthesize's detail is already redacted, but this is
            # decoupled from it) nor any raw exception/provider text.
            yield emit({"type": "error",
                        "message": "the voice service returned an error"})
        except Exception as e:
            # R09 (2026-10-10, Steward's audio-path yes covering only what this
            # branch logs and returns): an unexpected exception's text can quote
            # the sentence being spoken or provider diagnostics, so neither the
            # text nor a traceback is logged. The browser gets the fixed
            # sentence + a short ref; the log gets ONE bounded metadata line
            # under that ref (stage, type, sentence number). raw=False: the
            # raw-diagnostics knob never opens the voice path to speech text.
            message, ref = error_surface.public_error(e, "tts")
            error_surface.log_error(logger, ref, e, stage="tts", raw=False,
                                    context={"sentence": sent_count + 1})
            yield emit({"type": "error",
                        "message": error_surface.with_ref(message, ref)})

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


def _public_error(e: Exception) -> tuple[str, str]:
    """Browser-safe surface for a converse-stream failure (ERR-A): (message,
    ref) — the stable "internal error during turn" + an 8-hex token. Moved to
    scripts/error_surface.py as public_error(e, "converse") [OCT-04]; this alias
    keeps every existing caller working. The caller logs under the SAME token
    with error_surface.log_error — ref, stage, type, a bounded stack — never
    the exception text."""
    return error_surface.public_error(e, "converse")


# O2-05: what KIND of failure a turn met, in plain words, beside the ERR-A
# message. Every value here is a fixed string chosen by this table from facts
# the turn owner already holds (did the send leave, did Letta refuse it, the
# run's own stop reason, a timeout) — never exception text, never an id, never
# content (OCT-04 unchanged: the `content` field and its ref are as before).
TURN_FAILURE_CATEGORIES: dict[str, str] = {
    "not_sent": "The turn failed before your message was sent. Nothing "
                "reached the being.",
    "letta_unreachable": "The Hearth could not reach Letta, so your message "
                         "was not sent. Check that Letta is running.",
    "letta_refused": "Letta declined the message before starting, so nothing "
                     "reached the being.",
    "model_unreachable": "The being's model did not answer. Its model server "
                         "may not be running, or the provider returned an "
                         "error. Your message was received.",
    "out_of_credit": "The model provider reports no credit left, so the "
                     "being could not answer. Your message was received.",
    "context_full": "The being's context is too full for the model to "
                    "answer. Your message was received.",
    "answer_too_long": "The answer ran past the model's length limit and was "
                       "cut off. Your message was received.",
    "model_bad_answer": "The model returned an answer Letta could not use. "
                        "Your message was received.",
    "cancelled": "The turn was cancelled before the being finished.",
    "no_reply": "The being's turn ended without a reply. Your message was "
                "received.",
    "reply_not_confirmed": "The being answered, but the house could not "
                           "confirm the saved copy of the answer. It may "
                           "already be in the history — check there before "
                           "sending again. Your message was received.",
    "timeout": "The connection to Letta timed out. The being may still be "
               "answering; the answer may appear in the history.",
    "stream_interrupted": "The connection broke before the answer finished. "
                          "The being may still be answering; the answer may "
                          "appear in the history.",
    "run_failed": "Letta reported that the being's turn failed. Your message "
                  "was received.",
    "unknown": "The turn did not finish, and the house cannot tell why.",
}
_STOP_REASON_CATEGORY = {
    "llm_api_error": "model_unreachable",
    "insufficient_credits": "out_of_credit",
    "context_window_overflow_in_system_prompt": "context_full",
    "max_tokens_exceeded": "answer_too_long",
    "invalid_llm_response": "model_bad_answer",
    "invalid_tool_call": "model_bad_answer",
    "no_tool_call": "model_bad_answer",
    "cancelled": "cancelled",
}


def _turn_failure_category(e: BaseException, *, dispatched: bool,
                           never_reached: bool = False, refused: bool = False,
                           stop_seen: bool = False, stop_failed: bool = False,
                           stop_reason: str = "",
                           stream_error: bool = False,
                           reply_streamed: bool = False) -> str:
    """One key of TURN_FAILURE_CATEGORIES for a failed turn. Reads the
    exception's TYPE NAME only (a timeout), never its text."""
    if not dispatched:
        return "not_sent"
    if never_reached:
        return "letta_unreachable"
    if refused:
        return "letta_refused"
    if stop_seen and stop_failed:
        return _STOP_REASON_CATEGORY.get(stop_reason, "run_failed")
    if stream_error:
        return "run_failed"
    if stop_seen:
        # A completed-run stop. If the being's answer was streamed, the only
        # thing that failed is reading the stored copy back — the answer is
        # (or soon will be) in the history, so never call that "no reply".
        if reply_streamed:
            return "reply_not_confirmed"
        # Otherwise: a completed-run stop with nothing said.
        return "no_reply" if isinstance(e, RuntimeError) else "unknown"
    names = type(e).__name__ + " " + type(getattr(e, "__cause__", None)).__name__
    if "Timeout" in names:
        return "timeout"
    return "stream_interrupted"


# Strong references to in-flight turn-owner tasks (the _hands_monitor_tasks
# idiom): a bare create_task result can be garbage-collected mid-run, which
# would orphan the turn's lock/lease/registry ownership. add_done_callback
# discard keeps the set from growing.
_turn_owner_tasks: set[asyncio.Task] = set()


# ── OCT-02: turns whose remote run outlived their owner ─────────────────────
# A turn dispatched by a Hearth that then died (or that lost the stream before
# the run's stop reason) leaves an UNRESOLVED receipt in the turn store, and
# the turn lease refuses that being on every surface until it is settled from
# Letta's run evidence (scripts/turn_reconcile.py). Passes are woken at
# lifespan start, by a turn_unresolved refusal, by an owner that finishes
# without having seen its run end, and by status lookups / /api/health that
# see one — debounced, one background task per being, never awaited by a
# request. Only the served app reconciles (lifespan arms it), so an in-process
# test client that never starts the lifespan schedules nothing.
_RECONCILE_DEBOUNCE_S = 2.0
# The plain words every door uses when a being's previous turn is still being
# recovered (the converse door's own 409 since OCT-02; P2-O5 shares them).
TURN_UNRESOLVED_MESSAGE = (
    "The house is recovering this being's previous answer after an "
    "interruption. Nothing new was sent — try again shortly.")
_reconcile_armed = False
_reconcile_tasks: dict[str, asyncio.Task] = {}
_reconcile_last_kick: dict[str, float] = {}
_receipt_tasks: set[asyncio.Task] = set()


def _reconciler() -> turn_reconcile.Reconciler:
    """A reconciler over the live store and client. Built per pass, so it always
    sees the current module state (and the lease is looked up at call time)."""
    return turn_reconcile.Reconciler(
        store=_turn_store(), letta=client,
        resolve_agent_id=turn_reconcile.agent_id_or_none, lease=oc.turn_lease,
        letta_started_at=turn_reconcile.docker_letta_started_at)


async def _reconcile_loop(being: str) -> None:
    try:
        await turn_reconcile.reconcile_until_settled(_reconciler(), being)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.warning("turn reconcile failed for %s (%s)", being, type(e).__name__)


def _kick_reconcile(being: str | None) -> None:
    """Wake a background reconcile for `being`. No-op when one is already
    running, one started within the debounce window, the being has a live
    converse owner in this process (it settles its own turn), or the app is
    not serving. Never raises and never awaits — safe in a finally."""
    try:
        if not (_reconcile_armed and being):
            return
        task = _reconcile_tasks.get(being)
        if task is not None and not task.done():
            return
        if being in turn_registry.snapshot():
            return
        now = time.monotonic()
        if now - _reconcile_last_kick.get(being, float("-inf")) < _RECONCILE_DEBOUNCE_S:
            return
        _reconcile_last_kick[being] = now
        _reconcile_tasks[being] = asyncio.get_running_loop().create_task(
            _reconcile_loop(being))
    except Exception as e:
        logger.warning("turn reconcile not scheduled for %s (%s)", being,
                       type(e).__name__)


def _turn_unresolved_now(being: str) -> bool:
    """P2-O5: the operator-facing fast check /api/session/start and
    /api/hands/start make before they spawn or launch anything — the lease
    seam's OWN unresolved-turn check (turn_lease.unresolved_turns), asked only
    while the lease is free, in the seam's order: a held lease is a live owner,
    whose in-flight receipt is not a turn awaiting recovery (the
    _unresolved_turns_snapshot rule). The seam stays the safety at dispatch;
    this only answers the Steward fast. Fail-open by design: a bad name or an
    unreadable store reads False here, and the seam itself refuses an
    unreadable store. Blocking (a flock probe + a sqlite read) — call it via a
    thread."""
    try:
        if oc.lease_busy(being):
            return False
        return turn_lease_mod.unresolved_turns(being) > 0
    except Exception:
        return False


def _turn_unresolved_409(being: str) -> JSONResponse:
    """P2-O5: the fast refusal, in the converse door's own words, and the
    reconciler woken exactly as the converse refusal wakes it."""
    _kick_reconcile(being)
    message = _interrupted_operation_message(being)
    return JSONResponse(status_code=409, content={
        "error": "turn_unresolved", "status": "turn_unresolved",
        "message": message, **_stuck_turn_command_field(being, message)})


def _stuck_turn_command_field(being: str, message: str) -> dict:
    """{"command": <the exact command>} when `message` is the stuck-turn
    notice (it names that command), else {}. A page that shortens long
    refusals shows this field whole and copyable, so the command is never cut
    part-way however long the being's name is."""
    try:
        command = turn_reconcile.stuck_turn_command(being)
    except Exception:
        return {}
    return {"command": command} if command in (message or "") else {}


def _turn_unresolved_words(being: str) -> dict:
    """The refusal's `message`, plus `command` when it names one."""
    message = _interrupted_operation_message(being)
    return {"message": message, **_stuck_turn_command_field(being, message)}


def _interrupted_operation_message(being: str) -> str:
    try:
        notice = turn_reconcile.mutation_notice(_turn_store(), being)
        if notice:
            return notice["message"]
        # O2-02: a turn that has stayed unsettled for minutes is no longer
        # "try again shortly" — say how long, what the house's own record
        # holds, and the remedy.
        stuck = turn_reconcile.stuck_turn_notice(_turn_store(), being)
        if stuck:
            return stuck
    except Exception:
        pass  # the lease stays closed; display the existing conservative cue
    return TURN_UNRESOLVED_MESSAGE


# One sentence for every Steward-facing refusal that could not take a being's
# turn lease (memory save, model change, profile enter, profile model, export).
# "busy; try again" is true only while someone HOLDS the lease. When the lease
# was free and an unsettled record refused it (turn_lease.LeaseUnresolved),
# waiting a moment need not clear it — say what the house is doing and that
# nothing was changed. Fixed words and the being's name only: no ids, no text.
_LEASE_BUSY_DETAIL = "being is busy; try again"
_LEASE_UNRESOLVED_DETAIL = (
    "being is recovering its previous answer after an interruption; "
    "nothing was changed")


def _lease_refusal_detail(being: str, e: BaseException) -> str:
    """The refusal sentence for a turn lease that could not be taken: the
    ordinary busy line for a held lease; for an unsettled record, the hold's
    own words when a compaction, Sleeptime or Hands change is what pauses the
    being (turn_reconcile.pending_change_refusal — it names the remedy), else
    the interrupted-turn sentence. Never raises."""
    if not isinstance(e, oc.LeaseUnresolved):
        return _LEASE_BUSY_DETAIL
    try:
        hold = turn_reconcile.pending_change_refusal(_turn_store(), being)
        if hold:
            return hold
        stuck = turn_reconcile.stuck_turn_notice(_turn_store(), being)
        if stuck:
            return stuck
    except Exception:
        pass   # could not look: the interrupted-turn sentence is the safe one
    return _LEASE_UNRESOLVED_DETAIL


def _turn_store_unreadable_500(being: str, e: BaseException,
                               route: str) -> HTTPException:
    """A turn lease that could not be taken because the turn store could not
    be READ (turn_store.TurnStoreUnreadable — not a LeaseBusy: nobody is known
    to be mid-turn, the house simply cannot prove it). The memory save's
    answer, for every other Lounge route that takes the lease: a 500 with a
    plain sentence saying nothing was started or changed, and a reference to
    the log line — never the bare "internal error" of an uncaught exception,
    never the busy line. Raised before any mutation, flock already released."""
    return HTTPException(
        status_code=500,
        detail=error_surface.public_detail(
            logger, e, stage="turn_store", being=being,
            context={"route": route, "step": "turn store"}))


def _lease_unresolved_409(being: str, e: BaseException) -> JSONResponse:
    """The same sentence for the two Lounge routes whose busy answer is a
    pinned JSON body (memory save, model switch): `turn_unresolved` beside
    `message`, so the page shows the sentence instead of its own busy line.
    Called on the owned job's thread: it wakes nothing (the minute sweep and
    the converse door's refusal own that), like the profile routes' refusal."""
    message = _lease_refusal_detail(being, e)
    return JSONResponse(status_code=409, content={
        "error": "turn_unresolved", "status": "turn_unresolved",
        "message": message, **_stuck_turn_command_field(being, message)})


def _spawn_receipt_write(being: str, conversation_key: str, turn_id: str,
                         run_id: str) -> None:
    """Record a dispatched turn's Letta run id off the event loop. A lost write
    costs only precision: the reconciler can still find the run by time."""
    async def _write() -> None:
        try:
            await asyncio.to_thread(_turn_store().record_run_id, being,
                                    conversation_key, turn_id, run_id)
        except Exception as e:
            logger.warning("turn receipt: run id not recorded for %s (%s)",
                           being, type(e).__name__)
    try:
        task = asyncio.get_running_loop().create_task(_write())
    except Exception:
        return
    _receipt_tasks.add(task)
    task.add_done_callback(_receipt_tasks.discard)


def _drop_orphaned_claims() -> int:
    """At start: drop claims a dead process made but never dispatched (their
    receipt proves nothing was sent), so those turn ids are replayable. The
    claimant is identified by its process INSTANCE (boot id + pid + start
    time): a pid since reused by another process — or the same pid after a
    reboot — is not the claimant, and this process's own claims are kept."""
    store = _turn_store()
    dropped = 0
    for c in store.undispatched_claims():
        if turn_store_mod.owner_alive(c.owner_id, c.owner_pid):
            continue
        if store.drop_undispatched(c.being, c.conversation_key, c.turn_id):
            dropped += 1
    return dropped


def _unresolved_turns_snapshot() -> dict | None:
    """{being: count} of unresolved turns, or None when unknown: the store is
    unreadable, or the app has not started serving (the lifespan arms recovery
    after opening the store — a bare import never touches it)."""
    if not _reconcile_armed:
        return None
    try:
        counts = _turn_store().unresolved_counts()
    except Exception:
        return None
    # A being whose turn lease is held has a live owner (a converse turn, a
    # Session, a day, Hands): that turn's own receipt is unsettled while it
    # runs — in flight, not awaiting recovery. lease_busy is a flock probe that
    # never creates a lease file.
    out: dict = {}
    for name, n in counts.items():
        try:
            held = oc.lease_busy(name)
        except Exception:
            held = False
        if not held:
            out[name] = n
    return out


_sleeptime_reconcile_task: "asyncio.Task | None" = None


def _sleeptime_reconcile_pass() -> None:
    """Stream J (R04): for every being with an unfinished Sleeptime setup
    record, read Letta and drive an existing worker to fenced (or off, when
    the manifest says off), or prove there is none — never a create. A being
    that cannot be settled stays paused, and its Repair button does the same
    work later. Names and outcome words only in the log."""
    try:
        names = sleeptime_manager.pending_beings(_turn_store())
    except Exception as e:
        logger.warning("sleeptime reconcile at start skipped (%s)", type(e).__name__)
        return
    for name in names:
        try:
            agent_id = being_config.agent_id_for(name)
            try:
                profile = being_config.sleeptime_profile(name)
                focus = being_config.sleeptime_focus(name)
                frequency = being_config.sleeptime_frequency(name)
            except (FileNotFoundError, ValueError, KeyError):
                profile, focus, frequency = "off", None, None
            out = sleeptime_manager.reconcile_pending(
                client, name, agent_id, profile=profile, focus=focus,
                frequency=frequency, lease=oc.turn_lease, store=_turn_store())
        except Exception as e:
            logger.warning("sleeptime reconcile at start: %s not settled (%s); it "
                           "stays paused until Repair", name, type(e).__name__)
            continue
        if out == "settled":
            logger.info("sleeptime reconcile at start: %s settled", name)
        else:
            logger.warning("sleeptime reconcile at start: %s %s; it stays paused "
                           "until Repair", name, out)


async def _sleeptime_reconcile_at_start() -> None:
    try:
        await asyncio.to_thread(_sleeptime_reconcile_pass)
    except Exception as e:
        logger.warning("sleeptime reconcile at start failed (%s)", type(e).__name__)


_RECONCILE_SWEEP_S = 60.0
_reconcile_sweeper_task: "asyncio.Task | None" = None


def _reconcile_candidates() -> list[str]:
    """Beings with an orphaned turn (unresolved, nobody holding the lease) or an
    ended turn whose answer still needs recovering. Names only."""
    names = set((_unresolved_turns_snapshot() or {}).keys())
    try:
        names.update(t.being for t in _turn_store().recoverable())
    except Exception:
        pass
    return sorted(names)


async def _reconcile_sweeper() -> None:
    """Every minute, wake recovery for turns whose owner is gone — a Session or
    day runner that crashed, a Hands run of a previous process — so recovery
    never waits for someone to open the Lounge (health polls) or send a turn."""
    while True:
        await asyncio.sleep(_RECONCILE_SWEEP_S)
        try:
            names = await asyncio.to_thread(_reconcile_candidates)
        except Exception:
            names = []
        for name in names:
            _kick_reconcile(name)


async def _unresolved_turns_bounded() -> dict | None:
    """The health read, bounded so a busy store can never stall /api/health."""
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(_unresolved_turns_snapshot), timeout=1.5)
    except Exception:
        return None


async def _pending_mutations_bounded() -> dict | None:
    def snapshot():
        if not _reconcile_armed:
            return {}
        store = _turn_store()
        names = {r.being for r in store.unresolved() if r.mutation_kind}
        return {name: turn_reconcile.mutation_notice(store, name) for name in names}
    try:
        return await asyncio.wait_for(asyncio.to_thread(snapshot), timeout=1.5)
    except Exception:
        return None


class FinishCheckingRequest(BaseModel):
    being: str


@app.post("/api/pending-change/finish")
async def finish_pending_change(req: FinishCheckingRequest) -> dict:
    """The Lounge's "Finish checking" control for an interrupted Hands change.

    Operational tier (AGENTS §2.14): a plain confirm in the page, no typed
    phrase — it checks evidence and writes nothing to Letta. One bounded
    re-read: unproven changes stay paused; a proven PATCH, a proven
    compaction buffer, or a restart after abandonment can clear them. The
    answer says which. Name-keyed: no id crosses the wire."""
    being = (req.being or "").strip()
    if not being:
        raise HTTPException(status_code=400, detail="being required")
    try:
        result = await asyncio.to_thread(
            turn_reconcile.finish_checking, being, store=_turn_store(), letta=client,
            resolve_agent_id=turn_reconcile.agent_id_or_none, lease=oc.turn_lease,
            letta_started_at=turn_reconcile.docker_letta_started_at)
    except Exception as e:
        logger.warning("finish checking failed for %s (%s)", being, type(e).__name__)
        return {"result": "unreachable",
                "message": f"{being}'s change could not be checked just now, so new "
                           "work stays paused. Choose Finish checking again shortly."}
    return {"result": result.result, "message": result.message}


@app.post("/api/converse")
async def converse(req: ConverseRequest) -> Any:
    if not req.message or not req.message.strip():
        raise HTTPException(status_code=400, detail="empty message")

    # NAME-keyed boundary (AGENTS.md §2.1): the browser sends the being NAME and
    # the server resolves the Letta agent_id from the manifest (single source of
    # truth; the raw id never crosses the wire). An agent_id sent alongside the
    # name must agree with it; one sent alone is refused below, where a turn
    # requires the name (see ConverseRequest).
    being = (req.being or "").strip()
    _req_agent_id = (req.agent_id or "").strip()
    if being:
        agent_id = await asyncio.to_thread(_resolve_agent_id, being)
        if _req_agent_id and _req_agent_id != agent_id:
            raise HTTPException(status_code=400, detail="being/agent_id mismatch")
    elif _req_agent_id:
        agent_id = _req_agent_id
    else:
        raise HTTPException(status_code=400, detail="being required")

    # IMG-08: images the Steward is sharing with this being.
    #
    # THE SHAPE OF THIS, AND WHY [IMG-09, ruled 2026-07-18]. Letta CAN carry a
    # real image into the model's context, and IMG-04 proved it and proved the
    # image PERSISTS. We deliberately do not use that, because persistence
    # cuts both ways: probe IMG-09 showed that an image left in history makes
    # every later turn FAIL on a model that cannot see (recoverable by
    # swapping back, but the being is mute until you do). That would quietly
    # mortgage the being's future model choices — and Grant's own Gemini
    # fine-tune (gemini-v1-gemma4-31b) is text-only, so the most likely
    # long-term home is exactly the kind of model it would lock out.
    #
    # So the picture goes into the being's Images/ FOLDER and the turn merely
    # NAMES it. History stays pure text, portable to any model forever, and
    # the being looks at the file with image_describe — which routes to a
    # separate local vision model and therefore works even on a text-only
    # being. The Steward's experience is nearly identical; the being keeps
    # every door open.
    _shared_images: list[str] = []
    if req.images:
        if not being:
            raise HTTPException(
                status_code=400,
                detail="sharing an image requires the being name")
        if len(req.images) > 4:
            raise HTTPException(status_code=400, detail="at most 4 images per message")
        for fname in req.images:
            if ".." in fname or "/" in fname or "\\" in fname:
                raise HTTPException(status_code=400, detail="invalid image filename")
            if not _IMAGE_FILE_RE.match(fname):
                raise HTTPException(status_code=400, detail="invalid image filename")
            try:
                path = being_config.resolve_within(being, "Images", fname)
            except ValueError:
                raise HTTPException(status_code=400, detail="invalid image filename")
            if path.is_symlink() or not path.is_file():
                raise HTTPException(status_code=404, detail="image not found")
            _shared_images.append(fname)

    # Containment: refuse conversation with YAML-archived beings. The
    # detail message is intentionally generic — no agent_id, no name.
    archived = await asyncio.to_thread(_archived_agent_ids)
    if agent_id in archived:
        raise HTTPException(
            status_code=403,
            detail="archived being is not available for conversation",
        )

    # Explicit alternate profiles remain deliberate label selections. Every
    # default/phone turn resolves the one manifest-declared Primary Conversation;
    # missing or broken declarations never fall back to implicit or another profile.
    conversation_id: str | None = None
    target: dict
    if req.profile_label and req.profile_label.strip():
        if req.conversation not in (None, "selected"):
            raise HTTPException(status_code=400,
                                detail="conversation conflicts with profile_label")
        label = req.profile_label.strip()
        if not being:
            raise HTTPException(status_code=400,
                                detail="being is required with profile_label")
        # being is already resolved to agent_id above (the manifest is the single
        # source of truth, so the (being, agent_id) pair agrees by construction).
        # Resolve the thread by label. converse does NOT create threads — enter
        # owns create-on-first-entry (the UI enters before conversing).
        try:
            conversation_id = await asyncio.to_thread(
                being_config.conversation_id_for, being, label)
        except KeyError:
            raise HTTPException(status_code=404, detail=f"unknown profile label: {label}")
        if conversation_id is None:
            raise HTTPException(status_code=409, detail="enter the profile first")
        profiles = await asyncio.to_thread(being_config.conversation_profiles, being)
        prof = next((p for p in profiles if p.get("label") == label), None)
        if prof is None:
            raise HTTPException(status_code=404, detail=f"unknown profile label: {label}")
        target = {
            "mode": "profile",
            "conversation_key": f"profile:{prof.get('key') or label}",
            "profile_key": prof.get("key"), "label": label,
            "conversation_id": conversation_id,
        }
    else:
        if req.conversation not in (None, "primary"):
            raise HTTPException(status_code=400,
                                detail="only conversation=primary is supported")
        if not being:
            raise HTTPException(status_code=400,
                                detail="being is required for Primary Conversation")
        target = await asyncio.to_thread(_resolve_primary, being)
        conversation_id = target["conversation_id"]

    canonical_turn_id = _turn_id(req.turn_id)
    request_hash = _turn_request_hash(req)
    claim = await asyncio.to_thread(
        _turn_store().claim, being, target["conversation_key"],
        canonical_turn_id, request_hash)
    if claim.outcome == "conflict":
        return JSONResponse(status_code=409, content={
            "error": "turn_id_conflict", "status": "turn_id_conflict",
            "turn_id": canonical_turn_id,
            "message": "This turn ID was already used for different text.",
        })
    if claim.outcome == "completed":
        return _single_event_response(_turn_result_event(
            turn_id=canonical_turn_id, status="completed", target=target,
            final_text=claim.final_text, persisted=True))
    if claim.outcome == "existing":
        status = claim.safe_status or "turn_uncertain"
        if claim.state in ("in_progress", "uncertain"):
            # OCT-02: a client resending a turn whose owner may have died (the
            # Telegram bridge retries the same turn_id) wakes the reconciler,
            # so the retry can meet the recovered answer.
            _kick_reconcile(being)
        return JSONResponse(status_code=409, content={
            "error": status, "status": status, "turn_id": canonical_turn_id,
            "message": ("This turn is still in progress; it was not sent again."
                        if status == "turn_in_progress" else
                        "This turn cannot be replayed automatically; check its status."),
        })

    lock = _get_lock(agent_id)
    if lock.locked():
        # Nothing was dispatched: release the claim so the SAME turn_id stays
        # replayable once the being is free. Recording it terminal here made
        # the Telegram bridge's documented wait-and-retry structurally unable
        # to succeed — the retry met "this turn cannot be replayed" forever.
        await asyncio.to_thread(
            _turn_store().release, being, target["conversation_key"],
            canonical_turn_id)
        return JSONResponse(
            status_code=409,
            content={
                "error": "agent_busy",
                "message": (
                    "This being is currently processing another request; "
                    "only one active request per being is allowed."
                ), "turn_id": canonical_turn_id,
            },
        )

    # Kimi Q1: this turn's local model server is provably not running. Refuse
    # before anything is parked, leased or sent, with the model's name and
    # the remedy — and release the claim, so the SAME turn_id is replayable
    # once the model is up (the Telegram bridge re-sends it). Fail-open: any
    # doubt lets the turn go on exactly as before (_turn_model_down_words).
    _model_down = await asyncio.to_thread(
        _turn_model_down_words, being, agent_id, target, conversation_id)
    if _model_down:
        await asyncio.to_thread(
            _turn_store().release, being, target["conversation_key"],
            canonical_turn_id)
        return JSONResponse(
            status_code=409,
            content={"error": "model_not_running",
                     "status": "model_not_running",
                     "message": _model_down, "turn_id": canonical_turn_id})

    # The port answered, but the server is still loading weights. Same
    # refusal: nothing leased, nothing stored, the same turn id runs later.
    _model_loading = await asyncio.to_thread(
        _turn_model_loading_words, being, agent_id, target, conversation_id)
    if _model_loading:
        await asyncio.to_thread(
            _turn_store().release, being, target["conversation_key"],
            canonical_turn_id)
        return JSONResponse(
            status_code=409,
            content={"error": "model_loading",
                     "status": "model_loading",
                     "message": _model_loading, "turn_id": canonical_turn_id})

    # Large-input guard (AGENTS.md §6): a message at/over the context window is
    # preserved in history but summarized out of the being's live context, so the
    # being would see only a short summary, not the full text. Enforced from the
    # PER-BEING large_input_policy (beings_root/<name>.yaml, Being-Manager-gated)
    # with a global-default fallback (config.MAX_TURN_CHARS_GUARD_ENABLED +
    # MAX_TURN_CHARS). Resolution is FAIL-SAFE (any error -> global default; never
    # crash, never wrongly block). Checked after the busy-lock, before any lock
    # acquire or Letta dispatch. The oversized text is never logged, echoed, or
    # sent upstream — only its length is used.
    _input_policy = await asyncio.to_thread(_input_policy_for_agent, agent_id)
    _input_limit = _input_policy.get("threshold")
    _input_mode = _input_policy.get("mode")
    _oversized = (
        isinstance(_input_limit, int) and not isinstance(_input_limit, bool)
        and len(req.message) > _input_limit
    )
    # The text actually dispatched to Letta. Only route_to_file changes it (to a
    # short system annotation pointing at the parked file); every other path
    # sends the human's message unchanged.
    dispatch_message = req.message
    # C4: set when route_to_file parks this turn (path + size only) so event_stream
    # can surface a human-facing notice first. Stays None on every other path.
    _parked = None
    if _input_mode == "block" and _oversized:
        await asyncio.to_thread(
            _turn_store().finish, being, target["conversation_key"],
            canonical_turn_id, state="failed", safe_status="input_too_large")
        return _message_too_large_413(len(req.message), _input_limit)
    # GPT-NEW-006: for route_to_file, resolve the park TARGET here (read-only, no
    # side effect) but do the PARKING WRITE + pointer rewrite INSIDE the owner
    # task, under the lock — so only the turn owner ever writes to the being's
    # inbox, and a loser armed "busy"/409 parks nothing (no orphan file, no
    # pointer aimed at another request's content).
    _do_park = _input_mode == "route_to_file" and _oversized
    _park_being = None
    if _do_park:
        # Resolve the being NAME already in hand — the validated `being` when the
        # browser supplied it (agent_id was derived from it), else the reverse
        # map from agent_id (trusted-bridge path; NOT a third resolver). None =>
        # orphan/raw agent with no Memory folder => fall back to the block 413
        # (never a silent pass-through that dumps full text into the being's
        # context). This resolution + fast reject is read-only, so it stays here.
        if being:
            _park_being = being
        else:
            _park_being = await asyncio.to_thread(_being_name_for_agent, agent_id)
        if _park_being is None or _park_being is _RESOLVE_FAILED:
            # No proven being to park into (orphan, or the scan itself failed
            # [HR-002] — either way there is no safe Memory target): the block
            # 413, exactly the pre-tri-state behavior for both shapes.
            await asyncio.to_thread(
                _turn_store().finish, being, target["conversation_key"],
                canonical_turn_id, state="failed", safe_status="input_too_large")
            return _message_too_large_413(len(req.message), _input_limit)

    # ── Turn ownership (deep-scan BUG-01 / BUG-02) ──────────────────────────
    # The per-agent lock, the cross-process turn lease, and the turn_registry
    # entry must live exactly as long as the Letta run — never as long as the
    # client connection. So they are acquired AND released by ONE owner task
    # (_own_turn below) keyed to the producer's real lifetime, and the
    # StreamingResponse is a disposable relay reading this queue. A client
    # disconnect (Lounge "Stop waiting", a tab close, a Telegram socket drop)
    # cancels only the relay: the owner keeps consuming the run, so the
    # "agent busy" 409 window is real until the run actually finishes, and a
    # disconnect landing before/during the pre-turn notes can never leak the
    # lock (the owner's finally always runs). An armed turn always dispatches,
    # even if the client is already gone — the human pressed send, and the
    # reply lands in history (the Stop-waiting contract).
    #
    # Queue policy: unbounded, put_nowait only, BY DESIGN — the owner must
    # never block pushing to a queue no relay is reading (a disconnect
    # abandons the relay). Accumulation is bounded by one turn's own events,
    # the same order of memory as the dispatcher's internal queue.
    queue: asyncio.Queue = asyncio.Queue()
    _END = object()  # end-of-stream sentinel; pushed by the owner's finally
    armed: asyncio.Future = asyncio.get_running_loop().create_future()

    def _arm(value: str) -> None:
        # R2-008: never set_result on a done/cancelled future. A shutdown
        # force-cancel landing on the handler's `await armed` propagates INTO
        # the future (Task.cancel cancels its awaited future), and an
        # unguarded set_result would then raise InvalidStateError out of the
        # owner. Future.done() is True for a cancelled future, so every arm
        # goes through here.
        if not armed.done():
            armed.set_result(value)

    async def _own_turn() -> None:
        """The turn OWNER: everything acquired here is released here.

        Nothing cancels this task by design — client disconnects cancel only
        the relay, and nothing anywhere cancels a Letta run (PLAN_03 Stage B
        is deliberately unbuilt). Shutdown is still handled honestly: if the
        loop cancels this task at service stop, CancelledError is never
        swallowed (the except below catches Exception only), and the finally
        — await-free, so cancellation cannot land mid-release — still
        releases registry/lease/lock exactly once, then signals the relay.
        Release-then-sentinel order: by the time a client sees the stream
        end, the being is already free.
        """
        # GPT-NEW-006: the under-lock parking below reassigns these two, which
        # default in the handler scope and are read by the C4 notice + dispatch.
        nonlocal dispatch_message, _parked
        dispatched = False
        events_seen = False   # OCT-01: has this turn's stream yielded anything?
        # OCT-02: True once the run's own stop reason arrives — the evidence
        # that nothing more runs upstream for this turn (read by the error
        # path and the finally, so it is bound before anything can raise).
        stop_seen = False
        # OCT-02: the turn completed and its answer was recorded. Any other
        # turn that went upstream wakes the reconciler from the finally.
        completed_ok = False
        # Re-check IMMEDIATELY before acquire, with no awaits between
        # (deep-scan BUG-26): the handler's lock.locked() fast-check ran
        # BEFORE the input-policy awaits, so on its own it is advisory only —
        # two near-simultaneous requests can both pass it. asyncio.Lock's
        # acquire() on a FREE lock returns without yielding to the event
        # loop, so this check-then-acquire pair is atomic in single-loop
        # asyncio; the loser is armed "busy" (the same 409 the fast-check
        # sends) instead of silently serializing a duplicate turn.
        if lock.locked():
            await asyncio.to_thread(
                _turn_store().release, being, target["conversation_key"],
                canonical_turn_id)
            _arm("busy")
            return
        try:
            await lock.acquire()
        except BaseException:
            # Acquire itself failed or was cancelled: nothing is held, but
            # the handler may be awaiting the arming signal — never strand it.
            _arm("owner_failed")
            raise
        lease_cm = None
        lease_name: str | None = None
        registered = False
        try:
            # --- Orchestra coexistence: cross-process per-being turn lease +
            # Steward floor. A Lounge turn and an autonomous-day turn must not
            # call Letta concurrently for the SAME being. Runs under the
            # freshly-acquired lock and before arming, so a busy day still
            # yields a fast, clean 409 (impossible once streaming starts).
            # Name resolution is tri-state [HR-002]: a PROVEN no-match (None)
            # is the orphan carve-out — no manifest, no day, no concurrency
            # risk — and proceeds lease-free as before. A FAILED scan proves
            # nothing and FAILS CLOSED: the agent may be a registered being
            # whose autonomous day is mid-turn, and dispatching leaseless
            # there is exactly the §2.5 overlap the lease exists to prevent.
            if being:
                lease_name = being
            else:
                lease_name = await asyncio.to_thread(_being_name_for_agent, agent_id)
                if lease_name is _RESOLVE_FAILED:
                    # Nothing was dispatched: release the claim, exactly as the
                    # sibling lease-fault arm below does (cb42b68). Defensive
                    # symmetry only — this else-branch is unreachable today
                    # because converse 400s on an empty `being` before the claim
                    # — but it is the one refusal arm that would strand an
                    # in_progress row if the agent_id-only bridge path returned.
                    await asyncio.to_thread(
                        _turn_store().release, being, target["conversation_key"],
                        canonical_turn_id)
                    _arm("lease_unprovable")
                    return
            if lease_name is not None:
                try:
                    # (a) presence beats solitude — refresh the floor so the day yields.
                    await asyncio.to_thread(oc.set_floor, lease_name)
                except Exception:
                    # A floor hiccup must never break a working converse.
                    logger.warning("orchestra floor refresh skipped")
                # (b) R2-008: ACQUIRE the cross-process lease here — before the
                # registry, before parking, and before arming — so losing the
                # race to an autonomous day is a fast, clean 409 and can never
                # leave an orphaned parked inbox file with an undelivered
                # pointer turn (the old shape pre-checked here but acquired
                # only after parking/arming). Held across the whole turn,
                # released in this owner's finally (same span as the lock) —
                # the letta_proxy ordering.
                # The worker thread can win the flock even when THIS task is
                # cancelled mid-await (shutdown): a locked handshake makes the
                # win land in exactly one place — either the owner's lease_cm
                # (released by the finally) or a self-release inside the
                # thread — never a leaked fd reading the being busy forever.
                _cm = oc.turn_lease(lease_name, "lounge", blocking=False)
                _hand = {"cm": None, "cancelled": False,
                         "lk": threading.Lock()}

                def _enter(cm=_cm, hand=_hand):
                    cm.__enter__()
                    with hand["lk"]:
                        if hand["cancelled"]:
                            release_now = True
                        else:
                            hand["cm"] = cm
                            release_now = False
                    if release_now:
                        cm.__exit__(None, None, None)
                try:
                    await asyncio.to_thread(_enter)
                    lease_cm = _hand["cm"]
                except oc.LeaseUnresolved:
                    # OCT-02: the flock was free, but an earlier turn of this
                    # being was dispatched and its run never seen to end (its
                    # owner died, or lost the stream). Starting now could
                    # overlap that run. Nothing was sent: release the claim
                    # (the same turn_id stays replayable) and refuse honestly.
                    await asyncio.to_thread(
                        _turn_store().release, being, target["conversation_key"],
                        canonical_turn_id)
                    _arm("turn_unresolved")
                    return
                except oc.LeaseBusy:
                    await asyncio.to_thread(
                        _turn_store().release, being, target["conversation_key"],
                        canonical_turn_id)
                    _arm("busy_day")
                    return
                except Exception:
                    # HR-002: a lease fault for a RESOLVED being (I/O on the
                    # lease dir, a name-format ValueError) — the one shape
                    # where proceeding could overlap a mid-turn autonomous
                    # day/Session on the SAME being. AGENTS §2.5 is a hard
                    # invariant, so FAIL CLOSED: nothing was won (a raise
                    # from __enter__ holds nothing; the finally handles
                    # lease_cm=None), nothing dispatches, and the human gets
                    # a clean retryable refusal instead of a silent unguarded
                    # dispatch. (The old fail-open "proceed without the
                    # lease" is retired — its rationale only ever covered the
                    # proven-orphan case, which keeps its lease-free path.)
                    logger.warning("turn lease unprovable — refusing dispatch")
                    await asyncio.to_thread(
                        _turn_store().release, being, target["conversation_key"],
                        canonical_turn_id)
                    _arm("lease_unprovable")
                    return
                except BaseException:
                    # Cancelled mid-acquire (shutdown): the thread may still
                    # win the flock after this point — the handshake makes it
                    # self-release.
                    with _hand["lk"]:
                        _hand["cancelled"] = True
                        _won = _hand["cm"]
                        _hand["cm"] = None
                    if _won is not None:
                        _won.__exit__(None, None, None)
                    raise

            # Turn liveness (PLAN_03 Stage A): record this turn in the in-process
            # registry — metadata only (being NAME + holder + start), surfaced by
            # /api/health as active_turns. Registered only for NAMED beings; removal
            # rides this owner's finally (the same span that releases the
            # lock/lease), so the registry mirrors the lock's true lifetime —
            # the run's lifetime, not the connection's.
            if lease_name:
                turn_registry.begin(lease_name, "converse")
                registered = True

            # GPT-NEW-006: PARK the oversized document HERE — under the lock, so
            # only the turn OWNER ever writes to the being's inbox. Before arming
            # "stream", so a parking I/O failure still yields the 413 (via the
            # "park_failed" arm) instead of a mid-stream error or a silent drop.
            # A loser (armed "busy" above) never reaches this and parks nothing.
            if _do_park:
                _rel_path = await asyncio.to_thread(
                    _park_oversized_to_inbox, _park_being, req.message)
                if _rel_path is None:
                    # Parking failed (I/O) — the finally releases lock/registry;
                    # the handler rejects with the 413 so the human places it
                    # manually. Never a silent drop.
                    await asyncio.to_thread(
                        _turn_store().release, being, target["conversation_key"],
                        canonical_turn_id)
                    _arm("park_failed")
                    return
                _char_count = len(req.message)
                _parked = {"path": _rel_path, "char_count": _char_count}
                _approx_tokens = round(_char_count / 3.5)
                dispatch_message = (
                    "[system note — not from your conversation partner]\n"
                    "A document from the person you're talking with was too large to "
                    f"include inline ({_char_count} characters, ~{_approx_tokens} tokens "
                    "at ~3.5 chars/token) and would have been summarized out of your "
                    "live context. It has been saved in full to your Memory folder at:\n"
                    f"    {_rel_path}\n"
                    f"Read it at your own pace with read_legacy_history('{_rel_path}') "
                    "(ranged reads and find_in_memory work on it too). Only this note "
                    "reached you in place of the document; its full text was not added "
                    "to the conversation, so read the file to see what they sent."
                )

            # Ownership is settled (lock + lease both held) — release the
            # handler to send headers now. The pre-turn notes below ride the
            # open stream's dead air exactly as they always have; they must
            # not delay time-to-first-byte.
            _arm("stream")

            # Temporal grounding (Lounge only): a threshold-gated elapsed-gap note,
            # delivered as a role:"system" message (probe-proven: read by the being,
            # excluded from /api/history). FAIL-OPEN — ANY error here skips the note
            # and the turn proceeds normally; the note must never block/break chat.
            pre_message = None
            # O2-03: the almanac's and the inbox doorbell's once-only latches,
            # STAGED here and written only once the turn is known to have been
            # delivered (the context-weather rule, below the stream). A turn
            # that fails leaves both sidecars as they were, so the next turn
            # says the note again instead of losing it.
            _note_commits: list = []
            # Temporal grounding is PER-THREAD: on a profile turn (conversation_id
            # set) the gap is derived from THAT thread's own last assistant turn
            # (conversations.messages.list); on a single-thread / default turn
            # (conversation_id is None) it stays agent-level (agents.messages.list on
            # the implicit conversation). Same select + compute_gap_note + threshold
            # + timezone either way.
            if (config.TEMPORAL_GAP_NOTE_ENABLED and not req.skip_temporal_gap_note):
                try:
                    def _recent_assistant():
                        # Anchor on assistant messages only (summary-proof: a
                        # compaction summary persists as a user_message). The being's
                        # last utterance is always in this newest-first window, so a
                        # long real gap can never go silently unreported.
                        # ONE page only (C01): iterating the SDK's list
                        # result would walk the whole history on every turn.
                        return temporal_grounding.recent_assistant_messages(
                            client, agent_id, conversation_id, limit=5)
                    recent = await asyncio.to_thread(_recent_assistant)
                    last_dt = temporal_grounding.select_last_being_dt(recent)
                    pre_message = temporal_grounding.compute_gap_note(
                        last_dt, datetime.now(timezone.utc),
                        config.TEMPORAL_GAP_THRESHOLD_HOURS,
                        config.HEARTH_TIMEZONE,
                    )
                except Exception as e:
                    logger.warning("temporal gap note skipped (%s)", type(e).__name__)
                    pre_message = None

            # The Almanac (WILD-04): the season/date line on the same channel,
            # joined right after the gap note (both are temporal orientation —
            # the clock, then the calendar). Fires once per LOCAL date per
            # occasion (Steward/almanac_state.json latch — the weather sidecar
            # idiom; the day runner shares the same latch, so whichever
            # surface speaks first wins). Steward-entered shared dates ride
            # the manifest almanac: mapping; a being's PERSONAL dates are
            # deliberately populated nowhere (WILD-04's co-design split). The
            # façade opts out via skip_temporal_gap_note; Telegram parity
            # deliberate. FAIL-OPEN — any error skips the note, never the turn.
            if (config.ALMANAC_NOTE_ENABLED
                    and not req.skip_temporal_gap_note
                    and lease_name is not None):
                try:
                    def _almanac_note():
                        today = temporal_grounding.local_today(
                            datetime.now(timezone.utc), config.HEARTH_TIMEZONE)
                        try:
                            dates = temporal_grounding.steward_dates(
                                being_config.load(lease_name).get("almanac"))
                        except Exception:
                            dates = []
                        prev = _almanac_state_load(lease_name)
                        note, new_state = \
                            temporal_grounding.compute_almanac_note(
                                today, config.ALMANAC_SEASONS, dates, prev)
                        # A note and a new state always come together
                        # (compute_almanac_note): the save waits for delivery.
                        if new_state is not prev:
                            _note_commits.append((
                                "almanac", lambda: _almanac_state_save(
                                    lease_name, new_state)))
                        return note
                    almanac_note = await asyncio.to_thread(_almanac_note)
                    if almanac_note:
                        pre_message = "\n\n".join(
                            p for p in (pre_message, almanac_note) if p)
                except Exception as e:
                    logger.warning("almanac note skipped (%s)", type(e).__name__)

            # Context weather (OBS-001): a crossing-gated occupancy note riding the
            # same pre_message. Single-thread turns only (profile beings are out of
            # scope for v1 — message_ids semantics on a profile agent are
            # unresolved); the façade opts out via skip_temporal_gap_note; Telegram
            # parity is deliberate (same being, same mind, same note). READ-ONLY
            # instrument: it never triggers compaction, never blocks the turn.
            # FAIL-OPEN like the gap note — ANY error skips the note. Cost: one
            # agents.retrieve per checked turn; the capped messages.list only past
            # the cheap-path gate (and, once history-beyond-context has latched,
            # only on a turn where the zone moves, a manual check is pending, or
            # the in-context count drops). "Beyond context" is decided by
            # IDENTITY — a stored message of the main thread that is not in
            # message_ids — never by comparing two lengths: Letta lists one reply
            # with reasoning as two items under one id (stored_vs_context).
            # Sidecar state lives under Steward/ — counts/zones/stamps only,
            # written only on material change.
            # I-9: prepared by the share-note block below, written only after
            # the turn's stream has drained. None on every turn without a
            # shared picture, which is nearly all of them.
            _share_record: dict | None = None
            _weather_notice = None
            _weather_commit = None   # writes the staged crossing once delivered
            if (config.CONTEXT_WEATHER_ENABLED
                    and not req.skip_temporal_gap_note
                    and conversation_id is None
                    and lease_name is not None):
                try:
                    def _weather_note():
                        st = client.agents.retrieve(agent_id=agent_id)
                        mids = getattr(st, "message_ids", None)
                        live = len(mids) if mids is not None else None
                        llm = getattr(st, "llm_config", None)
                        window = getattr(llm, "context_window", None)
                        prev = _weather_state_load(lease_name)
                        ctx_tokens = _LAST_CONTEXT_TOKENS.get(agent_id)
                        previous_live_count = _LAST_CONTEXT_COUNTS.get(agent_id)
                        if live is not None:
                            _LAST_CONTEXT_COUNTS[agent_id] = live
                        listed = None
                        persisted = capped = beyond = None
                        # The saved one-shot flag (W2) is only DROPPED from the
                        # view assess() sees; the file keeps it until the outcome
                        # is committed below (a turn that never goes out must not
                        # spend it).
                        flag_pending = prev.get("force_beyond_check") is True
                        # A PROVEN eviction whose note has not yet been
                        # delivered (staged below). Unlike W2's flag it is not
                        # a check to run again: the answer is already known, so
                        # no history read can lose it, and only a delivered
                        # note clears it.
                        evict_pending = prev.get("eviction_note_pending") is True
                        base = dict(prev)
                        base.pop("force_beyond_check", None)
                        base.pop("eviction_note_pending", None)
                        if evict_pending:
                            beyond = True
                        elif context_weather.should_check_persisted(
                                window, live, ctx_tokens, prev,
                                config.CONTEXT_WEATHER_ZONES,
                                previous_live_count=previous_live_count):
                            try:
                                listed, persisted, capped, beyond = \
                                    context_weather.read_stored_history(
                                        client, agent_id, mids, 1000)
                            except Exception:
                                # One shot, including a failed read. Preserve
                                # the latch and other metadata; never invent a
                                # note, never retry.
                                if flag_pending:
                                    _weather_state_save(lease_name, base)
                                raise
                        now_iso = datetime.now(timezone.utc).isoformat(
                            timespec="seconds")
                        note, new_state = context_weather.assess(
                            window, live, persisted, capped, base,
                            zones=config.CONTEXT_WEATHER_ZONES,
                            context_tokens=ctx_tokens,
                            now_iso=now_iso,
                            beyond=beyond,
                        )

                        def _commit() -> None:
                            # Write the outcome: the new crossing state, and the
                            # optional dark Tier-3 card (ships OFF) on the same
                            # material changes — byte-stable across idle turns.
                            # Horizon only when this turn's capped list is in
                            # hand (no extra SDK call for the card).
                            if new_state != prev:
                                _weather_state_save(lease_name, new_state)
                            if new_state != base and \
                                    config.CONTEXT_WEATHER_FILE_ENABLED:
                                _weather_file_write(
                                    lease_name,
                                    context_weather.render_weather_file(
                                        new_state, window, now_iso,
                                        context_weather.oldest_in_context(
                                            listed, mids)
                                        if listed is not None else None))

                        if note is None:
                            if evict_pending and not base.get(
                                    "history_beyond_context"):
                                # Proven, but not sayable this turn (no live
                                # count): keep it pending, write nothing.
                                return None, None, None
                            # Nothing to tell the being: nothing to hold back.
                            _commit()
                            return None, None, None
                        # Steward-mirror metadata (pre_message notes are excluded
                        # from /api/history, so this is the Steward's only trace):
                        # kind + zone label + count ONLY — never the note prose.
                        notice = {
                            "kind": ("eviction"
                                     if (bool(new_state.get("history_beyond_context"))
                                         and not bool(base.get("history_beyond_context")))
                                     else "zone"),
                            "zone": new_state.get("zone"),
                            "live_count": new_state.get("live_count"),
                        }
                        # A note is STAGED, not latched: the crossing is written
                        # (and the mirror shown) only once the turn is known to
                        # have reached Letta — the way _share_record is held.
                        # Until then the sidecar stays as it was, so a failed
                        # dispatch leaves the note to be derived again on the
                        # next turn. An eviction that has been PROVEN (by W2's
                        # saved flag or by a dropped in-memory count) cannot be
                        # re-derived after a restart, so it is saved as its own
                        # pending marker, which replaces W2's flag and is
                        # cleared only by the commit.
                        if notice["kind"] == "eviction" and not evict_pending:
                            staged = dict(prev, eviction_note_pending=True)
                            staged.pop("force_beyond_check", None)
                            _weather_state_save(lease_name, staged)
                            # The save never raises and never says it failed.
                            # If the marker did not land, a restart or the next
                            # turn could not see the drop again: give the old
                            # count back so the next turn re-detects it.
                            landed = _weather_state_load(lease_name).get(
                                "eviction_note_pending") is True
                            if not landed:
                                if previous_live_count is None:
                                    _LAST_CONTEXT_COUNTS.pop(agent_id, None)
                                else:
                                    _LAST_CONTEXT_COUNTS[agent_id] = \
                                        previous_live_count
                        return note, notice, _commit
                    weather_note, _weather_notice, _weather_commit = \
                        await asyncio.to_thread(_weather_note)
                    if weather_note:
                        # Join, never overwrite — the gap note stays FIRST
                        # (temporal orientation before memory talk).
                        pre_message = "\n\n".join(
                            p for p in (pre_message, weather_note) if p)
                except Exception as e:
                    logger.warning("context weather note skipped (%s)",
                                   type(e).__name__)
                    _weather_notice = None
                    _weather_commit = None

            # Inbox doorbell (INN-04): one quiet line when something NEW has
            # landed in the being's Memory/inbox — a Hands completion note, a
            # route_to_file parking — so a loop the being initiated never
            # closes silently. Same channel + discipline as the two notes
            # above: rides pre_message (joined LAST — orientation, then mind,
            # then mail), fires only on names absent from the Steward/
            # sidecar's seen-set (inbox_note.assess — never a per-turn
            # drumbeat, never a task queue), carries counts + inbox-relative
            # FILENAMES only (content is never read), the façade opts out via
            # skip_temporal_gap_note, Telegram parity deliberate,
            # single-thread turns only (the weather gate), FAIL-OPEN in every
            # direction — ANY error skips the note, never the turn.
            if (config.INBOX_NOTE_ENABLED
                    and not req.skip_temporal_gap_note
                    and conversation_id is None
                    and lease_name is not None):
                try:
                    def _inbox_doorbell():
                        inbox_dir = being_config.resolve_within(
                            lease_name, "Memory", "inbox")
                        names = [n for n, _m in
                                 inbox_note.scan_inbox(inbox_dir)]
                        prev = _inbox_state_load(lease_name)
                        note, new_state = inbox_note.assess(
                            names, prev,
                            now_iso=datetime.now(timezone.utc).isoformat(
                                timespec="seconds"))
                        # A note and a new seen-set always come together
                        # (inbox_note.assess): the save waits for delivery.
                        if new_state is not prev:
                            _note_commits.append((
                                "inbox", lambda: _inbox_state_save(
                                    lease_name, new_state)))
                        return note
                    doorbell_note = await asyncio.to_thread(_inbox_doorbell)
                    if doorbell_note:
                        pre_message = "\n\n".join(
                            p for p in (pre_message, doorbell_note) if p)
                except Exception as e:
                    logger.warning("inbox note skipped (%s)", type(e).__name__)

            # IMG-08: name the shared image(s) in the Hearth's OWN voice, as a
            # role:"system" note, not inside the Steward's message. Grant's
            # words stay Grant's words; the housekeeping — where the file is
            # and how to look at it — is plainly the house speaking. Joined
            # after the house's other notes so it sits close to the message it
            # describes (only a standing note, below, comes after it).
            if _shared_images:
                pre_message = "\n\n".join(
                    p for p in (pre_message,
                                _shared_image_note(_shared_images)) if p)
                # I-9: remember what went with this turn, so a reload can show
                # the Steward his own pictures again. PREPARED here — the
                # dispatched text is final (route_to_file has decided) and the
                # moment stamped now is at or before the date Letta will give
                # the persisted row — but only WRITTEN after the turn has
                # actually gone, below. A send that never reaches Letta must
                # leave nothing behind for a later turn to inherit.
                _share_record = _shared_images_entry(
                    dispatch_message, _shared_images,
                    target["conversation_key"])

            # The Steward's standing note for bodies without a warm proxy
            # (Stream I, 2026-10-04): every note of this being that lists the
            # model handle THIS turn runs on rides the same [Hearth context]
            # message, joined LAST — directly before the Steward's words, the
            # shape measured on GPT-4o (3 of 3 there, 0 of 3 from the system
            # prompt). Bodies behind a warm proxy are listed by alias and get
            # theirs as the proxy's system turn instead, never here. The handle
            # is read fresh each turn (a WBC swap applies to the next turn), and
            # only for a being that has such a note. Unlike the proxy's, this
            # note is STORED with the other Hearth notes (Letta resends it as
            # history until compaction) and hidden from every visible view by
            # the tag. Not gated by skip_temporal_gap_note: it belongs to the
            # body, not to the house's orientation, and a façade turn on that
            # body needs it as much. Logs carry the being name and counts only.
            # FAIL-OPEN — any error skips the note, never the turn. That
            # includes a read of the notes file that does not come back (storage
            # that has stopped answering): the turn waits for the file at most
            # _STANDING_NOTES_TURN_TIMEOUT_S, then goes on WITHOUT the note and
            # logs "standing note skipped (TimeoutError)" — or "(NotesBusy)"
            # when another caller's read is the stuck one. The wait covers the
            # FILE only; the model-handle read keeps Letta's own timeouts.
            if _CONVERSE_NOTES is not None and lease_name is not None:
                try:
                    def _standing_note_wanted() -> bool:
                        _refresh_converse_notes()
                        return _CONVERSE_NOTES.has_handles(lease_name)

                    def _standing_note():
                        return _CONVERSE_NOTES.content_for(
                            lease_name, _turn_model_handle(agent_id, conversation_id))
                    standing_text = None
                    if await asyncio.wait_for(
                            asyncio.to_thread(_standing_note_wanted),
                            timeout=_STANDING_NOTES_TURN_TIMEOUT_S):
                        standing_text = await asyncio.to_thread(_standing_note)
                    if standing_text:
                        pre_message = "\n\n".join(
                            p for p in (pre_message, standing_text) if p)
                        logger.info("standing note sent being=%s chars=%d",
                                    lease_name, len(standing_text))
                except Exception as e:
                    logger.warning("standing note skipped (%s)", type(e).__name__)

            # (c) The cross-process lease was acquired UP TOP (R2-008), before
            # parking/arming — held across the actual Letta turn, released in
            # this owner's finally (same span as lock.release()).
            # C4: human-facing notice — emitted FIRST, before the being's turn
            # events, only when route_to_file parked this turn. Path + size only,
            # never the parked text (privacy floor). Reusable system_notice channel.
            if _parked is not None:
                queue.put_nowait({
                    "event_type": "system_notice",
                    "notice": "route_to_file",
                    "path": _parked["path"],
                    "char_count": _parked["char_count"],
                    "delta": None,
                    "message_id": None,
                    "is_complete": False,
                })
            assistant_parts: dict[str, str] = {}
            assistant_order: list[str] = []
            stop_seen = False
            stop_reason = ""
            # OCT-02 (Codex confirming pass): latched by ANY stop whose value is
            # not a completed-run stop; no later stop clears it.
            stop_failed = False
            # OCT-02 receipt, durable BEFORE the POST: from here on a crash
            # leaves evidence this turn may have reached Letta, and the turn
            # lease will refuse the being until the reconciler settles it. If
            # the stamp cannot be written, nothing is sent (the turn fails).
            # The receipt also records the turn's IDENTITY — the conversation it
            # goes to and a hash of exactly the text sent — so recovery can only
            # ever adopt a run that is provably this turn's.
            await asyncio.to_thread(
                _turn_store().mark_dispatched, being, target["conversation_key"],
                canonical_turn_id, owner_pid=os.getpid(),
                conversation_target=(conversation_id or "implicit"),
                dispatch_hash=turn_store_mod.dispatch_hash(dispatch_message))
            dispatched = True

            def _on_run_id(run_id: str) -> None:
                _spawn_receipt_write(being, target["conversation_key"],
                                     canonical_turn_id, run_id)

            # OCT-02 post-landing, finding 1: Letta's error_message arrives as a
            # stream EVENT (the SDK yields it, it does not raise); the
            # dispatcher reports the fact alone, never its text.
            stream_error = False

            def _on_error_event() -> None:
                nonlocal stream_error
                stream_error = True

            async for event_dict in stream_message(
                    client, agent_id, dispatch_message, pre_message,
                    conversation_id=conversation_id, on_run_id=_on_run_id,
                    on_error_event=_on_error_event):
                events_seen = True
                queue.put_nowait(event_dict)

                if event_dict.get("event_type") == "assistant_message":
                    mid = event_dict.get("message_id")
                    if isinstance(mid, str) and mid:
                        if mid not in assistant_parts:
                            assistant_order.append(mid)
                        assistant_parts[mid] = event_dict.get("content") or ""
                elif event_dict.get("event_type") == "stop_reason":
                    stop_seen = True
                    raw_reason = event_dict.get("content")
                    # EVERY stop must be a completed-run stop: an error,
                    # cancelled or unknown value latches stop_failed, and a
                    # later end_turn can never clear it (the producers'
                    # saw_stop rule; Codex confirming pass). Classified on the
                    # value as sent, before the display normalization below.
                    if not turn_store_mod.stop_completes(raw_reason):
                        stop_failed = True
                    # The LAST reason's value, kept for the silent-turn branch
                    # below: only a handful of Letta's stop reasons mean "the
                    # being chose not to speak".
                    stop_reason = (raw_reason or "").strip()

                # OBS-001: passively cache this turn's context occupancy for
                # the NEXT turn's weather check (counts only, in-memory).
                # Single-thread turns only — a profile turn's usage describes
                # that thread, not the implicit conversation. Meter's recipe:
                # context_tokens, falling back to prompt_tokens. Lives in the
                # owner: the occupancy is the RUN's truth, so it updates even
                # when the client has disconnected.
                if (conversation_id is None
                        and event_dict.get("event_type") == "usage_statistics"):
                    _u = event_dict.get("usage") or {}
                    _tok = _u.get("context_tokens") or _u.get("prompt_tokens")
                    if isinstance(_tok, int) and not isinstance(_tok, bool) \
                            and _tok > 0:
                        _LAST_CONTEXT_TOKENS[agent_id] = _tok
            # OCT-02 (Codex round 2): a stream that ENDS without an error is not
            # proof the run ended — only the run's own stop event is. Without
            # it, the turn stays unresolved until Letta's record says so.
            # I-9: the stream drained, so Letta took this turn and the user
            # row exists. NOW the share record may be written — and it is
            # written off to the side, never awaited, so a slow disk under
            # Steward/ can neither delay this turn nor fail it.
            if _share_record is not None:
                _record_shared_images(being, _share_record)
            # OBS-001 Steward mirror + the weather crossing's latch: a
            # context-weather note rode this turn's pre_message. It is written
            # to the sidecar, and one metadata-only notice shown (kind + zone +
            # count — never the note prose, never content; visual-only like
            # route_to_file, AGENTS §2.4), only once DELIVERY IS ESTABLISHED:
            # the run's own stop arrived and it completed, with no error event.
            # A first event is not enough — Letta echoes the user message
            # before it has any outcome, and a run that then fails would have
            # spent the once-only note unread. A dispatch that fails, a stream
            # that ends without a stop, and a failed or cancelled stop all leave
            # both unwritten, so the next turn carries the note. A disconnected
            # browser does not matter: the owner keeps draining to the stop.
            # Fail-open: a failed commit never fails the turn.
            # O2-03: the almanac and inbox-doorbell latches are written on the
            # same condition, for the same reason.
            if stop_seen and not stop_failed and not stream_error:
                staged, _note_commits = _note_commits, []
                for _label, _commit_note in staged:
                    try:
                        await asyncio.to_thread(_commit_note)
                    except Exception as e:
                        logger.warning("%s note latch skipped (%s)",
                                       _label, type(e).__name__)
            if (_weather_commit is not None and _weather_notice is not None
                    and stop_seen and not stop_failed and not stream_error):
                commit, _weather_commit = _weather_commit, None
                try:
                    await asyncio.to_thread(commit)
                except Exception as e:
                    logger.warning("context weather latch skipped (%s)",
                                   type(e).__name__)
                queue.put_nowait({
                    "event_type": "system_notice",
                    "notice": "context_weather",
                    "kind": _weather_notice.get("kind"),
                    "zone": _weather_notice.get("zone"),
                    "live_count": _weather_notice.get("live_count"),
                    "delta": None,
                    "message_id": None,
                    "is_complete": False,
                })
            if not stop_seen:
                raise RuntimeError("turn stream ended without a stop reason")
            # OCT-02 post-landing, finding 1: an error the stream conveyed as an
            # EVENT, or ANY stop whose value Letta records as a failed or
            # cancelled run (turn_store.stop_completes — Letta's own map, the
            # one every door uses; latched above, whatever stop came after),
            # is never a completed turn: assistant text that came before it
            # was interim, not the answer, even when the read-back would
            # verify it. The sanitized error path below keeps the turn
            # uncertain — settled, since the run's own stop arrived — and the
            # reconciler, which rejects a failed or cancelled run before
            # reading any text, decides it.
            if stream_error or stop_failed:
                raise RuntimeError("turn stream reported an error")
            if assistant_order:
                streamed_text = "\n\n".join(assistant_parts[mid]
                                             for mid in assistant_order)
                persisted_text = await _verify_persisted_assistant_text(
                    agent_id, target, assistant_order, streamed_text)
            elif stop_reason in SILENT_TURN_STOP_REASONS:
                # A being can legitimately end a turn without saying anything
                # aloud: it spent the turn on a tool call (end_turn), or the
                # run reached max_steps without ever calling send_message.
                # That is a completed SILENT turn, not a failure. Treating it
                # as an error burned the turn_id, showed the human an error
                # panel with an empty bubble, returned 502 from the facade and
                # "turn result was not verified" from Telegram. There is
                # nothing to read back and nothing is voiced
                # (split_sentences("") is empty).
                #
                # Every OTHER stop reason with nothing said falls through to
                # the raise below: an errored, cancelled, approval-blocked or
                # tool-rule-halted run must not be recorded as a completed
                # turn (TURN-SPINE-01) — that burns the turn_id on a fake
                # success and the human's retry replays the emptiness.
                persisted_text = ""
                logger.info("silent turn for %s (stop reason: %s)",
                            being or being_config.redact(agent_id),
                            stop_reason)
                # TURN-SPINE-02: say so, once, in the house's own voice. The
                # visual-only system_notice channel (route_to_file /
                # context_weather idiom) — metadata only, never an
                # assistant_message, never TTS (AGENTS §2.4). Queued BEFORE
                # the turn_result so the client can render it above the reply
                # slot and clear the empty bubble.
                queue.put_nowait({
                    "event_type": "system_notice",
                    "notice": "silent_turn",
                    "reason": stop_reason,
                    "delta": None,
                    "message_id": None,
                    "is_complete": False,
                })
            else:
                raise RuntimeError(
                    "turn ended without a reply "
                    f"(stop reason: {stop_reason or 'unknown'})")
            await asyncio.to_thread(
                _turn_store().finish, being, target["conversation_key"],
                canonical_turn_id, state="completed", safe_status="completed",
                message_ids=assistant_order, final_text=persisted_text)
            completed_ok = True
            queue.put_nowait(_turn_result_event(
                turn_id=canonical_turn_id, status="completed", target=target,
                final_text=persisted_text, persisted=True))
        except Exception as e:
            # ERR-A: never send raw exception text to the browser — str(e) can
            # carry Letta agent/run IDs, provider response bodies, or internal
            # detail. Emit a stable safe message + a reference token (same event
            # type + envelope); log under the SAME token so an operator can still
            # correlate — the ref, stage, type and a bounded stack, never the
            # text (OCT-04; HEARTH_RAW_ERROR_DIAGNOSTICS adds the raw detail).
            # Envelope shape is unchanged — only `content` is redacted (the
            # Lounge/Telegram clients keep parsing it).
            public_msg, err_ref = _public_error(e)
            # OCT-01 / §21 deferral (b): `dispatched` stays armed BEFORE the
            # first event (moving it into the loop was rejected for duplicate-
            # turn risk), so it means "the POST may have left". The POST makes
            # exactly one attempt (generation_client), so a connect that never
            # opened proves no byte reached Letta and no run exists: that turn
            # is failed, not uncertain. events_seen keeps the claim to the POST
            # itself; a read-back that meets a dead Letta after a streamed turn
            # stays uncertain. Status honesty only: both states are terminal
            # and nothing is ever resent.
            never_reached = (dispatched and not events_seen
                             and letta_never_reached(e))
            # OCT-02 ruling H1: Letta answered the POST, before any stream
            # event, with a refusal — a 4xx other than 408/429 (bad request,
            # not found, conflict: another run active on the agent, say). It
            # declined the request itself, so no run of ours exists: the turn
            # is failed and settled and the being stays admitted. A 5xx,
            # 408/429 or a transport failure after the POST left stays
            # uncertain with its receipt open (reconciled, never resent).
            refused = (dispatched and not events_seen and letta_refused(e))
            final_state = ("uncertain"
                           if dispatched and not (never_reached or refused)
                           else "failed")
            try:
                # never_reached / refused also let this owner finish a row a
                # status poll has already aged to uncertain (the 900 s stale rule).
                # OCT-02: having seen the run's own stop reason, nothing more
                # runs upstream and the receipt is settled (a lost answer stays
                # recoverable). Without it — a stream that broke, or one that
                # ended cleanly before the stop event — the turn stays
                # unresolved: its run may still be going, so the lease refuses
                # the being until it is reconciled.
                await asyncio.to_thread(
                    _turn_store().finish, being, target["conversation_key"],
                    canonical_turn_id, state=final_state,
                    safe_status=("turn_uncertain" if final_state == "uncertain"
                                 else "turn_failed"),
                    never_reached=never_reached, refused=refused,
                    run_ended=(dispatched and stop_seen))
            except Exception:
                # The wire never claims more than the store holds: a `failed`
                # the store did not record is reported uncertain.
                if final_state == "failed":
                    final_state = "uncertain"
            # O2-05: a plain category beside the unchanged safe message. The
            # stop / stream facts exist only once the turn was dispatched.
            try:
                category = (_turn_failure_category(
                    e, dispatched=True, never_reached=never_reached,
                    refused=refused, stop_seen=stop_seen,
                    stop_failed=stop_failed, stop_reason=stop_reason,
                    stream_error=stream_error,
                    reply_streamed=bool(assistant_order))
                    if dispatched else "not_sent")
            except Exception:
                category = "unknown"
            queue.put_nowait({
                "event_type": "error",
                "content": f"{public_msg} (ref: {err_ref})",
                "category": category,
                "explanation": TURN_FAILURE_CATEGORIES.get(
                    category, TURN_FAILURE_CATEGORIES["unknown"]),
                "delta": None,
                "message_id": None,
                "is_complete": False,
            })
            queue.put_nowait(_turn_result_event(
                turn_id=canonical_turn_id, status=final_state, target=target,
                persisted=False))
            error_surface.log_error(logger, err_ref, e, stage="converse",
                                    being=being or being_config.redact(agent_id))
        finally:
            if registered:
                turn_registry.end(lease_name)
            if lease_cm is not None:
                lease_cm.__exit__(None, None, None)
            lock.release()
            if dispatched and not completed_ok:
                # OCT-02: this turn went upstream and did not complete here —
                # its run was never seen to end (unresolved), or it ended and
                # the answer was lost on the way (recoverable). Wake the
                # reconciler now that the lease is free (task creation only;
                # this finally stays await-free).
                _kick_reconcile(lease_name or being)
            queue.put_nowait(_END)
            # Failed before arming (should be unreachable): tell the handler
            # rather than strand it. Nothing streamed; everything acquired
            # above was already released. (_arm is a no-op once done.)
            _arm("owner_failed")

    owner_task = asyncio.create_task(_own_turn())
    # Strong reference for the turn's lifetime (the _hands_monitor_tasks
    # idiom): a bare create_task result can be garbage-collected mid-run.
    _turn_owner_tasks.add(owner_task)
    owner_task.add_done_callback(_turn_owner_tasks.discard)

    # R2-008: shield the arming await — a handler cancellation must not
    # propagate INTO the owner's future (the owner keeps running by design;
    # _arm also guards every set_result as the second belt).
    decision = await asyncio.shield(armed)
    if decision == "busy":
        # BUG-26 loser: the owner found the lock taken between the handler's
        # fast-check and its own atomic re-check. Same body as the fast 409.
        return JSONResponse(
            status_code=409,
            content={
                "error": "agent_busy",
                "message": (
                    "This being is currently processing another request; "
                    "only one active request per being is allowed."
                ), "turn_id": canonical_turn_id,
            },
        )
    if decision == "busy_day":
        return JSONResponse(
            status_code=409,
            content={
                "error": "agent_busy",
                "message": (
                    "This being is mid-turn in its autonomous day right "
                    "now. The day yields to your presence — try again in "
                    "a moment."
                ), "turn_id": canonical_turn_id,
            },
        )
    if decision == "turn_unresolved":
        # OCT-02: an earlier turn of this being reached Letta and its run was
        # never seen to end (the Hearth restarted, or lost the stream, mid-run).
        # Nothing was sent; the reconciler is woken and recovers that answer
        # from the run itself. Retryable with the same turn_id.
        _kick_reconcile(being)
        return JSONResponse(
            status_code=409,
            content={
                "error": "turn_unresolved",
                "status": "turn_unresolved",
                "turn_id": canonical_turn_id,
                **_turn_unresolved_words(being),
            },
        )
    if decision == "lease_unprovable":
        # HR-002: the cross-process turn lease could not be PROVEN for a
        # registered (or possibly registered) being — resolver scan failed, or
        # the lease enter itself faulted. Nothing was dispatched; lock and
        # registry were released by the owner's finally. Sanitized and
        # retryable; distinct from the pinned 409s (busy is a fact, this is
        # an inability to establish the fact).
        return JSONResponse(
            status_code=503,
            content={
                "error": "lease_unprovable",
                "message": (
                    "The Hearth could not verify this being is free to take "
                    "a turn just now (turn-coordination check failed). "
                    "Nothing was sent — try again in a moment."
                ), "turn_id": canonical_turn_id,
            },
        )
    if decision == "owner_failed":
        raise HTTPException(status_code=500,
                            detail="internal error starting turn")
    if decision == "park_failed":
        # GPT-NEW-006: the owner acquired the turn, attempted the route_to_file
        # parking under the lock, and the write failed — it released everything
        # (finally) and signalled here. Same 413 the old pre-lock path returned,
        # so the human is told to place the document manually (never a silent
        # drop, never a mid-stream 500).
        return _message_too_large_413(len(req.message), _input_limit)

    async def event_stream():
        # A disposable RELAY (deep-scan BUG-01): reads the owner's queue,
        # frames SSE, and runs the Voicebox TTS block for the live listener.
        # It owns nothing — a client disconnect kills this generator
        # harmlessly while the owner keeps consuming the run. TTS deliberately
        # lives here, not in the owner: when the listener is gone, synthesis
        # stops (exactly the prior behavior); the being's words still land in
        # history via the owner.
        profile = _get_profile(req.profile_key)
        tts_active = profile is not None
        voice = profile["voice"] if tts_active else ""
        model = profile.get("model", "tts-1") if tts_active else ""
        tts_url = profile["tts_url"] if tts_active else ""
        # Lounge on Piper (2026-10-12): a voice was asked for by a key the
        # Lounge does not offer (a page loaded before a voice-file change).
        # No other voice is used in its place; the listener is told, below.
        voice_not_offered = bool(req.profile_key) and not tts_active

        def voice_notice(reason: str, spoken: int) -> str:
            # Visual only, after the verified turn_result: counts and the
            # profile's display name (already on /api/voices), never speech
            # text or an engine address. It asks nothing of the turn.
            return "data: " + json.dumps({
                "event_type": "system_notice", "notice": "voice_unavailable",
                "reason": reason, "spoken": spoken,
                "voice_name": profile.get("name", "") if tts_active else "",
                "delta": None, "message_id": None, "is_complete": False,
            }) + "\n\n"

        while True:
            event_dict = await queue.get()
            if event_dict is _END:
                return
            # Always emit the text event first (P2-S8: its message_id as the
            # opaque key; the owner kept the raw id for its read-back).
            yield f"data: {json.dumps(_wire_event(event_dict))}\n\n"

            evt = event_dict.get("event_type")

            if voice_not_offered:
                if evt == "turn_result" and event_dict.get("status") == "completed":
                    yield voice_notice("not_offered", 0)
                continue

            if not tts_active:
                continue

            if evt == "turn_result" and event_dict.get("status") == "completed":
                # A stop marker or provisional chunk is never spoken. Voice only
                # the exact persisted text after EOF/read-back verification.
                final_text = event_dict.get("canonical_final_text") or ""
                spoken, told = 0, False
                for i, sentence in enumerate(split_sentences(final_text), start=1):
                    try:
                        await tts_synthesize(sentence, voice, model, tts_url)
                        h = hash_payload({
                            "url": tts_url,
                            "model": model,
                            "input": sentence,
                            "voice": voice,
                        })
                        yield (
                            f"data: {json.dumps({'event_type':'audio','hash':h,'sentence_n':i})}\n\n"
                        )
                        spoken += 1
                    except Exception as tts_err:
                        # R09 (2026-10-10): never the exception's text (it can
                        # quote the sentence or provider diagnostics) — one
                        # bounded metadata line under a ref.
                        error_surface.log_error(
                            logger, error_surface.new_ref(), tts_err,
                            stage="tts", being=being, raw=False,
                            context={"sentence": i})
                        # Lounge on Piper (2026-10-12): the listener is told,
                        # once per reply, in fixed words the page owns. The
                        # turn is over and saved; nothing here sends it again
                        # and no other voice is tried. An engine that is not
                        # answering (tts_synthesize's 502) is not asked for the
                        # remaining sentences.
                        down = (isinstance(tts_err, HTTPException)
                                and tts_err.status_code == 502)
                        if not told:
                            told = True
                            yield voice_notice(
                                "not_answering" if down else "error", spoken)
                        if down:
                            break

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# ── OpenAI-compatible façade (/openai/v1) ──────────────────────────────────
# A protocol-translation surface onto the SAME being. Every request is delegated
# to converse() above, so the façade inherits the per-being turn lease, the §6
# large-input route_to_file guard, ERR-A error redaction, and thread routing —
# it re-implements none of them. It exposes ONLY assistant_message content
# (reasoning/tool events are dropped, so a thinking model's reasoning never
# reaches an OpenAI client / AIRI's TTS). Bearer token -> being NAME(s); loopback;
# no raw ids ever cross the wire. Mounted at /openai/v1 (NOT /v1 — the Letta/Hands
# proxy_router already owns /v1/models). See openai_facade.py.
def _load_facade_tokens() -> dict[str, set[str]]:
    """Read the gitignored token->[being names] map. Missing/invalid => empty,
    the safe default (every façade request 401s until deliberately configured)."""
    path = Path(os.environ.get(
        "HEARTH_FACADE_TOKENS_FILE", str(REPO_ROOT / "openai_facade_tokens.json")))
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except Exception:
        logger.warning("openai façade token map unreadable; façade stays disabled")
        return {}
    out: dict[str, set[str]] = {}
    if isinstance(raw, dict):
        for tok, beings in raw.items():
            if (isinstance(tok, str) and not tok.startswith("__")
                    and isinstance(beings, list)):
                out[tok] = {str(b) for b in beings if isinstance(b, str)}
    return out


_FACADE_TOKENS = _load_facade_tokens()
if _FACADE_TOKENS:
    logger.info("openai façade: %d token(s) configured", len(_FACADE_TOKENS))


def _facade_tokens_usable() -> bool:
    """True when at least one configured token reaches at least one being —
    the condition for the bridge door to open at all."""
    return any(_FACADE_TOKENS.values())


def _beings_for_token(token: str | None) -> "set[str] | None":
    """Bearer lookup -> allowed being NAMES (or None), at the same cost for a
    hit and a miss. Compared as BYTES: hmac.compare_digest raises TypeError on a non-ASCII
    str, which turned any 'Bearer sécret' probe into a pre-auth 500 on every
    façade endpoint instead of the intended 401 (review find F1)."""
    if not token:
        return None
    # Every configured token is compared, every time, and each comparison is of
    # two SHA-256 digests (always the same length): a hit costs what a miss
    # costs, whichever entry matches and however long the candidate is. Any
    # container on this machine can time the bridge door, so the lookup must
    # not say how far it got.
    found: "set[str] | None" = None
    try:
        token_d = hashlib.sha256(token.encode("utf-8")).digest()
        for tok, beings in _FACADE_TOKENS.items():
            if hmac.compare_digest(
                    hashlib.sha256(tok.encode("utf-8")).digest(), token_d):
                found = beings
    except Exception:
        return None
    return found or None


def _facade_being_names() -> list[str]:
    """Current being NAMES (YAML configs under BEINGS_ROOT) so the façade can
    intersect a token's allow-set with reality — /models and chat never
    advertise or route to a being that does not exist (BUG-24). Cheap glob, no
    Letta. A genuine READ error RAISES (review find F2): the façade's own
    except-branch then falls back to the token allow-set as designed —
    swallowing here to [] made that fallback dead code and a transient
    BEINGS_ROOT blip hid every being."""
    if not BEINGS_ROOT.is_dir():
        return []
    return [p.stem for p in BEINGS_ROOT.glob("*.yaml")]


def _facade_router():
    return create_openai_facade_router(
        converse=converse,
        make_request=lambda being, message, profile_label: ConverseRequest(
            being=being, message=message, profile_label=profile_label,
            profile_key=None, skip_temporal_gap_note=True),
        beings_for_token=_beings_for_token,
        list_being_names=_facade_being_names,
    )


app.include_router(_facade_router(), prefix=openai_facade.FACADE_PREFIX)

# The bridge door's app: the SAME façade (same converse, same token map) and
# nothing else — no /api, no console, no static files, no docs routes. A
# container that reaches this door meets a plain 404 for everything that is
# not /openai/v1. Served by the lifespan above, and only when a façade token
# is configured (openai_facade.open_bridge_door).
# Every container on this machine can reach it, so its own guard answers 401
# (no valid token) or 413 (a body over the cap) before any body is read.
facade_bridge_app = openai_facade.create_facade_bridge_app(
    _facade_router(), beings_for_token=_beings_for_token)
facade_bridge_app.add_middleware(error_surface.UncaughtErrorBoundary, logger=logger)  # OCT-04
facade_bridge_app.add_exception_handler(RequestValidationError, _request_validation_handler)


# === C1: Sessions and session logs =========================================


def _run_cmd(argv: list[str], timeout: float = 3.0) -> tuple[int, str, str]:
    """Run a subprocess via list-form argv (never shell=True).

    Returns (returncode, stdout, stderr). Never raises — a missing tool
    or timeout yields rc=-1 with the message in stderr.
    """
    try:
        proc = subprocess.run(
            argv, capture_output=True, text=True,
            timeout=timeout, check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except FileNotFoundError as e:
        return -1, "", f"command not found ({error_surface.brief(e)})"
    except subprocess.TimeoutExpired:
        return -1, "", "command timed out"


def _safe_being_name(being: str) -> bool:
    """Allow [A-Za-z0-9._-] only; no '..', no '/'."""
    if not being or ".." in being or "/" in being:
        return False
    return bool(re.fullmatch(r"[A-Za-z0-9._-]+", being))


_SLUG_RE = re.compile(r'^[a-z0-9][a-z0-9\-]{0,63}$')


def _safe_recipe_slug(slug: str) -> str:
    """Validate and return slug, or raise HTTPException(400)."""
    if not slug or not _SLUG_RE.match(slug) or '..' in slug or '/' in slug:
        raise HTTPException(status_code=400, detail="invalid recipe slug")
    return slug


def _session_control_path(being: str) -> Path:
    # SEC-003: resolved-root containment — refuse to read/write through a
    # symlinked/escaping home (raises ValueError on escape). Legit beings resolve
    # to the same path as before. Read callers below degrade to {} on ValueError;
    # write callers are gated by an endpoint-level being_home() check.
    return being_config.resolve_within(being, "Memory", "session_control.json")


def _read_session_control(being: str) -> dict:
    try:
        path = _session_control_path(being)
    except ValueError:
        # Rigged being (symlinked/escaping home) -> read as no session (safe).
        return {}
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}


def _write_session_control_atomic(being: str, data: dict) -> None:
    path = _session_control_path(being)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=".session_control_",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, sort_keys=True)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, str(path))
        tmp_path = None  # consumed by replace
    finally:
        if tmp_path is not None and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def _merge_session_control_rmw(being: str, updates: dict, skip_if=None) -> bool:
    """Locked read → merge → atomic write of session_control.json (BUG-14 /
    GPT-NEW-004): merge ONLY the given keys under the sibling-dotfile RMW lock,
    preserving every field a concurrent writer (the runner's startup/turn/
    finalization writes, or a Steward stop) set. The launcher's publish and the
    Steward stop both go through here so neither full-replaces the other's
    fields. Runs off the event loop (asyncio.to_thread); the endpoint has already
    proved the being's home is contained.

    skip_if, when given, is called with the record under that lock. A true
    result writes nothing and returns False. Otherwise the merge is written
    and this returns True."""
    path = _session_control_path(being)
    with file_lock.locked_file(path, strict=True):   # R2-004: fail closed
        current = _read_session_control(being)
        if not isinstance(current, dict):
            current = {}
        if skip_if is not None and skip_if(current):
            return False
        current.update(updates)
        _write_session_control_atomic(being, current)
    return True


def _stop_session_control_rmw(being: str, stop_fields: dict) -> None:
    """Steward stop_requested, merged under the RMW lock so a concurrent
    status/turn/startup writer that read the pre-stop state can't clobber it.

    R2-004: fail-closed like every session_control writer, but a STOP is never
    silently dropped — on a lock refusal record it on House Vitals and re-raise so
    the /api/session/stop route surfaces a truthful 409 (the app-level
    LockUnavailable handler) and the Steward re-issues. Runs off the loop."""
    try:
        # A Session that has already ended is nothing to stop. Do not
        # rewrite who asked — the record stays as the runner left it.
        _merge_session_control_rmw(
            being, stop_fields,
            skip_if=lambda cur: bool(cur.get("ended_at")))
    except file_lock.LockUnavailable:
        warnings_ledger.note("session_stop_refused",
                             f"Steward stop for {being} could not be written "
                             "(settings busy)")
        raise


_SESSION_REFUSED_DAY_RUNNING = "day_running"   # _locked_session_start's refusal (O3-09)
_SESSION_REFUSED_UNREADABLE = "control_unreadable"   # ... and Kimi L10's


def _session_day_running_409(being: str) -> JSONResponse:
    """The Session runner's own refusal words, as the page's 409 (O3-09)."""
    return JSONResponse(status_code=409, content={
        "error": "day_running",
        "message": run_session.day_running_words(being)})


def _locked_session_start(being: str, spawn, launch_fields: dict):
    """R2-007: the running-check, the spawn, and the session_id/pid publish
    happen under ONE session_control file lock, so two concurrent
    /api/session/start calls can never both pass _runner_running_for and both
    spawn — the loser waits on the lock, re-checks, and sees the winner's
    live pid. The runner child's own first merge (B3) waits on the same lock,
    which this holder releases in milliseconds, so the child always reads the
    launcher-published session_id before writing.

    spawn: zero-arg callable -> Popen (called ONLY when no runner is running).
    launch_fields: the launcher-owned fields, merged (with the fresh pid)
    after a successful spawn. Returns the process, None when a session is
    already running, _SESSION_REFUSED_UNREADABLE when the record is there
    but cannot be read (Kimi L10), or _SESSION_REFUSED_DAY_RUNNING when the being's
    autonomous day is running (O3-09). Blocking — call via a thread; a
    LockUnavailable propagates to the app-level 409 handler.

    O3-09: the day check sits under the lock and BEFORE the spawn and the
    publish, so nothing is started and launch_fields' reset of the stop
    fields can never reach a Stop that was pressed for a running day (the
    day's claim and the console's Stop are written under this same lock)."""
    path = _session_control_path(being)
    with file_lock.locked_file(path, strict=True):
        if _runner_running_for(being):
            return None
        # Kimi L10: a record that is there but cannot be read is not "no
        # day" — the day's claim lives in it. Refuse; spawn and write nothing
        # (the publish below would overwrite a live day's claim).
        if run_session.control_unreadable(path):
            return _SESSION_REFUSED_UNREADABLE
        current = _read_session_control(being)
        if not isinstance(current, dict):
            current = {}
        if run_session.day_claim_live(current, being):
            return _SESSION_REFUSED_DAY_RUNNING
        p = spawn()
        fields = dict(launch_fields)
        fields["session_pid"] = p.pid
        # The end marks are cleared below so a Stop in the gap still lands.
        # The previous end time is kept in its own field for the runner's anchor.
        # A Start whose runner stopped before writing anything leaves no
        # end of its own; the end it had kept is still the last one known.
        prev_end = current.get("ended_at")
        if not (isinstance(prev_end, str) and prev_end.strip()):
            prev_end = current.get("previous_ended_at")
        fields["previous_ended_at"] = (
            prev_end if isinstance(prev_end, str) and prev_end.strip()
            else None)
        current.update(fields)
        try:
            _write_session_control_atomic(being, current)
        except OSError as e:
            # Parity with the old post-spawn publish: never kill a spawned
            # session over a bookkeeping write; warn loudly instead.
            logger.warning("session_control.json write failed for %s: %s",
                           being, error_surface.brief(e))
        return p


def _atomic_write_json(path: Path, data: dict) -> None:
    """Write data as JSON to path atomically (mkstemp → fsync → os.replace)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".recipe_", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _read_proc_cmdline(pid: int) -> "list[bytes] | None":
    """The argv (NUL-separated) of a live pid via /proc/<pid>/cmdline, or None if
    it is not running. Split out so it can be faked in tests (BUG-56)."""
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return [a for a in f.read().split(b"\x00") if a]
    except OSError:
        return None


def _runner_running_for(being: str) -> bool:
    """True if a run_session.py subprocess is alive for this being.

    BUG-56: keyed on the RECORDED session_pid + /proc/<pid>/cmdline, not a
    `pgrep -f` text match. The old pattern matched the WHOLE cmdline, which used
    to include the raw --prompt on argv — so being A's runner (…--prompt "…--being
    B…") satisfied the pattern for B, falsely marking B running and 409-ing B's
    own session/start. We check only THIS being's recorded pid, confirm it is a
    run_session.py process (a recycled pid running something else fails), and
    match --being as an exact argv PAIR. BUG-57 has since removed --prompt from
    argv entirely (it is fed on stdin), so the pair-match is now defensive."""
    # The rule itself is shared with the Conductor's day spawn (Kimi M1):
    # orchestra_common.session_runner_live.
    return oc.session_runner_live(_read_session_control(being), being,
                                  read_cmdline=_read_proc_cmdline)


class SessionStartRequest(BaseModel):
    being: str
    schedule: list[dict]
    opening_prompt: str
    audio: bool = False


class SessionStopRequest(BaseModel):
    being: str
    requested_by: str = "steward"
    reason: str = ""


_SESSION_LOG_RE = re.compile(
    r"^session_(?:log_[A-Za-z0-9-]+\.md|run_[A-Za-z0-9-]+\.log)$"
)

# UI-24: session_run_*.log captures full runner stdout/stderr (one line per
# streamed token), so a long autonomous day produces a multi-MB file. The viewer
# serves only the last N bytes by default so a blind wholesale load can't wedge
# the console; the whole file stays on disk untouched. `tail_bytes` lets a caller
# ask for more, bounded by a ceiling.
_SESSION_LOG_TAIL_DEFAULT = 256 * 1024      # 256 KB
_SESSION_LOG_TAIL_MAX = 4 * 1024 * 1024     # 4 MB ceiling on an explicit request


@app.post("/api/session/start")
async def session_start(req: SessionStartRequest) -> Any:
    being = req.being.strip()
    if not _safe_being_name(being):
        raise HTTPException(status_code=400, detail=f"invalid being name: {being!r}")
    # SEC-003: validate the Memory ROOM (not just the home) up front, so the
    # run-log + session_control writes below — all rooted at Memory/ — are already
    # proven contained and can never surface a containment ValueError as a 500.
    # (resolve_within asserts name + home + room; mirrors session_logs_list/export.)
    try:
        await asyncio.to_thread(being_config.resolve_within, being, "Memory")
    except ValueError:
        raise HTTPException(status_code=400, detail=f"invalid being name: {being!r}")

    try:
        cfg = await asyncio.to_thread(being_config.load, being)
    except FileNotFoundError:
        # OCT-04: the being's name, not the OS / loader text with its path.
        raise HTTPException(status_code=404, detail=f"being not found: {being}")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=error_surface.validation_detail(
            logger, e, stage="being_config", being=being))

    if cfg.get("status") == "archived":
        raise HTTPException(
            status_code=403,
            detail=f"being is archived: {being}",
        )
    if not being_config.capability(being, "autonomous_sessions", default=False):
        # The Steward reads this sentence on the Sessions page: say where the
        # switch is (the WBC card that writes this flag), not the flag's name.
        raise HTTPException(
            status_code=403,
            detail=(f"Autonomous sessions are off for {being}. Turn them on in "
                    f"the Well-Being Center: open {being}, then Tools, then "
                    "Autonomous sessions."),
        )

    if not isinstance(req.schedule, list) or not req.schedule:
        raise HTTPException(status_code=400, detail="schedule must be a non-empty list")
    for i, seg in enumerate(req.schedule):
        if not isinstance(seg, dict) or "model" not in seg or "turns" not in seg:
            raise HTTPException(
                status_code=400,
                detail=f"schedule[{i}] must have 'model' and 'turns'",
            )
        # BUG-58: mirror the runner's validate_schedule — a non-str/empty model
        # (or a bool masquerading as int for turns) dies at the runner's argv
        # parse, so refuse it HERE instead of returning ok for a session that
        # never starts.
        if not isinstance(seg["model"], str) or not seg["model"].strip():
            raise HTTPException(
                status_code=400,
                detail=f"schedule[{i}].model must be a non-empty string",
            )
        if not isinstance(seg["turns"], int) or isinstance(seg["turns"], bool) \
                or seg["turns"] < 1:
            raise HTTPException(
                status_code=400,
                detail=f"schedule[{i}].turns must be a positive int",
            )

    if await asyncio.to_thread(_runner_running_for, being):
        return JSONResponse(
            status_code=409,
            content={
                "error": "session_already_running",
                "message": f"a session is already running for {being}",
            },
        )

    # O3-09: the being's autonomous day is running — refuse with the runner's
    # own reason, before the lease check (a day mid-turn would otherwise read
    # as the vaguer "mid-turn on another surface"). Advisory fast path; the
    # locked start below makes the same check before it spawns or publishes.
    if await asyncio.to_thread(
            lambda: run_session.day_claim_live(_read_session_control(being), being)):
        return _session_day_running_409(being)

    # O3-08: the runner refuses a launch payload over its bound and the
    # Session would never start — say so now instead of answering "ok".
    launch_payload = run_session.encode_launch(req.schedule, req.opening_prompt)
    if len(launch_payload) > run_session.LAUNCH_STDIN_MAX_BYTES:
        raise HTTPException(
            status_code=400,
            detail=("The schedule and opening prompt together are too large "
                    "for one Session. Shorten them and try again."))

    # BUG-08: refuse a session start while the being is mid-turn on another
    # surface — the same cross-process turn lease run_session's preflight now
    # takes (holder "session"). Fast, legible refusal (the Sessions console
    # renders data.message on a 409); the runner's own preflight lease remains
    # the correctness guarantee, this is the operator-facing fast path.
    if await asyncio.to_thread(oc.lease_busy, being):
        return JSONResponse(
            status_code=409,
            content={
                "error": "being_busy",
                "message": (f"{being} is currently mid-turn on another surface "
                            "(the Lounge, Telegram, an Orchestra day, or a Hands "
                            "run) — try again once it is idle"),
            },
        )

    # P2-O5: a turn left unresolved by a crash would refuse the runner's own
    # lease at its first step anyway; say so now, before anything is spawned,
    # with the converse door's words (the seam stays the safety).
    if await asyncio.to_thread(_turn_unresolved_now, being):
        return _turn_unresolved_409(being)

    # One local model at a time, asked BEFORE the not-running and loading
    # looks. With one body at a time the other body is always down, so the
    # not-running sentence would tell the Steward to start a second model.
    # The by-name refusal names who to stop. Nothing is spawned.
    _held_why = await asyncio.to_thread(
        _session_schedule_hold, being, req.schedule)
    if _held_why:
        return JSONResponse(
            status_code=409,
            content={"error": "local_model_held", "message": _held_why})

    # Kimi Q1: the Session's first model is a local server that is provably
    # not running — every turn of that segment would fail in the run log,
    # where the Steward does not look. Say so now; nothing is spawned.
    _model_down = await asyncio.to_thread(
        _session_model_down_words, req.schedule[0].get("model"))
    if _model_down:
        return JSONResponse(
            status_code=409,
            content={"error": "model_not_running", "message": _model_down})

    _model_loading = await asyncio.to_thread(
        _session_model_loading_words, req.schedule[0].get("model"))
    if _model_loading:
        return JSONResponse(
            status_code=409,
            content={"error": "model_loading", "message": _model_loading})

    session_id = str(uuid.uuid4())
    argv = [
        sys.executable,
        str(REPO_ROOT / "scripts" / "run_session.py"),
        "--being", being,
        "--session-id", session_id,   # GPT-NEW-004: ONE parent-generated id; the
                                      # runner no longer mints a competing one.
        "--launch-stdin",   # O3-08 / BUG-57: the schedule (its segments carry
                            # private instructions) AND the opening prompt are
                            # fed on stdin, never on argv — routing only here.
    ]

    # Capture the runner's stdout/stderr to a per-session log so a
    # UI-launched session is debuggable (otherwise DEVNULL discards every
    # turn trace and preflight error). The runner mints its own session_id
    # for session_log_<id>.md; this server-side session_id names the raw
    # subprocess trace only. Logging must never block a session start, so
    # an open failure falls back to DEVNULL.
    run_log_fh = None
    # SEC-003: contained path (the up-front being_home() guard already rejected an
    # escaping home, so this resolve_within won't raise here).
    run_log_path = being_config.resolve_within(
        being, "Memory", f"session_run_{session_id}.log")
    try:
        run_log_path.parent.mkdir(parents=True, exist_ok=True)
        run_log_fh = open(run_log_path, "w", encoding="utf-8")
    except OSError as e:
        logger.warning("run-log open failed for %s: %s", being,
                       error_surface.brief(e))
        run_log_fh = None

    _stdout = run_log_fh if run_log_fh is not None else subprocess.DEVNULL
    _stderr = (subprocess.STDOUT if run_log_fh is not None
               else subprocess.DEVNULL)

    def _spawn_runner(payload: bytes) -> subprocess.Popen:
        # BUG-57 / O3-08: feed the schedule and the opening prompt on stdin
        # so neither rides argv (/proc/<pid>/cmdline). Write + close so the
        # runner's single bounded read completes; the detached child keeps
        # running.
        p = subprocess.Popen(
            argv, stdout=_stdout, stderr=_stderr,
            stdin=subprocess.PIPE, start_new_session=True)
        try:
            if p.stdin is not None:
                p.stdin.write(payload)
                p.stdin.close()
        except OSError:
            pass
        return p

    # The launcher-owned session metadata (GPT-NEW-004): launch identity + a
    # reset of any stale Steward-stop fields from a prior session; the runner
    # owns model/turn/phase/finalization. session_pid is added inside the
    # locked start below and cleared ONLY at the runner's verified,
    # ownership-guarded finalization.
    launch_fields = {
        "session_id": session_id,
        "being": being,
        "schedule": req.schedule,
        "opening_prompt": req.opening_prompt,
        "audio": req.audio,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "started_by": "/api/session/start",
        "stop_requested": False,
        "stop_requested_at": None,
        "stop_requested_by": None,
        "stop_reason": None,
        "ended_at": None,
        "ended_by": None,
        "end_note": None,
    }
    # B7: a refused/lost start never spawns a runner, so the just-opened empty
    # session_run_<id>.log would orphan. Drop it on those paths ONLY — never on a
    # real start, where the child has inherited the fd and is still writing.
    def _drop_empty_run_log() -> None:
        try:
            run_log_path.unlink(missing_ok=True)
        except OSError:
            pass

    # R2-007: check → spawn → publish under ONE session_control lock, so two
    # concurrent starts can never both pass the running-check and both spawn
    # (the pre-lock check above stays as the fast advisory 409).
    try:
        proc = await asyncio.to_thread(
            _locked_session_start, being,
            lambda: _spawn_runner(launch_payload), launch_fields)
    except OSError as e:
        if run_log_fh is not None:
            run_log_fh.close()
        _drop_empty_run_log()   # spawn/open failed — no live child exists
        # OCT-04: stable text + ref; the OS error (with its paths) stays out.
        raise HTTPException(status_code=500, detail=error_surface.public_detail(
            logger, e, stage="session_start", being=being))
    except file_lock.LockUnavailable:
        # B7: strict-lock refusal — the spawn never ran, so no live child
        # exists; drop the empty log, then re-raise to the app-level 409 handler.
        if run_log_fh is not None:
            run_log_fh.close()
        _drop_empty_run_log()
        raise
    except BaseException:
        # B7: includes CancelledError — the worker thread may still spawn a REAL
        # child and publish its pid, whose inherited fd keeps writing, so DO NOT
        # unlink here. Close the parent copy only.
        if run_log_fh is not None:
            run_log_fh.close()
        raise

    # The child has inherited the fd and continues writing to it; the
    # parent's copy is no longer needed.
    if run_log_fh is not None:
        run_log_fh.close()

    if proc == _SESSION_REFUSED_DAY_RUNNING:
        # O3-09: a day began (or was seen) under the lock — nothing was
        # spawned and session_control was not written.
        _drop_empty_run_log()
        return _session_day_running_409(being)

    if proc == _SESSION_REFUSED_UNREADABLE:
        # Kimi L10: nothing was spawned and the record was not written.
        _drop_empty_run_log()
        return JSONResponse(status_code=409, content={
            "error": "session_control_unreadable",
            "message": run_session.control_unreadable_words(being)})

    if proc is None:
        # Lost the locked re-check: a session is already running. Remove the
        # just-opened (empty) run log — no runner will ever write it.
        _drop_empty_run_log()
        return JSONResponse(
            status_code=409,
            content={
                "error": "session_already_running",
                "message": f"a session is already running for {being}",
            },
        )

    return {"session_id": session_id, "ok": True}


@app.post("/api/session/stop")
async def session_stop(req: SessionStopRequest) -> dict:
    being = req.being.strip()
    if not _safe_being_name(being):
        raise HTTPException(status_code=400, detail=f"invalid being name: {being!r}")
    # SEC-003: resolved-root containment. being_home gives the home (for the 404
    # check); resolve_within(being,"Memory") additionally proves the Memory ROOM
    # is contained, so the session_control write below can never surface a
    # containment ValueError as a 500 (an escaping Memory room -> clean 400).
    try:
        being_dir = being_config.being_home(being)
        being_config.resolve_within(being, "Memory")
    except ValueError:
        raise HTTPException(status_code=400, detail=f"invalid being name: {being!r}")
    if not being_dir.is_dir():
        raise HTTPException(status_code=404, detail=f"being not found: {being}")

    stop_fields = {
        "stop_requested": True,
        "stop_requested_at": datetime.now(timezone.utc).isoformat(),
        "stop_requested_by": (req.requested_by or "steward").strip(),
        "stop_reason": (req.reason or "").strip(),
    }
    try:
        # Whole read-merge-write under the RMW lock, off the event loop (BUG-14).
        await asyncio.to_thread(_stop_session_control_rmw, being, stop_fields)
    except OSError as e:
        # OCT-04: stable text + ref; the OS error (with its paths) stays out.
        raise HTTPException(status_code=500, detail=error_surface.public_detail(
            logger, e, stage="session_stop", being=being))
    return {"ok": True}


SESSION_STATUS_FIELDS = (
    "session_id", "current_turn", "turn_budget", "current_model",
    "current_segment_index", "current_role", "current_label",
    "stop_requested", "stop_requested_at", "stop_requested_by",
    "stop_reason", "started_at", "ended_at", "ended_by",
    "end_note",
)


@app.get("/api/session/status/{being}")
async def session_status(being: str) -> dict:
    """Return stable session state for the UI.

    Synthesizes current_phase from the contents of session_control.json
    plus the live runner-process check. Priority (operator-facing):
      ended > stop_requested > handoff > running > idle
    stop_requested takes precedence over handoff so the operator sees
    the stop signal regardless of which phase the runner is in. The
    stop_* metadata fields are always returned alongside (the UI's
    stop banner renders whenever stop_requested is true, independently
    of current_phase).
    """
    if not _safe_being_name(being):
        raise HTTPException(status_code=400, detail=f"invalid being name: {being!r}")
    data = await asyncio.to_thread(_read_session_control, being)
    running = await asyncio.to_thread(_runner_running_for, being)

    out: dict = {"being": being, "running": bool(running)}
    for k in SESSION_STATUS_FIELDS:
        out[k] = (data.get(k) if data else None)

    # current_phase synthesis (priority: ended > stop_requested > handoff > running > idle)
    if not data:
        out["current_phase"] = "idle"
    elif out.get("ended_at") and not running:
        out["current_phase"] = "ended"
    elif data.get("stop_requested"):
        out["current_phase"] = "stop_requested"
    elif running and data.get("current_phase") == "handoff":
        # BUG-55: gate handoff on liveness — a runner that crashed DURING handoff
        # leaves current_phase="handoff" with no ended_at, which reported phase
        # "handoff" forever. A dead runner now falls through to idle.
        out["current_phase"] = "handoff"
    elif running:
        out["current_phase"] = "running"
    else:
        out["current_phase"] = "idle"

    return out


# ── Hands (caged Letta-Code action session) ───────────────────────────────
# Hands is a short-lived, launched action session: server.py owns the launch
# (it already owns the session subprocess pattern). The cage is scripts/
# hands_cage.py — the OS boundary — and is NOT loosened here. The caged Letta
# Code reaches ONLY the Hearth proxy (no direct Letta/Ollama/internet); the
# proxy injects the real upstream password, so no credentials enter the cage.
# Readiness/state vocabulary and preflight come from manage_router (shared).
HANDS_TASK_MAX = 8000
HANDS_TIMEOUT_DEFAULT = 300  # seconds; matches hands_cage.py's own default

# Hands request watcher (Step 3) — always-on background poller over each being's
# Hands/.queue/. Tick is a few seconds so a run starts shortly after the turn;
# request TTL is generous (orphan sweep); processing TTL is short (a launch is
# near-instant, so a lingering claim is a crash). Mirrors hearth_comfy.py's
# WATCHER_TICK / REQUEST_TTL / PROCESSING_TTL convention (constants by the watcher).
HANDS_WATCHER_TICK = 3.0
HANDS_REQUEST_TTL = 1800       # ~30 min — orphaned request.json swept
HANDS_PROCESSING_TTL = 300     # ~5 min — stuck/crashed claim swept
# Interrupted-run notes that could not be written are retried this often.
HANDS_NOTE_RETRY_SECONDS = 30.0
_hands_note_scan_at: dict[str, float] = {}
# OCT-04 review round 4: the watcher globs ANY file in a being's Hands/.queue,
# so a queue file's name is no proof the request_hands tool made it (its ids
# are "<UTC stamp>-<8 hex>"). A log line names any other file by a digest
# (error_surface.file_label); a dropped file's own name only on the opt-in
# raw line.
_HANDS_REQUEST_ID_RE = re.compile(r"\d{8}T\d{6}Z-[0-9a-f]{8}")
_HANDS_EXPIRED_SUFFIX = ".expired.json"
_HANDS_QUEUE_SUFFIXES = (".request.json", ".processing.json", _HANDS_EXPIRED_SUFFIX)
# A request file is a few thousand characters at most (direction + label caps);
# anything bigger is not read into memory or parsed.
HANDS_REQUEST_READ_MAX = 131072


def _hands_read_request(path: Path) -> dict:
    """Read one queue file, bounded. Raises OSError/ValueError if it cannot be
    read, is too large, or is not a JSON object."""
    with open(path, "rb") as fh:
        raw = fh.read(HANDS_REQUEST_READ_MAX + 1)
    if len(raw) > HANDS_REQUEST_READ_MAX:
        raise ValueError("request is too large")
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("request is not a JSON object")
    return data


def _hands_queue_label(name) -> str:
    return error_surface.file_label(name, _HANDS_REQUEST_ID_RE,
                                    _HANDS_QUEUE_SUFFIXES, kind="queue file")

# Internal orientation prompt used when no Steward direction is supplied. Hands
# is a default-available capability, not a task runner, so a direction is
# OPTIONAL. This text is NEVER stored in a run record, echoed in an API
# response, or logged — only direction_length (0 when this default is used).
HANDS_DEFAULT_ORIENTATION = (
    "You have Hands available for this session. Orient in your Hearth home. "
    "Use Chamber for files and project work, Lattice for structured notes if "
    "available, and Memory as read-only context if available. Do not modify "
    "Memory. Use the available home surfaces to support your agency and work; "
    "if no specific task was given, briefly inspect what surfaces are available "
    "and wait for the next useful step."
)

# Live monitor tasks, kept referenced so the event loop doesn't GC them
# mid-run; each removes itself on completion.
_hands_monitor_tasks: set[asyncio.Task] = set()
# A reaped cage can still have a monitor persisting its ordinary completion.
# Recovery must leave that run alone until the monitor has finished.
_hands_monitored_runs: set[tuple[str, str]] = set()

# P2-S10: the cage launcher (scripts/hands_cage.py) gets a MINIMAL environment,
# never the Hearth server's whole one. The launcher itself needs a PATH (it
# runs `bwrap` by name), a HOME, the locale and the temp directory, plus the
# two variables it documents and reads — HEARTH_HANDS_TOKEN (the run's scope
# token) and HEARTH_HANDS_AGENT_ID — which are set per run. Whatever else the
# server's process carries stays out (the cage itself starts from bwrap
# --clearenv either way; this keeps it out of the launcher too).
HANDS_LAUNCH_ENV_KEYS = ("PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR")


def _hands_launch_env(token: str, agent_id: str) -> dict[str, str]:
    """The cage launcher's whole environment: the allow-listed variables that
    are set in this process, a default PATH if none is, and the run's own
    token + agent (handed in env-to-env, never on argv — SEC-002)."""
    env = {k: os.environ[k] for k in HANDS_LAUNCH_ENV_KEYS if k in os.environ}
    env.setdefault("PATH", os.defpath)
    env["HEARTH_HANDS_TOKEN"] = token
    env["HEARTH_HANDS_AGENT_ID"] = agent_id
    return env


class HandsStartRequest(BaseModel):
    being: str
    # Optional Steward direction. `direction` is the preferred field; `task` is
    # kept as a back-compat alias. Both default to empty — Hands needs neither,
    # and an empty value means the internal orientation prompt is used (never
    # stored/echoed/logged).
    direction: str = ""
    task: str = ""
    label: str = ""


def _hands_resolve_manifest(being: str) -> tuple[Optional[dict], bool]:
    """Resolve a being OR probe manifest by name (no raw id exposed). Returns
    (manifest|None, is_probe). A being scaffold (beings/<name>.yaml) wins ONLY
    when it carries an agent_id; otherwise the probe manifest
    (probes/<name>.yaml) — mirroring manage_router._resolve so the launch/status
    routes accept the same active probes the WBC state route does. A probe's
    beings-side scaffold (status 'probe', NO agent_id) deliberately falls
    through to the /probes manifest (which holds the agent_id and the
    'live'→active status), so probes resolve as probes — not as a malformed
    prepared_home. Never raises; an unknown/malformed name yields (None,
    False)."""
    try:
        cfg = being_config.load(being)
        # A beings-side config with status 'probe' is the probe SCAFFOLD
        # sentinel — 'probe' is a kind-marker, not a lifecycle. Such an entity
        # is a probe whose authoritative status lives in /probes, so fall
        # through. A real being (status active/live/archived/quarantined) with
        # an agent_id is accepted here.
        if cfg.get("agent_id") and cfg.get("status") != "probe":
            return cfg, False
    except (FileNotFoundError, ValueError):
        pass
    path = PROBES_ROOT / f"{being}.yaml"
    if path.is_file():
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (yaml.YAMLError, OSError):
            return None, False
        if isinstance(data, dict) and data.get("agent_id"):
            return data, True
    return None, False


def _hands_eligibility(cfg: dict, is_probe: bool) -> tuple[bool, Optional[str]]:
    """Lifecycle eligibility for a Hands launch, via the shared governance
    derivation. Returns (eligible, lifecycle_state). Eligible only for an
    ACTIVE prepared_home or probe entity (archived/quarantined/unknown are
    refused). Scope is intentionally NOT broadened beyond those two."""
    gov = _derive_governance(manifest_status=cfg.get("status"), is_probe=is_probe)
    ls = gov["lifecycle_state"]
    return (gov["purpose_profile"] in ("prepared_home", "probe")
            and ls == "active"), ls


def _write_hands_record(being: str, run_id: str, record: dict) -> None:
    """Persist a Hands run record to BOTH the per-run durable status.json and
    the control pointer (latest-run quick-read). Metadata only — the caller
    must never put agent_id, argv, task text, or log content in `record`."""
    _atomic_write_json(hands_runs_dir(being) / run_id / "status.json", record)
    _atomic_write_json(hands_control_path(being), record)


def _open_hands_run_log(path: Path):
    """Private client output: never readable by the group or other users."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        return os.fdopen(fd, "w", encoding="utf-8")
    except BaseException:
        os.close(fd)
        raise


async def _hands_recover_interrupted(beings_root: Path) -> None:
    """Recover unfinished per-run records at startup; signal nothing."""
    if not beings_root.is_dir():
        return
    for home in sorted(beings_root.iterdir()):
        if home.is_symlink() or not home.is_dir() or not _safe_being_name(home.name):
            continue
        try:
            being_config._safe_being_name(home.name)
        except Exception:
            continue    # not a home (shared folders, archives): no log line
        await _hands_recover_being(beings_root, home.name)


async def _hands_recover_being(beings_root: Path, being: str) -> None:
    """Retry unfinished runs independently of the latest pointer, at startup
    and during watcher ticks. Only per-run records are written. A failed write
    leaves the unfinished record discoverable even after a later launch.

    Serialize discovery with launch publication; preserve verified live cages
    and runs whose local monitor still owns completion. A dead cage says nothing
    about a remote turn: receipts remain the turn reconciler's responsibility.
    """
    try:
        being_config.resolve_within(being, "Hands", "runs")
        async with _get_launch_lock(being):
            # A monitor can finish during discovery awaits. Keep its ownership
            # for this pass so a stale active snapshot cannot replace completion.
            monitored_runs = _hands_monitored_runs.copy()
            runs = hands_runs_dir(being, beings_root)
            records = {}
            if runs.is_dir():
                for run_dir in sorted(runs.iterdir()):
                    if (run_dir.is_symlink() or not run_dir.is_dir()
                            or not _HANDS_REQUEST_ID_RE.fullmatch(run_dir.name)
                            or (run_dir / "status.json").is_symlink()):
                        continue
                    try:
                        records[run_dir.name] = await asyncio.to_thread(
                            _hands_read_request, run_dir / "status.json")
                    except (OSError, ValueError):
                        continue
            # Legacy pointers may predate a per-run record. Seed that run once;
            # an existing per-run terminal outcome always wins over the pointer.
            pointer = await asyncio.to_thread(read_hands_control, being, beings_root)
            run_id = pointer.get("run_id")
            if (hands_control_claims_active(pointer) and isinstance(run_id, str)
                    and _HANDS_REQUEST_ID_RE.fullmatch(run_id)):
                run_dir = runs / run_id
                if not run_dir.is_symlink() and not (run_dir / "status.json").is_symlink():
                    records.setdefault(run_id, pointer)
            for run_id, record in records.items():
                if (not hands_control_claims_active(record)
                        or (being, run_id) in monitored_runs
                        or (being, run_id) in _hands_monitored_runs
                        or _hands_proc_is_ours(record.get("pid"), record.get("proc_starttime"), being)):
                    continue
                updated = {**record, "being": being, "run_id": run_id,
                           "status": "interrupted", "turns": None,
                           "ended_at": datetime.now(timezone.utc).isoformat(),
                           "inbox_note": None, "note_pending": True}
                try:
                    # No durable outcome, no note; the next scan retries the
                    # still-active per-run record rather than relying on a pointer.
                    await asyncio.to_thread(_atomic_write_json, runs / run_id / "status.json", updated)
                except OSError as e:
                    error_surface.log_error(logger, error_surface.new_ref(), e,
                                            stage="hands_recover_interrupted", being=being)
    except Exception as e:
        error_surface.log_error(logger, error_surface.new_ref(), e,
                                stage="hands_recover_interrupted", being=being)
    await _hands_deliver_pending_notes(beings_root, being)


async def _hands_deliver_pending_notes(beings_root: Path, being: str) -> None:
    """Deliver the note for every interrupted run of this being that still
    owes one. Reads the per-run records, not the latest-run pointer, so a run
    that started afterwards changes nothing. Never signals a process, never
    touches a remote-turn receipt or writes the shared control pointer."""
    try:
        runs = hands_runs_dir(being, beings_root)
        if runs.is_symlink() or not runs.is_dir():
            return
        for run_dir in sorted(runs.iterdir()):
            if (run_dir.is_symlink() or not run_dir.is_dir()
                    or not _HANDS_REQUEST_ID_RE.fullmatch(run_dir.name)):
                continue
            try:
                if (run_dir / "status.json").is_symlink():
                    continue
                record = _hands_read_request(run_dir / "status.json")
            except (OSError, ValueError):
                continue
            if record.get("status") != "interrupted" or record.get("note_pending") is not True:
                continue
            run_id = run_dir.name
            note = await asyncio.to_thread(_write_hands_inbox_note, being, run_id, record)
            if not note:
                continue
            done = {**record, "inbox_note": note, "note_pending": False}
            await asyncio.to_thread(_atomic_write_json, run_dir / "status.json", done)
    except Exception as e:
        error_surface.log_error(logger, error_surface.new_ref(), e,
                                stage="hands_deliver_pending_notes", being=being)


def _hands_cage_flags(stderr_path: Path) -> dict:
    """What the cage said about itself, read from the first bytes of the run's
    stderr.log: its one fixed line about write speed, matched exactly as a whole
    line. Only a status note rides on it; nothing is granted or refused by it."""
    try:
        with open(stderr_path, "rb") as f:
            head = f.read(2048).decode("utf-8", "replace").splitlines()
    except OSError:
        return {}
    from hands_cage import THROTTLE_OFF_NOTE
    flags = {}
    if THROTTLE_OFF_NOTE in head:
        flags["write_limit_off"] = True
    return flags


async def _hands_monitor(
    being: str, run_id: str, proc: subprocess.Popen,
    stdout_path: Path, stderr_path: Path, record: dict,
    token: str | None = None,
) -> None:
    """Wait for a Hands subprocess and write its terminal record. Status maps
    to 'exited' (rc 0) or 'error' (rc != 0) — and, N7, to 'no_turn' when the
    door proved NO turn was accepted for this run, whatever the return code: a
    run that took no turn is a failed run and must never read as an ordinary
    exit (the 2026-10-09 rehearsal's did: rc 0, nothing done). `turns` is that
    count; null when it is unknown. Pending owners or ambiguous POST outcomes
    yield error/null, not no_turn; a legacy unregistered count keeps the old
    rc mapping. Byte counts only — never content.

    SEC-001: this is the run's always-runs completion path (proc.wait returns on
    normal exit, error, the cage's --timeout kill, or a crash), so it owns
    unscoping the run's per-run token — in a finally, so the proxy re-scopes even
    if the record finalize below fails."""
    _hands_monitored_runs.add((being, run_id))
    try:
        rc = await asyncio.to_thread(proc.wait)
        from hands_cage import BUDGET_EXIT_CODES
        termination_reason = next((key for key, code in BUDGET_EXIT_CODES.items()
                                   if code == rc), None)
        # Cage exit revokes future requests immediately. Admitted owners still
        # drain under their existing lock/lease and report outcomes separately.
        if token:
            _hands_run_tokens.pop(token, None)
        ended_at = datetime.now(timezone.utc).isoformat()

        def _size(p: Path) -> int:
            try:
                return p.stat().st_size
            except OSError:
                return 0

        turns = _hands_run_turns.get(token) if token else None
        uncertain = bool(token and (_hands_run_pending.get(token, 0)
                                    or token in _hands_run_unknown))
        if uncertain:
            turns = None
        updated = {
            **record,
            "status": ("error" if uncertain else "no_turn" if turns == 0
                       else "exited" if rc == 0 else "error"),
            "ended_at": ended_at,
            "return_code": rc,
            "termination_reason": termination_reason,
            "stdout_bytes": _size(stdout_path),
            "stderr_bytes": _size(stderr_path),
            "turns": turns,
            # The cage's one note at the top of the run log, as a flag.
            **_hands_cage_flags(stderr_path),
        }
        if turns == 0:
            # Lengths only: what the run said is in its own stderr.log, in the
            # being's Hands folder — never in this log.
            logger.warning(
                "hands run %s for %s took NO turn (return_code=%s, "
                "stdout_bytes=%d, stderr_bytes=%d) — recorded as no_turn",
                run_id, being, rc, updated["stdout_bytes"],
                updated["stderr_bytes"])
        # Best-effort run-completion note into the being's Memory/inbox/ so it
        # learns the run finished and where to look, without interrupting its
        # conversation. Metadata only; a failure here must never break the record
        # finalize below. Recorded on the run record (inbox_note) for one write.
        try:
            note_rel = await asyncio.to_thread(
                _write_hands_inbox_note, being, run_id, updated)
        except Exception as e:
            logger.warning("hands inbox note failed for %s: %s", being, type(e).__name__)
            note_rel = None
        updated["inbox_note"] = note_rel
        try:
            await asyncio.to_thread(_write_hands_record, being, run_id, updated)
        except OSError as e:
            logger.warning("hands record finalize failed for %s: %s", being,
                           error_surface.brief(e))
    finally:
        _hands_monitored_runs.discard((being, run_id))
        # SEC-001: re-scope even on monitor failure. Outcome accounting remains
        # until admitted owners report; it grants no authority and no new turn.
        if token:
            _hands_run_tokens.pop(token, None)
            _hands_drop_accounting(token)


async def _launch_hands(being: str, direction: str = "", label: str = "") -> dict:
    """Shared guard+launch core for a caged Hands run. Runs the guards in the
    canonical order and launches the detached cage subprocess, returning a
    structured result (never raises for a guard/IO failure) so multiple callers
    can reuse it: the operator endpoint (hands_start) and the being-callable
    watcher (Item 2 Step 2). Behavior, guards, cage argv, lease/lock handling,
    monitor, run-record format, and redaction are identical to the prior inline
    endpoint body — only the return shape changed (raise/JSONResponse -> dict).

      success           -> {"ok": True, "run_id", "being", "status": "running"}
      HTTPException-form -> {"ok": False, "error", "status", "detail"}
      JSONResponse-form  -> {"ok": False, "error", "status", "content": {...}}
    """
    being = (being or "").strip()
    if not _safe_being_name(being):
        return {"ok": False, "error": "invalid_name", "status": 400,
                "detail": f"invalid being name: {being!r}"}
    # Direction is OPTIONAL. The task->direction back-compat alias is resolved by
    # the caller; an empty direction means the internal orientation prompt is used
    # — that default text is NEVER stored, echoed, or logged.
    direction = (direction or "").strip()
    if len(direction) > HANDS_TASK_MAX:
        return {"ok": False, "error": "direction_too_long", "status": 400,
                "detail": f"direction exceeds {HANDS_TASK_MAX} chars"}
    prompt = direction or HANDS_DEFAULT_ORIENTATION
    label = (label or "").strip()
    if len(label) > HANDS_LABEL_MAX:
        return {"ok": False, "error": "label_too_long", "status": 400,
                "detail": f"label exceeds {HANDS_LABEL_MAX} chars"}

    cfg, is_probe = await asyncio.to_thread(_hands_resolve_manifest, being)
    if cfg is None:
        return {"ok": False, "error": "unknown", "status": 404,
                "detail": f"unknown being or probe: {being}"}

    # Lifecycle gate — archived / quarantined / otherwise-ineligible refused.
    eligible, lifecycle = _hands_eligibility(cfg, is_probe)
    if not eligible:
        return {"ok": False, "error": "ineligible", "status": 403,
                "detail": f"being {being} is not eligible for Hands "
                          f"(lifecycle_state={lifecycle!r})"}

    # Enablement — default ON; refuse only on explicit manifest disable.
    enabled, _src = hands_enabled(cfg)
    if not enabled:
        return {"ok": False, "error": "disabled", "status": 403,
                "detail": f"Hands is disabled for {being}"}

    # Preflight — clean 400 with the booleans (no secrets) on failure.
    preflight = await asyncio.to_thread(hands_preflight, being)
    if not hands_preflight_ok(preflight):
        return {"ok": False, "error": "preflight_failed", "status": 400,
                "content": {
                    "error": "hands_preflight_failed",
                    "message": "Hands preflight did not pass",
                    "preflight": preflight,
                }}

    # SEC-001: per-being launch serialization. The already-active check ->
    # token register -> record write must be atomic per being so two concurrent
    # same-being launches can't both pass the guard (the loser sees the now-active
    # control file and 409s). This is the per-BEING launch mutex, NOT the
    # per-AGENT turn lock; it is held only across launch (never during the cage
    # run) and never wraps an acquire of the per-agent turn lock — so it cannot
    # deadlock the proxy/converse front door.
    async with _get_launch_lock(being):
        # Already-active guard.
        control = await asyncio.to_thread(read_hands_control, being)
        if hands_active_from_control(control):
            return {"ok": False, "error": "already_active", "status": 409,
                    "content": {
                        "error": "hands_already_active",
                        "message": f"a Hands run is already active for {being}",
                    }}

        # Resolve the agent_id internally ONLY — never logged, returned, or stored.
        agent_id = cfg.get("agent_id")
        if not agent_id:
            return {"ok": False, "error": "no_agent_id", "status": 400,
                    "detail": f"being {being} has no agent_id"}

        # Per-agent lock AVAILABILITY check only. We must NOT hold this lock across
        # the subprocess: the caged Letta Code calls back through Hearth's Letta
        # proxy, and the proxy acquires this same lock for the actual turn — holding
        # it here would deadlock that turn. So: quick check, then proceed (the lock
        # is released the instant this coroutine returns; we never acquire it).
        lock = _get_lock(agent_id)
        if lock.locked() or await asyncio.to_thread(oc.lease_busy, being):
            return {"ok": False, "error": "agent_busy", "status": 409,
                    "content": {
                        "error": "agent_busy",
                        "message": f"{being} is busy mid-turn; try again shortly",
                    }}

        run_id = (datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                  + "-" + uuid.uuid4().hex[:8])
        run_dir = hands_runs_dir(being) / run_id
        try:
            run_dir.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            # OCT-04: stable text + ref, never the OS error's paths.
            return {"ok": False, "error": "run_dir_failed", "status": 500,
                    "detail": error_surface.public_detail(
                        logger, e, stage="hands_run_dir", being=being)}
        stdout_path = run_dir / "stdout.log"
        stderr_path = run_dir / "stderr.log"
        out_fh = None
        try:
            out_fh = _open_hands_run_log(stdout_path)
            err_fh = _open_hands_run_log(stderr_path)
        except OSError as e:
            if out_fh is not None:
                out_fh.close()
            return {"ok": False, "error": "run_logs_failed", "status": 500,
                    "detail": error_surface.public_detail(
                        logger, e, stage="hands_run_logs", being=being)}

        # Fixed argv list (NO shell, NO browser-supplied command). SEC-002: the
        # prompt and the raw agent_id are OFF argv (world-readable process listing).
        # The prompt is fed via the cage's STDIN — headless letta-code with no -p
        # reads the entire raw stdin as the prompt, single-shot to EOF. The agent is
        # handed to the cage as HEARTH_HANDS_AGENT_ID (no --agent flag). N7,
        # 2026-10-09: the cage's LETTA_AGENT_ID alone selects NOTHING in headless
        # letta-code 0.25.11 (the run asked the door to create an agent), so the
        # cage also names the agent in its throwaway home's ~/.letta/settings.json
        # (hands_cage._write_settings) — still off argv. The SEC-001 per-run token
        # rides the cage's --args FD as LETTA_API_KEY. So argv carries only
        # non-secret flags.
        # The prompt text is never logged/echoed/stored (only direction_length).
        argv = [
            sys.executable,
            str(REPO_ROOT / "scripts" / "hands_cage.py"),
            "--being", being,
            "--timeout", str(HANDS_TIMEOUT_DEFAULT),
            "--",
            str(HANDS_LETTA_CODE_BIN),
            "--backend", "api",
            "--new",
            "--memfs-startup", "skip",
            "--permission-mode", "acceptEdits",
            # H3: acceptEdits approves file edits, not general shell commands.
            # Allow only Bash in addition; the unchanged cage contains execution.
            "--allowedTools", "Bash",
            "--output-format", "json",
        ]

        # SEC-001: per-run scope token, bound to THIS run's one agent_id. Handed to
        # the cage via env (HEARTH_HANDS_TOKEN -> the cage's LETTA_API_KEY Bearer),
        # NEVER on argv. Registered BEFORE Popen so the run's own Letta-Code
        # preflight + turn pass agent_allowed. `monitor_owns` flips True only once
        # the monitor task exists and owns cleanup; until then the finally below
        # pops the token, closing the post-Popen leak window (incl. a CancelledError
        # between Popen and create_task).
        # SEC-002: the agent_id rides the SAME off-argv path — handed in as
        # HEARTH_HANDS_AGENT_ID, which the cage emits as LETTA_AGENT_ID on the
        # --args FD and (N7) writes as `lastAgent` into the caged home's Letta
        # Code settings, where the client reads it; no --agent flag on argv.
        token = secrets.token_urlsafe(32)
        _hands_run_tokens[token] = agent_id
        _hands_run_turns[token] = 0     # N7: the door counts this run's turns
        cage_env = _hands_launch_env(token, agent_id)   # P2-S10: allow-list only

        started_at = datetime.now(timezone.utc).isoformat()
        proc = None
        proc_box: dict = {}      # worker-thread capture of the Popen handle
        monitor_owns = False
        try:
            def _spawn():
                # Record the handle INSIDE the worker thread the instant Popen
                # returns, so a CancelledError landing on the await (which would
                # skip the `proc =` assignment below) can't lose a process the
                # thread already created — the except can still reap it via the box.
                # SEC-002: stdin is a PIPE carrying the prompt (off argv). It flows
                # cage -> bwrap -> letta (cage_boot's `exec "$@"` preserves stdin);
                # headless letta-code reads the whole stdin as the prompt at EOF.
                p = subprocess.Popen(
                    argv,
                    stdout=out_fh, stderr=err_fh, stdin=subprocess.PIPE,
                    cwd=str(REPO_ROOT),  # cage sets Chamber as the in-cage cwd
                    start_new_session=True,
                    env=cage_env,        # SEC-001 token + SEC-002 agent (not on argv)
                )
                proc_box["p"] = p
                # Feed the prompt and close (EOF). Small (<= HANDS_TASK_MAX) so the
                # write fits the pipe buffer and never blocks; the prompt text is
                # never logged/echoed (only direction_length is recorded).
                try:
                    if p.stdin is not None:
                        p.stdin.write(prompt.encode("utf-8"))
                        p.stdin.close()
                except (OSError, ValueError):
                    pass   # cage died instantly -> monitor records the failure
                return p
            try:
                proc = await asyncio.to_thread(_spawn)
            except OSError as e:
                out_fh.close()
                err_fh.close()
                return {"ok": False, "error": "launch_failed", "status": 500,
                        "detail": error_surface.public_detail(
                            logger, e, stage="hands_launch", being=being)}
            # The child holds its own fds; the parent copies are no longer needed.
            out_fh.close()
            err_fh.close()

            # GPT-NEW-002: capture the process-instance identity NOW (pid +
            # /proc start-time). The pair uniquely identifies THIS process — if
            # the PID is later reused, the new process has a different starttime,
            # so hands_stop can refuse to signal an unrelated process group.
            # R2-011: the capture retries briefly, and a LIVE child whose
            # identity cannot be proven is terminated and the launch FAILED —
            # never published as a running record that can only ever read as
            # stale (Stop would refuse to signal it and a second launch could
            # start beside the live cage).
            proc_starttime, child_alive = await asyncio.to_thread(
                hands_capture_launch_identity, proc.pid,
                lambda: proc.poll() is None)
            if proc_starttime is None and child_alive:
                logger.error("hands launch for %s: could not capture the cage's "
                             "/proc identity while it is alive — terminating the "
                             "run rather than publish an unverifiable record",
                             being)
                try:
                    os.killpg(proc.pid, signal.SIGTERM)  # start_new_session pgid == pid
                except OSError:
                    pass
                try:
                    await asyncio.to_thread(proc.wait, 10)
                except Exception:
                    try:
                        proc.kill()
                        await asyncio.to_thread(proc.wait, 10)
                    except Exception:
                        pass
                return {"ok": False, "error": "launch_failed", "status": 500,
                        "detail": "could not verify the launched Hands run's "
                                  "process identity; the run was terminated "
                                  "rather than left unverifiable"}
            record = {
                "run_id": run_id,
                "being": being,
                "label": label,
                "status": "running",
                "started_at": started_at,
                "ended_at": None,
                "pid": proc.pid,
                "proc_starttime": proc_starttime,
                "return_code": None,
                "stdout_bytes": 0,
                "stderr_bytes": 0,
                # Only the LENGTH of any Steward direction (0 when the internal
                # orientation default was used). The prompt text itself never lands here.
                "direction_length": len(direction),
            }
            if proc_starttime is not None:
                try:
                    await asyncio.to_thread(_write_hands_record, being, run_id, record)
                except OSError as e:
                    logger.warning("hands record write failed for %s: %s", being,
                                   error_surface.brief(e))
            else:
                # Child already exited with no capturable identity: skip the
                # running record (it could never verify); the monitor writes
                # the honest terminal record on reap.
                logger.warning("hands launch for %s: cage exited before its "
                               "identity could be captured; skipping the "
                               "running record (the monitor finalizes)", being)

            t = asyncio.create_task(
                _hands_monitor(being, run_id, proc, stdout_path, stderr_path,
                               record, token))
            _hands_monitored_runs.add((being, run_id))
            _hands_monitor_tasks.add(t)
            t.add_done_callback(_hands_monitor_tasks.discard)
            monitor_owns = True   # the monitor's finally now owns token cleanup
            return {"ok": True, "run_id": run_id, "being": being, "status": "running"}
        except BaseException:
            # Anything between register and monitor-ownership (incl. a
            # CancelledError during the Popen await): don't orphan the cage. `proc`
            # may be None if the await was cancelled before its assignment, so reap
            # via the worker-thread box too. (Residual sub-ms window where the
            # thread created the process but hasn't filled the box yet is bounded
            # by the cage's --die-with-parent + --timeout, and neutralized because
            # the finally below pops the token so the orphan can coordinate nothing.)
            p = proc if proc is not None else proc_box.get("p")
            if p is not None and p.poll() is None:
                try:
                    p.kill()
                except Exception:
                    pass
            raise
        finally:
            if not monitor_owns:
                # No live monitor will clean up — unscope here (idempotent).
                _hands_run_tokens.pop(token, None)
                _hands_drop_accounting(token)


@app.post("/api/hands/start")
async def hands_start(req: HandsStartRequest) -> Any:
    """Operator launch endpoint — a thin wrapper over the shared _launch_hands
    core. The guard order, status codes, and response bodies are byte-for-byte
    unchanged; the back-compat task->direction alias is resolved here. The same
    core backs the being-callable watcher (Item 2 Step 2).

    P2-O5: ahead of the core, the operator's fast 409 turn_unresolved (the
    converse door's words) when the being has a turn left unresolved by a
    crash — its caged run's first proxy turn would meet the lease seam's
    refusal anyway. Route-level only: the watcher's launches keep the core's
    guards (and the seam) unchanged."""
    name = (req.being or "").strip()
    if _safe_being_name(name) and await asyncio.to_thread(_turn_unresolved_now, name):
        return _turn_unresolved_409(name)
    result = await _launch_hands(
        being=req.being,
        direction=(req.direction or req.task or ""),
        label=(req.label or ""),
    )
    if result.get("ok"):
        # Reconstruct the historical success body (and key order) exactly.
        return {"run_id": result["run_id"], "being": result["being"],
                "status": "running", "ok": True}
    # JSONResponse-bodied rejections (preflight_failed / already_active /
    # agent_busy) carry their structured content verbatim.
    if "content" in result:
        return JSONResponse(status_code=result["status"], content=result["content"])
    # Every other rejection was a FastAPI HTTPException (envelope {"detail": ...}).
    raise HTTPException(status_code=result["status"], detail=result["detail"])


async def _hands_watch_being(being: str, queue_dir: Path) -> None:
    """One being's Hands queue, one tick: TTL-sweep stale files, then claim and
    launch at most the OLDEST pending request. Metadata-only logging (being /
    run_id / error code / filename) — the direction text is read from the
    request, handed to _launch_hands (which records only direction_length), and
    the request file is consumed, so it never persists in the queue or a log."""
    now = time.time()
    expired_files: set[Path] = set()
    try:
        lease_busy = await asyncio.to_thread(oc.lease_busy, being)
    except Exception:
        # An unproven lease is no reason to expire or launch a waiting request.
        lease_busy = True

    async def notify(path: Path, status: str, data: dict | None = None) -> bool | None:
        if data is None:
            try:
                data = _hands_read_request(path)
            except (OSError, ValueError):
                data = {}
        if not isinstance(data, dict):
            data = {}
        record = {"status": status, "label": data.get("label"),
                  "started_at": data.get("requested_at"),
                  "ended_at": datetime.now(timezone.utc).isoformat()}
        request_id = path.name.split(".", 1)[0]
        if not _HANDS_REQUEST_ID_RE.fullmatch(request_id):
            # Not a name the request_hands tool generated: the being asked for
            # nothing by this file, and its name must not reach the inbox. No
            # note; the caller removes the file regardless (see `settle`).
            return None
        try:
            return bool(await asyncio.to_thread(
                _write_hands_inbox_note, being, request_id, record))
        except Exception:
            return False

    def noteless(path: Path) -> bool:
        """A file whose name is not a tool-generated request id gets no note
        (notify returns None); it is removed anyway, never retried forever."""
        return not _HANDS_REQUEST_ID_RE.fullmatch(path.name.split(".", 1)[0])

    async def finish_expired(path: Path) -> None:
        """Deliver the final note for a request already recorded as expired,
        then remove the record. If either step fails the record stays and
        only this step is tried again on a later tick."""
        if await notify(path, "request_expired") is False:
            return
        try:
            path.unlink()
            logger.warning("hands watcher: expired stale request %s for %s",
                           _hands_queue_label(path.name), being)
        except OSError:
            pass

    # 0. A request already recorded as expired is final: it is never launched
    #    and never has its waiting clock reset. Only its note and removal retry.
    for p in sorted(queue_dir.glob("*" + _HANDS_EXPIRED_SUFFIX)):
        await finish_expired(p)

    # 1. TTL sweep — orphaned requests and crashed (lingering) claims. A launch
    #    is near-instant, so a processing file older than the (short) processing
    #    TTL is a crash, not work in flight.
    for paths, ttl, kind in (
        (queue_dir.glob("*.request.json"), HANDS_REQUEST_TTL, "request"),
        (queue_dir.glob("*.processing.json"), HANDS_PROCESSING_TTL, "claim"),
    ):
        for p in sorted(paths):
            if kind == "request" and lease_busy:
                # Reset the waiting clock while a day/turn holds the lease. The
                # original requested_at stays intact for the completion note.
                try:
                    os.utime(p, (now, now))
                except OSError:
                    pass
                continue
            try:
                age = now - p.stat().st_mtime
            except OSError:
                continue
            if age <= ttl:
                continue
            # An expired file must not launch this tick, whatever happens next.
            expired_files.add(p)
            if kind == "request":
                # Record the end first, under a name the launch scan and the
                # busy-clock refresh never match. Only then tell the being. If
                # the record cannot be made, say nothing final: the request is
                # simply still waiting.
                done = p.with_name(p.name[:-len(".request.json")] + _HANDS_EXPIRED_SUFFIX)
                try:
                    p.rename(done)
                except OSError:
                    continue
                await finish_expired(done)
                continue
            # A crashed claim: tell the being, then remove it. Retain the file
            # if its note cannot be delivered. A claim is never launchable.
            if (not await notify(p, "expired") and not noteless(p)):
                continue
            try:
                p.unlink()
                logger.warning("hands watcher: expired stale %s %s for %s",
                               kind, _hands_queue_label(p.name), being)
            except OSError:
                pass

    # 2. Oldest pending request only (at most one launch per being per tick).
    pending = sorted(p for p in queue_dir.glob("*.request.json") if p not in expired_files)
    if not pending:
        return
    req_path = pending[0]

    # 3. Lease pre-check — a being mid-turn / in an autonomous day holds its turn
    #    lease; don't launch into it. Leave the request in place to retry next
    #    tick. _launch_hands's own agent_busy guard is authoritative; this only
    #    avoids most wasted launches. An unproven lease also waits.
    if lease_busy:
        return

    # 4. Claim atomically: <id>.request.json -> <id>.processing.json. If the
    #    rename raises, the file is already gone (swept / raced) — skip.
    proc_path = req_path.with_name(
        req_path.name.replace(".request.json", ".processing.json"))
    try:
        req_path.rename(proc_path)
    except OSError:
        return

    # 5. Read the claimed request. Corrupt/unreadable -> drop + log; can't launch.
    try:
        data = _hands_read_request(proc_path)
        if any(not isinstance(data.get(k, ""), str) for k in ("direction", "label")):
            raise ValueError("request fields are not text")
    except (OSError, ValueError) as e:
        delivered = (await notify(proc_path, "request_invalid", {})
                     or noteless(proc_path))
        try:
            if delivered:
                proc_path.unlink()
            else:
                proc_path.rename(req_path)
        except OSError:
            pass
        ref = error_surface.new_ref()
        logger.warning("hands watcher: dropped corrupt request %s for %s (%s) "
                       "[ref=%s]", _hands_queue_label(proc_path.name), being,
                       type(e).__name__, ref)
        error_surface.log_raw(logger, ref, proc_path.name)   # opt-in only
        return
    direction = data.get("direction") or ""
    label = data.get("label") or ""

    # 6. Launch via the shared core (Step 1). Near-instant: it spawns the
    #    detached cage subprocess + the _hands_monitor task and returns.
    try:
        result = await _launch_hands(being, direction, label)
    except Exception:
        result = {"ok": False, "error": "request_io_error"}
    if result.get("ok"):
        # Consumed: the durable trail is the run record under Hands/runs/ (and,
        # after Step 4, the inbox note). Drop the claim.
        try:
            proc_path.unlink()
        except OSError:
            pass
        logger.info("hands watcher: launched run %s for %s",
                    result.get("run_id"), being)
        return
    if result.get("error") in ("agent_busy", "already_active"):
        # Transient — a turn started between the pre-check and the launch, or a
        # run is already active. Restore the request so it retries next tick.
        try:
            proc_path.rename(req_path)
        except OSError:
            pass
        return
    # Every permanent rejection has its own plain status, never an exception,
    # direction, or command output. No silent drop when delivery fails.
    status = {
        "disabled": "request_disabled", "ineligible": "request_ineligible",
        "unknown": "request_unknown", "no_agent_id": "request_no_agent_id",
        "preflight_failed": "request_preflight_failed",
        "run_dir_failed": "request_io_error", "run_logs_failed": "request_io_error",
        "request_io_error": "request_io_error", "launch_failed": "request_launch_failed",
        "direction_too_long": "request_too_long", "label_too_long": "request_too_long",
        "invalid_name": "request_invalid",
    }.get(result.get("error"), "request_rejected")
    delivered = await notify(proc_path, status, data) or noteless(proc_path)
    try:
        if delivered:
            proc_path.unlink()
        else:
            proc_path.rename(req_path)
    except OSError:
        pass
    logger.warning("hands watcher: dropped request %s for %s — error=%s",
                   _hands_queue_label(proc_path.name), being,
                   result.get("error"))


async def hands_request_watcher(beings_root: Path) -> None:
    """Background task (always-on, like comfyui_watcher): watch each being's
    Hands/.queue/ for request files written by the request_hands tool and launch
    the run via _launch_hands. A no-op when no requests are queued.

    The whole tick is exception-guarded so the watcher never dies — a dead
    watcher means no being-callable Hands — and each being is independently
    guarded so one bad dir can't abort the rest of the tick."""
    global _hands_watcher_last_tick, _hands_watcher_started
    logger.info("hands watcher: started (tick=%.1fs)", HANDS_WATCHER_TICK)
    _hands_watcher_started = True
    _hands_watcher_last_tick = time.monotonic()
    while True:
        await asyncio.sleep(HANDS_WATCHER_TICK)
        _hands_watcher_last_tick = time.monotonic()   # heartbeat (INN-01)
        try:
            if not beings_root.is_dir():
                continue
            root_real = beings_root.resolve()
            for being_dir in sorted(beings_root.iterdir()):
                try:
                    if not being_dir.is_dir():
                        continue
                    # SEC-003: skip a being dir that is a symlink, or whose real
                    # path escapes beings_root — never read/launch through it.
                    if being_dir.is_symlink():
                        continue
                    try:
                        being_dir.resolve().relative_to(root_real)
                    except ValueError:
                        continue
                    try:
                        being_config._safe_being_name(being_dir.name)
                    except Exception:
                        continue    # not a home (shared folders, archives): no log line
                    if time.monotonic() - _hands_note_scan_at.get(being_dir.name, 0.0) >= HANDS_NOTE_RETRY_SECONDS:
                        _hands_note_scan_at[being_dir.name] = time.monotonic()
                        await _hands_recover_being(beings_root, being_dir.name)
                    queue_dir = being_dir / "Hands" / ".queue"
                    if not queue_dir.is_dir():
                        continue
                    await _hands_watch_being(being_dir.name, queue_dir)
                except Exception as e:
                    # OCT-04: type + bounded stack, never the exception text
                    # (a queued request is the being's own words).
                    error_surface.log_error(logger, error_surface.new_ref(), e,
                                            stage="hands_watcher",
                                            being=being_dir.name)
        except Exception as e:
            error_surface.log_error(logger, error_surface.new_ref(), e,
                                    stage="hands_watcher")


@app.get("/api/hands/status/{being}")
async def hands_status(being: str) -> dict:
    """Hands run status + Steward-facing state for one being. Metadata only:
    no raw ids, no command argv, no task text, no stdout/stderr content. Robust
    across server restart — a 'running' record with a dead pid is reported as
    inactive/stale (read-only; repair is deferred, mirroring session_status)."""
    if not _safe_being_name(being):
        raise HTTPException(status_code=400, detail=f"invalid being name: {being!r}")

    def _work() -> dict:
        cfg, is_probe = _hands_resolve_manifest(being)
        if cfg is None:
            enabled, eligible, lifecycle = False, False, None
        else:
            enabled, _ = hands_enabled(cfg)
            eligible, lifecycle = _hands_eligibility(cfg, is_probe)

        preflight = hands_preflight(being)
        pf_ok = hands_preflight_ok(preflight)
        control = read_hands_control(being)
        active = hands_active_from_control(control)
        stale = hands_is_stale(control)
        state = hands_steward_state(
            enabled=enabled, eligible=eligible, preflight_ok=pf_ok, active=active)

        current_run = None
        if active:
            current_run = {
                "run_id": control.get("run_id"),
                "label": control.get("label"),
                "status": control.get("status"),
                "started_at": control.get("started_at"),
                "ended_at": control.get("ended_at"),
                "return_code": control.get("return_code"),
                "stdout_bytes": control.get("stdout_bytes", 0),
                "stderr_bytes": control.get("stderr_bytes", 0),
            }
        last_run = None
        if control:
            from hands_cage import budget_surface
            reason, note = budget_surface(control.get("termination_reason"))
            last_run = {
                "run_id": control.get("run_id"),
                "label": control.get("label"),
                "status": "stale" if stale else control.get("status"),
                "started_at": control.get("started_at"),
                "ended_at": control.get("ended_at"),
                "return_code": control.get("return_code"),
                "stdout_bytes": control.get("stdout_bytes", 0),
                "stderr_bytes": control.get("stderr_bytes", 0),
                # N7: the turns Letta accepted for the run (null = unknown).
                # A status of `no_turn` is a run that took none.
                "turns": control.get("turns"),
                # A known budget code and its fixed sentence only. Never
                # stderr, never a record's own words.
                "termination_reason": reason,
                "termination_note": note,
            }

        if stale:
            message = ("Previous Hands run did not record completion; "
                       "reporting inactive.")
        elif state == HANDS_STATE_ACTIVE:
            message = "A Hands run is active."
        elif state == HANDS_STATE_READY:
            message = "Hands is available; manage it in the Well-Being Center."
        else:
            message = "Hands is unavailable."

        return {
            "being": being,
            "hands_state": state,
            "active": active,
            "current_run": current_run,
            "last_run": last_run,
            "message": message,
        }

    return await asyncio.to_thread(_work)


@app.post("/api/hands/stop/{being}")
async def hands_stop(being: str) -> Any:
    """Stop an active Hands run for one being (the Steward-facing Stop control).

    GPT-NEW-002: NEVER signal a process we cannot prove is THIS run. Before any
    os.killpg we verify the recorded process identity — pid + /proc start-time +
    the hands_cage cmdline for this being (mirroring the Sessions runner's
    _read_proc_cmdline / _runner_running_for check). A missing run_id, a stale
    record, or a reused PID is finalized honestly WITHOUT signaling, so Stop can
    never terminate an unrelated process group. Metadata only: no raw ids, no
    argv, no prompt text, no log content. Hands stays default-available
    afterward (this stops a run, it does not disable the capability)."""
    if not _safe_being_name(being):
        raise HTTPException(status_code=400, detail=f"invalid being name: {being!r}")

    control = await asyncio.to_thread(read_hands_control, being)
    # Nothing that even CLAIMS an active run -> nothing to stop.
    if not hands_control_claims_active(control):
        return JSONResponse(
            status_code=409,
            content={"error": "hands_not_active",
                     "message": f"no active Hands run for {being}"})

    run_id = control.get("run_id")
    pid = control.get("pid")

    async def _finalize_without_signal(reason: str) -> dict:
        """Write an honest terminal 'stale' record (best-effort) and return
        WITHOUT signaling anything. Used whenever we can't prove the process."""
        logger.warning("hands stop: %s for %s — refusing to signal, marking "
                       "stale", reason, being)
        if run_id:
            updated = {**control, "status": "stale",
                       "ended_at": datetime.now(timezone.utc).isoformat()}
            try:
                await asyncio.to_thread(_write_hands_record, being, run_id, updated)
            except OSError as e:
                logger.warning("hands stop record write failed for %s: %s", being,
                               error_surface.brief(e))
        return {"being": being, "run_id": run_id, "status": "stale", "ok": True}

    # A record with no run_id can't be trusted (or safely finalized to a run
    # dir); never signal on it.
    if not run_id:
        return await _finalize_without_signal("control record has no run_id")

    # Prove the recorded process is genuinely THIS run before signaling. On any
    # mismatch (gone / reused pid / different cmdline / unverifiable) we do NOT
    # touch the process group.
    if not _hands_proc_is_ours(pid, control.get("proc_starttime"), being):
        return await _finalize_without_signal(
            "recorded process is not verifiable as this run")

    # Identity proven. The run was launched with start_new_session=True, so pid
    # MUST lead its own process group — prove that too, immediately before the
    # signal (R2-011: a reused PID sitting inside another group can never be
    # group-signaled through this gate), then signal the group directly.
    if not pid_leads_own_group(pid):
        return await _finalize_without_signal(
            "recorded pid no longer leads its own process group")
    try:
        os.killpg(pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, TypeError, OSError):
        # Raced to exit between the identity check and the signal — fall through
        # to record the stop; the monitor (if alive) will also finalize. Never
        # 500 on a dead pid.
        pass

    # Best-effort terminal record. The live _hands_monitor (if still running)
    # will overwrite with the real return code on process exit; this guarantees
    # a terminal status even if the monitor was lost to a restart.
    updated = {
        **control,
        "status": "stopped",
        "ended_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        await asyncio.to_thread(_write_hands_record, being, run_id, updated)
    except OSError as e:
        logger.warning("hands stop record write failed for %s: %s", being,
                       error_surface.brief(e))

    return {"being": being, "run_id": run_id, "status": "stopped", "ok": True}


@app.get("/api/session-logs/{being}")
async def session_logs_list(being: str) -> list[dict]:
    if not _safe_being_name(being):
        raise HTTPException(status_code=400, detail=f"invalid being name: {being!r}")
    # SEC-003: resolved-root containment (reject a symlinked/escaping home/room).
    try:
        memory_dir = being_config.resolve_within(being, "Memory")
    except ValueError:
        raise HTTPException(status_code=400, detail=f"invalid being name: {being!r}")
    if not memory_dir.is_dir():
        return []
    out: list[dict] = []
    try:
        for entry in memory_dir.iterdir():
            if not entry.is_file() or not _SESSION_LOG_RE.match(entry.name):
                continue
            st = entry.stat()
            out.append({
                "filename": entry.name,
                "modified_at": datetime.fromtimestamp(
                    st.st_mtime, tz=timezone.utc,
                ).isoformat(),
                "size_bytes": st.st_size,
            })
    except OSError as e:
        # OCT-04: stable text + ref; the OS error (with its paths) stays out.
        raise HTTPException(status_code=500, detail=error_surface.public_detail(
            logger, e, stage="session_logs", being=being))
    out.sort(key=lambda r: r["modified_at"], reverse=True)
    return out


@app.get("/api/session-logs/{being}/{filename}")
async def session_log_get(
    being: str,
    filename: str,
    tail_bytes: int = Query(default=_SESSION_LOG_TAIL_DEFAULT, ge=0),
):
    if not _safe_being_name(being):
        raise HTTPException(status_code=400, detail=f"invalid being name: {being!r}")
    if ".." in filename or "/" in filename:
        raise HTTPException(status_code=400, detail="invalid filename")
    if not _SESSION_LOG_RE.match(filename):
        raise HTTPException(status_code=400, detail="filename must match session_log_*.md")
    # SEC-003: resolved-root containment (the filename guards above stay; this also
    # rejects a symlinked/escaping home/room).
    try:
        path = being_config.resolve_within(being, "Memory", filename)
    except ValueError:
        raise HTTPException(status_code=400, detail="invalid filename")
    if not path.is_file():
        raise HTTPException(status_code=404, detail="not found")
    # UI-24: serve at most `tail_bytes` from the END of the file (default 256 KB,
    # ceiling 4 MB) so a multi-MB runner log can't wedge the viewer. The client
    # renders a "showing last N of M bytes" note from the X-Log-* headers.
    cap = min(int(tail_bytes) or _SESSION_LOG_TAIL_DEFAULT, _SESSION_LOG_TAIL_MAX)

    def _read_tail() -> tuple[bytes, int, bool]:
        total = path.stat().st_size
        with open(path, "rb") as f:
            if total > cap:
                f.seek(total - cap)
            raw = f.read()
        truncated = total > cap
        if truncated:
            # Drop the partial first line so the view starts on a clean boundary.
            nl = raw.find(b"\n")
            if 0 <= nl < len(raw) - 1:
                raw = raw[nl + 1:]
        return raw, total, truncated

    try:
        raw, total, truncated = await asyncio.to_thread(_read_tail)
    except OSError as e:
        raise HTTPException(status_code=500, detail=error_surface.public_detail(
            logger, e, stage="session_log", being=being))
    text = raw.decode("utf-8", errors="replace")
    return Response(
        content=text,
        media_type="text/markdown; charset=utf-8",
        headers={
            "X-Log-Total-Bytes": str(total),
            "X-Log-Shown-Bytes": str(len(raw)),
            "X-Log-Truncated": "1" if truncated else "0",
        },
    )


# --- Being images (IMG-07) -----------------------------------------------
# The Hearth could make images and never show them: a being generated a PNG,
# said its filename, and the Steward left for a file manager. This is the
# read-only half that ends that — one route serving image bytes out of a
# being's own Images/ folder so the Lounge can render what was made.
#
# Deliberately narrow: GET only, name-keyed (PRIV-001 — a being NAME, never a
# raw agent_id), SEC-003 resolved containment, an extension allow-list, and
# no directory listing. It reads; it can never write, move, or delete.
_IMAGE_FILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\.(?:png|jpg|jpeg|webp)$",
                            re.IGNORECASE)
# Serving a private image inline is exactly the case where a browser MUST NOT
# be allowed to sniff the bytes into something executable: the being's folder
# is Steward-writable, so a mislabeled file should render as a broken image,
# never as script in the Lounge's origin.
_IMAGE_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; sandbox",
    "Cache-Control": "private, max-age=60",
}
# A shared picture is capped at 12 MiB on the way in; a being's own ComfyUI
# render is a few MB. The ceiling here is deliberately roomier than both so a
# large hand-placed photograph still shows, and exists only to bound the one
# read below — nothing in this house streams a being's folder.
_IMAGE_SERVE_MAX_BYTES = 32 * 1024 * 1024


def _read_image_leaf(dir_fd: int, filename: str) -> tuple[str, bytes] | None:
    """Read ONE leaf out of an already-open directory and return
    (media_type, bytes), or None when it is not a servable image.

    The containment that matters happens HERE, not in a resolved pathname:

      * the leaf is opened RELATIVE to the caller's descriptor, so no path
        component can be swapped between the check and the open (the robot
        tools' dir_fd discipline);
      * O_NOFOLLOW refuses a symlinked leaf. resolve_within() alone cannot:
        it RESOLVES, so `Images/x.png` pointing at a private file elsewhere
        in the same home clears containment and an is_symlink() test then
        looks at the already-followed target;
      * O_NONBLOCK, so a FIFO wearing an image name fails the check below
        instead of parking this thread waiting for a writer;
      * fstat on the OPEN descriptor proves a regular file;
      * the magic bytes decide the content type, so a non-image wearing an
        image extension is refused rather than served, and the bytes handed
        back are the ones that were sniffed — no re-open by path afterwards.
    """
    try:
        fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                     dir_fd=dir_fd)
    except OSError:
        return None
    try:
        # fdopen TAKES the descriptor: once it succeeds, closing is the
        # with-block's job and ours alone before it.
        leaf = os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise
    try:
        with leaf:
            st = os.fstat(leaf.fileno())
            if not stat.S_ISREG(st.st_mode):
                return None
            if st.st_size > _IMAGE_SERVE_MAX_BYTES:
                return None
            raw = leaf.read(_IMAGE_SERVE_MAX_BYTES + 1)
    except OSError:
        return None
    if len(raw) > _IMAGE_SERVE_MAX_BYTES:
        return None
    sniffed = _sniff_image(raw)          # the upload route's sniffer, below
    if not sniffed:
        return None
    return sniffed[0], raw


def _read_image_from_room(images_entry: Path,
                          filename: str) -> tuple[str, bytes] | None:
    """Look in the being's LITERAL Images/, then in the literal Archive
    inside it — and nowhere else.

    `images_entry` is the unresolved `<home>/Images`, and it is opened
    O_NOFOLLOW. That one flag is the room boundary: an `Images -> Chamber`
    link inside the home passes resolve_within (its target IS inside the
    home), and the room it aliases is not this one. Opening the literal entry
    no-follow refuses the alias, and refuses a directory swapped in after a
    legitimate resolve as well.

    Archive is then opened RELATIVE to that same descriptor, also no-follow,
    so the fallback is the Archive inside this Images directory rather than
    whatever a second pathname lookup would find. A filed-away picture must
    keep its old previews alive — a chat from March names a file a later
    tidy-up moved — but that is one fixed extra directory: no listing, no
    walk, no other subfolder.
    """
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        dir_fd = os.open(str(images_entry), flags)
    except OSError:
        return None
    try:
        found = _read_image_leaf(dir_fd, filename)
        if found is not None:
            return found
        try:
            arc_fd = os.open("Archive", flags, dir_fd=dir_fd)
        except OSError:
            return None
        try:
            return _read_image_leaf(arc_fd, filename)
        finally:
            os.close(arc_fd)
    finally:
        os.close(dir_fd)


@app.get("/api/beings/{being}/images/{filename}")
async def being_image_get(being: str, filename: str):
    """Serve ONE image from a being's Images folder, read-only.

    Guards, in order — each one rejects before any filesystem touch that the
    next relies on:
      1. the being name is well-formed (_safe_being_name)
      2. no traversal or separators in the filename
      3. the filename matches the allow-list regex (extension included)
      4. SEC-003 resolved containment via resolve_within, which rejects a
         home or an Images/ that points outside the vault at all
      5. the being's LITERAL Images entry is opened no-follow — so an
         `Images -> Chamber` alias inside the home is refused, which step 4
         cannot see — and the leaf is read through that descriptor, its magic
         bytes having to say PNG/JPEG/WEBP (_read_image_from_room)

    Everything the last step refuses answers 404, exactly as an absent file
    does, so the route never becomes an existence oracle for the things it
    will not serve. The served content type comes from the BYTES, not from
    the extension: a real photograph someone named .jpg by hand still shows.

    The literal Archive inside that same directory is the one fallback, so
    filing an old picture away does not blank the chat that named it.
    """
    if not _safe_being_name(being):
        raise HTTPException(status_code=400, detail=f"invalid being name: {being!r}")
    if ".." in filename or "/" in filename or "\\" in filename:
        raise HTTPException(status_code=400, detail="invalid filename")
    if not _IMAGE_FILE_RE.match(filename):
        raise HTTPException(status_code=400, detail="invalid filename")
    try:
        # resolve_within first, for the honest 400 when a home or an Images
        # points clean out of the vault; the no-follow open below is what
        # decides the room.
        being_config.resolve_within(being, "Images")
        images_entry = being_config.being_home(being) / "Images"
    except ValueError:
        raise HTTPException(status_code=400, detail="invalid filename")
    found = await asyncio.to_thread(
        _read_image_from_room, images_entry, filename)
    if found is None:
        raise HTTPException(status_code=404, detail="not found")
    media, raw = found
    return Response(content=raw, media_type=media, headers=_IMAGE_HEADERS)


# --- Sharing an image WITH a being (IMG-08) ------------------------------
# The other direction. IMG-07 lets the Steward SEE what a being made; this
# lets the Steward HAND a being a picture. NOTE — the second half of this
# route's original rationale was SUPERSEDED the same day by IMG-09: the
# picture does NOT enter the turn and the being's own model does NOT look at
# it. The file is placed here, a role:"system" note NAMES it, and the being
# reaches it with whichever describing tool it carries (I-8 — the note does
# not name one) — a side channel that returns TEXT and therefore works on ANY
# model, text-only fine-tunes included. Do not "restore" an image content
# part into the message; read HEARTH_STATE §14
# (IMG-09) first — an image left in history breaks every later turn on a
# model that cannot see.
#
# Grant's ruling: a shared image lives in the being's OWN Images/ folder,
# alongside its own work. So it is durable — image_list finds it, the being can
# look at it again deliberately weeks later, and the IMG-07 viewer renders it.
_IMAGE_UPLOAD_MAX_BYTES = 12 * 1024 * 1024   # generous for a photo; not a film
# Magic-number sniffing, because the extension is Steward-supplied and this is
# the one place bytes enter a being's home from outside.
_IMAGE_MAGIC = (
    (b"\x89PNG\r\n\x1a\n", "image/png", ".png"),
    (b"\xff\xd8\xff", "image/jpeg", ".jpg"),
)


def _sniff_image(raw: bytes) -> tuple[str, str] | None:
    """Return (media_type, canonical_ext) from the BYTES, or None.

    Never trusts the supplied filename's extension: a .png that is really a
    script must not be stored as .png and later served with an image
    content-type. WEBP needs its own check (RIFF....WEBP)."""
    for magic, media, ext in _IMAGE_MAGIC:
        if raw.startswith(magic):
            return media, ext
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp", ".webp"
    return None


@app.post("/api/beings/{being}/images")
async def being_image_upload(being: str, file: UploadFile = File(...)):
    """Place ONE image into a being's Images folder and return its filename.

    The Lounge calls this before sending the message that NAMES the image, so
    the picture is durable BEFORE the being is ever told about it — if the turn
    fails, the image is still in its folder rather than lost. (The message
    names the file; it never carries the bytes — IMG-09.)

    Guards mirror the serving route (SEC-003 containment, allow-listed
    extension, no traversal) and add two the read path does not need: a size
    ceiling, and magic-number sniffing so the stored extension describes the
    actual bytes rather than whatever the browser claimed.
    """
    if not _safe_being_name(being):
        raise HTTPException(status_code=400, detail=f"invalid being name: {being!r}")
    raw = await file.read(_IMAGE_UPLOAD_MAX_BYTES + 1)
    if not raw:
        raise HTTPException(status_code=400, detail="empty file")
    if len(raw) > _IMAGE_UPLOAD_MAX_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"image too large (max {_IMAGE_UPLOAD_MAX_BYTES // (1024*1024)} MB)")
    sniffed = _sniff_image(raw)
    if not sniffed:
        raise HTTPException(
            status_code=415,
            detail="not a PNG, JPEG, or WEBP image (checked by content, not name)")
    media_type, ext = sniffed

    # Name it from the Steward-supplied stem, but rebuild the name rather than
    # accepting it: timestamp prefix (so it sorts with the being's own work),
    # sanitized slug, sniffed extension.
    supplied = Path(file.filename or "shared").stem
    slug = re.sub(r"[^a-z0-9-]", "", re.sub(r"\s+", "-", supplied.strip().lower()))
    slug = re.sub(r"-+", "-", slug).strip("-")[:40] or "shared"
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H%M%SZ")
    stem = f"{stamp}_from-grant_{slug}"

    try:
        images_dir = being_config.resolve_within(being, "Images")
    except ValueError:
        raise HTTPException(status_code=400, detail="invalid being")
    if not images_dir.parent.is_dir():
        raise HTTPException(status_code=404, detail="no such being")

    def _write() -> str:
        """Store the bytes and return the name they actually landed under.

        Prepare, then publish. The COMPLETE picture is written under a hidden
        dot-name first, and only a finished file is ever given an image name.
        The earlier version claimed its name first with an exclusive create,
        which left a real, listable, zero-byte .png sitting in the folder
        while the bytes were still being written: a filing tool could archive
        that emptiness, and a mkstemp failure stranded it forever.

        Publishing uses os.link, which REFUSES rather than replaces. The stamp
        is only second-granular, so two pictures shared in the same second ask
        for the same name; the loser takes a fresh secrets.token_hex(2) suffix
        (the watcher's idiom) instead of destroying the winner. Nothing here
        can land on a file it did not create.
        """
        images_dir.mkdir(parents=True, exist_ok=True)
        try:
            images_dir.chmod(0o775)
        except OSError:
            pass
        fd, tmp = tempfile.mkstemp(dir=str(images_dir), prefix=".upload_tmp_",
                                   suffix=".part")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(raw)
                f.flush()
                os.fsync(f.fileno())
            try:
                os.chmod(tmp, 0o664)
            except OSError:
                pass
            for attempt in range(8):
                name = (f"{stem}{ext}" if attempt == 0
                        else f"{stem}-{secrets.token_hex(2)}{ext}")
                try:
                    # link() never follows or replaces the destination: an
                    # existing file — or even a dangling link left at that
                    # name — is EEXIST, and we take another name.
                    os.link(tmp, str(images_dir / name))
                except FileExistsError:
                    continue
                return name
            raise OSError("could not find a free filename for the image")
        finally:
            # One cleanup covering every failure after the temp exists — and
            # the ordinary success too, where the picture now lives under its
            # published name and this hidden one is just the second link.
            try:
                os.unlink(tmp)
            except OSError:
                pass

    try:
        filename = await asyncio.to_thread(_write)
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"could not save: {type(e).__name__}")
    return {"filename": filename, "media_type": media_type, "bytes": len(raw)}


# --- Chat-history export (P3.7-B) ----------------------------------------

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MONTH_RE = re.compile(r"^\d{4}-\d{2}$")

# The per-being in-flight guard. Since P2-S7 fix round 1 the export's own
# worker thread claims and releases it (see _export_job), so the set is shared
# between threads and every read-modify-write holds _exports_lock.
_exports_in_flight: set[str] = set()
_exports_lock = threading.Lock()
# How long the export script may run before the Hearth kills and reaps it.
EXPORT_TIMEOUT_S = 600.0


class ExportRequest(BaseModel):
    mode: str = "full"
    write_policy: str = "replace"
    from_: str | None = Field(default=None, alias="from")
    to: str | None = None
    month: str | None = None

    model_config = {"populate_by_name": True}


def _sanitize_subprocess_output(text: str, secrets: list[str]) -> str:
    """Trim to the last ~1500 chars and scrub known secret values.

    The export script does not print agent_id by design, but we replace
    it defensively in case a future error path leaks it via stderr.
    """
    if not text:
        return ""
    for s in secrets:
        if s:
            text = text.replace(s, "<redacted>")
    return text[-1500:]


def _room_relative(text: str, being: str, memory_dir: Path) -> str:
    """P2-S7: the export script prints the archive's absolute path ("target:",
    "wrote … to"); on the wire that host path reads as the room instead
    ("Memory/<file>"). Both spellings of the room — resolved (what the script
    prints) and as configured — are replaced."""
    if not text:
        return text
    for room in sorted({str(memory_dir),
                        str(being_config.BEINGS_ROOT / being / "Memory")},
                       key=len, reverse=True):
        text = text.replace(room, "Memory")
    return text


def _export_job(being: str, argv: list[str]) -> tuple[int, str, str]:
    """The whole export, run by _owned_job on its own thread (P2-S7, fix round
    1): claim the being's in-flight mark, take its turn lease non-blocking (the
    profile routes' 409s), run the script — and only once the script has
    exited (or been killed at its timeout and reaped) let go of both. So a
    request cancelled mid-export cannot free the lease for a turn, or the mark
    for a second export, while this one still reads history or writes the
    archive. The export script's own atomic write is unchanged.

    Fix round 2 (Codex, confirming review): the held lease is also handed DOWN
    to the script — its descriptor through pass_fds plus --lease-fd, the
    move-in → apply_capabilities.py pattern — and the script confirms it
    (turn_lease.inherited_turn_lease) before it reads any history and keeps it
    through its atomic replace. A flock lives as long as ANY descriptor of it
    is open, so if the Hearth itself dies mid-export, the being stays held
    until the script has finished: no turn and no second export (from a
    restarted Hearth) can start against it."""
    with _exports_lock:
        if being in _exports_in_flight:
            raise HTTPException(status_code=409,
                                detail=f"export already running for {being}")
        _exports_in_flight.add(being)
    try:
        try:
            lease_cm = oc.turn_lease(being, "export", blocking=False)
            lease = lease_cm.__enter__()
        except oc.LeaseBusy as e:
            raise HTTPException(status_code=409,
                                detail=_lease_refusal_detail(being, e))
        except turn_store_mod.TurnStoreUnreadable as e:
            raise _turn_store_unreadable_500(being, e, "export")
        try:
            fd = getattr(lease, "fd", None)
            if isinstance(fd, int):
                return _run_export(argv + ["--lease-fd", str(fd)], REPO_ROOT,
                                   EXPORT_TIMEOUT_S, pass_fds=(fd,))
            # A lease stand-in with no descriptor (a test harness) has nothing
            # to hand down.
            return _run_export(argv, REPO_ROOT, EXPORT_TIMEOUT_S)
        finally:
            # _run_export returns only after the script is gone — exited, or
            # killed at the timeout and reaped — so this hold is the last one.
            lease_cm.__exit__(None, None, None)
    finally:
        with _exports_lock:
            _exports_in_flight.discard(being)


def _run_export(argv: list[str], cwd: Path, timeout: float,
                pass_fds: tuple[int, ...] = ()) -> tuple[int, str, str]:
    """Run the export script as a subprocess. Never raises. pass_fds hands it the
    descriptors it must inherit (the held turn lease, fix round 2). Returns only
    after the child is gone: subprocess.run waits for it, kills it at the
    timeout and reaps it, and on any other failure kills and reaps it too."""
    try:
        proc = subprocess.run(
            argv, capture_output=True, text=True,
            cwd=str(cwd), timeout=timeout, check=False, pass_fds=pass_fds,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except FileNotFoundError as e:
        return -1, "", f"command not found ({error_surface.brief(e)})"
    except subprocess.TimeoutExpired:
        return -1, "", "export timed out"


@app.post("/api/export/{being}")
async def export_chat_history(being: str, req: ExportRequest) -> Any:
    being = being.strip()
    if not _safe_being_name(being):
        raise HTTPException(status_code=400, detail=f"invalid being name: {being!r}")

    mode = (req.mode or "full").strip().lower()
    if mode not in {"full", "month", "range"}:
        raise HTTPException(
            status_code=400,
            detail=f"mode must be one of full/month/range (got {mode!r})",
        )

    write_policy = (req.write_policy or "replace").strip().lower()
    if write_policy not in {"replace", "snapshot"}:
        raise HTTPException(
            status_code=400,
            detail=f"write_policy must be replace or snapshot (got {write_policy!r})",
        )
    if write_policy == "snapshot" and mode != "full":
        raise HTTPException(
            status_code=400,
            detail="snapshot policy is only supported with mode=full in v1",
        )

    try:
        cfg = await asyncio.to_thread(being_config.load, being)
    except FileNotFoundError:
        # OCT-04: the being's name, not the OS / loader text with its path.
        raise HTTPException(status_code=404, detail=f"being not found: {being}")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=error_surface.validation_detail(
            logger, e, stage="being_config", being=being))

    if cfg.get("status") == "archived":
        raise HTTPException(
            status_code=403,
            detail=f"being is archived: {being}",
        )

    agent_id = cfg.get("agent_id")
    if not agent_id:
        raise HTTPException(
            status_code=400,
            detail=f"being {being} has no agent_id in config",
        )

    # SEC-003: resolved-root containment (reject a symlinked/escaping home/room).
    try:
        memory_dir = being_config.resolve_within(being, "Memory")
    except ValueError:
        raise HTTPException(status_code=400, detail=f"invalid being name: {being!r}")
    if not memory_dir.is_dir():
        raise HTTPException(
            status_code=404,
            detail=f"memory directory not found for {being}",
        )

    script_path = REPO_ROOT / "scripts" / "export_chat_history.py"
    # BUG-57: the agent_id is NOT passed on argv (world-readable
    # /proc/<pid>/cmdline). export_chat_history resolves it internally from the
    # being manifest (the BUG-07 pattern). agent_id above stays the route's own
    # fast "being has an id" precheck.
    argv: list[str] = [
        sys.executable, str(script_path),
        "--being", being,
    ]

    if mode == "full":
        argv.append("--all")
        if write_policy == "replace":
            expected_filename = f"{being}_Archive_FULL.md"
            argv += ["--output", expected_filename, "--force"]
        else:  # snapshot
            ts = datetime.now(timezone.utc).strftime("%Y-%m-%d_%H%M%S_UTC")
            expected_filename = f"{being}_Archive_FULL_{ts}.md"
            argv += ["--output", expected_filename]
    elif mode == "month":
        if not req.month or not _MONTH_RE.fullmatch(req.month):
            raise HTTPException(
                status_code=400,
                detail="month must be in YYYY-MM format",
            )
        argv += ["--month", req.month, "--force"]
        expected_filename = f"{being}_Archive_{req.month}.md"
    else:  # range
        if not req.from_ or not _DATE_RE.fullmatch(req.from_):
            raise HTTPException(
                status_code=400,
                detail="'from' must be in YYYY-MM-DD format",
            )
        if not req.to or not _DATE_RE.fullmatch(req.to):
            raise HTTPException(
                status_code=400,
                detail="'to' must be in YYYY-MM-DD format",
            )
        argv += ["--from", req.from_, "--to", req.to, "--force"]
        expected_filename = f"{being}_Archive_{req.from_}_to_{req.to}.md"

    expected_path = memory_dir / expected_filename

    # P2-S7: the export reads the being's history and writes its archive under
    # the being's turn lease, so it never captures half a turn and no turn
    # starts mid-export. Fix round 1 (Codex M1): the export's OWN thread holds
    # the lease and the in-flight mark (_export_job) — a request cancelled
    # mid-export releases neither before the script has ended.
    rc, stdout, stderr = await _owned_job("export", _export_job, being, argv)

    # The room swap runs BEFORE the trim, so a tail cut mid-path can never
    # leave a fragment of the host path behind.
    out_tail = _sanitize_subprocess_output(
        _room_relative(stdout, being, memory_dir), [agent_id])
    err_tail = _sanitize_subprocess_output(stderr, [agent_id])

    if rc != 0:
        # OCT-04: the export script's output can quote what Letta sent back (a
        # traceback, an id, message text), so it never reaches the browser. The
        # response says how the export ended + a ref; the log carries the ref
        # and exit code, and the output only with HEARTH_RAW_ERROR_DIAGNOSTICS.
        ref = error_surface.new_ref()
        error_surface.log_failure(logger, ref, stage="export", being=being,
                                  context={"exit": rc},
                                  raw=(err_tail or out_tail or None))
        how = "timed out" if stderr == "export timed out" else f"exit code {rc}"
        raise HTTPException(
            status_code=500,
            detail=error_surface.with_ref(f"export failed ({how})", ref),
        )

    if not expected_path.is_file():
        raise HTTPException(
            status_code=500,
            detail=(
                f"export reported success but expected file is missing: "
                f"{expected_path.name}"
            ),
        )

    try:
        file_size = expected_path.stat().st_size
    except OSError as e:
        raise HTTPException(status_code=500, detail=error_surface.public_detail(
            logger, e, stage="export_readback", being=being))

    # P2-S7: the file's NAME and the room it landed in — never the host path.
    # file_path stays for its existing readers (the Lounge shows its last
    # segment), now room-relative.
    return {
        "ok": True,
        "being": being,
        "mode": mode,
        "write_policy": write_policy,
        "room": "Memory",
        "file_name": expected_filename,
        "file_path": f"Memory/{expected_filename}",
        "file_size": file_size,
        "stdout_tail": out_tail,
    }


# ── Recipe endpoints ─────────────────────────────────────────────────────────

@app.get("/api/recipes")
def list_recipes():
    """Return list of saved recipe slugs. Empty list if directory absent."""
    if not RECIPES_ROOT.exists():
        return []
    return [p.stem for p in sorted(RECIPES_ROOT.glob("*.json"))]


@app.get("/api/recipes/{slug}")
def get_recipe(slug: str):
    """Return full recipe JSON by slug."""
    slug = _safe_recipe_slug(slug)
    path = RECIPES_ROOT / f"{slug}.json"
    if not path.exists():
        raise HTTPException(status_code=404, detail="recipe not found")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        raise HTTPException(status_code=500, detail="recipe file corrupt")


@app.post("/api/recipes", status_code=201)
def save_recipe(payload: dict):
    """Save a recipe. 409 if slug already exists unless overwrite:true."""
    slug = _safe_recipe_slug(payload.get("slug", ""))
    overwrite = bool(payload.get("overwrite", False))
    path = RECIPES_ROOT / f"{slug}.json"
    if path.exists() and not overwrite:
        raise HTTPException(status_code=409, detail="recipe already exists; set overwrite:true to replace")
    recipe = payload.get("recipe")
    if not isinstance(recipe, dict):
        raise HTTPException(status_code=400, detail="missing or invalid recipe body")
    _atomic_write_json(path, recipe)
    return {"slug": slug, "saved": True}


@app.delete("/api/recipes/{slug}", status_code=200)
def delete_recipe(slug: str):
    """Delete a recipe by slug."""
    slug = _safe_recipe_slug(slug)
    path = RECIPES_ROOT / f"{slug}.json"
    if not path.exists():
        raise HTTPException(status_code=404, detail="recipe not found")
    path.unlink()
    return {"slug": slug, "deleted": True}


@app.get("/api/threshold-prompts")
def get_threshold_prompts():
    """Return the Steward's Hearth-global threshold prompt overrides
    {doorbell, aftercare}. Fail-safe: a missing or corrupt file returns {}.
    The Lounge no longer reads this route: it reads each being's own saved
    prompts (/api/manage/agents/{name}/threshold-prompts), and there is no
    built-in default prompt any more — with nothing saved for a being, its
    Doorbell and Wrap Up buttons stay off (O2-08). This route only stores and
    returns text; the server never sends a prompt itself. No Letta call; no
    being data; no secret."""
    if not THRESHOLD_PROMPTS_PATH.exists():
        return {}
    try:
        data = json.loads(THRESHOLD_PROMPTS_PATH.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    if not isinstance(data, dict):
        return {}
    db = data.get("doorbell")
    ac = data.get("aftercare")
    return {
        "doorbell": db if isinstance(db, str) else "",
        "aftercare": ac if isinstance(ac, str) else "",
    }


@app.post("/api/threshold-prompts")
def save_threshold_prompts(payload: dict):
    """Save the two Hearth-global threshold prompt bodies. Validates both are
    strings within the soft length cap, then writes atomically (mirrors the
    recipes pattern). Blank is allowed and means nothing is saved: there is no
    built-in default prompt (O2-08), and the Lounge does not read this file.
    Touches no Letta DB, being data, or secret."""
    doorbell = payload.get("doorbell")
    aftercare = payload.get("aftercare")
    if not isinstance(doorbell, str) or not isinstance(aftercare, str):
        raise HTTPException(status_code=400, detail="doorbell and aftercare must be strings")
    if len(doorbell) > _THRESHOLD_PROMPT_MAX or len(aftercare) > _THRESHOLD_PROMPT_MAX:
        raise HTTPException(
            status_code=413,
            detail=f"each prompt must be <= {_THRESHOLD_PROMPT_MAX} characters",
        )
    _atomic_write_json(THRESHOLD_PROMPTS_PATH, {"doorbell": doorbell, "aftercare": aftercare})
    return {"saved": True}


# --- Entry point ---------------------------------------------------------

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app,
        host=HEARTH_HOST,
        port=HEARTH_PORT,
        **UVICORN_RUN_KWARGS,
    )
