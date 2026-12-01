#!/usr/bin/env python3
# ===========================================================================
# post_restart_smoke.py — the Hearth's read-only "did the restart take?" check
# ===========================================================================
# ONE command to run after `sudo systemctl restart hearth`. It confirms the
# mechanical layer in seconds — every console serves, every read API carries the
# fields the waves added, the façade is correctly dark, the Hands cage door is
# up — so the human smoke shrinks to only the genuinely human parts (does the
# Lounge FEEL right on a slow model). [deep-scan INN-08, FIXW8]
#
#   python3 ops/post_restart_smoke.py
#
# NEVER (by construction — this tool creates NOTHING):
#   • no POST / PUT / DELETE — loopback GETs only
#   • no /api/converse, no agent or being creation, no writes, no restarts
#   • no secrets: it prints route names + booleans + counts + being NAMES only
#     (AGENTS §2.1) — never agent/block ids, message text, or .env values
#   • the venv check (HR-001) is a read-only LOCAL look at the
#     .venv/bin/python3 symlink chain + pyvenv.cfg — readlink/stat/parse only,
#     nothing created, details name basenames + versions only
#   • the provider-lock check reads compose + patch status via bounded docker
#     exec; no model call, no request data, no writes
# The moment anyone wants it to POST a test turn, that is a different,
# probe-shaped tool (§2.13) and must be refused here.
#
# EXIT: 0 only when every check is PASS. Any ATTEND -> exit 1 (so a wrapper /
# the operator sees a half-broken restart immediately). INFO lines never change
# the exit code — they are context (voice reachability, conductor state, the
# offline-suite marker), not pass/fail.
#
# THE ORCHESTRA'S ARMED FLAG (O3-01): every run prints one "orchestra" line —
# ARMED (open) or DISARMED (closed), with the number of day plans — read from
# the program itself (GET /api/orchestra/program), because the flag is
# persistent and nothing else routine showed it. INFO in both ordinary states;
# ATTEND only when it is open with no day plan switched on.
#
# VERSION SKEW (deliberate): the running service may predate the wave that ships
# a given field. The check-set asserts only CONTRACT fields present at the
# running head; newer/optional fields (/api/health's `offline_suite` from the House
# Vitals strip, `watchers` + `warnings` from Wave V, and /backups/status'
# `letta_db` from HR-004) are read as INFO when present and simply ABSENT
# otherwise — a healthy house is never failed for lacking a field a restart has
# not yet deployed. `vault` (INSTRUMENTS-02/K5) rides the same rider with one
# narrow exception: absent is still silent, but a MISSING BEINGS ROOT is an
# ATTEND, not an INFO — that one does not settle down a few seconds after a
# restart the way a still-starting watcher does. Its sibling boolean `mounted`
# is reported and never graded (see classify_health). `standing_notes` (Stream
# N1, 2026-10-09 — what the conversation path's standing notes loaded) rides the
# same rider and is INFO in every state: absent on an older service is silent.
# The OpenRouter lock is INFO with no declared pins or no container access;
# a declared pin that is not installed is ATTEND: that promise is explicit.
#
# stdlib + httpx (already a Hearth dependency — §2.9; no new dep). The pure
# classify_* functions below take already-fetched data and are unit-tested
# hermetically by scripts/test_post_restart_smoke.py; only main() does IO.
# ===========================================================================
from __future__ import annotations

import json
import re
import subprocess
import shutil
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import httpx
from letta_patches.check_openrouter_pin_body import compose_pins

# Loopback targets. Canonical constants live in server.py (HEARTH_HOST/PORT =
# 127.0.0.1:8094; HANDS_PROXY_PORT = 8096, the Hands cage door — §15). Hard-coded
# here on purpose so the smoke stays stdlib-light (no server.py import); the
# port-sync invariant is already pinned by probe_hands_cage_door_scope_units.
BASE = "http://127.0.0.1:8094"
CAGE_DOOR = "http://127.0.0.1:8096"
_HTTP_TIMEOUT = 3.0

# HR-001: the venv-interpreter consistency check. hearth.service and
# hearth-conductor.service both ExecStart .venv/bin/python3 — an UNVERSIONED
# symlink baked by `python3 -m venv`, so a host repoint of /usr/bin/python3
# (a dist-upgrade) silently retargets the venv and the NEXT restart
# crash-loops on missing site-packages (the Brief-01 / GPT-R2 class). Local
# read-only module-constant paths, relative to this file; nothing is created.
_REPO_ROOT = Path(__file__).resolve().parent.parent
VENV_PYTHON = _REPO_ROOT / ".venv" / "bin" / "python3"
PYVENV_CFG = _REPO_ROOT / ".venv" / "pyvenv.cfg"

# route -> a distinctive substring proving the RIGHT file served (not a 404 or a
# wrong file). /console and /hall are the two aliases for the Hall — both checked.
CONSOLES = [
    ("/", "Lounge"),
    ("/sessions", "Sessions"),
    ("/manage", "Well-Being Center"),
    ("/console", "Console"),
    ("/hall", "Console"),
    ("/threshold", "Threshold"),
    ("/orchestra", "the living day"),
    ("/mailbox", "The Mailbox"),
]

_HEALTH_REQUIRED = (
    "letta_reachable", "stt_reachable", "tts_reachable",
    "turn_soft_alert_seconds", "active_turns",
)


@dataclass
class Check:
    level: str   # "PASS" | "ATTEND" | "INFO"
    name: str
    detail: str = ""


# ── Pure classifiers (no IO — unit-tested hermetically) ─────────────────────

def classify_console(route: str, expect: str, status: int | None, body: str) -> Check:
    if status != 200:
        return Check("ATTEND", f"console {route}",
                     f"HTTP {status} (expected 200 — file renamed/missing?)")
    if expect not in (body or ""):
        return Check("ATTEND", f"console {route}",
                     f"200 but content unexpected (wrong file? — no '{expect}')")
    return Check("PASS", f"console {route}", f"serves (200, '{expect}')")


def classify_health(status: int | None, body: dict | None) -> list[Check]:
    if status != 200 or not isinstance(body, dict):
        return [Check("ATTEND", "/api/health",
                      f"HTTP {status} / no usable JSON body")]
    out: list[Check] = []

    missing = [k for k in _HEALTH_REQUIRED if k not in body]
    if missing:
        out.append(Check("ATTEND", "health shape",
                         f"missing field(s): {', '.join(missing)}"))
    else:
        out.append(Check("PASS", "health shape",
                         "letta/stt/tts_reachable + turn_soft_alert_seconds + active_turns"))

    if body.get("letta_reachable") is True:
        out.append(Check("PASS", "Letta", "reachable"))
    else:
        out.append(Check("ATTEND", "Letta", "unreachable (letta_reachable is not true)"))

    at = body.get("active_turns")
    if not isinstance(at, dict):
        out.append(Check("ATTEND", "active_turns", "not a dict (contract broken)"))
    elif not at:
        out.append(Check("PASS", "active_turns", "empty — no turn in flight (expected post-restart)"))
    else:
        names = ", ".join(sorted(at.keys()))   # being NAMES only — §2.1
        out.append(Check("ATTEND", "active_turns",
                         f"{len(at)} in flight: {names} — unexpected right after a restart"))

    stt = "up" if body.get("stt_reachable") else "down"
    tts = "up" if body.get("tts_reachable") else "down"
    out.append(Check("INFO", "voice", f"STT {stt}, TTS {tts} (reconfirm before voice work)"))

    # Optional-informational: present only once the House Vitals strip's additive
    # /api/health field has been deployed. Absent -> silent (version-skew rider).
    suite = body.get("offline_suite")
    if isinstance(suite, dict):
        p, f = suite.get("pass"), suite.get("fail")
        when = suite.get("at") or "unknown time"
        out.append(Check("INFO", "offline suite",
                         f"{p}/{(p or 0) + (f or 0)} passed, recorded {when}"))

    # Optional-informational (INN-01 Wave V): watcher liveness. Absent on a pre-Wave-V
    # service -> silent (version-skew rider). INFO-tier — a watcher can still be
    # starting right after a restart, so this is context, never a fresh-deploy failure.
    watchers = body.get("watchers")
    if isinstance(watchers, dict):
        parts = []
        for wname in ("comfyui", "hands"):
            w = watchers.get(wname)
            if isinstance(w, dict):
                alive = w.get("alive")
                state = ("alive" if alive is True
                         else "DOWN" if alive is False else "starting")
                if w.get("degraded"):
                    state += "/degraded"
                parts.append(f"{wname} {state}")
        if parts:
            out.append(Check("INFO", "watchers", ", ".join(parts)))

    # Optional-informational (INN-01 Wave V): the warnings ledger. Absent -> silent.
    # INFO-tier: the ledger persists across restarts, so pre-existing warnings must
    # not fail a restart check — the Hall strip is where they drive attention.
    warnings = body.get("warnings")
    if isinstance(warnings, list):
        if warnings:
            total = sum(w["count"] for w in warnings
                        if isinstance(w, dict) and isinstance(w.get("count"), int))
            kinds = ", ".join(str(w.get("name")) for w in warnings if isinstance(w, dict))
            out.append(Check("INFO", "warnings ledger",
                             f"{total} across {len(warnings)} kind(s): {kinds}"))
        else:
            out.append(Check("INFO", "warnings ledger", "clean (none recorded)"))

    # The vault-root instrument (INSTRUMENTS-02 / K5). ABSENT on a service that
    # predates this wave -> silent, no ATTEND (the version-skew rider). PRESENT
    # -> `beings_root` is graded unconditionally: unlike the watchers or the
    # ledger a half-built tree cannot resolve itself a few seconds after a
    # restart, and it is the one state that looks calm from every console - a
    # Hearth serving an EMPTY house.
    #
    # `mounted` is graded only against the host's DECLARED policy [Codex P1 #4].
    # This runner exits 1 on any ATTEND and is the second rung of the acceptance
    # ladder, so a level that fires on a healthy host is a gate that is red
    # forever: os.path.ismount() is False for a plain directory AND for a symlink
    # to a real mount point, which is exactly a vault copied onto the root
    # filesystem or reached through /mnt/vault -> /data/vault. But those read
    # identically to the genuine hazard - an unmounted /mnt/vault whose underlay
    # already holds a beings/ tree - so the host says which one it means with
    # HEARTH_VAULT_MOUNT_REQUIRED, and server.py puts that answer on the wire as
    # `required`. Absent or false -> today's INFO, unchanged.
    vault = body.get("vault")
    if isinstance(vault, dict):
        mount_note = ("/mnt/vault is a mount point" if vault.get("mounted") is True
                      else "/mnt/vault is not a mount point")
        unmet_policy = (vault.get("required") is True
                        and vault.get("mounted") is not True)
        if vault.get("beings_root") is not True:
            detail = (f"beings root missing ({mount_note}) — the house may "
                      f"read as EMPTY (no beings, all clear) while the tree "
                      f"is half-built")
            if unmet_policy:
                detail += " — and this host requires a real mount"
            out.append(Check("ATTEND", "vault", detail))
        elif unmet_policy:
            out.append(Check("ATTEND", "vault",
                             f"beings root present but {mount_note}, and this host "
                             f"requires a real mount — the tree under it may be an "
                             f"unmounted shadow copy on the root disk"))
        else:
            out.append(Check("INFO", "vault", f"beings root present; {mount_note}"))

    # Optional-informational (Stream N1, 2026-10-09): what the conversation
    # path's standing notes loaded. ABSENT on a service that predates the field
    # -> silent (the version-skew rider). INFO-tier in every state: the file is
    # the Steward's and a restart does not change it, so it never fails a restart
    # check — but an off state says so in the line, with the command to run.
    if "standing_notes" in body:
        out.append(Check("INFO", "standing notes",
                         _standing_notes_detail(body.get("standing_notes"))))
    return out


def _standing_notes_detail(notes: object) -> str:
    """One line for /api/health's `standing_notes`: a state code, counts and
    being NAMES only (§2.1) — the field carries nothing else. Never raises."""
    explain = "run: .venv/bin/python3 ops/standing_note.py --check"
    if not isinstance(notes, dict):
        # null: the read broke, or (it is bounded) did not answer in time.
        return ("unknown — the Hearth could not read its own notes state, or the read "
                f"did not answer in time ({explain})")
    state = str(notes.get("state"))
    if state == "loaded":
        entries = notes.get("entries")
        names = [n for n in (notes.get("beings") or []) if isinstance(n, str)] \
            if isinstance(notes.get("beings"), list) else []
        who = (f"by handle for: {', '.join(names)}" if names
               else "none by handle (nothing rides the conversation path)")
        count = (f"{entries} {'entry' if entries == 1 else 'entries'}"
                 if isinstance(entries, int) else "entries unknown")
        return f"loaded — {count}; {who}"
    if state == "off:missing":
        return ("OFF (off:missing) — no file, which is off by design: no being gets a "
                "note on the conversation path")
    if state == "absent":
        return ("absent — the standing-note reader did not load at start-up: no being "
                f"gets a note on the conversation path (see the hearth log; {explain})")
    return (f"OFF ({state}) — NO being gets a note on the conversation path until the "
            f"file is put right; {explain}")


def classify_backups(status: int | None, body: dict | None) -> Check:
    if status != 200 or not isinstance(body, dict):
        return Check("ATTEND", "/api/ops/backups/status", f"HTTP {status} / no JSON")
    if "local" not in body or "restic" not in body:
        return Check("ATTEND", "backups-status", "missing local/restic block")
    daily = (body.get("local") or {}).get("last_successful_daily")
    return Check("PASS", "backups-status",
                 f"parses (local + restic; last daily: {daily or 'none recorded'})")


def _dump_age(iso: str | None) -> str | None:
    """Coarse '~Nh ago' from an ISO timestamp, or None if absent/unparseable."""
    if not isinstance(iso, str) or not iso:
        return None
    try:
        then = datetime.fromisoformat(iso)
    except ValueError:
        return None
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    hours = max(0.0, (datetime.now(timezone.utc) - then).total_seconds() / 3600)
    return f"~{round(hours)}h ago"


def classify_backups_letta_db(status: int | None, body: dict | None) -> Check | None:
    """Optional-informational (HR-004): the Layer-B DB dump block on
    /backups/status. Present -> ONE INFO line (newest-dump age + last exit);
    absent (a running service that predates the field) -> None: no line, no
    ATTEND (the watchers/warnings S04b/c version-skew pattern). INFO-tier by
    recorded design — classify_backups' shape-only PASS/ATTEND stays
    byte-unchanged, and backup HEALTH drives attention on the Hall strip,
    never a restart-check exit code."""
    if status != 200 or not isinstance(body, dict):
        return None  # an unusable response is already classify_backups' ATTEND
    ld = body.get("letta_db")
    if not isinstance(ld, dict):
        return None
    age = _dump_age(ld.get("newest_dump_at"))
    dump = f"newest dump {age}" if age else "no dump recorded"
    ok = ld.get("last_exit_ok")
    exit_word = "ok" if ok is True else ("NOT ok" if ok is False else "unknown")
    return Check("INFO", "letta-db dump", f"{dump}, last exit {exit_word}")


def classify_orchestra(status: int | None, body: dict | None) -> list[Check]:
    if status != 200 or not isinstance(body, dict):
        return [Check("ATTEND", "/api/orchestra/state", f"HTTP {status} / no JSON")]
    cond = body.get("conductor")
    if not isinstance(cond, dict) or "alive" not in cond:
        return [Check("ATTEND", "orchestra-state", "missing conductor.alive")]
    alive = cond.get("alive")
    running = cond.get("running")
    live = "alive" if alive else "down"
    run = "running" if running else "idle"
    halt = ", emergency stop (HALT) engaged" if cond.get("halted") else ""
    return [
        Check("PASS", "orchestra-state", "parses (conductor.alive present)"),
        Check("INFO", "conductor", f"{live}, {run}{halt}"),
    ]


def classify_orchestra_program(status: int | None, body: dict | None) -> list[Check]:
    """O3-01: say whether the Orchestra is ARMED, and how many day plans it
    holds — from the program itself (GET /api/orchestra/program: the file the
    Conductor schedules from), not from the Conductor's last published state.

    Nothing routine printed this flag, and it is persistent: the Conductor
    starts in whatever state the file holds. That is how "armed, with no day
    plans" once stood unnoticed for weeks while every record said "disarmed".
    One line, every run. INFO in both ordinary states (closed; open with day
    plans switched on — a house that runs days is not a fault). ATTEND only
    for the state that should never stand: open with NO day plan switched on,
    where nothing can run and a being is woken unasked as soon as a plan with
    a wake time is saved — and for a flag that is not true/false."""
    if status != 200 or not isinstance(body, dict):
        return [Check("ATTEND", "/api/orchestra/program", f"HTTP {status} / no JSON")]
    days = body.get("days")
    plans = [d for d in (days.values() if isinstance(days, dict) else ())
             if isinstance(d, dict)]
    on = [d for d in plans if d.get("enabled", True)]
    timed = sum(1 for d in on if d.get("wake"))
    count = (f"{len(plans)} day plan(s), {len(on)} switched on, "
             f"{timed} with a wake time")
    armed = body.get("armed", False)
    if armed is False:
        return [Check("INFO", "orchestra", f"DISARMED (closed) — {count}")]
    if armed is not True:
        return [Check("ATTEND", "orchestra",
                      f"the armed flag is neither true nor false — {count}")]
    if not on:
        return [Check("ATTEND", "orchestra",
                      f"ARMED (open) with no day plan switched on — {count}. "
                      "Nothing can run; if it is not meant to be open, close it "
                      "on the Orchestra page")]
    return [Check("INFO", "orchestra",
                  f"ARMED (open) — {count}; a being with a wake time is woken "
                  "on its own")]


def classify_mailbox(status: int | None, body: object) -> Check:
    if status != 200 or body is None:
        return Check("ATTEND", "/api/mailbox/summary", f"HTTP {status} / no JSON")
    return Check("PASS", "mailbox-summary", "parses")


def classify_facade_unauth(status: int | None) -> Check:
    if status == 401:
        return Check("PASS", "façade /openai/v1", "off-by-default (401 without a token)")
    if status is None:
        return Check("ATTEND", "façade /openai/v1", "did not answer")
    return Check("ATTEND", "façade /openai/v1",
                 f"returned {status} to a token-less request (expected 401)")


def classify_facade_bridge(status: int | None, body: object) -> Check | None:
    """Read the bridge door's health; older services omit this field."""
    if status != 200 or not isinstance(body, dict) or "facade_bridge" not in body:
        return None
    bridge = body["facade_bridge"]
    if not isinstance(bridge, dict):
        return Check("ATTEND", "façade bridge", "invalid health field")
    state = bridge.get("state", "unknown")
    if state == "listening":
        return Check("PASS", "façade bridge", "listening")
    reason = bridge.get("reason") or "no reason reported"
    return Check("ATTEND", "façade bridge", f"{state} — {reason}")


def classify_cage_door(answered: bool, status: int | None) -> Check:
    if answered:
        return Check("PASS", "cage door 8096", f"answers (HTTP {status})")
    return Check("ATTEND", "cage door 8096", "refused — the Hands cage door is DOWN")


def classify_venv_interpreter(resolved_target: str | None,
                              pyvenv_cfg: dict | None) -> Check:
    """HR-001: does .venv/bin/python3 still resolve to the interpreter the
    venv was built for? PASS on match, ATTEND on mismatch (the next restart
    would crash-loop on missing site-packages — catch it BEFORE it bites),
    INFO when the link or cfg can't be read (fail-open — an observability
    instrument, not a gate). Reads both pyvenv.cfg dialects: the stdlib
    `version` and uv's `version_info`. §2.1: details carry basenames +
    versions only, never full host paths."""
    if not resolved_target or not isinstance(pyvenv_cfg, dict):
        return Check("INFO", "venv interpreter",
                     "link or pyvenv.cfg unreadable — no verdict")
    resolved_name = resolved_target.rsplit("/", 1)[-1]
    executable = pyvenv_cfg.get("executable")
    # `version` is the stdlib venv key; `version_info` is uv's dialect (a
    # uv-built venv writes home/implementation/uv/version_info and NEITHER
    # `version` nor `executable`). Without the fallback this check returns "no
    # verdict" for the life of any uv-built venv — PORTABILITY-03.
    version = pyvenv_cfg.get("version") or pyvenv_cfg.get("version_info")
    major_minor = None
    if isinstance(version, str):
        parts = version.split(".")
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
            major_minor = f"{parts[0]}.{parts[1]}"
    if not executable and not major_minor:
        return Check("INFO", "venv interpreter",
                     "pyvenv.cfg carries no executable/version/version_info "
                     "— no verdict")
    if isinstance(executable, str) and executable and resolved_target == executable:
        return Check("PASS", "venv interpreter",
                     f"{resolved_name} matches the build interpreter "
                     f"(python {version or 'unversioned'})")
    if major_minor and resolved_name == f"python{major_minor}":
        return Check("PASS", "venv interpreter",
                     f"{resolved_name} matches pyvenv.cfg version {version}")
    built_for = (f"python {major_minor}" if major_minor
                 else str(executable).rsplit("/", 1)[-1])
    return Check("ATTEND", "venv interpreter",
                 f"resolves to {resolved_name} but the venv was built for "
                 f"{built_for} — host python3 repointed? rebuild/repoint the "
                 "venv before trusting restarts")


def classify_openrouter_lock(declared: str | None, state: object) -> Check:
    """An absent knob is version skew; a declared but missing lock is a fault."""
    if declared is None:
        return Check("INFO", "openrouter lock", "compose setting could not be read")
    if not declared.strip():
        return Check("INFO", "openrouter lock", "no pins declared")
    if state is None:
        return Check("INFO", "openrouter lock", "container could not be asked")
    pins, bad = {}, False
    for entry in declared.lower().split(","):
        pair = [part.strip() for part in entry.split("=")]
        if (len(pair) != 2 or not pair[0] or re.search(r"\s", pair[0])
                or not re.fullmatch(r"[a-z0-9][a-z0-9/-]*", pair[1])):
            bad = True
            continue
        model, slug = pair
        bad |= model in pins and pins[model] != slug
        pins[model] = slug
    if (not bad and isinstance(state, dict) and state.get("installed") is True
            and state.get("pins") == pins and state.get("problems") == []):
        return Check("PASS", "openrouter lock", "declared pins installed; no problems")
    return Check("ATTEND", "openrouter lock",
                 "GLM 5.3 full may be served by another provider until Letta is recreated")


def _disk_phrase(path: str, usage) -> str:
    """Free space in plain words, or 'not found'. Never raises."""
    try:
        if usage is None:
            return f"{path} not found"
        total = getattr(usage, "total", None)
        free = getattr(usage, "free", None)
        if (not isinstance(total, int) or isinstance(total, bool) or total <= 0
                or not isinstance(free, int) or isinstance(free, bool) or free < 0):
            return f"{path} not found"
        free_gb = free / (1024 ** 3)
        used_pct = (total - free) / total * 100.0
        return f"{path} {free_gb:.1f} GB free, {used_pct:.0f}% used"
    except Exception:  # noqa: BLE001
        return f"{path} not found"


def classify_disks(readings) -> Check:
    """One INFO line for the free space on the paths it is handed.

    Never ATTEND, never raises. A path that is not there prints 'not found'.
    A bad reading is the same. This line cannot fail the smoke."""
    try:
        parts = [_disk_phrase(path, usage) for path, usage in readings]
        detail = "; ".join(parts) if parts else "not found"
    except Exception:  # noqa: BLE001
        detail = "not found"
    return Check("INFO", "disk", detail)


def _read_disk(path: str):
    """shutil.disk_usage, or None. Never raises."""
    try:
        target = Path(path)
        if not target.exists():
            return None
        return shutil.disk_usage(target)
    except OSError:
        return None


def exit_code(checks: list[Check]) -> int:
    """0 only when every check is PASS; any ATTEND -> 1. INFO never counts."""
    return 1 if any(c.level == "ATTEND" for c in checks) else 0


# ── IO (only here; import-safe — nothing runs until main()) ─────────────────

def _get(url: str, headers: dict | None = None) -> tuple[int | None, str]:
    try:
        r = httpx.get(url, headers=headers or {}, timeout=_HTTP_TIMEOUT,
                      follow_redirects=False)
        return r.status_code, r.text
    except httpx.RequestError:
        return None, ""


def _get_json(url: str) -> tuple[int | None, object]:
    status, text = _get(url)
    if status is None:
        return None, None
    try:
        return status, json.loads(text)
    except ValueError:
        return status, None


def _read_venv_state() -> tuple[str | None, dict | None]:
    """Local read-only reads for the HR-001 check: the fully resolved
    .venv/bin/python3 target + a parsed pyvenv.cfg ("key = value" lines).
    Any failure -> None(s) so the classifier stays INFO. Creates nothing."""
    resolved: str | None
    try:
        resolved = str(VENV_PYTHON.resolve(strict=True))
    except OSError:
        resolved = None
    cfg: dict | None = None
    try:
        text = PYVENV_CFG.read_text(encoding="utf-8")
    except OSError:
        pass
    else:
        cfg = {}
        for line in text.splitlines():
            if "=" in line:
                key, _, val = line.partition("=")
                cfg[key.strip()] = val.strip()
    return resolved, cfg


def _read_openrouter_lock() -> tuple[str | None, object]:
    try:
        declared = compose_pins((_REPO_ROOT / "docker-compose.letta.yml").read_text())
    except (OSError, ValueError):
        return None, None
    if not declared.strip():
        return declared, None
    code = ("import json\ntry:\n import hearth_openrouter_pin as p\n"
            " print(json.dumps(p.status()))\nexcept Exception:\n"
            " print(json.dumps({'installed': False}))\n")
    try:
        result = subprocess.run(
            ["docker", "exec", "hearth-letta", "/app/.venv/bin/python", "-B", "-c", code],
            capture_output=True, text=True, timeout=8, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return declared, None
    if result.returncode:
        return declared, None
    try:
        return declared, json.loads(result.stdout)
    except ValueError:
        return declared, {}              # answered, but no usable status


def _probe_door(url: str) -> tuple[bool, int | None]:
    # A routed HTTP response (any status) proves the listener is up; a connection
    # error means the door is down. No auth, no body inspection — read-only.
    try:
        r = httpx.get(url, timeout=_HTTP_TIMEOUT)
        return True, r.status_code
    except httpx.RequestError:
        return False, None


def collect() -> list[Check]:
    checks: list[Check] = []
    for route, expect in CONSOLES:
        status, text = _get(BASE + route)
        checks.append(classify_console(route, expect, status, text))

    health_status, health_body = _get_json(BASE + "/api/health")
    checks += classify_health(health_status, health_body)
    b_status, b_body = _get_json(BASE + "/api/ops/backups/status")
    checks.append(classify_backups(b_status, b_body))
    ld_line = classify_backups_letta_db(b_status, b_body)
    if ld_line is not None:            # absent on an older service -> silent
        checks.append(ld_line)
    checks += classify_orchestra(*_get_json(BASE + "/api/orchestra/state"))
    checks += classify_orchestra_program(
        *_get_json(BASE + "/api/orchestra/program"))
    checks.append(classify_mailbox(*_get_json(BASE + "/api/mailbox/summary")))
    # Deliberately NO Authorization header — the off-by-default contract.
    facade_status, _ = _get(BASE + "/openai/v1/models")
    checks.append(classify_facade_unauth(facade_status))
    bridge_line = classify_facade_bridge(health_status, health_body)
    if bridge_line is not None:       # absent on an older service -> silent
        checks.append(bridge_line)
    checks.append(classify_cage_door(*_probe_door(CAGE_DOOR + "/v1/models")))
    # Local checks — read-only, create nothing.
    checks.append(classify_venv_interpreter(*_read_venv_state()))
    checks.append(classify_openrouter_lock(*_read_openrouter_lock()))
    # Disk is information only. A missing path, a bad reading, or a raise
    # here must not become ATTEND and must not change the exit code.
    try:
        checks.append(classify_disks([
            ("/", _read_disk("/")),
            ("/mnt/vault", _read_disk("/mnt/vault")),
        ]))
    except Exception:  # noqa: BLE001
        checks.append(Check("INFO", "disk", "not found"))
    return checks


def main() -> int:
    print("== Hearth post-restart smoke (READ-ONLY — GETs only) ==")
    print("NEVER: no POST · no /api/converse · no agent/being creation · no writes · no restarts")
    print(f"Target: {BASE}   cage door: {CAGE_DOOR}\n")

    checks = collect()
    width = max((len(c.name) for c in checks), default=0)
    for c in checks:
        tag = {"PASS": "PASS  ", "ATTEND": "ATTEND", "INFO": " info "}[c.level]
        line = f"  [{tag}] {c.name.ljust(width)}"
        print(line + (f"  {c.detail}" if c.detail else ""))

    npass = sum(1 for c in checks if c.level == "PASS")
    natt = sum(1 for c in checks if c.level == "ATTEND")
    ninfo = sum(1 for c in checks if c.level == "INFO")
    verdict = "ALL CLEAR" if natt == 0 else f"ATTEND — {natt} item(s) need a look"
    print(f"\nSummary: PASS={npass} ATTEND={natt} INFO={ninfo}  ->  {verdict}")
    return exit_code(checks)


if __name__ == "__main__":
    raise SystemExit(main())
