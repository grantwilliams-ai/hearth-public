#!/usr/bin/env python3
"""Post-provision tool-bundle engine for the Well-Being Center.

This is the engine the management API routes (next batch) and the being-manager
UI sit on top of. It lets an EXISTING being or probe have its tool bundles read,
attached, detached, repaired, and refreshed after provisioning — the capability
path (web_search / lattice) is the only thing that could do this before.

Reuse, not duplication:
  - Tool bodies come from the registrars' render_source() — the SAME single
    source provisioning uses. No tool source is duplicated here.
  - Per-being attach goes through provisioner._attach_custom_group(); repair and
    ensure-standard use the identical render -> upsert -> attach pipeline on a
    per-function basis. The bundle catalog (modules, funcs, subdirs) is read from
    provisioner.CUSTOM_GROUPS so it can never drift from provisioning.

GATING (caller's responsibility — NOT done here):
  This module assumes the route layer has ALREADY passed its gates before
  calling any mutating function: the lifecycle gate (Letta reachable, being
  active and non-resident, the status:probe correction) and the per-agent
  mid-turn 409 lock. tool_manager implements NO HTTP gating; it performs the
  Letta work and the manifest desired-state write only.

DESIRED STATE:
  For manageable per-being bundles (the A/B/C bundles, NOT the capability-owned
  lattice/web_search and NOT the always-on Letta-native rows), attach/detach
  also writes the being's `tool_bundles:` flag in its manifest YAML in the same
  operation, so live Letta and Hearth's desired state do not silently diverge.

SAFETY (hard invariant — AGENTS.md §2.1/§2.2):
  No return value or log line from this module may contain an agent_id, a tool
  id, a block value, tool source, .af contents, .env values, or transcript text.
  Returns are labels / counts / booleans / computed tool NAMES only. Tool ids
  are looked up internally for attach/detach and never surfaced.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from types import SimpleNamespace

import yaml

import being_config
import provisioner
import tool_ownership                              # the shared R-3 rule
import register_journal_tool as _journal          # canonical sanitizer
import register_community_tools as _community      # shared-tree bootstrap
import register_web_tools as _web                  # the web capability's page reader

logger = logging.getLogger("hearth.tool_manager")

BEINGS_ROOT = Path("/mnt/vault/beings")

# Status vocabulary returned per bundle.
ST_ATTACHED = "attached"          # all of the bundle's tools are attached
ST_MISSING = "missing"            # a standard bundle with none of its tools attached
ST_PARTIAL = "partial"            # some-but-not-all attached (the repair trigger)
ST_AVAILABLE = "available"        # an optional bundle, attachable, none attached
ST_NOT_AVAILABLE = "not_available"  # cannot be attached in this environment
ST_ALWAYS_ON = "always_on"        # Letta-native / always present; not Hearth-managed

_STATUS_KEYS = (ST_ATTACHED, ST_PARTIAL, ST_MISSING, ST_AVAILABLE,
                ST_NOT_AVAILABLE, ST_ALWAYS_ON)


class ToolManagerError(Exception):
    """Operational failure inside the engine (render/upsert/attach). The route
    layer maps this to a 5xx; the message never carries secrets.

    `applied` carries the computed tool NAMES whose change DID land before the
    failure (empty when nothing did), so a caller can never report a partial
    change as no change at all."""

    def __init__(self, message: str, *, applied: list | None = None) -> None:
        super().__init__(message)
        self.applied: list[str] = list(applied or [])


# ── catalog ──────────────────────────────────────────────────────────────────
#
# Single source of truth: one entry per bundle. Per-being / shared bundles draw
# their concrete tool NAMES from provisioner.CUSTOM_GROUPS at runtime (the
# registrar func names + the per-being suffix), so names are computed, never
# hand-typed. builtin / letta_native rows carry a static display name list.
#
#   key             bundle id (matches CUSTOM_GROUPS key for per-being/shared)
#   label           plain-language label for the UI
#   category        A_standard | B_memory | C_optional | D_global
#   scope           per_being | shared | letta_native | builtin
#   manageable      True if tool_manager can attach/detach it directly
#   defer_to        None | "capability"  (capability path is the single writer)
#   capability_flag None | "lattice" | "web_search"
#   persist_manifest True if attach/detach should write tool_bundles[key]
#   always_on       True if it is always present and not Hearth-managed
#   tool_names      (builtin/letta_native only) static display names
#   note            (optional) one-line UI caption

TOOL_CATALOG: dict[str, dict] = {
    # ── A: standard Hearth living tools (the default BEING_BUNDLE) ──
    "journal": {
        "label": "Journal", "category": "A_standard", "scope": "per_being",
        "manageable": True, "defer_to": None, "capability_flag": None,
        "persist_manifest": True, "always_on": False,
    },
    "chamber": {
        "label": "Chamber", "category": "A_standard", "scope": "per_being",
        "manageable": True, "defer_to": None, "capability_flag": None,
        "persist_manifest": True, "always_on": False,
    },
    "lattice": {
        "label": "Lattice", "category": "A_standard", "scope": "per_being",
        "manageable": True, "defer_to": "capability", "capability_flag": "lattice",
        # The capability path owns lattice's desired state; tool_manager reports
        # status only and never writes the manifest for it.
        "persist_manifest": False, "always_on": False,
        "note": "managed via capabilities",
    },
    "stop_session": {
        "label": "Stop session", "category": "A_standard", "scope": "per_being",
        "manageable": True, "defer_to": None, "capability_flag": None,
        "persist_manifest": True, "always_on": False,
    },
    "request_hands": {
        "label": "Request hands", "category": "A_standard", "scope": "per_being",
        "manageable": True, "defer_to": None, "capability_flag": None,
        "persist_manifest": True, "always_on": False,
    },

    # ── B: memory / Letta tools ──
    "list_memory_files": {
        "label": "List memory files", "category": "B_memory", "scope": "per_being",
        "manageable": True, "defer_to": None, "capability_flag": None,
        "persist_manifest": True, "always_on": False,
    },
    "legacy_reader": {
        "label": "Legacy history reader", "category": "B_memory", "scope": "per_being",
        "manageable": True, "defer_to": None, "capability_flag": None,
        "persist_manifest": True, "always_on": False,
    },
    "letta_memory": {
        # One honest row for Letta's own core-memory editing tools. They have no
        # per-being suffix, are attached by Letta at agent creation, and must
        # never be detached here — surfaced read-only as always-on. Letta 0.16.8
        # gives a letta_v1_agent memory_insert / memory_replace (seen on the
        # first resident, 2026-10-25); older agent types carry the core_memory_*
        # pair. Both are listed; a home shows only the ones it actually has.
        "label": "Letta core memory", "category": "B_memory", "scope": "letta_native",
        "manageable": False, "defer_to": None, "capability_flag": None,
        "persist_manifest": False, "always_on": True,
        "tool_names": ["memory_insert", "memory_replace",
                       "core_memory_append", "core_memory_replace"],
        "note": "always-on — managed by Letta; never detached",
    },
    "archival": {
        # Letta's built-in archival pair. Letta 0.16.8 leaves it off a
        # letta_v1_agent, so it is a standard bundle the Hearth attaches itself:
        # in BEING_BUNDLE (new homes, the move-in equip, Repair) and
        # attachable/detachable here like any other bundle.
        "label": "Archival memory", "category": "B_memory", "scope": "builtin",
        "manageable": True, "defer_to": None, "capability_flag": None,
        "persist_manifest": False, "always_on": False,
        "tool_names": list(provisioner.BUILTIN_BUNDLES["archival"]),
        "note": "save and search passages (embedded through the embedding door)",
    },

    # ── C: optional Hearth tools ──
    "image": {
        "label": "Images (local)", "category": "C_optional", "scope": "per_being",
        "manageable": True, "defer_to": None, "capability_flag": None,
        "persist_manifest": True, "always_on": False,
        "note": "make (local ComfyUI), look, describe — free; private Images "
                "folder, queue ownership fixed on attach",
    },
    "image_paid": {
        # Deliberately separate from "image" [IMG-05] so free local
        # image-making never drags the billed backend along with it. Capped at
        # 20/day per being in the tool itself (IMG-01); this entry is the
        # Steward-facing decision to hand it over at all.
        "label": "Images (paid backend)", "category": "C_optional",
        "scope": "per_being",
        "manageable": True, "defer_to": None, "capability_flag": None,
        "persist_manifest": True, "always_on": False,
        "note": "COSTS MONEY — hosted OpenAI image generation, 20/day cap "
                "shared with the Google backend; the local 'Images' group "
                "is free and does not require this",
    },
    "image_google": {
        # Hosted Google pair [IMG-10] — a third, deliberate opt-in beside
        # "image" (free local) and "image_paid" (billed OpenAI): look in
        # seconds instead of ~33s, and make/EDIT (image+text→image, which no
        # other backend offers). Both verbs stay side channels — file in,
        # TEXT out — so history remains portable to any model (IMG-09).
        "label": "Images (Google backend)", "category": "C_optional",
        "scope": "per_being",
        "manageable": True, "defer_to": None, "capability_flag": None,
        "persist_manifest": True, "always_on": False,
        "note": "COSTS MONEY — hosted Google describe (50/day cap) + "
                "create/edit (shares the 20/day billed-image cap); needs "
                "GEMINI_API_KEY; the local 'Images' group stays free",
    },
    "image_mistral": {
        # Hosted Mistral pair — a fourth deliberate opt-in, on the Steward's
        # own Mistral plan key. LOOKING has its own daily cap; MAKING shares
        # the house's one 20/day billed-image cap.
        "label": "Images (Mistral backend)", "category": "C_optional",
        "scope": "per_being",
        "manageable": True, "defer_to": None, "capability_flag": None,
        "persist_manifest": True, "always_on": False,
        "note": "COSTS MONEY — hosted Mistral describe (its own 50/day cap) + "
                "create (about ten cents each; shares the 20/day billed-image "
                "cap); needs MISTRAL_API_KEY; the local 'Images' group stays free",
    },
    "image_file": {
        # The filing verbs — free and local. Independent of every maker group.
        "label": "Images (filing)", "category": "C_optional",
        "scope": "per_being",
        "manageable": True, "defer_to": None, "capability_flag": None,
        "persist_manifest": True, "always_on": False,
        "note": "caption, archive, restore — free, local, no network; archive "
                "never deletes, and archived pictures still show in old chats",
    },
    "community": {
        # Per-being tool NAMES, but a single SHARED filesystem tree. Detach
        # removes only the agent's tool rows; the shared tree is never touched.
        "label": "Community space", "category": "C_optional", "scope": "shared",
        "manageable": True, "defer_to": None, "capability_flag": None,
        "persist_manifest": True, "always_on": False,
        "note": "shared space; detach removes tools only, never shared content",
    },
    # The desk robot [ROBOT-01] — five separate one-tool packets, each its own
    # deliberate opt-in (off by default, never in BEING_BUNDLE), so a being
    # carries only the robot tools the Steward gives it. The Robot Line decides
    # whether this being may move the robot right now; the tool only says who
    # is asking. Needs ROBOT_LINE_TOKEN in the Letta container's environment.
    "robot_move": {
        "label": "Desk robot — move", "category": "C_optional",
        "scope": "per_being",
        "manageable": True, "defer_to": None, "capability_flag": None,
        "persist_manifest": True, "always_on": False,
        "note": "look around, nod, shake, tilt, bow — only while the robot "
                "is awake and assigned to this being",
    },
    "robot_light": {
        "label": "Desk robot — light", "category": "C_optional",
        "scope": "per_being",
        "manageable": True, "defer_to": None, "capability_flag": None,
        "persist_manifest": True, "always_on": False,
        "note": "red, orange, yellow, green, blue, white, or off — strong "
                "colours only",
    },
    "robot_face": {
        "label": "Desk robot — face", "category": "C_optional",
        "scope": "per_being",
        "manageable": True, "defer_to": None, "capability_flag": None,
        "persist_manifest": True, "always_on": False,
        "note": "neutral, happy, sad, angry, sleepy (head lowers), doubtful",
    },

    "robot_pictures": {
        "label": "Desk robot — pictures", "category": "C_optional",
        "scope": "per_being",
        "manageable": True, "defer_to": None, "capability_flag": None,
        "persist_manifest": True, "always_on": False,
        "note": "show an Images file (up to 8 MiB), keep it as this robot's "
                "resting picture, or return to the face — awake and assigned only",
    },
    "robot_status": {
        "label": "Desk robot — status", "category": "C_optional",
        "scope": "per_being",
        "manageable": True, "defer_to": None, "capability_flag": None,
        "persist_manifest": True, "always_on": False,
        "note": "ask whether the robot is awake and assigned, and coarsely "
                "what is on its screen — nothing moves",
    },

    # ── D: built-in / global Letta ──
    "web_search": {
        "label": "Web search", "category": "D_global", "scope": "builtin",
        "manageable": True, "defer_to": "capability", "capability_flag": "web_search",
        "persist_manifest": False, "always_on": False,
        # Letta's built-in search + the Hearth's guarded page reader (the
        # built-in fetch_webpage is retired — register_web_tools.py).
        "tool_names": ["web_search", _web.TOOL_NAME],
        "note": "managed via capabilities",
    },
    "letta_advanced": {
        # Read-only representation of Letta-native tools that are not Hearth
        # bundles: the response channel, conversation search, and the
        # sleeptime/voice/files cores. send_message and core memory are never
        # offered for detach. (Archival memory is its own bundle, "archival".)
        "label": "Letta advanced (send / conversation search / cores)",
        "category": "D_global", "scope": "letta_native",
        "manageable": False, "defer_to": None, "capability_flag": None,
        "persist_manifest": False, "always_on": True,
        "tool_names": ["send_message", "conversation_search"],
        "note": "always-on / advanced — managed by Letta; not detachable here",
    },
}


# ── small helpers ──────────────────────────────────────────────────────────

def compute_ident(name: str) -> str:
    """Sanitized per-being identifier (the suffix on every per-being tool)."""
    return _journal.sanitize_being_identifier(name)


def catalog_summary() -> list[dict]:
    """Static catalog view for the UI/self-check — metadata only, no I/O."""
    out: list[dict] = []
    for key, meta in TOOL_CATALOG.items():
        out.append({
            "key": key, "label": meta["label"], "category": meta["category"],
            "scope": meta["scope"], "manageable": meta["manageable"],
            "defer_to": meta["defer_to"], "capability_flag": meta["capability_flag"],
            "persist_manifest": meta["persist_manifest"], "always_on": meta["always_on"],
            "note": meta.get("note"),
        })
    return out


def _expected_tool_names(key: str, meta: dict, ident: str) -> list[str]:
    """Concrete tool names a bundle controls for this being.

    per_being / shared: the registrar func names + the per-being suffix, read
    from provisioner.CUSTOM_GROUPS (computed, never hand-typed).
    builtin / letta_native: the static display names on the catalog entry.
    """
    if meta["scope"] in ("per_being", "shared"):
        entry = provisioner.CUSTOM_GROUPS.get(key)
        if not entry:
            return []
        funcs = entry[1]
        return [f"{fn.__name__}_{ident}" for fn in funcs]
    return list(meta.get("tool_names", []))


def _attached_map(client, agent_id) -> dict[str, str]:
    """name -> id for the agent's currently attached tools (deduped).

    Same pattern as apply_capabilities: limit=1000 and dedupe by name to dodge
    the letta-client 0.16.7 duplicate-rows bug. Ids stay internal — only names
    ever leave this module.
    """
    m: dict[str, str] = {}
    for t in client.agents.tools.list(agent_id=agent_id, limit=1000):
        n = getattr(t, "name", None)
        if n:
            m[n] = getattr(t, "id", None)
    return m


def _registry_names(client) -> set[str]:
    """Set of tool names in the global registry (deduped by name)."""
    return {n for n in (getattr(t, "name", None) for t in client.tools.list()) if n}


# R-3: tool names are the registry's key, and upsert-by-name REPLACES the row
# for every agent holding it. Two being names that fold to one identifier
# (`Dawn Star` / `dawn-star`) therefore share a tool name, so before rewriting
# a row we check whose body is in it. The rule itself lives in
# tool_ownership, standard-library-only, because the registrar CLIs must
# reach the same verdict without importing this engine (defect 7); these are
# the engine's names for it and the only thing they add is the shared tree's
# actual location.
try:
    # The Community tree sits under the beings root but is nobody's home, so
    # it is never evidence of ownership.
    _SHARED_TREE = _community.COMMUNITY_ROOT.relative_to(BEINGS_ROOT).parts[0]
except ValueError:                    # the shared tree moved off this root
    _SHARED_TREE = tool_ownership.SHARED_TREE


def _registry_row(client, tool_name: str):
    """The global registry row for ONE tool name, or None. The row (and its
    id) stays inside this module."""
    return tool_ownership.registry_row(client, tool_name)


def _baked_names(src: str) -> set[str]:
    """Being names a rendered tool body STATES it belongs to."""
    return tool_ownership.baked_names(src, _SHARED_TREE)


def _body_belongs_to(src: str | None, being: str) -> bool:
    """True when this registry body was rendered for `being`."""
    return tool_ownership.body_belongs_to(src, being, _SHARED_TREE)


def _read_manifest_bundles(name: str) -> dict:
    """The being's tool_bundles desired-state mapping, or {} if absent/unreadable."""
    try:
        data = being_config.load(name)
    except (FileNotFoundError, ValueError, KeyError):
        return {}
    tb = data.get("tool_bundles")
    return tb if isinstance(tb, dict) else {}


def _set_manifest_bundle(name: str, key: str, value: bool) -> bool:
    """Set tool_bundles[key]=value in <name>.yaml, preserving every other key.

    Fail-soft: a missing/unreadable manifest is logged (name only) and returns
    False rather than raising — the Letta change has already happened and must
    not be masked by a manifest write. Never echoes agent_id or any secret.
    """
    # GPT-NEW-005: locked read-modify-write via being_config.mutate_manifest so a
    # concurrent manifest writer (model/sleeptime/policy/hands/…) can't drop this
    # tool_bundles change (and vice-versa). Fail-soft is PRESERVED — the Letta
    # change already happened, so any manifest-write error is logged (name only)
    # and returns False rather than raising.
    def _mut(data):
        tb = data.get("tool_bundles")
        if not isinstance(tb, dict):
            tb = {}
        tb[key] = bool(value)
        data["tool_bundles"] = tb
    try:
        being_config.mutate_manifest(name, _mut)
    except (FileNotFoundError, ValueError, KeyError, OSError, RuntimeError) as e:
        logger.warning("tool_manager: bundle flag not persisted for %s (%s)",
                       name, type(e).__name__)
        return False
    return True


def _ensure_bundle_dirs(name: str, key: str, meta: dict) -> None:
    """Create the vault dirs a bundle's tools write into, before attaching.

    shared: bootstrap the one Community Space tree (idempotent; never per-being).
    per_being: each declared subdir under the being's folder (0o775).
    image: additionally apply the Images/.queue ownership/mode fix so the host
    watcher (core) can claim requests even though Letta tools run as root.
    """
    if meta["scope"] == "shared":
        try:
            _community.bootstrap_community_space()
        except SystemExit as exc:
            raise ToolManagerError(f"could not bootstrap community space: {exc}")
        return
    being_dir = BEINGS_ROOT / name
    entry = provisioner.CUSTOM_GROUPS.get(key)
    subdirs = entry[2] if entry else ()
    for sub in subdirs:
        d = being_dir / sub
        try:
            d.mkdir(parents=True, exist_ok=True)
            d.chmod(0o775)
        except OSError:
            pass
    if key == "image":
        _ensure_image_queue(being_dir / "Images")


def _ensure_image_queue(images_dir: Path) -> None:
    """Mirror image_generate_comfyui's own queue-ownership fix.

    A fresh root-owned Images/.queue leaves the host watcher (core) with EACCES
    forever. Creating it from the Hearth process (core) — and re-owning it to
    the Images folder's owner with setgid 0o2775 — pre-empts that bug."""
    try:
        images_dir.mkdir(parents=True, exist_ok=True)
        images_dir.chmod(0o775)
    except OSError:
        pass
    q = images_dir / ".queue"
    try:
        q.mkdir(parents=True, exist_ok=True)
    except OSError:
        return
    try:
        st = images_dir.stat()
        os.chown(q, st.st_uid, st.st_gid)
    except (OSError, PermissionError):
        pass
    try:
        q.chmod(0o2775)
    except OSError:
        pass


def _attach_one(client, agent_id, mod, func, being: str, ident: str, *,
                pre: set | None = None,
                created_tool_ids: list | None = None) -> str:
    """Render -> upsert -> attach a single tool function. Same pipeline as
    provisioner._attach_custom_group, one function at a time (for repair). The
    tool body still comes only from the registrar's render_source — no source
    is duplicated. Returns the computed tool NAME (never an id).

    HR-007 (B2): when `created_tool_ids` (an out-parameter list) and `pre` (a
    pre-upsert registry-NAME snapshot) are supplied, the upserted id is appended
    ONLY when its name was ABSENT from the snapshot AND no row under that name
    was seen just before the upsert — so a caller's rollback can delete the rows
    THIS call created without ever deleting a pre-existing shared row, or one a
    concurrent writer created after the snapshot was taken (upsert-by-name
    returns the existing row's id). Ids go ONLY into the out-param, never a
    return value (§2.1).

    R-3: if the name is already registered and the body in it was rendered for
    a DIFFERENT being (two names folding to one identifier), this refuses
    rather than quietly overwriting that being's tool."""
    try:
        src = mod.render_source(func, being=being, being_ident=ident)
    except SystemExit as exc:
        raise ToolManagerError(f"render failed for {func.__name__}: {exc}")
    computed = f"{func.__name__}_{ident}"
    existing = _registry_row(client, computed)
    if existing is not None and not _body_belongs_to(
            getattr(existing, "source_code", None), being):
        raise ToolManagerError(
            f"{computed} is already registered to another being — refusing to "
            f"overwrite it")
    tool = client.tools.upsert(source_code=src,
                               **provisioner.upsert_options(mod))
    tid = getattr(tool, "id", None)
    tname = getattr(tool, "name", None) or f"{func.__name__}_{ident}"
    if not tid:
        raise ToolManagerError(f"upsert returned no id for {tname}")
    if (created_tool_ids is not None and pre is not None and tname not in pre
            and existing is None):
        # `existing is None` closes the snapshot's race: a row another writer
        # created after `pre` was taken is absent from the snapshot but was
        # plainly there a moment ago, and rollback must never delete a row
        # this call did not create.
        created_tool_ids.append(tid)
    client.agents.tools.attach(tid, agent_id=agent_id)
    return tname


def _refuse(key: str, reason: str) -> dict:
    return {"status": "refused", "key": key, "reason": reason}


def _guard_manageable(key: str, meta: dict | None) -> dict | None:
    """Return a refusal dict if the bundle cannot be mutated here, else None."""
    if meta is None:
        return _refuse(key, "unknown bundle")
    if meta["defer_to"] == "capability":
        flag = meta.get("capability_flag") or "capabilities"
        return _refuse(key, f"manage via capabilities ({flag})")
    if not meta["manageable"]:
        return _refuse(key, "not manageable (always-on / Letta-native)")
    if meta["scope"] not in ("per_being", "shared", "builtin"):
        return _refuse(key, "nothing to attach/detach for this scope")
    return None


# ── pure classifier (shared by read_state and any plan renderer) ─────────────

def classify_bundles(catalog: dict, attached_names: set, registry_names: set,
                     ident: str, manifest_bundles: dict | None = None
                     ) -> tuple[list[dict], dict]:
    """Pure per-bundle classification — no Letta calls, no I/O.

    Mirrors apply_capabilities.classify_capabilities: the read and any future
    apply share this one decision function. Returns (decisions, counts).
    """
    manifest_bundles = manifest_bundles or {}
    decisions: list[dict] = []
    counts = {k: 0 for k in _STATUS_KEYS}
    for key, meta in catalog.items():
        expected = _expected_tool_names(key, meta, ident)
        present = [t for t in expected if t in attached_names]
        missing = [t for t in expected if t not in attached_names]
        status = _status_for(meta, expected, present, registry_names)
        counts[status] = counts.get(status, 0) + 1
        desired = manifest_bundles.get(key) if meta["persist_manifest"] else None
        decisions.append({
            "key": key, "label": meta["label"], "category": meta["category"],
            "scope": meta["scope"], "manageable": meta["manageable"],
            "always_on": meta["always_on"], "defer_to": meta["defer_to"],
            "capability_flag": meta["capability_flag"],
            "persist_manifest": meta["persist_manifest"],
            "note": meta.get("note"),
            "status": status,
            "expected_tools": expected,
            "present_tools": present,
            "missing_tools": missing,
            "desired_manifest": desired,
        })
    return decisions, counts


def _status_for(meta: dict, expected: list[str], present: list[str],
                registry_names: set) -> str:
    if meta["always_on"]:
        return ST_ALWAYS_ON
    if meta["scope"] == "builtin":
        if not any(t in registry_names for t in expected):
            return ST_NOT_AVAILABLE
        if expected and len(present) == len(expected):
            return ST_ATTACHED
        if present:
            return ST_PARTIAL
        return ST_AVAILABLE
    # per_being / shared
    if not expected:
        return ST_NOT_AVAILABLE
    if len(present) == len(expected):
        return ST_ATTACHED
    if present:
        return ST_PARTIAL
    # none attached: standard bundles read as "missing" (should be there),
    # optional bundles read as "available" (offered, not yet attached).
    return ST_MISSING if meta["category"] == "A_standard" else ST_AVAILABLE


# ── reads ────────────────────────────────────────────────────────────────────

def read_state(client, name: str, agent_id: str, ident: str) -> dict:
    """Per-bundle status for one agent. Read-only: lists tools + registry, then
    classifies. Returns labels / statuses / computed NAMES / desired flags —
    never an id."""
    attached = _attached_map(client, agent_id)
    registry = _registry_names(client)
    decisions, counts = classify_bundles(
        TOOL_CATALOG, set(attached), registry, ident,
        manifest_bundles=_read_manifest_bundles(name))
    return {"name": name, "bundles": decisions, "counts": counts}


# ── mutations (caller has already passed lifecycle + lock gates) ─────────────

def _guard_bundle_ownership(client, name: str, ident: str, key: str) -> None:
    """Refuse the whole bundle if ANY member's name is already registered to a
    different being (R-3), before a single row is written.

    Attach delegates its writes to provisioner._attach_custom_group, whose
    upsert loop carries no ownership check of its own, so the check lives here
    — the same registry lookup and the same evidence rule _attach_one uses for
    repair. Refuses rather than skips: a bundle half-attached around somebody
    else's tool is worse than one not attached."""
    entry = provisioner.CUSTOM_GROUPS.get(key)
    for func in (entry[1] if entry else ()):
        computed = f"{func.__name__}_{ident}"
        existing = _registry_row(client, computed)
        if existing is not None and not _body_belongs_to(
                getattr(existing, "source_code", None), name):
            raise ToolManagerError(
                f"{computed} is already registered to another being — "
                f"refusing to attach this bundle")


def attach_bundle(client, agent_id: str, name: str, ident: str, key: str) -> dict:
    """Attach a whole bundle: ensure its dirs, then render -> upsert -> attach
    via provisioner._attach_custom_group. Persists tool_bundles[key]=True when
    the bundle is manifest-backed. Refuses capability-owned / non-manageable
    bundles with a clear reason, and a bundle whose names belong to another
    being with a ToolManagerError (R-3)."""
    meta = TOOL_CATALOG.get(key)
    refusal = _guard_manageable(key, meta)
    if refusal:
        return refusal
    if meta["scope"] == "builtin":
        return _attach_builtin(client, agent_id, key, meta, "attached")
    _guard_bundle_ownership(client, name, ident, key)
    _ensure_bundle_dirs(name, key, meta)
    shim = SimpleNamespace(tools_attached=[])
    created_tool_ids: list[str] = []   # internal-only; never returned
    provisioner._attach_custom_group(
        client, agent_id, key, name, ident, shim, created_tool_ids)
    attached_names = list(shim.tools_attached)
    persisted = _set_manifest_bundle(name, key, True) if meta["persist_manifest"] else False
    logger.info("tool_manager attach %s/%s: %d tools", name, key, len(attached_names))
    return {"status": "ok", "key": key, "attached": attached_names,
            "count": len(attached_names), "manifest_persisted": persisted}


def detach_bundle(client, agent_id: str, name: str, ident: str, key: str) -> dict:
    """Detach a bundle's tool rows from the agent.

    INVARIANT: this removes ONLY the agent's tool attachments. It never deletes
    a global tool definition and never touches any vault content — in
    particular it never removes or alters the shared _shared/CommunitySpace tree
    on a community detach. Persists tool_bundles[key]=False when manifest-backed.
    """
    meta = TOOL_CATALOG.get(key)
    refusal = _guard_manageable(key, meta)
    if refusal:
        return refusal
    attached = _attached_map(client, agent_id)
    detached: list[str] = []
    for tname in _expected_tool_names(key, meta, ident):
        tid = attached.get(tname)
        if tid is None:
            continue
        client.agents.tools.detach(tid, agent_id=agent_id)   # detach only; no delete
        detached.append(tname)
    persisted = _set_manifest_bundle(name, key, False) if meta["persist_manifest"] else False
    logger.info("tool_manager detach %s/%s: %d tools", name, key, len(detached))
    return {"status": "ok", "key": key, "detached": detached,
            "count": len(detached), "manifest_persisted": persisted}


def _attach_builtin(client, agent_id: str, key: str, meta: dict,
                    verb: str) -> dict:
    """Attach the members of a built-in bundle the agent lacks, by their global
    registry id (Letta seeds these rows itself; nothing is rendered or created).
    A member missing from the registry is reported as a failed bundle, never a
    quiet skip and never an exception that would stop a move-in's equip."""
    attached = _attached_map(client, agent_id)
    registry = provisioner._registry_ids(client)
    missing = [t for t in meta["tool_names"]
               if t not in attached and not registry.get(t)]
    if missing:
        return {"status": "failed", "key": key, "count": 0,
                "reason": f"not in Letta's tool registry: {', '.join(missing)}"}
    done: list[str] = []
    for tname in meta["tool_names"]:
        if tname in attached:
            continue
        client.agents.tools.attach(registry[tname], agent_id=agent_id)
        done.append(tname)
    logger.info("tool_manager %s builtin %s: %d tools", verb, key, len(done))
    return {"status": "ok", "key": key, verb: done, "count": len(done),
            "manifest_persisted": False}


def repair_bundle(client, agent_id: str, name: str, ident: str, key: str, *,
                  created_tool_ids: list | None = None) -> dict:
    """Attach ONLY the missing members of a (possibly partial) bundle.
    Idempotent: a fully-attached bundle repairs to a no-op.

    HR-007 (B2): pass a `created_tool_ids` list to record the ids of rows this
    repair rendered-and-created (names absent from the pre-upsert registry
    snapshot) for a caller's rollback — the returned dict still carries NO ids
    (§2.1)."""
    meta = TOOL_CATALOG.get(key)
    refusal = _guard_manageable(key, meta)
    if refusal:
        return refusal
    if meta["scope"] == "builtin":
        return _attach_builtin(client, agent_id, key, meta, "repaired")
    _ensure_bundle_dirs(name, key, meta)
    attached = _attached_map(client, agent_id)
    entry = provisioner.CUSTOM_GROUPS.get(key)
    mod, funcs = (entry[0], entry[1]) if entry else (None, ())
    pre = _registry_names(client) if created_tool_ids is not None else None
    repaired: list[str] = []
    for func in funcs:
        tname = f"{func.__name__}_{ident}"
        if tname in attached:
            continue
        repaired.append(_attach_one(client, agent_id, mod, func, name, ident,
                                    pre=pre, created_tool_ids=created_tool_ids))
    persisted = False
    if repaired and meta["persist_manifest"]:
        persisted = _set_manifest_bundle(name, key, True)
    logger.info("tool_manager repair %s/%s: %d tools", name, key, len(repaired))
    return {"status": "ok", "key": key, "repaired": repaired,
            "count": len(repaired), "manifest_persisted": persisted}


def refresh_bundle(client, agent_id: str, name: str, ident: str,
                   key: str) -> dict:
    """Re-render an ALREADY-ATTACHED bundle's tool bodies and upsert them in
    place, so an edited registrar reaches a being without a hand detach and
    re-attach (I-6).

    NOT repair with extra steps, and deliberately outside repair's contract:
    repair attaches what is MISSING and never rewrites a body; refresh
    rewrites what is already THERE and never attaches anything. A member that
    is not attached to this agent is reported under `missing` and left to
    repair.

    Upsert-by-name keeps the row's id and rewrites the body every agent
    holding that name executes, so each member is checked before it is
    touched: the registry row must BE the row this agent holds (same id), and
    it must carry THIS being's rendered body (R-3 — two being names can fold
    to one identifier). Both checks run before the source is even compared. A
    member that fails either is reported under `collisions` and not upserted.
    A member whose stored body already matches the fresh render is reported
    under `unchanged` and not upserted either.

    Every member is rendered BEFORE anything is written, so a broken registrar
    fails with no row rewritten. Returns computed NAMES only — never an id,
    never tool source (§2.1)."""
    meta = TOOL_CATALOG.get(key)
    refusal = _guard_manageable(key, meta)
    if refusal:
        return refusal
    entry = provisioner.CUSTOM_GROUPS.get(key)
    mod, funcs = (entry[0], entry[1]) if entry else (None, ())

    rendered: list[tuple[str, str]] = []
    for func in funcs:
        try:
            src = mod.render_source(func, being=name, being_ident=ident)
        except SystemExit as exc:
            raise ToolManagerError(f"render failed for {func.__name__}: {exc}")
        rendered.append((f"{func.__name__}_{ident}", src))

    attached = _attached_map(client, agent_id)
    refreshed: list[str] = []
    unchanged: list[str] = []
    missing: list[str] = []
    collisions: list[str] = []
    for tname, src in rendered:
        if tname not in attached:
            missing.append(tname)
            continue
        row = _registry_row(client, tname)
        # Identity BEFORE content: a name lookup that lands on a row the being
        # does not hold is not this being's tool, whatever its source says, so
        # it is neither compared nor written.
        if row is None or getattr(row, "id", None) != attached[tname]:
            collisions.append(tname)
            continue
        stored = getattr(row, "source_code", None)
        if not _body_belongs_to(stored, name):
            collisions.append(tname)
            continue
        if stored == src:
            unchanged.append(tname)
            continue
        tool = client.tools.upsert(source_code=src,
                                   **provisioner.upsert_options(mod))
        if (getattr(tool, "id", None) != attached[tname]
                or getattr(tool, "name", None) != tname):
            # The row that came back is not the row this being holds, so the
            # upsert did not mean what refresh assumes. Stop: nothing is
            # attached or detached to paper over it, and the rest of the
            # bundle is left exactly as it was — but the members already
            # refreshed HAVE changed, and the caller is told so.
            raise ToolManagerError(
                f"refresh of {tname} returned a different tool row",
                applied=refreshed)
        refreshed.append(tname)

    logger.info("tool_manager refresh %s/%s: %d refreshed, %d unchanged, "
                "%d not attached, %d left alone",
                name, key, len(refreshed), len(unchanged), len(missing),
                len(collisions))
    return {"status": "ok", "key": key, "refreshed": refreshed,
            "unchanged": unchanged, "missing": missing,
            "collisions": collisions}


def ensure_standard(client, agent_id: str, name: str, ident: str, *,
                    created_tool_ids: list | None = None) -> dict:
    """Bring category-A bundles up to the standard BEING_BUNDLE set. Bundles
    whose desired state is owned by the capability path (lattice) are skipped
    with a note rather than written here.

    HR-007 (B2): pass a `created_tool_ids` list (an out-parameter) to collect the
    ids of the tool rows this equip rendered-and-created, so a failed move-in can
    roll them back; the returned dict carries only statuses/counts (§2.1)."""
    results: list[dict] = []
    for key in provisioner.BEING_BUNDLE:
        meta = TOOL_CATALOG.get(key)
        if meta is None:
            results.append({"key": key, "status": "skipped", "reason": "not in catalog"})
            continue
        if meta["defer_to"] == "capability":
            results.append({"key": key, "status": "deferred", "reason": "manage via capabilities"})
            continue
        attached = _attached_map(client, agent_id)
        expected = _expected_tool_names(key, meta, ident)
        if expected and all(t in attached for t in expected):
            results.append({"key": key, "status": "already_attached", "count": len(expected)})
            continue
        r = repair_bundle(client, agent_id, name, ident, key,
                          created_tool_ids=created_tool_ids)
        if r.get("status") != "ok":
            # OBS-b: a repair_bundle refusal (non-manageable bundle / odd scope)
            # carries no repaired/count — record the REAL status + reason, don't
            # fabricate "attached" with count 0 (the move-in verdict, BUG-18,
            # reads these rows).
            results.append({"key": key, "status": r.get("status", "refused"),
                            "reason": r.get("reason"), "count": 0})
        else:
            results.append({"key": key, "status": "attached",
                            "attached": r.get("repaired", []), "count": r.get("count", 0)})
    return {"status": "ok", "name": name, "results": results}
