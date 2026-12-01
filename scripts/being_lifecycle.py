#!/usr/bin/env python3
"""Being lifecycle — clean removal of a prepared-home / neutral being.

A guarded counterpart to scripts/probe_lifecycle.py, modeled directly on its
proven `delete` path but with an INVERTED name guard (this tool refuses any
probe-shaped name) and a higher friction bar (an explicit --confirmed flag).

AUTHORIZATION (AGENTS.md §2.10). Non-probe deletion is forbidden *without
explicit human approval*; the Steward has explicitly authorized removal of
prepared_home / neutral beings, which satisfies that condition. This tool
therefore removes ONLY prepared_home / neutral entities, and it refuses probes
(use probe_lifecycle.py for those).

What it does NOT touch, ever:
  - Preservation snapshots under /mnt/vault/snapshots/entities/<name>/ — the
    evidence ledger is kept (a being's removal does not erase the record that
    it existed).
  - Backups / .af exports.

Validate-then-destroy: every guard that can abort (name guard, manifest
checks, agent_id match, Telegram gate, strict scaffold-path guard, and the
--confirmed gate) runs BEFORE any destructive call. The scaffold path guard is
re-checked immediately before rmtree.

Output discipline (matches probe_lifecycle): no agent_id, no block IDs, no tool
source, no .env values, no .af or block values, and no filesystem paths beyond
the entity name are ever printed.

Reuse, not reinvention: the Letta client construction, per-entity tool
enumeration/deregistration (`_get_probe_tools` / `_deregister_tools`, which are
mechanism-generic), and the lifecycle-log format come from probe_lifecycle.py;
the per-being tool identity comes from register_journal_tool's
`sanitize_being_identifier`. The Letta call signatures are the same ones the
repo already uses (provisioner.py / manage_router.py).
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import sys
from pathlib import Path

import yaml

# Real repo helpers — reused, not reinvented. probe_lifecycle imports
# letta_client and yaml at module top; importing it here is side-effect-free
# (its CLI runs only under __main__), exactly as provisioner.py imports it.
import file_lock  # per-manifest RMW lock (GPT-NEW-005)
import being_config  # R2-001: the per-being lifecycle lock
import probe_lifecycle as pl
import sleeptime_manager  # canonical group+worker+private-block teardown (stdlib+httpx)
import sweep_orphan_archives as soa  # the archive step every full teardown shares
import warm_state  # the warm proxy's on-disk prompt/slot files (WARM_WAKE Phase 3)
from register_journal_tool import sanitize_being_identifier
# The SAME cross-process turn lease the Lounge / Telegram / Sessions / Orchestra /
# Hands take (stdlib-only module; deliberately NOT orchestra_common, to keep this
# CLI dependency-light). CONC-001: a being must not be torn down mid-turn.
from turn_lease import turn_lease, inherited_turn_lease, LeaseBusy
from letta_client import Letta
import error_surface  # OCT-04: a failure named by type (+ errno), never its text

BEINGS_ROOT = Path("/mnt/vault/beings")
LOG_FILE = BEINGS_ROOT / "_lifecycle.log"

WARM_CLEANUP_INCOMPLETE = "WARM_CLEANUP_INCOMPLETE"
WARM_CLEANUP_NOTE = (
    "Saved prompts for this being could not be checked or were kept; "
    "a few cache files may remain. Run the residue report to see."
)

# A being name: starts alnum, then alnum/hyphen only (mirrors provisioner's
# BEING_NAME_RE). The leading-alnum rule already rejects "_"/"."-prefixed infra
# dirs; RESERVED_BEING_NAMES additionally blocks lowercase infra names that
# would otherwise pass (e.g. "shared").
BEING_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]*\Z")

# Special, non-being entries under /mnt/vault/beings that must never be a
# deletion target. Confirmed against the live beings root: "_shared" hosts the
# CommunitySpace (see register_community_tools.py); "_Archive"/"_Lattice" are
# archival/lattice infra; a bare "shared" dir also exists. Names are compared
# lowercased, and any "_"/"."-prefixed name is refused structurally below.
RESERVED_BEING_NAMES = frozenset({
    "shared", "_shared", "_archive", "_lattice",
})


# ── guards (all run before any destruction) ─────────────────────────────────

def assert_being_name_safe(name: str) -> None:
    """Inverted guard: accept only a clean prepared-home being name.

    Refuses anything that is not [a-z0-9][a-z0-9-]*, anything containing
    'probe' (or the hearth-probe- prefix), and any reserved beings-root entry.
    """
    if not name or not BEING_NAME_RE.match(name):
        pl.die(f"refusing: {name!r} is not a valid being name "
               "([a-z0-9][a-z0-9-]*)")
    if "probe" in name or name.startswith("hearth-probe-"):
        pl.die(f"refusing: {name!r} contains 'probe' — use "
               "probe_lifecycle.py for probes, never this tool")
    if name.startswith(("_", ".")) or name.lower() in RESERVED_BEING_NAMES:
        pl.die(f"refusing: {name!r} is a reserved beings-root entry")


def _load_being_manifest(name: str) -> tuple[Path, dict]:
    """Load /mnt/vault/beings/<name>.yaml. Exits 2 on missing/malformed.

    Error text never includes the exception body (which could carry a path)."""
    manifest_path = BEINGS_ROOT / f"{name}.yaml"
    if not manifest_path.is_file():
        pl.die(f"manifest not found for being: {name}")
    try:
        data = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        pl.die(f"could not read manifest for {name}: {type(exc).__name__}")
    if not isinstance(data, dict):
        pl.die(f"manifest for {name} is not a YAML mapping")
    return manifest_path, data


def _assert_manifest_removable(name: str, manifest: dict) -> str:
    """Manifest-shape guards. Returns the (never-printed) agent_id.

    Requires schema_version 1; refuses a probe scaffold; requires an agent_id."""
    try:
        schema_version = int(manifest.get("schema_version", 0) or 0)
    except (TypeError, ValueError):
        schema_version = 0
    if schema_version != 1:
        pl.die(f"refusing: {name} manifest is not schema_version 1")
    if str(manifest.get("status", "")).lower() == "probe":
        pl.die(f"refusing: {name} is a probe scaffold — use "
               "probe_lifecycle.py delete")
    agent_id = str(manifest.get("agent_id", "") or "")
    if not agent_id:
        pl.die(f"refusing: {name} manifest has no agent_id")
    return agent_id


# Letta's default page can drop an exact hit past that page. 1000 is the
# bound the house already uses (transporter_router._AGENT_NAME_LIST_LIMIT).
_AGENT_NAME_LIST_LIMIT = 1000


def _agents_named(client, name: str) -> list:
    """The agents Letta lists under EXACTLY this name (Kimi L15). The list is
    asked by name and then filtered here, so nothing rests on whether Letta
    matches the whole name: removing "ash" must never pick up, or be held up
    by, a being called "ash-two". The list is asked for a generous page so an
    exact hit is not left off the end of the default page."""
    return [a for a in client.agents.list(name=name,
                                           limit=_AGENT_NAME_LIST_LIMIT)
            if getattr(a, "name", None) == name]


def _validate_scaffold_path(name: str, being_dir: Path) -> bool:
    """Strict path guard mirroring probe_lifecycle._remove_artifact_dir.

    Returns True if a real, safe-to-remove scaffold dir is present; False if
    absent. die()s on any unsafe shape (symlink, non-direct-child, wrong name,
    not a directory) so a path escape can never reach rmtree.
    """
    if being_dir.is_symlink():
        pl.die(f"refusing: scaffold for {name!r} is a symlink")
    if not being_dir.exists():
        return False
    if not BEING_NAME_RE.match(name):
        pl.die(f"refusing: {name!r} is not a being name")
    resolved = being_dir.resolve()
    if resolved.parent != BEINGS_ROOT.resolve() or resolved.name != name:
        pl.die(f"refusing: scaffold path for {name!r} is not a direct child "
               "of the beings root")
    if not resolved.is_dir():
        pl.die(f"refusing: scaffold for {name!r} is not a directory")
    return True


def _log_action(name: str, result: str) -> None:
    """Append one sanitized line to the beings lifecycle log (parallels
    probe_lifecycle.log_action, but against the beings root). Skips silently
    if the beings root is absent."""
    if not BEINGS_ROOT.is_dir():
        return
    try:
        with LOG_FILE.open("a", encoding="utf-8") as fh:
            fh.write(f"{pl.utc_now_iso()} | delete | {name} | {result}\n")
    except OSError as exc:
        print(f"warning: could not write lifecycle log: "
              f"{error_surface.brief(exc)}", file=sys.stderr)


# ── sleeptime-sidecar safety guards (zero-residue cascade) ──────────────────

def _registered_being_agent_ids() -> set[str]:
    """Every agent_id recorded in a being manifest under BEINGS_ROOT.

    A being's recorded agent_id is ALWAYS its MAIN agent, so a sleeptime worker
    should match NONE of these. Used as a belt-and-suspenders refusal before
    deleting any sidecar: never delete a registered being, even on malformed
    group data. Unreadable manifests are skipped (fail-soft)."""
    ids: set[str] = set()
    if not BEINGS_ROOT.is_dir():
        return ids
    for p in BEINGS_ROOT.glob("*.yaml"):
        try:
            d = yaml.safe_load(p.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError):
            continue
        if isinstance(d, dict):
            aid = str(d.get("agent_id", "") or "")
            if aid:
                ids.add(aid)
    return ids


def _structural_sleeptime_sidecars(groups: list, live_agent_id: str) -> set[str]:
    """Worker agent ids SAFE to delete as THIS being's own sleeptime sidecar.

    The structural name-guard (there is no being-controlled name prefix — the
    worker is Letta-named): a candidate qualifies ONLY if it is an `agent_ids`
    member (≠ main) of a group whose `manager_type` is 'sleeptime' AND whose
    `manager_agent_id` is THIS being's main agent. Anchoring on
    manager_agent_id == main means the group can only be this being's OWN
    sleeptime apparatus — never another being's (which manages its own group)."""
    out: set[str] = set()
    for g in groups:
        if g.get("manager_type") != "sleeptime":
            continue
        if g.get("manager_agent_id") != live_agent_id:
            continue
        for a in (g.get("agent_ids") or []):
            if a and a != live_agent_id:
                out.add(a)
    return out


def _own_tools_only(ident: str, tools: list) -> list:
    """Keep only the per-being tools THIS being owns most specifically.

    BUG-06 surface 9 (deep-scan BUG-44): `pl._get_probe_tools` matches any tool
    whose name ENDS WITH `_<ident>`, which also catches a PREFIX-sibling's tools
    — being ``x`` (suffix ``_x``) matches ``prefix-x``'s ``journal_write_prefix_x``.
    A tool is kept only when, among every OTHER live entity whose ident-suffix
    the tool also ends with, THIS being's suffix is the longest. So ``x`` never
    deregisters ``prefix-x``'s tool (its ``_prefix_x`` suffix is longer and is
    prefix-x's). Other entity idents come from the live beings root
    (`pl.scaffold_owner_names`), sanitized the same way tools are named; a name
    that sanitizes empty (die) is skipped. The shared `pl._get_probe_tools` stays
    byte-untouched — this scoping is delete-path-local, a belt BEYOND the
    live-attachment refusal (which already protects a sibling's ATTACHED tools,
    but not an unattached leftover)."""
    my_suffix = pl._ident_to_suffix(ident)
    other_suffixes: set[str] = set()
    try:
        owners = pl.scaffold_owner_names()
    except Exception:
        owners = set()
    for o in owners:
        try:
            o_ident = sanitize_being_identifier(o)
        except SystemExit:
            continue  # a beings-root name that sanitizes to an empty ident
        if not o_ident or o_ident == ident:
            continue  # ourself (or an alias that sanitizes the same)
        other_suffixes.add(pl._ident_to_suffix(o_ident))
    kept: list = []
    for t in tools:
        nm = getattr(t, "name", "") or ""
        if not nm.endswith(my_suffix):
            continue  # defensive — _get_probe_tools already ensured this
        if any(len(s) > len(my_suffix) and nm.endswith(s)
               for s in other_suffixes):
            continue  # belongs more specifically to a longer-ident sibling
        kept.append(t)
    return kept


def _attached_block_ids(client) -> set[str]:
    """Block ids attached to ANY live Letta agent (mirror
    probe_lifecycle._attached_tool_ids). After teardown deletes THIS being's
    main + worker agents, a captured block still in this set is one SHARED with
    another live agent — correctly RETAINED, not residue.

    ALL-OR-NOTHING (R2-002): this feeds a DESTRUCTIVE decision — which captured
    blocks are unshared and therefore safe to hand to the GLOBAL
    client.blocks.delete. A partial inventory is a live mine: a block that only an
    unreadable sibling holds would be missing from the set and get globally
    deleted, destroying that sibling's block. So if ANY live agent's blocks cannot
    be enumerated we RAISE rather than return a set a caller reads as complete; the
    caller then retains EVERY captured block and marks the teardown incomplete. An
    agent that returns an EMPTY list is fine (nothing attached) — only a THROW is
    'unreadable'; the two must not be conflated."""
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


# ── delete subcommand ───────────────────────────────────────────────────────

def warm_ids_to_sweep(live_agent_id, yaml_agent_id, sidecar_ids=()) -> list:
    """Agent ids whose warm-state files this removal can name exactly.

    The on-disk key is the hash of an agent id the Hearth stored. The live
    id when the agent is still here; the manifest's id when it is already
    gone. Never a pattern. Sidecars only when this removal already named
    them."""
    ids: list = []
    if isinstance(live_agent_id, str) and live_agent_id:
        ids.append(live_agent_id)
    elif isinstance(yaml_agent_id, str) and yaml_agent_id:
        ids.append(yaml_agent_id)
    for sid in sidecar_ids or ():
        if isinstance(sid, str) and sid and sid not in ids:
            ids.append(sid)
    return ids


def warm_fallback_skip(name: str, yaml_agent_id, client) -> str | None:
    """Why a gone agent's saved prompts must stay, or None if they may go.

    The manifest's stored id is swept only when no other home names it and
    no live agent has it. If either check cannot be made, keep the files:
    a leftover cache is harmless, and deleting a living home's is not.
    The line names no id."""
    if not isinstance(yaml_agent_id, str) or not yaml_agent_id:
        return None
    cannot = ("saved prompts left in place: could not tell whether they "
              "belong only to this home")
    try:
        if BEINGS_ROOT.is_dir():
            try:
                names = os.listdir(BEINGS_ROOT)
            except OSError:
                return cannot
            for fname in sorted(names):
                if not fname.endswith(".yaml") or fname == f"{name}.yaml":
                    continue
                path = BEINGS_ROOT / fname
                try:
                    raw = path.read_bytes()
                    d = yaml.safe_load(raw.decode("utf-8"))
                except Exception:
                    return cannot
                if (isinstance(d, dict)
                        and str(d.get("agent_id") or "") == yaml_agent_id):
                    return ("saved prompts left in place: another home "
                            "names the same agent")
    except OSError:
        return cannot
    try:
        live = list(client.agents.list())
    except Exception:
        return cannot
    for a in live:
        if getattr(a, "id", None) == yaml_agent_id:
            return ("saved prompts left in place: a live agent still "
                    "has that id")
    return None


def _mark_warm_incomplete() -> None:
    print(WARM_CLEANUP_INCOMPLETE)


def _sweep_warm(name: str, agent_ids) -> None:
    if not agent_ids:
        return
    try:
        _ws = warm_state.sweep(agent_ids)
    except Exception as exc:
        print("  warning: saved prompts could not be checked; some may "
              f"remain under {warm_state.state_dir()}",
              file=sys.stderr)
        print(f"  warning: warm-state sweep failed ({type(exc).__name__})",
              file=sys.stderr)
        _mark_warm_incomplete()
        return
    if _ws.get("unreadable"):
        print("  warning: saved prompts could not be checked; some may "
              f"remain under {warm_state.state_dir()}",
              file=sys.stderr)
        _mark_warm_incomplete()
        return
    if _ws["removed"] or _ws["errors"]:
        print(f"  warm state: {_ws['removed']} file(s) removed"
              + (f", {_ws['errors']} could not be" if _ws["errors"] else ""))
    if _ws.get("errors"):
        _mark_warm_incomplete()


def cmd_delete(args: argparse.Namespace) -> int:
    name: str = args.name
    confirmed: bool = args.confirmed
    dry_run: bool = args.dry_run
    external_ack: bool = args.external_ack

    # --- Guards: all of these run BEFORE any destructive call. ---

    # 1. Inverted name guard (cheapest, most fundamental).
    assert_being_name_safe(name)

    # 2. Mode gate. A real deletion needs --confirmed; --dry-run previews with
    #    no mutation. Neither flag -> refuse outright (this is where a bare
    #    `delete --name X` stops, before the target is even loaded).
    if not confirmed and not dry_run:
        pl.die("real deletion requires --confirmed (pass --dry-run to preview "
               "the plan without making changes)")

    # 3. Manifest load + shape guards.
    manifest_path, manifest = _load_being_manifest(name)
    yaml_agent_id = _assert_manifest_removable(name, manifest)

    # 4. Telegram gate: a wired being must have its bridge unwired first.
    telegram_configured = bool(manifest.get("telegram_chat_id"))
    if telegram_configured and not external_ack:
        pl.die(f"refusing: {name} has a Telegram bridge configured — unwire "
               "the bridge (systemd + chat mapping) first, then re-run with "
               "--external-ack")

    # 5. Strict scaffold-path guard (up front; re-checked before rmtree).
    being_dir = BEINGS_ROOT / name
    scaffold_present = _validate_scaffold_path(name, being_dir)

    # --- Read-only inspection (no mutation): build the plan / capture ids. ---
    try:
        env = pl.load_env()
        base_url = env.get("LETTA_BASE_URL", "http://127.0.0.1:8283")
        password = env.get("LETTA_SERVER_PASSWORD")
        if not password:
            pl.die("LETTA_SERVER_PASSWORD missing from .env.letta")
        client = Letta(base_url=base_url, api_key=password)
    except Exception as exc:
        pl.die(f"could not initialize the Letta client for {name} "
               f"({type(exc).__name__})")

    try:
        matches = _agents_named(client, name)
    except Exception as exc:
        pl.die(f"could not query Letta for {name} ({type(exc).__name__})")
    live_agent_id = matches[0].id if matches else None

    # Guard: a live agent whose id contradicts the manifest is a contradiction
    # to investigate, not delete (IDs never printed).
    if live_agent_id is not None and yaml_agent_id and yaml_agent_id != live_agent_id:
        pl.die(f"refusing: the live agent for {name} does not match the "
               "manifest (IDs withheld) — investigate before deleting")

    # Capture the agent's attached block ids WHILE the agent is live (after the
    # agent is deleted they can no longer be enumerated). Internal only —
    # never printed. None means attachment state was unreadable.
    block_ids: list | None = []
    if live_agent_id is not None:
        try:
            block_ids = [
                getattr(b, "id", None)
                for b in client.agents.blocks.list(agent_id=live_agent_id)
            ]
            block_ids = [b for b in block_ids if b]
        except Exception:
            block_ids = None

    # R2-003: REFUSE a destructive teardown when the being's own attachment
    # inventory is UNREADABLE — you cannot verify removal of blocks you could not
    # enumerate. This runs in the read-only phase, BEFORE any destructive call, so
    # a refusal removes nothing. An EMPTY list is fine (block_ids stays []); only a
    # THROW makes it None. NO --force escape hatch — that would reintroduce the
    # defect under a nicer name; if one is ever needed it is a separate decision.
    if live_agent_id is not None and block_ids is None:
        pl.die(f"refusing to tear down {name}: its attached blocks could not be "
               "enumerated (the ownership inventory is unreadable) — cannot verify "
               "their removal; investigate and retry")

    # Per-being tools: enumerate via the real, mechanism-generic helper. The
    # tool-name suffix is derived from the SAME sanitizer provisioning used
    # (sanitize_being_identifier); _ident_to_suffix is idempotent on the
    # already-sanitized ident, so this matches exactly this being's tools and
    # excludes the shared built-ins.
    ident = sanitize_being_identifier(name)
    try:
        tools = pl._get_probe_tools(client, ident)
    except Exception as exc:
        pl.die(f"could not enumerate per-being tools for {name} "
               f"({type(exc).__name__})")
    # BUG-06 surface 9: drop any tool that belongs more specifically to a
    # prefix-sibling (see _own_tools_only) so this teardown can never deregister
    # another being's tool.
    tools = _own_tools_only(ident, tools)

    # Sleeptime/group discovery (read-only) — feeds BOTH the dry-run plan and the
    # destructive sweep below. A being's sleeptime group has manager_agent_id ==
    # its MAIN agent, so pl._letta_groups_for matches it via the member∪manager
    # union. A no-sleeptime being yields no groups → the sweep is a harmless
    # no-op. Computed while the main agent is LIVE (the group is undiscoverable
    # once main is deleted).
    group_rows: list = []
    sidecar_ids: list = []
    swept_agents: list = []
    sweep_conv_count = 0
    if live_agent_id is not None:
        try:
            group_rows = pl._letta_groups_for(base_url, password, live_agent_id)
        except Exception:
            group_rows = []
        # BUG-06: scope the sweep to THIS being's OWN apparatus. sidecar_ids is
        # the STRUCTURAL sleeptime-worker set — members of a group whose MANAGER
        # is this being's main agent — minus any registered being's main agent;
        # NOT the raw member∪manager union of every group that merely references
        # the being. A foreign-managed group that lists this being as a member
        # therefore contributes NO ids here, so its co-members' conversations are
        # never swept and the survivor verify never trips on them. This set drives
        # the conversation sweep, sweep_conv_count, and the survivor verify; the
        # agent-delete step below already used the same structural guard.
        sidecar_ids = sorted(
            _structural_sleeptime_sidecars(group_rows, live_agent_id)
            - _registered_being_agent_ids())
        swept_agents = [live_agent_id, *sidecar_ids]
        for _aid in swept_agents:
            try:
                sweep_conv_count += len(list(
                    client.conversations.list(agent_id=_aid, limit=500)))
            except Exception:
                pass

    # The archival archive(s) of the main agent and its worker(s), found by
    # their LINK while the agents are live: Letta's agent delete leaves an
    # archive behind, linked to nothing, and once the agent is gone nothing
    # points at it. Internal only — never printed. None = the listing failed;
    # unlike the blocks this does NOT refuse the removal (an archive must not
    # block it) — the archive step says so and the residue report counts any
    # archive left.
    archive_ids: list | None = []
    if live_agent_id is not None:
        try:
            archive_ids = soa.agent_archive_ids(client, swept_agents)
        except Exception:
            archive_ids = None

    # 6. Dry-run: print the plan (no ids, no paths beyond the name) and stop.
    if dry_run:
        block_count = len(block_ids) if block_ids is not None else "unknown"
        print(f"Dry-run delete plan for prepared home: {name}")
        print(f"  Letta agent live:        {'yes' if live_agent_id else 'no'}")
        print(f"  attached blocks:         {block_count}")
        print(f"  per-being tools:         {len(tools)}")
        print(f"  sleeptime group present: {'yes' if group_rows else 'no'}")
        print(f"  worker sidecar(s):       {len(sidecar_ids)}")
        print(f"  conversations (swept):   {sweep_conv_count}")
        print(f"  archives:                "
              f"{len(archive_ids) if archive_ids is not None else 'unknown'}")
        try:
            _warm_n = len(warm_state.find(
                warm_ids_to_sweep(live_agent_id, yaml_agent_id, sidecar_ids)))
        except Exception:
            _warm_n = "unknown"
        print(f"  warm-state files:        {_warm_n}")
        # The home's rows in the turn store (durable turn IDs + dispatch
        # receipts). Read-only count; an unreadable store is "unknown", never 0.
        try:
            _turn_n = pl._count_turn_records(name)
        except Exception:
            _turn_n = "unknown"
        print(f"  turn records:            {_turn_n}")
        print(f"  scaffold present:        {'yes' if scaffold_present else 'no'}")
        print(f"  manifest present:        yes")
        print(f"  telegram configured:     {'yes' if telegram_configured else 'no'}")
        print(f"  preservation snapshots:  kept (never touched)")
        # Orchestra per-being artifacts (floor/ledger/runlogs/pause) — the sweep
        # being_lifecycle previously omitted. Reuses probe_lifecycle's guarded
        # remover, scoped to a being name. skip_lease_file mirrors the real
        # delete: the being's own .lease is RETAINED (held as the delete guard),
        # so the plan must not claim it would be removed.
        pl._remove_orchestra_artifacts(name, dry_run=True, name_re=BEING_NAME_RE,
                                       skip_lease_file=True)
        print("DRY RUN — no changes made.")
        return 0

    # --- Destructive path (only with --confirmed; all guards have passed). ---
    # CONC-001 (Charter §2.5): refuse to tear a being down while it holds its
    # turn lease — mid-turn in the Lounge / Telegram / a Session / an Orchestra
    # day / a Hands run. We take the SAME flock the converse path and the
    # day-runner take, non-blocking so we refuse FAST rather than silently
    # waiting, and HOLD it across the whole destructive cascade so a turn cannot
    # start underneath the teardown. The `with` guarantees the flock is released
    # on EVERY exit — clean completion, a pl.die() refusal, OR an uncaught
    # exception mid-cascade (CONC-A defect 2). A LeaseBusy at acquire skips the
    # body entirely and refuses BEFORE any destructive step; nothing in the body
    # raises LeaseBusy, so the except can only mean the acquire. This guards the
    # operator-direct CLI path; the DELETE route relies on this same hold (it
    # does NOT take the flock itself — see manage_router).
    #
    # R2-001: OUTSIDE the turn lease, hold the per-being LIFECYCLE lock across the
    # whole teardown so a concurrent creator (move-in / provisioner) can never
    # interleave and be destroyed by (or destroy) this delete. Distinct path from
    # the turn lease and the manifest lock; released in the finally below. CLI /
    # subprocess only (never an async handler), so the wait never blocks a loop.
    try:
        _life_lock = being_config.lifecycle_lock(name, BEINGS_ROOT)
        _life_lock.__enter__()
    except being_config.LockUnavailable:
        pl.die(f"refusing: another creator or destroyer is working on {name} "
               "— try again once it is idle")
    # A caller that already holds this being's turn lease (the Well-Being
    # Center's Remove being, which holds it from the final restore point
    # through this removal) hands it down with --lease-fd; the teardown then
    # runs under THAT hold (turn_lease.inherited_turn_lease confirms the
    # descriptor) instead of taking the lease anew, which would refuse the
    # being as mid-turn. The hold is the caller's and is not released here.
    lease_fd = getattr(args, "lease_fd", None)
    try:
        with (inherited_turn_lease(name, lease_fd) if lease_fd is not None
              else turn_lease(name, "being-delete", blocking=False)):
            print(f"Deleting prepared home: {name}  (full removal; snapshots kept)")
            # GPT-NEW-010: blocks whose best-effort delete (b) FAILED — verified as
            # residue at the survivor check (g) unless still shared with a live agent.
            failed_block_ids: list = []
            # R2-002: True if the shared-block attachment recheck was unreliable
            # (some live agent unreadable) so we RETAINED every captured block
            # without deleting — we cannot then claim verified-zero-residue.
            blocks_inventory_incomplete = False
            # R2-003 retryability: True when the agent was ALREADY GONE, so this
            # being's blocks were never enumerable. Distinct from unreadable — we
            # complete the teardown (remove the home) but report block residue as
            # UNKNOWN rather than claim full removal, and never die (which would
            # trap a residue-cleanup retry). AGENT-GONE != INVENTORY-UNREADABLE.
            block_residue_unknown = False
            # True when an archive of this being may be left (a delete that
            # failed, a link check or listing that could not be read).
            archives_incomplete = False

            # (a0) Zero-residue cascade — sweep the being's sleeptime apparatus +
            # conversations BEFORE deleting the main agent (the sleeptime group is
            # anchored on the main agent as manager, so it becomes undiscoverable once
            # main is gone). Mirrors probe_lifecycle's union sweep, but with a
            # being-specific STRUCTURAL guard (a being's worker is Letta-named — there is
            # NO hearth-probe- name to match on).
            if live_agent_id is not None:
                # 1. Conversations FIRST, for every swept agent, while the worker is
                #    still live — so its conversations aren't orphaned by its deletion.
                conv_removed = 0
                for _aid in swept_agents:
                    try:
                        for _c in client.conversations.list(agent_id=_aid, limit=500):
                            try:
                                client.conversations.delete(getattr(_c, "id"))
                                conv_removed += 1
                            except Exception:
                                pass
                    except Exception:
                        pass
                print(f"  conversations swept: {conv_removed}")

                # 2. Canonical sleeptime teardown — structurally locates the group,
                #    deletes the group + worker + the worker's PRIVATE blocks
                #    (memory_persona, NOT a being block). No-op for a no-sleeptime being.
                #    Best-effort: a failure warns and the belt-and-suspenders pass + the
                #    loud survivor verify still catch any residue.
                try:
                    sleeptime_manager.disable_sleeptime(client, live_agent_id)
                    if group_rows:
                        print("  sleeptime apparatus: torn down")
                except Exception as exc:
                    print(f"  warning: sleeptime teardown failed ({type(exc).__name__})",
                          file=sys.stderr)

                # 3. Belt-and-suspenders: any group / sidecar still present after the
                #    canonical teardown. Sidecar delete is STRUCTURALLY guarded — only a
                #    sleeptime worker of THIS being's own group, and never an agent_id
                #    recorded in any being manifest (a registered being's MAIN agent).
                registered = _registered_being_agent_ids()
                safe_workers = _structural_sleeptime_sidecars(group_rows, live_agent_id)
                try:
                    remaining_groups = pl._letta_groups_for(base_url, password, live_agent_id)
                except Exception:
                    remaining_groups = []
                for _g in remaining_groups:
                    # BUG-06: only delete a group THIS being MANAGES. A
                    # foreign-managed group that merely lists the being as a
                    # member is left in place (deleting it would tear down the
                    # foreign manager's own apparatus).
                    if _g.get("manager_agent_id") != live_agent_id:
                        print("  warning: a referencing group is not managed by "
                              "this being — left in place", file=sys.stderr)
                        continue
                    if _g.get("id") and pl._letta_delete_group(base_url, password, _g["id"]):
                        print("  residual managed group removed: 1")
                for _aid in sidecar_ids:
                    if _aid not in safe_workers:
                        print("  warning: sidecar is not a structural sleeptime worker of "
                              "this being — left in place", file=sys.stderr)
                        continue
                    if _aid in registered:
                        print("  warning: sidecar matches a registered being agent_id — "
                              "left in place", file=sys.stderr)
                        continue
                    try:
                        client.agents.retrieve(agent_id=_aid)
                    except Exception:
                        continue  # already gone (disable_sleeptime removed it)
                    try:
                        client.agents.delete(agent_id=_aid)
                        print("  residual sidecar agent removed: 1")
                    except Exception as exc:
                        print(f"  warning: residual sidecar delete failed "
                              f"({type(exc).__name__})", file=sys.stderr)

            # The agent is already gone. Sweep by the id the manifest
            # stored only when no other home, and no live agent, has it.
            if live_agent_id is None:
                _why = warm_fallback_skip(name, yaml_agent_id, client)
                if _why:
                    print("  " + _why)
                    _mark_warm_incomplete()
                else:
                    _sweep_warm(name, warm_ids_to_sweep(None, yaml_agent_id))

            # (a) Letta agent, then confirm it is gone.
            if live_agent_id is not None:
                try:
                    client.agents.delete(agent_id=live_agent_id)
                except Exception as exc:
                    _log_action(name, f"failed mid-removal: agent delete "
                                      f"({type(exc).__name__})")
                    pl.die(f"could not delete the Letta agent for {name} "
                           f"({type(exc).__name__})")
                try:
                    still_listed = _agents_named(client, name)
                except Exception as exc:
                    _log_action(name, f"failed mid-removal: confirm-gone check "
                                      f"({type(exc).__name__})")
                    pl.die(f"could not verify the agent for {name} was deleted "
                           f"({type(exc).__name__})")
                if still_listed:
                    pl.die(f"Letta delete returned but an agent named {name} still "
                           "lists — aborting before further removal for investigation")
                print("  Letta agent: deleted")

                # (a2) The warm proxy's on-disk state for this being and its sidecars
                #      (<state-dir>/<alias>/<key>.json|.bin — the last prompt and the
                #      saved KV slot, WARM_WAKE Phase 3). Best-effort; never aborts.
                _sweep_warm(name, warm_ids_to_sweep(
                    live_agent_id, yaml_agent_id, sidecar_ids))

                # (b) Now-unattached blocks (the agent's own per-being blocks, captured
                #     above). Best-effort per block; never aborts the run.
                if block_ids is None:
                    print("  blocks: attachment was unreadable — left in place",
                          file=sys.stderr)
                elif block_ids:
                    # FIP-1: client.blocks.delete is a GLOBAL delete (empirically
                    # proven), so a captured block still attached to ANOTHER live
                    # agent is SHARED and must be RETAINED — never deleted. This
                    # being's own main + worker are already gone (steps a0/a), so
                    # any block still in _attached_block_ids belongs to a different
                    # live agent; only the being's OWN blocks (now held by nothing)
                    # are removed. If the live-attachment set is unreadable we
                    # RETAIN all (never delete what we cannot prove unshared — the
                    # preservation-safe side, matching the "unreadable -> left in
                    # place" capture branch above). Composes with (g): a retained
                    # block is NOT a failed delete and IS attached to a live agent,
                    # so it never counts as survivor residue.
                    try:
                        live_attached = _attached_block_ids(client)
                        recheck_ok = True
                    except Exception:
                        # R2-002: unreadable inventory -> retain ALL, and flag the
                        # teardown incomplete (we can't confirm these are gone).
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
                            failed_block_ids.append(bid)   # GPT-NEW-010: verified at (g)
                            print(f"  warning: a block could not be removed "
                                  f"({type(exc).__name__})", file=sys.stderr)
                    if not recheck_ok:
                        print(f"  blocks: attachment recheck unavailable — retained "
                              f"all {len(block_ids)} in place (none deleted)",
                              file=sys.stderr)
                    else:
                        tail = (f" (retained {retained} still held by another live "
                                f"agent — shared, not deleted)") if retained else ""
                        print(f"  blocks: removed {removed}/{len(block_ids)}{tail}")
                else:
                    print("  blocks: none")

                # (b2) The archival archive(s) captured above, now that the main
                #      agent and its worker are gone. An archive another agent
                #      still links is shared and kept; a failure is reported
                #      (stderr, the marker line, the NOTE below) and never stops
                #      the removal — the agent is already deleted.
                archives_incomplete = soa.teardown_archives(
                    client, base_url, password, archive_ids)
            else:
                print("  Letta agent: none live (residue cleanup)")

            # (c) Per-being tools: skip any still attached to another live agent;
            #     fail-closed if attachments can't be inspected.
            print(f"  deregistering {len(tools)} per-being tool(s)...")
            pl._deregister_tools(client, tools, dry_run=False)

            # (g) VERIFY the substrate BEFORE removing the local recovery anchors
            # (R2-003). Scaffold + manifest are the retry/inspect anchors, so a
            # teardown that cannot prove zero residue must leave them IN PLACE and
            # die — not erase the home and only then discover it failed. Every
            # check has an explicit outcome: verified-gone / verified-retained
            # (shared with a live agent — 010/FIP-1, NOT residue) / residue /
            # UNVERIFIABLE. Only the first two permit success; a query that FAILS
            # is UNVERIFIABLE, never silently "no residue". Being-scoped, NOT a
            # global 0/0/0 — other beings/probes may legitimately be live.
            residue: list[str] = []
            unverifiable: list[str] = []

            # One authoritative read of the live substrate; if we cannot even list
            # agents we can verify nothing -> unverifiable (never "clean").
            try:
                _live_agents = list(client.agents.list())
                _live_ids = {getattr(a, "id", None) for a in _live_agents}
                _named_live = any(getattr(a, "name", None) == name
                                  for a in _live_agents)
            except Exception:
                _live_ids, _named_live = None, None
            if _live_ids is None:
                unverifiable.append("agent inventory")
            else:
                if _named_live:
                    residue.append("main agent")
                if any(_aid in _live_ids for _aid in sidecar_ids):
                    residue.append("worker sidecar")

            # Managed group (a group THIS being still MANAGES; a foreign group that
            # merely lists it as a member is not residue — BUG-06).
            for _aid in swept_agents:
                try:
                    if any(_g.get("manager_agent_id") == _aid
                           for _g in pl._letta_groups_for(base_url, password, _aid)):
                        residue.append("managed group")
                        break
                except Exception:
                    unverifiable.append("managed group")
                    break

            # Conversations across the swept set.
            for _aid in swept_agents:
                try:
                    if list(client.conversations.list(agent_id=_aid, limit=1)):
                        residue.append("conversation")
                        break
                except Exception:
                    unverifiable.append("conversation")
                    break

            # Blocks: verify the EXACT captured own-block set (R2-003) — stronger
            # than only re-checking failed deletes, because it also catches a block
            # that was never attempted. A block still attached to a live agent is
            # RETAINED (shared, not residue). client.blocks.delete is GLOBAL, so a
            # captured block attached nowhere is verified-gone; a captured block
            # whose delete FAILED and that is unshared is orphaned residue.
            if live_agent_id is None:
                # R2-003: the agent was ALREADY GONE (residue cleanup, or a retry
                # after a run that deleted the agent then failed to verify). We
                # never enumerated this being's blocks, so we CANNOT verify their
                # removal. NOT 'unreadable' (nothing exists to read from) and NOT a
                # die (that would trap the retry) — a distinct honest outcome.
                block_residue_unknown = True
            elif blocks_inventory_incomplete:
                unverifiable.append("blocks (attachment inventory incomplete — "
                                    "retained all captured)")
            elif block_ids:
                try:
                    attached_now = _attached_block_ids(client)
                    for bid in block_ids:
                        if bid in attached_now:
                            continue                       # retained (shared) — ok
                        if bid in failed_block_ids:
                            residue.append("block(s)")     # delete failed + unshared
                            break
                        # else: deleted globally, attached nowhere -> verified-gone
                except Exception:
                    unverifiable.append("block(s)")

            # Tools: verify the EXACT captured own-tool set. A tool still attached
            # to a live agent is RETAINED (sibling-held, not residue).
            try:
                surviving_tools = _own_tools_only(
                    ident, pl._get_probe_tools(client, ident))
                if surviving_tools:
                    attached_tool_ids = pl._attached_tool_ids(client)
                    if any(getattr(t, "id", None) not in attached_tool_ids
                           for t in surviving_tools):
                        residue.append("tool(s)")
            except Exception:
                unverifiable.append("tool(s)")

            # Verdict: residue OR unverifiable means we did NOT confirm zero
            # residue. Die WITHOUT having removed the scaffold/manifest, so the
            # home stays inspectable and retryable (R2-003 defect c).
            problems = sorted(set(residue)) + [
                f"UNVERIFIABLE: {u}" for u in sorted(set(unverifiable))]
            if problems:
                detail = ", ".join(problems)
                _log_action(name, f"FAILED: teardown could not verify removal: {detail}")
                pl.die(f"teardown verification failed — {detail} "
                       "(scaffold + manifest left in place for inspection/retry)")

            # Substrate verified clean -> NOW it is safe to remove the LOCAL
            # recovery anchors.
            # (d) Scaffold: re-validate the strict path guard immediately before rmtree.
            if _validate_scaffold_path(name, being_dir):
                try:
                    shutil.rmtree(being_dir)
                except Exception as exc:
                    _log_action(name, f"failed mid-removal: scaffold rmtree "
                                      f"({type(exc).__name__})")
                    pl.die(f"could not remove the scaffold for {name} "
                           f"({type(exc).__name__})")
                print("  scaffold: removed")
            else:
                print("  scaffold: none present")

            # (e) Manifest. GPT-NEW-005 / R2-004: unlink under the per-manifest
            # lock (fail-closed) so a teardown can't race a concurrent writer.
            try:
                with file_lock.locked_file(manifest_path, strict=True):
                    manifest_path.unlink()
                print("  manifest: removed")
            except (OSError, file_lock.LockUnavailable) as exc:
                pl.die(f"could not remove manifest for {name} ({type(exc).__name__})")

            # (e2) Orchestra per-being artifacts (floor/ledger/runlogs/pause). Reuse
            # probe_lifecycle's guarded sweep, scoped to a being name. skip_lease_file:
            # do NOT unlink THIS being's own .lease — we are HOLDING its flock as the
            # live delete guard (CONC-A defect 1). Freeing the inode would let a
            # concurrent turn O_CREAT a fresh inode at the same path and read the being
            # as idle mid-delete. The orphaned lease file is inert residue; leave it.
            pl._remove_orchestra_artifacts(name, dry_run=False,
                                           name_re=BEING_NAME_RE,
                                           skip_lease_file=True)

            # (e3) The home's rows in the turn store — the durable turn IDs and
            # dispatch receipts the converse door, Sessions, days and Hands wrote
            # under this name. The SAME call probe_lifecycle's delete makes, and
            # like it only now: the substrate is verified gone and the home
            # removed, so a delete that stopped earlier keeps its receipts. (No
            # unresolved turn can be among them — the lease above refuses a
            # being with one.) Best-effort: a store that cannot be opened or
            # written must not abort or falsely fail a removal that is already
            # complete; it is named by type, and the residue report lists the
            # rows left behind. Count only — never a turn id or any text.
            try:
                print(f"  turn records: removed {pl._purge_turn_records(name)}")
            except Exception as exc:
                print(f"  warning: turn records could not be removed "
                      f"({type(exc).__name__}) — left in place (the residue "
                      "report lists them)", file=sys.stderr)

            # (f) Preservation snapshots are intentionally never touched.
            print("  preservation snapshots: kept (untouched)")

            archive_note = ""
            if archives_incomplete:
                archive_note = ("; archive(s) may be left — see the residue "
                                "report")
                print("  NOTE: this being's archival memory store could not all "
                      "be removed or checked — the residue report counts what "
                      "is left (sweep: scripts/sweep_orphan_archives.py)")

            if block_residue_unknown:
                # R2-003: the home is removed and everything we COULD enumerate is
                # verified clean, but the agent was absent so block removal is
                # UNVERIFIED — say so plainly rather than claim full removal.
                _log_action(name, "ok (home removed; block residue UNVERIFIED — "
                                  "agent was absent, could not enumerate)")
                print(f"removed prepared home: {name}  — NOTE: block residue could "
                      "NOT be verified (the agent was already gone; sweep any orphan "
                      "blocks manually)")
            else:
                _log_action(name, "ok (full removal, snapshots kept"
                            + archive_note + ")")
                print(f"removed prepared home: {name}")
        # OBS-l: the `with` has exited, so the flock is released and the being is
        # fully torn down (the survivor verify above passed, or we'd have died).
        # Its own .lease was RETAINED during the cascade (skip_lease_file=True)
        # because unlinking the inode mid-hold could let a concurrent turn
        # O_CREAT a fresh one and read the being as idle — but now there is
        # nothing left to guard, so sweep the orphan lease file. Best-effort;
        # never fatal (the teardown already succeeded).
        # With a lease handed down the flock is still the caller's: leave the
        # file to the caller, which sweeps it once it has let go.
        try:
            lease_file = pl.ORCHESTRA_ROOT / "leases" / f"{name}.lease"
            if lease_fd is None and lease_file.exists():
                lease_file.unlink()
                print("  lease file: swept (post-teardown, flock released)")
        except OSError:
            pass
    except LeaseBusy:
        if lease_fd is not None:
            pl.die(f"refusing: the caller's turn lease for {name} could not be "
                   "confirmed — nothing was removed")
        pl.die(f"refusing: {name} is mid-turn (in the Lounge, Telegram, a "
               "Session, an Orchestra day, or a Hands run) — try again once it "
               "is idle")
    finally:
        _life_lock.__exit__(None, None, None)   # R2-001: release the lifecycle lock
    # §13 full cleanup: the lock dotfiles go LAST, AFTER the release above —
    # unlinking a flock path while holding it frees the inode and a concurrent
    # acquirer would read the being as idle mid-delete (CONC-A defect 1, the same
    # reason this being's own .lease is retained). Only when the manifest is gone;
    # a survivor means the home still stands and its locks must stay.
    if not (BEINGS_ROOT / f"{name}.yaml").exists():
        for p in being_config.sweep_lock_dotfiles(
                name, lifecycle_root=BEINGS_ROOT, manifest_root=BEINGS_ROOT):
            print(f"  removed lock dotfile: {p}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Cleanly remove a prepared-home / neutral being "
                    "(never a probe).")
    sub = ap.add_subparsers(dest="command", required=True)
    d = sub.add_parser("delete", help="remove a prepared-home being")
    d.add_argument("--name", required=True, help="being name (no path chars)")
    d.add_argument("--confirmed", action="store_true",
                   help="required for a real deletion")
    d.add_argument("--lease-fd", type=int, default=None,
                   help="descriptor of this being's turn lease, held by the "
                        "caller and passed down (pass_fds); the removal runs "
                        "under it instead of taking the lease itself")
    d.add_argument("--external-ack", action="store_true",
                   help="acknowledge a Telegram bridge was already unwired")
    d.add_argument("--dry-run", action="store_true",
                   help="print the plan and make no changes")
    args = ap.parse_args()
    if args.command == "delete":
        return cmd_delete(args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
