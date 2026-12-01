#!/usr/bin/env python3
"""Restore-proof restore helper (MUTATING — Phase 2, post-approval only).

Imports a preserved .af WITHOUT a copy suffix, rebuilds the probe's Hearth
scaffold/manifests by reusing probe_lifecycle's own builders (the new agent_id
injected, never hand-written YAML), recreates room dirs, restores Memory/Chamber
files from the restore-proof copy, and re-applies large_input_policy via the
real gated route.

Per-probe TOOLS: trusts the .af's serialized tool copies (name preserved ->
the per-probe tools' baked vault paths stay authentic against the rebuilt
same-name scaffold). Fallback (if D4 shows the name is NOT carried, or a
post-restore tool write misses the rebuilt dirs): re-register via the register_*
modules. See the preserve->restore design notes.

Orphan-safe: every step AFTER the import runs under a guard. On any post-import
failure the run tears down ONLY what THIS run created — the imported agent plus
the scaffold/manifest paths that _assert_clean proved did not exist beforehand —
then exits non-zero, so a half-failed restore never leaves an orphan that
_assert_clean would later refuse to overwrite.

Redaction: the new agent_id is used internally only — never printed, never
logged. Output is counts/booleans only.
"""
from __future__ import annotations

import argparse
from letta_writes import one_shot_client
import hashlib
import json
import os
import re
import shutil
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from letta_client import Letta

import atexit
import file_lock  # per-manifest RMW lock (GPT-NEW-005)
import being_config  # R2-001: the per-being lifecycle lock
import probe_lifecycle  # scripts/ on sys.path; scaffold-only builders reused

REPO_ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = REPO_ROOT / ".env.letta"
BEINGS_ROOT = Path("/mnt/vault/beings")
PROBES_ROOT = Path("/mnt/vault/probes")
EXTRA_ROOMS = ("Chamber", "Lattice", "Images")
SCAFFOLD_MODE = 0o775  # mirrors provisioner.SCAFFOLD_MODE
PROBE_NAME_RE = re.compile(r"hearth-probe-[a-z0-9-]+\Z")
_CHUNK = 65536
# GPT-NEW-016: every supported large-input policy mode — mirrors the authoritative
# validator `manage_router._INPUT_POLICY_MODES` and `restore_proof_capture`. The
# restore must accept + re-apply EACH (route_to_file is the shipping default), and
# a requested-but-failed re-apply is a fail-closed INCOMPLETE (never a silent pass).
INPUT_POLICY_MODES = ("allow", "block", "route_to_file")


class RestoreError(Exception):
    """Raised for any post-import failure so the rollback path runs (instead of
    a bare sys.exit, which would skip teardown and leave an orphan)."""


def die(msg: str) -> None:
    print(f"ERROR: {msg}", file=sys.stderr)
    sys.exit(2)


def load_env() -> dict[str, str]:
    if not ENV_FILE.is_file():
        die(f"missing {ENV_FILE}")
    env: dict[str, str] = {}
    for raw in ENV_FILE.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def _sha_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for chunk in iter(lambda: fh.read(_CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


def _extract_id(imported) -> str | None:
    ids = getattr(imported, "agent_ids", None)
    if ids:
        return ids[0]
    nested = getattr(imported, "agent", None)
    if nested is not None and getattr(nested, "id", None):
        return nested.id
    return getattr(imported, "id", None) or getattr(imported, "agent_id", None)


def _assert_clean(client, name: str) -> None:
    """Refuse to run unless the slot is empty. Establishes the invariant the
    rollback relies on: any of these paths existing AFTER this point was created
    by THIS run, so teardown can remove them safely."""
    if (PROBES_ROOT / f"{name}.yaml").exists():
        die(f"refusing: probe manifest already exists for {name}")
    if (BEINGS_ROOT / f"{name}.yaml").exists() or (BEINGS_ROOT / name).exists():
        die(f"refusing: being scaffold already exists for {name}")
    if list(client.agents.list(name=name)):
        die(f"refusing: a live Letta agent named {name} already exists")


def _guarded_rmtree_being(name: str) -> None:
    """Recursively remove beings/<name>/ with the same path safety probe_lifecycle
    uses: not a symlink, resolved parent == BEINGS_ROOT, resolved name == name."""
    being_dir = BEINGS_ROOT / name
    if being_dir.is_symlink() or not being_dir.exists():
        return
    resolved = being_dir.resolve()
    if resolved.parent != BEINGS_ROOT.resolve() or resolved.name != name:
        return
    if resolved.is_dir():
        shutil.rmtree(resolved)


def _rollback(client, name: str, new_id: str | None) -> list[str]:
    """Tear down ONLY this run's artifacts. Best-effort; returns error labels."""
    errors: list[str] = []
    # 1. imported agent (name carries 'probe' by construction).
    if new_id and "probe" in name:
        try:
            client.agents.delete(agent_id=new_id)
        except Exception as exc:
            errors.append(f"agent delete: {type(exc).__name__}")
    # 2. probe manifest (only this run could have written it post-_assert_clean).
    mp = PROBES_ROOT / f"{name}.yaml"
    try:
        with file_lock.locked_file(mp, strict=True):     # R2-004: fail-closed unlink
            if mp.is_file():
                mp.unlink()
    except (OSError, file_lock.LockUnavailable) as exc:
        errors.append(f"manifest unlink: {type(exc).__name__}")
    # 3. being scaffold YAML.
    sp = BEINGS_ROOT / f"{name}.yaml"
    try:
        with file_lock.locked_file(sp, strict=True):     # R2-004: fail-closed unlink
            if sp.is_file():
                sp.unlink()
    except (OSError, file_lock.LockUnavailable) as exc:
        errors.append(f"scaffold yaml unlink: {type(exc).__name__}")
    # 4. being dir tree (entirely this-run-created per the _assert_clean invariant).
    try:
        _guarded_rmtree_being(name)
    except OSError as exc:
        errors.append(f"being dir rmtree: {type(exc).__name__}")
    return errors


def _restore_rooms(name: str, rooms_src: Path) -> int:
    being_dir = BEINGS_ROOT / name
    restored = 0
    for sub in ("Memory", "Chamber"):
        s = rooms_src / sub
        if not s.is_dir():
            continue
        dest_root = (being_dir / sub).resolve()
        # Recurse (mirror _room_files' os.walk): recreate nested subdirs and copy
        # nested files (Memory/inbox/, nested Chamber). Skip symlinks (never
        # recreate an escaping link) and confine every resolved destination to
        # the room.
        for root, _dirs, files in os.walk(s):
            for fn in files:
                p = Path(root) / fn
                if p.is_symlink() or not p.is_file():
                    continue
                rel = p.relative_to(s)
                dst = dest_root / rel
                try:
                    dst.resolve().relative_to(dest_root)
                except ValueError:
                    raise RestoreError(f"room-file escapes {sub}: {rel}")
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(p, dst)
                if _sha_file(p) != _sha_file(dst):
                    raise RestoreError(f"room-file integrity mismatch: {sub}/{rel}")
                restored += 1
    return restored


def _threshold_arg(v: str):
    """argparse type for --policy-threshold: a positive int, or the literal
    'inherit' (R2-010 — a captured threshold:null is a valid inherited state
    and must round-trip; it maps to null on the wire)."""
    if v == "inherit":
        return "inherit"
    n = int(v)
    if n <= 0:
        raise argparse.ArgumentTypeError("threshold must be a positive int "
                                         "or 'inherit'")
    return n


def _policy_restore_incomplete(requested_mode, policy_applied) -> bool:
    """GPT-NEW-016 fail-closed verdict: a policy restore that was REQUESTED
    (requested_mode set) but did NOT succeed (policy_applied is not True — an
    exception, a non-200, or never attempted) makes the whole restore INCOMPLETE.
    Same honesty as GPT-NEW-009/010/014: never report a pass while an explicit
    policy intent (mode + threshold) is silently lost."""
    return bool(requested_mode) and policy_applied is not True


def _reapply_policy(name: str, mode: str, threshold, base_url: str) -> bool:
    """POST the gated large-input-policy apply; True ONLY when the route says
    the policy actually took. R2-010: the route DELIBERATELY returns HTTP 200
    with applied:false / manifest_recorded:false on a soft write failure, so
    the status code is not the verdict — the body's `applied` (itself the
    route's read-back-derived truth) is. A 200 whose body cannot confirm
    `applied` is NOT a success."""
    body = json.dumps({
        "confirm_name": name,
        "confirm_phrase": f"INPUT POLICY {name}",
        "mode": mode,
        "threshold": threshold,
    }).encode("utf-8")
    url = (f"{base_url.rstrip('/')}"
           f"/api/manage/agents/{name}/large-input-policy/apply")
    req = urllib.request.Request(url, data=body, method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        if getattr(r, "status", 200) != 200:
            return False
        try:
            data = json.loads(r.read().decode("utf-8"))
        except (ValueError, OSError):
            return False
        return isinstance(data, dict) and data.get("applied") is True


def _verify_config(name: str, base_url: str) -> dict | None:
    url = f"{base_url.rstrip('/')}/api/manage/agents/{name}/config"
    try:
        with urllib.request.urlopen(url, timeout=30) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return None


def main() -> int:
    ap = argparse.ArgumentParser(description="restore-proof restore (mutating)")
    ap.add_argument("--af-file", required=True, help="restore-proof .af path")
    ap.add_argument("--name", required=True)
    ap.add_argument("--rooms-src", default=None,
                    help="dir holding preserved Memory/ and Chamber/ subdirs")
    ap.add_argument("--category", required=True,
                    choices=["api-behavior", "payload", "smoke"])
    ap.add_argument("--purpose", required=True)
    ap.add_argument("--ttl-hours", type=int, default=168)
    ap.add_argument("--max-turns", type=int, default=20)
    ap.add_argument("--policy-mode", default=None,
                    choices=list(INPUT_POLICY_MODES))    # GPT-NEW-016: incl. route_to_file
    ap.add_argument("--policy-threshold", type=_threshold_arg, default=None,
                    help="positive int, or 'inherit' to restore a captured "
                         "null threshold (the window-derived default) — R2-010")
    ap.add_argument("--hearth-base-url", default="http://127.0.0.1:8094")
    args = ap.parse_args()

    name = args.name.strip()
    if not PROBE_NAME_RE.match(name):
        die("name must match hearth-probe-[a-z0-9-]+")
    af = Path(args.af_file)
    if not af.is_file():
        die(f"af-file not found: {af}")
    if args.policy_mode and args.policy_threshold is None:
        # Explicit intent stays required — but a captured threshold:null is a
        # VALID state (inherit the window-derived default), restorable as the
        # literal 'inherit' (R2-010; capture preserves null, the route accepts
        # null, only this gate used to reject it).
        die("--policy-threshold is required when --policy-mode is set "
            "(use 'inherit' to restore a captured null threshold)")

    # R2-001: hold the per-being lifecycle lock across the WHOLE restore-proof
    # (create -> restore -> verify -> teardown), so a concurrent creator/destroyer
    # of this name can't interleave. This is a one-shot CLI, so the lock is held to
    # process exit and released via atexit on ANY exit (return, die/SystemExit,
    # error) — no partial teardown escapes it. CLI only, never an async handler.
    try:
        _life_lock = being_config.lifecycle_lock(name, BEINGS_ROOT)
        _life_lock.__enter__()
    except being_config.LockUnavailable:
        die(f"refusing: another creator or destroyer is working on {name} "
            "— try again")
    atexit.register(_life_lock.__exit__, None, None, None)

    env = load_env()
    client = Letta(base_url=env.get("LETTA_BASE_URL", "http://127.0.0.1:8283"),
                   api_key=env["LETTA_SERVER_PASSWORD"])

    # 0. precondition: post-delete clean slate (also the rollback invariant).
    _assert_clean(client, name)

    # 1. import WITHOUT copy suffix; capture new id internally only. A failure
    #    here may still have created an agent we can't id by return value, so we
    #    fall back to a name lookup before giving up.
    new_id: str | None = None
    try:
        with open(af, "rb") as f:
            imported = one_shot_client(client).agents.import_file(file=f, append_copy_suffix=False)
        new_id = _extract_id(imported)
    except Exception as exc:
        # Best-effort: an agent may have been created despite the raise.
        try:
            found = list(client.agents.list(name=name))
            if found and "probe" in name:
                client.agents.delete(agent_id=getattr(found[0], "id"))
        except Exception:
            pass
        die(f"import_file failed: {type(exc).__name__}")
    if not new_id:
        # Imported but unidentifiable — try to find + remove by name, then fail.
        try:
            found = list(client.agents.list(name=name))
            if found and "probe" in name:
                client.agents.delete(agent_id=getattr(found[0], "id"))
        except Exception:
            pass
        die("could not extract imported agent id")

    # 2..N — everything post-import is orphan-safe.
    try:
        # 2. ensure the live name matches (fallback rename; safe — slot is clean).
        agent = client.agents.retrieve(agent_id=new_id)
        if getattr(agent, "name", None) != name:
            client.agents.update(agent_id=new_id, name=name)
            if getattr(client.agents.retrieve(agent_id=new_id), "name", None) != name:
                raise RestoreError("imported name could not be set to target name")

        # 3. being scaffold (Memory + beings/<name>.yaml status:probe) via the
        #    REAL builder — agent_id injected, never hand-written YAML.
        try:
            probe_lifecycle._create_probe_scaffold(name, new_id)
        except SystemExit as exc:
            raise RestoreError(f"scaffold rebuild failed: {exc}")

        # 4. remaining room dirs (provisioner convention; 0o775).
        being_dir = BEINGS_ROOT / name
        for sub in EXTRA_ROOMS:
            d = being_dir / sub
            if not d.exists():
                d.mkdir(parents=False)
                try:
                    d.chmod(SCAFFOLD_MODE)
                except OSError:
                    pass
        q = being_dir / "Images" / ".queue"
        if not q.exists():
            q.mkdir(parents=False)
            try:
                q.chmod(SCAFFOLD_MODE)
            except OSError:
                pass

        # 5. restore preserved Memory/Chamber files (sha256-verified copy).
        restored_files = 0
        if args.rooms_src:
            restored_files = _restore_rooms(name, Path(args.rooms_src))

        # 6. probe manifest via the REAL writer (not hand-written).
        now = datetime.now(timezone.utc)
        manifest = {
            "name": name, "category": args.category, "purpose": args.purpose,
            "agent_id": new_id,                       # injected; never printed
            "created_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "expires_at": (now + timedelta(hours=args.ttl_hours)).strftime(
                "%Y-%m-%dT%H:%M:%SZ"),
            "status": "live", "turn_count": 0, "max_turns": args.max_turns,
        }
        probe_lifecycle.write_manifest(PROBES_ROOT / f"{name}.yaml", manifest)
        probe_lifecycle.log_action("register", name, "restore-proof rebuild")

        # 7. re-apply large_input_policy via the REAL gated route (non-fatal).
        policy_applied = None
        if args.policy_mode:
            try:
                policy_applied = _reapply_policy(
                    name, args.policy_mode,
                    (None if args.policy_threshold == "inherit"
                     else args.policy_threshold),
                    args.hearth_base_url)
            except Exception as exc:
                policy_applied = False
                print(f"  warning: policy re-apply failed ({type(exc).__name__})",
                      file=sys.stderr)

    except Exception as exc:
        errs = _rollback(client, name, new_id)
        print(f"ERROR: restore failed post-import ({type(exc).__name__}); "
              f"rolled back this run's artifacts", file=sys.stderr)
        if errs:
            print(f"  rollback issues: {', '.join(errs)}", file=sys.stderr)
        return 1

    # 8. redacted verify via /config (no id printed) — outside the rollback
    #    guard: the entity is fully rebuilt; a read failure here is informational.
    cfg = _verify_config(name, args.hearth_base_url)
    print("restore complete (redacted):")
    if cfg is not None:
        print(f"  live_state:           {cfg.get('live_state')}")
        print(f"  block_count:          {cfg.get('block_count')}")
        print(f"  tool_count:           {cfg.get('tool_count')}")
        print(f"  persisted_msg_count:  {cfg.get('persisted_message_count')}")
    else:
        print("  (post-restore /config read unavailable)")
    print(f"  room_files_restored:  {restored_files}")
    print(f"  policy_reapplied:     {policy_applied}")
    # GPT-NEW-016 fail-closed: a REQUESTED large_input_policy that did not restore
    # makes the restore INCOMPLETE (nonzero). The entity is rebuilt and kept for
    # inspection — only the post-rebuild policy step failed — but the proof must
    # never read PASS while the explicit policy intent (mode + threshold) is lost.
    if _policy_restore_incomplete(args.policy_mode, policy_applied):
        print("  ERROR: requested large_input_policy was NOT restored — restore "
              "INCOMPLETE (policy intent lost)", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
