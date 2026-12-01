#!/usr/bin/env python3
# ===========================================================================
# warm_proxy.py — the warm proxy between Letta and ONE llama-server
# ===========================================================================
# WARM_WAKE_PLAN Phase 1 (docs/design/WARM_WAKE_PLAN.md; wiring in
# docs/design/WARM_PROXY.md). A being on a big local model paid minutes for the
# whole history to be re-read on the first turn after a server start, and
# sometimes on the second (Letta reorders its tool list between requests; the
# chat template renders tools at the top of the prompt, so the cache is invalid
# from token one). This process sits on the docker bridge between Letta's
# provider base_url and the server and does four small jobs around each turn:
#
#   1. sorts `tools` by function name before forwarding — the prefix is stable
#   2. remembers each being's LAST PROMPT (RAM + <state-dir>/<alias>/<key>.json,
#      0600 in a 0700 dir; <key> = sha256(agent id)[:16], never the raw id)
#   3. before a turn, if the server's single slot holds another being's prompt
#      and this being's <key>.bin exists: POST /slots/0?action=restore
#      after a turn (unless --no-save) the slot is DIRTY — newer than its .bin —
#      and is saved (POST /slots/0?action=save) at the first of:
#        - another being (or an anonymous request) is queued or arrives: the
#          outgoing state is saved BEFORE the slot changes hands — the whole
#          point of two residents on one server;
#        - the being has been quiet for --save-idle-seconds (default 60): the
#          idle save. A save costs the file's size at the disk's write rate
#          (Phase 2 measured 20 s for GLM-Flash's 5.5 GB, ~40 s for the 235B's
#          10 GB) and it holds the slot lock, so a save after EVERY request
#          stalled the next request of a tool loop by that much; a being's
#          tool loop never pauses that long between requests, its owner does.
#        --save-idle-seconds 0 restores the save-after-every-turn behaviour.
#      Every slot op is serialized behind one lock so it never overlaps a
#      forward; a save is skipped when the volume is under --min-free-gb (a
#      partial .bin beside Letta's Postgres is worse than a cold read). A
#      server that goes down while the slot is dirty loses at most the turns
#      since the last save — the .json is written after every turn, so the
#      next warm restores the .bin and replays the .json's tail.
#   4. when the server comes up (--warm-on-start): restore the most recently
#      used being's .bin, or replay its .json with max_tokens 1, on the clock
#
# With --memory-freeze, an optional fifth job keeps eligible memory updates in
# anchored system notes (memory_freeze.py); off retains the original turn path.
# A sixth, the standing note (standing_note.py), adds the Steward's short note as
# a system turn right before the Steward's message for the beings and aliases the
# Steward's settings file names, on approved templates only, never stored; a
# missing file (or no entry for this alias) retains the original turn path.
# Everything else is a transparent pass-through: every method and path goes to
# the target, SSE streams back byte-exact, statuses and errors are the target's.
# The proxy NEVER invents an answer and never changes one: on any failure of a
# proxy-side step it logs the exception TYPE, durations, sizes and status codes
# (never prompt text, never a raw id) and the turn proceeds unchanged.
#
# The state dir is PRIVATE state (a being's last prompt carries its memory
# text): it lives under the operator-named directory only, nothing from a
# prompt ever reaches a log line or stdout, and --capture-dir (diagnostics
# only) is off by default.
#
# Assumption (documented, both processes run on the same host): the target was
# started with `--slot-save-path <state-dir>/<alias> --slots`, so the filename
# the proxy passes to /slots/0 is simply "<key>.bin".
#
#   warm_proxy.py --listen 18105 --target 8105 --alias gemma4-26b-it \
#                 --state-dir /mnt/vault/services/hearth-state/warm --warm-on-start
#
# stdlib only.
# ===========================================================================
from __future__ import annotations

import argparse
import hashlib
import http.client
import http.server
import json
import logging
import os
import re
import sys
import threading
import time
from collections import Counter
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

log = logging.getLogger("warm_proxy")

DEFAULT_STATE_DIR = Path("/mnt/vault/services/hearth-state/warm")
# The Steward's standing-notes file (a missing file = off) and the being manifests
# its names resolve through (docs/design/WARM_PROXY.md, "Standing notes").
DEFAULT_STANDING_NOTES = Path("/mnt/vault/hearth_settings/standing_notes.json")
DEFAULT_BEINGS_DIR = Path("/mnt/vault/beings")
DEFAULT_HOST = "172.17.0.1"
SLOT_ID = 0
ANON_KEY = "anon"
CHAT_PATH = "/v1/chat/completions"
STATUS_PATH = "/warm/status"
READ_CHUNK = 65536
MEMORY_FREEZE_TEMPLATE_SHA256 = frozenset({
    "40c21f34cf67d8c760ef72f8ad3ae5afad514299d4b06e91dd9a8d705af7b541",
})

# The AGENT_ID line inside Letta's <memory_metadata> block of the system message.
_AGENT_ID_LINE = re.compile(r"^\s*-\s*AGENT_ID:\s*(\S+)\s*$", re.MULTILINE)
# What may be forwarded to the target as a request header. Hop-by-hop headers
# are rebuilt by http.client; accept-encoding is dropped so the target never
# compresses a body we pass through byte for byte.
_DROP_REQUEST_HEADERS = {"host", "content-length", "transfer-encoding", "connection",
                         "accept-encoding", "keep-alive", "proxy-connection", "upgrade"}


@dataclass
class Config:
    listen_port: int
    target_port: int
    alias: str
    state_dir: Path
    listen_host: str = DEFAULT_HOST
    target_host: str = DEFAULT_HOST
    warm_on_start: bool = False
    save: bool = True
    capture_dir: Optional[Path] = None
    turn_timeout: float = 3600.0     # a cold read on the largest models runs to ~30 min
    slot_timeout: float = 600.0      # a 12 GB slot file on a slow disk
    health_interval: float = 5.0
    min_free_gb: float = 20.0        # no save when the volume has less than this free
    save_idle_seconds: float = 60.0  # idle save after this much quiet; 0 = save after every turn

    memory_freeze: bool = False
    memory_freeze_max_notes: int = 12
    memory_freeze_budget_chars: int = 16000
    memory_freeze_template_sha256: tuple[str, ...] = ()

    # None = off (the constructor default, so hermetic callers never read the vault);
    # the CLI defaults to the Steward's file, where a missing file is also off.
    standing_notes_path: Optional[Path] = None
    beings_dir: Path = DEFAULT_BEINGS_DIR

    @property
    def alias_dir(self) -> Path:
        return Path(self.state_dir) / self.alias


# ---------------------------------------------------------------------------
# Pure helpers (unit-tested directly)
# ---------------------------------------------------------------------------

def being_key_for(agent_id: str) -> str:
    """The on-disk / in-log stand-in for an agent id: sha256[:16]. One way."""
    return hashlib.sha256(agent_id.encode("utf-8")).hexdigest()[:16]


def _message_text(content) -> str:
    """The text of an OpenAI message content: a string, or a list of parts."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        out = []
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                out.append(part["text"])
        return "\n".join(out)
    return ""


def being_key_from_body(body) -> str:
    """Derive the being key from a parsed chat-completions body: the AGENT_ID
    line of the first system message's <memory_metadata> block. "anon" when
    there is none — an anon turn is forwarded but never persisted."""
    try:
        for msg in body.get("messages") or []:
            if not isinstance(msg, dict) or msg.get("role") != "system":
                continue
            # Blocks precede metadata and contain arbitrary text, including ID
            # lines, so only the LAST complete <memory_metadata> section may
            # identify this request. Not "terminal": Letta can append text after
            # it (<available_skills>, or agent text after a {CORE_MEMORY}
            # placeholder), and such a being must keep its key.
            text = _message_text(msg.get("content"))
            start = text.rfind("<memory_metadata>\n")
            end = text.find("\n</memory_metadata>", start) if start >= 0 else -1
            if end >= 0:
                ids = _AGENT_ID_LINE.findall(text[start + len("<memory_metadata>\n"):end])
                if len(ids) == 1:
                    return being_key_for(ids[0])
            break
    except Exception:  # noqa: BLE001 — a malformed body is anon, not an error
        pass
    return ANON_KEY


def _tool_name(tool) -> str:
    if isinstance(tool, dict):
        fn = tool.get("function")
        if isinstance(fn, dict) and isinstance(fn.get("name"), str):
            return fn["name"]
    return ""


def sort_tools(raw: bytes) -> tuple[bytes, Optional[dict]]:
    """(forward bytes, parsed body). The tool list is sorted by function name
    (stable). When the body is not JSON, has no tool list, or the list is
    already in order, the ORIGINAL bytes go out untouched."""
    try:
        body = json.loads(raw)
    except Exception:  # noqa: BLE001
        return raw, None
    if not isinstance(body, dict):
        return raw, None
    tools = body.get("tools")
    if not isinstance(tools, list):
        return raw, body
    ordered = sorted(tools, key=_tool_name)
    if ordered == tools:
        return raw, body
    body["tools"] = ordered
    # allow_nan=False: a body carrying NaN/Infinity (not JSON; Letta never sends
    # one) raises here and is forwarded untouched, like any body we cannot
    # re-serialise faithfully — never rewritten into something the target reads
    # differently from what the caller sent.
    return json.dumps(body, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8"), body


def _mkdir_private(path: Path) -> None:
    """Create every missing level with mode 0700 and pin the leaf to 0700."""
    path = Path(path)
    missing = []
    p = path
    while not p.exists():
        missing.append(p)
        if p.parent == p:
            break
        p = p.parent
    for d in reversed(missing):
        try:
            d.mkdir(mode=0o700)
        except FileExistsError:
            pass
    os.chmod(path, 0o700)


def persist_prompt(alias_dir: Path, key: str, data: bytes) -> Path:
    """Atomically write <alias_dir>/<key>.json as 0600 (tmp + fsync + replace)."""
    alias_dir = Path(alias_dir)
    _mkdir_private(alias_dir)
    final = alias_dir / f"{key}.json"
    tmp = alias_dir / f".{key}.json.tmp-{os.getpid()}-{threading.get_ident()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, final)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    return final


def replay_body(prompt: bytes) -> bytes:
    """The warm replay of a stored prompt: one token, no stream, same messages
    and tools — the server prefills the prefix and the answer is discarded."""
    body = json.loads(prompt)
    body["max_tokens"] = 1
    body.pop("max_completion_tokens", None)
    body["stream"] = False
    body.pop("stream_options", None)
    return json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


# ---------------------------------------------------------------------------
# The proxy state machine
# ---------------------------------------------------------------------------

class WarmProxy:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.slot_lock = threading.Lock()       # one forward OR one slot op at a time
        self._meta = threading.Lock()           # counters and small fields
        self.current_slot_key: Optional[str] = None
        self.last_prompts: dict[str, bytes] = {}
        self.last_used: dict[str, float] = {}
        self.last_warm: Optional[dict] = None
        self.target_up: Optional[bool] = None
        self.waiting = 0
        self.waiting_keys: Counter = Counter()  # being key -> requests queued for the lock
        self.last_bin_bytes = 0                 # size of the last .bin this proxy saved
        self.dirty_key: Optional[str] = None    # the being whose slot state is newer than its .bin
        self.dirty_since: float = 0.0           # monotonic; when that turn ended
        self.saves = 0                          # successful saves (status)
        self._stop = threading.Event()
        self._watcher: Optional[threading.Thread] = None
        self._capture_n = 0
        # Off keeps prepare_turn's original bytes and pre-lock persistence.
        # A missing optional module must not prevent the proxy from starting.
        self.memory_freeze = None
        self.freeze_store = None
        self.freeze_counts: Counter = Counter()
        self.freeze_template_ok: Optional[bool] = None
        self.freeze_template_sha256: Optional[str] = None
        self.freeze_template_recheck = False    # set at target-down; the next turn asks /props itself
        if cfg.memory_freeze:
            try:
                if __package__:
                    from . import memory_freeze
                else:
                    import memory_freeze
                self.freeze_store = memory_freeze.Store(cfg.alias_dir, cfg.memory_freeze_max_notes)
                self.memory_freeze = memory_freeze
            except Exception as e:  # noqa: BLE001
                log.warning("memory freeze disabled: %s", type(e).__name__)
        # The standing note: imported only when a settings path is configured; an
        # import failure logs its type once and leaves the original path active.
        self.standing_notes = None
        self._standing_note = None
        if cfg.standing_notes_path is not None:
            try:
                if __package__:
                    from . import standing_note
                else:
                    import standing_note
                self.standing_notes = standing_note.StandingNotes(cfg.standing_notes_path, cfg.beings_dir, cfg.alias)
                self._standing_note = standing_note
            except Exception as e:  # noqa: BLE001
                log.warning("standing notes disabled: %s", type(e).__name__)
        if cfg.capture_dir:
            _mkdir_private(Path(cfg.capture_dir))

    # -- lifecycle ----------------------------------------------------------
    def start(self) -> None:
        if self.standing_notes is not None:
            self._refresh_standing_notes()      # one start-up line: what the Steward's file says for this alias
        self._watcher = threading.Thread(target=self._watch, name="warm-watcher", daemon=True)
        self._watcher.start()

    def stop(self) -> None:
        self._stop.set()
        if self._watcher is not None:
            self._watcher.join(timeout=2.0)

    # -- target access --------------------------------------------------------
    def open_target(self, method: str, path: str, body: Optional[bytes], headers: dict,
                    timeout: float) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse]:
        conn = http.client.HTTPConnection(self.cfg.target_host, self.cfg.target_port, timeout=timeout)
        try:
            conn.request(method, path, body=body, headers=headers)
            return conn, conn.getresponse()
        except BaseException:
            conn.close()
            raise

    def _target_json(self, method: str, path: str, body: Optional[bytes], timeout: float) -> tuple[int, dict, int]:
        """(status, parsed json or {}, bytes read). Raises on transport errors."""
        headers = {"Content-Type": "application/json"} if body is not None else {}
        conn, resp = self.open_target(method, path, body, headers, timeout)
        try:
            data = resp.read()
        finally:
            conn.close()
        try:
            parsed = json.loads(data) if data else {}
        except Exception:  # noqa: BLE001
            parsed = {}
        return resp.status, parsed if isinstance(parsed, dict) else {}, len(data)

    def check_health(self) -> bool:
        try:
            status, _, _ = self._target_json("GET", "/health", None, timeout=3.0)
            return status == 200
        except Exception:  # noqa: BLE001
            return False

    # -- slot operations (best-effort; the caller holds slot_lock) --------------
    def slot_op(self, action: str, key: str) -> bool:
        filename = f"{key}.bin"
        t0 = time.monotonic()
        try:
            status, parsed, _ = self._target_json(
                "POST", f"/slots/{SLOT_ID}?action={action}",
                json.dumps({"filename": filename}).encode("utf-8"), self.cfg.slot_timeout)
        except Exception as e:  # noqa: BLE001
            log.warning("slot %s key=%s failed=%s seconds=%.2f", action, key, type(e).__name__, time.monotonic() - t0)
            return False
        ok = status == 200
        n = parsed.get("n_saved") if action == "save" else parsed.get("n_restored")
        log.log(logging.INFO if ok else logging.WARNING,
                "slot %s key=%s status=%d tokens=%s seconds=%.2f", action, key, status,
                n if isinstance(n, int) else "-", time.monotonic() - t0)
        if ok and action == "save":
            path = self.cfg.alias_dir / filename
            if not self.bin_exists(key):
                # The one wiring assumption, checked: a 200 save that leaves no
                # .bin beside the .json means the target's --slot-save-path is
                # not <state-dir>/<alias>; restore will never fire from here.
                log.warning("slot save landed outside the state dir key=%s: the target's --slot-save-path "
                            "is not <state-dir>/<alias> (%s)", key, self.cfg.alias_dir)
                return ok
            try:
                os.chmod(path, 0o600)
                self.last_bin_bytes = path.stat().st_size
            except OSError as e:
                # a server running as another user leaves the .bin at its own umask
                log.warning("slot file chmod failed key=%s error=%s (the 0700 alias dir is the only guard)",
                            key, type(e).__name__)
        return ok

    def free_bytes(self) -> Optional[int]:
        """Free bytes on the volume that holds the alias dir; None when unknown."""
        try:
            st = os.statvfs(self.cfg.alias_dir)
            return st.f_bavail * st.f_frsize
        except OSError as e:
            log.debug("statvfs skipped: %s", type(e).__name__)
            return None

    def save_slot(self, key: str) -> bool:
        """A save, guarded: never start one that could fill the volume. Each
        (alias, being) keeps a .bin the size of the KV cache (2–12 GB on the
        roster) and the vault is shared with Letta's Postgres, so a partial .bin
        at ENOSPC is worse than a cold read. The floor is --min-free-gb or twice
        the last .bin this proxy saved, whichever is larger."""
        free = self.free_bytes()
        floor = max(int(self.cfg.min_free_gb * (1 << 30)), 2 * self.last_bin_bytes)
        if free is not None and free < floor:
            log.warning("slot save skipped key=%s reason=low_free_space free_gb=%.1f floor_gb=%.1f",
                        key, free / (1 << 30), floor / (1 << 30))
            return False
        return self.slot_op("save", key)

    def bin_exists(self, key: str) -> bool:
        try:
            return (self.cfg.alias_dir / f"{key}.bin").is_file()
        except OSError:
            return False

    # -- the turn ---------------------------------------------------------------
    def prepare_turn(self, raw: bytes) -> tuple[str, bytes]:
        """Sort tools, derive the key, remember + persist the prompt. Returns
        (key, bytes to forward). Never raises: on any trouble the original
        bytes go out and the key is anon."""
        try:
            forward, body = sort_tools(raw)
        except Exception as e:  # noqa: BLE001
            log.warning("tool sort skipped: %s", type(e).__name__)
            return ANON_KEY, raw
        key = being_key_from_body(body) if body is not None else ANON_KEY
        if key != ANON_KEY:
            with self._meta:
                self.last_prompts[key] = forward
                self.last_used[key] = time.time()
            try:
                persist_prompt(self.cfg.alias_dir, key, forward)
            except Exception as e:  # noqa: BLE001
                log.warning("persist key=%s failed=%s", key, type(e).__name__)
        return key, forward

    def queue_prompt(self, raw: bytes) -> tuple[str, bytes, Optional[dict]]:
        """Only derive the queue key here; freeze state belongs to slot order."""
        try:
            forward, body = sort_tools(raw)
        except Exception as e:  # noqa: BLE001
            log.warning("tool sort skipped: %s", type(e).__name__)
            return ANON_KEY, raw, None
        return being_key_from_body(body) if body is not None else ANON_KEY, forward, body

    def commit_frozen_turn(self, key: str, plain: bytes, body: Optional[dict]) -> bytes:
        """Compare, transform and persist AFTER enter_turn, before forwarding.
        Files record the attempted request, not evidence of successful delivery.
        A broken pair write discards freeze state and attempts a plain replay file.
        """
        forward = plain
        if self.freeze_template_recheck:
            # The watcher saw the target go down (a restart, or a health poll that
            # timed out mid-turn). Ask /props now rather than fold the notes back:
            # a transient blip must not cost a full re-read, and a restarted server
            # with another template must not receive notes.
            try:
                self._props_check()
            except Exception as e:  # noqa: BLE001
                log.warning("template recheck failed: %s", type(e).__name__)
        reason = "ineligible:parse" if self.freeze_template_ok is True else "disabled:template"
        try:
            if body is not None:
                state = self.freeze_store.load(key) if key != ANON_KEY else None
                cold = self.current_slot_key is not None and self.current_slot_key != key and not self.bin_exists(key)
                transformed, state, reason = self.memory_freeze.transition(
                    body, key, state, cold, self.cfg.memory_freeze_max_notes, self.cfg.memory_freeze_budget_chars,
                    self.freeze_template_ok)
                # A rebase or bypass retains the sorted bytes, even whitespace.
                forward = plain if transformed is body else self.memory_freeze.encode(transformed)
                if key != ANON_KEY:
                    persist_prompt(self.cfg.alias_dir, key, forward)
                    self.freeze_store.save(key, state)
        except Exception as e:  # noqa: BLE001
            log.warning("memory freeze fallback: %s", type(e).__name__)
            reason, forward = "fallback:error", plain
            if key != ANON_KEY:
                try:
                    self.freeze_store.drop(key)
                except Exception as e:  # noqa: BLE001
                    log.warning("freeze drop failed: %s", type(e).__name__)
                try:
                    persist_prompt(self.cfg.alias_dir, key, plain)
                except Exception as e:  # noqa: BLE001
                    log.warning("freeze fallback persist failed: %s", type(e).__name__)
        with self._meta:
            self.freeze_counts[reason] += 1
            if key != ANON_KEY:
                self.last_prompts[key] = forward
                self.last_used[key] = time.time()
        log.info("memory freeze %s", reason)
        return forward

    # -- the standing note (off unless the Steward's file names this being and alias) --
    def _refresh_standing_notes(self) -> None:
        """Re-read the Steward's file when it (or a manifest it names) changed, and
        log the outcome in ONE line: the alias, a reason code and counts — never
        the file's content, a being name, an id or a path. A WARNING for a file
        that is malformed, unreadable, or was loaded and has disappeared; INFO for
        a load and for a file that was never there (off by design)."""
        try:
            outcome = self.standing_notes.refresh()
        except Exception as e:  # noqa: BLE001
            log.warning("standing notes alias=%s refresh failed=%s", self.cfg.alias, type(e).__name__)
            return
        if outcome is not None:
            bad = self._standing_note.outcome_is_bad(outcome)
            log.log(logging.WARNING if bad else logging.INFO, "standing notes alias=%s %s", self.cfg.alias, outcome)

    def apply_standing_note(self, key: str, forward: bytes) -> bytes:
        """Insert this being's standing note immediately before the final user
        message (the Steward's) of the body about to be forwarded. Applied LAST —
        after the memory freeze, whose anchored notes and cached prefix it leaves
        alone — and never persisted: <key>.json, the freeze state and the warm
        replay keep the body without it, and Letta never sees it. Only when the
        being's key and this alias are configured AND the live template is on the
        allowlist of templates that keep a later system turn in place (the
        memory-freeze allowlist). The caller holds the slot lock. Never raises: on
        any trouble the body goes out without the note."""
        try:
            self._refresh_standing_notes()
            content = self.standing_notes.content_for(key) if key != ANON_KEY else None
            if content is None:
                return forward
            if self.freeze_template_sha256 is None:
                # Never checked, checked without an answer, or forgotten at an observed
                # target-down: ask /props now (one call) rather than skip the note
                # until the watcher's next target-up.
                self._props_check()
            if self.freeze_template_ok is not True:
                log.info("standing note skipped alias=%s reason=template", self.cfg.alias)
                return forward
            noted = self._standing_note.insert_before_last_user(forward, content)
            if noted is None:
                log.info("standing note skipped alias=%s reason=no_user_message", self.cfg.alias)
                return forward
            log.info("standing note injected alias=%s injected=%d", self.cfg.alias,
                     self.standing_notes.count_injected())
            return noted
        except Exception as e:  # noqa: BLE001
            log.warning("standing note skipped alias=%s error=%s", self.cfg.alias, type(e).__name__)
            return forward

    # -- dirty tracking (the slot holds state newer than its .bin) ------------------
    def _mark_dirty(self, key: str) -> None:
        with self._meta:
            self.dirty_key = key
            self.dirty_since = time.monotonic()

    def _clear_dirty(self, key: Optional[str] = None) -> None:
        with self._meta:
            if key is None or self.dirty_key == key:
                self.dirty_key = None

    def _save_now(self, key: str, reason: str) -> bool:
        """Save under the slot lock (the caller holds it). Clears the dirty mark
        on success; a failed or skipped save leaves it so the next chance retries."""
        log.info("slot save key=%s reason=%s", key, reason)
        ok = self.save_slot(key)
        if ok:
            self.saves += 1
            self._clear_dirty(key)
        return ok

    def before_forward(self, key: str) -> None:
        """The slot is about to serve `key`. If it holds another being's DIRTY
        state, save that first (the switch is the case the save exists for);
        then restore this being's slot when the slot holds someone else's prompt."""
        if key != ANON_KEY and key == self.current_slot_key:
            return
        with self._meta:
            dirty = self.dirty_key
        if dirty is not None and dirty != key:
            if self.cfg.save and self.current_slot_key == dirty:
                self._save_now(dirty, "switch")
            else:
                # the slot no longer holds it (the target restarted): nothing to save
                self._clear_dirty(dirty)
        if key != ANON_KEY and self.bin_exists(key):
            self.slot_op("restore", key)

    def after_forward(self, key: str, ok: bool) -> None:
        """Record what the slot holds now. Save it right away when another being
        (or anon) is already waiting — the slot key is about to change and the
        outgoing state must be saved now or it is lost. Otherwise the slot is
        marked dirty: a later turn of the same being continues it, a switch
        saves it first (before_forward), and the watcher saves it once the being
        has been quiet for --save-idle-seconds (0 = save now, every turn)."""
        if not ok:
            self.current_slot_key = None
            self._clear_dirty()
            return
        self.current_slot_key = key
        if key == ANON_KEY:
            self._clear_dirty()
            return
        if not self.cfg.save:
            return
        with self._meta:
            waiters = +self.waiting_keys          # positive counts only
        if waiters and set(waiters) == {key}:
            log.info("slot save deferred key=%s reason=same_being_waiting waiting=%d", key, sum(waiters.values()))
            self._mark_dirty(key)
            return
        if waiters:
            self._save_now(key, "switch_waiting")
            return
        if self.cfg.save_idle_seconds <= 0:
            self._save_now(key, "after_turn")
            return
        self._mark_dirty(key)

    def idle_save_if_due(self, now: Optional[float] = None) -> bool:
        """The watcher's tick: save the dirty slot once its being has been quiet
        for --save-idle-seconds and nothing is waiting. Never blocks a turn: the
        lock is taken without waiting, and a request that queued meanwhile wins."""
        if not self.cfg.save or self.cfg.save_idle_seconds <= 0 or not self.target_up:
            return False
        now = time.monotonic() if now is None else now
        with self._meta:
            key, since, waiting = self.dirty_key, self.dirty_since, self.waiting
        if key is None or waiting or now - since < self.cfg.save_idle_seconds:
            return False
        if not self.slot_lock.acquire(blocking=False):
            return False
        try:
            with self._meta:
                still = self.dirty_key == key and self.waiting == 0
            if not still or self.current_slot_key != key:
                if self.current_slot_key != key:
                    self._clear_dirty(key)
                return False
            log.info("idle save key=%s quiet_s=%.0f", key, now - since)
            return self._save_now(key, "idle")
        finally:
            self.slot_lock.release()

    def enter_turn(self, key: str) -> None:
        """Queue for the slot lock, announcing whose turn is waiting so the
        turn in flight can decide whether its save may wait too."""
        with self._meta:
            self.waiting += 1
            self.waiting_keys[key] += 1
        self.slot_lock.acquire()
        with self._meta:
            self.waiting -= 1
            self.waiting_keys[key] -= 1
            if self.waiting_keys[key] <= 0:
                del self.waiting_keys[key]

    def leave_turn(self) -> None:
        self.slot_lock.release()

    # -- warm on start ------------------------------------------------------------
    def most_recent_key(self) -> Optional[str]:
        best: tuple[float, Optional[str]] = (-1.0, None)
        try:
            for p in self.cfg.alias_dir.glob("*.json"):
                if p.name.startswith("."):
                    continue
                mtime = p.stat().st_mtime
                if mtime > best[0]:
                    best = (mtime, p.stem)
        except OSError as e:
            log.debug("state dir scan skipped: %s", type(e).__name__)
        with self._meta:
            for key, used in self.last_used.items():
                if used > best[0]:
                    best = (used, key)
        return best[1]

    def last_prompt(self, key: str) -> Optional[bytes]:
        with self._meta:
            data = self.last_prompts.get(key)
        if data is not None:
            return data
        try:
            return (self.cfg.alias_dir / f"{key}.json").read_bytes()
        except OSError:
            return None

    def warm(self) -> None:
        key = self.most_recent_key()
        if key is None:
            log.info("warm skipped reason=no_known_prompt")
            return
        with self._meta:
            if self.waiting > 0:
                log.info("warm skipped key=%s reason=request_waiting", key)
                return
        t0 = time.monotonic()
        kind, ok = "none", False
        with self.slot_lock:
            # A saved model prompt can contain notes from a different template.
            # Wait for a fresh upstream S instead of replaying those notes.
            if self.memory_freeze is not None and self.freeze_template_ok is not True:
                log.info("warm skipped reason=disabled:template")
                return
            try:
                # Restore THEN replay (2026-09-13, Phase 0's answer): a restored slot is
                # reused only on ordinary-attention models; on the Gated-DeltaNet hybrids
                # (Qwen3.5-122B/397B, Qwen3.8 Flash-Next) and Gemma 4 it reuses nothing,
                # so the replay is the whole warm there — and where restore works, the
                # replay costs a fraction of a second and proves the slot is live.
                restored = False
                if self.bin_exists(key):
                    kind = "restore"
                    restored = self.slot_op("restore", key)
                prompt = self.last_prompt(key)
                if prompt is None:
                    if not restored:
                        log.info("warm skipped key=%s reason=no_prompt_file", key)
                        return
                    ok = True
                else:
                    kind = "restore+replay" if restored else "replay"
                    status, _, size = self._target_json("POST", CHAT_PATH, replay_body(prompt), self.cfg.turn_timeout)
                    ok = status == 200
                    log.log(logging.INFO if ok else logging.WARNING,
                            "warm %s key=%s status=%d prompt_bytes=%d reply_bytes=%d seconds=%.1f",
                            kind, key, status, len(prompt), size, time.monotonic() - t0)
            except Exception as e:  # noqa: BLE001
                log.warning("warm %s key=%s failed=%s seconds=%.1f", kind, key, type(e).__name__, time.monotonic() - t0)
                ok = False
            if ok:
                self.current_slot_key = key
                if self.cfg.save and kind != "restore" and self._json_newer_than_bin(key):
                    # the replay put state in the slot that no .bin holds yet (no .bin,
                    # or the last turn was never saved): the idle save writes it
                    self._mark_dirty(key)
        self.last_warm = {"kind": kind, "key": key, "seconds": round(time.monotonic() - t0, 2),
                          "ok": ok, "at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}

    def _json_newer_than_bin(self, key: str) -> bool:
        try:
            j = (self.cfg.alias_dir / f"{key}.json").stat().st_mtime
        except OSError:
            return False
        try:
            b = (self.cfg.alias_dir / f"{key}.bin").stat().st_mtime
        except OSError:
            return True
        return j > b

    def _gate_lock(self):
        """The template gate is read by every prompt transform that needs an approved
        template: the memory update notes and the standing note. With either present,
        the watcher's checks and invalidations run under the slot lock, serialized with
        the turns that read the gate and with a turn's own /props check. Otherwise two
        checks could overlap and publish out of order: a late approval from the old
        server would overwrite the rejection of a restarted one. Without either, the
        original unlocked path is kept."""
        if self.memory_freeze is not None or self.standing_notes is not None:
            return self.slot_lock
        return nullcontext()

    def _check_target_props(self) -> None:
        # Serialize the gate with prompt transformation/forwarding. Clear the
        # previous approval before checking every newly observed target-up.
        with self._gate_lock():
            self._props_check()

    def _props_check(self) -> None:
        """GET /props: the template gate and the one-slot warning. The caller holds
        the slot lock whenever a transform reads the gate (see _gate_lock)."""
        self.freeze_template_recheck = False
        self.freeze_template_ok = False
        self.freeze_template_sha256 = None
        try:
            st, props, _ = self._target_json("GET", "/props", None, 10)
            props = props if st == 200 and isinstance(props, dict) else {}
            template = props.get("chat_template")
            if isinstance(template, str):
                self.freeze_template_sha256 = hashlib.sha256(template.encode("utf-8")).hexdigest()
                allowed = MEMORY_FREEZE_TEMPLATE_SHA256.union(self.cfg.memory_freeze_template_sha256)
                self.freeze_template_ok = self.freeze_template_sha256 in allowed
            slots = props.get("total_slots")
            if slots is not None and slots != 1:
                log.warning("target alias=%s serves %s slots — the warm proxy assumes --parallel 1; save/restore address slot 0 only", self.cfg.alias, slots)
        except Exception as e:  # noqa: BLE001
            log.info("props check skipped=%s", type(e).__name__)

    def _watch(self) -> None:
        tick = min(1.0, self.cfg.health_interval)
        next_health = 0.0
        while True:
            now = time.monotonic()
            if now < next_health:
                try:
                    self.idle_save_if_due(now)
                except Exception as e:  # noqa: BLE001
                    log.warning("idle save crashed: %s", type(e).__name__)
                if self._stop.wait(tick):
                    return
                continue
            next_health = now + self.cfg.health_interval
            up = self.check_health()
            prev = self.target_up
            self.target_up = up
            if up and not prev:
                log.info("target up alias=%s warm_on_start=%s", self.cfg.alias, self.cfg.warm_on_start)
                self._check_target_props()
                if self.cfg.warm_on_start:
                    try:
                        self.warm()
                    except Exception as e:  # noqa: BLE001
                        log.warning("warm crashed: %s", type(e).__name__)
            elif prev and not up:
                log.info("target down alias=%s", self.cfg.alias)
                with self._gate_lock():
                    self.freeze_template_ok = None
                    self.freeze_template_sha256 = None
                    self.freeze_template_recheck = self.memory_freeze is not None
                self.current_slot_key = None
                self._clear_dirty()   # whatever was unsaved went with the server

    # -- status ----------------------------------------------------------------------
    def status(self) -> dict:
        keys = set()
        try:
            keys.update(p.stem for p in self.cfg.alias_dir.glob("*.json") if not p.name.startswith("."))
        except OSError:
            pass
        with self._meta:
            keys.update(self.last_prompts)
            waiting = self.waiting
            dirty, since = self.dirty_key, self.dirty_since
            freeze_counts = dict(self.freeze_counts)
        return {
            "alias": self.cfg.alias,
            "current_slot_key": self.current_slot_key,
            "known_keys": len(keys),
            "last_warm": self.last_warm,
            "target_up": bool(self.target_up),
            "waiting": waiting,
            "save": self.cfg.save,
            "save_idle_seconds": self.cfg.save_idle_seconds,
            "dirty_key": dirty,
            "dirty_for_s": round(time.monotonic() - since, 1) if dirty else None,
            "saves": self.saves,
            "warm_on_start": self.cfg.warm_on_start,
            "memory_freeze": {"enabled": self.memory_freeze is not None, "counts": freeze_counts,
                              "template_ok": self.freeze_template_ok},
            "standing_note": self._standing_status(),
        }

    def _standing_status(self) -> dict:
        """{enabled, beings, injected}: the file loaded, how many of its beings are
        configured for this alias and resolved to a key, notes sent since start."""
        if self.standing_notes is None:
            return {"enabled": False, "beings": 0, "injected": 0}
        self._refresh_standing_notes()
        return self.standing_notes.status()

    # -- diagnostics (off by default) ------------------------------------------------
    def capture(self, path: str, body: bytes) -> None:
        if not self.cfg.capture_dir:
            return
        try:
            with self._meta:
                self._capture_n += 1
                n = self._capture_n
            tag = path.split("?", 1)[0].strip("/").replace("/", "_")
            target = Path(self.cfg.capture_dir) / f"{n:03d}-{tag}-{time.strftime('%H%M%S')}.json"
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(body)
        except Exception as e:  # noqa: BLE001
            log.debug("capture skipped: %s", type(e).__name__)


# ---------------------------------------------------------------------------
# HTTP handler
# ---------------------------------------------------------------------------

class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    @property
    def proxy(self) -> WarmProxy:
        return self.server.proxy  # type: ignore[attr-defined]

    def log_message(self, fmt, *args):  # the default writes the request line to stderr
        pass

    # -- request body -------------------------------------------------------------
    def _read_body(self) -> bytes:
        length = self.headers.get("Content-Length")
        if length:
            return self.rfile.read(int(length))
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            out = []
            while True:
                line = self.rfile.readline().strip()
                size = int(line.split(b";", 1)[0] or b"0", 16)
                if size == 0:
                    while self.rfile.readline() not in (b"\r\n", b"\n", b""):
                        pass
                    break
                out.append(self.rfile.read(size))
                self.rfile.readline()
            return b"".join(out)
        return b""

    # -- responses -----------------------------------------------------------------
    def _send_json(self, status: int, obj) -> None:
        data = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _bad_gateway(self, exc: BaseException) -> None:
        self._send_json(502, {"error": {"message": f"warm proxy: target unreachable ({type(exc).__name__})",
                                        "type": "bad_gateway", "code": 502}})

    def _forward(self, body: Optional[bytes]) -> tuple[bool, int]:
        """Forward this request to the target and relay the answer. Returns
        (target answered and the relay completed, status)."""
        cfg = self.proxy.cfg
        headers = {k: v for k, v in self.headers.items() if k.lower() not in _DROP_REQUEST_HEADERS}
        t0 = time.monotonic()
        try:
            conn, resp = self.proxy.open_target(self.command, self.path, body, headers, cfg.turn_timeout)
        except Exception as e:  # noqa: BLE001 — refused, DNS, timeout at connect: the caller hears 502
            log.warning("target unreachable method=%s path=%s error=%s", self.command, _log_path(self.path), type(e).__name__)
            self._bad_gateway(e)
            return False, 502
        status = resp.status
        ctype = resp.headers.get("Content-Type", "application/json")
        streaming = "text/event-stream" in ctype
        out = 0
        try:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            if streaming:
                self.send_header("Transfer-Encoding", "chunked")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                while True:
                    chunk = resp.read1(READ_CHUNK)
                    if not chunk:
                        break
                    out += len(chunk)
                    self.wfile.write(f"{len(chunk):X}\r\n".encode("ascii") + chunk + b"\r\n")
                    self.wfile.flush()
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            else:
                data = resp.read()
                out = len(data)
                self.send_header("Content-Length", str(out))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(data)
                    self.wfile.flush()
        except Exception as e:  # noqa: BLE001 — a broken stream cannot be repaired mid-flight
            log.warning("relay broke method=%s path=%s status=%d bytes_out=%d error=%s seconds=%.1f",
                        self.command, _log_path(self.path), status, out, type(e).__name__, time.monotonic() - t0)
            self.close_connection = True
            return False, status
        finally:
            conn.close()
        log.debug("relay method=%s path=%s status=%d bytes_in=%d bytes_out=%d seconds=%.2f",
                  self.command, _log_path(self.path), status, len(body or b""), out, time.monotonic() - t0)
        return True, status

    # -- the chat turn ----------------------------------------------------------------
    def _chat(self, raw: bytes) -> None:
        p = self.proxy
        if p.memory_freeze is None:
            key, forward = p.prepare_turn(raw)
        else:
            key, forward, body = p.queue_prompt(raw)
        p.enter_turn(key)
        try:
            if p.memory_freeze is not None:
                forward = p.commit_frozen_turn(key, forward, body)
            if p.standing_notes is not None:
                # LAST, after the prompt was remembered and persisted: the note reaches
                # the model and nothing else (not <key>.json, the freeze, or Letta).
                forward = p.apply_standing_note(key, forward)
            t0 = time.monotonic()
            try:
                p.before_forward(key)
            except Exception as e:  # noqa: BLE001
                log.warning("restore step skipped key=%s error=%s", key, type(e).__name__)
            ok, status = self._forward(forward)
            log.info("turn key=%s status=%d ok=%s prompt_bytes=%d seconds=%.1f", key, status, ok, len(forward),
                     time.monotonic() - t0)
            try:
                p.after_forward(key, ok and status == 200)
            except Exception as e:  # noqa: BLE001
                log.warning("save step skipped key=%s error=%s", key, type(e).__name__)
        finally:
            p.leave_turn()

    # -- dispatch ----------------------------------------------------------------------
    def _handle(self) -> None:
        path = self.path.split("?", 1)[0]
        if path.startswith("/warm/"):
            if path == STATUS_PATH and self.command in ("GET", "HEAD"):
                self._send_json(200, self.proxy.status())
            else:
                self._send_json(404, {"error": {"message": "not a warm proxy route", "code": 404}})
            return
        body = self._read_body() if self.command in ("POST", "PUT", "PATCH", "DELETE") else None
        if self.command == "POST" and body is not None:
            self.proxy.capture(path, body)
        if self.command == "POST" and path == CHAT_PATH:
            self._chat(body or b"")
        else:
            self._forward(body)

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = _handle


def _log_path(path: str) -> str:
    """A path for the log: no query string (a /slots filename is a key hash, but
    keep the habit — nothing after '?' is ever logged)."""
    return path.split("?", 1)[0]


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, client_address):  # never the default traceback dump
        exc = sys.exc_info()[1]
        log.warning("handler error: %s", type(exc).__name__ if exc else "unknown")


def build_server(cfg: Config) -> tuple[Server, WarmProxy]:
    # The state root and the alias dir are both private (0700); the root's own
    # parent (the operator's hearth-state tree) is left exactly as it is.
    _mkdir_private(Path(cfg.state_dir))
    _mkdir_private(cfg.alias_dir)
    proxy = WarmProxy(cfg)
    srv = Server((cfg.listen_host, cfg.listen_port), Handler)
    srv.proxy = proxy  # type: ignore[attr-defined]
    return srv, proxy


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def parse_args(argv=None) -> Config:
    ap = argparse.ArgumentParser(description="Warm proxy between Letta and one llama-server (stdlib only).")
    ap.add_argument("--listen", type=int, required=True, help="port to listen on")
    ap.add_argument("--target", type=int, required=True, help="the llama-server port")
    ap.add_argument("--alias", required=True, help="the model alias (the state subdirectory and the slot-save path)")
    ap.add_argument("--state-dir", type=Path, default=DEFAULT_STATE_DIR,
                    help=f"private state root; the target's --slot-save-path must be <state-dir>/<alias> (default {DEFAULT_STATE_DIR})")
    ap.add_argument("--host", default=DEFAULT_HOST, help=f"listen address (default {DEFAULT_HOST}, the docker bridge)")
    ap.add_argument("--target-host", default=DEFAULT_HOST, help=f"the llama-server address (default {DEFAULT_HOST})")
    ap.add_argument("--warm-on-start", action="store_true", help="restore/replay the most recent being when the target comes up")
    ap.add_argument("--no-save", action="store_true", help="never POST /slots save after a turn")
    ap.add_argument("--capture-dir", type=Path, default=None, help="DIAGNOSTICS ONLY: write every POST body here (0600)")
    ap.add_argument("--turn-timeout", type=float, default=3600.0, help="seconds without bytes before a forwarded turn is abandoned")
    ap.add_argument("--slot-timeout", type=float, default=600.0, help="seconds allowed for one save/restore")
    ap.add_argument("--health-interval", type=float, default=5.0, help="seconds between target /health polls")
    ap.add_argument("--min-free-gb", type=float, default=20.0,
                    help="skip the slot save when the state volume has less than this free (GiB; the floor is also "
                         "never below twice the last saved .bin)")
    ap.add_argument("--save-idle-seconds", type=float, default=60.0,
                    help="save the slot once its being has been quiet this long (default 60); a switch to another "
                         "being always saves first; 0 = save after every turn (stalls a tool loop by the save time)")
    ap.add_argument("--memory-freeze", action="store_true", help="opt in to anchored memory update notes (approved templates only)")
    ap.add_argument("--memory-freeze-template-sha256", action="append", default=[],
                    help="extend the approved template SHA-256 allowlist (repeatable)")
    ap.add_argument("--memory-freeze-max-notes", type=int, default=12, help="rebase above this many notes (default 12)")
    ap.add_argument("--memory-freeze-budget-chars", type=int, default=16000, help="maximum extra prompt characters (default 16000)")
    ap.add_argument("--standing-notes", type=Path, default=DEFAULT_STANDING_NOTES,
                    help=f"the Steward's standing-notes file, re-read when it changes; a missing file = off "
                         f"(default {DEFAULT_STANDING_NOTES})")
    ap.add_argument("--beings-dir", type=Path, default=DEFAULT_BEINGS_DIR,
                    help=f"where the <name>.yaml manifests the notes' being names resolve through live "
                         f"(default {DEFAULT_BEINGS_DIR})")
    ap.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    a = ap.parse_args(argv)
    if a.memory_freeze_max_notes < 0 or a.memory_freeze_budget_chars < 0:
        ap.error("memory freeze budgets must be nonnegative")
    if any(not re.fullmatch(r"[0-9a-fA-F]{64}", digest) for digest in a.memory_freeze_template_sha256):
        ap.error("memory freeze template SHA-256 must be 64 hexadecimal characters")
    logging.basicConfig(level=getattr(logging, a.log_level),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    return Config(listen_host=a.host, listen_port=a.listen, target_host=a.target_host, target_port=a.target,
                  alias=a.alias, state_dir=a.state_dir, warm_on_start=a.warm_on_start, save=not a.no_save,
                  capture_dir=a.capture_dir, turn_timeout=a.turn_timeout, slot_timeout=a.slot_timeout,
                  health_interval=a.health_interval, min_free_gb=a.min_free_gb,
                  save_idle_seconds=a.save_idle_seconds, memory_freeze=a.memory_freeze,
                  memory_freeze_max_notes=a.memory_freeze_max_notes,
                  memory_freeze_budget_chars=a.memory_freeze_budget_chars,
                  memory_freeze_template_sha256=tuple(d.lower() for d in a.memory_freeze_template_sha256),
                  standing_notes_path=a.standing_notes, beings_dir=a.beings_dir)


def main(argv=None) -> int:
    cfg = parse_args(argv)
    srv, proxy = build_server(cfg)
    proxy.start()
    log.info("warm proxy alias=%s listen=%s:%d target=%s:%d warm_on_start=%s save=%s save_idle_seconds=%g",
             cfg.alias, cfg.listen_host, cfg.listen_port, cfg.target_host, cfg.target_port,
             cfg.warm_on_start, cfg.save, cfg.save_idle_seconds)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        proxy.stop()
        srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
