#!/usr/bin/env python3
"""P3.6 — Probe lifecycle management tool.

Subcommands:
    list        List registered probes in /mnt/vault/probes/.
    register    Register a new probe (creates a YAML manifest).
    delete      Fully remove a probe: delete the Letta agent, scaffold,
                per-probe tools, manifest, artifact dir, and the per-being
                Orchestra artifacts under /mnt/vault/orchestra/ (ledger,
                runlogs, lease, floor, pause). REPORTS — never deletes — any
                shared Community Space contributions. Auto-quarantines
                instead when live state contradicts the manifest. For a probe
                already marked deleted/quarantined whose agent is gone, cleans
                the leftover residue. Pass --dry-run to preview the plan (or
                the quarantine/abort reason) without changing anything.
    quarantine  Manually mark a probe 'quarantined' so it is excluded
                from further lifecycle operations until Steward review.
    doctor      Read-only audit. Cross-checks probe manifests against
                live Letta state, on-disk artifacts/scaffolds, and the
                global tool registry, then prints a report and exits.
                Never deletes, deregisters, modifies, or writes anything.
    cleanup     Plan (and with --commit, perform) deregistration of
                orphaned per-probe tools; also reports disk residue.
                Dry-run by default. --commit prompts for YES and refuses
                any tool attached to a live agent. --ident scopes to one
                ident.

Probes live as YAML manifests in /mnt/vault/probes/<name>.yaml. Optional
per-probe artifacts (e.g. an exported transcript.md / usage_summary.txt)
live inside /mnt/vault/probes/<name>/ while the probe exists. delete is the
only subcommand that issues a destructive Letta call, and it means full
removal: agent, scaffold, per-probe tools, manifest, artifact dir, and the
per-being Orchestra artifacts under /mnt/vault/orchestra/ — no tombstone, no
deletion record. Shared Community Space contributions are REPORTED, never
auto-deleted: the board is append-only and the create-only file areas record
no per-being authorship, so they are reviewed by hand.

Usage:
    .venv/bin/python scripts/probe_lifecycle.py list [--show-ids]
    .venv/bin/python scripts/probe_lifecycle.py register \\
        --name hearth-probe-<slug> \\
        --category {api-behavior|payload|smoke} \\
        --purpose "<text>" \\
        [--ttl-hours N]
    .venv/bin/python scripts/probe_lifecycle.py delete \\
        --name hearth-probe-<slug> [--force] [--dry-run]
    .venv/bin/python scripts/probe_lifecycle.py quarantine \\
        --name hearth-probe-<slug> --reason "<text>"
    .venv/bin/python scripts/probe_lifecycle.py doctor
    .venv/bin/python scripts/probe_lifecycle.py cleanup \\
        [--commit] [--ident hearth-probe-<slug>]

Safety:
    - Reads LETTA_BASE_URL and LETTA_SERVER_PASSWORD from .env.letta
      (never printed).
    - Writes only inside /mnt/vault/probes/.
    - Refuses to call client.agents.delete on any name lacking 'probe'.
"""

from __future__ import annotations

import argparse
import contextlib
import functools
import os
import re
import shutil
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
import json
import urllib.error
import urllib.request

import yaml
from letta_client import Letta

import file_lock  # per-manifest RMW lock (GPT-NEW-005); scripts/ on sys.path
import being_config  # R2-001: the per-being lifecycle lock
import warm_state  # the warm proxy's on-disk prompt/slot files (WARM_WAKE Phase 3)
import sweep_orphan_archives as soa  # the archive step every full teardown shares
from turn_store import purge_being, record_counts
# OCT-04: a failure is named by type (+ errno), never its text — this CLI's
# output is captured (the probe-delete route, the lifecycle log, and the
# server's own journal when the provisioner calls these helpers in-process).
import error_surface
# The global, bare-named Hearth tools no being owns — the one definition,
# shared with the orphan sweep (see _get_probe_tools).
from standing_tools import LETTA_SHARED_TOOL_NAMES, STANDING_TOOL_NAMES

REPO_ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = REPO_ROOT / ".env.letta"

PROBES_DIR = Path("/mnt/vault/probes")
LOG_FILE = PROBES_DIR / "_lifecycle.log"

# Probes need a minimal being scaffold so POST /api/export/{being} can
# target them (being_config.load reads /mnt/vault/beings/<name>.yaml and
# the export endpoint writes into <name>/Memory/). This is a probe-only
# convenience — status: probe distinguishes the scaffold from a real
# being and is the only status the cleanup path will remove.
BEINGS_ROOT = Path("/mnt/vault/beings")

# Orchestra writes per-being artifacts OUTSIDE the being's own folder (under
# /mnt/vault/orchestra/), so the scaffold + artifact-dir sweep misses them.
# Hardcoded here like PROBES_DIR/BEINGS_ROOT — we do NOT import orchestra_common
# and create nothing. The shared Community Space is report-only (see below).
ORCHESTRA_ROOT = Path("/mnt/vault/orchestra")
COMMUNITY_ROOT = Path("/mnt/vault/beings/_shared/CommunitySpace")
TURN_STORE_PATH = Path(os.getenv(
    "HEARTH_TURN_STORE", "/mnt/vault/services/hearth-state/turns.sqlite3"))

NAME_PREFIX = "hearth-probe-"
PROBE_NAME_RE = re.compile(r"hearth-probe-[a-z0-9-]+\Z")

CATEGORY_TTL_HOURS = {
    "api-behavior": 4,
    "payload": 8,
    "smoke": 24,
}

CATEGORY_MAX_TURNS = {
    "api-behavior": 6,
    "payload": 10,
    "smoke": 20,
}


def die(msg: str, code: int = 2) -> None:
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(code)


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


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log_action(subcommand: str, name: str, result: str) -> None:
    """Append one line to the lifecycle log.

    The caller is responsible for ensuring PROBES_DIR exists before
    calling this — list does not mkdir on absent-dir, register does.
    If the directory is absent we silently skip the log entry rather
    than create the path side-effect-free.
    """
    if not PROBES_DIR.is_dir():
        return
    try:
        with LOG_FILE.open("a", encoding="utf-8") as fh:
            fh.write(f"{utc_now_iso()} | {subcommand} | {name} | {result}\n")
    except OSError as exc:
        print(f"warning: could not write lifecycle log: {error_surface.brief(exc)}",
              file=sys.stderr)


def parse_created_at(value: str) -> datetime:
    """Best-effort parse for sorting. Returns epoch on failure."""
    if not value or value == "-":
        return datetime.fromtimestamp(0, tz=timezone.utc)
    try:
        v = value.replace("Z", "+00:00")
        dt = datetime.fromisoformat(v)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return datetime.fromtimestamp(0, tz=timezone.utc)


def load_manifest(name: str) -> tuple[Path, dict]:
    """Load a probe manifest. Exits 2 on missing or malformed file."""
    manifest_path = PROBES_DIR / f"{name}.yaml"
    if not manifest_path.is_file():
        die(f"manifest not found: {manifest_path}")
    try:
        data = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        die(f"could not read manifest {manifest_path}: {error_surface.brief(exc)}")
    if not isinstance(data, dict):
        die(f"manifest is not a YAML mapping: {manifest_path}")
    return manifest_path, data


def write_manifest(manifest_path: Path, manifest: dict) -> None:
    # GPT-NEW-005: serialize the probe-manifest write under the SAME per-manifest
    # lock ('.<name>.yaml.lock') being_config.manifest_lock uses, so it can never
    # race a concurrent writer (e.g. a quarantine vs a sleeptime/hands persist).
    with file_lock.locked_file(manifest_path, strict=True):   # R2-004: fail closed
        manifest_path.write_text(
            yaml.safe_dump(manifest, sort_keys=False, default_flow_style=False),
            encoding="utf-8",
        )


def assert_name_safe(name: str) -> None:
    """Refuse to touch any Letta agent whose name lacks 'probe'."""
    if "probe" not in name:
        die(f"refusing Letta operation on non-probe name: {name!r}")


def _remove_artifact_dir(name: str, artifact_dir: Path) -> None:
    """Fully remove /mnt/vault/probes/<name>/ with strict safety checks.

    Recursive removal runs ONLY after every check passes:
      - name matches the probe regex,
      - artifact_dir is not a symlink,
      - the resolved target is a direct child of /mnt/vault/probes named
        exactly <name>, and is a real directory.
    Any check failure calls die(). An absent dir is a no-op.
    """
    if artifact_dir.is_symlink():
        die(f"refusing to remove artifact dir: {artifact_dir} is a symlink")
    if not artifact_dir.exists():
        return
    if not PROBE_NAME_RE.match(name):
        die(f"refusing to remove artifact dir: {name!r} is not a probe name")
    resolved = artifact_dir.resolve()
    probes_root = PROBES_DIR.resolve()
    if resolved.parent != probes_root or resolved.name != name:
        die(
            f"refusing to remove artifact dir: {resolved} is not "
            f"{probes_root / name}"
        )
    if not resolved.is_dir():
        die(f"refusing to remove artifact dir: {resolved} is not a directory")
    shutil.rmtree(resolved)


def _purge_turn_records(name: str) -> int:
    """Remove durable turn IDs only after this probe's substrate is gone.
    being_lifecycle's delete makes this same call for a prepared home.

    Scoped to `name` (turn_store.purge_being): it never opens a TurnStore, whose
    constructor expires old rows and drops receipts for EVERY name — this delete
    holds only its own name's lease. The number returned is the number removed,
    and it is the number _count_turn_records gave the dry run."""
    return purge_being(TURN_STORE_PATH, name)


def _count_turn_records(name: str) -> int:
    """How many turn records _purge_turn_records would remove for `name` — for
    a dry-run plan, so it is STRICTLY read-only (turn_store.record_counts: it
    never creates, migrates or cleans the store, which opening a TurnStore
    does). 0 when no store exists. Raises turn_store.TurnStoreUnreadable when
    the store cannot be read: a plan says "unknown" then, never 0."""
    return record_counts(TURN_STORE_PATH).get(name, 0)


def _remove_orchestra_path(name: str, target: Path, *, kind: str,
                           dry_run: bool, name_re: re.Pattern = PROBE_NAME_RE) -> bool:
    """Remove ONE per-being Orchestra artifact with the same strict safety
    checks as _remove_artifact_dir: refuse symlinks; absent -> no-op (returns
    False); name must match `name_re` (PROBE_NAME_RE by default; being_lifecycle
    passes its own BEING_NAME_RE to sweep a being's artifacts); the resolved
    target's parent must be the expected /mnt/vault/orchestra subdir and its leaf
    name must match; dir-vs-file type confirmed. Returns True if the item was
    present (removed, or in dry-run would be). Creates nothing."""
    if target.is_symlink():
        die(f"refusing to remove Orchestra artifact: {target} is a symlink")
    if not target.exists():
        return False
    if not name_re.match(name):
        die(f"refusing to remove Orchestra artifact: {name!r} fails the name guard")
    resolved = target.resolve()
    expected_parent = target.parent.resolve()
    if resolved.parent != expected_parent or resolved.name != target.name:
        die(f"refusing to remove Orchestra artifact: {resolved} is not "
            f"{expected_parent / target.name}")
    if kind == "dir" and not resolved.is_dir():
        die(f"refusing to remove Orchestra artifact: {resolved} is not a directory")
    if kind == "file" and not resolved.is_file():
        die(f"refusing to remove Orchestra artifact: {resolved} is not a regular file")
    if dry_run:
        print(f"    would remove Orchestra {kind}: {target}")
        return True
    if kind == "dir":
        shutil.rmtree(resolved)
    else:
        resolved.unlink()
    print(f"    removed Orchestra {kind}: {target}")
    return True


def _remove_orchestra_artifacts(name: str, dry_run: bool, *,
                                name_re: re.Pattern = PROBE_NAME_RE,
                                skip_lease_file: bool = False) -> None:
    """Sweep the per-being Orchestra artifacts an entity's autonomous days leave
    under /mnt/vault/orchestra/. Handles BOTH runlog conventions: the per-being
    subdir runlogs/<name>/ AND the flat runlogs/<name>__<date>.log files. Every
    item goes through _remove_orchestra_path's guards; an absent item is a
    silent no-op. Never touches the orchestra root itself or another entity's
    artifacts. `name_re` (PROBE_NAME_RE by default) bounds which names this will
    act on — being_lifecycle passes BEING_NAME_RE to sweep a being's artifacts.
    Creates nothing.

    `skip_lease_file` (CONC-A defect 1): when the caller is HOLDING this being's
    turn-lease flock as a live mid-turn guard (being_lifecycle delete), do NOT
    unlink <name>.lease. flock is inode-based — unlinking the path frees the
    inode so a concurrent turn could O_CREAT a fresh inode at the same path and
    acquire its own flock, reading the being as idle mid-delete. The orphaned
    lease file is inert residue for a deleted being; leave it in place."""
    if not name_re.match(name):
        die(f"refusing Orchestra sweep: {name!r} fails the name guard")
    print("  Orchestra per-being artifacts (/mnt/vault/orchestra/):")
    found = False
    found |= _remove_orchestra_path(
        name, ORCHESTRA_ROOT / "ledger" / name, kind="dir", dry_run=dry_run, name_re=name_re)
    found |= _remove_orchestra_path(
        name, ORCHESTRA_ROOT / "runlogs" / name, kind="dir", dry_run=dry_run, name_re=name_re)
    # flat runlog files: runlogs/<name>__<date>.log — the '__' separator means
    # this never matches a different entity whose name shares a prefix.
    runlogs_root = ORCHESTRA_ROOT / "runlogs"
    if runlogs_root.is_dir() and not runlogs_root.is_symlink():
        for flat in sorted(runlogs_root.glob(f"{name}__*.log")):
            found |= _remove_orchestra_path(name, flat, kind="file", dry_run=dry_run, name_re=name_re)
    if skip_lease_file:
        # Held as the live delete guard — retain it (see the docstring).
        if (ORCHESTRA_ROOT / "leases" / f"{name}.lease").exists():
            print("    retained Orchestra file: leases/"
                  f"{name}.lease (held as the active delete guard)")
            found = True
    else:
        found |= _remove_orchestra_path(
            name, ORCHESTRA_ROOT / "leases" / f"{name}.lease", kind="file", dry_run=dry_run, name_re=name_re)
    found |= _remove_orchestra_path(
        name, ORCHESTRA_ROOT / "floor" / f"{name}.json", kind="file", dry_run=dry_run, name_re=name_re)
    found |= _remove_orchestra_path(
        name, ORCHESTRA_ROOT / "pauses" / f"{name}.json", kind="file", dry_run=dry_run, name_re=name_re)
    if not found:
        print("    (none present)")


def scaffold_owner_names() -> set[str]:
    """Names that currently OWN a being scaffold: every beings/*.yaml stem
    (a probe scaffold with status: probe counts) UNION every beings/* dir name.
    An Orchestra artifact keyed to a name NOT in this set has no live owner —
    an orphan. Read-only; never descends into a scaffold."""
    owners: set[str] = set()
    if BEINGS_ROOT.is_dir():
        for p in BEINGS_ROOT.iterdir():
            if p.is_file() and p.suffix == ".yaml":
                owners.add(p.stem)
            elif p.is_dir():
                owners.add(p.name)
    return owners


def find_orphan_orchestra(owners: set[str] | None = None) -> set[tuple[str, str]]:
    """Per-being Orchestra artifacts (lease/floor/pause/ledger/runlogs) whose
    <name> is not in `owners` (defaults to scaffold_owner_names()). Returns a set
    of (kind, name). Read-only — the single definition reused by the doctor's
    SECTION F and the Orchestra-orphan sweeper. Handles both runlog conventions."""
    if owners is None:
        owners = scaffold_owner_names()
    out: set[tuple[str, str]] = set()

    def flag(kind: str, nm: str) -> None:
        if nm not in owners:
            out.add((kind, nm))

    for sub, suf in (("leases", ".lease"), ("floor", ".json"), ("pauses", ".json")):
        d = ORCHESTRA_ROOT / sub
        if d.is_dir() and not d.is_symlink():
            for p in d.iterdir():
                if p.is_file() and p.name.endswith(suf):
                    flag(sub.rstrip("s"), p.name[:-len(suf)])
    for sub in ("ledger", "runlogs"):
        d = ORCHESTRA_ROOT / sub
        if d.is_dir() and not d.is_symlink():
            for p in d.iterdir():
                if p.is_dir():
                    flag(sub, p.name)
    rl = ORCHESTRA_ROOT / "runlogs"
    if rl.is_dir() and not rl.is_symlink():
        for p in rl.glob("*__*.log"):
            flag("runlog-file", p.name.split("__", 1)[0])
    return out


def _report_community_contributions(name: str, dry_run: bool = False) -> None:
    """REPORT ONLY — never deletes or rewrites anything in the shared Community
    Space. The board is append-only and shared by every being, and the
    create-only file areas record NO per-being authorship, so a probe's shared
    traces are reviewed by hand (Charter §6; AGENTS §2.13: delete is full
    removal of the probe's OWN artifacts, not shared surfaces). Reports
    board-post counts/timestamps and flags the create-only areas; live runs
    record that manual cleanup is owed in the lifecycle log. Prints no board or
    file CONTENT."""
    if not COMMUNITY_ROOT.is_dir():
        return
    board = COMMUNITY_ROOT / "Board.md"
    # Dash-agnostic match: the registrar stamps "### <name> — <ts>", but the
    # separator glyph could drift (em-dash/en-dash/hyphen). Match name + a
    # single trailing space; the space after the name is collision-safe (a
    # longer probe name has a non-space char there). Strip any dash/space lead
    # before the timestamp (which starts with a digit, so lstrip stops there).
    prefix = f"### {name} "
    posts: list[str] = []
    if board.is_file() and not board.is_symlink():
        try:
            for line in board.read_text(encoding="utf-8",
                                        errors="replace").splitlines():
                if line.startswith(prefix):
                    posts.append(line[len(prefix):].lstrip("—–- ").strip())
        except OSError:
            pass
    areas = [COMMUNITY_ROOT / "Rooms" / "Contributions",
             COMMUNITY_ROOT / "Library" / "Community",
             COMMUNITY_ROOT / "Artifacts"]
    nonempty = [a for a in areas if a.is_dir() and any(a.iterdir())]
    if not posts and not nonempty:
        print("  Community Space: no board posts by this probe; create-only "
              "areas empty — nothing to review.")
        return
    print("  Community Space (SHARED + append-only — REPORT ONLY, NOT deleted):")
    if posts:
        shown = ", ".join(posts[:3]) + (" …" if len(posts) > 3 else "")
        print(f"    - Board.md: {len(posts)} post(s) stamped '### {name} …'  "
              f"(timestamps: {shown})")
        print(f"      Manual cleanup (optional): hand-edit {board} to remove "
              f"this probe's '### {name} …' section(s).")
    else:
        print("    - Board.md: no posts by this probe.")
    print("    - Create-only areas record NO authorship — files this probe "
          "wrote cannot be auto-identified; review these by hand:")
    for a in areas:
        state = ("non-empty" if a in nonempty
                 else "empty" if a.is_dir() else "absent")
        print(f"        {a}  ({state})")
    if dry_run:
        print("      (dry-run: no lifecycle-log line written)")
        return
    log_action("delete", name,
               f"manual Community cleanup reported/owed "
               f"(board_posts={len(posts)}, nonempty_create_only_areas={len(nonempty)})")


def _delete_clean_residue(
    name: str, manifest_path: Path, manifest: dict, dry_run: bool
) -> int:
    """Remove the residue of a probe already marked deleted/quarantined whose
    Letta agent no longer exists: scaffold (if any), artifact dir, and
    manifest. Full removal — leaves no tombstone behind.
    """
    artifact_dir = PROBES_DIR / name
    scaffold_yaml = BEINGS_ROOT / f"{name}.yaml"
    being_dir = BEINGS_ROOT / name
    recorded_agent_id = str(manifest.get("agent_id", "")) or None
    status = str(manifest.get("status", ""))

    if dry_run:
        print(f"Dry-run residue cleanup for already-{status} probe: {name}")
        print("  Letta agent: none live (nothing to delete)")
        if scaffold_yaml.is_file() or being_dir.is_dir():
            print(f"  Would remove being scaffold: {being_dir} (+ {scaffold_yaml})")
        else:
            print("  Would remove being scaffold: (none present)")
        if artifact_dir.exists():
            print(f"  Would remove artifact dir (recursive): {artifact_dir}")
        else:
            print("  Would remove artifact dir: (none present)")
        _remove_orchestra_artifacts(name, dry_run=True)
        _report_community_contributions(name, dry_run=True)
        print(f"  Would remove manifest: {manifest_path}")
        print("DRY RUN — no changes made.")
        return 0

    # Scaffold residue is usually already gone for legacy tombstones; clean
    # it only if present, and only after the same validation a live delete
    # uses (status: probe + the recorded agent_id).
    if scaffold_yaml.is_file() or being_dir.is_dir():
        if recorded_agent_id:
            _cleanup_probe_scaffold(name, recorded_agent_id, artifact_dir)
        else:
            print(
                "  warning: manifest has no agent_id — skipping scaffold "
                "validation/removal; remove any scaffold by hand",
                file=sys.stderr,
            )
    _remove_artifact_dir(name, artifact_dir)
    _remove_orchestra_artifacts(name, dry_run=False)
    turn_records_removed = _purge_turn_records(name)
    try:
        manifest_path.unlink()
    except OSError as exc:
        die(f"could not remove manifest {manifest_path}: {error_surface.brief(exc)}")
    print(f"cleaned probe residue: {name}")
    print(f"  removed manifest:     {manifest_path}")
    print(f"  removed artifact dir: {artifact_dir}")
    print(f"  removed turn records: {turn_records_removed}")
    # R2-003: the agent was absent, so block removal is UNVERIFIED — say so plainly
    # rather than let "residue cleaned" read as a verified full removal.
    print("  NOTE: block residue could NOT be verified (agent absent; sweep any "
          "orphan blocks manually)")
    log_action("delete", name, "residue cleaned (no live agent; block residue "
                               "UNVERIFIED)")
    _report_community_contributions(name, dry_run=False)
    return 0


def _create_probe_scaffold(name: str, agent_id: str) -> tuple[Path, Path]:
    """Write the minimal being scaffold a probe needs for /api/export/{being}.

    Creates /mnt/vault/beings/<name>/Memory/ (mkdir, exist_ok=False) then
    /mnt/vault/beings/<name>.yaml (exclusive create). YAML content is
    exactly schema_version: 1, agent_id: <agent_id>, status: probe, and an
    explicit implicit Primary Conversation.

    If the Memory dir or YAML already exists, refuses without touching
    anything. If YAML creation fails after Memory was made, rolls back
    only the Memory dir (and the being dir, if this call created it).
    """
    being_dir = BEINGS_ROOT / name
    memory_dir = being_dir / "Memory"
    yaml_path = BEINGS_ROOT / f"{name}.yaml"

    if yaml_path.exists():
        die(f"refusing to scaffold: {yaml_path} already exists")
    if memory_dir.exists():
        die(f"refusing to scaffold: {memory_dir} already exists")

    # Track whether we created the being dir, so rollback only removes
    # what this call made. rmdir on empty dirs is safe either way, but
    # we also avoid touching a pre-existing dir name we didn't make.
    being_dir_preexisting = being_dir.exists()
    try:
        memory_dir.mkdir(parents=True, exist_ok=False)
    except OSError as exc:
        die(f"could not create scaffold memory dir {memory_dir}: {error_surface.brief(exc)}")

    payload = (
        "schema_version: 1\n"
        f"agent_id: {agent_id}\n"
        "status: probe\n"
        "primary_conversation:\n"
        "  mode: implicit\n"
    )
    try:
        with open(yaml_path, "x", encoding="utf-8") as fh:
            fh.write(payload)
    except OSError as exc:
        # Roll back the Memory dir (and being dir, if we made it). rmdir
        # only succeeds on empty dirs — that protects any pre-existing
        # operator content under being_dir.
        try:
            memory_dir.rmdir()
        except OSError:
            pass
        if not being_dir_preexisting:
            try:
                being_dir.rmdir()
            except OSError:
                pass
        die(f"could not create scaffold YAML {yaml_path}: {error_surface.brief(exc)}")

    return yaml_path, memory_dir


def _rollback_probe_scaffold(yaml_path: Path, memory_dir: Path) -> None:
    """Undo a scaffold this register attempt just created.

    Called when scaffold succeeded but a later step (manifest write)
    failed. Safe because rmdir refuses non-empty dirs and unlink only
    targets the scaffold YAML — neither can remove pre-existing
    operator content.
    """
    if yaml_path.is_file():
        try:
            yaml_path.unlink()
        except OSError:
            pass
    being_dir = memory_dir.parent
    for d in (memory_dir, being_dir):
        if d.is_dir():
            try:
                d.rmdir()
            except OSError:
                pass


def _validate_probe_scaffold_yaml(
    yaml_path: Path, expected_agent_id: str
) -> None:
    """Confirm the YAML is a probe scaffold we are allowed to remove.

    Refuses on any mismatch: missing or non-mapping content, schema_version
    other than 1, status other than 'probe', or agent_id that does not
    match the live probe agent_id.
    """
    try:
        data = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        die(f"could not read scaffold YAML {yaml_path}: {error_surface.brief(exc)}")
    if not isinstance(data, dict):
        die(f"scaffold YAML is not a mapping: {yaml_path}")
    if data.get("schema_version") != 1:
        die(
            f"scaffold YAML schema_version != 1: {yaml_path} "
            f"(got {data.get('schema_version')!r})"
        )
    if data.get("status") != "probe":
        die(
            f"scaffold YAML status is not 'probe': {yaml_path} "
            f"(got {data.get('status')!r}) — refusing to remove"
        )
    if data.get("agent_id") != expected_agent_id:
        die(
            f"scaffold YAML agent_id does not match probe agent_id: "
            f"{yaml_path} — refusing to remove"
        )


def _drain_images_queue_subdir(
    queue_dir: Path,
    artifact_dir: Path,
) -> None:
    """Drain Images/.queue/ — narrow exception to _drain_scaffold_subdir's
    "regular files only" contract. The ComfyUI image queue stores
    in-flight <id>.request.json, <id>.processing.json (claim marker
    written by the Hearth watcher), and <id>.result.json files here;
    at probe teardown they are moved into artifact_dir/queue/ for
    post-mortem debugging, then .queue/ is rmdir-ed. Refuses symlinks,
    nested subdirectories, special files, and any filename that does
    not match the queue-file pattern.
    """
    entries = list(queue_dir.iterdir())
    for entry in entries:
        if entry.is_symlink():
            die(
                f"unexpected symlink in Images/.queue/: {entry} "
                f"(refusing to clean up)"
            )
        if entry.is_dir():
            die(
                f"unexpected nested directory in Images/.queue/: "
                f"{entry} (queue is one level deep; refusing to clean up)"
            )
        if not entry.is_file():
            die(
                f"unexpected non-regular entry in Images/.queue/: "
                f"{entry} (refusing to clean up)"
            )
        name = entry.name
        if not (
            name.endswith(".request.json")
            or name.endswith(".processing.json")
            or name.endswith(".result.json")
        ):
            die(
                f"unexpected filename in Images/.queue/: {name} "
                f"(expected <id>.request.json, <id>.processing.json, "
                f"or <id>.result.json; refusing to clean up)"
            )
    queue_artifact_dir = artifact_dir / "queue"
    if entries:
        queue_artifact_dir.mkdir(parents=True, exist_ok=True)
    for entry in entries:
        target = queue_artifact_dir / entry.name
        if target.exists():
            die(
                f"refusing to overwrite existing queue artifact: "
                f"{target}"
            )
        try:
            shutil.move(str(entry), str(target))
        except OSError as exc:
            die(f"could not move {entry} -> {target}: {error_surface.brief(exc)}")
        print(f"  moved queue file: {entry.name}")
    try:
        queue_dir.rmdir()
    except OSError as exc:
        die(
            f"could not rmdir Images/.queue/ ({queue_dir}): {error_surface.brief(exc)}"
        )


def _drain_scaffold_subdir(
    label: str,
    source_dir: Path,
    artifact_dir: Path,
    *,
    warn_if_missing: bool = False,
) -> None:
    """Move regular files from a probe scaffold subdir into artifact_dir,
    then rmdir the source.

    Refuses any non-regular-file entry (including symlinks) and any
    name collision in artifact_dir. Missing source_dir is normally
    skipped silently — Chamber/ and Lattice/ are only created when
    their tools attach, so a probe that never used them simply has no
    such dir. Pass warn_if_missing=True for subdirs the scaffold
    itself creates (e.g. Memory), where absence indicates something
    went wrong.

    Narrow exception: when label == "Images", a single ".queue"
    subdirectory is permitted and drained via
    _drain_images_queue_subdir; any other directory entry under
    Images/ still hard-fails.
    """
    if not source_dir.is_dir():
        if warn_if_missing:
            print(
                f"warning: probe scaffold {label} dir missing "
                f"(skipping file moves): {source_dir}",
                file=sys.stderr,
            )
        else:
            print(
                f"  probe scaffold {label} dir absent (skipping): "
                f"{source_dir}"
            )
        return
    entries = list(source_dir.iterdir())
    # Narrow exception: Images/.queue/ holds ComfyUI queue state
    # (one level deep, <id>.request.json / <id>.processing.json /
    # <id>.result.json). Drain it via the dedicated helper, then fall
    # through to the strict "regular files only" loop for everything
    # else under Images.
    if label == "Images":
        queue_entry = next(
            (
                e for e in entries
                if e.name == ".queue" and not e.is_symlink()
            ),
            None,
        )
        if queue_entry is not None:
            if not queue_entry.is_dir():
                die(
                    f"Images/.queue exists but is not a directory: "
                    f"{queue_entry}"
                )
            _drain_images_queue_subdir(queue_entry, artifact_dir)
            entries = [e for e in entries if e is not queue_entry]
    # is_symlink() before is_file(): a symlink to a regular file
    # would otherwise pass is_file() and be moved by following.
    for entry in entries:
        if entry.is_symlink() or not entry.is_file():
            die(
                f"unexpected entry in scaffold {label} dir: {entry} "
                f"(only regular files may be moved; refusing to clean up)"
            )
    artifact_dir.mkdir(parents=True, exist_ok=True)
    for entry in entries:
        target = artifact_dir / entry.name
        if target.exists():
            die(
                f"refusing to overwrite existing artifact: {target} "
                f"(scaffold file collides with a probe artifact)"
            )
        try:
            shutil.move(str(entry), str(target))
        except OSError as exc:
            die(f"could not move {entry} -> {target}: {error_surface.brief(exc)}")
        print(f"  moved scaffold file: {entry.name}")
    try:
        source_dir.rmdir()
    except OSError as exc:
        die(
            f"could not rmdir scaffold {label} dir {source_dir} "
            f"(non-empty?): {error_surface.brief(exc)}"
        )


def _drain_chamber_recursive(
    source_dir: Path, artifact_dir: Path, label: str = "Chamber",
    *, warn_if_missing: bool = False,
) -> None:
    """Archive a probe's NESTED room tree into artifact_dir/<label>, then remove
    it. Used for the Chamber PROJECT WORKSPACE (Hearth Hands v1) and for the
    Hands/ run-records dir (beings/<name>/Hands/runs/<run_id>/…), both of which
    may be nested trees.

    Unlike the flat _drain_scaffold_subdir (which die()s on any subdir), this
    recurses by relocating the whole dir in one move. Because Hearth re-owns
    being-/Hands-created content to the beings-root owner (core), this runs
    cleanly as core — no root / docker-exec escalation.

    Safety: scans for any symlink whose REAL target escapes the room and
    refuses (die) rather than archiving an escape; the relocating move itself
    (os.rename of the top dir) never follows symlinks out. A missing dir is a
    silent skip (a probe that never used that room).
    """
    if not source_dir.is_dir():
        if warn_if_missing:
            print(
                f"warning: probe scaffold {label} dir missing "
                f"(skipping file moves): {source_dir}",
                file=sys.stderr,
            )
        else:
            print(f"  probe scaffold {label} dir absent (skipping): {source_dir}")
        return
    room_real = source_dir.resolve()
    for dirpath, dirnames, filenames in os.walk(source_dir, followlinks=False):
        for entry_name in list(dirnames) + list(filenames):
            entry = Path(dirpath) / entry_name
            if entry.is_symlink():
                try:
                    real = entry.resolve()
                    real.relative_to(room_real)
                except (OSError, ValueError):
                    die(
                        f"refusing to clean up {label}: symlink escapes the "
                        f"room: {entry}"
                    )
    artifact_dir.mkdir(parents=True, exist_ok=True)
    dest = artifact_dir / label
    if dest.exists():
        die(f"refusing to archive {label}: {dest} already exists")
    try:
        shutil.move(str(source_dir), str(dest))
    except OSError as exc:
        die(f"could not archive {label} tree {source_dir} -> {dest}: {error_surface.brief(exc)}")
    print(f"  archived {label} tree (recursive) -> {dest}")


def _cleanup_probe_scaffold(
    name: str, agent_id: str, artifact_dir: Path
) -> None:
    """Remove the probe's temporary being scaffold.

    Validates the YAML matches schema_version=1, status='probe', and the
    expected agent_id. Drains regular files from Memory/, Chamber/,
    Lattice/, Images/, and Steward/ into artifact_dir, rmdirs each (only if empty after drain),
    rmdirs the being dir (only if empty), then unlinks the YAML. Never
    recursively deletes.

    Memory/ is created by register, so its absence is a warning.
    Chamber/ and Lattice/ are only created when their respective tools
    attach, so a probe that never used them simply has no such dir —
    that case is skipped silently. Missing YAML is a warning. Any other
    failure (unexpected entries, name collisions, non-empty dirs) calls
    die() and leaves the filesystem as-is.
    """
    yaml_path = BEINGS_ROOT / f"{name}.yaml"
    being_dir = BEINGS_ROOT / name

    yaml_present = yaml_path.is_file()
    if yaml_present:
        _validate_probe_scaffold_yaml(yaml_path, agent_id)
    else:
        print(
            f"warning: probe scaffold YAML missing (skipping yaml removal): "
            f"{yaml_path}",
            file=sys.stderr,
        )

    # Memory may now hold nested subdirs (route_to_file parks to Memory/inbox/,
    # and the readers are folder-aware), so drain it recursively like the Chamber
    # (the flat _drain_scaffold_subdir would die() on a subdir). warn_if_missing
    # keeps a scaffold-created Memory's absence a warning, as before.
    _drain_chamber_recursive(
        being_dir / "Memory", artifact_dir, label="Memory", warn_if_missing=True
    )
    # Chamber is a project workspace (Hearth Hands v1) and may be a nested
    # tree — drain it recursively (the flat drain would die() on a subdir).
    _drain_chamber_recursive(being_dir / "Chamber", artifact_dir)
    _drain_scaffold_subdir(
        "Lattice", being_dir / "Lattice", artifact_dir
    )
    _drain_scaffold_subdir(
        "Images", being_dir / "Images", artifact_dir
    )
    _drain_scaffold_subdir(
        "Steward", being_dir / "Steward", artifact_dir
    )
    # Hands/ holds the action-surface run records (runs/<run_id>/{status.json,
    # stdout.log,stderr.log} + hands_control.json) — a nested tree, so drain it
    # recursively like Chamber so the being-dir rmdir below stays clean.
    _drain_chamber_recursive(being_dir / "Hands", artifact_dir, label="Hands")
    # .runtime/ holds the living-day runtime state (daybook.md, rooms/<place>.json,
    # daybook_archive/<date>__run-<id>.md) — a nested tree under the mounted
    # beings/<probe>/ scaffold, so drain it recursively like Chamber/Hands so the
    # being-dir rmdir below stays clean.
    _drain_chamber_recursive(being_dir / ".runtime", artifact_dir, label="runtime")

    if being_dir.is_dir():
        try:
            being_dir.rmdir()
        except OSError as exc:
            die(
                f"could not rmdir scaffold being dir {being_dir} "
                f"(non-empty?): {error_surface.brief(exc)}"
            )

    if yaml_present:
        try:
            yaml_path.unlink()
        except OSError as exc:
            die(f"could not remove scaffold YAML {yaml_path}: {error_surface.brief(exc)}")


def count_live_turns(client: Letta, agent_id: str) -> int:
    """Count conversational turns in the agent's history.

    One turn = one user_message. Every conversational turn begins with
    a user message regardless of how the assistant responds (single
    message, multi-step tool use, or an error), so counting user
    messages gives a stable per-turn count. This matches the semantic
    that CATEGORY_MAX_TURNS uses: a payload probe with max_turns=10
    may receive 10 user turns, not 10 message rows.

    SyncArrayPage advances after the last id; explicit ascending order starts
    at the oldest row instead of silently stopping after the newest page.
    """
    total = 0
    for msg in client.agents.messages.list(agent_id=agent_id, order="asc"):
        if getattr(msg, "message_type", None) == "user_message":
            total += 1
    return total


def quarantine_and_exit(
    manifest_path: Path, manifest: dict, reason: str
) -> None:
    """Quarantine path: mark YAML, log, warn, exit 2. Never deletes."""
    manifest["status"] = "quarantined"
    manifest["quarantine_reason"] = reason
    manifest["quarantined_at"] = utc_now_iso()
    write_manifest(manifest_path, manifest)
    name = str(manifest.get("name", manifest_path.stem))
    log_action("quarantine", name, reason)
    print(
        f"WARNING: probe {name!r} quarantined instead of deleted: {reason}",
        file=sys.stderr,
    )
    print(
        "         further lifecycle operations refused until Steward review",
        file=sys.stderr,
    )
    sys.exit(2)


def cmd_list(args: argparse.Namespace) -> int:
    if not PROBES_DIR.is_dir():
        print("no probes registered.")
        return 0

    yaml_files = sorted(p for p in PROBES_DIR.glob("*.yaml") if p.is_file())
    if not yaml_files:
        print("no probes registered.")
        log_action("list", "-", "empty")
        return 0

    rows: list[dict[str, str]] = []
    for path in yaml_files:
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError) as exc:
            print(f"warning: skipping {path.name}: {error_surface.brief(exc)}", file=sys.stderr)
            continue
        if not isinstance(data, dict):
            print(
                f"warning: skipping {path.name}: not a mapping",
                file=sys.stderr,
            )
            continue
        rows.append(
            {
                "name": str(data.get("name", path.stem)),
                "category": str(data.get("category", "-")),
                "created_at": str(data.get("created_at", "-")),
                "expires_at": str(data.get("expires_at", "-")),
                "turn_count": str(data.get("turn_count", "-")),
                "max_turns": str(data.get("max_turns", "-")),
                "status": str(data.get("status", "-")),
                "agent_id": str(data.get("agent_id", "-")),
            }
        )

    if not rows:
        print("no probes registered.")
        log_action("list", "-", "empty")
        return 0

    rows.sort(key=lambda r: parse_created_at(r["created_at"]), reverse=True)

    for row in rows:
        row["turns"] = f"{row['turn_count']}/{row['max_turns']}"

    columns: list[tuple[str, str]] = [
        ("name", "NAME"),
        ("category", "CATEGORY"),
        ("status", "STATUS"),
        ("turns", "TURNS"),
        ("created_at", "CREATED"),
        ("expires_at", "EXPIRES"),
    ]
    if args.show_ids:
        columns.append(("agent_id", "AGENT_ID"))

    widths = {key: len(header) for key, header in columns}
    for row in rows:
        for key, _ in columns:
            widths[key] = max(widths[key], len(row[key]))

    header_line = "  ".join(
        header.ljust(widths[key]) for key, header in columns
    )
    print(header_line)
    print("  ".join("-" * widths[key] for key, _ in columns))
    for row in rows:
        print("  ".join(row[key].ljust(widths[key]) for key, _ in columns))

    log_action("list", "-", f"{len(rows)} entries")
    return 0


def cmd_register(args: argparse.Namespace) -> int:
    name: str = args.name
    category: str = args.category
    purpose: str = args.purpose
    ttl_hours: int = (
        args.ttl_hours
        if args.ttl_hours is not None
        else CATEGORY_TTL_HOURS[category]
    )

    if not name.startswith(NAME_PREFIX):
        # Log only if PROBES_DIR already exists; we will not create it
        # just to record a refusal.
        log_action(
            "register",
            name,
            f"refused: name must start with {NAME_PREFIX!r}",
        )
        die(f"name must start with {NAME_PREFIX!r}")

    PROBES_DIR.mkdir(parents=True, exist_ok=True)
    manifest_path = PROBES_DIR / f"{name}.yaml"
    if manifest_path.exists():
        log_action("register", name, "refused: manifest already exists")
        die(f"manifest already exists: {manifest_path}")

    env = load_env()
    base_url = env.get("LETTA_BASE_URL", "http://127.0.0.1:8283")
    password = env.get("LETTA_SERVER_PASSWORD")
    if not password:
        die("LETTA_SERVER_PASSWORD missing from .env.letta")

    client = Letta(base_url=base_url, api_key=password)

    # Name-exact lookup. No dedup needed — this is not the tools.list
    # path that exhibits the Letta 0.16.7 duplicate-row bug.
    matches = list(client.agents.list(name=name))
    if not matches:
        log_action(
            "register", name, "refused: no Letta agent with that name"
        )
        die(f"no Letta agent named {name!r} was found")
    agent_id = matches[0].id

    # Create the temporary being scaffold before the manifest is written
    # so the operator never sees a registered probe without a scaffold,
    # or a stranded scaffold without a manifest. die() inside the helper
    # aborts the whole register on failure with no partial state.
    scaffold_yaml, scaffold_memory = _create_probe_scaffold(name, agent_id)

    now = datetime.now(timezone.utc)
    expires = now + timedelta(hours=ttl_hours)
    manifest = {
        "name": name,
        "category": category,
        "purpose": purpose,
        "agent_id": agent_id,
        "created_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "expires_at": expires.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "status": "live",
        "turn_count": 0,
        "max_turns": CATEGORY_MAX_TURNS[category],
    }

    try:
        with file_lock.locked_file(manifest_path, strict=True):   # R2-004: fail-closed locked create
            manifest_path.write_text(
                yaml.safe_dump(manifest, sort_keys=False,
                               default_flow_style=False),
                encoding="utf-8",
            )
    except OSError as exc:
        _rollback_probe_scaffold(scaffold_yaml, scaffold_memory)
        log_action("register", name, "failed: manifest write")
        die(f"manifest write failed (scaffold rolled back): {error_surface.brief(exc)}")
    print(f"registered probe: {name}")
    print(f"  manifest:        {manifest_path}")
    print(f"  agent_id:        {agent_id}")
    print(f"  expires_at:      {manifest['expires_at']}")
    print(f"  scaffold yaml:   {scaffold_yaml}")
    print(f"  scaffold memory: {scaffold_memory}")
    log_action("register", name, "ok")
    return 0


def _group_agent_ids(group: dict) -> set[str]:
    """Every agent a group row references: members (agent_ids) UNION the
    manager (manager_agent_id). On 0.16.7 both are flat top-level Group fields
    (confirmed via the live server OpenAPI — no nested manager_config)."""
    ids = set(group.get("agent_ids") or [])
    mgr = group.get("manager_agent_id")
    if mgr:
        ids.add(mgr)
    return ids


def _letta_groups_for(base_url: str, password: str, agent_id: str) -> list[dict]:
    """Managed-group ROWS that reference agent_id as a MEMBER (agent_ids) OR as
    the MANAGER (manager_agent_id). On 0.16.7 the SDK returns managed_group=None
    and has no groups resource, so discovery is REST-only (GET /v1/groups/)."""
    req = urllib.request.Request(
        f"{base_url.rstrip('/')}/v1/groups/?limit=500",
        headers={"Authorization": f"Bearer {password}"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            rows = json.loads(r.read() or b"[]")
    except (urllib.error.URLError, ValueError, OSError):
        return []
    rows = rows if isinstance(rows, list) else rows.get("groups", rows.get("data", []))
    return [g for g in (rows or []) if agent_id in _group_agent_ids(g)]


def _letta_delete_group(base_url: str, password: str, group_id: str) -> bool:
    req = urllib.request.Request(
        f"{base_url.rstrip('/')}/v1/groups/{group_id}", method="DELETE",
        headers={"Authorization": f"Bearer {password}"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status == 200
    except (urllib.error.URLError, OSError):
        return False


def _lifecycle_locked_cmd(fn):
    """R2-001: hold the per-being (here per-probe) lifecycle lock across a whole
    destructive command, so a create/destroy of THIS name cannot interleave. A bad
    name runs UNLOCKED (the command's own guards handle it); a genuine lock refusal
    is a clean busy die(), never a partial teardown. CLI / subprocess only (the
    transporter donor-probe teardown runs this as a subprocess) — off any loop, and
    the donor's name differs from any being's so it can never self-deadlock."""
    @functools.wraps(fn)
    def _wrapped(args: argparse.Namespace) -> int:
        name = getattr(args, "name", "") or ""
        try:
            lock = being_config.lifecycle_lock(name, BEINGS_ROOT)
        except ValueError:
            lock = contextlib.nullcontext()
        try:
            with lock:
                rc = fn(args)
        except being_config.LockUnavailable:
            die(f"refusing: another creator or destroyer is working on {name} "
                "— try again")
        # §13 full cleanup: the lock dotfiles go LAST, out here, because the
        # lifecycle lock is held for the whole command above and unlinking a
        # flock path while holding it frees the inode (CONC-A defect 1). Only
        # when the manifest is gone — a survivor means the probe still exists
        # (dry-run, refusal, partial teardown) and its locks must stay.
        if name and not (PROBES_DIR / f"{name}.yaml").exists():
            for p in being_config.sweep_lock_dotfiles(
                    name, lifecycle_root=BEINGS_ROOT, manifest_root=PROBES_DIR):
                print(f"  removed lock dotfile: {p}")
        return rc
    return _wrapped


@_lifecycle_locked_cmd
def cmd_delete(args: argparse.Namespace) -> int:
    name: str = args.name
    force: bool = args.force
    dry_run: bool = getattr(args, "dry_run", False)

    def dry_stop(kind: str, reason: str) -> int:
        """Dry-run terminator: print the would-be outcome, exit non-zero.

        kind is 'quarantine' or 'abort'. Writes nothing — no manifest, no
        log, no Letta call. Returns 2 so main() exits non-zero, matching
        the spec's "print exactly what would happen and why, then exit
        with a non-zero code".
        """
        verb = "quarantine" if kind == "quarantine" else "abort delete of"
        print(f"Would {verb} probe: {name}")
        print(f"  reason: {reason}")
        print("DRY RUN — no changes made.")
        return 2

    manifest_path, manifest = load_manifest(name)
    status = str(manifest.get("status", ""))

    assert_name_safe(name)

    env = load_env()
    base_url = env.get("LETTA_BASE_URL", "http://127.0.0.1:8283")
    password = env.get("LETTA_SERVER_PASSWORD")
    if not password:
        die("LETTA_SERVER_PASSWORD missing from .env.letta")
    client = Letta(base_url=base_url, api_key=password)

    matches = list(client.agents.list(name=name))
    live_agent_id = matches[0].id if matches else None

    # Already deleted/quarantined: either leftover residue to clean (no live
    # agent) or a contradiction to stop on (a live agent despite the status).
    if status in ("deleted", "quarantined"):
        if live_agent_id is None:
            return _delete_clean_residue(name, manifest_path, manifest, dry_run)
        # A live agent exists despite the status.
        if not (status == "quarantined" and force):
            if status == "quarantined":
                msg = (
                    f"status is {status!r} and the Letta agent is still live "
                    "— quarantined probes require Steward review; re-run with "
                    "--force to delete after review"
                )
            else:
                msg = (
                    f"status is {status!r} but a live Letta agent named "
                    f"{name!r} still exists — stop and report; investigate "
                    "this contradiction before deleting"
                )
            if dry_run:
                return dry_stop("abort", msg)
            die(msg)
        # status == 'quarantined' and --force: Steward-reviewed override.
        reason = manifest.get("quarantine_reason", "(no reason recorded)")
        print(
            f"WARNING: --force overriding quarantine on {name!r}: {reason}",
            file=sys.stderr,
        )
        print(
            "         Proceeding with full delete despite quarantine status.",
            file=sys.stderr,
        )

    # Normal live-delete path. A live status with no agent is a contradiction
    # → quarantine for review.
    if live_agent_id is None:
        reason = "agent not found in Letta (YAML claims it exists)"
        if dry_run:
            return dry_stop("quarantine", reason)
        quarantine_and_exit(manifest_path, manifest, reason)

    yaml_agent_id = str(manifest.get("agent_id", ""))
    if yaml_agent_id and yaml_agent_id != live_agent_id:
        if dry_run:
            # Never print the IDs themselves in dry-run output.
            return dry_stop(
                "quarantine",
                "agent_id mismatch between manifest and live agent "
                "(IDs withheld)",
            )
        quarantine_and_exit(
            manifest_path,
            manifest,
            (
                f"agent_id mismatch: YAML={yaml_agent_id!r} "
                f"live={live_agent_id!r}"
            ),
        )

    live_turns = count_live_turns(client, live_agent_id)

    yaml_turn_count_raw = manifest.get("turn_count", 0)
    try:
        yaml_turn_count = int(yaml_turn_count_raw)
    except (TypeError, ValueError):
        reason = f"YAML turn_count is not an integer: {yaml_turn_count_raw!r}"
        if dry_run:
            return dry_stop("quarantine", reason)
        quarantine_and_exit(manifest_path, manifest, reason)
    try:
        max_turns = int(manifest.get("max_turns", 0))
    except (TypeError, ValueError):
        max_turns = 0

    if max_turns > 0 and live_turns > max_turns:
        if force:
            print(
                f"WARNING: --force overriding live-state turn cap: "
                f"live_turns={live_turns} exceeds max_turns={max_turns}",
                file=sys.stderr,
            )
        else:
            reason = f"live_turns={live_turns} exceeds max_turns={max_turns}"
            if dry_run:
                return dry_stop("quarantine", reason)
            quarantine_and_exit(manifest_path, manifest, reason)

    # Transcript export is optional and never blocks deletion. If the
    # operator wanted a record, they ran export_probe_transcript.py first.
    artifact_dir = PROBES_DIR / name

    if dry_run:
        # All pre-flight checks passed and the agent is live. Report the
        # plan the real delete would carry out — read-only, removes nothing.
        yaml_path = BEINGS_ROOT / f"{name}.yaml"
        being_dir = BEINGS_ROOT / name
        scaffold_subdirs = [
            being_dir / sub
            for sub in ("Memory", "Chamber", "Lattice", "Images", ".runtime")
            if (being_dir / sub).is_dir()
        ]
        print(f"Dry-run delete plan for probe: {name}  (full removal)")
        print(f"  Would delete Letta agent: {name}")
        if yaml_path.is_file():
            print(f"  Would remove being scaffold YAML: {yaml_path}")
        else:
            print(
                f"  Would remove being scaffold YAML: (none present at "
                f"{yaml_path})"
            )
        if scaffold_subdirs or being_dir.is_dir():
            print("  Would remove being scaffold dirs:")
            for d in scaffold_subdirs:
                print(f"    - {d}")
            if being_dir.is_dir():
                print(f"    - {being_dir}  (after draining the above)")
        else:
            print("  Would remove being scaffold dirs: (none present)")
        if artifact_dir.exists():
            print(f"  Would remove artifact dir (recursive): {artifact_dir}")
        else:
            print("  Would remove artifact dir: (none present)")
        _remove_orchestra_artifacts(name, dry_run=True)
        print(f"  Would remove manifest: {manifest_path}")
        print("  (no tombstone, no deletion record — full removal)")
        # Memory blocks the real delete would also remove (the probe's own
        # attached blocks; best-effort count — unreadable -> a note, not a stop).
        try:
            n_blocks = len(list(client.agents.blocks.list(agent_id=live_agent_id)))
            print(f"  Would remove {n_blocks} attached memory block(s)")
        except Exception:
            print("  Would remove attached memory blocks: (count unreadable)")
        # Tools the real delete would also deregister.
        probe_tools = _get_probe_tools(client, name)
        if probe_tools:
            print("  Would also deregister per-probe tools:")
            _deregister_tools(client, probe_tools, dry_run=True)
        else:
            print("  Would also deregister per-probe tools: none found")
        # Conversations / group(s) / sidecar(s) the real delete would also sweep
        # (REST discovery; managed_group is None on 0.16.7).
        # BUG-06: mirror the destructive path — only groups this probe MANAGES.
        _dr_groups = [g for g in _letta_groups_for(base_url, password, live_agent_id)
                      if g.get("manager_agent_id") == live_agent_id]
        _dr_sidecars = sorted({a for g in _dr_groups
                               for a in _group_agent_ids(g)
                               if a != live_agent_id})
        try:
            _dr_nconv = sum(len(list(client.conversations.list(agent_id=a, limit=500)))
                            for a in (live_agent_id, *_dr_sidecars))
            print(f"  Would sweep {_dr_nconv} conversation(s)")
        except Exception:
            print("  Would sweep conversations: (count unreadable)")
        print(f"  Would remove {len(_dr_groups)} managed group(s)")
        print(f"  Would remove {len(_dr_sidecars)} sidecar agent(s) "
              f"(hearth-probe-* only)")
        try:
            _dr_narc = len(soa.agent_archive_ids(
                client, [live_agent_id, *_dr_sidecars]))
            print(f"  Would remove {_dr_narc} archive(s) (one another agent "
                  "shares is kept)")
        except Exception:
            print("  Would remove archives: (count unreadable)")
        _report_community_contributions(name, dry_run=True)
        print("DRY RUN — no changes made.")
        return 0

    # Probe scaffold cleanup runs before the Letta delete: a scaffold
    # safety failure (status != 'probe', agent_id mismatch, unexpected
    # Memory contents) should abort *without* killing the Letta agent,
    # so the operator can investigate. --force does not bypass these
    # scaffold-safety checks — it only skips the transcript-artifact
    # check, allows entry to a quarantined-status probe's delete path,
    # and overrides the live-state turn cap with a loud warning.
    _cleanup_probe_scaffold(name, live_agent_id, artifact_dir)

    # Capture the probe's attached block ids WHILE the agent is live (after the
    # delete they can no longer be enumerated). Internal only — never printed.
    # None means attachment state was unreadable. Blocks are per-agent (the
    # provisioner creates + attaches each to exactly one agent), so these are
    # the probe's own blocks; no "attached elsewhere" check is needed, matching
    # being_lifecycle's block handling.
    block_ids: list | None = []
    try:
        block_ids = [getattr(b, "id", None)
                     for b in client.agents.blocks.list(agent_id=live_agent_id)]
        block_ids = [b for b in block_ids if b]
    except Exception:
        block_ids = None
    # R2-002: True if the shared-block attachment recheck was unreliable (some
    # live agent unreadable) -> we RETAINED every captured block and cannot claim
    # verified removal (mirrors being_lifecycle).
    blocks_inventory_incomplete = False

    # R2-003: REFUSE when the probe's OWN attachment inventory is unreadable —
    # you cannot verify removal of blocks that could not be enumerated. Read-only
    # phase, BEFORE the destructive sweep/delete below, so nothing is removed. An
    # EMPTY list is fine (block_ids stays []); only a THROW makes it None. No
    # --force escape hatch (that would reintroduce the defect under a nicer name).
    if live_agent_id is not None and block_ids is None:
        die(f"refusing to tear down probe {name}: its attached blocks could not "
            "be enumerated (the ownership inventory is unreadable) — cannot verify "
            "their removal; investigate and retry")
    # R2-003: blocks whose delete FAILED — verified as residue at the end unless
    # still shared with a live agent (mirrors being_lifecycle).
    failed_block_ids: list = []

    # --- Gap-closure sweep (hearth-probe-* only): conversations, managed
    # group(s), and any manifest-less sidecar agent (e.g. a sleeptime_agent).
    # Letta's agent delete cascades to NONE of these. Discovery is REST-based:
    # on 0.16.7 client.agents.retrieve(...).managed_group is ALWAYS None. A
    # sleeptime group references the probe as EITHER a member (agent_ids) or
    # the manager (manager_agent_id). BUG-06: scope the sweep to groups THIS
    # probe MANAGES (manager_agent_id == its main agent), NOT the raw
    # member∪manager union of every group that merely references it — a
    # foreign-managed group that lists this probe as a member contributes no
    # co-members here, so their conversations/groups are never swept.
    # own_groups / sidecar_ids / swept_agents are reused by the scoped
    # verification at the end of cmd_delete; the sidecar-agent delete below
    # keeps its independent hearth-probe-* name guard. ---
    group_rows = _letta_groups_for(base_url, password, live_agent_id)
    own_groups = [g for g in group_rows
                  if g.get("manager_agent_id") == live_agent_id]
    sidecar_ids = sorted({a for g in own_groups
                          for a in _group_agent_ids(g)
                          if a != live_agent_id})
    swept_agents = [live_agent_id, *sidecar_ids]
    # The archival archive(s) of the probe and its sidecar(s), found by their
    # LINK while the agents are live (Letta's agent delete leaves an archive
    # behind, linked to nothing). Internal only — never printed. None = the
    # listing failed; that does not refuse the delete — the archive step says
    # so and the residue report counts any archive left.
    try:
        archive_ids: list | None = soa.agent_archive_ids(client, swept_agents)
    except Exception:
        archive_ids = None
    conv_removed = 0
    for _aid in swept_agents:
        try:
            for _c in client.conversations.list(agent_id=_aid, limit=500):
                client.conversations.delete(getattr(_c, "id"))
                conv_removed += 1
        except Exception:
            pass
    print(f"  conversations swept: {conv_removed}")
    for _g in own_groups:
        if _g.get("id") and _letta_delete_group(base_url, password, _g["id"]):
            print("  managed group removed: 1")
    for _aid in sidecar_ids:
        try:
            _sc = client.agents.retrieve(agent_id=_aid)
            if str(getattr(_sc, "name", "")).startswith(NAME_PREFIX):
                client.agents.delete(agent_id=_aid)
                print("  sidecar agent removed: 1")
            else:
                print("  warning: sidecar not hearth-probe-* — left in place",
                      file=sys.stderr)
        except Exception:
            pass

    # --- Destructive step ---
    client.agents.delete(agent_id=live_agent_id)

    post = list(client.agents.list(name=name))
    if post:
        die(
            "Letta delete returned but agent still appears in "
            "list(name=...) — aborting state update so the operator "
            "can investigate"
        )

    # The warm proxy's on-disk state for the probe and its sidecars
    # (<state-dir>/<alias>/<key>.json|.bin, WARM_WAKE Phase 3). Best-effort.
    try:
        _ws = warm_state.sweep([live_agent_id, *sidecar_ids])
        if _ws["removed"] or _ws["errors"]:
            print(f"  warm state: {_ws['removed']} file(s) removed"
                  + (f", {_ws['errors']} could not be" if _ws["errors"] else ""))
    except Exception as exc:
        print(f"  warning: warm-state sweep failed ({type(exc).__name__})", file=sys.stderr)

    # Now-unattached blocks (the probe's own per-agent blocks, captured above).
    # Best-effort per block; never aborts the teardown. Mirrors being_lifecycle.
    if block_ids is None:
        print("  blocks: attachment was unreadable — left in place",
              file=sys.stderr)
    elif block_ids:
        # FIP-1: retain a captured block still attached to ANOTHER live agent —
        # client.blocks.delete is a GLOBAL delete, so removing a shared block would
        # destroy it for that agent. The probe's own group/worker/main agent are
        # all deleted above, so any block still attached belongs to a different
        # live agent; only the probe's OWN blocks are removed. Unreadable
        # attachment set -> retain all (preservation-safe, matching the branch
        # above). Identical discipline to being_lifecycle (FIP-1, one change).
        try:
            live_attached = _attached_block_ids(client)
            recheck_ok = True
        except Exception:
            # R2-002: unreadable inventory -> retain ALL + flag incomplete.
            live_attached, recheck_ok = set(), False
            blocks_inventory_incomplete = True
        removed = retained = 0
        for bid in block_ids:
            if not recheck_ok or bid in live_attached:
                retained += 1
                continue
            try:
                client.blocks.delete(bid)
                removed += 1
            except Exception as exc:
                failed_block_ids.append(bid)   # R2-003: verified at the end
                print(f"  warning: a block could not be removed "
                      f"({type(exc).__name__}) — left in place", file=sys.stderr)
        if not recheck_ok:
            print(f"  blocks: attachment recheck unavailable — retained all "
                  f"{len(block_ids)} in place (none deleted)", file=sys.stderr)
        else:
            tail = (f" (retained {retained} still held by another live agent)"
                    ) if retained else ""
            print(f"  blocks: removed {removed}/{len(block_ids)}{tail}")
    else:
        print("  blocks: none")

    # The archival archive(s) captured above, now that the probe's agents are
    # deleted. One another agent still links is shared and kept; a failure is
    # reported (stderr, the marker line, the NOTE at the end) and never stops
    # the delete — the agent is already gone. Mirrors being_lifecycle.
    archives_incomplete = soa.teardown_archives(
        client, base_url, password, archive_ids)

    # (c) Deregister this probe's per-probe tools BEFORE the verify (R2-003) so
    # the verify can confirm they are actually gone. _deregister_tools guards each
    # tool against live attachment, so a tool still attached to another live agent
    # is skipped (retained) without aborting the delete.
    probe_tools = _get_probe_tools(client, name)
    if probe_tools:
        print(f"  deregistering {len(probe_tools)} per-probe tool(s)...")
        s, f = _deregister_tools(client, probe_tools, dry_run=False)
        print(f"  tool deregistration: {s} ok, {f} failed/skipped")
    else:
        print("  no per-probe tools to deregister.")

    # (g) VERIFY the substrate BEFORE removing the local recovery anchors and
    # BEFORE logging "full removal" (R2-003). Mirrors being_lifecycle: explicit
    # outcomes — verified-gone / verified-retained (shared with a live agent —
    # FIP-1, NOT residue) / residue / UNVERIFIABLE (a query that FAILED, never
    # silently "no residue"). This teardown never verified BLOCKS or TOOLS before
    # (GPT-NEW-010 was only ever mirrored into being_lifecycle); it does now.
    # Probe-scoped, NOT a global 0/0/0 — other probes/beings may be live.
    residue: list[str] = []
    unverifiable: list[str] = []
    try:
        _live_agents = list(client.agents.list())
        _live_ids = {getattr(a, "id", None) for a in _live_agents}
        _named_live = any(getattr(a, "name", None) == name for a in _live_agents)
    except Exception:
        _live_ids, _named_live = None, None
    if _live_ids is None:
        unverifiable.append("agent inventory")
    else:
        if _named_live:
            residue.append("main agent")
        if any(_aid in _live_ids for _aid in sidecar_ids):
            residue.append("sidecar agent")
    for _aid in swept_agents:
        # BUG-06: residue is a group this probe (or its worker) still MANAGES.
        try:
            if any(_g.get("manager_agent_id") == _aid
                   for _g in _letta_groups_for(base_url, password, _aid)):
                residue.append("managed group"); break
        except Exception:
            unverifiable.append("managed group"); break
    for _aid in swept_agents:
        try:
            if list(client.conversations.list(agent_id=_aid, limit=1)):
                residue.append("conversation"); break
        except Exception:
            unverifiable.append("conversation"); break
    # Blocks: the EXACT captured own-block set (a block still on a live agent is
    # retained/shared; a captured block whose delete FAILED and is unshared is
    # orphaned residue; anything else was deleted globally -> gone).
    # NOTE: an agent-ALREADY-GONE probe never reaches this main verify — a
    # status='active' YAML with no live agent hits the quarantine-on-contradiction
    # gate above, and a deleted/quarantined one routes to _delete_clean_residue
    # (the honest residue-cleanup path). So live_agent_id is always set here.
    if blocks_inventory_incomplete:
        unverifiable.append("blocks (attachment inventory incomplete — retained all)")
    elif block_ids:
        try:
            attached_now = _attached_block_ids(client)
            for bid in block_ids:
                if bid in attached_now:
                    continue
                if bid in failed_block_ids:
                    residue.append("block(s)"); break
        except Exception:
            unverifiable.append("block(s)")
    # Tools: a probe tool still registered AND attached to no live agent should
    # have been deregistered; one a live sibling still uses is retained.
    try:
        surviving_tools = _get_probe_tools(client, name)
        if surviving_tools:
            attached_tool_ids = _attached_tool_ids(client)
            if any(getattr(t, "id", None) not in attached_tool_ids
                   for t in surviving_tools):
                residue.append("tool(s)")
    except Exception:
        unverifiable.append("tool(s)")

    problems = sorted(set(residue)) + [
        f"UNVERIFIABLE: {u}" for u in sorted(set(unverifiable))]
    if problems:
        die("teardown verification failed — " + ", ".join(problems)
            + " (scaffold + manifest left in place for inspection/retry)")

    # Substrate verified clean -> NOW remove the LOCAL recovery anchors and record
    # the removal. No deletion record, no status: deleted tombstone. Removes the
    # probe's OWN dir (the designed .af export location); ad-hoc .af copies
    # elsewhere are out of routine teardown scope and are not swept here.
    turn_records_removed = _purge_turn_records(name)
    _remove_artifact_dir(name, artifact_dir)
    _remove_orchestra_artifacts(name, dry_run=False)
    try:
        manifest_path.unlink()
    except OSError as exc:
        die(f"could not remove manifest {manifest_path}: {error_surface.brief(exc)}")

    print(f"deleted probe: {name}  (full removal)")
    print(f"  live_turns:           {live_turns}")
    print(f"  removed manifest:     {manifest_path}")
    print(f"  removed artifact dir: {artifact_dir}")
    print(f"  removed turn records: {turn_records_removed}")
    if archives_incomplete:
        print("  NOTE: this probe's archival memory store could not all be "
              "removed or checked — the residue report counts what is left "
              "(sweep: scripts/sweep_orphan_archives.py)")
        log_action("delete", name, "ok (full removal; archive(s) may be left — "
                                   "see the residue report)")
    else:
        log_action("delete", name, "ok (full removal)")

    # Informational, last: the shared Community Space is report-only.
    _report_community_contributions(name, dry_run=False)
    return 0


@_lifecycle_locked_cmd
def cmd_quarantine(args: argparse.Namespace) -> int:
    name: str = args.name
    reason: str = args.reason

    manifest_path, manifest = load_manifest(name)
    status = str(manifest.get("status", ""))
    if status in ("quarantined", "deleted"):
        die(f"refusing to quarantine: status is already {status!r}")

    manifest["status"] = "quarantined"
    manifest["quarantine_reason"] = reason
    manifest["quarantined_at"] = utc_now_iso()
    write_manifest(manifest_path, manifest)
    log_action("quarantine", name, reason)

    print(f"quarantined probe: {name}")
    print(f"  reason:         {reason}")
    print(
        "  note: further lifecycle operations on this probe are refused "
        "until Steward review."
    )
    return 0


# --- doctor: read-only audit ---------------------------------------------
#
# doctor never deletes, deregisters, quarantines, or writes anything. It
# reads the probe manifests, the on-disk being scaffolds, and the live
# Letta agent/tool lists, then prints a cross-check report. It is the test
# oracle for the W13 cleanup work that follows — so it must over-report
# rather than act. Liveness is determined by agent *name* (probe agents
# follow name == being-name == agent-name), which lets the audit avoid
# handling or printing any agent IDs.

# Shared built-in memory tools. These are attached to many agents and are
# never per-probe; doctor recognizes and skips them, never flagging them.
BUILTIN_MEMORY_TOOLS = (
    "core_memory_append",
    "core_memory_replace",
    "archival_memory_search",
    "archival_memory_insert",
)


def _doctor_fetch_letta() -> tuple[set[str] | None, list[str] | None]:
    """Read-only fetch of live agent names and global tool names.

    Returns (live_agent_names, tool_names). Either element is None when
    its Letta call failed, so the report can degrade to 'unknown' rather
    than falsely flagging everything as stale. Both lists are deduped by
    id (Letta 0.16.7 returns duplicate rows), falling back to name when an
    id is absent. Never returns or prints any agent or tool IDs.
    """
    env = load_env()
    base_url = env.get("LETTA_BASE_URL", "http://127.0.0.1:8283")
    password = env.get("LETTA_SERVER_PASSWORD")
    if not password:
        die("LETTA_SERVER_PASSWORD missing from .env.letta")
    client = Letta(base_url=base_url, api_key=password)

    live_names: set[str] | None
    try:
        seen: set[str] = set()
        names: set[str] = set()
        for a in client.agents.list():
            aid = getattr(a, "id", None)
            nm = getattr(a, "name", None)
            key = aid if aid is not None else f"name:{nm}"
            if key in seen:
                continue
            seen.add(key)
            if nm:
                names.add(nm)
        live_names = names
    except Exception as exc:
        print(
            f"warning: could not list Letta agents ({error_surface.brief(exc)}); "
            "liveness checks will report UNKNOWN",
            file=sys.stderr,
        )
        live_names = None

    tool_names: list[str] | None
    try:
        seen_t: set[str] = set()
        tnames: list[str] = []
        for t in client.tools.list():
            tid = getattr(t, "id", None)
            nm = getattr(t, "name", None)
            key = tid if tid is not None else f"name:{nm}"
            if key in seen_t:
                continue
            seen_t.add(key)
            if nm:
                tnames.append(nm)
        tool_names = tnames
    except Exception as exc:
        print(
            f"warning: could not list Letta tool registry ({error_surface.brief(exc)}); "
            "tool-orphan section will be skipped",
            file=sys.stderr,
        )
        tool_names = None

    return live_names, tool_names


def _doctor_probe_tool_target(tool_name: str) -> tuple[str, str] | None:
    """Map a per-probe tool name to (ident_token, agent_name), or None.

    Per-probe tools are named '<family>_hearth_probe_<slug>' (the agent
    name with hyphens sanitized to underscores). The marker must sit on an
    underscore boundary (or at the very start of the name) so this is an
    anchored suffix match, not a loose substring match — that prevents
    'hearth_probe_01' from also catching 'hearth_probe_011'.

    ident_token is the sanitized tail ('hearth_probe_<slug>'); agent_name
    restores the hyphens ('hearth-probe-<slug>'). Returns None for any
    tool that is not a per-probe tool (e.g. 'probe_filesystem', which
    lacks the 'hearth_probe_' marker, or the shared built-in tools).
    """
    marker = "hearth_probe_"
    idx = tool_name.find(marker)
    if idx == -1:
        return None
    if idx > 0 and tool_name[idx - 1] != "_":
        return None
    token = tool_name[idx:]
    if token == marker:  # nothing after the marker
        return None
    agent_name = token.replace("_", "-")
    return token, agent_name


def _doctor_inspect_api_beings_filter() -> str:
    """Best-effort, read-only check of how server.py /api/beings filters.

    Reads (never modifies) server.py and inspects the list_beings handler
    to report whether status: probe beings are filtered out. Degrades to a
    'verify manually' message if the file or handler can't be located.
    """
    server_path = REPO_ROOT / "server.py"
    if not server_path.is_file():
        return "server.py not found — verify manually"
    try:
        text = server_path.read_text(encoding="utf-8")
    except OSError:
        return "server.py unreadable — verify manually"
    idx = text.find("def list_beings")
    if idx == -1:
        return "list_beings handler not found in server.py — verify manually"
    window = text[idx:idx + 2000]
    filters_archived = "archived" in window
    mentions_probe = (
        '"probe"' in window or "'probe'" in window or "status: probe" in window
    )
    if filters_archived and not mentions_probe:
        return (
            "filters ONLY status=='archived'; status: probe beings are NOT "
            "filtered, so dead-agent probe YAMLs WOULD still appear "
            "in the Sessions dropdown (stale entries listed above are real)"
        )
    if filters_archived and mentions_probe:
        return (
            "references both 'archived' and 'probe' — verify manually that "
            "dead-agent probe YAMLs are excluded"
        )
    return "could not determine archived/probe filtering — verify manually"


def cmd_doctor(args: argparse.Namespace) -> int:
    now = datetime.now(timezone.utc)
    live_names, tool_names = _doctor_fetch_letta()

    def liveness(name: str) -> bool | None:
        if live_names is None:
            return None
        return name in live_names

    def live_label(name: str) -> str:
        state = liveness(name)
        if state is None:
            return "agent liveness UNKNOWN"
        return "agent live" if state else "agent GONE"

    print("=" * 72)
    print("PROBE DOCTOR — read-only audit")
    print(f"generated:  {utc_now_iso()}")
    print(f"probes dir: {PROBES_DIR}")
    print(f"beings dir: {BEINGS_ROOT}")
    print("=" * 72)

    # --- Load probe manifests once (used by Section A and the summary) ---
    manifests: list[dict] = []
    if PROBES_DIR.is_dir():
        for path in sorted(PROBES_DIR.glob("*.yaml")):
            try:
                data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            except (OSError, yaml.YAMLError) as exc:
                manifests.append({"name": path.stem, "error": error_surface.brief(exc)})
                continue
            if not isinstance(data, dict):
                manifests.append(
                    {"name": path.stem, "error": "not a YAML mapping"}
                )
                continue
            manifests.append(
                {
                    "name": str(data.get("name", path.stem)),
                    "status": str(data.get("status", "-")),
                    "expires_at": str(data.get("expires_at", "-")),
                    "error": None,
                }
            )
    valid_manifests = [m for m in manifests if not m.get("error")]

    # === SECTION A — MANIFEST vs. LETTA CROSS-CHECK ======================
    print()
    print("SECTION A — MANIFEST vs. LETTA CROSS-CHECK")
    print("-" * 72)
    stale: list[str] = []
    ghost: list[str] = []
    expired_live: list[str] = []
    malformed = [m for m in manifests if m.get("error")]
    for m in valid_manifests:
        name = m["name"]
        status = m["status"]
        st = liveness(name)
        if status in ("live", "expired") and st is False:
            stale.append(name)
        if status in ("deleted", "quarantined") and st is True:
            ghost.append(name)
        if status == "live" and m["expires_at"] not in ("-", "", "None"):
            if parse_created_at(m["expires_at"]) < now:
                expired_live.append(name)

    print(f"  manifests scanned: {len(valid_manifests)}")
    if malformed:
        print("  malformed manifests (could not parse — skipped):")
        for m in malformed:
            print(f"    - {m['name']}: {m['error']}")
    print()
    print("  Stale manifests (status live/expired but Letta agent GONE):")
    for n in stale:
        print(f"    - {n}")
    if not stale:
        print("    none")
    print()
    print("  Ghost agents (status deleted/quarantined but agent STILL LIVE):")
    for n in ghost:
        print(f"    - {n}")
    if not ghost:
        print("    none")
    print()
    print("  Expired-but-live (status live, expires_at in the past):")
    for n in expired_live:
        print(f"    - {n}")
    if not expired_live:
        print("    none")
    if live_names is None:
        print()
        print(
            "  NOTE: Letta unreachable — stale/ghost checks are UNKNOWN "
            "(expired-but-live is date-only and remains valid)."
        )

    # === SECTION B — DISK ORPHANS ========================================
    print()
    print("SECTION B — DISK ORPHANS")
    print("-" * 72)

    # B1: artifact dirs in probes/ with no corresponding manifest.
    manifest_stems = (
        {p.stem for p in PROBES_DIR.glob("*.yaml")}
        if PROBES_DIR.is_dir()
        else set()
    )
    orphan_dirs: list[str] = []
    if PROBES_DIR.is_dir():
        for entry in sorted(PROBES_DIR.iterdir()):
            if entry.is_dir() and entry.name not in manifest_stems:
                orphan_dirs.append(entry.name)
    print("  Manifest-less artifact dirs in probes/:")
    for d in orphan_dirs:
        print(f"    - {d}  (no {d}.yaml manifest)")
    if not orphan_dirs:
        print("    none")

    # B2: beings/ top-level entries (names only — never descend).
    being_yaml_stems: set[str] = set()
    being_dirs: set[str] = set()
    print()
    print("  /mnt/vault/beings/ top-level entries (names only):")
    if BEINGS_ROOT.is_dir():
        for p in sorted(BEINGS_ROOT.iterdir(), key=lambda x: x.name):
            if p.is_file() and p.suffix == ".yaml":
                being_yaml_stems.add(p.stem)
            elif p.is_dir():
                being_dirs.add(p.name)
            print(f"    {p.name}")
    else:
        print("    (beings dir not found)")

    def being_status(stem: str) -> str:
        """Read only the `status` field of a probe being YAML.

        Restricted to names doctor already classifies as a probe so
        resident YAML contents are never read or printed.
        """
        path = BEINGS_ROOT / f"{stem}.yaml"
        if not path.is_file():
            return "(no being YAML)"
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            return "(unreadable)"
        if not isinstance(data, dict):
            return "(not a mapping)"
        return str(data.get("status", "-"))

    # Leftover probe scaffolds: YAML present but agent gone and not deleted.
    leftover: list[tuple[str, str]] = []
    probe_yaml_stems = sorted(
        s for s in being_yaml_stems if s.startswith(NAME_PREFIX)
    )
    for stem in probe_yaml_stems:
        st = liveness(stem)
        status = being_status(stem)
        if st is False and status not in ("deleted", "quarantined"):
            leftover.append((stem, status))

    # Scaffold dirs with no being YAML at all (e.g. model-matrix-01).
    scaffold_no_manifest = sorted(
        d
        for d in being_dirs
        if d.startswith(NAME_PREFIX) and d not in being_yaml_stems
    )

    print()
    print("  Leftover probe scaffolds (YAML present, agent gone, not deleted):")
    for stem, status in leftover:
        print(f"    - {stem}  (yaml status: {status}; {live_label(stem)})")
    if not leftover:
        print("    none")

    print()
    print("  Scaffold dirs with NO being YAML (manifest-less scaffold):")
    for d in scaffold_no_manifest:
        print(f"    - {d}  ({live_label(d)})")
    if not scaffold_no_manifest:
        print("    none")

    # === SECTION C — ORPHANED TOOL REGISTRY ==============================
    print()
    print("SECTION C — ORPHANED TOOL REGISTRY")
    print("-" * 72)
    per_probe: dict[str, set[str]] = {}
    orphaned: dict[str, set[str]] = {}
    attached: dict[str, set[str]] = {}
    unknown: dict[str, set[str]] = {}
    total_orphaned = 0
    if tool_names is None:
        print("  skipped — could not read the Letta tool registry")
    else:
        builtins_present = sorted(
            t for t in set(tool_names) if t in BUILTIN_MEMORY_TOOLS
        )
        for t in tool_names:
            target = _doctor_probe_tool_target(t)
            if target is None:
                continue
            _, agent_name = target
            per_probe.setdefault(agent_name, set()).add(t)

        for agent_name, tools in per_probe.items():
            st = liveness(agent_name)
            if st is True:
                attached[agent_name] = tools
            elif st is False:
                orphaned[agent_name] = tools
            else:
                unknown[agent_name] = tools
        total_orphaned = sum(len(v) for v in orphaned.values())

        print(
            f"  Orphaned per-probe tools (no live agent): "
            f"{total_orphaned} across {len(orphaned)} ident(s)"
        )
        for agent_name in sorted(orphaned):
            print(f"    {agent_name}:")
            for t in sorted(orphaned[agent_name]):
                print(f"      - {t}")
        if not orphaned:
            print("    none")

        if unknown:
            print()
            print(
                "  Per-probe tools with UNKNOWN owner liveness "
                "(agent list unavailable):"
            )
            for agent_name in sorted(unknown):
                print(f"    {agent_name}: {len(unknown[agent_name])} tool(s)")

        print()
        print(
            "  Per-probe tools still attached to a LIVE probe agent "
            "(normal, not orphaned):"
        )
        for agent_name in sorted(attached):
            print(f"    {agent_name}: {len(attached[agent_name])} tool(s)")
        if not attached:
            print("    none")

        print()
        print("  Shared built-in memory tools (recognized, never flagged):")
        for t in builtins_present:
            print(f"    - {t}  (skipped)")
        if not builtins_present:
            print("    none present")

    # === SECTION D — DROPDOWN VISIBILITY AUDIT ===========================
    print()
    print("SECTION D — DROPDOWN VISIBILITY AUDIT")
    print("-" * 72)
    probe_beings: list[str] = []
    if BEINGS_ROOT.is_dir():
        for path in sorted(BEINGS_ROOT.glob("*.yaml")):
            try:
                data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            except (OSError, yaml.YAMLError):
                continue
            if isinstance(data, dict) and str(data.get("status", "")) == "probe":
                probe_beings.append(path.stem)

    stale_dropdown: list[str] = []
    print("  Beings with status: probe (drive the Sessions dropdown):")
    for stem in probe_beings:
        st = liveness(stem)
        if st is True:
            print(
                f"    - {stem}: would appear in Sessions dropdown — "
                "agent live (OK)"
            )
        elif st is False:
            print(
                f"    - {stem}: would appear in Sessions dropdown — "
                "AGENT GONE (stale, should be hidden)"
            )
            stale_dropdown.append(stem)
        else:
            print(
                f"    - {stem}: status: probe — liveness UNKNOWN "
                "(Letta unreachable)"
            )
    if not probe_beings:
        print("    none found")
    print()
    print(f"  /api/beings filter (server.py): {_doctor_inspect_api_beings_filter()}")

    # === SECTION F — ORPHAN RESIDUE (blocks + Orchestra) =================
    print()
    print("SECTION F — ORPHAN RESIDUE (blocks + Orchestra)")
    print("-" * 72)

    # F1 — orphan Letta blocks (attached to zero live agents). Reuses
    # sweep_orphan_blocks' detector so 'orphan' has ONE definition. Labels +
    # counts only — never a block id or value.
    n_orphan_blocks: int | str = "UNKNOWN"
    print("  Orphan Letta blocks (attached to zero live agents):")
    try:
        from sweep_orphan_blocks import orphan_blocks, BOILERPLATE_LABELS
        env = load_env()
        _c = Letta(base_url=env.get("LETTA_BASE_URL", "http://127.0.0.1:8283"),
                   api_key=env.get("LETTA_SERVER_PASSWORD"))
        orphans = orphan_blocks(_c)
        n_orphan_blocks = len(orphans)
        by_label: dict[str, int] = {}
        for b in orphans:
            lbl = getattr(b, "label", None) or "(unlabeled)"
            by_label[lbl] = by_label.get(lbl, 0) + 1
        for lbl in sorted(by_label):
            tag = "" if lbl in BOILERPLATE_LABELS else "  (non-boilerplate — review)"
            print(f"    {by_label[lbl]:>4}  {lbl}{tag}")
        if not orphans:
            print("    none")
    except Exception as exc:
        print(f"    UNKNOWN — could not read block registry ({type(exc).__name__})")

    # F2 — orphan Orchestra artifacts: lease/floor/pause/ledger/runlogs whose
    # <name> has NO being scaffold (the agency1-class gap the block sweep
    # misses). Reuses find_orphan_orchestra; owner set reuses SECTION B's
    # being_yaml_stems ∪ being_dirs (includes probe scaffolds), so a probe/being
    # mid-turn is never flagged.
    orch_orphans = find_orphan_orchestra(being_yaml_stems | being_dirs)

    print()
    print("  Orphan Orchestra artifacts (no live being scaffold for <name>):")
    for kind, nm in sorted(orch_orphans):
        print(f"    - {kind}: {nm}")
    if not orch_orphans:
        print("    none")
    n_orch_orphans = len(orch_orphans)
    print()
    print("  (orphan conversations are not enumerable globally on 0.16.7 — they")
    print("   are covered by the teardown leak-check, not the doctor.)")

    # === SECTION E — SUMMARY =============================================
    print()
    print("SECTION E — SUMMARY")
    print("-" * 72)
    n_live = sum(1 for m in valid_manifests if m["status"] == "live")
    n_deleted = sum(1 for m in valid_manifests if m["status"] == "deleted")
    n_quar = sum(1 for m in valid_manifests if m["status"] == "quarantined")
    print(
        f"  Total manifests: {len(valid_manifests)} "
        f"(live: {n_live}, deleted: {n_deleted}, quarantined: {n_quar}, "
        f"expired-but-live: {len(expired_live)})"
    )
    print(f"  Manifest-less artifact dirs: {len(orphan_dirs)}")
    print(
        f"  Leftover being scaffolds: {len(leftover) + len(scaffold_no_manifest)} "
        f"(yaml-present: {len(leftover)}, no-yaml: {len(scaffold_no_manifest)})"
    )
    if tool_names is None:
        print("  Orphaned tools: UNKNOWN (Letta tool registry unavailable)")
    else:
        print(
            f"  Orphaned tools: {total_orphaned} total across "
            f"{len(orphaned)} ident(s)"
        )
    print(f"  Dropdown stale entries: {len(stale_dropdown)}")
    print(f"  Orphan Letta blocks: {n_orphan_blocks}")
    print(f"  Orphan Orchestra artifacts: {n_orch_orphans}")

    print()
    print("DO NOT ACT — doctor output only. No cleanup has been performed.")
    return 0


# --- Step 3: tool deregistration helpers ---------------------------------
#
# These power `cleanup` and the post-delete tool teardown. The destructive
# call (client.tools.delete) only ever runs from _deregister_tools with
# dry_run=False, and only after the live-attachment guard clears. Tool IDs
# are masked to the last 8 chars on output; agent IDs are never printed.

def _ident_to_suffix(ident: str) -> str:
    """'hearth-probe-session-01' -> '_hearth_probe_session_01'.

    The leading underscore anchors the match on a token boundary so an
    ident never matches a longer one (e.g. -01 vs -011).
    """
    return "_" + ident.replace("-", "_")


def _get_probe_tools(client: Letta, ident: str) -> list:
    """Return global tools whose names end with this ident's suffix.

    ident is hyphen form ('hearth-probe-<slug>'). Read-only; no side
    effects. Deduped by tool id (Letta 0.16.7 returns duplicate rows).
    Shared built-in memory tools are never returned.
    """
    suffix = _ident_to_suffix(ident)
    seen: set[str] = set()
    matched: list = []
    for t in client.tools.list():
        tid = getattr(t, "id", None)
        nm = getattr(t, "name", None) or ""
        key = tid if tid is not None else f"name:{nm}"
        if key in seen:
            continue
        seen.add(key)
        if nm in BUILTIN_MEMORY_TOOLS:
            continue
        # A suffix is not ownership for a row that belongs to no being. The
        # house's standing tools carry bare names — a being called `webpage`
        # has the suffix `_webpage`, which `read_webpage` ends with (`to` /
        # `room` / `day` meet go_to / leave_room / end_day the same way) —
        # and Letta's own rows do too (`search` meets web_search and
        # conversation_search). Neither is ever a per-being tool, so neither
        # is ever selected here, whatever the being is called.
        if nm in STANDING_TOOL_NAMES:
            continue
        # Letta's own rows are known by type. A row that arrives with NO type
        # is skipped only when its name is one of Letta's shared tools; any
        # other suffix match with a missing type is still this being's, so a
        # real per-being row is never left behind.
        ttype = getattr(t, "tool_type", None)
        if isinstance(ttype, str):
            if ttype != "custom":
                continue
        elif nm in LETTA_SHARED_TOOL_NAMES:
            continue
        if nm.endswith(suffix):
            matched.append(t)
    return matched


def _attached_tool_ids(client: Letta) -> set[str]:
    """Set of tool ids currently attached to ANY live Letta agent.

    Iterates live agents and their attached tools. The basis for the
    deregistration safety guard: a tool attached to a live agent must
    never be removed.
    """
    attached: set[str] = set()
    for a in client.agents.list():
        aid = getattr(a, "id", None)
        if not aid:
            continue
        for t in client.agents.tools.list(agent_id=aid, limit=1000):
            tid = getattr(t, "id", None)
            if tid:
                attached.add(tid)
    return attached


def _attached_block_ids(client: Letta) -> set[str]:
    """Set of block ids currently attached to ANY live Letta agent — the FIP-1
    basis for the block-deletion safety guard (mirror _attached_tool_ids). A block
    still attached to a live agent must never be deleted: client.blocks.delete is a
    GLOBAL delete, so removing a shared block would destroy it for that agent.

    ALL-OR-NOTHING (R2-002): a destructive decision must not run off a partial
    inventory. If ANY live agent's blocks cannot be enumerated we RAISE (rather
    than silently drop that agent and return a set the caller reads as complete) —
    a block only that unreadable sibling holds would otherwise be globally deleted.
    The caller retains every captured block on this raise and marks the teardown
    incomplete. An EMPTY list is fine (nothing attached); only a THROW is
    'unreadable'."""
    attached: set[str] = set()
    for a in client.agents.list():
        aid = getattr(a, "id", None)
        if not aid:
            continue
        try:
            rows = list(client.agents.blocks.list(agent_id=aid))
        except Exception as exc:
            raise RuntimeError(
                "attachment inventory incomplete — a live agent's blocks could "
                f"not be enumerated ({type(exc).__name__}); retaining all") from exc
        for b in rows:
            bid = getattr(b, "id", None)
            if bid:
                attached.add(bid)
    return attached


def _check_live_attachment(client: Letta, tool_ids) -> bool:
    """True if ANY of tool_ids is attached to a live Letta agent.

    Fail-safe: if attachment state cannot be read, returns True (treat as
    attached) so callers refuse to deregister rather than risk removing a
    tool still in use.
    """
    ids = [t for t in tool_ids if t]
    if not ids:
        return False
    try:
        attached = _attached_tool_ids(client)
    except Exception as exc:
        print(
            f"warning: could not verify live tool attachment ({error_surface.brief(exc)}); "
            "treating as attached (refusing to deregister)",
            file=sys.stderr,
        )
        return True
    return any(tid in attached for tid in ids)


def _mask_id(tool_id) -> str:
    """Mask a tool id to its last 8 characters for display."""
    s = str(tool_id) if tool_id is not None else ""
    return f"...{s[-8:]}" if len(s) >= 8 else (s or "(no id)")


def _deregister_tools(
    client: Letta, tools: list, dry_run: bool = True
) -> tuple[int, int]:
    """Deregister per-probe tools. Returns (successes, failures).

    dry_run=True: print a table (tool name, masked tool id, ident); make
    NO destructive call; write nothing; return (0, 0).
    dry_run=False: refuse any tool currently attached to a live agent
    (per-tool skip, counted as a failure), otherwise call
    client.tools.delete(tool_id=...). Each outcome is printed and appended
    to the lifecycle log. Per-tool errors are caught so one failure does
    not abort the batch.
    """
    if not tools:
        print("  (no tools to deregister)")
        return (0, 0)

    ordered = sorted(tools, key=lambda x: getattr(x, "name", "") or "")

    if dry_run:
        print("  would deregister (tool / masked id / ident):")
        for t in ordered:
            nm = getattr(t, "name", "") or "(unnamed)"
            target = _doctor_probe_tool_target(nm)
            ident = target[1] if target else "(unknown)"
            print(
                f"    {nm}   id {_mask_id(getattr(t, 'id', None))}   {ident}"
            )
        return (0, 0)

    # --- commit mode (destructive) ---
    try:
        attached: set[str] | None = _attached_tool_ids(client)
    except Exception as exc:
        print(
            f"warning: could not read live tool attachments ({error_surface.brief(exc)}); "
            "refusing to deregister any tool this run",
            file=sys.stderr,
        )
        attached = None  # treat all as attached -> skip everything

    successes = 0
    failures = 0
    for t in ordered:
        nm = getattr(t, "name", "") or "(unnamed)"
        tid = getattr(t, "id", None)
        if attached is None or (tid and tid in attached):
            reason = (
                "attachment unknown"
                if attached is None
                else "attached to a live agent"
            )
            print(f"    SKIP {nm} — {reason}; not deregistered")
            log_action("deregister", nm, f"skipped: {reason}")
            failures += 1
            continue
        try:
            client.tools.delete(tool_id=tid)
            print(f"    OK   {nm} — deregistered")
            log_action("deregister", nm, "ok")
            successes += 1
        except Exception as exc:
            print(f"    FAIL {nm} — {error_surface.brief(exc)}")
            log_action("deregister", nm, f"error: {error_surface.brief(exc)}")
            failures += 1
    print(
        f"  deregistration complete: {successes} ok, "
        f"{failures} failed/skipped"
    )
    return (successes, failures)


def cmd_cleanup(args: argparse.Namespace) -> int:
    """Plan (and, with --commit, perform) tool deregistration.

    Dry-run by default — lists cleanable orphaned tools per ident plus disk
    residue and writes nothing. --commit performs deregistration after an
    explicit YES confirmation and the live-attachment guard. --ident scopes
    to one ident.
    """
    commit: bool = args.commit
    only_ident: str | None = args.ident

    # Build a client once. Read-only unless --commit. Mirrors cmd_delete.
    env = load_env()
    base_url = env.get("LETTA_BASE_URL", "http://127.0.0.1:8283")
    password = env.get("LETTA_SERVER_PASSWORD")
    if not password:
        die("LETTA_SERVER_PASSWORD missing from .env.letta")
    client = Letta(base_url=base_url, api_key=password)

    # Live agent names (graceful) and global tool objects (graceful).
    try:
        seen_a: set[str] = set()
        live_names: set[str] | None = set()
        for a in client.agents.list():
            aid = getattr(a, "id", None)
            nm = getattr(a, "name", None)
            key = aid if aid is not None else f"name:{nm}"
            if key in seen_a:
                continue
            seen_a.add(key)
            if nm:
                live_names.add(nm)
    except Exception as exc:
        print(
            f"warning: could not list Letta agents ({error_surface.brief(exc)}); liveness UNKNOWN",
            file=sys.stderr,
        )
        live_names = None

    try:
        seen_t: set[str] = set()
        tool_objs: list | None = []
        for t in client.tools.list():
            tid = getattr(t, "id", None)
            nm = getattr(t, "name", None)
            key = tid if tid is not None else f"name:{nm}"
            if key in seen_t:
                continue
            seen_t.add(key)
            if nm:
                tool_objs.append(t)
    except Exception as exc:
        print(
            f"warning: could not list Letta tool registry ({error_surface.brief(exc)})",
            file=sys.stderr,
        )
        tool_objs = None

    def liveness(agent_name: str) -> bool | None:
        if live_names is None:
            return None
        return agent_name in live_names

    def names_of(tools: list) -> list[str]:
        return sorted(getattr(x, "name", "") or "" for x in tools)

    mode = "COMMIT" if commit else "dry run (no changes made)"
    print("=" * 72)
    print(f"PROBE CLEANUP — {mode}")
    print(f"generated: {utc_now_iso()}")
    if only_ident:
        print(f"scope: --ident {only_ident}")
    print("=" * 72)

    # === SECTION 1 — ORPHANED TOOLS ======================================
    print()
    print("SECTION 1 — ORPHANED TOOLS")
    print("-" * 72)
    cleanable: dict[str, list] = {}
    selected: dict[str, list] = {}
    total = 0
    if tool_objs is None:
        print("  skipped — could not read the Letta tool registry")
    else:
        per_probe: dict[str, list] = {}
        for t in tool_objs:
            nm = getattr(t, "name", "") or ""
            # Defensive: a shared built-in must never enter the plan, even
            # if its name somehow matched the per-probe suffix pattern.
            if nm in BUILTIN_MEMORY_TOOLS:
                continue
            target = _doctor_probe_tool_target(nm)
            if target is None:
                continue
            _, agent_name = target
            per_probe.setdefault(agent_name, []).append(t)

        for agent_name, tools in per_probe.items():
            if only_ident and agent_name != only_ident:
                continue
            if liveness(agent_name) is not False:
                # Live owner, or unknown (Letta unreachable): not an orphan
                # we would act on. Only confirmed-dead owners are cleanable.
                continue
            cleanable[agent_name] = tools

        if cleanable:
            for agent_name in sorted(cleanable):
                print(f"  ident: {agent_name}")
                print(
                    "    tools that would be deregistered: "
                    f"{', '.join(names_of(cleanable[agent_name]))}"
                )
                print("    guard check: no live agent ✓")
                print("    guard check: not a shared built-in ✓")
        else:
            print("  (no cleanable orphaned tools)")

        selected = dict(cleanable)
        total = sum(len(v) for v in selected.values())

        print()
        print(f"  Total tools that would be deregistered: {total}")
        if live_names is None:
            print(
                "  NOTE: Letta agent list unavailable — orphan "
                "classification is UNKNOWN; nothing would be acted on."
            )

    # === SECTION 2 — DISK ORPHANS ========================================
    print()
    print("SECTION 2 — DISK ORPHANS")
    print("-" * 72)

    manifest_stems = (
        {p.stem for p in PROBES_DIR.glob("*.yaml")}
        if PROBES_DIR.is_dir()
        else set()
    )
    artifact_orphans = []
    if PROBES_DIR.is_dir():
        for entry in sorted(PROBES_DIR.iterdir()):
            if entry.is_dir() and entry.name not in manifest_stems:
                artifact_orphans.append(entry.name)

    being_yaml_stems: set[str] = set()
    being_dirs: set[str] = set()
    if BEINGS_ROOT.is_dir():
        for p in BEINGS_ROOT.iterdir():
            if p.is_file() and p.suffix == ".yaml":
                being_yaml_stems.add(p.stem)
            elif p.is_dir():
                being_dirs.add(p.name)
    scaffold_orphans = sorted(
        d
        for d in being_dirs
        if d.startswith(NAME_PREFIX) and d not in being_yaml_stems
    )

    print("  Items that would require Steward confirmation before cleanup:")
    any_manual = False
    for d in artifact_orphans:
        print(
            f"    - {d} artifact dir (no manifest — manual review required)"
        )
        any_manual = True
    for d in scaffold_orphans:
        print(
            f"    - {d} being scaffold (no manifest — manual review required)"
        )
        any_manual = True
    if not any_manual:
        print("    none")

    # Flatten the selected idents into one tool list for the plan/action.
    selected_tools: list = []
    for tools in selected.values():
        selected_tools.extend(tools)

    # === DEREGISTRATION PLAN / ACTION ====================================
    if not commit:
        print()
        print("DEREGISTRATION PLAN (dry run)")
        print("-" * 72)
        if tool_objs is None:
            print("  (tool registry unavailable)")
        else:
            _deregister_tools(client, selected_tools, dry_run=True)
        print()
        print(
            "DRY RUN — no changes made. Re-run with --commit to deregister "
            "the tools listed above."
        )
        return 0

    # --- COMMIT (destructive) ---
    print()
    print("COMMIT — tool deregistration")
    print("-" * 72)
    if tool_objs is None:
        die("cannot commit: Letta tool registry unavailable")
    if not selected_tools:
        print("  nothing to deregister.")
        return 0
    try:
        reply = input(
            f"Type YES to confirm tool deregistration for "
            f"{len(selected_tools)} tools: "
        )
    except EOFError:
        reply = ""
    if reply.strip() != "YES":
        print("  aborted — confirmation not given (no changes made).")
        return 1

    # Safety guard: never proceed if any selected tool is live-attached.
    selected_ids = [getattr(t, "id", None) for t in selected_tools]
    if _check_live_attachment(client, selected_ids):
        print(
            "  ABORT: one or more selected tools are attached to a live "
            "agent. Run doctor and investigate before cleanup.",
            file=sys.stderr,
        )
        return 2

    successes, failures = _deregister_tools(client, selected_tools, dry_run=False)
    log_action("cleanup", "(registry)", f"{successes} ok, {failures} failed")
    print()
    print(
        f"CLEANUP COMPLETE — {successes} deregistered, "
        f"{failures} failed/skipped."
    )
    return 0 if failures == 0 else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="probe_lifecycle.py",
        description=(
            "Manage probe lifecycle manifests in /mnt/vault/probes/."
        ),
    )
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    p_list = subparsers.add_parser("list", help="List registered probes")
    p_list.add_argument(
        "--show-ids",
        action="store_true",
        help="Append the agent_id column to the table",
    )
    p_list.set_defaults(func=cmd_list)

    p_register = subparsers.add_parser(
        "register", help="Register a new probe"
    )
    p_register.add_argument("--name", required=True)
    p_register.add_argument(
        "--category",
        required=True,
        choices=("api-behavior", "payload", "smoke"),
    )
    p_register.add_argument("--purpose", required=True)
    p_register.add_argument(
        "--ttl-hours",
        type=int,
        default=None,
        help="Override the category default TTL in hours",
    )
    p_register.set_defaults(func=cmd_register)

    p_delete = subparsers.add_parser(
        "delete",
        help=("Delete a probe (with live-state safety checks). Also removes "
              "per-being Orchestra artifacts under /mnt/vault/orchestra/ and "
              "reports (never deletes) shared Community Space contributions."),
    )
    p_delete.add_argument("--name", required=True)
    p_delete.add_argument(
        "--force",
        action="store_true",
        help=(
            "Override Steward-review gates: allow full deletion of a probe "
            "whose manifest status is 'quarantined' (after Steward review), "
            "and override the live-state turn-cap quarantine with a loud "
            "warning. Does NOT bypass scaffold-safety checks, agent_id "
            "mismatch, or YAML corruption checks."
        ),
    )
    p_delete.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "Run all pre-flight checks and print what delete would do "
            "(the removal plan, or the quarantine/abort reason) without "
            "deleting the agent, removing the scaffold, or writing "
            "anything. Combinable with --force."
        ),
    )
    p_delete.set_defaults(func=cmd_delete)

    p_quarantine = subparsers.add_parser(
        "quarantine",
        help="Manually quarantine a probe (excluded from lifecycle ops)",
    )
    p_quarantine.add_argument("--name", required=True)
    p_quarantine.add_argument("--reason", required=True)
    p_quarantine.set_defaults(func=cmd_quarantine)

    p_doctor = subparsers.add_parser(
        "doctor",
        help=(
            "Read-only audit: cross-check manifests, disk scaffolds, live "
            "Letta agents, and the global tool registry (no changes made)"
        ),
    )
    p_doctor.set_defaults(func=cmd_doctor)

    p_cleanup = subparsers.add_parser(
        "cleanup",
        help=(
            "Plan (and with --commit, perform) deregistration of orphaned "
            "per-probe tools; reports disk residue. Dry-run by default."
        ),
    )
    p_cleanup.add_argument(
        "--commit",
        action="store_true",
        help=(
            "Perform deregistration. Prompts for an explicit YES and "
            "refuses any tool attached to a live agent. Without this flag, "
            "cleanup is a read-only dry run."
        ),
    )
    p_cleanup.add_argument(
        "--ident",
        default=None,
        help="Scope cleanup to a single probe ident (e.g. hearth-probe-rung2-01).",
    )
    p_cleanup.set_defaults(func=cmd_cleanup)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
