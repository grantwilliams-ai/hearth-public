"""Being Manager management API — Phase 0 reads + Phase 1a/1b provisioning.

Mounted by server.py at prefix /api/manage (factory pattern, mirroring
letta_proxy.create_letta_proxy_router): the router is self-contained and
receives the Letta client, so it never imports from server.py. being_config
and apply_capabilities are imported from scripts/ directly (server.py puts
scripts/ on sys.path before importing this module).

This is the data layer the console reads, plus the provisioning write path.
The Phase 0 endpoints are read-only:
  GET /beings                     manifest + live summary for every being
  GET /probes                     manifest data for every probe
  GET /agents/{name}/config       live Letta config for a named being/probe
  GET /agents/{name}/tools        deduplicated attached-tool list
  GET /agents/{name}/blocks       memory-block metadata (no values)
  GET /agents/{name}/diff         desired-state oracle: manifest vs live
  GET /agents/{name}/doctor       read-only health/reconciliation aggregator
  GET /tools                      global Letta tool registry (deduplicated)
The write endpoints provision new agents only (never mutate an existing one):
  POST /probes                    provision a probe              (Phase 1a)
  POST /beings                    provision a being shell        (Phase 1b)
Preservation endpoints (Charter §9 — preservation as a tool, not a precondition):
  POST /agents/{name}/restore-point/apply
                                  fresh .af export + Snapshot v1 (primary)
  POST /snapshots                 record a Snapshot v1 (legacy / CLI back-compat)
The delete endpoint fully removes a probe (never a being):
  DELETE /probes/{name}           full removal via probe_lifecycle (Phase 2b)

Hard rules honored (AGENTS.md §2.1, §2.2, §2.10):
  - No ungated PATCH/model swaps and no per-turn message endpoints. The only
    mutation paths are the create endpoints, the typed-confirm deletes, and the
    snapshot-gated + lifecycle-gated + typed-confirm capability/model/block-value
    apply endpoints — all name-resolved, all gated, and none ever change
    embedding config (AGENTS.md §6).
  - Name -> agent_id resolution ALWAYS goes through the manifest; the caller
    never supplies a raw agent_id.
  - agent_id, telegram_chat_id, tokens, .env values, and tool SOURCE CODE
    never appear in a response body or a log line. The /config endpoint
    returns agent_id only as the literal "<redacted>". Block values are
    returned only by the explicitly gated block-value
    read/apply surfaces; they are never logged, never returned in errors,
    never written to manifests, and never included in snapshots.
  - Every Letta call is wrapped: a wholly-unreachable Letta yields 503 for
    the registry-only endpoint and a per-item live_state="unreachable" flag
    elsewhere — the server never 500s on Letta being down or an agent gone.
"""

from __future__ import annotations

import asyncio
from letta_writes import one_shot_client, write_outcome_unknown
import difflib
import hashlib
import json
import re
import logging
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

import yaml
from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel

# letta-client 1.10.3 exposes these at the top level (verified).
from letta_client import (
    APIConnectionError, APIStatusError, APITimeoutError, ConflictError, NotFoundError)

import being_config        # scripts/ (on sys.path via server.py)
import file_lock           # scripts/ — R2-004: map a fail-closed lock refusal honestly
import turn_lease          # scripts/ — stdlib-only; the LeaseUnresolved type + the turn store's path
import turn_store          # scripts/ — stdlib-only; TurnStoreUnreadable (the lease raises it)
import context_weather     # scripts/ — OBS-001 pure occupancy/horizon helpers
import apply_capabilities  # scripts/ — reused for the capability->tool map
import provisioner         # scripts/ — Phase 1a write-path provisioning
import model_swap          # scripts/ — shared two-step MRT-preserving model swap
import tool_manager        # scripts/ — post-provision tool-bundle engine
import sleeptime_manager    # scripts/ — WS5 attachment-gated sleeptime engine
import render_orientation   # scripts/ — INN-06 Living Files generated-kit refresh
import error_surface        # scripts/ — OCT-04: only the Hearth's own validation text crosses
import owned_job            # scripts/ — I1: one job owns the lock + lease of a guarded mutation

logger = logging.getLogger("hearth.manage")

BEINGS_ROOT = Path("/mnt/vault/beings")
PROBES_ROOT = Path("/mnt/vault/probes")
# Dated Letta .af backup stream (e.g. hearth-probe-01-2026-05-16.af). The
# Doctor reads file mtimes here only; Restic/offsite backup health is NOT
# readable from this process and is never asserted from this path.
LETTA_BACKUPS_ROOT = Path("/mnt/vault/backups/letta/agents")
# Durable snapshot root for prepared_home snapshots. MUST match
# scripts/snapshot_create.py (SNAPSHOTS_ENTITIES_ROOT). Probe snapshots are not
# here — they live under PROBES_ROOT/<name>/snapshots/ and are swept by probe
# full-removal.
SNAPSHOTS_ENTITIES_ROOT = Path("/mnt/vault/snapshots/entities")
_DESC_MAX = 120

# Block-create (Memory Blocks v2) bounds + reserved labels. Hearth owns the
# limit/read_only semantics because Letta 0.16.7 enforces NEITHER on
# create/update (probe-confirmed): an over-limit value stores verbatim and a
# read_only block is silently overwritten. label is constrained to _NAME_OK so a
# new block stays operable by the existing gated value/apply routes (which
# path-segment the label). "create" is reserved so a user block can never
# collide with the /blocks/create/* sub-paths (declared before /blocks/{label}).
_BLOCK_LABEL_MAX = 64
_BLOCK_DESC_MAX = 512
_BLOCK_LIMIT_MIN = 100
_BLOCK_LIMIT_MAX = 100_000
_BLOCK_RESERVED_LABELS = ("create",)

# Conservative name guard for path-segment inputs: kebab/alnum/underscore
# only. Rejects "/", "..", dots, and anything that could escape the manifest
# directory. Being and probe names are all of this shape.
_NAME_OK = __import__("re").compile(r"[A-Za-z0-9_-]+")
# Strict allow-list for an operator-supplied snapshot_id (used for exact-id
# verification in _snapshot_gate). Matches snapshot_create._snapshot_id()'s
# alphanumeric+underscore output; bounded length defeats path-traversal.
_SNAPSHOT_ID_OK = __import__("re").compile(r"[A-Za-z0-9_]{1,64}")


# ── request models ─────────────────────────────────────────────────────────

class ProbeCreateRequest(BaseModel):
    """POST /api/manage/probes body. Pydantic enforces the field shapes
    (malformed body / bad category -> 422); provisioner.provision_probe does
    the semantic validation (name pattern, tool allow-list, duplicate / Letta
    uniqueness) and returns status="failed" with a 'validation:' error, which
    the route maps to 400."""
    name: str
    category: Literal["api-behavior", "payload", "smoke"]
    purpose: str
    ttl_hours: int | None = None
    max_turns: int | None = None
    model: str | None = None
    tools: list[str] = []
    memory_blocks: list[dict] | None = None


class BeingCreateRequest(BaseModel):
    """POST /api/manage/beings body. Pydantic enforces the field shapes;
    provisioner.provision_being does the semantic validation (name pattern,
    must not contain 'probe', duplicate scaffold / Letta uniqueness) and
    returns status="failed" with a 'validation:' error, which the route maps
    to 400. Optional model / tools / memory_blocks fall back to provisioner
    defaults (the standard being bundle and standard blocks) when absent."""
    name: str
    system: str | None = None
    model: str | None = None
    purpose: str | None = None
    memory_blocks: list[dict] | None = None
    tools: list[str] | None = None


class SnapshotCreateRequest(BaseModel):
    """POST /api/manage/snapshots body. name / purpose / reason are validated
    in the route (purpose in {probe, prepared_home}; reason == 'manual' in v1)
    so a bad value maps to 400, not pydantic's 422. The route shells out to the
    verified scripts/snapshot_create.py writer; none of these fields are echoed
    back except a structured subset — never raw writer stdout."""
    name: str
    purpose: str
    reason: str = "manual"


# Remove being: free space the backups area must have beyond the size of the
# home's files before the keep-a-copy step starts (Kimi H1).
_KEEP_HOME_HEADROOM = 64 * 1024 * 1024


class BeingDeleteRequest(BaseModel):
    """DELETE /api/manage/beings/{name} body. A typed double-confirm gate for a
    durable being: the caller must echo confirm_name == <name> AND
    confirm_phrase == "REMOVE <name>". external_ack acknowledges a Telegram
    bridge was already unwired (passed through to being_lifecycle.py as
    --external-ack). There are no agent_id / block / tool fields — the path
    name is the only target identifier, and nothing here is echoed back beyond
    the name."""
    confirm_name: str
    confirm_phrase: str
    external_ack: bool = False


class CapabilityApplyRequest(BaseModel):
    """POST /api/manage/agents/{name}/capabilities/apply body. A typed confirm
    gate mirroring BeingDeleteRequest: the caller must echo confirm_name ==
    <name> AND confirm_phrase == "APPLY <name>". snapshot_id is optional — when
    omitted the route creates a preservation snapshot itself (the self-
    satisfying snapshot gate); when supplied the route verifies a snapshot
    record already exists for the entity. No agent_id / block / tool fields,
    and nothing here is echoed back beyond the name."""
    confirm_name: str
    confirm_phrase: str
    snapshot_id: str | None = None
    # Optional desired capability flags to PERSIST before reconciling. Keys must
    # be ENFORCED capability names (apply_capabilities.capability_tool_map —
    # web_search / lattice); an unknown key is refused before any write. Omitted
    # / None => reconcile to the manifest exactly as before (back-compatible).
    # Values are plain booleans — no agent/tool/block fields.
    desired: dict[str, bool] | None = None


class AutonomousSessionsApplyRequest(BaseModel):
    """POST /api/manage/agents/{name}/autonomous-sessions/apply body. A reversible
    permission: the page uses window.confirm; confirm_name must match <name>.
    `enabled` is the switch position asked
    for (true = Sessions and Orchestra days may start for this home). No
    snapshot_id: the switch writes one Hearth-side manifest flag and touches no
    agent state a snapshot would preserve. No agent_id / block / tool fields,
    and nothing here is echoed back beyond the name and the boolean."""
    confirm_name: str
    enabled: bool


class ToolBundleRequest(BaseModel):
    """POST .../tools/{attach,detach,repair,refresh} body. NO typed confirm —
    bundle attach/detach/repair/refresh is reversible (refresh re-renders from
    the registrars, which stay the single source) and low-blast-radius
    (Workstream B left
    SNAPSHOT_BEFORE_MUTATION False; the brief calls for no extra bureaucracy),
    unlike capabilities/apply which is typed-confirm gated. `bundle` is a
    tool_manager catalog key; capability-owned (lattice / web_search) and
    always-on / Letta-native keys are refused with 400 before any Letta call.
    snapshot_id is optional and only ever VERIFIED (never forced) by the shared
    snapshot gate. No agent_id / tool / block fields; nothing is echoed back
    beyond the name and the bundle key."""
    bundle: str
    snapshot_id: str | None = None


class ToolEnsureStandardRequest(BaseModel):
    """POST .../tools/ensure-standard body. Brings the standard living-tool set
    (provisioner.BEING_BUNDLE, minus capability-owned lattice) up to attached.
    No typed confirm; snapshot_id optional and verify-only."""
    snapshot_id: str | None = None


class SleeptimeApplyRequest(BaseModel):
    """POST .../sleeptime/apply body. `profile` is a sleeptime_manager profile
    NAME (never a raw block list) — so the identity floor (persona / self_state /
    threads) can never be requested as a target; the engine also strips it by
    mechanism. Unknown or non-active (working_context) profiles are refused with
    400 BEFORE any Letta call. snapshot_id is optional and only ever VERIFIED
    (never forced) by the shared snapshot gate. No agent_id / block fields;
    nothing is echoed back beyond the name and the profile NAME.

    `focus` is a bounded reflection intention (attention-only, never permission);
    `frequency` is a per-being cadence override range-checked BEFORE any Letta
    call. Both optional — None preserves the persisted value.

    `ack_local_worker` (O3-06): the Steward has confirmed, on the page, that
    this profile's worker runs on a second model on this computer. Only an
    apply that would make a NEW such worker needs it; without it the engine
    refuses (422) before any create."""
    profile: str
    focus: str | None = None
    frequency: int | None = None
    snapshot_id: str | None = None
    ack_local_worker: bool = False


class SleeptimeSnapshotRequest(BaseModel):
    """POST .../sleeptime/{disable,repair} body. snapshot_id optional and
    verify-only (disable skips the snapshot gate entirely; repair verifies). No
    other fields — repair's profile is read from the manifest, never the body, so
    a caller can never re-fence to an arbitrary profile."""
    snapshot_id: str | None = None


class ModelApplyRequest(BaseModel):
    """POST /api/manage/agents/{name}/model/apply body. Typed confirm mirroring
    CapabilityApplyRequest: confirm_name == <name> AND confirm_phrase ==
    "MODEL <name>". `model` is the required target handle (validated against the
    model_options.json allow-list). snapshot_id is optional — when omitted the
    route creates a preservation snapshot itself; when supplied it verifies a
    record exists. No agent_id / block / tool fields, and nothing is echoed back
    beyond the name and the chosen handle."""
    confirm_name: str
    confirm_phrase: str
    model: str
    snapshot_id: str | None = None


class RuntimeApplyRequest(BaseModel):
    """POST /api/manage/agents/{name}/runtime/apply body. Typed confirm mirroring
    ModelApplyRequest: confirm_name == <name> AND confirm_phrase ==
    "RUNTIME <name>". temperature / max_tokens / max_reasoning_tokens are each
    optional; the route requires AT LEAST ONE to be present (else 400) and range-
    validates every supplied field (temperature 0.0-2.0; max_tokens int > 0;
    max_reasoning_tokens int >= 0). snapshot_id is optional — when omitted the
    route creates a preservation snapshot itself; when supplied it verifies a
    record exists. No agent_id / block / tool fields; nothing here is echoed back
    beyond the name and the numeric settings, and the response never includes an
    agent_id. context_window is deliberately absent (model-aware; not writable
    here), and embedding config is never part of this write (AGENTS.md §6)."""
    confirm_name: str
    confirm_phrase: str
    temperature: float | None = None
    max_tokens: int | None = None
    max_reasoning_tokens: int | None = None
    snapshot_id: str | None = None


class BlockApplyRequest(BaseModel):
    """POST /api/manage/agents/{name}/blocks/{label}/apply body. Typed confirm
    mirroring the other applies: confirm_name == <name> AND confirm_phrase ==
    "BLOCK <name>" (live only — dry_run requires no confirm). `label` must equal
    the path {label} (cross-checked). `value` is the new block value, carried in
    the body (large-safe — unsuitable as a query param). dry_run=true returns a
    preview (counts + capped diff) and mutates nothing. snapshot_id is optional —
    when omitted the live path creates a preservation snapshot itself; when
    supplied it verifies a record exists. The value is echoed back only as its
    length, never verbatim; no agent_id field."""
    confirm_name: str
    confirm_phrase: str
    label: str
    value: str
    dry_run: bool = False
    snapshot_id: str | None = None
    # O4-06 (2026-10-11): sha256 hex of the block text the page LOADED into
    # its editor — the Lounge memory panel's `loaded_sha`. Required for a live
    # apply; the stored text must still hash to it, or the edit is refused.
    loaded_sha: str | None = None


class BlockCreateRequest(BaseModel):
    """POST /api/manage/agents/{name}/blocks/create/apply body. Creates a NEW
    memory block and attaches it to the agent. Typed confirm DISTINCT from the
    value-edit phrase: confirm_name == <name> AND confirm_phrase ==
    "ADD BLOCK <name>" (live only — dry_run requires no confirm). `label` is
    constrained to _NAME_OK + length + reserved-word checks so the new block
    stays operable by the existing gated value/apply routes. `value` (initial
    content) and `description` are body-carried (large-safe). `limit` is a
    bounded positive int; `read_only` seeds Letta's flag (which the gated apply
    route then enforces, since Letta does not). snapshot_id is optional — when
    omitted the live path creates a preservation snapshot itself; when supplied
    it verifies a record exists. dry_run=true previews validation + eligibility
    and mutates nothing. The value is echoed back only as its length, never
    verbatim; no block_id / agent_id field."""
    label: str
    value: str = ""
    description: str = ""
    limit: int = 2000
    read_only: bool = False
    confirm_name: str = ""
    confirm_phrase: str = ""
    dry_run: bool = False
    snapshot_id: str | None = None


class HandsEnableRequest(BaseModel):
    """POST /api/manage/agents/{name}/hands/enable body. Default-ON capability
    toggle: enabled=true clears any explicit disable, enabled=false writes
    `hands: {enabled: false}`. Manifest-only, reversible, no ceremony."""
    enabled: bool


class BlockMetaRequest(BaseModel):
    """POST /api/manage/agents/{name}/blocks/{label}/metadata/apply body. Edits
    BLOCK METADATA ONLY — description / limit / read_only — and NEVER the
    agent-authored value (there is no `value` field here, and value is never
    passed to Letta). Typed confirm DISTINCT from the value-edit ("BLOCK <name>")
    and create ("ADD BLOCK <name>") phrases: confirm_name == <name> AND
    confirm_phrase == "BLOCK META <name>". `label` must equal the path {label}
    (cross-checked). The three editable fields are each OPTIONAL — None means
    "leave unchanged"; only the fields that actually differ from the live block
    are sent to Letta. Hearth OWNS the limit floor (limit >= the current value's
    character length) and the read_only toggle because Letta 0.16.7 enforces
    NEITHER on a metadata update (probe-confirmed). This route is LIVE-only — the
    GET .../metadata/plan route is the read-only preview, so there is no dry_run
    field and the typed confirm is unconditional. snapshot_id is optional — when
    omitted the route creates a preservation snapshot itself (Core Memory
    metadata is identity-affecting); when supplied it verifies a record exists.
    No value / block_id / agent_id field; the value is never touched, and the
    response carries only its length."""
    confirm_name: str
    confirm_phrase: str
    label: str
    description: str | None = None
    limit: int | None = None
    read_only: bool | None = None
    snapshot_id: str | None = None


class SystemApplyRequest(BaseModel):
    """POST /api/manage/agents/{name}/system/apply body. Typed confirm mirroring
    the other applies: confirm_name == <name> AND confirm_phrase ==
    "INSTRUCTIONS <name>". `system` is the new system-prompt text, carried in the
    body (large-safe). snapshot_id is optional — when omitted the route creates a
    preservation snapshot itself; when supplied it verifies a record exists. The
    new/old system TEXT is NEVER echoed back or logged — the response carries only
    lengths + char-diff counts; no agent_id / block / tool fields. Probe-confirmed
    (0.16.7): a plain agents.update(system=...) changes only the system prompt and
    preserves llm_config (incl. max_reasoning_tokens), blocks, and embedding
    (AGENTS.md §6), so no read-merge-write compensation is needed."""
    confirm_name: str
    confirm_phrase: str
    system: str
    snapshot_id: str | None = None


class ContextWindowApplyRequest(BaseModel):
    """POST /api/manage/agents/{name}/context-window/apply body. Typed confirm
    mirroring the other applies: confirm_name == <name> AND confirm_phrase ==
    "CONTEXT <name>" (a single word, matching the MODEL / RUNTIME / INSTRUCTIONS
    / BLOCK style). `context_window` is the required new value — model-aware, so
    the route validates it against a per-model floor and the live registry's
    max_context_window (Letta accepts an over-max value silently, so the route
    MUST pre-reject; probe finding). snapshot_id is optional — when omitted the
    route creates a preservation snapshot itself; when supplied it verifies a
    record exists. No agent_id / block / tool fields; the response echoes only
    the numeric before/after, the model handle, the model max, and read-back
    booleans. embedding config is never part of this write (AGENTS.md §6)."""
    confirm_name: str
    confirm_phrase: str
    context_window: int
    snapshot_id: str | None = None


class CompactionApplyRequest(BaseModel):
    """POST /api/manage/agents/{name}/compaction/apply body. Typed confirm
    mirroring the other applies: confirm_name == <name> AND confirm_phrase ==
    "COMPACTION <name>". Three writable fields are accepted —
    sliding_window_percentage (float, (0.0, 1.0]), clip_chars (int >=
    _MIN_CLIP_CHARS), and `model` (the summarizer-model handle, a
    provider/model-name string validated against the model_options.json
    allow-list; clearing to the provider default via model=None is NOT supported
    in v1); AT LEAST ONE must be supplied (else 400). `mode`, the summarize
    `prompt`, and the provider `model_settings` are NOT writable here. The write
    sends ONLY the changed field(s): on Letta 0.16.7
    agents.update(compaction_settings=…) MERGES field-by-field (probe-confirmed),
    so the hidden prompt + provider settings are structurally never touched.
    snapshot_id is optional — when omitted the route creates a preservation
    snapshot itself; when supplied it verifies a record exists. No agent_id /
    block / tool fields; the response echoes only redacted before/after scalars +
    the model handle (non-secret) + presence/length + read-back booleans (never
    the prompt text or the model_settings value)."""
    confirm_name: str
    confirm_phrase: str
    sliding_window_percentage: float | None = None
    clip_chars: int | None = None
    model: str | None = None
    snapshot_id: str | None = None


class CompactionPromptApplyRequest(BaseModel):
    """POST /api/manage/agents/{name}/compaction/prompt/apply body. Typed confirm:
    confirm_name == <name> AND confirm_phrase == "SUMMARY PROMPT <name>". `prompt`
    is the new compaction summarize-prompt TEXT (carried in the body — large-safe).
    The text is NEVER echoed back or logged: the response carries only lengths +
    hashes + char-diff counts + preserved-field booleans. The write is a
    PARTIAL-MERGE `agents.update(compaction_settings={"prompt": …})` of that one
    field — `prompt_acknowledgement` (NOT a field here in v1) and every other
    compaction setting are preserved by the 0.16.7 field-merge (probe-confirmed).
    snapshot_id is optional — when omitted the route creates a preservation
    snapshot itself; when supplied it verifies a record exists. No agent_id /
    block / tool fields."""
    confirm_name: str
    confirm_phrase: str
    prompt: str
    snapshot_id: str | None = None


class LargeInputPolicyApplyRequest(BaseModel):
    """POST /api/manage/agents/{name}/large-input-policy/apply body. Typed confirm:
    confirm_name == <name> AND confirm_phrase == "INPUT POLICY <name>". `mode` is
    the per-being large-input mode — "allow", "block", or "route_to_file" are
    selectable ("warn" is still planned and rejected → 400). `threshold` is an
    optional positive-int char cap (omitted / null → inherit the global default);
    it applies to block AND route_to_file (the size that triggers parking).
    This writes ONLY a `large_input_policy` block to the entity's manifest
    (Hearth-side config, additive read-merge-write) — it does NOT touch Letta
    agent state but IS now enforced on the converse path (per-being, with a
    global-default fallback). No agent_id / block / tool fields; the response
    echoes only the effective policy + booleans, never a secret or agent_id."""
    confirm_name: str
    confirm_phrase: str
    mode: str
    threshold: int | None = None


class ProfileCreateRequest(BaseModel):
    """POST /api/manage/agents/{name}/profiles/create/apply body. Creates a NEW
    conversation profile by appending ONE entry to the being's manifest
    `conversation_profiles` list, via the atomic being_config.upsert_profile
    writer. Typed confirm DISTINCT from the other applies: confirm_name ==
    <name> AND confirm_phrase == "ADD PROFILE <name>". `label` is the profile
    handle (non-empty, not already present on the being). `model` is the pinned
    model handle, REQUIRED and validated against the model_options.json
    allow-list (api_models + local_models). `role` is an optional human note;
    `editable_blocks` an optional soft-hint list of block LABELS (never block
    values). NO conversation_id is ever created here — the thread is created
    lazily on first /api/profiles/enter — and none is echoed back. Hearth-side
    config only: it does NOT touch Letta agent state. No agent_id / secret in
    the response."""
    confirm_name: str
    confirm_phrase: str
    label: str
    model: str
    role: str | None = None
    editable_blocks: list[str] | None = None


class ProfileRenameRequest(BaseModel):
    """POST /api/manage/agents/{name}/profiles/rename/apply body. Renames an
    EXISTING conversation profile in place via being_config.rename_profile —
    sibling fields (conversation_id, model, role, editable_blocks,
    life_log_append) carry across untouched. LIGHT (no typed phrase / plan): the
    client confirms with one click; the route validates new_label non-empty and
    not already taken. label-only — no conversation_id anywhere."""
    label: str            # current label
    new_label: str        # desired label


class ProfileRetireRequest(BaseModel):
    """POST /api/manage/agents/{name}/profiles/retire/apply body. SOFT-RETIRE:
    MOVES an EXISTING active conversation to the manifest's retired_conversations
    list via being_config.retire_profile — reversible (see /restore/apply).
    DELIBERATE gate: confirm_label must equal label (re-type the chat's name).
    RETIRE IS NOT A HARD DELETE — the underlying Letta thread is LEFT INTACT
    (detach, not delete; the cid pointer is kept in the retired entry so restore
    reattaches the same thread). label-only — no conversation_id anywhere."""
    label: str
    confirm_label: str


class ProfileRestoreRequest(BaseModel):
    """POST /api/manage/agents/{name}/profiles/restore/apply body. Moves a chat
    BACK from retired_conversations to the active list via
    being_config.restore_profile. CALM (no typed confirm — additive/safe). Gate:
    label must be in retired_conversations (404); an active profile already
    carrying that label -> 409 (rename one first). label-only — no
    conversation_id anywhere."""
    label: str


class ProfileNoteRequest(BaseModel):
    """POST /api/manage/agents/{name}/profiles/note/apply body. Edits the
    PURPOSE (role text) of an EXISTING profile via being_config.update_profile_fields.
    editable_blocks was a proven no-op and has been REMOVED from this surface —
    the apply edits role ONLY and does not pass editable_blocks, so the writer's
    _UNSET leaves any existing manifest value untouched. LIGHT (one-click client
    confirm; no typed phrase / plan). An empty role clears the purpose.
    label-only — never touches model or conversation_id."""
    label: str
    role: str | None = None


class ManualCompactRequest(BaseModel):
    """POST /api/manage/agents/{name}/compaction/manual/apply body. Typed confirm
    mirroring the other applies: confirm_name == <name> AND confirm_phrase ==
    "COMPACT-NOW <name>". This is an ACTION (run compaction NOW using the being's
    stored compaction settings), not a settings change — there are NO editable
    fields. snapshot_id is optional — when omitted the route creates a
    preservation snapshot itself; when supplied it verifies a record exists. The
    response is counts-only (live/persisted before-after, num_messages_before/
    after, summary LENGTH + read-back booleans) — never the summary text, a
    transcript, message ids, or an agent_id."""
    confirm_name: str
    confirm_phrase: str
    snapshot_id: str | None = None


# Hard cap on a being's private Steward notes (chars). Generous for a notebook
# (~256 KB of text) but bounded so the surface can never be used to stash an
# unbounded blob on disk. Over-cap is refused with 422 and NO content echoed.
_STEWARD_NOTES_MAX_CHARS = 262144


class StewardNotesRequest(BaseModel):
    """POST /api/manage/agents/{name}/steward-notes body. The Steward's private,
    free-text notes for a being. `content` is plain text saved to the being's
    Steward/Notes.md on disk; it is NEVER sent to Letta, into conversation
    context, history, or export, and is NEVER written to any log line."""
    content: str


# Per-field cap (chars) on a being's saved Lounge threshold prompts. Mirrors
# server._THRESHOLD_PROMPT_MAX (8192) — comfortably under the context window,
# bounded so the surface can't stash an unbounded blob. Over-cap -> 422 with NO
# content echoed.
_THRESHOLD_PROMPTS_MAX_CHARS = 8192

# Model-favorites caps (per being). A favorite is one model handle string; the
# list is a Lounge convenience (which handles to pin atop the model dropdown).
# Both caps are generous — they exist to bound the file, not to curate.
_MODEL_FAVORITES_MAX_COUNT = 64
_MODEL_FAVORITES_HANDLE_MAX_CHARS = 256


class ThresholdPromptsRequest(BaseModel):
    """POST /api/manage/agents/{name}/threshold-prompts body. The Steward-authored
    Doorbell/Aftercare prompt bodies for ONE being.

    UNLIKE Steward Notes, this content is BEING-FACING: at click time the Lounge
    delivers the selected being's prompt as an /api/converse message. Only the
    STORE FILE is private/unlogged — it lives under the being's Steward/ dir for
    Steward-management grouping and probe-teardown safety (Steward/ is drained on
    teardown), NOT because the content is Steward-private. Each field is plain
    text; a blank field means nothing is saved for that button, and the Lounge
    keeps it off — there is no in-code default prompt (O2-08)."""
    doorbell: str
    aftercare: str


class ModelFavoritesRequest(BaseModel):
    """POST /api/manage/agents/{name}/model-favorites body. The being's pinned
    model handles for the Lounge dropdown's top "★ Favorites" group.

    `favorites` is an UNTYPED list on purpose: non-string items are dropped
    in-handler (not 422'd by pydantic) and the list is deduped order-preserving,
    so the read and write paths sanitize identically. Defaults to [] so a
    missing field is an empty-favorites save, never a 422. The handles are NOT
    cross-checked against model_options.json — stale handles are tolerated here
    and filtered at render time in the Lounge."""
    favorites: list = []


# ── pure helpers (no client, no filesystem) ───────────────────────────────

def _safe_name(name: str) -> str:
    if not name or not _NAME_OK.fullmatch(name):
        raise HTTPException(status_code=400, detail="invalid name")
    return name


def _sanitize_favorites(items: Any) -> list[str]:
    """Drop non-strings and dedup order-preserving. Shared by the favorites
    read and write paths so a hand-edited file and a POST body normalize the
    same way. A non-list input yields []."""
    if not isinstance(items, list):
        return []
    return list(dict.fromkeys(f for f in items if isinstance(f, str)))


def _require_manageable_bundle(bundle: str) -> dict:
    """Fail-closed guard for the tool attach/detach/repair/refresh routes.
    Validates the
    bundle key against tool_manager's catalog BEFORE any Letta call and refuses,
    with 400, anything the tools endpoint must not manage:

      - an unknown key;
      - a capability-owned bundle (lattice / web_search) — those stay the
        capability path's sole writer; the message points the caller there;
      - an always-on / Letta-native bundle (the letta_memory / letta_advanced
        rows, which cover send_message and core_memory) — making a
        send_message / core_memory detach impossible at the route, not just in
        the UI.

    Returns the catalog metadata on success."""
    meta = tool_manager.TOOL_CATALOG.get(bundle)
    if meta is None:
        raise HTTPException(status_code=400, detail=f"unknown tool bundle: {bundle!r}")
    if meta.get("defer_to") == "capability":
        flag = meta.get("capability_flag") or "capabilities"
        raise HTTPException(
            status_code=400,
            detail=(f"bundle {bundle!r} is managed via Capabilities "
                    f"(capability {flag!r}), not the tools endpoint"))
    if meta.get("always_on") or not meta.get("manageable"):
        raise HTTPException(
            status_code=400,
            detail=(f"bundle {bundle!r} is always-on / Letta-native and cannot "
                    f"be attached or detached here"))
    return meta


# ── sleeptime helpers (WS5) ──────────────────────────────────────────────────
# The sleeptime worker keeps its OWN private persona block (engine label
# `memory_persona`); that is not a being block and is excluded from fence
# verification. Single source of truth from the engine, with a literal fallback.
_WORKER_PERSONA_LABEL = getattr(
    sleeptime_manager, "_WORKER_PERSONA_LABEL", "memory_persona")


def _current_sleeptime_profile(name: str) -> str:
    """The being's manifest sleeptime profile, fail-soft. A probe (no being
    manifest) or any read error yields 'off' — never raises. Mirrors how
    tool_manager reads per-being desired state via being_config."""
    try:
        return being_config.sleeptime_profile(name)
    except (FileNotFoundError, ValueError, KeyError):
        return "off"


def _current_sleeptime_focus(name: str) -> str | None:
    """Manifest sleeptime focus, fail-soft (None on any read error / a probe /
    bare-string config). Steward config — never logged."""
    try:
        return being_config.sleeptime_focus(name)
    except (FileNotFoundError, ValueError, KeyError):
        return None


def _current_sleeptime_frequency(name: str) -> int | None:
    """Manifest sleeptime frequency override, fail-soft (None on any read error /
    a bare-string config)."""
    try:
        return being_config.sleeptime_frequency(name)
    except (FileNotFoundError, ValueError, KeyError):
        return None


def _fence_ok(profile: str, attached_labels) -> bool:
    """Fence verification from labels alone. Holds iff — ignoring the worker's
    own persona block (`memory_persona`, retained by design) — the sleeptime
    agent's attached label set EXACTLY equals the profile's allowed targets
    (protected floor already stripped) AND no protected identity label is
    attached. For profile 'off' the allowed set is empty, so any remaining
    being-block label is drift -> False. Labels only; no ids, no values."""
    try:
        allowed = set(sleeptime_manager.allowed_blocks(profile))
    except sleeptime_manager.SleeptimeError:
        return False
    attached = set(attached_labels or [])
    if attached & set(sleeptime_manager.PROTECTED_SLEEPTIME_BLOCKS):
        return False
    return (attached - {_WORKER_PERSONA_LABEL}) == allowed


def _recorded_local_worker_ack(name: str) -> str | None:
    """The worker model the Steward confirmed for this being when Sleeptime
    was last switched on from the page (O3-06), or None. Fail-soft: any read
    problem is "no confirmation recorded"."""
    try:
        val = being_config.load(name).get("sleeptime")
    except Exception:
        return None
    ack = val.get("local_worker_ack") if isinstance(val, dict) else None
    return ack.strip() if isinstance(ack, str) and ack.strip() else None


def _record_local_worker_ack(name: str, worker_model: str) -> bool:
    """Record, in the manifest's `sleeptime:` mapping, the worker model the
    Steward just confirmed (O3-06) — what Repair re-uses instead of asking or
    passing the flag silently. Same locked, fail-soft write as
    _persist_sleeptime_profile; a handle only, never logged with anything
    private."""
    def _mut(data):
        cur = data.get("sleeptime")
        if isinstance(cur, dict):
            sleep = dict(cur)
        elif isinstance(cur, str) and cur.strip():
            sleep = {"profile": cur.strip()}
        else:
            sleep = {}
        sleep["local_worker_ack"] = worker_model
        data["sleeptime"] = sleep
    try:
        being_config.mutate_manifest(name, _mut)
    except (FileNotFoundError, ValueError, KeyError, OSError, RuntimeError) as e:
        logger.warning("sleeptime: local-worker confirmation not recorded "
                       "for %s (%s)", name, type(e).__name__)
        return False
    return True


def _persist_sleeptime_profile(name: str, profile: str,
                               focus=None, frequency=None) -> bool:
    """Set the `sleeptime:` field in <name>.yaml to the canonical MAPPING
    ({profile, optional focus, optional frequency}), preserving every other key.
    A faithful mirror of tool_manager._set_manifest_bundle's fail-soft contract:
    a missing/unreadable/non-mapping manifest is logged (name only) and returns
    False rather than raising — the Letta change has already happened and must
    not be masked by a manifest write. A probe scaffold (status: probe) is a
    throwaway being yaml that being_config can read, but desired-state is NOT
    written into it (it is torn down at probe delete), so a probe reports
    manifest_persisted False.

    Merge semantics: `profile` is always set; `focus`/`frequency` are written
    ONLY when not None (None = preserve any existing value) — so disable
    (off, None, None) keeps the last focus/cadence. A pre-existing scalar
    `sleeptime: <profile>` is normalized into the mapping form. Focus is
    sanitized before storage (matches what the worker received) and NEVER logged.
    Never echoes agent_id or any secret."""
    # GPT-NEW-005: locked read-modify-write via being_config.mutate_manifest so a
    # concurrent manifest writer can't drop this sleeptime change. Fail-soft is
    # PRESERVED (the Letta change already happened): any manifest error is logged
    # (name only) and returns False rather than raising. Probes now persist their
    # sleeptime desired-state too (the throwaway scaffold yaml is deleted at probe
    # teardown), so nothing lingers.
    def _mut(data):
        cur = data.get("sleeptime")
        if isinstance(cur, dict):
            sleep = dict(cur)
        elif isinstance(cur, str) and cur.strip():
            sleep = {"profile": cur.strip()}
        else:
            sleep = {}
        sleep["profile"] = profile
        if focus is not None:
            sleep["focus"] = sleeptime_manager.sanitize_focus(focus)
        if frequency is not None:
            sleep["frequency"] = int(frequency)
        data["sleeptime"] = sleep
    try:
        being_config.mutate_manifest(name, _mut)
    except (FileNotFoundError, ValueError, KeyError, OSError, RuntimeError) as e:
        logger.warning("sleeptime: profile not persisted for %s (%s)",
                       name, type(e).__name__)
        return False
    return True


def _model_of(state: Any) -> str | None:
    cfg = getattr(state, "llm_config", None)
    if cfg is None:
        return None
    return getattr(cfg, "handle", None) or getattr(cfg, "model", None)


def _same_model_needs_repair(state: Any, handle: str, manifest=None) -> bool:
    """True when an agent already ON `handle` is NOT at the handle's desired
    state, so a same-handle model apply must proceed as a REPAIR instead of a
    400 no-op (HR-008). Three divergences, any one sufficient:

      * a non-adaptive-only handle with max_reasoning_tokens zeroed/absent —
        the partial-swap pathology the helper's BUG-21 branch converges (a
        prior swap failed AFTER step 1, which zeroes MRT, and BEFORE the
        step-2 restore). The bare handle-equality 400 used to block the
        route's own advertised remedy ("re-run to converge"); or an
        adaptive-only handle holding an ARMED budget (it wants 0; R03);
      * the spec overlay names a corrected max output for the handle
        (model_swap.corrected_max_output) and the agent's max_tokens differs
        (e.g. the stale 16384 on gpt-5.5/5.6);
      * the being's manifest says a settlement is OWED for this handle
        (runtime.model_pending — a swap onto it was cut short, or a post-swap
        part failed or could not be decided). The re-apply in the Well-Being
        Center is the repair the Session log and the day log advertise; the
        apply re-runs the shared post-swap step under the lock + lease, which
        clears the marker once every part settled (Codex's confirming pass on
        J3, finding 2).

    A true no-op (none of them) keeps the 400 byte-same. Shared by /model/plan
    (blocking-reason) and /model/apply so the two stay symmetric. Read-only;
    never raises on a shapeless state (falsy -> no repair claimed)."""
    if model_swap.pending_settlement(manifest) == handle:
        return True
    cfg = getattr(state, "llm_config", None)
    if cfg is None:
        return False
    # The helper's own desired-state reading (R03): zeroed/absent on an
    # ordinary handle, an ARMED budget on an adaptive-only one (which wants 0).
    mrt = getattr(cfg, "max_reasoning_tokens", None)
    if model_swap.is_adaptive_only(handle):
        if model_swap.reasoning_needs_write(handle, mrt, 0):
            return True
    elif not mrt:
        return True
    corrected = model_swap.corrected_max_output(handle)
    return (corrected is not None
            and getattr(cfg, "max_tokens", None) != corrected)


def _load_model_allowlist() -> set[str]:
    """Union of model_options.json `api_models[].value` + `local_models[].value`
    (the curated model handles). Repo-root file, read directly — the router
    never imports from server.py. Missing / malformed / empty -> empty set,
    which the caller treats as 'allow-list unavailable' (requested_in_allow_list
    stays null) rather than a definitive 'not allowed'."""
    path = Path(__file__).resolve().parent.parent / "model_options.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    out: set[str] = set()
    if isinstance(data, dict):
        for key in ("api_models", "local_models"):
            for entry in (data.get(key) or []):
                if isinstance(entry, dict):
                    v = entry.get("value")
                    if isinstance(v, str) and v:
                        out.add(v)
    return out


def _derive_governance(*, manifest_status, is_probe, live_state=None) -> dict:
    """Read-only governance derivation. Pure: no client, no filesystem.
    See HEARTH_CHARTER.md §5 (probe vs being; 'resident' is not a software state).
    purpose_profile: 'probe' | 'prepared_home' only.
    lifecycle_state: normalized from manifest_status; unrecognized -> None.
    live_state: passthrough only when provided by the caller.
    """
    purpose_profile = "probe" if is_probe else "prepared_home"
    # Normalize the overloaded manifest `status` onto lifecycle_state. "live"
    # maps to "active" (read-only live->active normalization). Anything not in
    # this map — including "probe" (a kind-marker), "deleted" (legacy residue),
    # None, or any unknown value — yields None; we never guess.
    lifecycle_state = {
        "active": "active",
        "live": "active",
        "quarantined": "quarantined",
        "archived": "archived",
    }.get(manifest_status)
    result = {
        "purpose_profile": purpose_profile,
        "lifecycle_state": lifecycle_state,
    }
    if live_state is not None:
        result["live_state"] = live_state
    return result


# ── Hands (action-surface launch) — shared readiness/state helpers ──────────
# Hands is the Steward-facing caged Letta-Code action session (scripts/
# hands_cage.py is the OS boundary). These helpers are PURE-ish (filesystem +
# a local socket probe; no Letta client, no mutation) so both this router's
# read-only /hands/state route AND server.py's launch/status routes can share
# one source of truth. Steward-facing state is EXACTLY one of three labels.
HANDS_STATE_UNAVAILABLE = "Hands unavailable"
HANDS_STATE_READY = "Hands ready"
HANDS_STATE_ACTIVE = "Hands active"

# The cage launcher (never loosened here) and the Letta-Code install it runs.
HANDS_CAGE_SCRIPT = Path(__file__).resolve().parent / "hands_cage.py"
HANDS_LETTA_CODE_BIN = Path(
    "/mnt/vault/work/letta-code-eval/node_modules/.bin/letta"
)
# The caged session reaches ONLY the Letta proxy; this is that bind. BUG-03
# (FIXW3): the proxy now has its OWN dedicated door (8096), separate from the
# Hearth app on 8094 — so this readiness probe must check the ACTUAL proxy port,
# not the main app (which would falsely read "reachable" even if the proxy
# listener failed to bind). If 8096 is down, _hands_proxy_reachable() is False,
# hands_preflight_ok() fails, and no caged run launches (fail-closed). Kept in
# sync with server.HANDS_PROXY_PORT / hands_cage.PROXY_PORT.
HANDS_PROXY_HOST = "127.0.0.1"
HANDS_PROXY_PORT = 8096
# Internal run statuses that mean "a process should still be alive".
_HANDS_ACTIVE_STATUSES = ("starting", "running")


def hands_dir(name: str, beings_root: Path = BEINGS_ROOT) -> Path:
    """Private per-entity Hands surface (run records + control pointer)."""
    return beings_root / name / "Hands"


def hands_control_path(name: str, beings_root: Path = BEINGS_ROOT) -> Path:
    """Pointer file holding the MOST RECENT run's metadata (quick-read for
    active/last-run). Per-run durable records live under hands_runs_dir()."""
    return hands_dir(name, beings_root) / "hands_control.json"


def hands_runs_dir(name: str, beings_root: Path = BEINGS_ROOT) -> Path:
    return hands_dir(name, beings_root) / "runs"


def read_hands_control(name: str, beings_root: Path = BEINGS_ROOT) -> dict:
    """Read the latest pointer, then that run's authoritative status if present.
    Recovery/note retries only write per-run records, never republish a pointer.
    Missing/corrupt per-run status falls back to legacy pointer metadata."""
    path = hands_control_path(name, beings_root)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    if not isinstance(data, dict):
        return {}
    run_id = data.get("run_id")
    if isinstance(run_id, str) and re.fullmatch(r"\d{8}T\d{6}Z-[0-9a-f]{8}", run_id):
        runs = hands_runs_dir(name, beings_root)
        run_dir = runs / run_id
        status = run_dir / "status.json"
        if not any(p.is_symlink() for p in (hands_dir(name, beings_root), runs, run_dir, status)):
            try:
                with status.open("rb") as fh:
                    raw = fh.read(131073)
                if len(raw) <= 131072:
                    record = json.loads(raw)
                    if isinstance(record, dict) and record.get("run_id") == run_id:
                        return record
            except (OSError, ValueError):
                pass
    return data


def hands_enabled(manifest: dict | None) -> tuple[bool, str]:
    """Default-ON enablement. Hands is enabled unless the manifest carries an
    explicit `hands: {enabled: false}`. Returns (enabled, source) where source
    is 'manifest' (explicit disable) or 'default' (absent block = enabled).
    Mirrors the fail-open intent of the product decision: absent config = on."""
    block = (manifest or {}).get("hands")
    if isinstance(block, dict) and block.get("enabled") is False:
        return False, "manifest"
    return True, "default"


def _parse_proc_starttime(stat_bytes: bytes) -> "int | None":
    """Field 22 (starttime, clock ticks since boot) from a /proc/<pid>/stat body,
    or None if unparseable. Split out from the read so it is unit-testable
    (GPT-NEW-002). The comm field (#2) may contain spaces AND ')', so we split on
    the LAST ')' and index the fields after it — never a naive whitespace split.
    After the last ')' the tokens are field 3 (state) onward, so starttime
    (field 22) is index 19."""
    try:
        after = stat_bytes[stat_bytes.rindex(b")") + 1:].split()
        return int(after[19])
    except (ValueError, IndexError):
        return None


def _read_proc_starttime(pid) -> "int | None":
    """The launched process's start time (field 22 of /proc/<pid>/stat), or None
    if the pid is not running / unreadable. Paired with the recorded pid it is an
    un-fakeable process-instance identity: a reused PID gets a DIFFERENT
    starttime. Split out so it can be faked in tests (GPT-NEW-002)."""
    if not isinstance(pid, int) or pid <= 0:
        return None
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            data = f.read()
    except OSError:
        return None
    return _parse_proc_starttime(data)


def _read_proc_cmdline(pid) -> "list[bytes] | None":
    """The argv (NUL-separated) of a live pid via /proc/<pid>/cmdline, or None if
    it is not running. Split out so it can be faked in tests — mirrors
    server._read_proc_cmdline (the Sessions runner's identity check, BUG-56)."""
    if not isinstance(pid, int) or pid <= 0:
        return None
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return [a for a in f.read().split(b"\x00") if a]
    except OSError:
        return None


def _hands_proc_is_ours(pid, expected_starttime, being) -> bool:
    """True iff /proc/<pid> is THIS Hands run and no other: it is running, its
    starttime matches the value recorded at launch (a reused PID gets a different
    starttime), and its cmdline is the hands_cage invocation for this being
    (contains hands_cage.py and `--being <being>` as an exact argv pair — the
    same identity shape server._runner_running_for checks for Sessions). Any
    missing/unreadable /proc, mismatch, or absent recorded identity -> False.
    Pure predicate; never signals. GPT-NEW-002."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if not isinstance(expected_starttime, int):
        return False
    if not isinstance(being, str) or not being:
        return False
    if _read_proc_starttime(pid) != expected_starttime:
        return False
    args = _read_proc_cmdline(pid)
    if not args or not any(a.endswith(b"hands_cage.py") for a in args):
        return False
    b = being.encode("utf-8")
    return any(a == b"--being" and i + 1 < len(args) and args[i + 1] == b
               for i, a in enumerate(args))


def hands_capture_launch_identity(pid, child_alive, *, read_starttime=None,
                                  sleep=time.sleep, retries: int = 3,
                                  delay: float = 0.05):
    """Launch-time identity capture for a just-spawned cage (R2-011): the
    /proc start-time, retried briefly while the child is alive. Returns
    (starttime | None, alive_now).

    A None starttime with alive_now=True means the identity could NOT be
    proven for a LIVE child — the caller must terminate the child and fail
    the launch rather than publish a running record that can never verify
    (an unverifiable running record reads as stale, Stop refuses to signal
    it, and a second launch can start beside the live cage). Blocking —
    call via a thread from async code. `child_alive` is a zero-arg callable
    (True while the child runs); the read/sleep seams are injectable for
    tests."""
    rd = read_starttime or _read_proc_starttime
    st = rd(pid)
    if st is not None:
        return st, True
    for _ in range(max(0, int(retries))):
        if not child_alive():
            return None, False
        sleep(delay)
        st = rd(pid)
        if st is not None:
            return st, True
    return None, bool(child_alive())


def pid_leads_own_group(pid, *, getpgid=None) -> bool:
    """True iff pid is alive and leads its own process group — the shape
    start_new_session=True guarantees for a process WE launched. Checked
    immediately before a killpg (R2-011): a reused PID sitting inside some
    other group can never be group-signaled through this gate. Never
    raises."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    fn = getpgid or os.getpgid
    try:
        return fn(pid) == pid
    except (ProcessLookupError, PermissionError, TypeError, OSError):
        return False


def _hands_proxy_reachable(
    host: str = HANDS_PROXY_HOST, port: int = HANDS_PROXY_PORT,
    timeout: float = 0.5,
) -> bool:
    """True if the Hearth proxy accepts a local TCP connection. Short timeout,
    never raises."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


# The being's home rooms the cage binds (Chamber rw / Lattice rw / Memory ro).
# These are useful SURFACES, not readiness prerequisites: the cage launcher
# (hands_cage.resolve_rooms) creates any that are missing at launch, so a
# missing room is a readiness NOTE, never a blocker.
HANDS_ROOMS = ("Chamber", "Lattice", "Memory")


def hands_preflight(name: str, beings_root: Path = BEINGS_ROOT) -> dict:
    """Compute the Hands readiness booleans. Filesystem + local socket only —
    no Letta call, no mutation, never raises. The room booleans are reported
    for diagnostics only; they do NOT gate readiness (see room_readiness and
    _HANDS_PREFLIGHT_GATE_KEYS). required_rooms_present is retained for
    back-compat but is no longer part of the gate."""
    being_dir = beings_root / name
    chamber = (being_dir / "Chamber").is_dir()
    lattice = (being_dir / "Lattice").is_dir()
    memory = (being_dir / "Memory").is_dir()
    letta_bin = HANDS_LETTA_CODE_BIN
    letta_ok = letta_bin.is_file() and os.access(str(letta_bin), os.X_OK)
    return {
        "cage_script_found": HANDS_CAGE_SCRIPT.is_file(),
        "letta_code_found": letta_ok,
        "bwrap_found": bool(shutil.which("bwrap")),
        "proxy_reachable": _hands_proxy_reachable(),
        "chamber_found": chamber,
        "lattice_found": lattice,
        "memory_found": memory,
        "required_rooms_present": chamber and lattice and memory,
    }


# The preflight keys that GATE launch / readiness — MECHANISM ONLY. A missing
# home room (Chamber/Lattice/Memory) is deliberately NOT a gate: it is a
# readiness note and an auto-preparable surface, never a blocker.
_HANDS_PREFLIGHT_GATE_KEYS = (
    "cage_script_found", "letta_code_found", "bwrap_found",
    "proxy_reachable",
)


def hands_preflight_ok(preflight: dict) -> bool:
    return all(bool(preflight.get(k)) for k in _HANDS_PREFLIGHT_GATE_KEYS)


def hands_room_readiness(name: str, beings_root: Path = BEINGS_ROOT) -> dict:
    """Per-room presence + the missing-room list. Reported as a NOTE alongside
    state — never gates readiness. Filesystem only; never raises."""
    being_dir = beings_root / name
    present = {r: (being_dir / r).is_dir() for r in HANDS_ROOMS}
    return {
        "chamber_found": present["Chamber"],
        "lattice_found": present["Lattice"],
        "memory_found": present["Memory"],
        "missing_rooms": [r for r in HANDS_ROOMS if not present[r]],
    }


def hands_prepare_rooms(name: str, beings_root: Path = BEINGS_ROOT) -> dict:
    """Create only the MISSING Chamber/Lattice/Memory dirs for `name`, matching
    Hearth's room ownership/mode convention (owner = the being dir's owner,
    setgid 0o2775 — the Chamber/queue pattern), so the Steward/probe_lifecycle
    can manage them unprivileged. Idempotent: existing rooms are left untouched.
    Touches NOTHING else — no Letta, no blocks, no tools, no files inside the
    rooms. Metadata only; a per-room failure is reported, never raised."""
    being_dir = beings_root / name
    try:
        st = being_dir.stat()
        owner_uid, owner_gid = st.st_uid, st.st_gid
    except OSError:
        owner_uid, owner_gid = -1, -1
    created: list[str] = []
    already: list[str] = []
    failed: list[str] = []
    for room in HANDS_ROOMS:
        p = being_dir / room
        if p.is_dir():
            already.append(room)
            continue
        try:
            p.mkdir(parents=True, exist_ok=True)
            if owner_uid >= 0:
                os.chown(str(p), owner_uid, owner_gid)
            os.chmod(str(p), 0o2775)
            created.append(room)
        except OSError:
            failed.append(room)
    return {
        "created": created,
        "already_present": already,
        "failed": failed,
        "room_readiness": hands_room_readiness(name, beings_root),
    }


def hands_control_claims_active(control: dict) -> bool:
    """True when the control pointer's status CLAIMS an active run
    (starting/running), regardless of whether the recorded process is genuinely
    ours. Separates 'a record to finalize' from 'nothing to stop'; the live-vs-
    stale distinction is hands_active_from_control / hands_is_stale."""
    return bool(control) and control.get("status") in _HANDS_ACTIVE_STATUSES


def hands_active_from_control(control: dict) -> bool:
    """A run is active iff the control pointer CLAIMS active AND /proc proves the
    recorded process is genuinely THIS Hands run — pid + start-time + cage
    cmdline (GPT-NEW-002). A 'running' record whose pid is dead, OR was reused by
    an unrelated process (same number, different starttime/cmdline), reads NOT
    active (stale); detection is the caller's to surface. Never mutates."""
    if not hands_control_claims_active(control):
        return False
    return _hands_proc_is_ours(control.get("pid"),
                               control.get("proc_starttime"),
                               control.get("being"))


def hands_is_stale(control: dict) -> bool:
    """True when the control pointer claims an active run but the recorded
    process is not genuinely ours — dead, a reused PID, or unverifiable
    (GPT-NEW-002)."""
    return (hands_control_claims_active(control)
            and not hands_active_from_control(control))


def hands_steward_state(
    *, enabled: bool, eligible: bool, preflight_ok: bool, active: bool,
) -> str:
    """Map the internal facts onto EXACTLY one Steward-facing label."""
    if not enabled or not eligible or not preflight_ok:
        return HANDS_STATE_UNAVAILABLE
    return HANDS_STATE_ACTIVE if active else HANDS_STATE_READY


def _snapshot_age_hours(created_at) -> str:
    """Hours since an ISO-8601 created_at, rounded to 0.1; '?' if unparseable."""
    try:
        ts = datetime.fromisoformat(created_at)
        return str(round((datetime.now(tz=timezone.utc) - ts).total_seconds() / 3600, 1))
    except (TypeError, ValueError):
        return "?"


def _latest_snapshot_finding(snap_parent: Path) -> dict:
    """Read-only Doctor finding for the entity's newest snapshot. Reads the
    filesystem and snapshot.json ONLY — never manifest.yaml or the .af, never
    Letta, never writes. snapshot.json carries no agent_id, so the finding is
    safe to surface. Defensive: never raises on a missing root/dir, an absent
    snapshot.json, or malformed JSON. snapshot_id (== dir name) is lexically
    time-sortable, so the newest is max() by dir name among dirs that actually
    contain a snapshot.json."""
    base = {"check": "snapshot_status", "truth_source": "vault_fs"}
    try:
        candidates = [d for d in snap_parent.iterdir()
                      if d.is_dir() and not d.name.startswith(".")
                      and (d / "snapshot.json").is_file()]
    except OSError:
        candidates = []
    if not candidates:
        return {**base, "observed": "no snapshot recorded",
                "severity": "info", "recommended": "none"}
    newest = max(candidates, key=lambda d: d.name)
    try:
        data = json.loads((newest / "snapshot.json").read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("snapshot.json is not an object")
    except (OSError, ValueError):
        return {**base, "observed": "snapshot present but unreadable",
                "severity": "warn", "recommended": "review manually"}
    overall = (data.get("verification") or {}).get("overall")
    sid = data.get("snapshot_id") or newest.name
    reason = data.get("reason_label") or "?"
    age = _snapshot_age_hours(data.get("created_at"))
    if overall == "ok":
        return {**base,
                "observed": f"latest {sid} — {reason} — {age}h — verification ok",
                "severity": "ok", "recommended": "none"}
    if overall == "incomplete":
        return {**base,
                "observed": f"latest {sid} — {reason} — {age}h — verification incomplete",
                "severity": "warn", "recommended": "review snapshot verification"}
    # Parsed but no recognizable verification.overall -> treat as unreadable.
    return {**base, "observed": "snapshot present but unreadable",
            "severity": "warn", "recommended": "review manually"}


def _snapshot_gate(
    name: str,
    kind: str,
    supplied_snapshot_id: str | None,
    probes_root: Path,
) -> tuple[str | None, str | None]:
    """Preservation-snapshot gate for the gated apply routes.

    Returns (snapshot_id, error). When error is not None, the caller refuses
    with its own _refuse(error). Otherwise it proceeds with snapshot_id, which
    may be None when no snapshot was taken.

    Behavior:
      * An explicitly supplied snapshot_id is always verified by EXACT match
        against an existing snapshot record for this entity (path-segment
        validated). Flag-independent — explicit operator request, not the
        automatic precondition. The record must be fully verified (BUG-33)
        AND its recorded artifacts must still be intact on disk — existence,
        size, and sha256 re-checked against the record itself (HR-012);
        refusals stay generic (no paths / basenames / hashes).
      * Otherwise the automatic snapshot is governed by config
        SNAPSHOT_BEFORE_MUTATION (default False):
          - False -> skip; return (None, None).
          - True  -> attempt a best-effort snapshot; on success return its id,
                     on ANY failure log and return (None, None). A failed
                     snapshot never blocks the edit.
    """
    snap_parent = (probes_root / name / "snapshots" if kind == "probe"
                   else SNAPSHOTS_ENTITIES_ROOT / name)

    # Explicit operator-supplied id: exact-match verification (flag-independent).
    if supplied_snapshot_id:
        if not _SNAPSHOT_ID_OK.fullmatch(supplied_snapshot_id):
            return (None, "snapshot_id has an invalid shape")
        record = snap_parent / supplied_snapshot_id / "snapshot.json"
        if not record.is_file():
            return (None, "snapshot_id supplied but no matching snapshot "
                          "record exists for this entity")
        # BUG-33: an identity-affecting apply's preservation gate is only
        # satisfied by a FULLY VERIFIED snapshot — an 'incomplete' or .af-less
        # record is not preservation. Read verification only (no path/id leak).
        try:
            rec = json.loads(record.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return (None, "snapshot record is unreadable — cannot satisfy the "
                          "preservation gate")
        ver = rec.get("verification") if isinstance(rec, dict) else None
        if not isinstance(ver, dict) or ver.get("overall") != "ok" \
                or not ver.get("af_present"):
            return (None, "supplied snapshot is unverified or incomplete — "
                          "cannot satisfy the preservation gate")

        # HR-012: a verified-ok RECORD is only metadata — the artifacts it
        # describes can be damaged after creation (snapshot trees are swept
        # manually), and a gate that trusts the record alone would bless a
        # mutation with preservation that no longer exists. Re-verify each
        # recorded artifact on disk against the record's own stored_as /
        # sha256 / size_bytes (the hashes snapshot_create wrote at creation).
        # Fail-closed on ANY failure or missing/malformed stanza; the refusal
        # stays generic — never echoing paths, basenames, or hashes (BUG-33
        # hygiene). chat_export is optional (verified only if present). The
        # AUTO path below keeps its FIP-2 best-effort contract untouched.
        def _artifact_ok(stanza: Any) -> bool:
            if not isinstance(stanza, dict):
                return False
            stored_as = stanza.get("stored_as")
            sha_rec = stanza.get("sha256")
            size_rec = stanza.get("size_bytes")
            # Containment: a plain basename only — no separators, no dot
            # names, no hidden files (snapshot_create never writes those).
            if (not isinstance(stored_as, str) or not stored_as
                    or "/" in stored_as or os.sep in stored_as
                    or (os.altsep and os.altsep in stored_as)
                    or stored_as in (".", "..") or stored_as.startswith(".")):
                return False
            if not isinstance(sha_rec, str) or not sha_rec:
                return False
            if (not isinstance(size_rec, int) or isinstance(size_rec, bool)
                    or size_rec <= 0):
                return False
            f = record.parent / stored_as
            try:
                if f.is_symlink() or not f.is_file():
                    return False
                if f.stat().st_size != size_rec:
                    return False
                h = hashlib.sha256()
                with open(f, "rb") as fh:
                    for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                        h.update(chunk)
                return h.hexdigest() == sha_rec
            except OSError:
                return False

        stanzas = [rec.get("af_artifact"), rec.get("manifest_copy")]
        if rec.get("chat_export") is not None:
            stanzas.append(rec.get("chat_export"))
        if not all(_artifact_ok(s) for s in stanzas):
            return (None, "supplied snapshot's recorded artifacts are missing "
                          "or altered — cannot satisfy the preservation gate")
        return (supplied_snapshot_id, None)

    # Automatic snapshot — gated by the flag, best-effort when on.
    try:
        import config as _cfg
        auto = bool(getattr(_cfg, "SNAPSHOT_BEFORE_MUTATION", False))
    except Exception as e:
        logger.warning("snapshot flag read failed (%s) — skipping",
                       type(e).__name__)
        auto = False
    if not auto:
        return (None, None)

    script = Path(__file__).resolve().parent / "snapshot_create.py"
    repo_root = Path(__file__).resolve().parent.parent
    purpose = "probe" if kind == "probe" else "prepared_home"
    try:
        proc = subprocess.run(
            [sys.executable, str(script), "--name", name,
             "--purpose", purpose, "--reason", "manual"],
            cwd=str(repo_root),
            capture_output=True, text=True, timeout=300)
    except subprocess.TimeoutExpired:
        logger.warning("snapshot timed out: %s — proceeding without", name)
        return (None, None)
    except Exception as e:
        logger.warning("snapshot launch failed (%s) — proceeding without",
                       type(e).__name__)
        return (None, None)
    if proc.returncode != 0:
        logger.warning("snapshot writer nonzero for %s — proceeding without",
                       name)
        return (None, None)
    # FIP-2: an auto-snapshot is a valid preservation reference ONLY when its
    # verification is "ok" — the same bar the SUPPLIED path enforces above (BUG-33)
    # and the move-in caller enforces (GPT-NEW-014). snapshot_create returns rc 0
    # even for an INCOMPLETE snapshot (e.g. no .af); recording that id as
    # preservation was the FIP-2 gap. A missing/unreadable verification line is
    # treated as NOT ok (fail closed). This stays BEST-EFFORT — an
    # incomplete/unverifiable auto-snapshot yields (None, None) = proceed WITHOUT a
    # snapshot (the mutation is NEVER blocked), exactly like the timeout / nonzero
    # branches; the snapshot itself is still written to disk as evidence.
    snapshot_id = None
    verification = None
    for raw in (proc.stdout or "").splitlines():
        ln = raw.strip()
        if ln.startswith("snapshot_id:"):
            snapshot_id = ln.split(":", 1)[1].strip()
        elif ln.startswith("verification:"):
            verification = ln.split(":", 1)[1].strip()
    if not snapshot_id:
        logger.warning("snapshot writer produced no id for %s — proceeding without",
                       name)
        return (None, None)
    if verification != "ok":
        logger.warning("snapshot writer verification=%s (not ok) for %s — "
                       "proceeding without recording an incomplete snapshot",
                       verification or "missing", name)
        return (None, None)
    return (snapshot_id, None)


def _compaction_receipt_after(store, key, stage, exc) -> None:
    """A known pre-send failure settles the receipt as not applied. A lost
    answer is left open; the caller stamps abandonment after the send ends."""
    if store is None or key is None or stage != "sent" or write_outcome_unknown(exc):
        return
    try:
        store.settle_mutation(*key, completed=False)
    except Exception:
        logger.warning("manual compact receipt could not be settled")


def _settle_received_compaction_error(store, key, client, agent_id, before_ids, name):
    """A received HTTP error means Letta's summarize handler has ended.

    Unchanged buffer: it did not run. Changed, or the buffer could not be
    read: the handler ended, so the being is not left paused, and the house
    does not claim the compaction succeeded. None if the receipt could not
    be settled — the caller then keeps the pause, which is still true.
    """
    changed = None
    try:
        after = client.agents.retrieve(agent_id=agent_id)
        after_ids = list(getattr(after, "message_ids", None) or [])
        changed = after_ids != list(before_ids)
    except Exception:
        changed = None
    unknown = changed is not False
    settled_ok = False
    for _ in range(2):
        try:
            store.settle_mutation(*key, completed=False, unknown=unknown)
            settled_ok = True
            break
        except Exception:
            logger.warning("manual compact receipt could not be settled")
    if not settled_ok:
        return None
    if not unknown:
        return JSONResponse(
            status_code=500,
            content={"status": "error", "name": name, "applied": False,
                     "detail": "Compaction did not run. Letta answered with an "
                               "error. You may try again."})
    return JSONResponse(
        status_code=500,
        content={"status": "error", "name": name, "applied": None,
                 "outcome": "unknown",
                 "detail": "We could not tell whether compaction happened. "
                           "Letta answered with an error, so new work is not "
                           "paused. Look at the conversation before trying again."})


def _compaction_receipt_abandon(store, key) -> None:
    if store is None or key is None:
        return
    try:
        store.abandon_mutation(*key)
    except Exception:
        logger.warning("manual compact receipt could not be closed")


def _busy_409(name: str) -> JSONResponse:
    """CONC-001 refusal (HTTP 409): the being is active and a live mutation must
    not proceed — mid-turn (in-process lock held), in a Session, held by an
    Orchestra day, or mid a Hands turn (cross-process file lease held). Redacted
    per brief §6: no agent_id, manifest key, lease-holder pid, or secret."""
    return JSONResponse(
        status_code=409,
        content={"status": "refused", "name": name, "applied": False,
                 "detail": (f"cannot apply while {name} is active (mid-turn, in "
                            "a session, held by Orchestra, or mid Hands turn) — "
                            "try again in a moment")})


def _pending_change_409(name: str, *, unreadable: bool = False) -> JSONResponse:
    """The refusal (HTTP 409) when NO turn is active but the being is paused
    by an unfinished record: an uncertain compaction, an unfinished Sleeptime
    setup, an interrupted Hands change — or a turn whose run has not been seen
    to end. "Active, try again in a moment" would be wrong: waiting need not
    clear it. The words name the kind and its remedy (Finish checking, Repair;
    never an id) in one short line: the Well-Being Center shows the first 197
    characters of `detail`, so the remedy has to be inside that. Same shape as
    _busy_409, plus one marker for the page control that words a 409 itself
    (the Lounge's Compact now): `pending_change: true` ONLY when a hold is
    open — the Lounge then carries a notice for it; `turn_unresolved: true`
    for an interrupted turn (or a store that could not be read), which has no
    such notice, so the page shows this `detail` instead. A turn that has
    stayed unsettled past five minutes (turn_reconcile.stuck_turn_notice) no
    longer gets "it clears by itself": the full notice and its command do not
    fit in 197 characters, so the line says where they are shown whole — the
    Lounge's answer to a message (nothing is sent to the being by asking).

    unreadable=True: the lease itself could not read the turn store
    (turn_store.TurnStoreUnreadable — not a LeaseBusy), so the house cannot
    prove the being has no unfinished turn. Nothing here reads the store
    again: the answer is the conservative sentence, never "it clears by
    itself"."""
    marker = "turn_unresolved"
    if unreadable:
        return JSONResponse(
            status_code=409,
            content={"status": "refused", "name": name, "applied": False,
                     marker: True,
                     "detail": (f"Cannot apply to {name} yet: the house is still "
                                "checking an earlier turn or change. Nothing was "
                                "changed.")})
    detail = (f"Cannot apply to {name} yet: the house is still checking a "
              "turn that was interrupted. Nothing was changed. It clears by "
              "itself once Letta shows that turn has ended.")
    try:
        import turn_reconcile
        import turn_store
        # Read-only: a refusal must not build a full TurnStore, whose
        # constructor creates the store and runs the house-wide retention
        # sweep (it could delete ANOTHER being's old finished turn rows). This
        # view skips the constructor and only reads; a store that does not
        # exist yet holds nothing, and is not created here.
        path = turn_lease.turn_store_path()
        words = stuck = None
        if path.exists():
            view = object.__new__(turn_store.TurnStore)
            view.path = path
            words = turn_reconcile.pending_change_refusal(view, name)
            if not words:
                stuck = turn_reconcile.stuck_turn_notice(view, name)
        if words:
            marker, detail = "pending_change", words
        elif stuck:
            detail = (f"{name} is paused: an interrupted turn has not settled. "
                      f"Nothing was changed. Send {name} a message in the "
                      "Lounge to see the command to run.")
    except Exception:
        logger.warning("pending-change notice could not be read")
        detail = (f"Cannot apply to {name} yet: the house is still checking an "
                  "earlier turn or change. Nothing was changed.")
    return JSONResponse(
        status_code=409,
        content={"status": "refused", "name": name, "applied": False,
                 marker: True, "detail": detail})


def _tool_summary(t: Any) -> dict:
    """name, type, truncated description. Never the source code."""
    desc = getattr(t, "description", None) or ""
    return {
        "name": getattr(t, "name", None),
        "type": getattr(t, "tool_type", None) or getattr(t, "type", None),
        "description": desc[:_DESC_MAX],
    }


def _block_summary(b: Any) -> dict:
    """Metadata only — the block VALUE (agent-authored) is never returned."""
    val = getattr(b, "value", None) or ""
    return {
        "label": getattr(b, "label", None),
        "description": getattr(b, "description", None),
        "character_count": len(val),
        "limit": getattr(b, "limit", None),
        "read_only": bool(getattr(b, "read_only", False)),
    }


def _profile_threads_note(name: str) -> str | None:
    """A warning when the being has conversation profiles. Each profile thread
    keeps its own copy of the system message (compiled when the thread was
    created); an agent recompile refreshes the default thread only (HEARTH_STATE
    §9), so a change made here does not reach those threads. Fail-soft: an
    unreadable manifest reads as "no profiles"."""
    try:
        has_threads = bool(being_config.conversation_profiles(name))
    except Exception:
        has_threads = False
    if not has_threads:
        return None
    return ("this change reaches only the being's default thread — its profile "
            "threads keep their own copy of its instructions and blocks and are "
            "not refreshed")


def _dump_compaction(comp: Any) -> dict | None:
    """Safe subset of compaction_settings. Drops model_settings, which can
    carry provider config; keeps the inspectable knobs only. Returns None if
    the field is absent (0.16.7 read-back of this field is unverified)."""
    if comp is None:
        return None
    if hasattr(comp, "model_dump"):
        d = comp.model_dump(mode="json")
    elif isinstance(comp, dict):
        d = comp
    else:
        return None
    out = {k: d.get(k) for k in
           ("mode", "sliding_window_percentage", "clip_chars", "model")}
    # The summarize-on-eviction `prompt` TEXT is RELOCATED (Step 4) to the gated
    # editor endpoint GET /api/manage/agents/{name}/compaction/prompt/plan —
    # generic /config carries presence + length only, never the text (so the
    # prompt never crosses this generic surface). Provider model settings (read
    # field `api_model_settings`, write field `model_settings`) MAY carry
    # provider/API config: surface only a redacted presence flag, never the value.
    prompt = d.get("prompt")
    out["prompt_present"] = isinstance(prompt, str) and len(prompt) > 0
    out["prompt_length"] = len(prompt) if isinstance(prompt, str) else None
    ms = d.get("model_settings")
    if ms is None:
        ms = d.get("api_model_settings")
    out["model_settings_present"] = bool(ms)
    return out


def _runtime_field_in_range(field: str, value: Any) -> bool:
    """True iff `value` is a valid live setting for a writable runtime scalar.
    Shared by /runtime/plan (preview) and /runtime/apply (gate) so the dry-run
    and the write never disagree. temperature: real number in [0.0, 2.0];
    max_tokens: int > 0; max_reasoning_tokens: int >= 0. bool is rejected for
    the int fields (bool is an int subclass in Python). context_window is not
    listed — it is model-aware and not writable on this surface."""
    if field == "temperature":
        return (isinstance(value, (int, float)) and not isinstance(value, bool)
                and 0.0 <= float(value) <= 2.0)
    if field == "max_tokens":
        return isinstance(value, int) and not isinstance(value, bool) and value > 0
    if field == "max_reasoning_tokens":
        return isinstance(value, int) and not isinstance(value, bool) and value >= 0
    return False


# Context-window bounds (the model-aware crux). The floor keeps a usable input
# budget above the model's output reservation; the ceiling is the live model
# registry's max_context_window (fetched fresh per call — never cached). These
# constants are the only tuning knobs and are shared by plan + apply via
# _context_window_verdict so the dry-run and the write can never disagree.
_MIN_CONTEXT_WINDOW = 4096
_CONTEXT_WINDOW_HEADROOM = 2048   # floor = max(MIN, current_max_tokens + this)


def _context_window_floor(current_max_tokens: Any) -> int:
    """Smallest context_window we permit: at least _MIN_CONTEXT_WINDOW, and at
    least the current output budget (max_tokens) plus headroom so the model
    keeps room for input. A missing/invalid max_tokens falls back to the floor
    constant alone (never raises)."""
    floor = _MIN_CONTEXT_WINDOW
    if (isinstance(current_max_tokens, int) and not isinstance(current_max_tokens, bool)
            and current_max_tokens > 0):
        floor = max(floor, current_max_tokens + _CONTEXT_WINDOW_HEADROOM)
    return floor


def _context_window_verdict(target: Any, current: Any, model_max: Any,
                            current_max_tokens: Any) -> dict:
    """Pure validation verdict for a context_window target. Shared by the plan
    (which reports the flags and returns 200) and the apply (which maps them to
    status codes). model_max is None => the model handle was not found in the
    live registry (or the registry was unreadable): unknown_max, which the apply
    treats as fail-closed (cannot validate the ceiling -> refuse). All booleans
    are computed only when target is a positive int; would_change/no_op require a
    known current value."""
    floor = _context_window_floor(current_max_tokens)
    positive_int = (isinstance(target, int) and not isinstance(target, bool)
                    and target > 0)
    unknown_max = model_max is None
    below_floor = bool(positive_int and target < floor)
    over_max = bool(positive_int and (model_max is not None) and target > model_max)
    would_change = bool(positive_int and current is not None and target != current)
    no_op = bool(positive_int and current is not None and target == current)
    in_range = bool(positive_int and not unknown_max
                    and not below_floor and not over_max)
    return {
        "target": target, "floor": floor, "positive_int": positive_int,
        "unknown_max": unknown_max, "below_floor": below_floor,
        "over_max": over_max, "in_range": in_range,
        "would_change": would_change, "no_op": no_op,
    }


def _window_rule(handle: Any, target: Any, model_max: Any,
                 max_tokens: Any, default: Any = None) -> Any:
    """The window the shared post-swap step (model_swap.apply_post_swap_
    settings) leaves on `handle` after a full switch onto it, when `target` is
    the remembered override and `max_tokens` the reply allowance its clamp
    floors on: an API body's model_swap.clamp_window (rounded DOWN to whole
    thousands after its reply floor), a llama.cpp body's
    model_swap.llamacpp_target_window (capped at the served window minus reply
    headroom, rounded down — and None, "no change", under its 4,096 minimum).
    Any other (Ollama) body starts at its registry DEFAULT — `default`, the
    row's context_window, the post-swap window model_swap.planned_window uses
    — and its rule is reduce-only (model_swap.local_target_window): the
    override when it is lower, else the default itself (Grok's post-landing
    review, finding 1, fix round 6). None when the rule makes no change or
    cannot tell (an Ollama default that is unknown). Never raises."""
    try:
        if model_swap.is_api_model(handle):
            row = SimpleNamespace(handle=handle, model=handle,
                                  max_context_window=model_max)
            one_row = SimpleNamespace(models=SimpleNamespace(
                list=lambda: [row]))
            got = model_swap.clamp_window(one_row, handle, target,
                                          current_max_tokens=max_tokens)
        elif model_swap.is_llamacpp_handle(handle):
            got = model_swap.llamacpp_target_window(model_max, target)
        elif (isinstance(default, int) and not isinstance(default, bool)
                and default > 0):
            lowered = model_swap.local_target_window(default, target)
            got = lowered if lowered is not None else default
        else:
            got = None
    except Exception:
        got = None
    return (got if isinstance(got, int) and not isinstance(got, bool)
            and got > 0 else None)


def _reapplied_window(handle: Any, target: Any, model_max: Any,
                      max_tokens: Any, default: Any = None) -> tuple:
    """(back, record) for a CONTEXT request of `target` on `handle`, from the
    numbers the route validated against (Grok's LOW note 2, Stream J1 fix
    round 3; Codex's confirming pass 3, finding 1, fix round 4).

    `back` is the window a later swap back onto the model re-applies
    (_window_rule): 111,616 -> 111,000; at the API floor 18,432 -> 18,000.
    `record` is the value the apply REMEMBERS: `back` itself when re-applying
    `back` gives `back` again — the record then equals what comes back — else
    the request, which re-applies to `back` by definition. The second case is
    a llama.cpp body at its minimum: 4,096 comes back as 4,000, but a
    remembered 4,000 would mean "no change" and leave the raw window the
    naked swap sets, so 4,096 is remembered and re-applies to 4,000 every
    time. An Ollama body (`default`, its registry default) starts at that
    default and only lowers it: 65,536 over a 40,960 default comes back as
    40,960, which is remembered (fix round 6). The rule cannot tell -> (None,
    target): the request is remembered as is, and nothing is claimed about
    what comes back. A target that is not a positive int -> (target, target).
    Never raises."""
    if not (isinstance(target, int) and not isinstance(target, bool)
            and target > 0):
        return target, target
    back = _window_rule(handle, target, model_max, max_tokens, default)
    if back is None:
        return None, target
    if _window_rule(handle, back, model_max, max_tokens, default) != back:
        return back, target
    return back, back


def _swap_back_allowance(handle: Any, registry_max_tokens: Any,
                         current_max_tokens: Any) -> Any:
    """The reply allowance (max_tokens) a FULL swap back onto `handle` leaves
    — the value the shared step's clamp floors on after it (Codex's
    confirming pass 3, finding 3; the rule model_swap.planned_window uses for
    a swap from another model): the overlay's corrected output cap when the
    overlay names the handle (two_step_model_swap applies it), else the
    registry row's max_tokens (Letta re-derives it on the handle lookup), else
    — neither known — the current one. A tuned current allowance does not
    survive a swap away and back. Never raises."""
    try:
        corrected = model_swap.corrected_max_output(handle)
    except Exception:
        corrected = None
    for value in (corrected, registry_max_tokens):
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value
    return current_max_tokens


def _remembered_window_note(handle: Any, requested: Any, back: Any,
                            record: Any, floor: Any,
                            allowance_back: Any = None,
                            allowance_now: Any = None,
                            default: Any = None) -> str | None:
    """The plain-language note when a later switch back to the model would
    not re-apply the window requested (_reapplied_window): what is
    remembered, what comes back — the reply allowance that switch restores
    when it differs from today's — and, when the window that comes back
    falls under the reply floor, the floor and the whole thousand that keeps
    it. The reason named follows the body's rule: whole thousands within the
    model's limits (API, llama.cpp), or an Ollama body's start at its
    registry default, which a switch can only lower. None when they agree or
    the rule cannot tell."""
    if (not isinstance(back, int) or isinstance(back, bool)
            or not isinstance(requested, int) or back == requested):
        return None
    restores = ""
    if (isinstance(allowance_back, int) and not isinstance(allowance_back, bool)
            and allowance_back != allowance_now):
        restores = (f"restores its {allowance_back:,}-token reply allowance "
                    "and ")
    if (not model_swap.is_api_model(handle)
            and not model_swap.is_llamacpp_handle(handle)
            and isinstance(default, int) and not isinstance(default, bool)):
        why = (f"a switch onto that model starts at its {default:,}-token "
               "default and can only lower it")
    else:
        why = ("that model's window rule keeps whole thousands, within what "
               "the model allows")
    note = (f"the window is remembered for {handle or 'this model'} as "
            f"{record:,}: a later switch back to this model {restores}"
            f"re-applies it as {back:,}, not the {requested:,} requested "
            f"({why})")
    if (isinstance(floor, int) and not isinstance(floor, bool)
            and back < floor):
        keep = -(-floor // 1000) * 1000
        note += (f"; {back:,} is under the {floor:,}-token reply floor, so "
                 f"{keep:,} or more keeps it")
    return note


# Compaction-settings bounds (HOW compaction behaves once triggered — the
# context window controls WHEN it triggers). Mirrors the context-window knobs.
# The write sends ONLY the changed editable field(s); on Letta 0.16.7
# agents.update(compaction_settings=…) MERGES field-by-field (probe-confirmed),
# so the hidden summarize `prompt` and provider `model_settings` are never
# touched. Only sliding_window_percentage and clip_chars are writable; mode /
# prompt / model_settings / model are read-only on this surface.
_MIN_CLIP_CHARS = 1000


def _num_close(a: Any, b: Any) -> bool:
    """Numeric equality with a float tolerance; None-safe (both None == equal,
    exactly one None == not equal). Shared by the compaction verdict (no-op /
    would_change) and the apply read-back so they can never disagree."""
    if a is None or b is None:
        return a is None and b is None
    try:
        return abs(float(a) - float(b)) <= 1e-9
    except (TypeError, ValueError):
        return a == b


def _compaction_field_in_range(field: str, value: Any) -> bool:
    """True iff `value` is a valid live setting for a writable compaction field.
    sliding_window_percentage: real number in (0.0, 1.0]; clip_chars: int >=
    _MIN_CLIP_CHARS. bool is rejected for both (bool is an int subclass)."""
    if field == "sliding_window_percentage":
        return (isinstance(value, (int, float)) and not isinstance(value, bool)
                and 0.0 < float(value) <= 1.0)
    if field == "clip_chars":
        return (isinstance(value, int) and not isinstance(value, bool)
                and value >= _MIN_CLIP_CHARS)
    return False


_COMPACTION_WRITABLE = ("sliding_window_percentage", "clip_chars", "model")


def _compaction_verdict(requested: dict, current: dict,
                        model_allow: set | None = None) -> dict:
    """Pure validation verdict for a compaction-settings change. Shared by the
    plan (reports the flags, returns 200) and the apply (maps them to status
    codes) so the dry-run and the write can never disagree. `requested` maps each
    writable field -> value (None = not supplied); `current` maps the same fields
    -> current live value.

    The numeric fields (sliding_window_percentage, clip_chars) validate via
    _compaction_field_in_range. The `model` field is a summarizer-model HANDLE
    string validated against `model_allow` (the model_options.json allow-list):
      - model_allow is None  => the allow-list could not be read; a model change
        is fail-closed (flag `model_unreadable`; the apply refuses HTTP 422 — we
        never write an unvalidatable handle, mirroring context-window unknown-max);
      - handle present but not in the list => flag `model_not_allowed` (HTTP 400).
    Clearing to provider default (model=None) is NOT a change here — None means
    'not supplied'. At least one writable field must be supplied and valid;
    would_change is per-field; no_op is True when something was supplied, nothing
    is invalid/unreadable, and nothing changes."""
    fields: dict = {}
    any_requested = False
    any_out_of_range = False
    any_would_change = False
    model_unreadable = False
    model_not_allowed = False
    for f in _COMPACTION_WRITABLE:
        req_val = requested.get(f)
        cur_val = current.get(f)
        if req_val is None:
            fields[f] = {"current": cur_val, "requested": None,
                         "would_change": False, "in_range": None}
            continue
        any_requested = True
        if f == "model":
            if model_allow is None:
                # allow-list unreadable -> cannot validate (fail-closed).
                model_unreadable = True
                in_range = None
                wc = False
            else:
                in_range = bool(isinstance(req_val, str) and req_val
                                and req_val in model_allow)
                if not in_range:
                    model_not_allowed = True
                    any_out_of_range = True
                wc = bool(in_range and req_val != cur_val)
        else:
            in_range = _compaction_field_in_range(f, req_val)
            if not in_range:
                any_out_of_range = True
            wc = bool(in_range and not _num_close(cur_val, req_val))
        if wc:
            any_would_change = True
        fields[f] = {"current": cur_val, "requested": req_val,
                     "would_change": wc, "in_range": in_range}
    no_op = bool(any_requested and not any_out_of_range
                 and not any_would_change and not model_unreadable)
    return {
        "fields": fields,
        "any_requested": any_requested,
        "any_out_of_range": any_out_of_range,
        "any_would_change": any_would_change,
        "model_unreadable": model_unreadable,
        "model_not_allowed": model_not_allowed,
        "no_op": no_op,
    }


def _compaction_state_dict(state: Any) -> dict:
    """Raw compaction_settings as a dict from a retrieved AgentState (internal
    use — MAY contain the prompt text + provider value; callers MUST redact via
    _compaction_public before returning anything). Never raises."""
    comp = getattr(state, "compaction_settings", None) if state is not None else None
    if comp is None:
        return {}
    if hasattr(comp, "model_dump"):
        return comp.model_dump(mode="json")
    return comp if isinstance(comp, dict) else {}


def apply_compaction_fields(client: Any, agent_id: str, fields: dict) -> Any:
    """Partial compaction merge + fresh read, shared by WBC and move-in.

    Caller validates fields and holds its existing turn lock/lease. Only the
    requested fields are sent; prompt and provider settings are never resent.
    Returns the retrieved state, never the update's acknowledgement. Caller
    verifies its requested values and decides how to report a partial failure.
    """
    client.agents.update(agent_id=agent_id, compaction_settings=fields)
    return client.agents.retrieve(agent_id=agent_id)


def _compaction_public(cd: Any) -> dict:
    """Redacted public view of compaction_settings for the WRITE surface (plan +
    apply responses). NEVER returns the summarize prompt TEXT or the
    model_settings VALUE — only presence + length + non-sensitive scalars (mode,
    sliding_window_percentage, clip_chars, summarizer model handle). Distinct
    from _dump_compaction (the inspector path, which surfaces the prompt text by
    design); this helper exists so the write surface never echoes the text."""
    if not isinstance(cd, dict):
        cd = {}
    prompt = cd.get("prompt")
    has_prompt = isinstance(prompt, str) and len(prompt) > 0
    ms = cd.get("model_settings")
    if ms is None:
        ms = cd.get("api_model_settings")
    return {
        "mode": cd.get("mode"),
        "sliding_window_percentage": cd.get("sliding_window_percentage"),
        "clip_chars": cd.get("clip_chars"),
        "model": cd.get("model"),
        "prompt_present": has_prompt,
        "prompt_length": len(prompt) if isinstance(prompt, str) else None,
        "model_settings_present": bool(ms),
    }


def _prompt_hash(s: Any) -> str | None:
    """sha256 prefix of a prompt string — equality / no-op / read-back evidence
    WITHOUT ever surfacing the text. None for a non-string. Shared by the gated
    compaction-prompt plan + apply so they agree."""
    if not isinstance(s, str):
        return None
    return hashlib.sha256(s.encode("utf-8")).hexdigest()[:16]


# Large-input policy (per-being chat-intake guard, Hearth-side manifest config).
# Selectable modes: allow, block, route_to_file (route_to_file parks an oversized
# message to the being's Memory/inbox and hands the being a pointer). warn is
# still planned (needs a non-blocking warning channel on the converse path).
_INPUT_POLICY_MODES = ("allow", "block", "route_to_file")
_INPUT_POLICY_PLANNED_MODES = ("warn",)
_INPUT_POLICY_MIN_THRESHOLD = 1
_INPUT_POLICY_MAX_THRESHOLD = 1_000_000   # sane upper bound (chars); far past any chat turn


def _global_input_policy() -> dict:
    """The GLOBAL large-input default, read defensively from config.py (the paused
    chat guard: MAX_TURN_CHARS_GUARD_ENABLED + MAX_TURN_CHARS). A
    missing/unreadable config yields a safe inert default (allow, no threshold).
    Reads config only — never server.py; never raises."""
    enabled, thr, default_mode = False, None, "route_to_file"
    try:
        import config as _cfg
        enabled = bool(getattr(_cfg, "MAX_TURN_CHARS_GUARD_ENABLED", False))
        raw = getattr(_cfg, "MAX_TURN_CHARS", None)
        if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
            thr = raw
        # The guard-ON default mode is configurable (config.LARGE_INPUT_DEFAULT_MODE);
        # missing -> route_to_file (the decided default), an unrecognized value ->
        # block (protective). guard-OFF is always allow, regardless of this value.
        dm = getattr(_cfg, "LARGE_INPUT_DEFAULT_MODE", "route_to_file")
        default_mode = dm if dm in _INPUT_POLICY_MODES else "block"
    except Exception as e:
        logger.warning("global input-policy default read failed (%s)", type(e).__name__)
    return {"mode": default_mode if enabled else "allow", "threshold": thr, "enabled": enabled}


def _norm_input_block(b: Any) -> dict:
    """Normalize a manifest `large_input_policy` block to {mode, threshold},
    keeping only a recognized mode and a positive-int threshold (else None).
    Used for the no-op compare + read-back equality."""
    b = b if isinstance(b, dict) else {}
    mode = b.get("mode") if b.get("mode") in _INPUT_POLICY_MODES else None
    raw = b.get("threshold")
    thr = raw if (isinstance(raw, int) and not isinstance(raw, bool) and raw > 0) else None
    return {"mode": mode, "threshold": thr}


def _effective_input_policy(block: Any, gdefault: dict) -> dict:
    """Resolve the effective policy from a manifest block + the global default,
    with a source ('per-being' | 'inherited') per field. An unrecognized/absent
    mode or a non-positive/absent threshold inherits the global default."""
    nb = _norm_input_block(block)
    mode_set = nb["mode"] is not None
    thr_set = nb["threshold"] is not None
    return {
        "mode": nb["mode"] if mode_set else gdefault["mode"],
        "mode_source": "per-being" if mode_set else "inherited",
        "threshold": nb["threshold"] if thr_set else gdefault["threshold"],
        "threshold_source": "per-being" if thr_set else "inherited",
    }


# Per-being in-flight guard for the chat-history-export route. This MIRRORS
# the mechanism server.py uses for POST /api/export/{being} rather than sharing
# that object — manage_router never imports from server.py by design (see
# module docstring). A double-click on the export button hits this same set
# and gets a clean 409 instead of two colliding subprocesses; and because
# every export writes a fresh dated basename (never --force), even a
# cross-route race writes distinct files and can never overwrite.
# Since 2026-10-09 the export's OWN worker thread claims and releases the mark
# (the route's _job), so the set is shared between threads and every
# read-modify-write holds _chat_exports_lock.
_chat_exports_in_flight: set[str] = set()
_chat_exports_lock = threading.Lock()
# How long the export script may run before the Hearth kills and reaps it.
CHAT_EXPORT_TIMEOUT_S = 600.0
# How long a manual compaction waits for Letta's answer (O4-07, 2026-10-11). The
# SDK default is 60 s, but the summary of a large context takes longer (a
# 249,000-token one was measured at 82 s), so at 60 s "could not tell — paused"
# was the normal result on a real resident. The being's lease is already held
# for this one call; ten minutes is the same bound the chat export has. Only
# the wait changes: what happens after an answer, an error or no answer does not.
MANUAL_COMPACT_WAIT_S = 600.0


async def _export_on_own_thread(name: str, job):
    """Run `job()` on its OWN thread and wait for its result — this module's
    copy of server.py's _owned_job (manage_router never imports from
    server.py), used by the chat-history export. Whatever the job takes (the
    being's turn lease, the in-flight mark) it holds for its whole run and
    lets go of itself, when it ends: a request cancelled while waiting (a
    shutdown, a deadline) neither stops the job nor releases anything early.
    (Not asyncio.to_thread: its shared pool can queue a job, and it drops a
    failure nobody is waiting for.) The job's exception is re-raised to the
    waiter; with the waiter gone, a failure is still recorded in one bounded
    line (OCT-04). A non-daemon thread, like the pool's: an exiting Hearth
    waits for a job it started."""
    loop = asyncio.get_running_loop()
    waiter = loop.create_future()

    def _deliver(result, error) -> None:
        if waiter.done():
            # The waiter was cancelled: nobody to answer.
            if (isinstance(error, Exception)
                    and not isinstance(error, HTTPException)):
                error_surface.log_error(logger, error_surface.new_ref(), error,
                                        stage=name)
            return
        if error is not None:
            waiter.set_exception(error)
        else:
            waiter.set_result(result)

    def _run() -> None:
        result = error = None
        try:
            result = job()
        except BaseException as e:       # handed to the waiter, never lost
            error = e
        try:
            loop.call_soon_threadsafe(_deliver, result, error)
        except RuntimeError:
            pass                         # the loop has closed (shutdown)

    threading.Thread(target=_run, name=f"hearth-{name}", daemon=False).start()
    return await waiter


def _chat_export_409(name: str, why: str) -> JSONResponse:
    """The chat-history export's refusal while the being is occupied (HTTP
    409), in _busy_409's plain words. `why`: "busy" (another surface holds the
    turn lease — a turn, a session, an Orchestra day, a Hands turn, another
    mutation), "unresolved" (an earlier turn's remote run has not been seen to
    end: the Hearth is reconciling it) or "running" (an export of this being
    is already in flight). The sentence rides in `error` — the field this
    route's page shows — and in `detail`, where the other guarded routes carry
    theirs. Redacted like _busy_409: no agent_id, no lease-holder pid, no
    path."""
    if why == "running":
        text = "a chat-history export is already running for this being"
    elif why == "unresolved":
        text = (f"cannot export while {name} is paused after an interruption — "
                "nothing was exported. This usually clears within a few minutes. "
                f"If it is still here after five minutes, send {name} a message "
                "in the Lounge to see what to do.")
    elif why == "unreadable":
        # The lease could not read the turn store: _pending_change_409's words.
        text = (f"cannot export from {name} yet: the house is still checking an "
                "earlier turn or change — nothing was exported")
    else:
        text = (f"cannot export while {name} is active (mid-turn, in a session, "
                "held by Orchestra, or mid Hands turn) — try again in a moment")
    return JSONResponse(
        status_code=409,
        content={"status": "refused", "name": name, "exported": False,
                 "error": text, "detail": text})


def _newest_artifact(directory: Path, pattern: str, *,
                     extra_candidates: tuple | list[Path] = ()) -> dict | None:
    """Read-only summary of the newest file matching `pattern` in `directory`:
    {basename, modified (ISO), count}, or None if no files are found. Optional
    extra_candidates are already name-matched files from another root.

    BASENAME ONLY — never a full path. Used by GET /agents/{name}/preservation
    to summarise the restore-point .af stream and the chat-history archive
    folder. `pattern` is built from a resolved safe-name by the caller, so the
    glob root/pattern can't be steered by a raw request parameter. Race-safe:
    files that vanish between glob and stat are skipped; count reflects the
    files actually stat-able."""
    try:
        candidates = list(directory.glob(pattern)) + list(extra_candidates)
    except OSError:
        return None
    stamped: list[tuple[float, Path]] = []
    for p in candidates:
        # Never count a partial-write temp ('.af.tmp') or a PRES-002 quarantine
        # marker ('.af.incomplete') as the latest artifact. The caller's literal
        # '.af' glob suffix already excludes both (glob '*.af' does not match
        # '*.af.tmp'/'*.af.incomplete'), so this is belt-and-suspenders: it keeps
        # the guarantee independent of the pattern a caller happens to pass.
        if p.name.endswith((".tmp", ".incomplete")):
            continue
        try:
            if p.is_file():
                stamped.append((p.stat().st_mtime, p))
        except OSError:
            continue
    if not stamped:
        return None
    mtime, newest = max(stamped, key=lambda t: t[0])
    modified = datetime.fromtimestamp(mtime, tz=timezone.utc).astimezone().isoformat()
    return {"basename": newest.name, "modified": modified, "count": len(stamped)}


# exact-boundary .af match (PRES-003): the ONE definition lives in snapshot_create;
# this module uses it by name (2026-10-11, K-B2 — a second copy here could drift
# from the original, e.g. keep matching 'lucien-prime-….af' for a home named 'lucien').
from snapshot_create import _af_home_names, _af_name_matches  # noqa: E402  scripts/ (render_orientation already imports it)


# sha256 hex, as the pages send it (the Lounge panel's and the WBC's loaded_sha).
_SHA256_HEX = re.compile(r"[0-9a-f]{64}")


# ── router factory ────────────────────────────────────────────────────────

async def _courtesy_orientation_refresh(client, name: str, agent_id,
                                        resp: JSONResponse) -> JSONResponse:
    """Living Files (INN-06): after a SUCCESSFUL state-changing apply on one of
    the mutations that alter what the generated kit files describe (model,
    tools, context window, compaction), refresh 90_tools_quickref.md /
    91_model_passport.md from live state — a courtesy, not part of the
    mutation contract. Runs strictly AFTER _guarded_mutation (or the inline
    lock+lease) has released — refresh_generated takes no lease (CONC-D: only
    the mutation is guarded). FAIL-OPEN: any failure logs one line and the
    route's response is returned byte-untouched; a non-200 response skips the
    refresh entirely. A kitless home (no Memory/orientation/) is a silent
    no-op inside refresh_generated, so probes and raw agents stay pristine."""
    if getattr(resp, "status_code", None) != 200 or not agent_id:
        return resp
    try:
        changed = await asyncio.to_thread(
            render_orientation.refresh_generated, client, name, agent_id)
        if changed:
            logger.info("orientation kit refreshed for %s", name)
    except Exception as e:  # noqa: BLE001 — a courtesy never alters the response
        logger.warning("orientation refresh skipped for %s (%s)",
                       name, type(e).__name__)
    return resp


async def _courtesy_preservation_facts(name: str,
                                       resp: JSONResponse) -> JSONResponse:
    """WILD-03 dark layer: after a SUCCESSFUL restore point, refresh the
    being's Steward-side preservation-facts sidecar (counts/dates only —
    render_orientation.refresh_continuity, which also honors the dark
    card-flag). The spec's own opportunistic moment ('re-render after
    restore_point_apply's read-back succeeds'), run strictly AFTER the
    route's lock+lease released. FAIL-OPEN; the response is returned
    byte-untouched; a non-success status skips (the restore-point success is
    a 201)."""
    if getattr(resp, "status_code", None) not in (200, 201):
        return resp
    try:
        await asyncio.to_thread(render_orientation.refresh_continuity, name)
    except Exception as e:  # noqa: BLE001 — a courtesy never alters the response
        logger.warning("preservation-facts refresh skipped for %s (%s)",
                       name, type(e).__name__)
    return resp


def create_manage_router(
    client,
    get_lock=None,
    lease=None,
    beings_root: Path = BEINGS_ROOT,
    probes_root: Path = PROBES_ROOT,
    backups_root: Path = LETTA_BACKUPS_ROOT,
    context_tokens=None,
    model_switch_gate=None,
    live_run_gate=None,
) -> APIRouter:
    """Build the read-only management router.

    Args:
      client:       the Letta client constructed in server.py (shared).
      get_lock:     get_lock(agent_id) -> asyncio.Lock | None is the
                    message-layer per-agent lock (from server.py), used by the
                    gated block-apply route to refuse with 409 when the agent
                    is mid-turn; None means the check is unavailable and the
                    route documents that.
      lease:        CONC-001 cross-process turn-lease bundle (mirrors the proxy's
                    injection in server.py): an object exposing lease_busy(name),
                    turn_lease(name, holder, *, blocking=...), and LeaseBusy.
                    Used by /model/apply and /runtime/apply to refuse with 409
                    when a Session / Orchestra day / Hands turn holds the being's
                    file lease. None means lease parity is unavailable (those
                    routes fall back to the in-process lock only — the existing
                    lease-less unit constructions keep working unchanged).
      live_run_gate: live_run_gate(name) -> "day" | "session" | None, whether
                    this being's own autonomous day or Session runner is alive
                    (server.py injects the Conductor's day check and
                    _runner_running_for — a day or Session holds the turn lease
                    only inside a turn, so between turns Remove would otherwise
                    go through). /beings/{name} DELETE answers 409 with it,
                    before the final restore point. None, or a gate that
                    raises: no such check (the existing convention).
      beings_root:  being-manifest directory (override for tests).
      probes_root:  probe-manifest directory (override for tests).
      backups_root: dated Letta .af backup directory (override for tests).
      context_tokens: context_tokens(agent_id) -> int | None, the last turn's
                    measured context size (server.py keeps it for the Lounge
                    meter). Used by /model/plan's smaller-window warning
                    (O4-05). None (the default): the plan falls back to a
                    rough estimate from the number of messages in context.
      model_switch_gate: model_switch_gate(name, model) -> str | None, the
                    plain reason a being must not be switched onto that model
                    now (server.py injects conductor.model_switch_refusal:
                    its own day is running, or another being is busy on a
                    different local model — Kimi M2). /model/apply answers
                    409 with it. None (the default): no such check.
    """
    router = APIRouter()

    # -- client/filesystem-bound helpers (closures) ------------------------

    def _retrieve(agent_id: str) -> tuple[Any, str]:
        """Return (AgentState | None, live_state). Never raises.

        live_state: "ok" | "deleted" (404 from Letta) | "unreachable".
        """
        try:
            return client.agents.retrieve(agent_id=agent_id), "ok"
        except NotFoundError:
            return None, "deleted"
        except (APIConnectionError, APITimeoutError):
            return None, "unreachable"
        except Exception as e:  # never crash the server on a Letta hiccup
            logger.warning("agents.retrieve failed (%s)", type(e).__name__)
            return None, "unreachable"

    def _dedupe_tools(agent_id: str) -> list:
        """Attached tools, deduped by id (limit=1000 + dedupe: the 0.16.7
        agents.tools.list duplicate-rows bug)."""
        seen: dict = {}
        for t in client.agents.tools.list(agent_id=agent_id, limit=1000):
            tid = getattr(t, "id", None)
            if tid is not None and tid not in seen:
                seen[tid] = t
        return list(seen.values())

    def _stored_history(agent_id: str, mids=None, cap: int = 1000) -> tuple:
        """Bounded page and oldest-boundary read of the MAIN thread,
        compared with the in-context list `mids` by identity
        (context_weather.stored_vs_context — the same comparison the converse
        path makes). Returns (stored|None, capped, beyond, oldest_iso|None):

          stored  stored MESSAGES the read shows — distinct ids, not listed
                  items (Letta lists one reply with reasoning or a tool call
                  as several items under one id);
          capped  filled cap or unproven coverage: `stored` is a floor;
          beyond  True / False / None — a stored message is provably outside
                  the live context / provably none is / not knowable;
          oldest  the being's recency horizon: the earliest timestamp among
                  listed rows whose id is in `mids` (explicit min, never list
                  order); approximate when capped (the true oldest in-context
                  row might not be on the page).

        Never raises — a Letta hiccup yields (None, False, None, None),
        mirroring the tool/block count guards. Counts, booleans and one
        timestamp only — no content, no IDs cross out of here."""
        try:
            msgs, stored, capped, beyond = context_weather.read_stored_history(
                client, agent_id, mids, cap)
            return stored, capped, beyond, context_weather.oldest_in_context(
                msgs, mids)
        except Exception as e:
            logger.warning("config persisted count failed (%s)", type(e).__name__)
            return None, False, None, None

    def _persisted_message_count(agent_id: str, mids, cap: int = 1000) -> tuple:
        """Bounded count of stored history messages on the main thread.
        Returns (count|None, capped: bool) — _stored_history's first two."""
        stored, capped, _beyond, _oldest = _stored_history(agent_id, mids, cap)
        return stored, capped

    def _probe_manifest(name: str) -> dict | None:
        path = probes_root / f"{name}.yaml"
        if not path.is_file():
            return None
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (yaml.YAMLError, OSError):
            return None
        return data if isinstance(data, dict) else None

    def _resolve(name: str) -> tuple[str, str, dict]:
        """name -> (agent_id, kind, manifest). kind is "being" or "probe".

        Resolution is manifest-only (caller never supplies an agent_id):
        a being scaffold under beings_root wins; otherwise a probe manifest
        under probes_root. Raises 400 on an unsafe name, 404 if neither
        resolves to an agent_id.
        """
        # Defense-in-depth at the filesystem sink (the manifest path is built
        # from `name` below). Reject any path-bearing or percent-encoded
        # character that could survive FastAPI routing, plus anything outside
        # [A-Za-z0-9_-]. Backs up _safe_name() in the handlers and also guards
        # any direct caller of _resolve.
        if (not name) or any(c in name for c in "./\\%") or not _NAME_OK.fullmatch(name):
            raise HTTPException(status_code=400, detail="invalid name")
        try:
            cfg = being_config.load(name)
            aid = cfg.get("agent_id")
            if aid:
                return aid, "being", cfg
        except (FileNotFoundError, ValueError):
            pass
        pm = _probe_manifest(name)
        if pm and pm.get("agent_id"):
            return pm["agent_id"], "probe", pm
        raise HTTPException(status_code=404, detail="unknown being or probe")

    async def _guarded_mutation(name: str, agent_id: str | None, holder: str,
                                run, *, hold_lease: bool = True,
                                allow_unresolved: bool = False,
                                hand_lease: bool = False) -> JSONResponse:
        """CONC-001 shared mid-turn guard (Charter §2.5; the most destructive op
        in a continuity-first home must not run while the being is mid-turn).

        Wraps ONLY the live mutation `run` (a PLAIN, non-async zero-arg callable
        returning the route's response — it runs on the owned job's thread)
        with the two real concurrency guards already injected into this
        router — never inventing a new lock or lease:

          • cross-process turn lease (when a `lease` bundle is injected): a
            non-blocking `lease_busy(name)` pre-check returns the sanitized 409
            immediately when the being is held by a Session / Orchestra day /
            Hands turn / Lounge turn. With hold_lease=True the lease is then held
            (turn_lease(name, holder, blocking=False)) across `run`, and a
            LeaseBusy at acquire (the pre-check→acquire TOCTOU race) also returns
            the 409 — the model_apply / runtime_apply shape, which the follow-up
            capability/system/context-window routes reuse as-is. With
            hold_lease=False the flock is NOT held across `run`: that mode is for
            a `run` that is a SUBPROCESS which takes the SAME lease itself (the
            being_lifecycle delete path) — holding it here too would self-deadlock
            the child; the pre-check still gives the operator a fast 409.

          • in-process per-agent asyncio lock (when get_lock + agent_id are
            available): a held lock returns 409; otherwise it is held across
            `run`. A free asyncio.Lock acquires without yielding on 3.12, so the
            .locked() check is race-safe against a converse/proxy turn starting
            underneath us (mirrors the sibling apply routes).

        Graceful-degrade: a missing lease bundle and/or get_lock/agent_id simply
        skips that guard — exactly as the lease-less / lock-less sibling routes
        and unit constructions do. Slow prep / confirmation / snapshot work must
        run BEFORE calling this; only `run` is guarded (the CONC-001 principle).

        ONE owner (integration review I1 / closure audit rank 1, 2026-10-09).
        Both guards used to be held by the REQUEST coroutine around an
        `await asyncio.to_thread(...)`: a request cancelled meanwhile (a
        shutdown, a deadline) released the lock and the lease at once while
        the worker thread went on writing, so a second caller could be
        admitted and have the first one's tail land on top of its completed
        change. Now the guarded part is one owned job on its own thread
        (scripts/owned_job.py — the shape /api/profiles/enter and the Lounge
        export already had): the lease is taken, held across `run` and let go
        ON THAT THREAD; the lock, acquired here with no await after the
        `.locked()` check, is HANDED to the job and released on the event
        loop when the job ends — never when the request does. A cancelled
        request's answer is logged by type, status and reference.

        hand_lease=True: `run` is called with ONE argument, the held lease
        handle (None when no lease bundle is injected), so it can hand the
        lease down to a child that would otherwise take it (--lease-fd +
        pass_fds, AGENTS.md §6). Only with hold_lease=True.

        allow_unresolved=True (Stream J): the one route that settles a being's
        unfinished Sleeptime setup takes the lease past the pause that very
        record causes; it refuses by itself on any other unresolved row. Passed
        to the lease only when True.
        """
        def _job():
            if lease is not None:
                if lease.lease_busy(name):
                    return _busy_409(name)
                if hold_lease:
                    past = {"allow_unresolved": True} if allow_unresolved else {}
                    try:
                        with lease.turn_lease(name, holder, blocking=False,
                                              **past) as held:
                            return _plain(run(held) if hand_lease else run())
                    except turn_lease.LeaseUnresolved:
                        # The flock was free: nobody is mid-turn. An unfinished
                        # record pauses the being, and says which.
                        return _pending_change_409(name)
                    except lease.LeaseBusy:
                        return _busy_409(name)
                    except turn_store.TurnStoreUnreadable:
                        # Raised at the lease's entry, before `run`: nothing
                        # ran. Not a bare 500 — the designed refusal.
                        logger.warning("guarded mutation: turn store unreadable")
                        return _pending_change_409(name, unreadable=True)
                # hold_lease=False: pre-check only; `run` (a subprocess) owns the
                # flock across the destructive work.
            return _plain(run(None) if hand_lease else run())

        def _plain(resp):
            # `run` is called on a thread with no event loop: an async callable
            # (the pre-I1 shape) would hand back a coroutine nobody awaits —
            # the mutation never run, the "response" not a response. Fail
            # loudly instead.
            if asyncio.iscoroutine(resp):
                resp.close()
                raise TypeError(
                    "_guarded_mutation: `run` must be a plain callable (it "
                    "runs on the owned job's thread), not an async one")
            return resp

        lock = get_lock(agent_id) if (get_lock and agent_id) else None
        if lock is not None:
            if lock.locked():
                return _busy_409(name)
            # Free: acquires without yielding, so the check above stays
            # race-safe; from here the lock is the job's.
            await lock.acquire()
        return await owned_job.run(holder, _job, lock=lock, logger=logger,
                                   being=name)

    def _steward_notes_path(name: str) -> Path:
        """On-disk path for a being's private Steward notes. Uses the factory's
        `beings_root` (overridable, so the route is unit-testable against a temp
        dir) — NOT the hardcoded BEINGS_ROOT. Steward-only: this path and its
        content never cross into a response, an error, or a log line. Callers
        must pass a name already validated by _safe_name()/_resolve()."""
        return beings_root / name / "Steward" / "Notes.md"

    def _threshold_prompts_path(name: str) -> Path:
        """On-disk path for a being's saved Lounge threshold prompts. Uses the
        factory's `beings_root` (overridable for tests) — NOT the hardcoded
        BEINGS_ROOT. Lives under Steward/ for Steward-management grouping and
        probe-teardown safety (the Steward/ dir is drained on probe teardown,
        keeping being_dir.rmdir() clean). The path itself never crosses into a
        response, an error, or a log line. Callers must pass a name already
        validated by _safe_name()/_resolve()."""
        return beings_root / name / "Steward" / "threshold_prompts.json"

    def _model_favorites_path(name: str) -> Path:
        """On-disk path for a being's pinned Lounge model favorites. Uses the
        factory's `beings_root` (overridable for tests) — NOT the hardcoded
        BEINGS_ROOT. Lives under Steward/ for the same teardown safety as the
        threshold prompts (the Steward/ dir is drained on probe teardown as a
        regular-file move, keeping being_dir.rmdir() clean — no probe_lifecycle
        change needed). The path itself never crosses into a response, an error,
        or a log line. Callers must pass a name already validated by
        _safe_name()/_resolve()."""
        return beings_root / name / "Steward" / "model_favorites.json"

    def _last_snapshot(name: str) -> dict | None:
        """Newest .af across the two locations .af files are ACTUALLY written:
        the export script's probes_root/<name>/ (export_af_snapshot.py writes
        beings there too — not under beings_root) and the dated Letta backup
        stream backups_root/. probes_root/<name>/ is this entity's PRIVATE dir
        (every .af there is its own, so a bare *.af glob is safe); the SHARED
        backups stream needs the exact-boundary filter (_af_name_matches) so a
        name like 'ann' can't pick up another being's 'anna_*.af' (PRES-003).
        Filename + mtime/age only — never a full path, and never a claim about
        Restic/offsite health (not readable here). Canonical reader shared by
        /beings and /doctor.

        `name` is the resolved manifest safe-name — callers must pass it only
        after _safe_name()/_resolve() (or a filesystem-derived manifest stem),
        so the glob roots can't be steered by a raw request parameter."""
        afs: list[Path] = []
        export_dir = probes_root / name
        if export_dir.is_dir():
            afs.extend(export_dir.glob("*.af"))
        if backups_root.is_dir():
            homes = _af_home_names(beings_root, probes_root)   # longest name wins (D2)
            afs.extend(p for p in backups_root.glob("*.af")
                       if _af_name_matches(name, p.name, homes))
        if not afs:
            return None
        # Race-safe (BUG-23): a .af that vanishes or is quarantine-renamed
        # (.af -> .af.incomplete, the PRES-002 path in this same backups stream)
        # between glob and stat must be SKIPPED, not raise and 500 the whole
        # /beings and /doctor listing. Stat each once; newest survivor wins (the
        # _newest_artifact idiom).
        stamped: list[tuple[float, Path]] = []
        for p in afs:
            try:
                stamped.append((p.stat().st_mtime, p))
            except OSError:
                continue
        if not stamped:
            return None
        mtime, newest = max(stamped, key=lambda t: t[0])
        modified = datetime.fromtimestamp(mtime, tz=timezone.utc)
        age_hours = round(
            (datetime.now(tz=timezone.utc) - modified).total_seconds() / 3600, 1
        )
        return {
            "file": newest.name,
            "modified": modified.isoformat(),
            "age_hours": age_hours,
        }

    def _letta_reachable() -> bool:
        try:
            client.agents.list()
            return True
        except Exception as e:
            logger.warning("letta not reachable (%s)", type(e).__name__)
            return False

    def _window_record_matches(name: str, manifest, handle, target) -> bool:
        """True when a CONTEXT request whose target already equals the LIVE
        window has nothing left to do (fix round 1, Codex finding 4): the
        being's remembered window for `handle` (exact entry, else the "*"
        fallback, else a legacy every-model int —
        model_swap.manifest_window_override) already equals `target`, or the
        being has no beings_root manifest to record into. False means the
        live window is right but the record is missing or stale (a failed
        record, or a restart between the live write and the record): the
        apply then repairs the record without a Letta write. Callers pass,
        as `target`, the value the apply RECORDS for the request —
        _reapplied_window (fix round 3, Grok LOW 2) — so a request recorded
        rounded is a true no-op the next time, never an endless repair.
        Never raises."""
        try:
            if not (beings_root / f"{name}.yaml").is_file():
                return True
            return model_swap.manifest_window_override(manifest, handle) == target
        except Exception:
            return True

    def _model_registry_windows(handle: str | None) -> tuple:
        """(max_context_window, context_window, max_tokens) for a model handle
        from the LIVE registry (client.models.list(); handles are unique, so
        the first match wins). The row's max_tokens is the reply allowance a
        full swap onto the handle leaves (fix round 4, Codex finding 3 —
        _swap_back_allowance). Returns (None, None, None) when the handle is
        falsy, not found, or the registry is unreadable — every such case is
        the fail-closed 'unknown max' the apply refuses on. Fetched fresh per
        plan/apply (never cached): the registry can change and the ceiling
        must reflect the model the agent is actually on. Never raises."""
        if not handle:
            return None, None, None
        try:
            for m in client.models.list():
                h = getattr(m, "handle", None) or getattr(m, "model", None)
                if h == handle:
                    return (getattr(m, "max_context_window", None),
                            getattr(m, "context_window", None),
                            getattr(m, "max_tokens", None))
        except Exception as e:
            logger.warning("models.list failed (%s)", type(e).__name__)
            return None, None, None
        return None, None, None

    # -- endpoints ---------------------------------------------------------

    @router.get("/beings")
    async def list_beings() -> list[dict]:
        """Manifest + live summary for every being under beings_root.

        capabilities is returned KEYS-ONLY (the flag names present in the
        manifest, not their boolean values — values live behind /config and
        /diff). agent_id / telegram_chat_id are never returned. If Letta is
        unreachable each entry carries live_state="unreachable" with null
        live fields rather than 503."""
        def _work() -> list[dict]:
            if not beings_root.is_dir():
                return []
            up = _letta_reachable()
            out: list[dict] = []
            for path in sorted(beings_root.glob("*.yaml")):
                name = path.stem
                try:
                    cfg = being_config.load(name)
                except (FileNotFoundError, ValueError):
                    continue
                if not cfg.get("agent_id"):
                    continue
                # Probes carry a status:probe scaffold in beings_root; the
                # management listing shows beings only, matching how
                # server.py /api/beings excludes probes from the dropdown.
                if cfg.get("status") == "probe":
                    continue
                # Canonical reader returns {file, modified, age_hours}; the
                # bulk listing keeps its existing {file, modified} shape
                # (age_hours is the Doctor-only enrichment). Basename + iso
                # mtime only — no path, no agent_id.
                snap = _last_snapshot(name)
                entry: dict = {
                    "name": name,
                    "status": cfg.get("status"),
                    "capabilities": sorted((cfg.get("capabilities") or {}).keys()),
                    "manifest_version": cfg.get("schema_version"),
                    "last_snapshot": (
                        None if snap is None
                        else {"file": snap["file"], "modified": snap["modified"]}
                    ),
                    "model": None,
                    "live_state": "unreachable",
                }
                # No tool_count/block_count here: this bulk listing would need
                # two extra Letta round-trips per being to count accurately
                # (the retrieved AgentState's inline counts read 0 on 0.16.7).
                # The detail view calls /agents/{name}/tools and /blocks.
                if up:
                    state, live = _retrieve(cfg["agent_id"])
                    entry["live_state"] = live
                    if state is not None:
                        entry["model"] = _model_of(state)
                # Read-only governance derivation (pure; no new I/O). Probes are
                # excluded above, so is_probe=False here. live_state passthrough
                # re-uses the value already computed for this entry.
                entry.update(_derive_governance(
                    manifest_status=cfg.get("status"),
                    is_probe=False,
                    live_state=entry["live_state"],
                ))
                out.append(entry)
            return out

        return await asyncio.to_thread(_work)

    @router.get("/probes")
    async def list_probes() -> list[dict]:
        """Manifest data for every probe under probes_root.
        Manifest-only (no Letta calls). agent_id is never returned."""
        def _work() -> list[dict]:
            if not probes_root.is_dir():
                return []
            out: list[dict] = []
            for path in sorted(probes_root.glob("*.yaml")):
                try:
                    d = yaml.safe_load(path.read_text(encoding="utf-8"))
                except (yaml.YAMLError, OSError):
                    continue
                if not isinstance(d, dict):
                    continue
                row = {
                    "name": d.get("name") or path.stem,
                    "category": d.get("category"),
                    "status": d.get("status"),
                    "purpose": d.get("purpose"),
                    "created_at": d.get("created_at"),
                    "expires_at": d.get("expires_at"),
                    "turn_count": d.get("turn_count"),
                    "max_turns": d.get("max_turns"),
                }
                # Read-only governance derivation (pure). No Letta call on this
                # path, so no live_state is passed — /probes stays manifest-only.
                row.update(_derive_governance(
                    manifest_status=d.get("status"),
                    is_probe=True,
                ))
                out.append(row)
            out.sort(key=lambda r: (r.get("created_at") or "", r["name"]))
            return out

        return await asyncio.to_thread(_work)

    @router.get("/agents/{name}/config")
    async def agent_config(name: str) -> dict:
        """Live Letta config for a named being/probe. agent_id -> "<redacted>";
        compaction model_settings dropped; no tokens/secrets."""
        _safe_name(name)

        def _work() -> dict:
            agent_id, kind, manifest = _resolve(name)
            # _resolve labels a probe kind="being" (a probe carries a
            # status:probe scaffold in beings_root that wins resolution).
            # Correct it here without touching _resolve, which other callers
            # rely on.
            if manifest.get("status") == "probe":
                kind = "probe"
            state, live = _retrieve(agent_id)
            base = {
                "name": name,
                "kind": kind,
                "agent_id": "<redacted>",
                "live_state": live,
            }
            # Read-only governance derivation (pure; reuses values already in
            # scope — no new Letta or FS call). For a probe this path resolves
            # the beings_root scaffold (status:probe, the kind-marker), so
            # lifecycle_state normalizes to None here by design — /probes is the
            # authoritative probe-lifecycle surface; do not add a probe-manifest
            # read to "fix" it.
            base.update(_derive_governance(
                manifest_status=manifest.get("status"),
                is_probe=(kind == "probe"),
                live_state=live,
            ))
            # Always-present legibility notes (runtime facts, not per-agent data)
            # so the Context & Runtime panel can show them even in the empty /
            # unreachable state. Read-only context; no controls implied.
            base["context_notes"] = [
                "Compaction summaries are stored as an untyped user_message — "
                "at rest they cannot be told apart from a real user turn by type.",
                "include_compaction_messages surfaces typed summary/event "
                "messages only in the live stream, not in persisted history.",
                "reset-messages is an emergency/nuclear action, not normal "
                "maintenance.",
            ]
            if state is None:
                return base
            llm = getattr(state, "llm_config", None)
            emb = getattr(state, "embedding_config", None)
            mids = getattr(state, "message_ids", None)
            # tool/block counts come from live .list() calls, not the retrieved
            # AgentState: its inline .tools/.memory.blocks are unpopulated on
            # Letta 0.16.7 (always 0). Mirror the /tools and /blocks endpoints —
            # deduped agents.tools.list (the 0.16.7 duplicate-rows bug) and
            # agents.blocks.list. A failed call yields a null count, never 500.
            try:
                tool_count = len(_dedupe_tools(agent_id))
            except Exception as e:
                logger.warning("config tool count failed (%s)", type(e).__name__)
                tool_count = None
            try:
                block_count = len(list(client.agents.blocks.list(agent_id=agent_id)))
            except Exception as e:
                logger.warning("config block count failed (%s)", type(e).__name__)
                block_count = None
            system_text = getattr(state, "system", None)
            base.update({
                "model": _model_of(state),
                # System prompt is not a secret (it is the agent's instructions);
                # surface text + length for the read-only inspector.
                "system": None if system_text is None else {
                    "text": system_text if isinstance(system_text, str) else None,
                    "length": len(system_text) if isinstance(system_text, str) else None,
                },
                "llm_config": None if llm is None else {
                    "temperature": getattr(llm, "temperature", None),
                    "context_window": getattr(llm, "context_window", None),
                    "max_tokens": getattr(llm, "max_tokens", None),
                    "enable_reasoner": getattr(llm, "enable_reasoner", None),
                    "reasoning_effort": getattr(llm, "reasoning_effort", None),
                    "max_reasoning_tokens": getattr(llm, "max_reasoning_tokens", None),
                    "parallel_tool_calls": getattr(llm, "parallel_tool_calls", None),
                },
                "embedding_config": None if emb is None else {
                    "embedding_model": getattr(emb, "embedding_model", None),
                    "embedding_dim": getattr(emb, "embedding_dim", None),
                    "embedding_chunk_size": getattr(emb, "embedding_chunk_size", None),
                    "handle": getattr(emb, "handle", None),
                },
                "compaction_settings": _dump_compaction(
                    getattr(state, "compaction_settings", None)
                ),
                "tool_count": tool_count,
                "block_count": block_count,
                # In-context message-buffer length (not full history count).
                "message_count": len(mids) if mids is not None else None,
            })
            # Stored history count (bounded, main thread) + a content-free
            # compaction signal: a stored message that is NOT in the in-context
            # list means eviction has occurred. Decided by identity, never by
            # comparing the two counts — a reply with reasoning lists as two
            # items under one id. true / false, or null when it cannot be
            # known (the read failed, or it is capped with nothing outside the
            # context on the page). Never returns summary text — only
            # counts/booleans. The same list call also yields the recency
            # horizon (OBS-001): the oldest in-context row's timestamp,
            # approximate when the page is capped (the true oldest might not be
            # in it) and around compaction summaries (persisted as
            # user_message, type-invisible).
            pcount, pcapped, beyond, oldest_iso = _stored_history(
                agent_id, mids)
            base["persisted_message_count"] = pcount
            base["persisted_count_capped"] = pcapped
            base["compaction_likely_occurred"] = beyond
            base["oldest_in_context_at"] = oldest_iso
            base["oldest_in_context_approx"] = bool(pcapped)
            return base

        return await asyncio.to_thread(_work)

    @router.get("/agents/{name}/steward-notes")
    async def get_steward_notes(name: str) -> dict:
        """Read the Steward's private notes for a being/probe.

        Steward-only. The notes are NOT a memory block: their content is NEVER
        sent to Letta, into conversation context, history, or export, and is
        NEVER logged. _resolve() validates that `name` is a known being/probe
        (404 if unknown) but its agent_id is intentionally discarded — this is a
        filesystem-only read; no Letta call is made. Missing file -> empty
        content with exists=false (not a 404). The response carries the name,
        the content, and counts/booleans only; no agent_id and no path ever
        appear in the body, an error, or a log line."""
        _safe_name(name)
        _resolve(name)   # known-being/probe check (400/404); agent_id discarded

        def _work() -> dict:
            path = _steward_notes_path(name)
            if not path.exists():
                return {"name": name, "content": "", "exists": False, "length": 0}
            try:
                content = path.read_text(encoding="utf-8")
            except OSError:
                # Never echo the path or the OS error detail.
                raise HTTPException(status_code=500,
                                    detail="could not read steward notes")
            return {"name": name, "content": content,
                    "exists": True, "length": len(content)}

        return await asyncio.to_thread(_work)

    @router.post("/agents/{name}/steward-notes")
    async def save_steward_notes(name: str, req: StewardNotesRequest):
        """Save the Steward's private notes for a being/probe (atomic write).

        Steward-only. The content NEVER reaches Letta, conversation context,
        history, or export, and is NEVER logged. _resolve() validates `name`
        (400/404); its agent_id is discarded — filesystem-only write, no Letta
        call, no per-turn lock (notes are not a turn) and no snapshot gate
        (notes are not agent state). Over the size cap -> 422 refused with NO
        content echoed. The write is atomic: a temp file in the Steward dir is
        written then os.replace()d over Notes.md, so a crash mid-write never
        leaves a truncated file. The response carries the name + counts/booleans
        only; no content, agent_id, or path appears in the body, an error, or a
        log line."""
        _safe_name(name)
        _resolve(name)   # known-being/probe check (400/404); agent_id discarded

        content = req.content
        if len(content) > _STEWARD_NOTES_MAX_CHARS:
            return JSONResponse(
                status_code=422,
                content={"status": "refused", "name": name, "saved": False,
                         "detail": (f"notes exceed the maximum of "
                                    f"{_STEWARD_NOTES_MAX_CHARS} characters")})

        def _work() -> dict:
            path = _steward_notes_path(name)
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                # Atomic replace: write a temp file in the same directory, then
                # os.replace() (same-filesystem rename) over the target.
                fd, tmp = tempfile.mkstemp(dir=str(path.parent),
                                           prefix=".Notes-", suffix=".tmp")
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        fh.write(content)
                    os.replace(tmp, str(path))
                except BaseException:
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
                    raise
            except OSError:
                # Never echo the path or the OS error detail.
                raise HTTPException(status_code=500,
                                    detail="could not save steward notes")
            return {"status": "ok", "name": name, "saved": True,
                    "length": len(content), "exists": True}

        return await asyncio.to_thread(_work)

    @router.get("/agents/{name}/threshold-prompts")
    async def get_threshold_prompts(name: str) -> dict:
        """Read a being's saved Lounge Doorbell/Aftercare prompt bodies.

        BEING-FACING content: at click time the Lounge delivers the selected
        being's prompt as an /api/converse message. Only the STORE FILE is
        private/unlogged — it lives under Steward/ for management grouping and
        teardown safety, NOT because the content is Steward-private. _resolve()
        validates `name` is a known being/probe (400/404) but its agent_id is
        intentionally discarded — this is a filesystem-only read, no Letta call.

        Fail-safe: a missing OR corrupt/unparseable file -> empty fields with
        exists=false (never 500); the Lounge then keeps that being's Doorbell
        and Wrap Up buttons off — there is no in-code default prompt (O2-08).
        The response carries the name, the two prompt fields, and a
        boolean only; no agent_id and no path ever appear in the body, an error,
        or a log line."""
        _safe_name(name)
        _resolve(name)   # known-being/probe check (400/404); agent_id discarded

        def _work() -> dict:
            blank = {"name": name, "doorbell": "", "aftercare": "",
                     "exists": False}
            path = _threshold_prompts_path(name)
            if not path.exists():
                return blank
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                # Fail-safe: corrupt/unreadable -> defaults, never 500. Never
                # echo the path or the OS/parse error detail.
                return blank
            if not isinstance(data, dict):
                return blank
            db = data.get("doorbell")
            ac = data.get("aftercare")
            return {
                "name": name,
                "doorbell": db if isinstance(db, str) else "",
                "aftercare": ac if isinstance(ac, str) else "",
                "exists": True,
            }

        return await asyncio.to_thread(_work)

    @router.post("/agents/{name}/threshold-prompts")
    async def save_threshold_prompts(name: str, req: ThresholdPromptsRequest):
        """Save a being's Lounge Doorbell/Aftercare prompt bodies (atomic write).

        BEING-FACING content delivered as an /api/converse message at click time;
        only the STORE FILE is private/unlogged. _resolve() validates `name`
        (400/404); its agent_id is discarded — filesystem-only write, no Letta
        call, no per-turn lock, no snapshot gate. Either field over the cap ->
        422 refused with NO content echoed. The Steward/ dir is created if absent
        (parents=True) and the write is atomic: a temp file in the Steward dir is
        written then os.replace()d over threshold_prompts.json, so a crash
        mid-write never leaves a truncated file. The response carries the name +
        counts/booleans only; no content, agent_id, or path appears in the body,
        an error, or a log line."""
        _safe_name(name)
        _resolve(name)   # known-being/probe check (400/404); agent_id discarded

        doorbell = req.doorbell
        aftercare = req.aftercare
        if (len(doorbell) > _THRESHOLD_PROMPTS_MAX_CHARS
                or len(aftercare) > _THRESHOLD_PROMPTS_MAX_CHARS):
            return JSONResponse(
                status_code=422,
                content={"status": "refused", "name": name, "saved": False,
                         "detail": (f"each prompt must be <= "
                                    f"{_THRESHOLD_PROMPTS_MAX_CHARS} characters")})

        def _work() -> dict:
            path = _threshold_prompts_path(name)
            payload = {"doorbell": doorbell, "aftercare": aftercare}
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                # Atomic replace: write a temp file in the same directory, then
                # os.replace() (same-filesystem rename) over the target.
                fd, tmp = tempfile.mkstemp(dir=str(path.parent),
                                           prefix=".threshold-", suffix=".tmp")
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        json.dump(payload, fh, indent=2, sort_keys=True)
                    os.replace(tmp, str(path))
                except BaseException:
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
                    raise
            except OSError:
                # Never echo the path or the OS error detail.
                raise HTTPException(status_code=500,
                                    detail="could not save threshold prompts")
            return {"status": "ok", "name": name, "saved": True,
                    "doorbell_length": len(doorbell),
                    "aftercare_length": len(aftercare), "exists": True}

        return await asyncio.to_thread(_work)

    @router.get("/agents/{name}/model-favorites")
    async def get_model_favorites(name: str) -> dict:
        """Read a being's pinned Lounge model favorites (handle list).

        Filesystem-only read — _resolve() validates `name` is a known
        being/probe (400/404) but its agent_id is intentionally discarded, no
        Letta call. The favorites are NOT cross-checked against
        model_options.json; stale handles are returned as-is and filtered at
        render time in the Lounge.

        Fail-safe: a missing OR corrupt/unparseable file, a non-dict payload,
        or a non-list `favorites` value -> empty list with exists=false (never
        500). On a readable list, items are drop-non-string + dedup'd (same
        sanitize as the write path), so a hand-edited file normalizes cleanly.
        The response carries the name, the favorites list, and a boolean only;
        no agent_id and no path ever appear in the body, an error, or a log."""
        _safe_name(name)
        _resolve(name)   # known-being/probe check (400/404); agent_id discarded

        def _work() -> dict:
            blank = {"name": name, "favorites": [], "exists": False}
            path = _model_favorites_path(name)
            if not path.exists():
                return blank
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                # Fail-safe: corrupt/unreadable -> empty, never 500. Never echo
                # the path or the OS/parse error detail.
                return blank
            if not isinstance(data, dict):
                return blank
            favs = data.get("favorites")
            if not isinstance(favs, list):
                return blank
            return {
                "name": name,
                "favorites": _sanitize_favorites(favs),
                "exists": True,
            }

        return await asyncio.to_thread(_work)

    @router.post("/agents/{name}/model-favorites")
    async def save_model_favorites(name: str, req: ModelFavoritesRequest):
        """Save a being's pinned Lounge model favorites (atomic write).

        Filesystem-only write — _resolve() validates `name` (400/404); its
        agent_id is discarded, no Letta call, no per-turn lock, no snapshot
        gate. The body's `favorites` is sanitized (drop non-strings, dedup
        order-preserving) BEFORE the caps are checked: too many favorites, or
        any single handle over the per-handle length cap, -> 422 refused with
        NO handle echoed (two distinct generic messages) and the file left
        untouched. The Steward/ dir is created if absent (parents=True) and the
        write is atomic (temp file + os.replace). The response carries the name
        and the saved count only — no handle, agent_id, or path appears in the
        body, an error, or a log line."""
        _safe_name(name)
        _resolve(name)   # known-being/probe check (400/404); agent_id discarded

        favorites = _sanitize_favorites(req.favorites)
        if len(favorites) > _MODEL_FAVORITES_MAX_COUNT:
            return JSONResponse(
                status_code=422,
                content={"status": "refused", "name": name, "saved": False,
                         "detail": (f"at most {_MODEL_FAVORITES_MAX_COUNT} "
                                    f"favorites may be saved")})
        if any(len(f) > _MODEL_FAVORITES_HANDLE_MAX_CHARS for f in favorites):
            return JSONResponse(
                status_code=422,
                content={"status": "refused", "name": name, "saved": False,
                         "detail": (f"each favorite must be <= "
                                    f"{_MODEL_FAVORITES_HANDLE_MAX_CHARS} "
                                    f"characters")})

        def _work() -> dict:
            path = _model_favorites_path(name)
            payload = {"favorites": favorites}
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                # Atomic replace: write a temp file in the same directory, then
                # os.replace() (same-filesystem rename) over the target.
                fd, tmp = tempfile.mkstemp(dir=str(path.parent),
                                           prefix=".model-favorites-",
                                           suffix=".tmp")
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        json.dump(payload, fh, indent=2, sort_keys=True)
                    os.replace(tmp, str(path))
                except BaseException:
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
                    raise
            except OSError:
                # Never echo the path or the OS error detail.
                raise HTTPException(status_code=500,
                                    detail="could not save model favorites")
            return {"status": "ok", "name": name, "saved": True,
                    "count": len(favorites), "exists": True}

        return await asyncio.to_thread(_work)

    @router.get("/agents/{name}/tools")
    async def agent_tools(name: str) -> dict:
        """Deduplicated attached-tool list. No source code."""
        _safe_name(name)

        def _work() -> dict:
            agent_id, _kind, _manifest = _resolve(name)
            try:
                tools = _dedupe_tools(agent_id)
            except NotFoundError:
                return {"name": name, "live_state": "deleted", "tools": []}
            except (APIConnectionError, APITimeoutError):
                return {"name": name, "live_state": "unreachable", "tools": []}
            except Exception as e:
                logger.warning("agents.tools.list failed (%s)", type(e).__name__)
                return {"name": name, "live_state": "unreachable", "tools": []}
            return {
                "name": name,
                "live_state": "ok",
                "tools": [_tool_summary(t) for t in tools],
            }

        return await asyncio.to_thread(_work)

    @router.get("/agents/{name}/blocks/create/plan")
    async def block_create_plan(name: str) -> dict:
        """Read-only preview for adding a NEW memory block. Returns eligibility,
        the labels ALREADY attached (metadata only — never values), the
        validation bounds, the required typed confirm phrase, and the
        snapshot-on-apply flag. Never returns a value, block_id, or agent_id.
        Wrapped like GET /blocks (never 503/500): agent gone -> deleted;
        conn/timeout/other -> unreachable.

        NOTE: declared BEFORE GET/POST /blocks/{label}/... so the literal
        'create' sub-path is matched before the dynamic {label} routes."""
        _safe_name(name)

        def _work() -> dict:
            agent_id, kind, manifest = _resolve(name)
            if manifest.get("status") == "probe":
                kind = "probe"

            gov = _derive_governance(manifest_status=manifest.get("status"),
                                     is_probe=(kind == "probe"))
            purpose_profile = gov["purpose_profile"]
            lifecycle_state = gov["lifecycle_state"]
            if kind == "probe":
                pm = _probe_manifest(name) or {}
                lifecycle_state = _derive_governance(
                    manifest_status=pm.get("status"), is_probe=True,
                )["lifecycle_state"]

            existing_labels: list = []
            live_state = "ok"
            try:
                blocks = list(client.agents.blocks.list(agent_id=agent_id))
                existing_labels = sorted(
                    lb for lb in (getattr(b, "label", None) for b in blocks) if lb)
            except NotFoundError:
                live_state = "deleted"
            except (APIConnectionError, APITimeoutError):
                live_state = "unreachable"
            except Exception as e:
                logger.warning("block create plan list failed (%s)", type(e).__name__)
                live_state = "unreachable"

            blocking: list = []
            if live_state != "ok":
                blocking.append(f"live_state is {live_state!r} (must be 'ok')")
            if purpose_profile not in ("prepared_home", "probe"):
                blocking.append(f"purpose_profile {purpose_profile!r} is not eligible")
            if lifecycle_state != "active":
                blocking.append(f"lifecycle_state {lifecycle_state!r} is not 'active'")
            eligible = not blocking

            return {
                "name": name,
                "kind": kind,
                "live_state": live_state,
                "purpose_profile": purpose_profile,
                "lifecycle_state": lifecycle_state,
                "existing_labels": existing_labels,
                "eligible_for_live_apply": eligible,
                "blocking_reasons": blocking,
                "validation": {
                    "label_regex": _NAME_OK.pattern,
                    "label_max": _BLOCK_LABEL_MAX,
                    "description_max": _BLOCK_DESC_MAX,
                    "limit_min": _BLOCK_LIMIT_MIN,
                    "limit_max": _BLOCK_LIMIT_MAX,
                    "reserved_labels": list(_BLOCK_RESERVED_LABELS),
                },
                "confirm_phrase": f"ADD BLOCK {name}",
                "snapshot_on_apply": False,
                "snapshot_recommended": True,
            }

        return await asyncio.to_thread(_work)

    @router.post("/agents/{name}/blocks/create/apply")
    async def block_create_apply(name: str,
                                 req: BlockCreateRequest) -> JSONResponse:
        """Gated CREATE + ATTACH of a NEW memory block (or dry-run preview).
        Fail-closed — nothing mutates until EVERY gate passes. Hearth owns the
        char-limit and read_only semantics because Letta 0.16.7 enforces neither
        (probe-confirmed). Touches BLOCKS ONLY — never embedding, system, tools,
        messages, compaction, model, runtime, or large-input policy. NO manifest
        write (the block lives in Letta, like block_apply).

          dry_run=true: validation + eligibility preview only (no confirm /
            snapshot / lock / mutation). Echoes proposed character_count /
            would_exceed_limit / read_only / eligible — never the value text.
          live (dry_run=false), enforced IN ORDER:
            a. typed confirm (confirm_phrase == "ADD BLOCK <name>") -> 400,
            b. label validation (_NAME_OK, no ./\\%, length, reserved) -> 400,
            c. live_state ok -> else 422; duplicate-label pre-check -> 409,
            d. limit bounds / value<=limit / description cap -> 400,
            e. mid-turn guard -> sanitized 409 (CONC-D: the in-process lock +
               cross-process turn lease wrap the live mutation, via
               _guarded_mutation),
            f. lifecycle gate (active) -> 422,
            g. self-satisfying snapshot gate -> 422 on failure,
            h. create + attach; attach failure (incl. ConflictError) ROLLS BACK
               the created block (delete) -> 409/500, never an orphan,
            h2. recompile, so the being sees the new block from its next turn
               (best-effort; `in_view` in the response, a warning if false),
            i. read-back verify; 200 ok — metadata only, no value/IDs.

          200 applied / dry-run; 400 bad confirm/label/value/limit/desc;
          404 unknown name; 409 duplicate label / agent busy / attach conflict;
          422 refused (Letta not ok, lifecycle, snapshot); 500 sanitized
          mid-apply failure. The value never appears in a log or error body."""
        _safe_name(name)
        label = req.label

        script = Path(__file__).resolve().parent / "snapshot_create.py"
        repo_root = Path(__file__).resolve().parent.parent

        def _sanitize(text: str) -> str:
            safe: list = []
            for raw in (text or "").splitlines():
                ln = raw.strip()
                if not ln or "/" in ln or "\\" in ln or "agent_id" in ln.lower():
                    continue
                for pfx in ("error:", "validation:"):
                    if ln.lower().startswith(pfx):
                        ln = ln[len(pfx):].strip()
                if ln:
                    safe.append(ln)
            return " ".join(safe).strip() or "snapshot creation failed"

        def _label_ok(lb: str) -> bool:
            return (bool(lb) and not any(c in lb for c in "./\\%")
                    and _NAME_OK.fullmatch(lb) is not None
                    and len(lb) <= _BLOCK_LABEL_MAX
                    and lb not in _BLOCK_RESERVED_LABELS)

        def _prep():
            agent_id, kind, manifest = _resolve(name)   # 400 / 404
            if manifest.get("status") == "probe":
                kind = "probe"

            def _refuse(reason: str, status_code: int = 422) -> JSONResponse:
                return JSONResponse(
                    status_code=status_code,
                    content={"status": "refused", "name": name, "label": label,
                             "applied": False, "detail": reason})

            # Live-read the agent's current blocks (live_state probe + the
            # duplicate-label source). Same wrapping as GET /blocks.
            existing_labels: set = set()
            block_count_before = None
            live_state = "ok"
            try:
                blocks = list(client.agents.blocks.list(agent_id=agent_id))
                existing_labels = {getattr(b, "label", None) for b in blocks}
                block_count_before = len(blocks)
            except NotFoundError:
                live_state = "deleted"
            except (APIConnectionError, APITimeoutError):
                live_state = "unreachable"
            except Exception as e:
                logger.warning("block create list failed (%s)", type(e).__name__)
                live_state = "unreachable"

            gov = _derive_governance(manifest_status=manifest.get("status"),
                                     is_probe=(kind == "probe"))
            purpose_profile = gov["purpose_profile"]
            lifecycle_state = gov["lifecycle_state"]
            if kind == "probe":
                pm = _probe_manifest(name) or {}
                lifecycle_state = _derive_governance(
                    manifest_status=pm.get("status"), is_probe=True,
                )["lifecycle_state"]
            blocking: list = []
            if live_state != "ok":
                blocking.append(f"live_state is {live_state!r} (must be 'ok')")
            if purpose_profile not in ("prepared_home", "probe"):
                blocking.append(f"purpose_profile {purpose_profile!r} is not eligible")
            if lifecycle_state != "active":
                blocking.append(f"lifecycle_state {lifecycle_state!r} is not 'active'")
            eligible = not blocking

            new_cc = len(req.value)
            would_exceed = new_cc > req.limit

            # DRY-RUN: preview only — never the value text, no confirm needed.
            if req.dry_run:
                return JSONResponse(
                    status_code=200,
                    content={
                        "status": "dry-run", "name": name, "label": label,
                        "applied": False,
                        "label_valid": _label_ok(label),
                        "duplicate_label": label in existing_labels,
                        "new_character_count": new_cc,
                        "limit": req.limit,
                        "would_exceed_limit": would_exceed,
                        "limit_in_bounds": _BLOCK_LIMIT_MIN <= req.limit <= _BLOCK_LIMIT_MAX,
                        "description_in_bounds": len(req.description) <= _BLOCK_DESC_MAX,
                        "read_only": bool(req.read_only),
                        "eligible_for_live_apply": eligible,
                        "blocking_reasons": blocking,
                    })

            # LIVE branch — enforce in order.
            # a. typed confirm (distinct from the edit phrase "BLOCK <name>").
            if req.confirm_name != name or req.confirm_phrase != f"ADD BLOCK {name}":
                raise HTTPException(
                    status_code=400,
                    detail=(f"confirmation failed: send confirm_name={name!r} and "
                            f'confirm_phrase="ADD BLOCK {name}"'))
            # b. label validation (charset/length/reserved).
            if (not label) or any(c in label for c in "./\\%") \
                    or not _NAME_OK.fullmatch(label) or len(label) > _BLOCK_LABEL_MAX:
                raise HTTPException(status_code=400, detail="invalid label")
            if label in _BLOCK_RESERVED_LABELS:
                raise HTTPException(status_code=400,
                                    detail=f"label {label!r} is reserved")
            # c. live_state, then duplicate-label pre-check (non-mutating).
            if live_state != "ok":
                return _refuse(f"live_state is {live_state!r} — cannot create")
            if label in existing_labels:
                raise HTTPException(
                    status_code=409,
                    detail=f"label {label!r} is already attached to this agent")
            # d. limit bounds / value<=limit / description cap.
            if not (_BLOCK_LIMIT_MIN <= req.limit <= _BLOCK_LIMIT_MAX):
                raise HTTPException(
                    status_code=400,
                    detail=f"limit must be in [{_BLOCK_LIMIT_MIN}, {_BLOCK_LIMIT_MAX}]")
            if would_exceed:
                raise HTTPException(
                    status_code=400,
                    detail=f"value exceeds the block limit ({new_cc} > {req.limit})")
            if len(req.description) > _BLOCK_DESC_MAX:
                raise HTTPException(
                    status_code=400,
                    detail=f"description exceeds {_BLOCK_DESC_MAX} chars")
            # e. mid-turn safety (CONC-D): the in-process lock + cross-process
            #    turn lease now wrap ONLY the live mutation, via _guarded_mutation
            #    below (the model_apply / runtime_apply shape). The old standalone
            #    .locked() pre-check was removed to avoid a redundant double check.
            # f. lifecycle gate.
            if not eligible:
                return _refuse("; ".join(blocking))
            # g. snapshot gate (self-satisfying). purpose mirrors the kind.
            purpose = "probe" if kind == "probe" else "prepared_home"
            snap_parent = (probes_root / name / "snapshots" if kind == "probe"
                           else SNAPSHOTS_ENTITIES_ROOT / name)
            snapshot_id, _snap_err = _snapshot_gate(
                name, kind, req.snapshot_id, probes_root)
            if _snap_err is not None:
                return _refuse(_snap_err)

            return {"agent_id": agent_id, "snapshot_id": snapshot_id,
                    "block_count_before": block_count_before}

        def _mutate(prepared: dict) -> JSONResponse:
            # CONC-D: runs under the in-process lock + cross-process lease held by
            # _guarded_mutation. Only the live create + attach (with rollback) +
            # read-back is here; all gates (dry-run, confirm, label, duplicate,
            # bounds, lifecycle, snapshot) ran lock-free in _prep.
            agent_id = prepared["agent_id"]
            snapshot_id = prepared["snapshot_id"]
            block_count_before = prepared["block_count_before"]
            # h0. Item 2a: Letta also attaches a block added to the being onto
            #     its sleeptime worker. With a worker, check (under this lease)
            #     that no worker run is in flight, and re-fence after the add.
            try:
                sleep_spec = sleeptime_manager.block_add_guard(client, name, agent_id)
            except sleeptime_manager.SleeptimeBusy as e:
                return JSONResponse(
                    status_code=409,
                    content={"status": "refused", "name": name, "label": label,
                             "applied": False,
                             "detail": ("Letta did not show whether Sleeptime's "
                                        "worker is running" if e.unknown else
                                        "Sleeptime's worker is running right now")
                                       + ", so nothing was changed. Try again "
                                         "in a minute."})
            except Exception as e:
                logger.warning("block create: sleeptime check failed (%s)",
                               type(e).__name__)
                return JSONResponse(
                    status_code=422,
                    content={"status": "refused", "name": name, "label": label,
                             "applied": False,
                             "detail": "Could not check this being's Sleeptime "
                                       "worker, so nothing was changed. Try "
                                       "again."})
            # h. create + attach, with rollback-on-attach-failure. The create
            #    alone does not touch the worker: when no attach is sent, the
            #    guard's pause is cleared (released_answer). Once an attach
            #    is sent, answered or not, the worker is re-fenced (refence).
            #    With a worker the attach goes through attach_block_held:
            #    the pause names the attach BEFORE it is sent, it is sent
            #    once, and while its outcome is unknown refence() leaves the
            #    being paused instead of trusting the fence as it looks.
            def refence() -> str | None:
                if sleep_spec is None:
                    return None
                return sleeptime_manager.refence_after_block_add(
                    client, name, agent_id, sleep_spec)

            try:
                blk = one_shot_client(client).blocks.create(
                    label=label, value=req.value,
                    description=req.description, limit=req.limit,
                    read_only=bool(req.read_only))
            except Exception as e:
                logger.warning("block create failed (%s)", type(e).__name__)
                sleep_note = sleeptime_manager.released_answer(sleep_spec)
                if write_outcome_unknown(e):
                    # The answer was lost (or Letta erred): the block may exist.
                    # Never say it did not happen, never invite a repeat.
                    return JSONResponse(
                        status_code=500,
                        content={"status": "error", "name": name, "label": label,
                                 "applied": None, "outcome": "unknown",
                                 "detail": "We could not tell whether the block "
                                           "was created. Read this being's block "
                                           "list first, then decide whether to "
                                           "add it again.", **sleep_note})
                return JSONResponse(
                    status_code=500,
                    content={"status": "error", "name": name, "label": label,
                             "applied": False,
                             "detail": "block create failed; nothing attached",
                             **sleep_note})
            new_id = getattr(blk, "id", None)
            if not new_id:
                return JSONResponse(
                    status_code=500,
                    content={"status": "error", "name": name, "label": label,
                             "applied": False,
                             "detail": "block create returned no id",
                             **sleeptime_manager.released_answer(sleep_spec)})
            try:
                sleeptime_manager.attach_block_held(client, agent_id, new_id,
                                                    sleep_spec)
            except ConflictError:
                try:
                    client.blocks.delete(new_id)
                except Exception:
                    logger.warning("rollback delete failed after attach conflict")
                # The attach was sent: a retried send can meet its own first
                # landing, so the worker is re-fenced either way.
                st = refence()
                detail = f"label {label!r} is already attached to this agent"
                if st in sleeptime_manager.BLOCK_ADD_WORDS:
                    detail += ". " + sleeptime_manager.BLOCK_ADD_WORDS[st]
                raise HTTPException(status_code=409, detail=detail)
            except Exception as e:
                logger.warning("block attach failed (%s) — rolling back",
                               type(e).__name__)
                # The attach may have landed before it failed, handing the
                # worker the block: re-fence before answering (review, Sol
                # HIGH 1) — and before the rollback, while the block can
                # still show on the worker that it landed. An attach that
                # may still be landing leaves the being paused.
                st = refence()
                removed = False
                try:
                    client.blocks.delete(new_id)
                    removed = True
                except Exception:
                    logger.warning("rollback delete failed after attach error")
                if removed:
                    content = {"status": "error", "name": name, "label": label,
                               "applied": False,
                               "detail": "The block could not be attached, "
                                         "so it was removed again."}
                else:
                    content = {"status": "error", "name": name, "label": label,
                               "applied": None, "outcome": "unknown",
                               "detail": "We could not tell whether the block "
                                         "was attached, and it could not be "
                                         "removed. Read this being's block "
                                         "list first, then decide what to do."}
                if st is not None:
                    content["sleeptime"] = st
                if st in sleeptime_manager.BLOCK_ADD_WORDS:
                    content["warning"] = sleeptime_manager.BLOCK_ADD_WORDS[st]
                if st == "landing":
                    # The page shows an error's detail only: the attach is
                    # not known to have failed, and the being is paused.
                    content.update(applied=None, outcome="unknown",
                                   detail=content["warning"])
                return JSONResponse(status_code=500, content=content)

            # h2. put the new block into the being's view. Letta 0.16.8 does
            #     not rebuild the system message on attach (only a memory
            #     edit, a block PATCH, compaction or a recompile does), so
            #     without this the being cannot see the block until one of
            #     those happens. Best-effort: the block is created and attached
            #     either way, so a failure is reported (in_view false), never a
            #     rollback — the next block save brings it in.
            in_view = False
            try:
                client.agents.recompile(agent_id=agent_id)
                in_view = True
            except Exception as e:
                logger.warning("block create recompile failed (%s)", type(e).__name__)
            # h3. Item 2a: the worker received the block too — drive it back
            #     to its fence (stored view read back) or switch it off.
            sleeptime_state = refence()
            threads_note = _profile_threads_note(name)

            # i. read-back verify — metadata ONLY, no value/IDs.
            attached = False
            new_summary = None
            block_count_after = None
            try:
                after = list(client.agents.blocks.list(agent_id=agent_id))
                block_count_after = len(after)
                match = next((b for b in after
                              if getattr(b, "label", None) == label), None)
                if match is not None:
                    attached = True
                    new_summary = _block_summary(match)
            except Exception as e:
                logger.warning("block create read-back failed (%s)", type(e).__name__)

            # BUG-30: don't claim "created and attached" when the post-attach
            # read-back didn't confirm the attach — say so and warn.
            message = "Memory block created and attached."
            warnings: list[str] = []
            if not attached:
                message = ("Memory block created; attach not confirmed on "
                           "read-back — verify via the Blocks tab.")
                warnings.append("attach did not read back — block may not be attached")
            if not in_view:
                warnings.append("block not yet in the being's view — the next "
                                "block save, memory edit or compaction brings it in")
            if threads_note:
                warnings.append(threads_note)
            if sleeptime_state in sleeptime_manager.BLOCK_ADD_WORDS:
                warnings.append(sleeptime_manager.BLOCK_ADD_WORDS[sleeptime_state])
            content = {
                "status": "ok", "name": name, "label": label,
                "applied": True, "attached": attached, "in_view": in_view,
                "snapshot_id": snapshot_id,
                "block_count_before": block_count_before,
                "block_count_after": block_count_after,
                "block": new_summary,
                "message": message,
            }
            if sleeptime_state is not None:
                content["sleeptime"] = sleeptime_state
            if warnings:
                content["warning"] = "; ".join(warnings)
            return JSONResponse(status_code=200, content=content)

        # CONC-D: gates (incl. the dry-run preview + snapshot gate) ran lock-free
        # in _prep; the live create + attach + read-back runs under the in-process
        # lock + cross-process turn lease (default hold_lease=True — an in-process
        # Letta mutation, not a subprocess). A _prep refusal / dry-run JSONResponse
        # returns directly, never touching the guard.
        prepared = await asyncio.to_thread(_prep)
        if isinstance(prepared, JSONResponse):
            return prepared
        agent_id = prepared["agent_id"]

        def _run() -> JSONResponse:
            # A plain callable: _guarded_mutation runs it on the owned job's
            # thread, under the lock + lease that job holds (I1).
            return _mutate(prepared)

        return await _guarded_mutation(name, agent_id, "block-create", _run)

    @router.get("/agents/{name}/blocks")
    async def agent_blocks(name: str) -> dict:
        """Memory-block metadata. Block VALUES are never returned."""
        _safe_name(name)

        def _work() -> dict:
            agent_id, _kind, _manifest = _resolve(name)
            try:
                blocks = list(client.agents.blocks.list(agent_id=agent_id))
            except NotFoundError:
                return {"name": name, "live_state": "deleted", "blocks": []}
            except (APIConnectionError, APITimeoutError):
                return {"name": name, "live_state": "unreachable", "blocks": []}
            except Exception as e:
                logger.warning("agents.blocks.list failed (%s)", type(e).__name__)
                return {"name": name, "live_state": "unreachable", "blocks": []}
            return {
                "name": name,
                "live_state": "ok",
                "blocks": [_block_summary(b) for b in blocks],
            }

        return await asyncio.to_thread(_work)

    @router.get("/agents/{name}/blocks/{label}/value")
    async def agent_block_value(name: str, label: str) -> dict:
        """Gated read of ONE memory block's VALUE.

        The block value crosses the wire ONLY when the read gate passes
        (live ok + purpose_profile in {probe, prepared_home}
        + lifecycle active — probe lifecycle from the authoritative probe
        manifest). When any gate fails, value is null with blocking_reasons.
        read_only / character_count / limit are reported whenever the block
        could be read (so the UI can disable editing and show usage even when
        the value is withheld). The value appears ONLY in the response body —
        never logged, never in an error/exception, never in a _sanitize path;
        no agent_id or other internals (this module's docstring carve-out).

        Wrapped like GET /blocks (never 503/500): agent gone -> deleted;
        conn/timeout/other -> unreachable. A reachable agent missing this
        label -> 404 (distinct from agent-gone).
        """
        _safe_name(name)
        # label is also a path segment: same conservative guard as a name
        # (reject path-bearing / percent-encoded chars and anything outside
        # [A-Za-z0-9_-]) -> 400 on a bad label.
        if (not label) or any(c in label for c in "./\\%") \
                or not _NAME_OK.fullmatch(label):
            raise HTTPException(status_code=400, detail="invalid label")

        def _work() -> dict:
            agent_id, kind, manifest = _resolve(name)
            # Probe-vs-being correction (mirrors /config, /diff, plan, apply).
            if manifest.get("status") == "probe":
                kind = "probe"

            # Governance (pure; no Letta). For a probe, lifecycle comes from the
            # authoritative probe manifest (the status:probe scaffold derives null).
            gov = _derive_governance(manifest_status=manifest.get("status"),
                                     is_probe=(kind == "probe"))
            purpose_profile = gov["purpose_profile"]
            lifecycle_state = gov["lifecycle_state"]
            if kind == "probe":
                pm = _probe_manifest(name) or {}
                lifecycle_state = _derive_governance(
                    manifest_status=pm.get("status"), is_probe=True,
                )["lifecycle_state"]

            # Live block read — same wrapping as GET /blocks. Agent gone ->
            # deleted; conn/timeout/other -> unreachable. Never 503/500.
            block = None
            live_state = "ok"
            try:
                blocks = list(client.agents.blocks.list(agent_id=agent_id))
                block = next((b for b in blocks
                              if getattr(b, "label", None) == label), None)
            except NotFoundError:
                live_state = "deleted"
            except (APIConnectionError, APITimeoutError):
                live_state = "unreachable"
            except Exception as e:
                logger.warning("block value list failed (%s)", type(e).__name__)
                live_state = "unreachable"

            # Reachable agent but the label isn't attached -> 404, distinct
            # from agent-gone (which stays a non-error live_state body).
            if live_state == "ok" and block is None:
                raise HTTPException(status_code=404,
                                    detail="block label not attached to agent")

            # Metadata is reported whenever the block was actually read; the
            # raw value is held locally and never logged.
            if block is not None:
                read_only = bool(getattr(block, "read_only", False))
                limit = getattr(block, "limit", None)
                raw_value = getattr(block, "value", None) or ""
                character_count = len(raw_value)
            else:
                read_only = None
                limit = None
                raw_value = ""
                character_count = None

            # Read gate — mirrors the apply eligibility (live ok + purpose +
            # lifecycle). The value is included ONLY when every reason clears.
            blocking: list[str] = []
            if live_state != "ok":
                blocking.append(f"live_state is {live_state!r} (must be 'ok')")
            if purpose_profile not in ("prepared_home", "probe"):
                blocking.append(
                    f"purpose_profile {purpose_profile!r} is not eligible")
            if lifecycle_state != "active":
                blocking.append(
                    f"lifecycle_state {lifecycle_state!r} is not 'active'")
            eligible = not blocking

            return {
                "name": name,
                "kind": kind,
                "label": label,
                "live_state": live_state,
                "purpose_profile": purpose_profile,
                "lifecycle_state": lifecycle_state,
                "read_only": read_only,
                # The ONLY place the value crosses the wire — gate-passing only.
                "value": raw_value if eligible else None,
                # O4-06: the digest of exactly that text. The page hands it
                # back as `loaded_sha` when it applies an edit, so the apply
                # can tell whether the block changed since this read.
                "value_sha": (hashlib.sha256(raw_value.encode("utf-8")).hexdigest()
                              if eligible else None),
                "character_count": character_count,
                "limit": limit,
                "eligible_for_live_apply": eligible,
                "blocking_reasons": blocking,
            }

        return await asyncio.to_thread(_work)

    @router.post("/agents/{name}/blocks/{label}/apply")
    async def block_apply(name: str, label: str,
                          req: BlockApplyRequest) -> JSONResponse:
        """Gated LIVE block-value edit (or dry-run preview). Fail-closed —
        nothing mutates until EVERY live gate passes. Hearth owns the
        char-limit and read_only guards because Letta 0.16.7 enforces NEITHER
        on agents.blocks.update (probe-confirmed): an over-limit value stores
        verbatim and a read_only block is silently overwritten.

          dry_run=true: preview only (no confirm / snapshot / lock / mutation)
            — returns counts + a capped unified diff. The diff carries value
            content, so it is included ONLY when the read gate passes (same
            rule as the block-value read); withheld (null) otherwise.
          live (dry_run=false), enforced in order:
            a. typed confirm (confirm_phrase == "BLOCK <name>") -> 400,
            b. read_only block -> 422 (Hearth-owned; Letta doesn't enforce),
            c. len(value) > limit -> 400 (Hearth-owned; Letta doesn't enforce),
            d. mid-turn guard -> sanitized 409 (CONC-D: the in-process lock +
               cross-process turn lease wrap the live mutation, via
               _guarded_mutation),
            e. lifecycle gate (live ok / active) -> 422,
            f. self-satisfying snapshot gate -> 422 on failure,
            g. FRESH revalidation UNDER the guard (FIXW5, deep-scan BUG-17):
               re-list the block and re-assert the Hearth-owned gates — still
               attached, read_only still false, req.value fits the FRESH
               limit, value unchanged since the PAGE loaded it (O4-06: digest
               compare against the request's loaded_sha; the text itself
               never crosses _prep) -> 409 refused on drift
               (b/c above stay as lock-free fast-fail courtesy; THIS check is
               the authoritative one),
            h. agents.blocks.update; mid-call failure -> sanitized 500,
            i. 200 ok — no value echoed, no agent_id, NO manifest write.

        The block value and the diff appear ONLY in the response body — never
        logged, never in an error/exception, never in the _sanitize path.

          200 applied / dry-run; 400 bad name/label/confirm/over-limit;
          404 unknown name or label; 409 agent busy (mid-turn); 422 refused
          (Letta not ok, read_only, lifecycle, snapshot); 500 sanitized
          mid-apply failure.
        """
        _safe_name(name)
        # label is a path segment — same conservative guard as the read route.
        if (not label) or any(c in label for c in "./\\%") \
                or not _NAME_OK.fullmatch(label):
            raise HTTPException(status_code=400, detail="invalid label")
        # Body label must equal the path label (defense-in-depth; a mismatch is
        # a client bug, never silently honored).
        if req.label != label:
            raise HTTPException(
                status_code=400,
                detail="label mismatch: body label must equal the path label")

        script = Path(__file__).resolve().parent / "snapshot_create.py"
        repo_root = Path(__file__).resolve().parent.parent

        def _sanitize(text: str) -> str:
            safe: list[str] = []
            for raw in (text or "").splitlines():
                ln = raw.strip()
                if not ln or "/" in ln or "\\" in ln or "agent_id" in ln.lower():
                    continue
                for pfx in ("error:", "validation:"):
                    if ln.lower().startswith(pfx):
                        ln = ln[len(pfx):].strip()
                if ln:
                    safe.append(ln)
            return " ".join(safe).strip() or "snapshot creation failed"

        def _capped_diff(current: str, proposed: str,
                         max_lines: int = 40, max_chars: int = 2000) -> str:
            """Unified diff of current vs proposed, capped so it can never be an
            unbounded value echo. Contains value content — the caller includes
            it only when the read gate passes, and it is never logged."""
            lines = list(difflib.unified_diff(
                current.splitlines(), proposed.splitlines(),
                fromfile="current", tofile="proposed", lineterm=""))
            truncated = False
            if len(lines) > max_lines:
                lines = lines[:max_lines]
                truncated = True
            out = "\n".join(lines)
            if len(out) > max_chars:
                out = out[:max_chars]
                truncated = True
            if truncated:
                out += "\n... (diff truncated)"
            return out

        def _changed_since_load() -> JSONResponse:
            # O4-06: the stored text is not the text the page loaded (the
            # being's own memory tool, or another window, wrote in between).
            # Plain words, no value text, no counts; the page offers the
            # current text again.
            return JSONResponse(
                status_code=409,
                content={"status": "refused", "name": name, "label": label,
                         "applied": False, "changed_since_load": True,
                         "detail": "This block changed since you opened it. "
                                   "Nothing was saved. Load the current text, "
                                   "then make your edit again."})

        def _prep():
            agent_id, kind, manifest = _resolve(name)   # 400 / 404
            # Probe-vs-being correction (mirrors the other routes).
            if manifest.get("status") == "probe":
                kind = "probe"

            def _refuse(reason: str, status_code: int = 422) -> JSONResponse:
                return JSONResponse(
                    status_code=status_code,
                    content={"status": "refused", "name": name, "label": label,
                             "applied": False, "detail": reason})

            # --- Live-read the named block (also the live_state probe). Same
            #     wrapping as GET /blocks. A gone/unreachable agent is a 422
            #     refusal (cannot apply); a reachable agent missing this label
            #     is a 404, distinct from agent-gone.
            block = None
            live_state = "ok"
            try:
                blocks = list(client.agents.blocks.list(agent_id=agent_id))
                block = next((b for b in blocks
                              if getattr(b, "label", None) == label), None)
            except NotFoundError:
                live_state = "deleted"
            except (APIConnectionError, APITimeoutError):
                live_state = "unreachable"
            except Exception as e:
                logger.warning("block apply list failed (%s)", type(e).__name__)
                live_state = "unreachable"
            if live_state == "ok" and block is None:
                raise HTTPException(status_code=404,
                                    detail="block label not attached to agent")
            if live_state != "ok":
                return _refuse(f"live_state is {live_state!r} — cannot apply")

            # Block metadata (block was read; live_state == ok here).
            read_only = bool(getattr(block, "read_only", False))
            limit = getattr(block, "limit", None)
            current_value = getattr(block, "value", None) or ""
            current_cc = len(current_value)
            new_cc = len(req.value)
            would_exceed = (limit is not None) and (new_cc > limit)

            # --- Lifecycle / read gate (identical to the value read + applies).
            gov = _derive_governance(manifest_status=manifest.get("status"),
                                     is_probe=(kind == "probe"))
            purpose_profile = gov["purpose_profile"]
            lifecycle_state = gov["lifecycle_state"]
            if kind == "probe":
                pm = _probe_manifest(name) or {}
                lifecycle_state = _derive_governance(
                    manifest_status=pm.get("status"), is_probe=True,
                )["lifecycle_state"]
            blocking: list[str] = []
            if purpose_profile not in ("prepared_home", "probe"):
                blocking.append(
                    f"purpose_profile {purpose_profile!r} is not eligible")
            if lifecycle_state != "active":
                blocking.append(
                    f"lifecycle_state {lifecycle_state!r} is not 'active'")
            eligible = not blocking   # live_state already known ok here

            # --- DRY-RUN: preview only. No confirm / snapshot / lock / mutate.
            #     The diff carries value content -> included only when eligible.
            if req.dry_run:
                return JSONResponse(
                    status_code=200,
                    content={
                        "status": "dry-run", "name": name, "label": label,
                        "applied": False,
                        "current_character_count": current_cc,
                        "new_character_count": new_cc,
                        "limit": limit,
                        "would_exceed_limit": would_exceed,
                        "read_only": read_only,
                        "eligible_for_live_apply": eligible,
                        "blocking_reasons": blocking,
                        "diff": _capped_diff(current_value, req.value)
                                if eligible else None,
                    })

            # --- LIVE branch — enforce in order. ---
            # a. typed confirm.
            if req.confirm_name != name or req.confirm_phrase != f"BLOCK {name}":
                raise HTTPException(
                    status_code=400,
                    detail=(f"confirmation failed: send confirm_name={name!r} and "
                            f'confirm_phrase="BLOCK {name}"'))
            # b. read_only — Hearth owns it (Letta does not enforce, step B).
            if read_only:
                return _refuse("block is read-only — cannot edit")
            # b2. changed-since-load (O4-06): the page sends the digest of the
            #    text it loaded. Without one nothing is written. A stored text
            #    that no longer matches it is refused here as a courtesy
            #    (before a snapshot is spent); step g under the guard is the
            #    authoritative compare, against this same digest.
            loaded_sha = (req.loaded_sha or "").strip().lower()
            if not _SHA256_HEX.fullmatch(loaded_sha):
                return JSONResponse(
                    status_code=409,
                    content={"status": "refused", "name": name, "label": label,
                             "applied": False, "reload_required": True,
                             "detail": "Reload this page before editing this "
                                       "block. Nothing was saved."})
            if (hashlib.sha256(current_value.encode("utf-8")).hexdigest()
                    != loaded_sha and current_value != req.value):
                return _changed_since_load()
            # c. over-limit — Hearth owns it (Letta does not enforce, step B).
            if would_exceed:
                raise HTTPException(
                    status_code=400,
                    detail=f"value exceeds the block limit ({new_cc} > {limit})")
            # d. mid-turn safety (CONC-D): the in-process lock + cross-process
            #    turn lease now wrap ONLY the live mutation, via _guarded_mutation
            #    below (the model_apply / runtime_apply shape). The old standalone
            #    .locked() pre-check — whose "window is inherent" TOCTOU this
            #    closes — was removed to avoid a redundant double check.
            # e. lifecycle gate.
            if not eligible:
                return _refuse("; ".join(blocking))
            # f. snapshot gate (self-satisfying). purpose mirrors the kind.
            purpose = "probe" if kind == "probe" else "prepared_home"
            snap_parent = (probes_root / name / "snapshots" if kind == "probe"
                           else SNAPSHOTS_ENTITIES_ROOT / name)
            snapshot_id, _snap_err = _snapshot_gate(
                name, kind, req.snapshot_id, probes_root)
            if _snap_err is not None:
                return _refuse(_snap_err)

            return {"agent_id": agent_id, "snapshot_id": snapshot_id,
                    "new_cc": new_cc, "limit": limit,
                    # FIXW5 (BUG-17): only the DIGEST crosses to _mutate — the
                    # under-guard drift re-check compares hashes, so the value
                    # text never rides the prepared dict (leakage floor).
                    # O4-06: it is the digest of the text the PAGE loaded, not
                    # of this request's own read — so a change made any time
                    # since the editor was opened is caught, not only one made
                    # inside this request.
                    "value_sha": loaded_sha}

        def _mutate(prepared: dict) -> JSONResponse:
            # CONC-D: runs under the in-process lock + cross-process lease held
            # by _guarded_mutation. The FIXW5 (BUG-17) fresh revalidation + the
            # live blocks.update + the success body are here; _prep's gates
            # (dry-run, confirm, read_only, over-limit, lifecycle, snapshot)
            # ran lock-free and stay as fast-fail courtesy — the re-check below
            # is the authoritative one (a turn or sibling mutation may have
            # completed between _prep's read and this acquire, and Letta
            # enforces neither read_only nor limit). Letta has no compare-and-
            # swap, so a Letta-side writer (e.g. the sleeptime worker) is
            # narrowed to the one round-trip below, not eliminated.
            agent_id = prepared["agent_id"]
            snapshot_id = prepared["snapshot_id"]
            new_cc = prepared["new_cc"]

            def _drift(reason: str) -> JSONResponse:
                # Honest, small, triageable — flag names and character COUNTS
                # only, never the value text (leakage floor; pinned by the
                # parity probe's needle scan).
                return JSONResponse(
                    status_code=409,
                    content={"status": "refused", "name": name, "label": label,
                             "applied": False,
                             "detail": ("block changed underneath this edit "
                                        f"({reason}) — re-plan and retry")})

            # g. Fresh revalidation UNDER the guard (FIXW5, deep-scan BUG-17).
            try:
                fresh = next((b for b in
                              client.agents.blocks.list(agent_id=agent_id)
                              if getattr(b, "label", None) == label), None)
            except Exception as e:
                logger.warning("block apply fresh re-read failed (%s)",
                               type(e).__name__)
                return JSONResponse(
                    status_code=422,
                    content={"status": "refused", "name": name, "label": label,
                             "applied": False,
                             "detail": "Letta unreachable — cannot apply"})
            if fresh is None:
                return _drift("label no longer attached")
            if bool(getattr(fresh, "read_only", False)):
                return _drift("read_only was enabled")
            limit = getattr(fresh, "limit", None)   # the response reports FRESH
            if (limit is not None) and (new_cc > limit):
                return _drift(f"value would exceed the fresh limit "
                              f"({new_cc} > {limit} chars)")
            fresh_value = getattr(fresh, "value", None) or ""
            if hashlib.sha256(fresh_value.encode("utf-8")).hexdigest() \
                    != prepared["value_sha"]:
                if fresh_value != req.value:
                    return _changed_since_load()
                # The stored text already IS the text being saved (a save
                # whose answer was lost, then pressed again): success, with
                # no second write — the Lounge panel's rule.
                return JSONResponse(
                    status_code=200,
                    content={
                        "status": "ok", "name": name, "label": label,
                        "applied": True, "mode": "live",
                        "already_saved": True, "snapshot_id": snapshot_id,
                        "character_count": new_cc, "limit": limit,
                        "message": "Block already holds this text.",
                    })

            # h. Mutate. A mid-call Letta failure may leave a partial change;
            #    re-running converges, so surface a sanitized 500. The value is
            #    never placed in the log or the error body. NO manifest write
            #    (decision 3 — block values live in Letta, not the manifest).
            try:
                client.agents.blocks.update(agent_id=agent_id,
                                            block_label=label, value=req.value)
            except Exception as e:
                logger.warning("block apply update failed (%s)", type(e).__name__)
                return JSONResponse(
                    status_code=500,
                    content={"status": "error", "name": name, "label": label,
                             "applied": False,
                             "detail": "block update failed; re-run to converge"})

            # Read back. A write that returns and does not stick is not
            # "Block updated." Same words as the Lounge panel's not_saved.
            try:
                stored = next((b for b in
                               client.agents.blocks.list(agent_id=agent_id)
                               if getattr(b, "label", None) == label), None)
            except Exception as e:
                logger.warning("block apply read-back failed (%s)",
                               type(e).__name__)
                return JSONResponse(
                    status_code=500,
                    content={"status": "error", "name": name, "label": label,
                             "applied": False, "load_current": True,
                             "detail": "the save was sent but could not be "
                                       "confirmed. Press Load current text to "
                                       "see what is stored."})
            stored_value = getattr(stored, "value", None) or ""
            if stored is None or stored_value != req.value:
                return JSONResponse(
                    status_code=409,
                    content={"status": "refused", "name": name, "label": label,
                             "applied": False,
                             "detail": "the memory was not saved — the stored "
                                       "text does not match"})

            # i. Success — length only, never the value; no agent_id.
            return JSONResponse(
                status_code=200,
                content={
                    "status": "ok", "name": name, "label": label,
                    "applied": True, "mode": "live", "snapshot_id": snapshot_id,
                    "character_count": new_cc, "limit": limit,
                    "message": "Block updated.",
                })

        # CONC-D: gates (incl. the dry-run preview + snapshot gate) ran lock-free
        # in _prep; the live blocks.update runs under the in-process lock +
        # cross-process turn lease (default hold_lease=True — an in-process Letta
        # mutation, not a subprocess). A _prep refusal / dry-run JSONResponse
        # returns directly, never touching the guard.
        prepared = await asyncio.to_thread(_prep)
        if isinstance(prepared, JSONResponse):
            return prepared
        agent_id = prepared["agent_id"]

        def _run() -> JSONResponse:
            # A plain callable: _guarded_mutation runs it on the owned job's
            # thread, under the lock + lease that job holds (I1).
            return _mutate(prepared)

        return await _guarded_mutation(name, agent_id, "block-apply", _run)

    @router.get("/agents/{name}/blocks/{label}/metadata/plan")
    async def block_metadata_plan(name: str, label: str) -> dict:
        """Read-only preview for editing an existing block's METADATA
        (description / limit / read_only) — never the value. Returns the live
        metadata, the value LENGTH (a count only — never the text), the
        Hearth-owned limit_floor (= max(_BLOCK_LIMIT_MIN, value_length); Letta
        enforces no floor), the validation bounds, the required typed confirm
        phrase, and the eligibility booleans (live ok / purpose / lifecycle /
        mid-turn-busy). Ineligibility is SURFACED in the body, never raised.
        Never returns the block value, block_id, or agent_id.

        Wrapped like GET /blocks (never 503/500): agent gone -> deleted;
        conn/timeout/other -> unreachable; a reachable agent missing this label
        -> 404 (distinct from agent-gone).

        This is a 6-segment path ('.../{label}/metadata/plan'); it cannot collide
        with the 5-segment /blocks/create/* or /blocks/{label}/{value,apply}
        routes (Starlette matches by exact segment count, then declaration
        order)."""
        _safe_name(name)
        # label is a path segment: the value/apply guard (reject ./\\% and
        # anything outside _NAME_OK) PLUS the length + reserved checks the
        # create/apply routes apply -> 400 on a bad label.
        if (not label) or any(c in label for c in "./\\%") \
                or not _NAME_OK.fullmatch(label) or len(label) > _BLOCK_LABEL_MAX \
                or label in _BLOCK_RESERVED_LABELS:
            raise HTTPException(status_code=400, detail="invalid label")

        def _work() -> dict:
            agent_id, kind, manifest = _resolve(name)
            if manifest.get("status") == "probe":
                kind = "probe"

            gov = _derive_governance(manifest_status=manifest.get("status"),
                                     is_probe=(kind == "probe"))
            purpose_profile = gov["purpose_profile"]
            lifecycle_state = gov["lifecycle_state"]
            if kind == "probe":
                pm = _probe_manifest(name) or {}
                lifecycle_state = _derive_governance(
                    manifest_status=pm.get("status"), is_probe=True,
                )["lifecycle_state"]

            # Live block read — same wrapping as GET /blocks.
            block = None
            live_state = "ok"
            try:
                blocks = list(client.agents.blocks.list(agent_id=agent_id))
                block = next((b for b in blocks
                              if getattr(b, "label", None) == label), None)
            except NotFoundError:
                live_state = "deleted"
            except (APIConnectionError, APITimeoutError):
                live_state = "unreachable"
            except Exception as e:
                logger.warning("block metadata plan list failed (%s)",
                               type(e).__name__)
                live_state = "unreachable"

            # Reachable agent but the label isn't attached -> 404 (distinct from
            # agent-gone, which stays a non-error live_state body).
            if live_state == "ok" and block is None:
                raise HTTPException(status_code=404,
                                    detail="block label not attached to agent")

            if block is not None:
                # The value is read ONLY to measure its length; the text is never
                # stored beyond this local, never logged, never returned.
                value_length = len(getattr(block, "value", None) or "")
                description = getattr(block, "description", None)
                limit = getattr(block, "limit", None)
                read_only = bool(getattr(block, "read_only", False))
            else:
                value_length = None
                description = None
                limit = None
                read_only = None

            lock = get_lock(agent_id) if get_lock else None
            mid_turn_busy = bool(lock is not None and lock.locked())
            limit_floor = (max(_BLOCK_LIMIT_MIN, value_length)
                           if value_length is not None else _BLOCK_LIMIT_MIN)

            return {
                "name": name,
                "kind": kind,
                "label": label,
                "live_state": live_state,
                "purpose_profile": purpose_profile,
                "lifecycle_state": lifecycle_state,
                "description": description,
                "limit": limit,
                "read_only": read_only,
                "value_length": value_length,
                "limit_floor": limit_floor,
                "bounds": {
                    "desc_max": _BLOCK_DESC_MAX,
                    "limit_min": _BLOCK_LIMIT_MIN,
                    "limit_max": _BLOCK_LIMIT_MAX,
                },
                "confirm_phrase": f"BLOCK META {name}",
                "eligibility": {
                    "live_ok": live_state == "ok",
                    "purpose_ok": purpose_profile in ("prepared_home", "probe"),
                    "lifecycle_ok": lifecycle_state == "active",
                    "mid_turn_busy": mid_turn_busy,
                },
                "snapshot_required": False,
                "snapshot_recommended": True,
            }

        return await asyncio.to_thread(_work)

    @router.post("/agents/{name}/blocks/{label}/metadata/apply")
    async def block_metadata_apply(name: str, label: str,
                                   req: BlockMetaRequest) -> JSONResponse:
        """Gated LIVE edit of an existing block's METADATA (description / limit /
        read_only). Fail-closed — nothing mutates until EVERY gate passes. The
        agent-authored VALUE is never touched: only the changed metadata fields
        are sent to client.agents.blocks.update (never `value`). Hearth OWNS the
        limit floor and the read_only toggle because Letta 0.16.7 enforces NEITHER
        on a metadata update (probe-confirmed). LIVE-only — the GET
        .../metadata/plan route is the read-only preview (no dry_run here).

          Enforced IN ORDER:
            1-3. _safe_name + label guard (charset / length / reserved) +
                 body-label == path-label                                  -> 400,
            4. typed confirm (confirm_phrase == "BLOCK META <name>", distinct
               from "BLOCK <name>" and "ADD BLOCK <name>")                 -> 400,
            5. resolve-by-name -> agent_id / kind / manifest            (400 / 404),
            6. live-read the block: 404 if the label is absent, 422 if the agent
               is gone / unreachable; capture the current value LENGTH +
               description + limit + read_only,
            7. lifecycle gate (purpose in {prepared_home, probe}, active) -> 422,
            8. field validation on the CHANGED fields only: description <=
               _BLOCK_DESC_MAX; limit in [min, max] AND >= the current value
               length (the Hearth-owned floor)                             -> 400,
            9. no-op rejection (no field differs from current)             -> 400,
           10. read_only is NOT gated — this route OWNS the toggle (gating on it
               would make read_only a one-way trap),
           11. mid-turn guard (CONC-D: the in-process lock + cross-process
               turn lease wrap the live mutation, via _guarded_mutation)   -> 409,
           12. self-satisfying snapshot gate (create-if-absent / verify-if-given;
               metadata is identity-affecting)                            -> 422,
           13. FRESH revalidation UNDER the guard (FIXW5, deep-scan BUG-17):
               re-list the block — still attached, and a requested limit still
               >= the FRESH value length (step 8's floor was read lock-free, so
               a value grown in the window could get a limit stored below its
               length — Letta enforces no floor)          -> 409 refused on drift,
           14. agents.blocks.update(block_label, agent_id, **changed_metadata) —
               NEVER value / embedding / system / tools / messages / compaction /
               model / runtime; a mid-call failure surfaces a sanitized 500,
           15. read-back verify — the value LENGTH is preserved against the
               FRESH pre-mutation length (a count only, never the text or a
               hash) and the metadata matches the request,
           16. 200 — metadata-only success (before->after for the changed
               field(s), value_length, snapshot_id, lifecycle flags).

        No value text, block_id, or agent_id ever appears in the response or any
        log line.

          200 applied; 400 bad name / label / confirm / desc / limit / no-op;
          404 unknown name or label; 409 agent busy (mid-turn); 422 refused (Letta
          not ok, lifecycle, snapshot); 500 sanitized mid-apply failure."""
        _safe_name(name)
        # 2. label path-segment guard (charset / length / reserved).
        if (not label) or any(c in label for c in "./\\%") \
                or not _NAME_OK.fullmatch(label) or len(label) > _BLOCK_LABEL_MAX:
            raise HTTPException(status_code=400, detail="invalid label")
        if label in _BLOCK_RESERVED_LABELS:
            raise HTTPException(status_code=400,
                                detail=f"label {label!r} is reserved")
        # 3. body label must equal the path label (defense-in-depth).
        if req.label != label:
            raise HTTPException(
                status_code=400,
                detail="label mismatch: body label must equal the path label")
        # 4. typed confirm (unconditional — this route has no dry_run branch).
        if req.confirm_name != name or req.confirm_phrase != f"BLOCK META {name}":
            raise HTTPException(
                status_code=400,
                detail=(f"confirmation failed: send confirm_name={name!r} and "
                        f'confirm_phrase="BLOCK META {name}"'))

        script = Path(__file__).resolve().parent / "snapshot_create.py"
        repo_root = Path(__file__).resolve().parent.parent

        def _sanitize(text: str) -> str:
            safe: list[str] = []
            for raw in (text or "").splitlines():
                ln = raw.strip()
                if not ln or "/" in ln or "\\" in ln or "agent_id" in ln.lower():
                    continue
                for pfx in ("error:", "validation:"):
                    if ln.lower().startswith(pfx):
                        ln = ln[len(pfx):].strip()
                if ln:
                    safe.append(ln)
            return " ".join(safe).strip() or "snapshot creation failed"

        def _prep():
            agent_id, kind, manifest = _resolve(name)   # 5. 400 / 404
            if manifest.get("status") == "probe":
                kind = "probe"

            def _refuse(reason: str, status_code: int = 422) -> JSONResponse:
                return JSONResponse(
                    status_code=status_code,
                    content={"status": "refused", "name": name, "label": label,
                             "applied": False, "detail": reason})

            # 6. live-read the named block (also the live_state probe). Same
            #    wrapping as GET /blocks: a gone/unreachable agent is a 422
            #    refusal; a reachable agent missing this label is a 404.
            block = None
            live_state = "ok"
            try:
                blocks = list(client.agents.blocks.list(agent_id=agent_id))
                block = next((b for b in blocks
                              if getattr(b, "label", None) == label), None)
            except NotFoundError:
                live_state = "deleted"
            except (APIConnectionError, APITimeoutError):
                live_state = "unreachable"
            except Exception as e:
                logger.warning("block metadata apply list failed (%s)",
                               type(e).__name__)
                live_state = "unreachable"
            if live_state == "ok" and block is None:
                raise HTTPException(status_code=404,
                                    detail="block label not attached to agent")
            if live_state != "ok":
                return _refuse(f"live_state is {live_state!r} — cannot apply")

            # Current metadata (block read; live_state ok here). The value is read
            # ONLY to measure its length (the limit floor + the preservation
            # check); the text is never stored beyond this local, never echoed.
            current_value_length = len(getattr(block, "value", None) or "")
            current_description = getattr(block, "description", None)
            current_limit = getattr(block, "limit", None)
            current_read_only = bool(getattr(block, "read_only", False))

            # 7. lifecycle gate (identical to the value read + apply).
            gov = _derive_governance(manifest_status=manifest.get("status"),
                                     is_probe=(kind == "probe"))
            purpose_profile = gov["purpose_profile"]
            lifecycle_state = gov["lifecycle_state"]
            if kind == "probe":
                pm = _probe_manifest(name) or {}
                lifecycle_state = _derive_governance(
                    manifest_status=pm.get("status"), is_probe=True,
                )["lifecycle_state"]
            blocking: list[str] = []
            if purpose_profile not in ("prepared_home", "probe"):
                blocking.append(
                    f"purpose_profile {purpose_profile!r} is not eligible")
            if lifecycle_state != "active":
                blocking.append(
                    f"lifecycle_state {lifecycle_state!r} is not 'active'")
            if blocking:
                return _refuse("; ".join(blocking))

            # 8 + 9. Resolve the CHANGED fields (None = leave unchanged), validate
            #        ONLY what changes, then reject a no-op. read_only is NOT gated
            #        (step 10) — this route owns the toggle.
            changes: dict = {}
            before: dict = {}
            after: dict = {}
            if req.description is not None and req.description != current_description:
                if len(req.description) > _BLOCK_DESC_MAX:
                    raise HTTPException(
                        status_code=400,
                        detail=f"description exceeds {_BLOCK_DESC_MAX} chars")
                changes["description"] = req.description
                before["description"] = current_description
                after["description"] = req.description
            if req.limit is not None and req.limit != current_limit:
                if not (_BLOCK_LIMIT_MIN <= req.limit <= _BLOCK_LIMIT_MAX):
                    raise HTTPException(
                        status_code=400,
                        detail=(f"limit must be in "
                                f"[{_BLOCK_LIMIT_MIN}, {_BLOCK_LIMIT_MAX}]"))
                # Hearth-owned floor: Letta accepts a limit below the current value
                # length (probe-confirmed) and does NOT truncate — refuse it here.
                # The message states the floor (a character COUNT), never the value.
                if req.limit < current_value_length:
                    raise HTTPException(
                        status_code=400,
                        detail=("limit cannot be below the block's current "
                                f"content length ({current_value_length} chars)"))
                changes["limit"] = req.limit
                before["limit"] = current_limit
                after["limit"] = req.limit
            if req.read_only is not None and bool(req.read_only) != current_read_only:
                changes["read_only"] = bool(req.read_only)
                before["read_only"] = current_read_only
                after["read_only"] = bool(req.read_only)
            if not changes:
                raise HTTPException(
                    status_code=400,
                    detail=("no change: description, limit, and read_only all "
                            "match the current values (or were omitted)"))

            # 11. mid-turn safety (CONC-D): the in-process lock + cross-process
            #     turn lease now wrap ONLY the live mutation, via _guarded_mutation
            #     below (the model_apply / runtime_apply shape). The old standalone
            #     .locked() pre-check was removed to avoid a redundant double check.

            # 12. snapshot gate (self-satisfying). purpose mirrors the kind.
            purpose = "probe" if kind == "probe" else "prepared_home"
            snap_parent = (probes_root / name / "snapshots" if kind == "probe"
                           else SNAPSHOTS_ENTITIES_ROOT / name)
            snapshot_id, _snap_err = _snapshot_gate(
                name, kind, req.snapshot_id, probes_root)
            if _snap_err is not None:
                return _refuse(_snap_err)

            return {"agent_id": agent_id, "snapshot_id": snapshot_id,
                    "changes": changes, "before": before, "after": after,
                    "current_value_length": current_value_length,
                    "purpose_profile": purpose_profile,
                    "lifecycle_state": lifecycle_state}

        def _mutate(prepared: dict) -> JSONResponse:
            # CONC-D: runs under the in-process lock + cross-process lease held
            # by _guarded_mutation. The FIXW5 (BUG-17) fresh revalidation + the
            # live metadata update + read-back are here; _prep's gates (label,
            # confirm, live-read, lifecycle, field validation, no-op, snapshot)
            # ran lock-free and stay as fast-fail courtesy — the re-check below
            # is the authoritative one for the Hearth-owned limit floor.
            agent_id = prepared["agent_id"]
            snapshot_id = prepared["snapshot_id"]
            changes = prepared["changes"]
            before = prepared["before"]
            after = prepared["after"]
            purpose_profile = prepared["purpose_profile"]
            lifecycle_state = prepared["lifecycle_state"]

            def _drift(reason: str) -> JSONResponse:
                # Honest, small, triageable — character COUNTS only, never the
                # value text (leakage floor; pinned by the parity probe).
                return JSONResponse(
                    status_code=409,
                    content={"status": "refused", "name": name, "label": label,
                             "applied": False,
                             "detail": ("block changed underneath this edit "
                                        f"({reason}) — re-plan and retry")})

            # 13. FRESH revalidation UNDER the guard (FIXW5, deep-scan BUG-17):
            #     step 8's limit floor read the value length lock-free, so a
            #     value grown between that read and this acquire could get a
            #     limit stored BELOW its length (Letta enforces no floor). The
            #     read-back (step 15) verifies against this FRESH length.
            try:
                fresh = next((b for b in
                              client.agents.blocks.list(agent_id=agent_id)
                              if getattr(b, "label", None) == label), None)
            except Exception as e:
                logger.warning("block metadata fresh re-read failed (%s)",
                               type(e).__name__)
                return JSONResponse(
                    status_code=422,
                    content={"status": "refused", "name": name, "label": label,
                             "applied": False,
                             "detail": "Letta unreachable — cannot apply"})
            if fresh is None:
                return _drift("label no longer attached")
            current_value_length = len(getattr(fresh, "value", None) or "")
            if "limit" in changes and changes["limit"] < current_value_length:
                return _drift(f"value grew past the requested limit "
                              f"({current_value_length} > {changes['limit']} "
                              "chars)")

            # 14. Mutate METADATA ONLY — pass just the changed fields. `value` is
            #     omitted, so Letta preserves it (probe-confirmed); embedding /
            #     system / tools / messages / compaction / model / runtime are
            #     never touched. A mid-call failure may leave a partial change;
            #     re-running converges, so surface a sanitized 500.
            try:
                client.agents.blocks.update(agent_id=agent_id, block_label=label,
                                            **changes)
            except Exception as e:
                logger.warning("block metadata update failed (%s)", type(e).__name__)
                return JSONResponse(
                    status_code=500,
                    content={"status": "error", "name": name, "label": label,
                             "applied": False,
                             "detail": "block metadata update failed; "
                                       "re-run to converge"})

            # 15. Read-back verify — value LENGTH preserved against the FRESH
            #     pre-mutation length (a count only; the text is never read into
            #     the response, logged, or hashed) and the metadata matches the
            #     request. Best-effort: a read-back failure does not undo the
            #     already-applied write.
            value_length = None
            value_length_preserved = None
            metadata_verified = None
            block_after = None
            try:
                after_blocks = list(client.agents.blocks.list(agent_id=agent_id))
                rb = next((b for b in after_blocks
                           if getattr(b, "label", None) == label), None)
                if rb is not None:
                    block_after = _block_summary(rb)   # metadata only — no value
                    value_length = block_after.get("character_count")
                    value_length_preserved = (value_length == current_value_length)
                    ok = True
                    if "description" in changes:
                        ok = ok and block_after.get("description") == changes["description"]
                    if "limit" in changes:
                        ok = ok and block_after.get("limit") == changes["limit"]
                    if "read_only" in changes:
                        ok = ok and block_after.get("read_only") == changes["read_only"]
                    metadata_verified = ok
            except Exception as e:
                logger.warning("block metadata read-back failed (%s)", type(e).__name__)

            # 16. Success — metadata only; no value text, no block_id, no agent_id.
            return JSONResponse(
                status_code=200,
                content={
                    "status": "ok", "name": name, "label": label,
                    "applied": True, "mode": "live", "snapshot_id": snapshot_id,
                    "changed_fields": list(changes.keys()),
                    "before": before,
                    "after": after,
                    "value_length": value_length,
                    "value_length_preserved": value_length_preserved,
                    "metadata_verified": metadata_verified,
                    "block": block_after,
                    "purpose_profile": purpose_profile,
                    "lifecycle_state": lifecycle_state,
                    "message": "Block metadata updated.",
                })

        # CONC-D: gates (incl. the snapshot gate) ran lock-free in _prep; the live
        # metadata update + read-back runs under the in-process lock + cross-
        # process turn lease (default hold_lease=True — an in-process Letta
        # mutation, not a subprocess). A _prep refusal JSONResponse returns
        # directly, never touching the guard.
        prepared = await asyncio.to_thread(_prep)
        if isinstance(prepared, JSONResponse):
            return prepared
        agent_id = prepared["agent_id"]

        def _run() -> JSONResponse:
            # A plain callable: _guarded_mutation runs it on the owned job's
            # thread, under the lock + lease that job holds (I1).
            return _mutate(prepared)

        return await _guarded_mutation(name, agent_id, "block-metadata", _run)

    @router.get("/agents/{name}/diff")
    async def agent_diff(name: str) -> dict:
        """Desired-state oracle: manifest vs live Letta state.

        drift items: {field, manifest_value, live_value, severity}, severity in
        {info, warn, error}. Checks: agent reachability/status, capability flag
        vs tool attachment (via apply_capabilities.capability_tool_map — so it
        reflects the lattice_write fix), and manifest-recorded model vs live."""
        _safe_name(name)

        def _work() -> dict:
            agent_id, kind, manifest = _resolve(name)
            # Same probe-vs-being correction as /config: a probe resolves as
            # kind="being". Set it before the capability branch below so a
            # probe takes the probe path.
            if manifest.get("status") == "probe":
                kind = "probe"
            drift: list[dict] = []

            # live tool names + reachability
            attached: set | None = None
            live_state = "ok"
            try:
                attached = {getattr(t, "name", None)
                            for t in _dedupe_tools(agent_id)}
            except NotFoundError:
                live_state = "deleted"
            except (APIConnectionError, APITimeoutError):
                live_state = "unreachable"
            except Exception as e:
                logger.warning("diff tools.list failed (%s)", type(e).__name__)
                live_state = "unreachable"

            state, st_live = _retrieve(agent_id)
            if live_state == "ok" and st_live != "ok":
                live_state = st_live

            base = {
                "name": name,
                "kind": kind,
                "agent_id": "<redacted>",
                "live_state": live_state,
            }

            # 1. status / reachability consistency
            if live_state != "ok":
                drift.append({
                    "field": "agent",
                    "manifest_value": manifest.get("status"),
                    "live_value": live_state,
                    "severity": "error",
                })
                base["drift"] = drift
                return base  # nothing else is comparable without live state

            # 2. capability flag vs tool attachment — only for beings (a
            #    probe resolved here has no being-manifest capabilities block).
            if kind == "being":
                tool_map = apply_capabilities.capability_tool_map(name)
                for cap, tnames in tool_map.items():
                    want = being_config.capability(name, cap, default=False)
                    for tname in tnames:
                        present = attached is not None and tname in attached
                        if want and not present:
                            drift.append({
                                "field": f"capability:{cap}",
                                "manifest_value": f"{cap}=true (expects {tname})",
                                "live_value": "tool not attached",
                                "severity": "warn",
                            })
                        elif not want and present:
                            drift.append({
                                "field": f"capability:{cap}",
                                "manifest_value": f"{cap}=false (forbids {tname})",
                                "live_value": "tool attached",
                                "severity": "warn",
                            })
                # A retired tool (Letta's unguarded built-in page fetch) is
                # drift whenever it is attached, whichever way the flag is set.
                for cap, tnames in apply_capabilities.retired_tool_map().items():
                    for tname in tnames:
                        if attached is not None and tname in attached:
                            drift.append({
                                "field": f"capability:{cap}",
                                "manifest_value": f"{tname} is retired from {cap}",
                                "live_value": "tool attached",
                                "severity": "warn",
                            })
            else:
                drift.append({
                    "field": "capabilities",
                    "manifest_value": "n/a (probe — no being manifest)",
                    "live_value": "not checked",
                    "severity": "info",
                })

            # 3. manifest-recorded model vs live (v1 manifests record none)
            recorded = (manifest.get("runtime") or {}).get("model") \
                or manifest.get("model")
            live_model = _model_of(state) if state is not None else None
            if recorded is None:
                drift.append({
                    "field": "model",
                    "manifest_value": None,
                    "live_value": live_model,
                    "severity": "info",
                })
            elif recorded != live_model:
                drift.append({
                    "field": "model",
                    "manifest_value": recorded,
                    "live_value": live_model,
                    "severity": "warn",
                })

            base["drift"] = drift
            return base

        return await asyncio.to_thread(_work)

    @router.get("/agents/{name}/capabilities/plan")
    async def capability_plan(name: str, web_search: bool | None = None) -> dict:
        """Read-only dry-run capability-apply plan: the diff that
        apply_capabilities.py --dry-run WOULD apply, as structured JSON.

        Optional `web_search` query param: a READ-ONLY preview override. When
        provided it reflects a Steward's pending toggle in the dry-run WITHOUT
        writing anything, so the UI can show the true current→desired plan before
        committing. (lattice would add a `lattice` param here the same way.)

        Pure read — only client.agents.tools.list (deduped) and
        client.tools.list run; never attach/detach (mirrors /diff). On a
        wholly-unreachable Letta or a gone agent it returns 200 with
        live_state="unreachable"|"deleted" and an empty plan, never 503/500.

        The governed tool names and the desired flags come straight from the
        shared helpers (apply_capabilities.capability_tool_map and
        being_config.capability), so this reflects exactly whatever the map
        emits — no tool names are retyped here. agent_id, tool ids, block
        values, .env, and tool source never appear in any field."""
        _safe_name(name)

        def _work() -> dict:
            agent_id, kind, manifest = _resolve(name)
            # Probe-vs-being correction (mirrors /config, /diff, /doctor): a
            # probe resolves via its status:probe beings_root scaffold and so
            # comes back kind="being"; fix it before the lifecycle gate below.
            if manifest.get("status") == "probe":
                kind = "probe"

            # Desired flags + governed tool names from the shared helpers only.
            tool_map = apply_capabilities.capability_tool_map(name)
            desired = {cap: being_config.capability(name, cap, default=False)
                       for cap in tool_map}
            # Read-only preview override (no manifest write): honor a pending
            # toggle so the plan cards/summary reflect the desired state.
            if web_search is not None and "web_search" in tool_map:
                desired["web_search"] = bool(web_search)

            # Governance (pure; no Letta). purpose_profile is probe|prepared_home.
            # _derive_governance yields lifecycle_state=None for a probe (it sees
            # the status:probe scaffold), so for a probe we re-derive lifecycle
            # from the AUTHORITATIVE probe manifest status (live->active).
            gov = _derive_governance(manifest_status=manifest.get("status"),
                                     is_probe=(kind == "probe"))
            purpose_profile = gov["purpose_profile"]
            lifecycle_state = gov["lifecycle_state"]
            if kind == "probe":
                pm = _probe_manifest(name) or {}
                lifecycle_state = _derive_governance(
                    manifest_status=pm.get("status"), is_probe=True,
                )["lifecycle_state"]

            # Read-only live tool names + reachability (mirror /diff's tools.list
            # try/except). Only agents.tools.list (deduped) and tools.list run.
            before_names: set | None = None
            live_state = "ok"
            try:
                before_names = {getattr(t, "name", None)
                                for t in _dedupe_tools(agent_id)}
            except NotFoundError:
                live_state = "deleted"
            except (APIConnectionError, APITimeoutError):
                live_state = "unreachable"
            except Exception as e:
                logger.warning("capabilities/plan tools.list failed (%s)",
                               type(e).__name__)
                live_state = "unreachable"

            registry_names: set = set()
            if live_state == "ok":
                try:
                    registry_names = {getattr(t, "name", None)
                                      for t in client.tools.list()}
                except (APIConnectionError, APITimeoutError):
                    live_state = "unreachable"
                except Exception as e:
                    logger.warning("capabilities/plan registry list failed (%s)",
                                   type(e).__name__)
                    live_state = "unreachable"

            # Lifecycle gate (recon §6): eligible only when the agent is live,
            # the purpose is probe/prepared_home, and lifecycle_state is active.
            blocking: list[str] = []
            if live_state != "ok":
                blocking.append(f"live_state is {live_state!r} (must be 'ok')")
            if purpose_profile not in ("prepared_home", "probe"):
                blocking.append(
                    f"purpose_profile {purpose_profile!r} is not eligible")
            if lifecycle_state != "active":
                blocking.append(
                    f"lifecycle_state {lifecycle_state!r} is not 'active'")

            base = {
                "name": name,
                "kind": kind,
                "purpose_profile": purpose_profile,
                "lifecycle_state": lifecycle_state,
                "live_state": live_state,
                "mode": "dry-run",
                "enforced": list(tool_map.keys()),
                # Flags this TOOL reconcile never acts on. autonomous_sessions
                # is a Hearth-side permission (no tool hangs on it) with its
                # own switch: .../autonomous-sessions/apply, below.
                "not_enforced": ["autonomous_sessions", "telegram_bridge"],
                "desired": desired,
                "eligible_for_live_apply": not blocking,
                "blocking_reasons": blocking,
            }

            # Early return on a gone/unreachable agent: empty plan, no counts;
            # never 503/500 (mirror /diff's early return).
            if live_state != "ok":
                base["plan"] = []
                base["summary"] = None
                return base

            # Classification + predicted-count math, identical to
            # apply_capabilities.main()'s dry-run branch (would_attach /
            # would_detach / already_correct / warn; WARN never moves a count).
            plan: list[dict] = []
            n_attach = n_detach = n_warn = 0
            # Global Hearth tools the apply registers itself (the web page
            # reader): planned as an attach even before the registry holds
            # them. This route stays read-only and registers nothing.
            registrable = apply_capabilities.registrable_tools()
            for cap, tools in tool_map.items():
                want = desired[cap]
                for tname in tools:
                    present = tname in before_names
                    in_registry = tname in registry_names
                    note = None
                    if want and present:
                        action = "already_correct"
                    elif want and in_registry:
                        action = "would_attach"
                        n_attach += 1
                    elif want and tname in registrable:
                        action = "would_attach"
                        note = "registered first, at apply"
                        n_attach += 1
                    elif want:
                        action = "warn"
                        note = "not in global registry — cannot attach"
                        n_warn += 1
                    elif present:
                        action = "would_detach"
                        n_detach += 1
                    else:
                        action = "already_correct"
                    item = {
                        "capability": cap,
                        "tool": tname,
                        "action": action,
                        "present": present,
                        "in_registry": in_registry,
                    }
                    if note:
                        item["note"] = note
                    plan.append(item)
            # Retired tools (Letta's unguarded built-in page fetch): a row
            # only when attached, and then always a detach — the same rule as
            # apply_capabilities.classify_capabilities.
            for cap, tools in apply_capabilities.retired_tool_map().items():
                for tname in tools:
                    if tname not in before_names:
                        continue
                    n_detach += 1
                    plan.append({
                        "capability": cap,
                        "tool": tname,
                        "action": "would_detach",
                        "present": True,
                        "in_registry": tname in registry_names,
                        "note": "retired — no longer part of this capability",
                    })

            before_count = len(before_names)
            predicted = before_count - n_detach + n_attach
            base["plan"] = plan
            base["summary"] = {
                "unique_tools_before": before_count,
                "would_attach": n_attach,
                "would_detach": n_detach,
                "warnings": n_warn,
                "unique_tools_predicted": predicted,
            }
            return base

        return await asyncio.to_thread(_work)

    @router.post("/agents/{name}/capabilities/apply")
    async def capability_apply(name: str, req: CapabilityApplyRequest) -> JSONResponse:
        """Gated LIVE capability apply: reconcile the agent's web_search /
        lattice tool attachments to the manifest flags, reusing the pure
        apply_capabilities.classify_capabilities. Mutating, but fail-closed —
        nothing is attached or detached until EVERY gate passes:

          1. _safe_name + a typed confirm (confirm_name == name and
             confirm_phrase == "APPLY <name>").
          2. Lifecycle gate (same logic as /capabilities/plan): Letta live,
             purpose_profile in {prepared_home, probe}, lifecycle_state active
             (for a probe, from the authoritative probe manifest).
          3. Snapshot gate: a preservation snapshot must exist. With no
             snapshot_id the route creates one via the verified
             snapshot_create.py path (same writer POST /snapshots uses); with
             one supplied it confirms a snapshot record exists on disk.

        A Letta outage (unreachable / agent gone) is a 422 refusal here, never
        a 500 and never a half-apply. No agent_id, tool id, block value, .env,
        or .af content appears in any response field.

          200 applied; 400 bad name / failed confirm; 404 unknown;
          422 refused (lifecycle / snapshot gate, or Letta not ok);
          500 unexpected mid-apply failure (sanitized, no stack trace).
        """
        _safe_name(name)                              # 400 on a bad / path-y name
        if req.confirm_name != name or req.confirm_phrase != f"APPLY {name}":
            raise HTTPException(
                status_code=400,
                detail=(f"confirmation failed: send confirm_name={name!r} and "
                        f'confirm_phrase="APPLY {name}"'))

        script = Path(__file__).resolve().parent / "snapshot_create.py"
        repo_root = Path(__file__).resolve().parent.parent

        def _sanitize(text: str) -> str:
            # Drop any line that could carry a filesystem path or an agent_id
            # (mirror create_snapshot._sanitize); strip error:/validation:
            # prefixes; fall back to a generic line so nothing leaks.
            safe: list[str] = []
            for raw in (text or "").splitlines():
                ln = raw.strip()
                if not ln or "/" in ln or "\\" in ln or "agent_id" in ln.lower():
                    continue
                for pfx in ("error:", "validation:"):
                    if ln.lower().startswith(pfx):
                        ln = ln[len(pfx):].strip()
                if ln:
                    safe.append(ln)
            return " ".join(safe).strip() or "snapshot creation failed"

        def _prep():
            agent_id, kind, manifest = _resolve(name)   # 400 / 404
            # Probe-vs-being correction (mirrors /config, /diff, /doctor, plan).
            if manifest.get("status") == "probe":
                kind = "probe"

            def _refuse(reason: str) -> JSONResponse:
                return JSONResponse(
                    status_code=422,
                    content={"status": "refused", "name": name,
                             "applied": False, "detail": reason})

            # --- Read live tool state (this is also the live_state probe). Any
            #     Letta failure is a refusal — never a 500, never a half-apply.
            try:
                before = {getattr(t, "name", None): getattr(t, "id", None)
                          for t in _dedupe_tools(agent_id)}
            except NotFoundError:
                return _refuse("agent not found in Letta (deleted) — cannot apply")
            except (APIConnectionError, APITimeoutError):
                return _refuse("Letta unreachable — cannot apply")
            except Exception as e:
                logger.warning("capabilities/apply tools.list failed (%s)",
                               type(e).__name__)
                return _refuse("Letta unreachable — cannot apply")
            try:
                registry = {getattr(t, "name", None): getattr(t, "id", None)
                            for t in client.tools.list()}
            except (APIConnectionError, APITimeoutError):
                return _refuse("Letta unreachable — cannot apply")
            except Exception as e:
                logger.warning("capabilities/apply registry list failed (%s)",
                               type(e).__name__)
                return _refuse("Letta unreachable — cannot apply")

            # --- Lifecycle gate (identical logic to /capabilities/plan). For a
            #     probe, lifecycle comes from the authoritative probe manifest
            #     (the status:probe scaffold derives null).
            gov = _derive_governance(manifest_status=manifest.get("status"),
                                     is_probe=(kind == "probe"))
            purpose_profile = gov["purpose_profile"]
            lifecycle_state = gov["lifecycle_state"]
            if kind == "probe":
                pm = _probe_manifest(name) or {}
                lifecycle_state = _derive_governance(
                    manifest_status=pm.get("status"), is_probe=True,
                )["lifecycle_state"]
            if purpose_profile not in ("prepared_home", "probe"):
                return _refuse(f"purpose_profile {purpose_profile!r} is not eligible")
            if lifecycle_state != "active":
                return _refuse(f"lifecycle_state {lifecycle_state!r} is not 'active'")

            # --- Snapshot gate (self-satisfying). purpose mirrors the kind.
            purpose = "probe" if kind == "probe" else "prepared_home"
            snap_parent = (probes_root / name / "snapshots" if kind == "probe"
                           else SNAPSHOTS_ENTITIES_ROOT / name)
            snapshot_id, _snap_err = _snapshot_gate(
                name, kind, req.snapshot_id, probes_root)
            if _snap_err is not None:
                return _refuse(_snap_err)

            # --- All gates passed. The unknown-flag check stays here as a
            #     lock-free fast-fail (pure: req.desired vs the static map). The
            #     PERSIST itself moved into _mutate (FIXW5, deep-scan BUG-16):
            #     it used to land here, BEFORE _guarded_mutation could refuse,
            #     so a busy 409 left the manifest already changed while the
            #     refusal body said applied:false.
            tool_map = apply_capabilities.capability_tool_map(name)
            if req.desired:
                unknown = sorted(set(req.desired) - set(tool_map))
                if unknown:
                    return _refuse("unknown capability flag(s): " + ", ".join(unknown))

            return {"agent_id": agent_id, "before": before, "registry": registry,
                    "tool_map": tool_map, "snapshot_id": snapshot_id}

        def _mutate(prepared: dict) -> JSONResponse:
            # CONC-B: runs under the in-process lock + cross-process lease held by
            # _guarded_mutation. Since FIXW5 (BUG-16) the manifest persist +
            # classify live here too — persist FIRST (the manifest stays the
            # single source of truth and the desired read-back below is
            # authoritative), then classify (pure), then the live attach/detach.
            # A busy 409 therefore leaves the manifest byte-untouched, matching
            # the refusal's applied:false. Gates ran lock-free in _prep.
            agent_id = prepared["agent_id"]
            before = prepared["before"]
            registry = prepared["registry"]
            tool_map = prepared["tool_map"]
            snapshot_id = prepared["snapshot_id"]

            if req.desired:
                try:
                    for cap, val in req.desired.items():
                        being_config.set_capability(name, cap, bool(val))
                # R2-004: a fail-closed lock refusal is another way the manifest
                # persist can fail — map it to the SAME truthful 422 (no partial
                # apply: the live reconcile below runs only off a persisted flag),
                # so the route is honest whether or not the app-level 409 handler
                # is mounted.
                except (file_lock.LockUnavailable, FileNotFoundError,
                        ValueError, OSError) as e:
                    logger.warning("capabilities/apply manifest write failed (%s)",
                                   type(e).__name__)
                    return JSONResponse(
                        status_code=422,
                        content={"status": "refused", "name": name,
                                 "applied": False,
                                 "detail": ("could not persist capability flag "
                                            "to the manifest")})
            desired = {cap: being_config.capability(name, cap, default=False)
                       for cap in tool_map}
            # A Hearth-owned governed tool (the web page reader) is registered
            # — source refreshed — before it can be attached. Nothing has been
            # attached or detached yet, so a failure here changes no tool.
            try:
                apply_capabilities.ensure_capability_tools(
                    client, desired, registry)
            except Exception as e:
                logger.warning("capabilities/apply tool registration failed (%s)",
                               type(e).__name__)
                return JSONResponse(
                    status_code=500,
                    content={"status": "error", "name": name, "applied": False,
                             "detail": "could not register the web page "
                                       "reader; no tool was attached or "
                                       "detached — re-run to converge"})
            decisions, counts = apply_capabilities.classify_capabilities(
                tool_map, desired, set(before), set(registry),
                retired=apply_capabilities.retired_tool_map())

            action_of = {
                apply_capabilities.INTENT_ATTACH: "attached",
                apply_capabilities.INTENT_DETACH: "detached",
                apply_capabilities.INTENT_PRESENT_OK: "skipped",
                apply_capabilities.INTENT_ABSENT_OK: "skipped",
                apply_capabilities.INTENT_WARN_MISSING: "warn",
            }
            result: list[dict] = []
            n_skipped = 0
            try:
                for d in decisions:
                    tname = d["tool"]
                    intent = d["intent"]
                    if intent == apply_capabilities.INTENT_ATTACH:
                        client.agents.tools.attach(registry[tname], agent_id=agent_id)
                    elif intent == apply_capabilities.INTENT_DETACH:
                        client.agents.tools.detach(before[tname], agent_id=agent_id)
                    action = action_of[intent]
                    if action == "skipped":
                        n_skipped += 1
                    item = {"capability": d["capability"], "tool": tname,
                            "action": action}
                    if d.get("note"):
                        item["note"] = d["note"]
                    result.append(item)
            except Exception as e:
                # Letta has no transaction; a mid-loop failure may leave a
                # partial apply. Re-running converges (already-correct tools
                # skip), so surface a sanitized 500 and let the operator retry.
                logger.warning("capabilities/apply mutation failed (%s)",
                               type(e).__name__)
                return JSONResponse(
                    status_code=500,
                    content={"status": "error", "name": name, "applied": False,
                             "detail": "capability apply failed partway; re-run "
                                       "to converge"})

            # After-count (best-effort; the mutation already succeeded).
            try:
                after = len({getattr(t, "name", None)
                             for t in _dedupe_tools(agent_id)})
            except Exception:
                after = None

            return JSONResponse(
                status_code=200,
                content={
                    "status": "ok", "name": name, "applied": True,
                    "mode": "live", "snapshot_id": snapshot_id,
                    "result": result,
                    "summary": {
                        "unique_tools_before": counts["before"],
                        "attached": counts["attach"],
                        "detached": counts["detach"],
                        "skipped": n_skipped,
                        "warnings": counts["warnings"],
                        "unique_tools_after": after,
                    },
                    "message": "Capabilities applied.",
                })

        # CONC-B: gates ran lock-free in _prep; the manifest persist + classify
        # + live attach/detach + read-back run under the in-process lock +
        # cross-process turn lease (default hold_lease=True — in-process Letta
        # mutations, not a subprocess). This ADDS both guards where capability
        # apply previously had NONE (parity with its _tool_op siblings); the
        # persist moved under the guard in FIXW5 (deep-scan BUG-16) so a busy
        # 409 leaves the manifest untouched.
        prepared = await asyncio.to_thread(_prep)
        if isinstance(prepared, JSONResponse):
            return prepared
        agent_id = prepared["agent_id"]

        def _run() -> JSONResponse:
            # A plain callable: _guarded_mutation runs it on the owned job's
            # thread, under the lock + lease that job holds (I1).
            return _mutate(prepared)

        resp = await _guarded_mutation(name, agent_id, "capability-apply", _run)
        # OBS-g: a capability apply changes the being's tool set, which the
        # generated 90_tools_quickref.md describes — the INN-06 FIFTH kit-visible
        # mutation (its four siblings — model / tools / context-window /
        # compaction — already hook this). Courtesy-refresh after the guard
        # releases; fail-open, non-200 skips.
        return await _courtesy_orientation_refresh(client, name, agent_id, resp)

    # ── the autonomous-Sessions switch (a Hearth-side permission) ────────────
    # `capabilities.autonomous_sessions` is the manifest flag the Sessions start
    # route (server.py), the Session runner (run_session.py), the Orchestra's
    # arming check (orchestra_router.py) and its day runner (day_runtime.py) all
    # require; the Orchestra also accepts the older `autonomy` flag. It is a
    # PERMISSION the Hearth reads when a Session or a day starts — never a tool
    # — so the capability reconcile above does not act on it (its plan keeps
    # listing it under `not_enforced`, and its apply refuses it as a `desired`
    # key). Before 2026-10-09 nothing wrote it but a hand edit of the manifest;
    # these two routes are its one writer and its read-back.
    _SESSIONS_FLAG = "autonomous_sessions"
    _SESSIONS_LEGACY_FLAG = "autonomy"   # read by the Orchestra only; never written here

    def _sessions_switch_gate(name: str) -> dict:
        """_resolve + the lifecycle gate /capabilities/plan and /capabilities/
        apply use (purpose in {prepared_home, probe}, lifecycle active; for a
        probe, from the authoritative probe manifest) — with NO Letta call: this
        flag needs no live agent. Raises 400 / 404 from _resolve."""
        agent_id, kind, manifest = _resolve(name)
        if manifest.get("status") == "probe":
            kind = "probe"
        gov = _derive_governance(manifest_status=manifest.get("status"),
                                 is_probe=(kind == "probe"))
        purpose_profile = gov["purpose_profile"]
        lifecycle_state = gov["lifecycle_state"]
        if kind == "probe":
            pm = _probe_manifest(name) or {}
            lifecycle_state = _derive_governance(
                manifest_status=pm.get("status"), is_probe=True,
            )["lifecycle_state"]
        blocking: list[str] = []
        if purpose_profile not in ("prepared_home", "probe"):
            blocking.append(
                f"purpose_profile {purpose_profile!r} is not eligible")
        if lifecycle_state != "active":
            blocking.append(
                f"lifecycle_state {lifecycle_state!r} is not 'active'")
        return {"agent_id": agent_id, "kind": kind,
                "purpose_profile": purpose_profile,
                "lifecycle_state": lifecycle_state, "blocking": blocking}

    def _sessions_flags(name: str) -> tuple[bool, bool]:
        """(the switch, the older `autonomy` flag) — a FRESH read of the
        beings-root manifest through being_config.capability, the same call
        every gate makes, so the read-back is what a start would see."""
        return (being_config.capability(name, _SESSIONS_FLAG, default=False),
                being_config.capability(name, _SESSIONS_LEGACY_FLAG,
                                        default=False))

    @router.get("/agents/{name}/autonomous-sessions/state")
    async def autonomous_sessions_state(name: str) -> dict:
        """Read-only: may Sessions and Orchestra days be started for this home?

        `enabled` is `capabilities.autonomous_sessions` exactly as the gates
        read it. `legacy_autonomy_flag` reports the older `capabilities.autonomy`
        key, which the Orchestra (not Sessions) also accepts — so an OFF switch
        beside a true legacy flag is shown as what it is, never as a plain OFF.
        Eligibility is the capability routes' lifecycle gate. Manifest read
        only: no Letta call, no write. Names and booleans — never an agent id."""
        _safe_name(name)

        def _work() -> dict:
            gate = _sessions_switch_gate(name)            # 400 / 404
            blocking = list(gate["blocking"])
            try:
                enabled, legacy = _sessions_flags(name)
            except (FileNotFoundError, ValueError):
                # Resolved through a probe manifest alone: there is no home
                # manifest for a start to read, so the flag cannot be set.
                enabled, legacy = False, False
                blocking.append("the home's settings file could not be read")
            return {
                "name": name,
                "kind": gate["kind"],
                "purpose_profile": gate["purpose_profile"],
                "lifecycle_state": gate["lifecycle_state"],
                "enabled": enabled,
                "legacy_autonomy_flag": legacy,
                "eligible_for_live_apply": not blocking,
                "blocking_reasons": blocking,
            }

        return await asyncio.to_thread(_work)

    @router.post("/agents/{name}/autonomous-sessions/apply")
    async def autonomous_sessions_apply(
        name: str, req: AutonomousSessionsApplyRequest
    ) -> JSONResponse:
        """The Steward's switch for autonomous Sessions: persist
        `capabilities.autonomous_sessions` true/false in the home's manifest and
        read it back. ON lets the Steward start Sessions and Orchestra days for
        this home; OFF refuses the next start.

        It ATTACHES NO TOOL AND TOUCHES NO LETTA STATE — no Letta call of any
        kind, no block, no agent setting, no snapshot (there is no agent state
        here for one to preserve). One manifest key is written, through
        being_config.set_capability (the per-manifest lock, atomic write and
        read-back every capability write uses); every other key is preserved.

        The same gated shape as /capabilities/apply, minus the parts that exist
        only for its tool reconcile:
          1. _safe_name + name confirmation (confirm_name == name;
             the page uses a plain window.confirm)                      -> 400
          2. the lifecycle gate: purpose in {prepared_home, probe},
             lifecycle active                                           -> 422
          3. the write + read-back under the in-process per-agent lock AND the
             cross-process turn lease (_guarded_mutation, holder
             "autonomous-sessions-apply"): a being that is mid-turn — in the
             Lounge, Telegram, a Session, an Orchestra day or a Hands run — is
             a 409 with the manifest byte-unchanged                      -> 409

        A Session or day ALREADY RUNNING is never interrupted by OFF. The flag
        is read only when one starts (the start route, the runner's gate, the
        day runner's first lines); this route writes no stop request, signals no
        process and touches no Session or Orchestra file. While a turn of that
        Session or day is in flight the being is busy, so the switch answers the
        409 above and changes nothing; between turns the write lands and the
        Session or day runs on to its own end. Only the NEXT start is refused.
        Stopping a running one is the Sessions page's Stop / the Orchestra
        console's job.

        Asking for the position it is already in is a 200 with changed:false
        and no write. The older `capabilities.autonomy` flag (Orchestra only) is
        reported in `legacy_autonomy_flag` and never rewritten.

          200 applied; 400 bad name / failed confirm; 404 unknown;
          409 busy; 422 refused (lifecycle, or an unchanged flag was verified
          after a failed write); 500 unconfirmed (applied:null, sanitized).
        Names and booleans only — never an agent id."""
        _safe_name(name)                              # 400 on a bad / path-y name
        if req.confirm_name != name:
            raise HTTPException(
                status_code=400,
                detail=f"confirmation failed: send confirm_name={name!r}")
        want = bool(req.enabled)

        def _refuse(reason: str) -> JSONResponse:
            return JSONResponse(
                status_code=422,
                content={"status": "refused", "name": name,
                         "applied": False, "detail": reason})

        def _prep():
            gate = _sessions_switch_gate(name)            # 400 / 404
            if gate["blocking"]:
                return _refuse(gate["blocking"][0])
            return {"agent_id": gate["agent_id"]}

        def _mutate() -> JSONResponse:
            # Runs under the in-process lock + cross-process lease held by
            # _guarded_mutation, so a busy 409 leaves the manifest untouched.
            # Fresh read first: `changed` is the truth, and a position already
            # held is not rewritten (a home that never carried the key gains
            # none from an OFF).
            write_entered = False

            def _unconfirmed() -> JSONResponse:
                return JSONResponse(
                    status_code=500,
                    content={"status": "unconfirmed", "name": name,
                             "applied": None,
                             "detail": ("the Autonomous sessions setting could "
                                        "not be confirmed — read the switch "
                                        "again before retrying")})

            try:
                before, _ = _sessions_flags(name)
                if before != want:
                    write_entered = True
                    being_config.set_capability(name, _SESSIONS_FLAG, want)
                after, legacy = _sessions_flags(name)     # read back from disk
            except (file_lock.LockUnavailable, FileNotFoundError,
                    ValueError, OSError) as e:
                logger.warning("autonomous-sessions apply manifest write "
                               "failed (%s)", type(e).__name__)
                if write_entered:
                    # The setter verifies AFTER atomic replacement. Only a
                    # fresh successful read can establish an unchanged flag.
                    try:
                        current, _ = _sessions_flags(name)
                    except Exception:
                        return _unconfirmed()
                    if current != before:
                        return _unconfirmed()
                return _refuse("could not save the Autonomous sessions setting")
            except Exception as e:
                logger.warning("autonomous-sessions apply failed (%s)",
                               type(e).__name__)
                return _unconfirmed()
            if after != want:
                return JSONResponse(
                    status_code=500,
                    content={"status": "error", "name": name, "applied": False,
                             "enabled": after,
                             "detail": ("the Autonomous sessions setting did "
                                        "not read back as asked")})
            word = "ON" if after else "OFF"
            changed = before != after
            return JSONResponse(
                status_code=200,
                content={
                    "status": "ok", "name": name, "applied": True,
                    "mode": "live",
                    "enabled": after,
                    "enabled_before": before,
                    "changed": changed,
                    "legacy_autonomy_flag": legacy,
                    "message": (f"Autonomous sessions are {word} for {name}."
                                if changed else
                                f"Autonomous sessions were already {word} "
                                f"for {name}."),
                })

        # Gates ran lock-free in _prep; the write + read-back run under the
        # in-process lock + cross-process turn lease (default hold_lease=True —
        # an in-process write, not a subprocess). No courtesy kit refresh: the
        # generated orientation files describe tools, and this changes none.
        prepared = await asyncio.to_thread(_prep)
        if isinstance(prepared, JSONResponse):
            return prepared

        def _run():
            # _guarded_mutation calls `run` one of two ways. As this file
            # stands it AWAITS it on the event loop. In the owned-job shape
            # (integration review I1, landing beside this route) it calls it
            # PLAINLY on the job's own thread, and an awaitable there would
            # never run. Serve both: off the loop, do the work here; on the
            # loop, hand back the awaitable that does it on a worker thread.
            # Once only the owned-job shape exists this is `return _mutate()`.
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                return _mutate()
            return asyncio.to_thread(_mutate)

        return await _guarded_mutation(name, prepared["agent_id"],
                                       "autonomous-sessions-apply", _run)

    # ── tool-bundle management (post-provision) ──────────────────────────────
    # These sit on the Batch-1 tool_manager engine. catalog is pure; state is a
    # read-only live read that never 503/500s; attach/detach/repair/refresh/
    # ensure-standard are fail-closed and reuse the SAME primitives as capabilities/
    # apply — _resolve + the status:probe correction, _derive_governance (with
    # the probe-manifest lifecycle re-derive), the get_lock mid-turn 409 lock,
    # and _snapshot_gate (verify-only; never forces a snapshot). They add NO new
    # gating primitive and NO typed confirm (bundle ops are reversible).

    @router.get("/agents/{name}/tools/catalog")
    async def tools_catalog(name: str) -> dict:
        """Pure catalog: every bundle's metadata + the concrete per-being tool
        NAMES computed from the being's ident. No Letta call, always 200. No
        ids / source / paths."""
        _safe_name(name)
        ident = tool_manager.compute_ident(name)
        bundles = []
        for entry in tool_manager.catalog_summary():
            meta = tool_manager.TOOL_CATALOG[entry["key"]]
            bundles.append({
                **entry,
                "tools": tool_manager._expected_tool_names(entry["key"], meta, ident),
            })
        return {"name": name, "ident": ident, "bundles": bundles}

    @router.get("/agents/{name}/tools/state")
    async def tools_state(name: str) -> dict:
        """Read-only per-bundle status for one agent (attached / missing /
        partial / available / not_available / always_on). Mirrors GET
        /agents/{name}/tools error handling: a gone/unreachable agent returns
        200 with live_state 'deleted'/'unreachable' and empty state, never
        503/500. Returns labels / statuses / computed NAMES / desired flags —
        never an id."""
        _safe_name(name)

        def _work() -> dict:
            agent_id, kind, manifest = _resolve(name)
            if manifest.get("status") == "probe":
                kind = "probe"
            ident = tool_manager.compute_ident(name)
            try:
                state = tool_manager.read_state(client, name, agent_id, ident)
            except NotFoundError:
                return {"name": name, "kind": kind, "live_state": "deleted",
                        "bundles": [], "counts": {}}
            except (APIConnectionError, APITimeoutError):
                return {"name": name, "kind": kind, "live_state": "unreachable",
                        "bundles": [], "counts": {}}
            except Exception as e:
                logger.warning("tools/state read failed (%s)", type(e).__name__)
                return {"name": name, "kind": kind, "live_state": "unreachable",
                        "bundles": [], "counts": {}}
            return {"name": name, "kind": kind, "live_state": "ok",
                    "bundles": state["bundles"], "counts": state["counts"]}

        return await asyncio.to_thread(_work)

    async def _tool_op(name: str, supplied_snapshot_id, action_label: str,
                       runner, build) -> JSONResponse:
        """Shared gate sequence for the tool mutation routes (gates run
        lock-free in a worker thread; the live engine op under the CONC-D
        lock+lease). runner(agent_id, ident) -> tool_manager result, and
        build(eng, before_count, after) -> the 200 content dict; both run only
        after EVERY gate passes. Fail-closed: a Letta outage / gone agent is a
        422 refusal, never a 500 and never a half-apply. No agent_id / tool id /
        path appears in any response field or log line."""

        def _refuse(reason: str, status_code: int = 422) -> JSONResponse:
            return JSONResponse(
                status_code=status_code,
                content={"status": "refused", "name": name,
                         "applied": False, "detail": reason})

        def _prep():
            agent_id, kind, manifest = _resolve(name)          # 400 / 404
            # Probe-vs-being correction (mirrors capabilities/apply, /config,
            # /diff).
            if manifest.get("status") == "probe":
                kind = "probe"
            ident = tool_manager.compute_ident(name)

            # 1. Live tool state — this is also the live_state probe. Any Letta
            #    failure is a refusal, never a 500, never a half-apply.
            try:
                before = {getattr(t, "name", None)
                          for t in _dedupe_tools(agent_id)}
            except NotFoundError:
                return _refuse("agent not found in Letta (deleted) — cannot apply")
            except (APIConnectionError, APITimeoutError):
                return _refuse("Letta unreachable — cannot apply")
            except Exception as e:
                logger.warning("tools/%s tools.list failed (%s)",
                               action_label, type(e).__name__)
                return _refuse("Letta unreachable — cannot apply")

            # 2. Lifecycle gate (identical logic to capabilities/apply). For a
            #    probe, lifecycle comes from the authoritative probe manifest.
            gov = _derive_governance(manifest_status=manifest.get("status"),
                                     is_probe=(kind == "probe"))
            purpose_profile = gov["purpose_profile"]
            lifecycle_state = gov["lifecycle_state"]
            if kind == "probe":
                pm = _probe_manifest(name) or {}
                lifecycle_state = _derive_governance(
                    manifest_status=pm.get("status"), is_probe=True,
                )["lifecycle_state"]
            if purpose_profile not in ("prepared_home", "probe"):
                return _refuse(f"purpose_profile {purpose_profile!r} is not eligible")
            if lifecycle_state != "active":
                return _refuse(f"lifecycle_state {lifecycle_state!r} is not 'active'")

            # 3. Mid-turn safety (CONC-D): the in-process lock + cross-process
            #    turn lease now wrap ONLY the live engine op, via _guarded_mutation
            #    below (the model_apply / runtime_apply shape). The old standalone
            #    .locked() pre-check was removed to avoid a redundant double check.

            # 4. Snapshot gate (verify-only with the default flag; never forces one).
            snapshot_id, snap_err = _snapshot_gate(
                name, kind, supplied_snapshot_id, probes_root)
            if snap_err is not None:
                return _refuse(snap_err)

            return {"agent_id": agent_id, "ident": ident, "before": before}

        def _mutate(prepared: dict) -> JSONResponse:
            # CONC-D: runs under the in-process lock + cross-process lease held by
            # _guarded_mutation. Only the live engine op (attach/detach loop +
            # manifest persist) + after-count read-back is here; all gates ran
            # lock-free in _prep.
            agent_id = prepared["agent_id"]
            ident = prepared["ident"]
            before = prepared["before"]
            # 5. All gates passed — run the engine op in-process.
            try:
                eng = runner(agent_id, ident)
            except tool_manager.ToolManagerError as e:
                logger.warning("tools/%s engine error (%s)",
                               action_label, type(e).__name__)
                # A stop partway through a bundle is still a change. The
                # engine hands back the tool NAMES that did land; saying
                # "applied: false" over them would be a lie, and the Steward
                # needs to read which ones they were.
                done = list(getattr(e, "applied", []) or [])
                if done:
                    shown = ", ".join(done[:3])
                    more = f" and {len(done) - 3} more" if len(done) > 3 else ""
                    detail = (f"{action_label} stopped partway: {shown}{more} "
                              f"already updated; nothing after that changed")
                else:
                    detail = f"{action_label} failed; re-run to converge"
                return JSONResponse(
                    status_code=500,
                    content={"status": "error", "name": name,
                             "applied": bool(done), "applied_tools": done,
                             "detail": detail})
            except Exception as e:
                # Letta has no transaction; a mid-loop failure may leave a partial
                # apply. Re-running converges (already-correct tools skip).
                logger.warning("tools/%s mutation failed (%s)",
                               action_label, type(e).__name__)
                return JSONResponse(
                    status_code=500,
                    content={"status": "error", "name": name, "applied": False,
                             "detail": f"{action_label} failed partway; re-run to converge"})

            # Defensive: an engine-level refusal (the route already validated
            # manageability for attach/detach/repair, so this is belt-and-braces).
            if isinstance(eng, dict) and eng.get("status") == "refused":
                return _refuse(eng.get("reason", "bundle not manageable here"),
                               status_code=400)

            # After-count (best-effort; the mutation already succeeded).
            try:
                after = len({getattr(t, "name", None)
                             for t in _dedupe_tools(agent_id)})
            except Exception:
                after = None

            return JSONResponse(status_code=200,
                                content=build(eng, len(before), after))

        # CONC-D: gates (incl. the verify-only snapshot gate) ran lock-free in
        # _prep; the live engine op + read-back runs under the in-process lock +
        # cross-process turn lease (default hold_lease=True — in-process Letta
        # mutations, not a subprocess). ONE conversion covers attach / detach /
        # repair / ensure-standard. A _prep refusal JSONResponse returns
        # directly, never touching the guard.
        prepared = await asyncio.to_thread(_prep)
        if isinstance(prepared, JSONResponse):
            return prepared
        agent_id = prepared["agent_id"]

        def _run() -> JSONResponse:
            # A plain callable: _guarded_mutation runs it on the owned job's
            # thread, under the lock + lease that job holds (I1).
            return _mutate(prepared)

        return await _courtesy_orientation_refresh(
            client, name, agent_id,
            await _guarded_mutation(name, agent_id, "tool-op", _run))

    @router.post("/agents/{name}/tools/attach")
    async def tools_attach(name: str, req: ToolBundleRequest) -> JSONResponse:
        """Attach a whole tool bundle, then persist its desired-state flag.
        Refuses unknown / capability-owned / always-on bundles with 400 before
        any Letta call (see _require_manageable_bundle)."""
        _safe_name(name)
        _require_manageable_bundle(req.bundle)

        def _runner(agent_id, ident):
            return tool_manager.attach_bundle(client, agent_id, name, ident, req.bundle)

        def _build(eng, before_count, after):
            names = eng.get("attached", [])
            return {
                "status": "ok", "name": name, "bundle": req.bundle,
                "action": "attach", "applied": True,
                "result": [{"tool": t, "action": "attached"} for t in names],
                "summary": {"attached": len(names), "detached": 0, "repaired": 0,
                            "skipped": 0, "before": before_count, "after": after},
                "manifest_persisted": bool(eng.get("manifest_persisted")),
                "message": f"Attached bundle {req.bundle!r}.",
            }

        return await _tool_op(name, req.snapshot_id, "attach", _runner, _build)

    @router.post("/agents/{name}/tools/detach")
    async def tools_detach(name: str, req: ToolBundleRequest) -> JSONResponse:
        """Detach a bundle's tool rows, then persist its desired-state flag.
        Detach removes ONLY the agent's attachments (the engine never deletes a
        global tool def or any vault content — never the shared CommunitySpace).
        Refuses unknown / capability-owned / always-on bundles with 400."""
        _safe_name(name)
        _require_manageable_bundle(req.bundle)

        def _runner(agent_id, ident):
            return tool_manager.detach_bundle(client, agent_id, name, ident, req.bundle)

        def _build(eng, before_count, after):
            names = eng.get("detached", [])
            return {
                "status": "ok", "name": name, "bundle": req.bundle,
                "action": "detach", "applied": True,
                "result": [{"tool": t, "action": "detached"} for t in names],
                "summary": {"attached": 0, "detached": len(names), "repaired": 0,
                            "skipped": 0, "before": before_count, "after": after},
                "manifest_persisted": bool(eng.get("manifest_persisted")),
                "message": f"Detached bundle {req.bundle!r}.",
            }

        return await _tool_op(name, req.snapshot_id, "detach", _runner, _build)

    @router.post("/agents/{name}/tools/repair")
    async def tools_repair(name: str, req: ToolBundleRequest) -> JSONResponse:
        """Attach ONLY the missing members of a (possibly partial) bundle;
        idempotent. Refuses unknown / capability-owned / always-on bundles."""
        _safe_name(name)
        _require_manageable_bundle(req.bundle)

        def _runner(agent_id, ident):
            return tool_manager.repair_bundle(client, agent_id, name, ident, req.bundle)

        def _build(eng, before_count, after):
            names = eng.get("repaired", [])
            return {
                "status": "ok", "name": name, "bundle": req.bundle,
                "action": "repair", "applied": True,
                "result": [{"tool": t, "action": "attached"} for t in names],
                "summary": {"attached": 0, "detached": 0, "repaired": len(names),
                            "skipped": 0, "before": before_count, "after": after},
                "manifest_persisted": bool(eng.get("manifest_persisted")),
                "message": f"Repaired bundle {req.bundle!r}.",
            }

        return await _tool_op(name, req.snapshot_id, "repair", _runner, _build)

    @router.post("/agents/{name}/tools/refresh")
    async def tools_refresh(name: str, req: ToolBundleRequest) -> JSONResponse:
        """Re-render the bundle members this being ALREADY holds, so an edited
        registrar reaches it without a hand detach/re-attach (I-6). Distinct
        from repair on purpose: repair attaches what is missing and rewrites
        nothing; refresh rewrites what is there and attaches nothing.

        Same gate stack as repair (_tool_op: resolve + probe correction,
        lifecycle, the CONC-D lock + turn lease around the engine op, the
        verify-only snapshot gate, and the post-mutation orientation-kit
        courtesy refresh) and the same 400 refusals. The four lists it returns
        are computed tool NAMES and counts — never an id."""
        _safe_name(name)
        _require_manageable_bundle(req.bundle)

        def _runner(agent_id, ident):
            return tool_manager.refresh_bundle(client, agent_id, name, ident,
                                               req.bundle)

        def _build(eng, before_count, after):
            refreshed = eng.get("refreshed", [])
            unchanged = eng.get("unchanged", [])
            missing = eng.get("missing", [])
            collisions = eng.get("collisions", [])
            message = f"Refreshed bundle {req.bundle!r}."
            if collisions:
                # The operator must hear this: those tools are registered to
                # another being and were not rewritten.
                message = (f"Refreshed bundle {req.bundle!r}; "
                           f"{len(collisions)} tool(s) left alone because "
                           f"they belong to another being.")
            return {
                "status": "ok", "name": name, "bundle": req.bundle,
                "action": "refresh", "applied": True,
                "result": [{"tool": t, "action": "refreshed"} for t in refreshed],
                "refreshed": refreshed, "unchanged": unchanged,
                "missing": missing, "collisions": collisions,
                "summary": {"attached": 0, "detached": 0, "repaired": 0,
                            "refreshed": len(refreshed),
                            "unchanged": len(unchanged),
                            "missing": len(missing),
                            "collisions": len(collisions),
                            "skipped": len(unchanged) + len(missing) + len(collisions),
                            "before": before_count, "after": after},
                # Refresh changes no desired state, so no manifest flag moves.
                "manifest_persisted": False,
                "message": message,
            }

        return await _tool_op(name, req.snapshot_id, "refresh", _runner, _build)

    @router.post("/agents/{name}/tools/ensure-standard")
    async def tools_ensure_standard(name: str, req: ToolEnsureStandardRequest) -> JSONResponse:
        """Bring the standard living-tool set up to attached. Capability-owned
        bundles (lattice) are reported as deferred, not written here."""
        _safe_name(name)

        def _runner(agent_id, ident):
            return tool_manager.ensure_standard(client, agent_id, name, ident)

        def _build(eng, before_count, after):
            flat: list[dict] = []
            bundles_summary: list[dict] = []
            attached_total = 0
            skipped = 0
            for r in eng.get("results", []):
                st = r.get("status")
                cnt = r.get("count", 0)
                bundles_summary.append(
                    {"bundle": r.get("key"), "status": st, "count": cnt})
                if st == "attached":
                    for t in r.get("attached", []):
                        flat.append({"tool": t, "action": "attached"})
                    attached_total += cnt
                else:  # already_attached, deferred, skipped
                    skipped += 1
            return {
                "status": "ok", "name": name, "bundle": None,
                "action": "ensure-standard", "applied": True,
                "result": flat,
                "summary": {"attached": attached_total, "detached": 0,
                            "repaired": 0, "skipped": skipped,
                            "before": before_count, "after": after},
                "bundles": bundles_summary,
                "message": "Standard tool set ensured.",
            }

        return await _tool_op(name, req.snapshot_id, "ensure-standard", _runner,
                              _build)

    # ── Sleeptime (WS5) — mirrors the /tools family: name-resolved, gated,
    #    labels/counts/booleans only (never an agent id, block id, or block
    #    value). The identity floor is enforced by the ENGINE; these routes never
    #    offer a path that attaches persona/self_state/threads and never accept a
    #    raw block list — only a NAMED profile. ─────────────────────────────────

    @router.get("/agents/{name}/sleeptime/catalog")
    async def sleeptime_catalog(name: str) -> dict:
        """Pure sleeptime catalog: per-profile metadata (profile / enabled /
        frequency / allowed_blocks / active) PLUS the protected identity floor
        and the active-profile allow-list. No Letta call, always 200. No ids /
        block values — this is what lets the UI render the profile choices and
        the 'these blocks can never be attached' floor."""
        _safe_name(name)
        return {
            "name": name,
            "profiles": sleeptime_manager.catalog_summary(),
            "protected_blocks": sorted(sleeptime_manager.PROTECTED_SLEEPTIME_BLOCKS),
            "active_profiles": sorted(sleeptime_manager.ACTIVE_PROFILES),
        }

    @router.get("/agents/{name}/sleeptime/state")
    async def sleeptime_state(name: str) -> dict:
        """Read-only sleeptime state for one agent. FAIL-SOFT like tools_state: a
        deleted/unreachable agent returns 200 with empty state + live_state
        'deleted'/'unreachable', never 503/500. Labels / booleans only — never an
        agent id, block id, or block value."""
        _safe_name(name)

        def _work() -> dict:
            agent_id, kind, manifest = _resolve(name)
            if manifest.get("status") == "probe":
                kind = "probe"
            current_profile = _current_sleeptime_profile(name)
            base = {
                "name": name, "kind": kind, "current_profile": current_profile,
                "current_focus": _current_sleeptime_focus(name),
                "current_frequency": _current_sleeptime_frequency(name),
                "protected_blocks": sorted(sleeptime_manager.PROTECTED_SLEEPTIME_BLOCKS),
            }
            empty = {**base, "enabled": False, "frequency": None,
                     "sleeptime_attached_labels": [], "group_exists": False,
                     "fence_ok": False, "worker_model": None}
            # Liveness probe (read_state swallows Letta errors, so detect
            # deleted/unreachable explicitly, mirroring tools_state).
            _, live = _retrieve(agent_id)
            if live != "ok":
                return {**empty, "live_state": live}
            try:
                st = sleeptime_manager.read_state(client, agent_id)
            except Exception as e:
                logger.warning("sleeptime/state read failed (%s)", type(e).__name__)
                return {**empty, "live_state": "unreachable"}
            labels = st.get("sleeptime_attached_labels", [])
            enabled = bool(st.get("enabled"))
            return {**base, "live_state": "ok", "enabled": enabled,
                    "frequency": st.get("frequency"),
                    "sleeptime_attached_labels": labels,
                    "group_exists": enabled,
                    # O3-06: the model the worker is on now (a handle only).
                    "worker_model": st.get("worker_model"),
                    "fence_ok": _fence_ok(current_profile, labels)}

        return await asyncio.to_thread(_work)

    @router.get("/agents/{name}/hands/state")
    async def hands_state(name: str) -> dict:
        """Read-only Hands readiness/state for one entity. `hands_state` is
        EXACTLY one of 'Hands unavailable' | 'Hands ready' | 'Hands active'.

        Hands is the caged action surface, NOT a Letta tool bundle — this route
        deliberately reports filesystem/proxy readiness + run state only. It
        makes NO Letta call and NO mutation (stale runs are surfaced via a note,
        never repaired here). Metadata only: never an agent id, command argv,
        task text, or stdout/stderr content."""
        _safe_name(name)

        def _work() -> dict:
            agent_id, kind, manifest = _resolve(name)   # 400 / 404; id unused
            if manifest.get("status") == "probe":
                kind = "probe"

            enabled, enabled_source = hands_enabled(manifest)

            # Lifecycle eligibility — same governance gate the mutation routes
            # use (active + purpose in {prepared_home, probe}).
            gov = _derive_governance(manifest_status=manifest.get("status"),
                                     is_probe=(kind == "probe"))
            lifecycle_state = gov["lifecycle_state"]
            if kind == "probe":
                pm = _probe_manifest(name) or {}
                lifecycle_state = _derive_governance(
                    manifest_status=pm.get("status"), is_probe=True,
                )["lifecycle_state"]
            eligible = (gov["purpose_profile"] in ("prepared_home", "probe")
                        and lifecycle_state == "active")

            preflight = hands_preflight(name, beings_root)
            pf_ok = hands_preflight_ok(preflight)
            room_readiness = hands_room_readiness(name, beings_root)

            control = read_hands_control(name, beings_root)
            active = hands_active_from_control(control)
            stale = hands_is_stale(control)

            state = hands_steward_state(
                enabled=enabled, eligible=eligible,
                preflight_ok=pf_ok, active=active,
            )

            notes: list[str] = []
            if stale:
                notes.append(
                    "Previous Hands run did not record completion; "
                    "reporting inactive.")
            # Missing home rooms are a NOTE, never a blocker — the cage
            # auto-creates them and "Prepare home surfaces" can pre-make them.
            if room_readiness["missing_rooms"]:
                notes.append("Some home surfaces are not prepared yet.")
            if state == HANDS_STATE_UNAVAILABLE and not enabled:
                notes.append("Hands is disabled for this entity.")

            active_run = {
                "active": active,
                "run_id": control.get("run_id") if active else None,
                "started_at": control.get("started_at") if active else None,
                "status": control.get("status") if active else None,
            }
            from hands_cage import budget_surface
            reason, note = budget_surface(
                control.get("termination_reason") if control else None)
            if control:
                last_run = {
                    "run_id": control.get("run_id"),
                    "status": "stale" if stale else control.get("status"),
                    "started_at": control.get("started_at"),
                    "ended_at": control.get("ended_at"),
                    "return_code": control.get("return_code"),
                    # N7: the turns Letta accepted for the run (null =
                    # unknown); a status of `no_turn` is a run that took none.
                    "turns": control.get("turns"),
                    # A known budget code and its fixed sentence only.
                    "termination_reason": reason,
                    "termination_note": note,
                }
            else:
                last_run = {
                    "run_id": None, "status": None, "started_at": None,
                    "ended_at": None, "return_code": None, "turns": None,
                    "termination_reason": None, "termination_note": None,
                }

            return {
                "name": name,
                "kind": kind,
                "hands_state": state,
                "enabled": enabled,
                "enabled_source": enabled_source,
                "eligible": eligible,
                "lifecycle_state": lifecycle_state,
                "preflight": preflight,
                "room_readiness": room_readiness,
                "active_run": active_run,
                "last_run": last_run,
                "notes": notes,
            }

        return await asyncio.to_thread(_work)

    @router.post("/agents/{name}/hands/enable")
    async def hands_enable(name: str, req: HandsEnableRequest) -> dict:
        """Toggle Hands on/off for one entity (default-ON manifest state). ON
        removes any explicit `hands.enabled: false` (back to the default-on
        state); OFF writes `hands: {enabled: false}`. Manifest-only, additive,
        reversible, low blast radius — NO Letta call, NO tool bundle, NO block,
        NO snapshot/typed-confirm ceremony. Metadata only: never an agent id or
        any other secret. The write is atomic (temp file + os.replace)."""
        _safe_name(name)

        def _work() -> dict:
            _agent_id, kind, _manifest = _resolve(name)   # 400 / 404; id unused
            # The authoritative manifest path: a probe's lives under probes_root,
            # a being's under beings_root (mirrors _resolve's resolution order).
            root = probes_root if kind == "probe" else beings_root

            # GPT-NEW-005: locked read-modify-write so a concurrent manifest writer
            # can't drop the hands change (and vice-versa). Not fail-soft — this
            # route's whole job is the write, so a failure is a 500.
            def _mut(data):
                block = data.get("hands")
                if not isinstance(block, dict):
                    block = {}
                if req.enabled:
                    # Default-ON: drop the explicit disable; remove an empty block
                    # entirely so the manifest stays clean.
                    block.pop("enabled", None)
                    if block:
                        data["hands"] = block
                    else:
                        data.pop("hands", None)
                else:
                    block["enabled"] = False
                    data["hands"] = block
            try:
                written = being_config.mutate_manifest(name, _mut, root=root)
            except (FileNotFoundError, ValueError, KeyError, OSError,
                    RuntimeError) as e:
                raise HTTPException(
                    status_code=500,
                    detail=f"manifest write failed: {type(e).__name__}")

            enabled, source = hands_enabled(written)
            return {"name": name, "kind": kind,
                    "enabled": enabled, "enabled_source": source}

        return await asyncio.to_thread(_work)

    @router.post("/agents/{name}/hands/prepare")
    async def hands_prepare(name: str) -> dict:
        """Create only the MISSING home rooms (Chamber/Lattice/Memory) for one
        entity, using Hearth's room ownership/mode convention. Filesystem only:
        NO Letta call, NO tool bundle, NO block, NO DB, NO files inside the
        rooms. Idempotent. Metadata only — never an agent id or any secret."""
        _safe_name(name)

        def _work() -> dict:
            _resolve(name)   # 400 / 404 — only act on a known Hearth entity
            result = hands_prepare_rooms(name, beings_root)
            return {"name": name, **result}

        return await asyncio.to_thread(_work)

    async def _sleeptime_op(name: str, supplied_snapshot_id, action_label: str,
                            runner, build, *, snapshot_gate: bool) -> JSONResponse:
        """Shared gate sequence for the sleeptime mutation routes (gates run
        lock-free in a worker thread; the live engine cascade under the CONC-D
        lock+lease). Mirrors _tool_op's gate ORDER — resolve -> probe/being
        correction -> live-state probe -> lifecycle gate -> (optional)
        verify-only snapshot gate -> engine op — but is engine-agnostic (NOT
        the tool-count builder). runner(agent_id) -> sleeptime_manager result;
        build(eng, agent_id) -> the 200 content dict. Fail-closed: a Letta
        outage / gone agent is a 422 refusal, never a 500, never a half-apply.
        No agent_id / block id / block value appears in any response field or
        log line.

        Stream J (R04): runner(agent_id, hold) gets the being's unfinished-setup
        record (sleeptime_manager.SetupHold). When one is already pending the
        lease is taken past the pause it causes, and anything else unresolved
        for the being refuses the op (busy)."""

        def _refuse(reason: str, status_code: int = 422) -> JSONResponse:
            return JSONResponse(
                status_code=status_code,
                content={"status": "refused", "name": name,
                         "applied": False, "detail": reason})

        def _setup_unknown():
            """A worker may exist, or may still appear (R04). The being stays
            paused by its record; Repair (or the next apply) reads Letta and
            fences an existing worker or proves there is none — it never makes
            a second one. Re-applying is therefore safe, and is the way on."""
            return JSONResponse(
                status_code=500,
                content={"status": "error", "name": name,
                         "applied": None, "outcome": "unknown",
                         "detail": "We could not tell whether the sleeptime "
                                   "worker was set up, so one may already "
                                   "exist. This being is paused until that is "
                                   "settled. Press Repair; it never makes a "
                                   "second worker."})

        def _block_landing():
            """A block attach to the being whose answer never came may still
            land in Letta, and Letta hands that block to the worker. The
            being stays paused; Repair settles it once the block shows on
            the worker or Letta has restarted since."""
            return JSONResponse(
                status_code=500,
                content={"status": "error", "name": name,
                         "applied": None, "outcome": "unknown",
                         "detail": sleeptime_manager.BLOCK_ADD_WORDS["landing"]})

        def _lost_enable_answer(exc):
            """Turning sleeptime on IS the create of the worker (one attempt
            only). When its answer was lost, or Letta answered with a server
            error, a worker may already exist: never say it did not happen.
            The engine re-reads Letta itself after a lost create (and holds the
            setup unknown when it sees none); this covers a lost answer that
            still escaped. A refused connection, a definite 4xx and any failure
            after the update returned keep their own words. Disable is a flag
            clear and safe to repeat, so it keeps its words."""
            if action_label == "disable" or not write_outcome_unknown(exc):
                return None
            try:
                if not hold.pending():
                    return JSONResponse(
                        status_code=500,
                        content={"status": "error", "name": name,
                                 "applied": False,
                                 "detail": "The sleeptime worker was not set up. "
                                           "This being is not paused. No worker "
                                           "was made."})
            except Exception:
                pass
            return _setup_unknown()

        def _partway():
            detail = f"{action_label} failed partway; re-run to converge"
            try:
                if hold.pending():
                    finisher = "Disable" if action_label == "disable" else "Repair"
                    detail = (f"{action_label} failed partway. This being is "
                              f"paused until {finisher} finishes it.")
            except Exception:
                pass
            return JSONResponse(
                status_code=500,
                content={"status": "error", "name": name, "applied": False,
                         "detail": detail})

        def _prep():
            agent_id, kind, manifest = _resolve(name)          # 400 / 404
            if manifest.get("status") == "probe":
                kind = "probe"

            # 1. Live-state probe (also the deleted/unreachable check).
            _, live = _retrieve(agent_id)
            if live == "deleted":
                return _refuse("agent not found in Letta (deleted) — cannot apply")
            if live != "ok":
                return _refuse("Letta unreachable — cannot apply")

            # 2. Lifecycle gate (identical logic to _tool_op / capabilities/apply).
            gov = _derive_governance(manifest_status=manifest.get("status"),
                                     is_probe=(kind == "probe"))
            purpose_profile = gov["purpose_profile"]
            lifecycle_state = gov["lifecycle_state"]
            if kind == "probe":
                pm = _probe_manifest(name) or {}
                lifecycle_state = _derive_governance(
                    manifest_status=pm.get("status"), is_probe=True,
                )["lifecycle_state"]
            if purpose_profile not in ("prepared_home", "probe"):
                return _refuse(f"purpose_profile {purpose_profile!r} is not eligible")
            if lifecycle_state != "active":
                return _refuse(f"lifecycle_state {lifecycle_state!r} is not 'active'")

            # 3. Mid-turn safety (CONC-D): the in-process lock + cross-process
            #    turn lease now wrap ONLY the live engine cascade, via
            #    _guarded_mutation below (the model_apply / runtime_apply shape).
            #    The old standalone .locked() pre-check was removed to avoid a
            #    redundant double check.

            # 4. Snapshot gate (verify-only with the default flag; never forces one).
            #    disable skips it (clears the enable flag only; reversible).
            if snapshot_gate:
                _, snap_err = _snapshot_gate(
                    name, kind, supplied_snapshot_id, probes_root)
                if snap_err is not None:
                    return _refuse(snap_err)

            # 5. An unfinished Sleeptime setup (R04) pauses the being; this op
            #    settles it, so it alone takes the lease past that pause.
            try:
                held = bool(hold.pending())
            except Exception:
                return _refuse("could not read this being's unfinished "
                               "changes — cannot apply")
            return {"agent_id": agent_id, "held": held}

        def _mutate(prepared: dict) -> JSONResponse:
            # CONC-D: runs under the in-process lock + cross-process lease held by
            # _guarded_mutation. The ENTIRE engine cascade (multiple REST calls —
            # group / worker / attachment writes) is live mutation and belongs
            # under the guard, as does the builder's manifest persist + read
            # shape; all gates ran lock-free in _prep.
            agent_id = prepared["agent_id"]
            # Past the pause only for our own record: a lost turn or an
            # interrupted Hands change keeps the being busy.
            if prepared.get("held"):
                try:
                    others = hold.others()
                except Exception:
                    others = True
                if others:
                    return _pending_change_409(name)
            # 6. All gates passed — run the engine op fail-closed.
            try:
                eng = runner(agent_id, hold)
            except sleeptime_manager.SleeptimeValidationError as e:
                # A PRE-mutation guard failed (bad/empty profile targets, etc.):
                # NOTHING changed — a clean 422 refusal (BUG-22).
                logger.warning("sleeptime/%s validation refusal (%s)",
                               action_label, type(e).__name__)
                needs = getattr(e, "needs_ack", None)
                if needs:
                    # O3-06: a new worker on a local model, not confirmed.
                    # Apply's page asks the Steward and sends again; Repair
                    # never asks, so its words say where the question is.
                    words = str(e)
                    if action_label != "apply":
                        words += (" Use Apply to switch Sleeptime on: it asks "
                                  "you first.")
                    return JSONResponse(status_code=422, content={
                        "status": "refused", "name": name, "applied": False,
                        "detail": words, "needs_ack": needs,
                        "worker_model": getattr(e, "worker_model", None)})
                return _refuse(f"{action_label} refused: {e}")
            except (APIConnectionError, APITimeoutError, NotFoundError) as e:
                logger.warning("sleeptime/%s Letta error (%s)",
                               action_label, type(e).__name__)
                lost = _lost_enable_answer(e)
                if lost is not None:
                    return lost
                return _refuse("Letta unreachable or agent gone — cannot apply")
            except sleeptime_manager.SleeptimeBusy as e:
                # Item 2b: the worker is running (or its runs could not be
                # seen). New turns were already stopped by the lease; nothing
                # was touched, so this is a plain busy refusal.
                logger.warning("sleeptime/%s refused: worker %s",
                               action_label,
                               "not visible" if e.unknown else "running")
                detail = ("Letta did not show whether Sleeptime's worker is "
                          "running, so nothing was changed. Try again in a "
                          "minute." if e.unknown else
                          "Sleeptime's worker is running right now, so nothing "
                          "was changed. Try again in a minute.")
                return JSONResponse(
                    status_code=409,
                    content={"status": "refused", "name": name,
                             "applied": False, "detail": detail})
            except sleeptime_manager.SleeptimeSetupPending as e:
                # R04: a worker may exist or may still appear; the record
                # stays and the being stays paused until Repair settles it.
                logger.warning("sleeptime/%s setup unknown (%s)",
                               action_label, type(e).__name__)
                if getattr(e, "block_add", False):
                    return _block_landing()
                return _setup_unknown()
            except sleeptime_manager.SleeptimeTornDown as e:
                # R05: a failure after the worker existed ended in a VERIFIED
                # teardown — Sleeptime is off, the being's blocks are kept.
                logger.warning("sleeptime/%s failed and was switched off (%s)",
                               action_label, type(e).__name__)
                return JSONResponse(
                    status_code=500,
                    content={"status": "error", "name": name, "applied": False,
                             "safe_state": "off",
                             "detail": "Sleeptime could not be set up safely, "
                                       "so it was switched off and its worker "
                                       "removed (checked). The being's memory "
                                       "is kept. Apply again once the cause "
                                       "is fixed."})
            except sleeptime_manager.SleeptimeUnsafe as e:
                # R05: neither fenced nor off could be verified; the record
                # keeps the being paused until Repair or Disable proves one.
                logger.warning("sleeptime/%s left unverified (%s)",
                               action_label, type(e).__name__)
                return JSONResponse(
                    status_code=500,
                    content={"status": "error", "name": name, "applied": None,
                             "outcome": "unknown", "safe_state": "unknown",
                             "detail": "Sleeptime failed, and switching it off "
                                       "could not be confirmed. This being is "
                                       "paused. Press Repair, or Disable."})
            except sleeptime_manager.SleeptimeError as e:
                # A MID-CASCADE failure (a block/group/cadence write already
                # landed): a PARTIAL apply, NOT a refusal — the honest shape is
                # "failed partway" so the Steward re-runs to converge (BUG-22).
                logger.warning("sleeptime/%s failed partway (%s)",
                               action_label, type(e).__name__)
                return _partway()
            except Exception as e:
                logger.warning("sleeptime/%s mutation failed (%s)",
                               action_label, type(e).__name__)
                lost = _lost_enable_answer(e)
                if lost is not None:
                    return lost
                return _partway()

            return JSONResponse(status_code=200, content=build(eng, agent_id))

        # CONC-D: gates (incl. the optional verify-only snapshot gate) ran
        # lock-free in _prep; the live engine cascade + build runs under the
        # in-process lock + cross-process turn lease (default hold_lease=True —
        # in-process Letta mutations, not a subprocess; precedent: being-delete
        # holds its lease across the whole destructive cascade). ONE conversion
        # covers apply / disable / repair. A _prep refusal JSONResponse returns
        # directly, never touching the guard.
        hold = sleeptime_manager.SetupHold(name)
        prepared = await asyncio.to_thread(_prep)
        if isinstance(prepared, JSONResponse):
            return prepared
        agent_id = prepared["agent_id"]

        def _run() -> JSONResponse:
            # A plain callable: _guarded_mutation runs it on the owned job's
            # thread, under the lock + lease that job holds (I1).
            return _mutate(prepared)

        return await _guarded_mutation(name, agent_id, "sleeptime-op", _run,
                                       allow_unresolved=prepared["held"])

    @router.post("/agents/{name}/sleeptime/apply")
    async def sleeptime_apply(name: str, req: SleeptimeApplyRequest) -> JSONResponse:
        """Enable + fence sleeptime under a NAMED profile. The route never
        accepts a raw block list — only a profile name — so persona/self_state/
        threads can never be offered as targets (the engine also strips them by
        mechanism). Profile is validated BEFORE any Letta call: unknown -> 400; a
        profile defined but not active in v0 (working_context) -> 400, so it can
        never be accidentally enabled."""
        _safe_name(name)
        profile = req.profile
        if profile not in sleeptime_manager.SLEEPTIME_PROFILES:
            raise HTTPException(status_code=400,
                                detail=f"unknown sleeptime profile: {profile!r}")
        if profile not in sleeptime_manager.ACTIVE_PROFILES:
            raise HTTPException(
                status_code=400,
                detail=(f"profile {profile!r} is defined but not active in v0 "
                        f"(active: {sorted(sleeptime_manager.ACTIVE_PROFILES)})"))
        if req.frequency is not None and not sleeptime_manager.valid_frequency(req.frequency):
            raise HTTPException(status_code=400, detail=(
                f"frequency out of range [{sleeptime_manager.SLEEPTIME_FREQ_MIN},"
                f"{sleeptime_manager.SLEEPTIME_FREQ_MAX}]"))
        if not sleeptime_manager.focus_within_bounds(req.focus):
            raise HTTPException(status_code=422, detail=(
                f"focus too long (max {sleeptime_manager.SLEEPTIME_FOCUS_MAX} chars)"))

        def _runner(agent_id, hold):
            return sleeptime_manager.enable_sleeptime(
                client, agent_id, profile, focus=req.focus, frequency=req.frequency,
                hold=hold, ack_local_worker=req.ack_local_worker)

        def _build(eng, agent_id):
            labels = eng.get("sleeptime_attached_labels", [])
            persisted = _persist_sleeptime_profile(
                name, profile, focus=req.focus, frequency=req.frequency)
            # O3-06: the Steward confirmed this profile's local worker model
            # and Sleeptime is on — keep that for Repair to re-use.
            spec_model = sleeptime_manager.profile_spec(profile)["model"]
            if req.ack_local_worker and eng.get("enabled") \
                    and sleeptime_manager.model_is_local_body(spec_model):
                _record_local_worker_ack(name, spec_model)
            return {
                "status": "ok", "name": name, "profile": profile, "applied": True,
                "enabled": bool(eng.get("enabled")),
                "frequency": eng.get("frequency"),
                "attached_labels": labels,
                "worker_model": eng.get("worker_model"),   # O3-06 (proved)
                "fence_ok": _fence_ok(profile, labels),
                "view_refreshed": eng.get("view_refreshed"),
                # R05: the worker's stored view was read back and checked.
                "view_verified": eng.get("view_verified") is True,
                "safe_state": ("fenced" if eng.get("enabled") else "off"),
                "manifest_persisted": persisted,
            }

        return await _sleeptime_op(name, req.snapshot_id, "apply", _runner,
                                   _build, snapshot_gate=True)

    @router.post("/agents/{name}/sleeptime/disable")
    async def sleeptime_disable(name: str, req: SleeptimeSnapshotRequest) -> JSONResponse:
        """Turn sleeptime OFF (clears the enable flag; reversible). Lifecycle +
        mid-turn-lock gated; the snapshot gate is SKIPPED (disable only clears
        the flag). Persists profile 'off' to the manifest (best-effort) so
        current_profile stays coherent. Returns the post read_state shape
        (enabled false)."""
        _safe_name(name)

        def _runner(agent_id, hold):
            # Always the engine's recorded off path (review, Sol MEDIUM 3):
            # the record names the worker before anything is torn down, so a
            # teardown that fails or dies partway is finished from it later,
            # and the pause clears only once the worker reads back gone. A
            # worker run in flight is waited for, or refused (item 2b), before
            # anything is touched.
            return sleeptime_manager.enable_sleeptime(
                client, agent_id, "off", hold=hold)

        def _build(eng, agent_id):
            labels = eng.get("sleeptime_attached_labels", [])
            persisted = _persist_sleeptime_profile(name, "off")
            return {
                "status": "ok", "name": name, "profile": "off", "applied": True,
                "enabled": bool(eng.get("enabled")),
                "frequency": eng.get("frequency"),
                "attached_labels": labels,
                "fence_ok": _fence_ok("off", labels),
                "safe_state": "off",
                "manifest_persisted": persisted,
            }

        return await _sleeptime_op(name, req.snapshot_id, "disable", _runner,
                                   _build, snapshot_gate=False)

    @router.post("/agents/{name}/sleeptime/repair")
    async def sleeptime_repair(name: str, req: SleeptimeSnapshotRequest) -> JSONResponse:
        """Re-fence sleeptime to the MANIFEST profile's exact allowed attachment
        set (idempotent re-run of enable_sleeptime: detaches every non-allowed
        shared being-block incl. the identity floor, re-attaches the allowed set,
        re-points the worker persona, resets frequency/model). Refuses when the
        manifest profile is 'off' (nothing to repair). Full mutation gate as in
        apply. The profile is read from the manifest, never the body."""
        _safe_name(name)
        profile = _current_sleeptime_profile(name)
        if profile == "off":
            # Manifest says off. Reconcile a manifest-off / group-live DRIFT: if a
            # live sleeptime group actually exists (a prior enable that never made
            # it into the manifest, or a disable that didn't tear the group down),
            # PROCEED — the runner's enable_sleeptime('off') tears it down to match
            # the manifest. Only refuse when nothing is live to reconcile (BUG-22).
            # An unfinished setup record (R04) also proceeds: a lost first apply
            # never reached the manifest, and Repair is how it is settled.
            def _live_group_present() -> bool:
                try:
                    if sleeptime_manager.SetupHold(name).pending():
                        return True
                except Exception:
                    return True          # unknown: let the op's own gate decide
                try:
                    aid, _, _ = _resolve(name)
                    return bool(
                        sleeptime_manager.read_state(client, aid).get("enabled"))
                except Exception:
                    return False
            if not await asyncio.to_thread(_live_group_present):
                raise HTTPException(status_code=400,
                                    detail="sleeptime is off — nothing to repair")
        if profile != "off" and profile not in sleeptime_manager.ACTIVE_PROFILES:
            raise HTTPException(
                status_code=400,
                detail=f"manifest profile {profile!r} is not active in v0 — cannot repair")

        def _runner(agent_id, hold):
            # O3-06: Repair never asks and never passes the confirmation
            # silently. It re-uses the one recorded for this being when
            # Sleeptime was switched on from the page — and only for the same
            # worker model. With none recorded, a Repair that would have to
            # make a NEW worker on a local model is refused by the engine
            # with the same plain reason; re-fencing an existing worker never
            # needs it.
            ack = (profile != "off"
                   and _recorded_local_worker_ack(name)
                   == sleeptime_manager.profile_spec(profile)["model"])
            return sleeptime_manager.enable_sleeptime(
                client, agent_id, profile,
                focus=_current_sleeptime_focus(name),
                frequency=_current_sleeptime_frequency(name), hold=hold,
                ack_local_worker=ack)

        def _build(eng, agent_id):
            labels = eng.get("sleeptime_attached_labels", [])
            return {
                "status": "ok", "name": name, "profile": profile, "applied": True,
                "repaired": True,
                "attached_labels": labels,
                "fence_ok": _fence_ok(profile, labels),
                "view_refreshed": eng.get("view_refreshed"),
                "view_verified": eng.get("view_verified") is True,
                "safe_state": ("fenced" if eng.get("enabled") else "off"),
            }

        return await _sleeptime_op(name, req.snapshot_id, "repair", _runner,
                                   _build, snapshot_gate=True)

    @router.get("/agents/{name}/model/plan")
    async def model_plan(name: str, model: str | None = None) -> dict:
        """Read-only model-change plan: the current live model vs the
        manifest-recorded model vs an optional ?model=<handle> request, with
        allow-list validation and the same eligibility gate as
        /capabilities/plan (plus model-specific checks). Pure read — _resolve +
        a single agents.retrieve (via _retrieve, which never raises) + a local
        model_options.json read; never attach/detach, never 503/500. On a gone
        / unreachable agent it returns 200 with current_model null and a
        live_state blocking reason.

        No agent_id / tool id / block value / .env / .af content — only model
        handles, booleans, the static coupled-effects strings, and (O4-05)
        two token counts with the plain warning built from them: the window
        the being would hold on the target and what it holds in mind now.
        That check reads the model registry once (never raises)."""
        _safe_name(name)

        def _work() -> dict:
            agent_id, kind, manifest = _resolve(name)
            # Probe-vs-being correction (mirrors /config, /diff, /doctor, plan).
            if manifest.get("status") == "probe":
                kind = "probe"

            # Governance (pure; no Letta). For a probe, lifecycle comes from the
            # authoritative probe manifest (the status:probe scaffold derives null).
            gov = _derive_governance(manifest_status=manifest.get("status"),
                                     is_probe=(kind == "probe"))
            purpose_profile = gov["purpose_profile"]
            lifecycle_state = gov["lifecycle_state"]
            if kind == "probe":
                pm = _probe_manifest(name) or {}
                lifecycle_state = _derive_governance(
                    manifest_status=pm.get("status"), is_probe=True,
                )["lifecycle_state"]

            # Current live model — read exactly as /config does (_model_of on
            # the retrieved state). _retrieve wraps the Letta call and never
            # raises (NotFoundError -> deleted; conn/timeout/other -> unreachable).
            state, live_state = _retrieve(agent_id)
            current_model = _model_of(state) if state is not None else None

            manifest_model = (manifest.get("runtime") or {}).get("model") \
                or manifest.get("model")

            # Allow-list (filesystem; independent of Letta). Empty / missing ->
            # unavailable, so requested_in_allow_list stays null.
            allow = _load_model_allowlist()
            requested = model
            if requested is None or not allow:
                requested_in_allow_list = None
            else:
                requested_in_allow_list = requested in allow
            would_change = requested is not None and requested != current_model

            # Eligibility gate — capability_plan's gate plus model-specific
            # checks (target present, allow-listed, and a real change).
            blocking: list[str] = []
            if live_state != "ok":
                blocking.append(f"live_state is {live_state!r} (must be 'ok')")
            if purpose_profile not in ("prepared_home", "probe"):
                blocking.append(
                    f"purpose_profile {purpose_profile!r} is not eligible")
            if lifecycle_state != "active":
                blocking.append(
                    f"lifecycle_state {lifecycle_state!r} is not 'active'")
            if requested is None:
                blocking.append("no target model specified")
            elif requested_in_allow_list is None:
                blocking.append(
                    "model allow-list unavailable — cannot validate requested model")
            elif requested_in_allow_list is False:
                blocking.append(
                    f"requested model {requested!r} is not in the allow-list")
            elif not would_change and not _same_model_needs_repair(
                    state, requested, manifest):
                # HR-008 symmetry with /model/apply: a same-handle request is a
                # blocking no-op ONLY when the agent is already at the handle's
                # desired state; a repair-needed agent stays eligible so the
                # WBC plan->apply flow can drive the convergence.
                blocking.append("requested model equals the current model (no-op)")
            elif (would_change and model_switch_gate is not None
                  and isinstance(requested, str)):
                # The apply refuses this under another being's live Session.
                # The plan must say so too, or it reads eligible and then
                # the apply refuses. A look that cannot tell leaves the
                # plan as it was.
                try:
                    held_by = model_switch_gate(name, requested)
                except Exception:
                    held_by = None
                if isinstance(held_by, str) and held_by.strip():
                    blocking.append(held_by.strip())

            # O4-05: would the being still fit? The window it would hold on
            # the target (the plan-time twin of the apply's own window step)
            # against what it holds in mind now: the last turn's measured
            # context size when the server supplied it, else a rough estimate
            # from the number of messages in context. A warning, never a
            # blocking reason; any failure here leaves the plan as it was.
            planned = held = None
            rough = False
            window_warning = None
            if (state is not None and would_change
                    and requested_in_allow_list is True):
                try:
                    llm = getattr(state, "llm_config", None)
                    planned = model_swap.planned_window(
                        client, requested,
                        override=model_swap.manifest_window_override(
                            manifest, requested),
                        current_handle=current_model,
                        current_window=getattr(llm, "context_window", None),
                        current_max_tokens=getattr(llm, "max_tokens", None),
                    ).get("window")
                    measured = (context_tokens(agent_id)
                                if context_tokens is not None else None)
                    if (isinstance(measured, int) and not isinstance(measured, bool)
                            and measured > 0):
                        held = measured
                    else:
                        mids = getattr(state, "message_ids", None)
                        if isinstance(mids, (list, tuple)) and mids:
                            held = (len(mids)
                                    * context_weather.TOKENS_PER_MESSAGE_EST)
                            rough = True
                    window_warning = model_swap.smaller_window_warning(
                        name, planned, held, rough=rough)
                except Exception as e:
                    logger.warning("model plan window check failed (%s)",
                                   type(e).__name__)
                    planned = held = window_warning = None

            return {
                "name": name,
                "kind": kind,
                "purpose_profile": purpose_profile,
                "lifecycle_state": lifecycle_state,
                "live_state": live_state,
                "mode": "dry-run",
                "current_model": current_model,
                "manifest_model": manifest_model,
                "requested_model": requested,
                "requested_in_allow_list": requested_in_allow_list,
                "would_change": would_change,
                "planned_window": planned,
                "context_estimate_tokens": held,
                "context_estimate_rough": rough if held is not None else None,
                "window_warning": window_warning,
                "coupled_effects": [
                    "context_window/max_tokens follow the new model's defaults",
                    "max_reasoning_tokens preserved via the two-step swap",
                    "embedding config unchanged",
                ],
                "eligible_for_live_apply": not blocking,
                "blocking_reasons": blocking,
            }

        return await asyncio.to_thread(_work)

    @router.post("/agents/{name}/model/apply")
    async def model_apply(name: str, req: ModelApplyRequest) -> JSONResponse:
        """Gated LIVE model change: swap the agent's chat-model handle to
        req.model via the shared two-step MRT-preserving swap
        (model_swap.two_step_model_swap), then additively record runtime.model
        in the manifest. Mutating, fail-closed — nothing changes until EVERY
        gate passes:

          1. _safe_name + typed confirm (confirm_phrase == "MODEL <name>").
          2. Allow-list: req.model must be in model_options.json; an empty /
             unavailable allow-list refuses (cannot validate); a TRUE no-op
             (== the current live model, already at desired state) is
             rejected — but a same-handle REPAIR (MRT zeroed by a partial
             swap, a stale overlay-corrected max_tokens, or a settlement owed
             for the handle — runtime.model_pending) proceeds (HR-008,
             _same_model_needs_repair).
          3. Lifecycle gate (same as /model/plan): live ok, purpose in
             {prepared_home, probe}, lifecycle active (probe via the
             authoritative probe manifest). Letta unreachable/deleted refuses.
          4. Snapshot gate: self-satisfying via snapshot_create.py unless a
             snapshot_id is supplied (then a record must already exist).

        Embedding config is never touched (§6 — the swap never passes it).
        Mid-turn safety (CONC-001): the live swap + read-back run under the
        per-agent in-process lock (server.py's _get_lock, injected here) and the
        cross-process turn lease; a swap is refused (HTTP 409) when the being is
        mid-turn, in a Session, held by Orchestra, or mid a Hands turn. Slow
        prep and the snapshot run lock-free; only the mutation is guarded.

          200 changed (manifest_recorded flags whether runtime.model was saved);
          400 bad name / failed confirm / not-in-allow-list / no-op; 404 unknown;
          422 refused (allow-list unavailable, lifecycle / snapshot gate, or
          Letta not ok); 500 sanitized mid-swap failure, or a window / card
          temperature / reasoning budget that did not settle after the swap,
          or a swap that did not take (applied false, settlement_owed true,
          the part named in `reason` — "window-failed", "temperature-failed",
          "reasoning-failed", "swap-failed (HandleMismatch)"; Stream J1 fix
          round 4 and the 2026-10-09 integration review's I1/I7; the
          identical request is the retry).
        """
        _safe_name(name)
        if req.confirm_name != name or req.confirm_phrase != f"MODEL {name}":
            raise HTTPException(
                status_code=400,
                detail=(f"confirmation failed: send confirm_name={name!r} and "
                        f'confirm_phrase="MODEL {name}"'))
        if not (req.model or "").strip():
            raise HTTPException(status_code=400, detail="model is required")

        script = Path(__file__).resolve().parent / "snapshot_create.py"
        repo_root = Path(__file__).resolve().parent.parent

        def _sanitize(text: str) -> str:
            safe: list[str] = []
            for raw in (text or "").splitlines():
                ln = raw.strip()
                if not ln or "/" in ln or "\\" in ln or "agent_id" in ln.lower():
                    continue
                for pfx in ("error:", "validation:"):
                    if ln.lower().startswith(pfx):
                        ln = ln[len(pfx):].strip()
                if ln:
                    safe.append(ln)
            return " ".join(safe).strip() or "snapshot creation failed"

        def _refuse(reason: str) -> JSONResponse:
            return JSONResponse(
                status_code=422,
                content={"status": "refused", "name": name,
                         "applied": False, "detail": reason})

        def _work():
            # CONC-001: gates (brief §4 steps 1–5) run LOCK-FREE in this worker
            # thread. A gate failure returns its JSONResponse here; success
            # returns the prepared handle for the guarded mutation (the
            # in-process lock + cross-process lease, held by one owned job).
            agent_id, kind, manifest = _resolve(name)   # 400 / 404
            # Where the request RESOLVED, kept before the status:probe
            # correction below: "being" = a settings file under beings_root (a
            # home, or a probe's status:probe scaffold), "probe" = a manifest
            # under probes_root only. _mutate keys the settlement-owed marker
            # on it (Codex's confirming pass 4 on J3, finding 1).
            resolved_from = kind
            if manifest.get("status") == "probe":
                kind = "probe"

            # Current live model (read like /config; _retrieve never raises).
            state, live_state = _retrieve(agent_id)
            current_model = _model_of(state) if state is not None else None

            # Allow-list checks (filesystem). Unavailable -> refuse (cannot
            # validate); not-in-list / no-op -> 400 input errors.
            allow = _load_model_allowlist()
            if not allow:
                return _refuse("model allow-list unavailable — cannot validate")
            if req.model not in allow:
                raise HTTPException(
                    status_code=400,
                    detail="requested model is not in the allow-list")
            if current_model is not None and req.model == current_model \
                    and not _same_model_needs_repair(state, req.model, manifest):
                # HR-008: only a TRUE no-op is rejected (byte-same 400). A
                # same-handle request whose agent needs repair — MRT zeroed by
                # a partial prior swap (BUG-21), or a stale overlay-corrected
                # max_tokens — proceeds through the UNCHANGED gates below so
                # the helper's repair branch can converge it (the exact
                # "re-run" the mid-swap 500 advertises).
                raise HTTPException(
                    status_code=400,
                    detail="requested model equals the current model (no-op)")

            # Lifecycle gate (identical logic to /model/plan). For a probe,
            # lifecycle comes from the authoritative probe manifest.
            gov = _derive_governance(manifest_status=manifest.get("status"),
                                     is_probe=(kind == "probe"))
            purpose_profile = gov["purpose_profile"]
            lifecycle_state = gov["lifecycle_state"]
            if kind == "probe":
                pm = _probe_manifest(name) or {}
                lifecycle_state = _derive_governance(
                    manifest_status=pm.get("status"), is_probe=True,
                )["lifecycle_state"]
            if live_state != "ok":
                return _refuse(f"live_state is {live_state!r} — cannot apply")
            if purpose_profile not in ("prepared_home", "probe"):
                return _refuse(f"purpose_profile {purpose_profile!r} is not eligible")
            if lifecycle_state != "active":
                return _refuse(f"lifecycle_state {lifecycle_state!r} is not 'active'")

            # Kimi M2: a running day holds the turn lease only per turn, so
            # between turns nothing below would stop this. Asked before the
            # snapshot gate (nothing is made for a switch that is refused). A
            # same-handle repair is not a switch and is not asked.
            if model_switch_gate is not None and req.model != current_model:
                held_by = model_switch_gate(name, req.model)
                if held_by:
                    return JSONResponse(
                        status_code=409,
                        content={"status": "refused", "name": name,
                                 "applied": False, "detail": held_by})

            # Snapshot gate (self-satisfying) — runs here, BEFORE any lock is
            # held (brief §4 step 5; never hold the lock across snapshot work).
            purpose = "probe" if kind == "probe" else "prepared_home"
            snap_parent = (probes_root / name / "snapshots" if kind == "probe"
                           else SNAPSHOTS_ENTITIES_ROOT / name)
            snapshot_id, _snap_err = _snapshot_gate(
                name, kind, req.snapshot_id, probes_root)
            if _snap_err is not None:
                return _refuse(_snap_err)

            return {"agent_id": agent_id, "snapshot_id": snapshot_id,
                    "manifest": manifest, "resolved_from": resolved_from}

        def _mutate(agent_id: str, snapshot_id, manifest,
                    resolved_from: str) -> JSONResponse:
            # CONC-001: the live mutation + read-back. Runs on the owned job's
            # thread (_guarded_mutation), which holds the in-process lock +
            # the cross-process lease for exactly as long as this runs (I1).
            # Re-read live state first — closes the acquire->mutate gap
            # (brief §4 step 7). _retrieve never raises.
            _state2, live2 = _retrieve(agent_id)
            if live2 != "ok":
                return _refuse(f"live_state is {live2!r} — cannot apply")

            # Perform the two-step MRT-preserving swap. A mid-swap Letta failure
            # may leave a partial change; re-running converges, so surface a
            # sanitized 500.
            # The settlement-owed marker goes in BEFORE the first swap write
            # (Grok's manual review of J3, finding 2 — the day/Session rule): a
            # worker killed between the swap and the settling step then leaves
            # the settlement owed, so the same-handle re-apply here, a day or a
            # Session finishes it. A marker that cannot be written refuses the
            # apply with nothing changed. The one exemption is a probe RESOLVED
            # from probes_root: it has no settings file under beings_root to
            # record into (its record reports manifest_recorded=false, as
            # before). It keys on where _work resolved the request, never on
            # whether the file is there now — a home whose settings file went
            # missing after the lock-free preparation is still a home, and its
            # marker write fails and refuses here (Codex's confirming pass 4 on
            # J3, finding 1).
            if resolved_from != "probe":
                try:
                    model_swap.mark_settlement_pending(name, req.model,
                                                       root=beings_root)
                except Exception as e:  # noqa: BLE001 — type only (OCT-04)
                    logger.warning("model apply settlement marker failed (%s)",
                                   type(e).__name__)
                    return _refuse("the being's settings file could not record "
                                   "the change in progress — nothing was "
                                   "changed")
            try:
                swap = model_swap.two_step_model_swap(
                    client, agent_id, req.model,
                    being=name if resolved_from != "probe" else None,
                    manifest_root=beings_root)
            except Exception as e:
                logger.warning("model apply swap failed (%s)", type(e).__name__)
                return JSONResponse(
                    status_code=500,
                    content={"status": "error", "name": name, "applied": False,
                             "detail": "model change failed partway; re-run "
                                       "to converge"})

            # P2-O2: the post-swap half — the window for the new body (API: the
            # generous never-max clamp, which also fixes the window-reset for
            # PROFILE beings, so no conversation_profiles guard; llama.cpp:
            # served minus reply headroom, may enlarge; other locals: reduce-
            # only toward the §6 32K default, BUG-09), a llama.cpp body's card
            # temperature, and the additive runtime.model record in the manifest
            # _resolve read (beings_root/<name>.yaml, GPT-NEW-005 locked
            # mutate) — is the ONE shared step every swapping surface runs
            # (model_swap.apply_post_swap_settings), under this same lock+lease.
            # The operator override (if any) lives in manifest['context_window'].
            # Every part is best-effort (the step never raises): a settings
            # write that fails or does not stick is logged and leaves the
            # settlement owed, and the answer below reports it as unfinished
            # (Stream J1 fix round 4); a failed record does NOT 500 — the swap
            # already succeeded — it reports manifest_recorded=false + a warning.
            # The manifest is read FRESH here, under the lock + lease (the gate
            # read above ran lock-free): the window remembered for this handle
            # and the settlement-owed marker must be the current ones. If that
            # read fails, the step decides no window and the settlement stays
            # owed — never a derived window over the saved one (Codex's
            # confirming pass on J3, findings 1 and 2).
            try:
                manifest = _resolve(name)[2]
                manifest_ok = True
            except Exception:  # noqa: BLE001 — the step reports it, type only
                manifest_ok = False
            post = model_swap.apply_post_swap_settings(
                client, agent_id, req.model, manifest,
                being=name, manifest_root=beings_root,
                manifest_unavailable=not manifest_ok,
                # I7: the swap's own verification of the reasoning budget is
                # part of the settlement — hand it to the step.
                swap=swap)
            if "handle" in post["errors"]:
                # Integration review I1, second half: the shared step found
                # the being on ANOTHER model than the one this apply asked
                # for — the swap did not take, or something changed the model
                # since — and refused: it wrote no setting and no record, and
                # left the marker written above owed. The answer is the
                # unfinished-change 500 in the Threshold's vocabulary
                # ("swap-failed": the model change did not finish), never
                # "Model changed."; the identical request is the retry.
                logger.warning(
                    "model apply did not take: the being is not on the "
                    "requested model (%s)", post["errors"]["handle"])
                _reason = f"swap-failed ({post['errors']['handle']})"
                return JSONResponse(
                    status_code=500,
                    content={"status": "error", "name": name,
                             "applied": False, "settlement_owed": True,
                             "reason": _reason, "snapshot_id": snapshot_id,
                             "model_before": swap.get("before"),
                             "model_after": post.get("model_after") or swap.get("after"),
                             "manifest_recorded": False,
                             "context_window_after": None,
                             "detail": (
                                 "the model change did not take — the being "
                                 "is not on the requested model "
                                 f"({_reason}; asked for {req.model}; read back "
                                 f"{post.get('model_after') or swap.get('after') or 'unknown'}) "
                                 "— apply the same model again")})
            if "window" in post["errors"]:
                logger.warning(
                    "model apply window restore failed (%s)"
                    if post["window_rule"] == "api"
                    else "model apply local-window clamp failed (%s)",
                    post["errors"]["window"])
            context_window_after = post["context_window_after"]
            manifest_recorded = bool(post["manifest_recorded"])
            warning = None
            if not manifest_recorded:
                logger.warning("model apply manifest write failed (%s)",
                               post["errors"].get("manifest"))
                warning = ("model changed but the manifest could not record "
                           "runtime.model")

            # Fix round 4 (Stream J1; Codex's confirming pass 3, finding 2):
            # the ANSWER follows the settlement. The Threshold's recovery
            # contract sends the Steward here — "apply the SAME model again"
            # — when a move-in's window or card temperature did not settle,
            # and this route answered "Model changed." whatever the shared
            # step reported. A window or a card temperature that did not
            # settle (written AND read back) is an unfinished change: the
            # route's "failed partway" 500, applied false, settlement_owed
            # true, and the part named in the Threshold's sanitized
            # vocabulary ("window-failed (RegistryUnavailable)",
            # "temperature-failed (NotApplied)", ...). The step kept
            # runtime.model_pending for the handle, so the identical request
            # is the retry, and the WBC card stays on its retry path (it
            # reads applied). CONTEXT can finish a window, never a
            # temperature. A record that alone failed keeps the 200 below:
            # the being's own settings did settle (manifest_recorded false +
            # the warning). For a probe resolved from probes_root that is the
            # normal case (no settings file to record into); for a being the
            # marker written before the swap stays owed, so the next
            # same-model apply, day or Session finishes the record.
            # Integration review I7: a reasoning budget that did not verify
            # (the swap's mrt_preserved False — it used to ride a 200 as
            # "Max reasoning tokens preserved: no" while the marker was
            # cleared) is the same kind of unfinished change, named
            # "reasoning-failed". The same model again repairs a budget left
            # at zero; only a full model settlement clears its owed marker.
            _unsettled = next((p for p in ("window", "temperature", "reasoning")
                               if p in post["errors"]), None)
            if _unsettled:
                _reason = f"{_unsettled}-failed ({post['errors'][_unsettled]})"
                _what = {"window": "window",
                         "temperature": "card temperature",
                         "reasoning": "reasoning budget"}[_unsettled]
                _how = {"window": ("apply the same model again to finish it, "
                                   "or set the window with CONTEXT"),
                        "temperature": ("apply the same model again to "
                                        "finish it"),
                        "reasoning": ("apply the same model again to finish "
                                      "it")}[_unsettled]
                return JSONResponse(
                    status_code=500,
                    content={"status": "error", "name": name,
                             "applied": False, "settlement_owed": True,
                             "reason": _reason, "snapshot_id": snapshot_id,
                             "model_before": swap.get("before"),
                             "model_after": swap.get("after"),
                             "manifest_recorded": manifest_recorded,
                             "context_window_after": context_window_after,
                             "detail": (
                                 f"the model is set, but its {_what} did not "
                                 f"settle ({_reason}) — {_how}")})

            content = {
                "status": "ok", "name": name, "applied": True, "mode": "live",
                "snapshot_id": snapshot_id,
                "model_before": swap.get("before"),
                "model_after": swap.get("after"),
                "max_reasoning_tokens_preserved": bool(swap.get("mrt_preserved")),
                "parallel_tool_calls_preserved": bool(
                    swap.get("parallel_tool_calls_preserved", True)),
                "manifest_recorded": manifest_recorded,
                "context_window_after": context_window_after,
                "message": "Model changed.",
            }
            if warning:
                content["warning"] = warning
            return JSONResponse(status_code=200, content=content)

        # ── CONC-001: gates ran lock-free in _work; only the live mutation +
        #    read-back runs under the in-process lock + cross-process lease. ──
        prepared = await asyncio.to_thread(_work)
        if isinstance(prepared, JSONResponse):
            return prepared
        agent_id = prepared["agent_id"]
        snapshot_id = prepared["snapshot_id"]
        manifest = prepared["manifest"]
        resolved_from = prepared["resolved_from"]

        # The guard is the shared one (holder "wbc-mutation"): the in-process
        # lock + the cross-process lease around _mutate, as ONE owned job
        # (integration review I1). This route used to carry its own inline
        # copy, which held both in the request coroutine around an
        # `await asyncio.to_thread(_mutate, ...)` — the exact shape whose
        # cancellation let a second caller's completed settlement be
        # overwritten. The busy 409s, the graceful degrade (no get_lock / no
        # lease injected) and the holder tag are unchanged.
        resp = await _guarded_mutation(
            name, agent_id, "wbc-mutation",
            lambda: _mutate(agent_id, snapshot_id, manifest, resolved_from))
        # INN-06: the passport's model/window lines just changed — refresh the
        # generated kit AFTER the lock+lease released (courtesy, fail-open).
        return await _courtesy_orientation_refresh(client, name, agent_id, resp)

    @router.get("/agents/{name}/runtime/plan")
    async def runtime_plan(
        name: str,
        temperature: float | None = None,
        max_tokens: int | None = None,
        max_reasoning_tokens: int | None = None,
    ) -> dict:
        """Read-only runtime-settings plan: current llm_config scalars vs an
        optional requested change to temperature / max_tokens /
        max_reasoning_tokens, with per-field range validation and the same
        eligibility gate as /model/plan. Pure read — _resolve + a single
        agents.retrieve (via _retrieve, which never raises); never updates,
        never 503/500. On a gone / unreachable agent it returns 200 with the
        current values null and a live_state blocking reason.

        context_window is intentionally NOT writable here (it is model-aware — a
        separate increment); embedding config is never touched. No agent_id /
        tool id / block value / .env / .af content — only the numeric settings,
        booleans, and the static coupled-effects strings."""
        _safe_name(name)

        def _work() -> dict:
            agent_id, kind, manifest = _resolve(name)
            # Probe-vs-being correction (mirrors /config, /model/plan).
            if manifest.get("status") == "probe":
                kind = "probe"

            # Governance (pure; no Letta). For a probe, lifecycle comes from the
            # authoritative probe manifest (the status:probe scaffold derives null).
            gov = _derive_governance(manifest_status=manifest.get("status"),
                                     is_probe=(kind == "probe"))
            purpose_profile = gov["purpose_profile"]
            lifecycle_state = gov["lifecycle_state"]
            if kind == "probe":
                pm = _probe_manifest(name) or {}
                lifecycle_state = _derive_governance(
                    manifest_status=pm.get("status"), is_probe=True,
                )["lifecycle_state"]

            # Current live values — read exactly as /config does. _retrieve never
            # raises (NotFoundError -> deleted; conn/timeout/other -> unreachable).
            state, live_state = _retrieve(agent_id)
            llm = getattr(state, "llm_config", None) if state is not None else None

            requested = {
                "temperature": temperature,
                "max_tokens": max_tokens,
                "max_reasoning_tokens": max_reasoning_tokens,
            }
            fields: dict = {}
            any_requested = False
            any_out_of_range = False
            any_would_change = False
            for f, req_val in requested.items():
                current = getattr(llm, f, None) if llm is not None else None
                if req_val is None:
                    fields[f] = {"current": current, "requested": None,
                                 "would_change": False, "in_range": None}
                    continue
                any_requested = True
                in_range = _runtime_field_in_range(f, req_val)
                if not in_range:
                    any_out_of_range = True
                would_change = current != req_val
                if would_change:
                    any_would_change = True
                fields[f] = {"current": current, "requested": req_val,
                             "would_change": would_change, "in_range": in_range}

            # Eligibility gate — /model/plan's gate plus runtime-specific checks
            # (a field present, in range, and a real change).
            blocking: list[str] = []
            if live_state != "ok":
                blocking.append(f"live_state is {live_state!r} (must be 'ok')")
            if purpose_profile not in ("prepared_home", "probe"):
                blocking.append(
                    f"purpose_profile {purpose_profile!r} is not eligible")
            if lifecycle_state != "active":
                blocking.append(
                    f"lifecycle_state {lifecycle_state!r} is not 'active'")
            if not any_requested:
                blocking.append("no runtime fields specified")
            elif any_out_of_range:
                bad = [f for f, d in fields.items()
                       if d["requested"] is not None and d["in_range"] is False]
                blocking.append("out of range: " + ", ".join(bad))
            elif not any_would_change:
                blocking.append(
                    "requested values equal the current values (no-op)")

            return {
                "name": name,
                "kind": kind,
                "purpose_profile": purpose_profile,
                "lifecycle_state": lifecycle_state,
                "live_state": live_state,
                "mode": "dry-run",
                "fields": fields,
                "coupled_effects": [
                    "model handle unchanged",
                    "embedding config unchanged",
                    "max_tokens / context_window are also reset to the new "
                    "model's defaults by a model swap — set these after "
                    "choosing a model",
                ],
                "eligible_for_live_apply": not blocking,
                "blocking_reasons": blocking,
            }

        return await asyncio.to_thread(_work)

    @router.post("/agents/{name}/runtime/apply")
    async def runtime_apply(name: str, req: RuntimeApplyRequest) -> JSONResponse:
        """Gated LIVE runtime-settings change: read-merge-write the agent's
        llm_config to set any of temperature / max_tokens / max_reasoning_tokens,
        preserving every other llm_config field (the model handle included) and
        never touching embedding config. Mutating, fail-closed — nothing changes
        until EVERY gate passes:

          1. _safe_name + typed confirm (confirm_phrase == "RUNTIME <name>").
          2. At least one of temperature / max_tokens / max_reasoning_tokens is
             present and in range (temperature 0.0-2.0; max_tokens int > 0;
             max_reasoning_tokens int >= 0); a no-op (all == current) is rejected.
          3. Lifecycle gate (same as /model/apply): live ok, purpose in
             {prepared_home, probe}, lifecycle active (probe via the authoritative
             probe manifest). Letta unreachable/deleted refuses.
          4. Snapshot gate: self-satisfying via snapshot_create.py unless a
             snapshot_id is supplied (then a record must already exist).

        The write is a single agents.update(llm_config=<full model_dump dict>)
        with only the requested keys overwritten: the dict carries the existing
        model handle, so the model is preserved (the same mechanism model_swap
        relies on), and embedding_config is never part of llm_config (the §6
        invariant). Read-back verifies each field, the unchanged model handle,
        and the unchanged embedding config; the result reports those facts. This
        route is live-only — it does NOT record settings in the manifest.

        Mid-turn safety (CONC-001): the live change + read-back run under the
        per-agent in-process lock (server.py's _get_lock, injected here) and the
        cross-process turn lease; a change is refused (HTTP 409) when the being is
        mid-turn, in a Session, held by Orchestra, or mid a Hands turn. Slow
        prep and the snapshot run lock-free; only the mutation is guarded.

          200 changed; 400 bad name / failed confirm / no fields / out of range /
          no-op; 404 unknown; 422 refused (lifecycle / snapshot gate, or Letta
          not ok); 500 sanitized mid-write failure.
        """
        _safe_name(name)
        if req.confirm_name != name or req.confirm_phrase != f"RUNTIME {name}":
            raise HTTPException(
                status_code=400,
                detail=(f"confirmation failed: send confirm_name={name!r} and "
                        f'confirm_phrase="RUNTIME {name}"'))

        provided: dict = {}
        for f, v in (("temperature", req.temperature),
                     ("max_tokens", req.max_tokens),
                     ("max_reasoning_tokens", req.max_reasoning_tokens)):
            if v is not None:
                provided[f] = v
        if not provided:
            raise HTTPException(
                status_code=400,
                detail=("at least one of temperature, max_tokens, "
                        "max_reasoning_tokens is required"))
        for f, v in provided.items():
            if not _runtime_field_in_range(f, v):
                raise HTTPException(
                    status_code=400, detail=f"requested {f} is out of range")

        script = Path(__file__).resolve().parent / "snapshot_create.py"
        repo_root = Path(__file__).resolve().parent.parent

        def _sanitize(text: str) -> str:
            safe: list[str] = []
            for raw in (text or "").splitlines():
                ln = raw.strip()
                if not ln or "/" in ln or "\\" in ln or "agent_id" in ln.lower():
                    continue
                for pfx in ("error:", "validation:"):
                    if ln.lower().startswith(pfx):
                        ln = ln[len(pfx):].strip()
                if ln:
                    safe.append(ln)
            return " ".join(safe).strip() or "snapshot creation failed"

        def _same(a, b) -> bool:
            """Equality with a float tolerance (temperature round-trips as a
            float; ints compare exactly)."""
            if isinstance(a, float) or isinstance(b, float):
                try:
                    return abs(float(a) - float(b)) <= 1e-9
                except (TypeError, ValueError):
                    return a == b
            return a == b

        def _refuse(reason: str) -> JSONResponse:
            return JSONResponse(
                status_code=422,
                content={"status": "refused", "name": name,
                         "applied": False, "detail": reason})

        def _emb_dump(emb):
            if emb is None:
                return None
            if hasattr(emb, "model_dump"):
                return emb.model_dump(mode="json")
            return emb

        def _work():
            # CONC-001: gates (brief §4 steps 1–5) run LOCK-FREE in this worker
            # thread. A gate failure returns its JSONResponse here; success
            # returns the prepared handle for the guarded mutation (the
            # in-process lock + cross-process lease, held by one owned job).
            agent_id, kind, manifest = _resolve(name)   # 400 / 404
            if manifest.get("status") == "probe":
                kind = "probe"

            state, live_state = _retrieve(agent_id)

            # Lifecycle gate (identical logic to /model/apply). For a probe,
            # lifecycle comes from the authoritative probe manifest.
            gov = _derive_governance(manifest_status=manifest.get("status"),
                                     is_probe=(kind == "probe"))
            purpose_profile = gov["purpose_profile"]
            lifecycle_state = gov["lifecycle_state"]
            if kind == "probe":
                pm = _probe_manifest(name) or {}
                lifecycle_state = _derive_governance(
                    manifest_status=pm.get("status"), is_probe=True,
                )["lifecycle_state"]
            if live_state != "ok":
                return _refuse(f"live_state is {live_state!r} — cannot apply")
            if purpose_profile not in ("prepared_home", "probe"):
                return _refuse(f"purpose_profile {purpose_profile!r} is not eligible")
            if lifecycle_state != "active":
                return _refuse(f"lifecycle_state {lifecycle_state!r} is not 'active'")

            # No-op rejection: every requested value already equals the current.
            cur_llm = getattr(state, "llm_config", None)
            if cur_llm is not None and all(
                    _same(getattr(cur_llm, f, None), v) for f, v in provided.items()):
                raise HTTPException(
                    status_code=400,
                    detail="requested values equal the current values (no-op)")

            # Snapshot gate (self-satisfying) — runs here, BEFORE any lock is
            # held (brief §4 step 5; never hold the lock across snapshot work).
            purpose = "probe" if kind == "probe" else "prepared_home"
            snap_parent = (probes_root / name / "snapshots" if kind == "probe"
                           else SNAPSHOTS_ENTITIES_ROOT / name)
            snapshot_id, _snap_err = _snapshot_gate(
                name, kind, req.snapshot_id, probes_root)
            if _snap_err is not None:
                return _refuse(_snap_err)

            return {"agent_id": agent_id, "snapshot_id": snapshot_id}

        def _mutate(agent_id: str, snapshot_id) -> JSONResponse:
            # CONC-001: the live mutation + read-back. Runs on the owned job's
            # thread (_guarded_mutation), which holds the in-process lock +
            # the cross-process lease for exactly as long as this runs (I1).
            # Re-read live state first — closes the acquire->mutate gap
            # (brief §4 step 7). _retrieve never raises.
            _state2, live2 = _retrieve(agent_id)
            if live2 != "ok":
                return _refuse(f"live_state is {live2!r} — cannot apply")

            # Full-dict read-merge-write. Only the requested keys are overwritten;
            # the dict carries the existing model handle, so the model is
            # preserved, and embedding_config is NOT part of llm_config and is
            # never passed (the §6 invariant). A mid-write Letta failure may leave
            # a partial change; re-running converges, so surface a sanitized 500.
            try:
                before_state = client.agents.retrieve(agent_id=agent_id)
                before_llm = before_state.llm_config
                before_handle = (getattr(before_llm, "handle", None)
                                 or getattr(before_llm, "model", None))
                before_emb = getattr(before_state, "embedding_config", None)
                before_vals = {f: getattr(before_llm, f, None) for f in provided}

                merged = before_llm.model_dump()
                for f, v in provided.items():
                    merged[f] = v
                client.agents.update(agent_id=agent_id, llm_config=merged)

                after_state = client.agents.retrieve(agent_id=agent_id)
                after_llm = after_state.llm_config
                after_handle = (getattr(after_llm, "handle", None)
                                or getattr(after_llm, "model", None))
                after_emb = getattr(after_state, "embedding_config", None)
                after_vals = {f: getattr(after_llm, f, None) for f in provided}
            except Exception as e:
                logger.warning("runtime apply update failed (%s)", type(e).__name__)
                return JSONResponse(
                    status_code=500,
                    content={"status": "error", "name": name, "applied": False,
                             "detail": "runtime change failed partway; re-run "
                                       "to converge"})

            # Read-back verification (no abort on a mismatch — reported via flags
            # + a warning, mirroring /model/apply's mrt_preserved flag).
            model_unchanged = before_handle == after_handle
            embedding_unchanged = _emb_dump(before_emb) == _emb_dump(after_emb)
            changes: dict = {}
            all_applied = True
            for f in provided:
                applied_field = _same(after_vals[f], provided[f])
                if not applied_field:
                    all_applied = False
                changes[f] = {"before": before_vals[f], "after": after_vals[f],
                              "applied": applied_field}

            if not all_applied:
                missed = [f for f in provided if not changes[f]["applied"]]
                detail = "one or more fields did not read back as set"
                if missed:
                    detail += ": " + ", ".join(missed)
                return JSONResponse(
                    status_code=500,
                    content={"status": "error", "name": name, "applied": False,
                             "detail": detail})

            content = {
                "status": "ok", "name": name, "applied": True, "mode": "live",
                "snapshot_id": snapshot_id,
                "changes": changes,
                "model_unchanged": bool(model_unchanged),
                "embedding_unchanged": bool(embedding_unchanged),
                "message": "Runtime settings changed.",
            }
            warnings: list[str] = []
            if not model_unchanged:
                warnings.append("model handle changed unexpectedly")
            if not embedding_unchanged:
                warnings.append("embedding config changed unexpectedly")
            if warnings:
                content["warning"] = "; ".join(warnings)
            return JSONResponse(status_code=200, content=content)

        # ── CONC-001: gates ran lock-free in _work; only the live mutation +
        #    read-back runs under the in-process lock + cross-process lease. ──
        prepared = await asyncio.to_thread(_work)
        if isinstance(prepared, JSONResponse):
            return prepared
        agent_id = prepared["agent_id"]
        snapshot_id = prepared["snapshot_id"]

        # The shared guard (holder "wbc-mutation"), as ONE owned job
        # (integration review I1) — this route's inline copy held the lock and
        # the lease in the request coroutine around the worker thread, so a
        # cancelled request freed both while the write was still in flight.
        return await _guarded_mutation(
            name, agent_id, "wbc-mutation",
            lambda: _mutate(agent_id, snapshot_id))

    @router.get("/agents/{name}/context-window/plan")
    async def context_window_plan(
        name: str, context_window: int | None = None
    ) -> dict:
        """Read-only context_window plan: the agent's current model + window vs
        an optional ?context_window=<int> target, validated against a per-model
        floor and the LIVE registry's max_context_window (fetched fresh). Same
        eligibility gate as /runtime/plan plus the model-aware bounds. Pure read
        — _resolve + a single agents.retrieve (via _retrieve, never raises) + one
        models.list(); never updates, never 503/500. On a gone/unreachable agent
        it returns 200 with current values null and a live_state blocking reason.
        Always 200.

        context_window is model-dependent, so the limits come from the live model
        registry rather than any static metadata. No agent_id / tool id / block
        value / .env / .af content — only handles, integers, booleans, and the
        static plain-language warnings."""
        _safe_name(name)

        def _work() -> dict:
            agent_id, kind, manifest = _resolve(name)
            # Probe-vs-being correction (mirrors /config, /model/plan, /runtime/plan).
            if manifest.get("status") == "probe":
                kind = "probe"

            gov = _derive_governance(manifest_status=manifest.get("status"),
                                     is_probe=(kind == "probe"))
            purpose_profile = gov["purpose_profile"]
            lifecycle_state = gov["lifecycle_state"]
            if kind == "probe":
                pm = _probe_manifest(name) or {}
                lifecycle_state = _derive_governance(
                    manifest_status=pm.get("status"), is_probe=True,
                )["lifecycle_state"]

            # Current live values — read exactly as /config / /runtime/plan do.
            state, live_state = _retrieve(agent_id)
            llm = getattr(state, "llm_config", None) if state is not None else None
            current_model = _model_of(state) if state is not None else None
            current_cw = getattr(llm, "context_window", None) if llm is not None else None
            current_max_tokens = (getattr(llm, "max_tokens", None)
                                  if llm is not None else None)

            # Ceiling + default from the live registry (fresh; never cached).
            model_max, model_default, registry_mt = _model_registry_windows(
                current_model)
            v = _context_window_verdict(context_window, current_cw,
                                        model_max, current_max_tokens)
            # Fix round 3 (Grok LOW 2): the window a later swap back onto this
            # model re-applies, and the value the apply would RECORD for it
            # (one that re-applies to itself — fix round 4, Codex finding 1).
            # The swap back restores the model's own reply allowance, so that
            # one predicts it (fix round 4, Codex finding 3); the CURRENT
            # allowance still validates the immediate write (the verdict).
            mt_back = _swap_back_allowance(current_model, registry_mt,
                                           current_max_tokens)
            # An Ollama body comes back at its registry default, lowered only
            # (fix round 6, Grok post-landing finding 1).
            back, remembered = _reapplied_window(current_model, context_window,
                                                 model_max, mt_back,
                                                 model_default)

            # Eligibility gate — /runtime/plan's gate plus the model-aware bounds.
            blocking: list[str] = []
            record_only = False
            if live_state != "ok":
                blocking.append(f"live_state is {live_state!r} (must be 'ok')")
            if purpose_profile not in ("prepared_home", "probe"):
                blocking.append(
                    f"purpose_profile {purpose_profile!r} is not eligible")
            if lifecycle_state != "active":
                blocking.append(
                    f"lifecycle_state {lifecycle_state!r} is not 'active'")
            if context_window is None:
                blocking.append("no target context_window specified")
            elif not v["positive_int"]:
                blocking.append("target context_window must be a positive integer")
            elif v["unknown_max"]:
                blocking.append(
                    "cannot determine max_context_window for this model's handle")
            elif v["below_floor"]:
                blocking.append(
                    f"target {context_window} is below the floor ({v['floor']})")
            elif v["over_max"]:
                blocking.append(
                    f"target {context_window} exceeds the model max ({model_max})")
            elif not v["would_change"]:
                # Fix round 1 (Codex finding 4), mirroring the apply: live
                # already at the target but not remembered for this model ->
                # eligible as a record-only repair; remembered too -> no-op.
                if v["no_op"] and not _window_record_matches(
                        name, manifest, current_model, remembered):
                    record_only = True
                else:
                    blocking.append(
                        "requested context_window equals the current value "
                        "(no-op)")

            warnings = [
                "context window size is model-dependent — the limit comes "
                "from the live model registry, not a fixed value",
                # M2 (2026-10-08): the apply records the window in the
                # manifest for this model; every swapping surface resolves it
                # for the model it lands on through the ONE shared post-swap
                # step (model_swap.apply_post_swap_settings ->
                # manifest_window_override) — the WBC model apply, the Lounge
                # switch, a Session and an Orchestra day (Stream J3) — and
                # provisioning does too.
                f"the window you apply is remembered for "
                f"{current_model or 'this model'}: when the Well-Being Center, "
                "the Lounge, a Session or an Orchestra day switches the being "
                "to another model and back, each model gets its own "
                "remembered window (or its default)",
                "context_window is the compaction trigger threshold — "
                "lowering it makes the being compact sooner; raising it "
                "requires model support",
            ]
            # M3 (2026-10-08): an API window whose reply allowance would not
            # fit under the model's maximum is named here — a warning, never
            # a refusal. Only for an in-range target (an over-max one is
            # already refused above).
            if v["in_range"]:
                _overrun = model_swap.window_overrun_warning(
                    current_model, context_window, current_max_tokens,
                    model_max)
                if _overrun:
                    warnings.append(_overrun)
                # Fix round 3 (Grok LOW 2): before the gate, what is remembered
                # and what comes back when that is not the window requested.
                _kept = _remembered_window_note(
                    current_model, context_window, back, remembered,
                    _context_window_floor(mt_back), mt_back,
                    current_max_tokens, model_default)
                if _kept:
                    warnings.append(_kept)
            if record_only:
                warnings.append(
                    f"this window is already live but not yet remembered for "
                    f"{current_model or 'this model'} — applying records it; "
                    "nothing else changes")

            return {
                "name": name,
                "kind": kind,
                "purpose_profile": purpose_profile,
                "lifecycle_state": lifecycle_state,
                "live_state": live_state,
                "mode": "dry-run",
                "current_model": current_model,
                "current_context_window": current_cw,
                "target": context_window,
                "model_max": model_max,
                "model_default": model_default,
                "floor": v["floor"],
                "would_change": v["would_change"],
                "in_range": v["in_range"],
                "over_max": v["over_max"],
                "below_floor": v["below_floor"],
                "unknown_max": v["unknown_max"],
                "record_only": record_only,
                "warnings": warnings,
                "eligible_for_live_apply": not blocking,
                "blocking_reasons": blocking,
            }

        return await asyncio.to_thread(_work)

    @router.post("/agents/{name}/context-window/apply")
    async def context_window_apply(
        name: str, req: ContextWindowApplyRequest
    ) -> JSONResponse:
        """Gated LIVE context_window change — the model-aware sibling of
        /runtime/apply. Fail-closed; nothing mutates until EVERY gate passes, in
        order (cloning the established apply order; snapshot gate cloned from
        /runtime/apply):
          a. typed confirm (confirm_phrase == "CONTEXT <name>") -> 400,
          b. live read + live_state == ok (gone/unreachable -> 422),
          c. mid-turn lock -> 409 (best-effort via the factory get_lock, as
             system_apply / block_apply do; skipped when get_lock is None),
          d. lifecycle gate (purpose in {prepared_home, probe}, active) -> 422,
          e. validation (the model-aware crux): positive int (-> 400); ceiling
             from the LIVE registry's max_context_window — unknown handle is
             fail-closed (-> 422, we never write an unvalidatable ceiling);
             below the per-model floor (-> 400); over the model max (-> 400,
             because Letta silently accepts an over-max value — probe finding);
             no-op (-> 400),
          f. required self-satisfying snapshot gate -> 422 on failure,
          g. write-path A — before_llm.model_dump(), set merged['context_window'],
             agents.update(llm_config=merged) — the dict carries the existing
             model handle so the model is preserved, and embedding_config is NOT
             part of llm_config (AGENTS.md §6),
          h. read-back verify (context_window == N; handle, temperature,
             max_tokens, max_reasoning_tokens, reasoning flags/effort, parallel
             tool calls preserved; embedding untouched) + sanitized 500 on a
             mid-call failure.

          i. M2 (2026-10-08): a window that read back as set is REMEMBERED
             for the current model — recorded in the manifest's per-model
             `context_window` map under the same lock + lease, via the locked
             atomic manifest writer — so a WBC or Lounge swap back to this
             model re-applies it instead of re-deriving (Sessions and the
             Orchestra day once Stream J3's shared post-swap step lands;
             window_recorded reports it; a failed record is a warning, never
             a rollback). A request equal to the live window repairs a
             missing/stale record without a Letta write (record_only); the
             model validated in _prep must still be the live one under the
             guard, else 409 (fix round 1, Codex findings 1 and 4). The value
             recorded is the window a later swap back RE-APPLIES for the
             request (_reapplied_window: whole thousands, within the model's
             limits — 111,616 is remembered as 111,000), with a note when it
             differs from the one requested (fix round 3, Grok LOW 2).

        system / blocks / tools / messages / compaction_settings are never
        touched. The response echoes only the numeric before/after, the model
        handle, the model max, the snapshot_id, and read-back booleans; never
        an agent_id, secret, or text.

        Mid-turn safety beyond the best-effort lock is the operator's job and the
        per-agent lock at /api/converse — not re-implemented here.

          200 changed; 400 bad confirm / non-positive / below floor / over max /
          no-op; 409 busy; 422 refused (live/lifecycle/unknown-max/snapshot);
          500 sanitized mid-write failure."""
        _safe_name(name)

        script = Path(__file__).resolve().parent / "snapshot_create.py"
        repo_root = Path(__file__).resolve().parent.parent

        def _sanitize(text: str) -> str:
            safe: list[str] = []
            for raw in (text or "").splitlines():
                ln = raw.strip()
                if not ln or "/" in ln or "\\" in ln or "agent_id" in ln.lower():
                    continue
                for pfx in ("error:", "validation:"):
                    if ln.lower().startswith(pfx):
                        ln = ln[len(pfx):].strip()
                if ln:
                    safe.append(ln)
            return " ".join(safe).strip() or "snapshot creation failed"

        def _emb_dump(emb):
            if emb is None:
                return None
            if hasattr(emb, "model_dump"):
                return emb.model_dump(mode="json")
            return emb

        # llm_config scalars/flags we assert are preserved across the write.
        preserve_fields = [
            "temperature", "max_tokens", "max_reasoning_tokens",
            "enable_reasoner", "reasoning_effort",
            "put_inner_thoughts_in_kwargs", "parallel_tool_calls",
        ]

        def _prep():
            agent_id, kind, manifest = _resolve(name)   # 400 / 404
            if manifest.get("status") == "probe":
                kind = "probe"

            def _refuse(reason: str, status_code: int = 422) -> JSONResponse:
                return JSONResponse(
                    status_code=status_code,
                    content={"status": "refused", "name": name,
                             "applied": False, "detail": reason})

            # a. typed confirm.
            if req.confirm_name != name or req.confirm_phrase != f"CONTEXT {name}":
                raise HTTPException(
                    status_code=400,
                    detail=(f"confirmation failed: send confirm_name={name!r} and "
                            f'confirm_phrase="CONTEXT {name}"'))

            # b. live read (also the live_state probe).
            state, live_state = _retrieve(agent_id)
            if live_state != "ok":
                return _refuse(f"live_state is {live_state!r} — cannot apply")

            # c. mid-turn safety (CONC-C): the in-process lock + cross-process turn
            #    lease now wrap ONLY the live mutation, via _guarded_mutation below
            #    (the model_apply / runtime_apply shape). The old standalone
            #    .locked() pre-check was removed to avoid a redundant double check.

            # d. lifecycle gate.
            gov = _derive_governance(manifest_status=manifest.get("status"),
                                     is_probe=(kind == "probe"))
            purpose_profile = gov["purpose_profile"]
            lifecycle_state = gov["lifecycle_state"]
            if kind == "probe":
                pm = _probe_manifest(name) or {}
                lifecycle_state = _derive_governance(
                    manifest_status=pm.get("status"), is_probe=True,
                )["lifecycle_state"]
            if purpose_profile not in ("prepared_home", "probe"):
                return _refuse(f"purpose_profile {purpose_profile!r} is not eligible")
            if lifecycle_state != "active":
                return _refuse(f"lifecycle_state {lifecycle_state!r} is not 'active'")

            # e. validation (the model-aware crux). Current values from the live
            #    state; ceiling fresh from the registry. Same verdict the plan
            #    uses, so the dry-run and the write can never disagree.
            llm = getattr(state, "llm_config", None)
            if llm is None:
                return _refuse("could not read llm_config — cannot apply")
            current_cw = getattr(llm, "context_window", None)
            current_max_tokens = getattr(llm, "max_tokens", None)
            current_model = _model_of(state)
            model_max, _model_default, registry_mt = _model_registry_windows(
                current_model)
            v = _context_window_verdict(req.context_window, current_cw,
                                        model_max, current_max_tokens)
            if not v["positive_int"]:
                raise HTTPException(
                    status_code=400,
                    detail="context_window must be a positive integer")
            if v["unknown_max"]:
                # Fail-closed: never write a ceiling we cannot validate.
                return _refuse("cannot determine max_context_window for this "
                               "model's handle")
            if v["below_floor"]:
                raise HTTPException(
                    status_code=400,
                    detail=(f"context_window {req.context_window} is below the "
                            f"floor ({v['floor']})"))
            if v["over_max"]:
                raise HTTPException(
                    status_code=400,
                    detail=(f"context_window {req.context_window} exceeds the "
                            f"model max ({model_max})"))
            # A TRUE no-op only when the remembered window matches too (fix
            # round 1, Codex finding 4); a live-right, record-wrong being goes
            # on to a record-only repair under the guard. The record compared
            # is the one the apply would write (fix round 3, Grok LOW 2),
            # predicted with the allowance a swap back restores (fix round 4).
            if v["no_op"] and _window_record_matches(
                    name, manifest, current_model,
                    _reapplied_window(
                        current_model, req.context_window, model_max,
                        _swap_back_allowance(current_model, registry_mt,
                                             current_max_tokens),
                        _model_default)[1]):
                raise HTTPException(
                    status_code=400,
                    detail="requested context_window equals the current value "
                           "(no-op)")

            # f. snapshot gate (self-satisfying, REQUIRED — clone /runtime/apply).
            purpose = "probe" if kind == "probe" else "prepared_home"
            snap_parent = (probes_root / name / "snapshots" if kind == "probe"
                           else SNAPSHOTS_ENTITIES_ROOT / name)
            snapshot_id, _snap_err = _snapshot_gate(
                name, kind, req.snapshot_id, probes_root)
            if _snap_err is not None:
                return _refuse(_snap_err)

            # Fix round 1 (Codex finding 1): carry the model this validation
            # was made FOR into the guarded write, so a model change landing
            # between here and the guard is caught there, never written.
            return {"agent_id": agent_id, "snapshot_id": snapshot_id,
                    "model_max": model_max, "handle": current_model,
                    "registry_max_tokens": registry_mt,
                    "model_default": _model_default}

        def _changed_since_plan() -> JSONResponse:
            # Content-free: no handle, no number — the Steward re-plans.
            return JSONResponse(
                status_code=409,
                content={"status": "refused", "name": name, "applied": False,
                         "detail": "the being's model or reply settings "
                                   "changed after this plan was made — "
                                   "nothing was changed; run the plan again "
                                   "and confirm"})

        def _mutate(prepared: dict) -> JSONResponse:
            # CONC-C: runs under the in-process lock + cross-process lease held by
            # _guarded_mutation. Only the live write + read-back is here; all gates
            # ran lock-free in _prep.
            agent_id = prepared["agent_id"]
            snapshot_id = prepared["snapshot_id"]
            model_max = prepared["model_max"]
            validated_handle = prepared["handle"]
            registry_mt = prepared.get("registry_max_tokens")
            model_default = prepared.get("model_default")
            # g. write-path A — full-dict read-merge-write (proven by the probe).
            #    Only context_window is overwritten; the dict carries the model
            #    handle (preserved) and embedding_config is NOT part of llm_config
            #    (never passed — §6). A mid-write Letta failure may leave a partial
            #    change; re-running converges -> sanitized 500.
            try:
                before_state = client.agents.retrieve(agent_id=agent_id)
                before_llm = before_state.llm_config
                before_handle = (getattr(before_llm, "handle", None)
                                 or getattr(before_llm, "model", None))
                before_emb = getattr(before_state, "embedding_config", None)
                before_cw = getattr(before_llm, "context_window", None)
                before_vals = {f: getattr(before_llm, f, None)
                               for f in preserve_fields}

                # Fix round 1 (Codex finding 1): the lock serializes writes; it
                # does not make _prep's validation current. Under the guard,
                # the model must still be the one validated, and the request
                # must still clear the floor (from the live reply allowance)
                # and the maximum — else refuse before any write.
                if before_handle != validated_handle:
                    return _changed_since_plan()
                v_now = _context_window_verdict(
                    req.context_window, before_cw, model_max,
                    getattr(before_llm, "max_tokens", None))
                if not v_now["in_range"]:
                    return _changed_since_plan()

                # Fix round 1 (Codex finding 4): the live window already holds
                # the request (a retry after a failed record, or a restart
                # between the live write and the record) -> no Letta write;
                # the record below is the whole repair.
                record_only = (before_cw == req.context_window)
                if record_only:
                    after_handle, after_emb = before_handle, before_emb
                    after_cw, after_vals = before_cw, before_vals
                else:
                    merged = before_llm.model_dump()
                    merged["context_window"] = req.context_window
                    client.agents.update(agent_id=agent_id, llm_config=merged)

                    after_state = client.agents.retrieve(agent_id=agent_id)
                    after_llm = after_state.llm_config
                    after_handle = (getattr(after_llm, "handle", None)
                                    or getattr(after_llm, "model", None))
                    after_emb = getattr(after_state, "embedding_config", None)
                    after_cw = getattr(after_llm, "context_window", None)
                    after_vals = {f: getattr(after_llm, f, None)
                                  for f in preserve_fields}
            except Exception as e:
                logger.warning("context-window apply update failed (%s)",
                               type(e).__name__)
                return JSONResponse(
                    status_code=500,
                    content={"status": "error", "name": name, "applied": False,
                             "detail": "context-window change failed partway; "
                                       "re-run to converge"})

            # h. read-back verification (no abort on mismatch — reported via flags
            #    + a warning, mirroring /runtime/apply).
            changed = (after_cw == req.context_window)
            model_unchanged = before_handle == after_handle
            embedding_unchanged = _emb_dump(before_emb) == _emb_dump(after_emb)
            fields_preserved = all(before_vals[f] == after_vals[f]
                                   for f in preserve_fields)

            # i. M2 (2026-10-08): REMEMBER the window for this model. A WBC
            #    window change used to be live-only — the next model swap
            #    re-derived it, because nothing wrote the manifest override
            #    the WBC model apply, the Lounge switch and provisioning read
            #    (Sessions and the Orchestra day do not read it yet — Stream
            #    J3's shared post-swap step). Recorded under the CURRENT model's
            #    key (a per-model map — model_swap.manifest_window_override),
            #    still inside the lock + lease that guard the live write, via
            #    the locked atomic manifest writer (fresh read -> pure mutate
            #    -> atomic replace -> read-back). Only a window that READ BACK
            #    as set is recorded. A legacy all-models int is KEPT as the
            #    "*" fallback (model_swap.WINDOW_FALLBACK_KEY) beside this
            #    model's entry, so every other model keeps the window it had
            #    (fix round 1, Codex finding 5). Fail-soft like
            #    model_apply's runtime.model record: the live change stands,
            #    and window_recorded=false + a warning tell the Steward a
            #    later swap will not remember it.
            window_recorded = False
            record_notes: list[str] = []
            # Only the VALIDATED model's key, and only when the model read back
            # unchanged (fix round 1, Codex finding 1).
            _handle = validated_handle
            if changed and _handle and after_handle == validated_handle:
                # Fix round 3 (Grok LOW 2): record the window a later swap
                # back onto this model RE-APPLIES (its rule rounds to whole
                # thousands, within what the model allows), from the numbers
                # validated under this guard — so the remembered value is the
                # one that comes back; a note names it when it differs. Fix
                # round 4 (Codex finding 1): only a value that re-applies to
                # itself is recorded in its place (_reapplied_window); and the
                # prediction uses the reply allowance a swap back RESTORES,
                # not today's — a tuned allowance does not survive the swap
                # (Codex finding 3). Today's validated the write above. An
                # Ollama body comes back at its registry default, lowered
                # only — the default the gates read (fix round 6, Grok
                # post-landing finding 1).
                _mt_now = getattr(before_llm, "max_tokens", None)
                _mt_back = _swap_back_allowance(_handle, registry_mt, _mt_now)
                _back, _remembered = _reapplied_window(
                    _handle, req.context_window, model_max, _mt_back,
                    model_default)

                def _remember(data):
                    cur = data.get("context_window")
                    if isinstance(cur, dict):
                        per_model = dict(cur)
                    elif cur is None:
                        per_model = {}
                    else:   # legacy every-model value -> the "*" fallback
                        per_model = {model_swap.WINDOW_FALLBACK_KEY: cur}
                    per_model[_handle] = _remembered
                    data["context_window"] = per_model

                try:
                    being_config.mutate_manifest(name, _remember,
                                                 root=beings_root)
                    window_recorded = True
                    _kept = _remembered_window_note(
                        _handle, req.context_window, _back, _remembered,
                        _context_window_floor(_mt_back), _mt_back, _mt_now,
                        model_default)
                    if _kept:
                        record_notes.append(_kept)
                except Exception as e:
                    logger.warning("context-window apply manifest record "
                                   "failed (%s)", type(e).__name__)
                    record_notes.append(
                        "the window changed, but the being's manifest could "
                        "not record it — a later model swap will not "
                        "remember it until the same value is applied again")

            # Fix round 2 (Codex confirming pass #2): in a record-only repair
            # the record IS the whole operation — if it failed, nothing
            # happened, so answer as the refusal it is (the capability apply's
            # shape for a failed manifest persist), never "now remembered".
            # The live window is untouched and right; the identical request is
            # the retry. A LIVE change whose record fails keeps the 200 above
            # (the change stands; window_recorded false + the note).
            if record_only and not window_recorded:
                return JSONResponse(
                    status_code=422,
                    content={"status": "refused", "name": name,
                             "applied": False, "record_only": True,
                             "window_recorded": False,
                             "detail": "the context window is already live, "
                                       "but remembering it for this model "
                                       "failed — nothing changed; send the "
                                       "same value again to retry"})

            if not changed:
                return JSONResponse(
                    status_code=500,
                    content={"status": "error", "name": name, "applied": False,
                             "detail": "context_window did not read back as set"})

            content = {
                "status": "ok", "name": name, "applied": True, "mode": "live",
                "snapshot_id": snapshot_id,
                "before": before_cw,
                "after": after_cw,
                "model": after_handle,
                "model_max": model_max,
                "changed": bool(changed),
                "fields_preserved": bool(fields_preserved),
                "model_unchanged": bool(model_unchanged),
                "embedding_unchanged": bool(embedding_unchanged),
                "window_recorded": window_recorded,
                "record_only": record_only,
                "message": ("Context window was already live — now "
                            "remembered for this model."
                            if record_only else "Context window updated."),
            }
            warnings: list[str] = list(record_notes)
            if not fields_preserved:
                warnings.append("one or more llm_config fields changed unexpectedly")
            if not model_unchanged:
                warnings.append("model handle changed unexpectedly")
            if not embedding_unchanged:
                warnings.append("embedding config changed unexpectedly")
            if warnings:
                content["warning"] = "; ".join(warnings)
            return JSONResponse(status_code=200, content=content)

        # CONC-C: gates ran lock-free in _prep; the live write + read-back run
        # under the in-process lock + cross-process turn lease (default
        # hold_lease=True — an in-process Letta mutation, not a subprocess).
        prepared = await asyncio.to_thread(_prep)
        if isinstance(prepared, JSONResponse):
            return prepared
        agent_id = prepared["agent_id"]

        def _run() -> JSONResponse:
            # A plain callable: _guarded_mutation runs it on the owned job's
            # thread, under the lock + lease that job holds (I1).
            return _mutate(prepared)

        return await _courtesy_orientation_refresh(
            client, name, agent_id,
            await _guarded_mutation(name, agent_id, "context-window-apply",
                                    _run))

    @router.get("/agents/{name}/compaction/plan")
    async def compaction_plan(
        name: str,
        sliding_window_percentage: float | None = None,
        clip_chars: int | None = None,
        model: str | None = None,
    ) -> dict:
        """Read-only compaction-settings plan: the agent's current REDACTED
        compaction settings vs an optional change to sliding_window_percentage,
        clip_chars, and/or the summarizer `model`, with the same eligibility gate
        as the other plans plus the per-field checks. Pure read — _resolve + a
        single agents.retrieve (via _retrieve, never raises) + a local
        model_options.json read; never updates, never 503/500. On a
        gone/unreachable agent it returns 200 with current values null and a
        live_state blocking reason. Always 200.

        Returns `allowed_models` (the model_options.json summarizer-model
        allow-list) so the UI can build a picker, the current summarizer model
        handle (in `current.model`), and per-field verdicts (incl. `model`:
        in_range = in allow-list). REDACTION: the summarize `prompt` is reported
        as presence + length only (never the text), and provider `model_settings`
        as a presence flag only (never the value); the model HANDLE is non-secret
        and surfaced. `mode` is read-only here. No agent_id / secret / .af
        content — only the redacted scalars, the handle, booleans, and the static
        plain-language warnings."""
        _safe_name(name)

        def _work() -> dict:
            agent_id, kind, manifest = _resolve(name)
            # Probe-vs-being correction (mirrors /config, /context-window/plan).
            if manifest.get("status") == "probe":
                kind = "probe"

            gov = _derive_governance(manifest_status=manifest.get("status"),
                                     is_probe=(kind == "probe"))
            purpose_profile = gov["purpose_profile"]
            lifecycle_state = gov["lifecycle_state"]
            if kind == "probe":
                pm = _probe_manifest(name) or {}
                lifecycle_state = _derive_governance(
                    manifest_status=pm.get("status"), is_probe=True,
                )["lifecycle_state"]

            # Current live settings (raw for the verdict; redacted for the wire).
            state, live_state = _retrieve(agent_id)
            cur_cd = _compaction_state_dict(state)
            public = _compaction_public(cur_cd)

            # Summarizer-model allow-list (model_options.json). Empty/unreadable
            # -> None, which the verdict treats as fail-closed for a model change.
            allow_set = _load_model_allowlist()
            model_allow = allow_set or None

            requested = {"sliding_window_percentage": sliding_window_percentage,
                         "clip_chars": clip_chars, "model": model}
            current_vals = {
                "sliding_window_percentage": cur_cd.get("sliding_window_percentage"),
                "clip_chars": cur_cd.get("clip_chars"),
                "model": cur_cd.get("model"),
            }
            v = _compaction_verdict(requested, current_vals, model_allow=model_allow)

            # Eligibility gate — the other plans' gate plus the field checks.
            blocking: list[str] = []
            if live_state != "ok":
                blocking.append(f"live_state is {live_state!r} (must be 'ok')")
            if purpose_profile not in ("prepared_home", "probe"):
                blocking.append(
                    f"purpose_profile {purpose_profile!r} is not eligible")
            if lifecycle_state != "active":
                blocking.append(
                    f"lifecycle_state {lifecycle_state!r} is not 'active'")
            if not v["any_requested"]:
                blocking.append("no compaction fields specified")
            elif v["model_unreadable"]:
                blocking.append("summarizer-model allow-list unavailable — "
                                "cannot validate the requested model")
            elif v["model_not_allowed"]:
                blocking.append("requested model is not an allowed summarizer model")
            elif v["any_out_of_range"]:
                bad = [f for f, d in v["fields"].items()
                       if f != "model" and d["requested"] is not None
                       and d["in_range"] is False]
                blocking.append("out of range: " + ", ".join(bad))
            elif v["no_op"]:
                blocking.append("requested values equal the current values (no-op)")

            return {
                "name": name,
                "kind": kind,
                "purpose_profile": purpose_profile,
                "lifecycle_state": lifecycle_state,
                "live_state": live_state,
                "mode": "dry-run",
                "current": public,
                "fields": v["fields"],
                "no_op": v["no_op"],
                "min_clip_chars": _MIN_CLIP_CHARS,
                "allowed_models": sorted(allow_set),
                "warnings": [
                    "Compaction summarizes old live context when a model call "
                    "reaches the context window. Original messages remain in "
                    "durable history; the being's live context may then hold only "
                    "a summary.",
                    "Context window controls WHEN compaction triggers; these "
                    "settings control HOW it behaves once triggered.",
                    "clip_chars affects the summary path; it does not delete or "
                    "truncate persisted history.",
                    "Lowering sliding_window_percentage or clip_chars makes "
                    "summarization more aggressive.",
                    "The summarize prompt and provider model settings are "
                    "preserved and are not editable here.",
                    "The summarizer model is the model Letta uses to write "
                    "compaction summaries; by default it mirrors the being's "
                    "main model.",
                ],
                "eligible_for_live_apply": not blocking,
                "blocking_reasons": blocking,
            }

        return await asyncio.to_thread(_work)

    @router.post("/agents/{name}/compaction/apply")
    async def compaction_apply(
        name: str, req: CompactionApplyRequest
    ) -> JSONResponse:
        """Gated LIVE compaction-settings change — sibling of /context-window/apply.
        Fail-closed; nothing mutates until EVERY gate passes, in order (cloning
        the context-window apply order; snapshot gate cloned exactly):
          a. typed confirm (confirm_phrase == "COMPACTION <name>") -> 400,
          b. live read + live_state == ok (gone/unreachable -> 422),
          c. mid-turn guard -> sanitized 409 (CONC-D: the in-process lock +
             cross-process turn lease wrap the live mutation, via
             _guarded_mutation),
          d. lifecycle gate (purpose in {prepared_home, probe}, active) -> 422,
          e. validation via _compaction_verdict: no field supplied / out of range
             / below clip_chars floor / no-op -> 400,
          f. required self-satisfying snapshot gate -> 422 on failure,
          g. PARTIAL-FIELD MERGE WRITE — read the FULL live compaction_settings off
             the retrieved SDK state, build a dict of ONLY the changed editable
             field(s), call agents.update(compaction_settings={…only changed…}).
             On 0.16.7 this MERGES (probe-confirmed), so the hidden summarize
             `prompt` and provider `model_settings` are never resent or touched
             (no api_model_settings -> model_settings remap; no prompt re-send),
          h. read-back verify: each requested field took; mode unchanged; the
             OTHER editable field unchanged; prompt presence+length unchanged;
             model_settings presence unchanged; summarizer model unchanged; AND
             llm_config / embedding / system / block-count untouched. A mismatch
             reports a warning; a mid-write exception -> sanitized 500.

        Live-only — no manifest record. The response is REDACTED: before/after for
        mode, sliding_window_percentage, clip_chars; the summarizer model handle;
        prompt presence + length; model_settings presence; snapshot_id; read-back
        booleans. NEVER the prompt text, the model_settings value, an agent_id, a
        secret, .af, or transcript.

          200 changed; 400 bad confirm / no field / out of range / below floor /
          no-op; 409 busy; 422 refused (live / lifecycle / snapshot); 500
          sanitized mid-write failure."""
        _safe_name(name)

        script = Path(__file__).resolve().parent / "snapshot_create.py"
        repo_root = Path(__file__).resolve().parent.parent

        def _sanitize(text: str) -> str:
            safe: list[str] = []
            for raw in (text or "").splitlines():
                ln = raw.strip()
                if not ln or "/" in ln or "\\" in ln or "agent_id" in ln.lower():
                    continue
                for pfx in ("error:", "validation:"):
                    if ln.lower().startswith(pfx):
                        ln = ln[len(pfx):].strip()
                if ln:
                    safe.append(ln)
            return " ".join(safe).strip() or "snapshot creation failed"

        def _emb_dump(emb):
            if emb is None:
                return None
            if hasattr(emb, "model_dump"):
                return emb.model_dump(mode="json")
            return emb

        def _prep():
            agent_id, kind, manifest = _resolve(name)   # 400 / 404
            if manifest.get("status") == "probe":
                kind = "probe"

            def _refuse(reason: str, status_code: int = 422) -> JSONResponse:
                return JSONResponse(
                    status_code=status_code,
                    content={"status": "refused", "name": name,
                             "applied": False, "detail": reason})

            # a. typed confirm.
            if req.confirm_name != name or req.confirm_phrase != f"COMPACTION {name}":
                raise HTTPException(
                    status_code=400,
                    detail=(f"confirmation failed: send confirm_name={name!r} and "
                            f'confirm_phrase="COMPACTION {name}"'))

            # b. live read (also the live_state probe).
            state, live_state = _retrieve(agent_id)
            if live_state != "ok":
                return _refuse(f"live_state is {live_state!r} — cannot apply")

            # c. mid-turn safety (CONC-D): the in-process lock + cross-process
            #    turn lease now wrap ONLY the live mutation, via _guarded_mutation
            #    below (the model_apply / runtime_apply shape). The old standalone
            #    .locked() pre-check was removed to avoid a redundant double check.

            # d. lifecycle gate.
            gov = _derive_governance(manifest_status=manifest.get("status"),
                                     is_probe=(kind == "probe"))
            purpose_profile = gov["purpose_profile"]
            lifecycle_state = gov["lifecycle_state"]
            if kind == "probe":
                pm = _probe_manifest(name) or {}
                lifecycle_state = _derive_governance(
                    manifest_status=pm.get("status"), is_probe=True,
                )["lifecycle_state"]
            if purpose_profile not in ("prepared_home", "probe"):
                return _refuse(f"purpose_profile {purpose_profile!r} is not eligible")
            if lifecycle_state != "active":
                return _refuse(f"lifecycle_state {lifecycle_state!r} is not 'active'")

            # e. validation (same verdict the plan uses). Current values from the
            #    live state read above.
            cur_cd = _compaction_state_dict(state)
            # Summarizer-model allow-list (model_options.json). Empty/unreadable
            # -> None, which the verdict treats as fail-closed for a model change.
            allow_set = _load_model_allowlist()
            model_allow = allow_set or None
            requested = {"sliding_window_percentage": req.sliding_window_percentage,
                         "clip_chars": req.clip_chars, "model": req.model}
            current_vals = {
                "sliding_window_percentage": cur_cd.get("sliding_window_percentage"),
                "clip_chars": cur_cd.get("clip_chars"),
                "model": cur_cd.get("model"),
            }
            v = _compaction_verdict(requested, current_vals, model_allow=model_allow)
            if not v["any_requested"]:
                raise HTTPException(
                    status_code=400,
                    detail=("at least one of sliding_window_percentage, "
                            "clip_chars, model is required"))
            if v["model_unreadable"]:
                # Fail-closed: never write an unvalidatable summarizer-model handle.
                return _refuse("summarizer-model allow-list unavailable — cannot "
                               "validate the requested model")
            if v["model_not_allowed"]:
                raise HTTPException(
                    status_code=400,
                    detail="requested model is not an allowed summarizer model")
            numeric_bad = [f for f in ("sliding_window_percentage", "clip_chars")
                           if v["fields"][f]["requested"] is not None
                           and v["fields"][f]["in_range"] is False]
            if numeric_bad:
                raise HTTPException(
                    status_code=400, detail="out of range: " + ", ".join(numeric_bad))
            if v["no_op"]:
                raise HTTPException(
                    status_code=400,
                    detail="requested values equal the current values (no-op)")

            # f. snapshot gate (self-satisfying, REQUIRED — clone /context-window).
            purpose = "probe" if kind == "probe" else "prepared_home"
            snap_parent = (probes_root / name / "snapshots" if kind == "probe"
                           else SNAPSHOTS_ENTITIES_ROOT / name)
            snapshot_id, _snap_err = _snapshot_gate(
                name, kind, req.snapshot_id, probes_root)
            if _snap_err is not None:
                return _refuse(_snap_err)

            # The fields that actually change (only these are written — merge).
            changed_fields = [f for f in _COMPACTION_WRITABLE
                              if v["fields"][f]["would_change"]]

            return {"agent_id": agent_id, "snapshot_id": snapshot_id,
                    "changed_fields": changed_fields, "requested": requested}

        def _mutate(prepared: dict) -> JSONResponse:
            # CONC-D: runs under the in-process lock + cross-process lease held by
            # _guarded_mutation. The before-read + merge write + after-read +
            # read-back verification all stay here (the before/after comparison
            # is only honest if nothing runs between them); all gates ran
            # lock-free in _prep.
            agent_id = prepared["agent_id"]
            snapshot_id = prepared["snapshot_id"]
            changed_fields = prepared["changed_fields"]
            requested = prepared["requested"]

            # g. PARTIAL-FIELD MERGE WRITE. Only the changed editable field(s) are
            #    sent; the 0.16.7 update merges field-by-field (probe-confirmed),
            #    so the summarize prompt + provider model_settings are never resent
            #    or touched. A mid-write Letta failure may leave a partial change;
            #    re-running converges -> sanitized 500.
            try:
                before_state = client.agents.retrieve(agent_id=agent_id)
                before_cd = _compaction_state_dict(before_state)
                before_pub = _compaction_public(before_cd)
                before_llm = before_state.llm_config.model_dump()
                before_emb = _emb_dump(getattr(before_state, "embedding_config", None))
                before_system = getattr(before_state, "system", None) or ""
                try:
                    before_blocks = len(list(client.agents.blocks.list(agent_id=agent_id)))
                except Exception:
                    before_blocks = None

                write_fields = {f: requested[f] for f in changed_fields}
                after_state = apply_compaction_fields(client, agent_id, write_fields)
                after_cd = _compaction_state_dict(after_state)
                after_pub = _compaction_public(after_cd)
                after_llm = after_state.llm_config.model_dump()
                after_emb = _emb_dump(getattr(after_state, "embedding_config", None))
                after_system = getattr(after_state, "system", None) or ""
                try:
                    after_blocks = len(list(client.agents.blocks.list(agent_id=agent_id)))
                except Exception:
                    after_blocks = None
            except Exception as e:
                logger.warning("compaction apply update failed (%s)",
                               type(e).__name__)
                return JSONResponse(
                    status_code=500,
                    content={"status": "error", "name": name, "applied": False,
                             "detail": "compaction change failed partway; "
                                       "re-run to converge"})

            # h. read-back verification (no abort on mismatch — reported via flags
            #    + a warning, mirroring /context-window/apply).
            changes: dict = {}
            all_applied = True
            for f in changed_fields:
                applied_f = _num_close(after_cd.get(f), requested[f])
                if not applied_f:
                    all_applied = False
                changes[f] = {"before": before_cd.get(f),
                              "after": after_cd.get(f), "applied": applied_f}
            # The OTHER editable field (not requested) must be unchanged.
            other_unchanged = all(
                _num_close(before_cd.get(f), after_cd.get(f))
                for f in _COMPACTION_WRITABLE if f not in changed_fields)
            model_is_target = "model" in changed_fields
            mode_unchanged = before_pub["mode"] == after_pub["mode"]
            summarizer_model_unchanged = before_pub["model"] == after_pub["model"]
            prompt_unchanged = (
                before_pub["prompt_present"] == after_pub["prompt_present"]
                and before_pub["prompt_length"] == after_pub["prompt_length"])
            model_settings_unchanged = (
                before_pub["model_settings_present"] == after_pub["model_settings_present"])
            llm_unchanged = before_llm == after_llm
            embedding_unchanged = before_emb == after_emb
            system_unchanged = before_system == after_system
            blocks_unchanged = before_blocks == after_blocks

            if not all_applied:
                missed = [f for f in changed_fields if not changes[f]["applied"]]
                detail = "one or more fields did not read back as set"
                if missed:
                    detail += ": " + ", ".join(missed)
                return JSONResponse(
                    status_code=500,
                    content={"status": "error", "name": name, "applied": False,
                             "detail": detail})

            content = {
                "status": "ok", "name": name, "applied": True, "mode": "live",
                "snapshot_id": snapshot_id,
                "changed_fields": changed_fields,
                "changes": changes,
                "before": {
                    "mode": before_pub["mode"],
                    "sliding_window_percentage": before_pub["sliding_window_percentage"],
                    "clip_chars": before_pub["clip_chars"],
                    "model": before_pub["model"],
                },
                "after": {
                    "mode": after_pub["mode"],
                    "sliding_window_percentage": after_pub["sliding_window_percentage"],
                    "clip_chars": after_pub["clip_chars"],
                    "model": after_pub["model"],
                },
                "model": after_pub["model"],
                "model_is_target": bool(model_is_target),
                "prompt_present": after_pub["prompt_present"],
                "prompt_length": after_pub["prompt_length"],
                "model_settings_present": after_pub["model_settings_present"],
                "changed": bool(all_applied),
                "mode_preserved": bool(mode_unchanged),
                "other_field_preserved": bool(other_unchanged),
                "prompt_preserved": bool(prompt_unchanged),
                "model_settings_preserved": bool(model_settings_unchanged),
                "summarizer_model_preserved": bool(summarizer_model_unchanged),
                "llm_config_unchanged": bool(llm_unchanged),
                "embedding_unchanged": bool(embedding_unchanged),
                "system_unchanged": bool(system_unchanged),
                "blocks_unchanged": bool(blocks_unchanged),
                "message": "Compaction settings updated.",
            }
            warnings: list[str] = []
            if not mode_unchanged:
                warnings.append("mode changed unexpectedly")
            if not other_unchanged:
                warnings.append("the unedited compaction field changed unexpectedly")
            if not prompt_unchanged:
                warnings.append("summarize prompt changed unexpectedly")
            if not model_settings_unchanged:
                warnings.append("provider model settings changed unexpectedly")
            if not model_is_target and not summarizer_model_unchanged:
                warnings.append("summarizer model changed unexpectedly")
            if not llm_unchanged:
                warnings.append("llm_config changed unexpectedly")
            if not embedding_unchanged:
                warnings.append("embedding config changed unexpectedly")
            if not system_unchanged:
                warnings.append("system prompt changed unexpectedly")
            if not blocks_unchanged:
                warnings.append("block count changed unexpectedly")
            if warnings:
                content["warning"] = "; ".join(warnings)
            return JSONResponse(status_code=200, content=content)

        # CONC-D: gates ran lock-free in _prep; the before-read + merge write +
        # after-read + verification run under the in-process lock + cross-process
        # turn lease (default hold_lease=True — an in-process Letta mutation, not
        # a subprocess). A _prep refusal JSONResponse returns directly, never
        # touching the guard.
        prepared = await asyncio.to_thread(_prep)
        if isinstance(prepared, JSONResponse):
            return prepared
        agent_id = prepared["agent_id"]

        def _run() -> JSONResponse:
            # A plain callable: _guarded_mutation runs it on the owned job's
            # thread, under the lock + lease that job holds (I1).
            return _mutate(prepared)

        return await _courtesy_orientation_refresh(
            client, name, agent_id,
            await _guarded_mutation(name, agent_id, "compaction-apply", _run))

    @router.get("/agents/{name}/compaction/manual/plan")
    async def compaction_manual_plan(name: str) -> dict:
        """Read-only manual-compaction (run-now) plan: the agent's LIVE in-context
        vs PERSISTED message counts and the same eligibility gate as
        /compaction/plan, plus plain-language warnings about what running
        compaction now does. Pure read — _resolve + a single agents.retrieve (via
        _retrieve, never raises) + one messages.list count (the same reads /config
        uses); never updates, never 503/500. On a gone/unreachable agent it
        returns 200 with null counts and a live_state blocking reason. Always 200.

        Counts only — never a summary text, transcript, message id, agent_id,
        secret, or .af content."""
        _safe_name(name)

        def _work() -> dict:
            agent_id, kind, manifest = _resolve(name)
            # Probe-vs-being correction (mirrors /config, /compaction/plan).
            if manifest.get("status") == "probe":
                kind = "probe"

            gov = _derive_governance(manifest_status=manifest.get("status"),
                                     is_probe=(kind == "probe"))
            purpose_profile = gov["purpose_profile"]
            lifecycle_state = gov["lifecycle_state"]
            if kind == "probe":
                pm = _probe_manifest(name) or {}
                lifecycle_state = _derive_governance(
                    manifest_status=pm.get("status"), is_probe=True,
                )["lifecycle_state"]

            # Counts — exactly as /config reads them: live = len(message_ids),
            # persisted = bounded messages.list count (+ capped flag).
            state, live_state = _retrieve(agent_id)
            mids = getattr(state, "message_ids", None) if state is not None else None
            live_message_count = len(mids) if mids is not None else None
            if state is not None:
                persisted_message_count, persisted_count_capped = _persisted_message_count(agent_id, mids)
            else:
                persisted_message_count, persisted_count_capped = None, False

            # Eligibility gate — identical to /compaction/plan.
            blocking: list[str] = []
            if live_state != "ok":
                blocking.append(f"live_state is {live_state!r} (must be 'ok')")
            if purpose_profile not in ("prepared_home", "probe"):
                blocking.append(
                    f"purpose_profile {purpose_profile!r} is not eligible")
            if lifecycle_state != "active":
                blocking.append(
                    f"lifecycle_state {lifecycle_state!r} is not 'active'")

            warnings = [
                "Runs compaction now. Older in-context messages are summarized and "
                "one summary is inserted; the most recent messages are kept; the "
                "originals remain in durable history (this is not reset or delete).",
                "Your compaction settings, summarize model, system prompt, memory, "
                "and embedding are not changed by this action.",
            ]
            # Soft note (NOT a blocker) when there is little to compact.
            if isinstance(live_message_count, int) and live_message_count <= 2:
                warnings.append(
                    "There is little in live context right now — running compaction "
                    "may summarize little or nothing.")

            return {
                "name": name,
                "kind": kind,
                "purpose_profile": purpose_profile,
                "lifecycle_state": lifecycle_state,
                "live_state": live_state,
                "mode": "dry-run",
                "live_message_count": live_message_count,
                "persisted_message_count": persisted_message_count,
                "persisted_count_capped": persisted_count_capped,
                "warnings": warnings,
                "eligible_for_live_apply": not blocking,
                "blocking_reasons": blocking,
            }

        return await asyncio.to_thread(_work)

    @router.post("/agents/{name}/compaction/manual/apply")
    async def compaction_manual_apply(
        name: str, req: ManualCompactRequest
    ) -> JSONResponse:
        """Gated LIVE manual compaction (run-now) — an ACTION sibling of
        /compaction/apply (no editable fields). Fail-closed; nothing runs until
        EVERY gate passes, cloning /compaction/apply's order (minus field
        validation; snapshot gate cloned exactly):
          a. typed confirm (confirm_phrase == "COMPACT-NOW <name>") -> 400,
          b. live read + live_state == ok (gone/unreachable -> 422),
          c. mid-turn guard -> sanitized 409 (CONC-D: the in-process lock +
             cross-process turn lease wrap the live run, via _guarded_mutation),
          d. lifecycle gate (purpose in {prepared_home, probe}, active) -> 422,
          e. required self-satisfying snapshot gate -> 422 on failure,
          f. RUN: capture live/persisted before, then
             client.agents.messages.compact(agent_id) with NO per-run
             compaction_settings override (uses the being's stored settings).
             reset-messages is NEVER called.
          g. read-back: live/persisted after + CompactionResponse
             (num_messages_before/after, summary LENGTH only); verify durability
             (persisted_after >= persisted_before) and that compaction_settings /
             llm_config / embedding / system / block-count are unchanged. A
             mid-call exception -> sanitized 500.

        Probe-confirmed (0.16.7): compact() summarizes older in-context messages,
        KEEPS the most recent, inserts ONE summary, and leaves the originals in
        durable persisted history (after >= before) — it is NOT reset-messages.
        Live-only — no manifest record. The response is REDACTED, counts only:
        live/persisted before-after, num_messages_before/after, summary_length,
        and read-back booleans. NEVER the summary text, a transcript, message ids,
        an agent_id, a secret, or .af content.

          200 compacted; 400 bad confirm; 409 busy; 422 refused (live / lifecycle
          / snapshot); 500 sanitized mid-run failure."""
        _safe_name(name)

        script = Path(__file__).resolve().parent / "snapshot_create.py"
        repo_root = Path(__file__).resolve().parent.parent

        def _sanitize(text: str) -> str:
            safe: list[str] = []
            for raw in (text or "").splitlines():
                ln = raw.strip()
                if not ln or "/" in ln or "\\" in ln or "agent_id" in ln.lower():
                    continue
                for pfx in ("error:", "validation:"):
                    if ln.lower().startswith(pfx):
                        ln = ln[len(pfx):].strip()
                if ln:
                    safe.append(ln)
            return " ".join(safe).strip() or "snapshot creation failed"

        def _emb_dump(emb):
            if emb is None:
                return None
            if hasattr(emb, "model_dump"):
                return emb.model_dump(mode="json")
            return emb

        def _prep():
            agent_id, kind, manifest = _resolve(name)   # 400 / 404
            if manifest.get("status") == "probe":
                kind = "probe"

            def _refuse(reason: str, status_code: int = 422) -> JSONResponse:
                return JSONResponse(
                    status_code=status_code,
                    content={"status": "refused", "name": name,
                             "applied": False, "detail": reason})

            # a. typed confirm.
            if req.confirm_name != name or req.confirm_phrase != f"COMPACT-NOW {name}":
                raise HTTPException(
                    status_code=400,
                    detail=(f"confirmation failed: send confirm_name={name!r} and "
                            f'confirm_phrase="COMPACT-NOW {name}"'))

            # b. live read (also the live_state probe).
            state, live_state = _retrieve(agent_id)
            if live_state != "ok":
                return _refuse(f"live_state is {live_state!r} — cannot apply")

            # c. mid-turn safety (CONC-D): the in-process lock + cross-process
            #    turn lease now wrap ONLY the live run, via _guarded_mutation
            #    below (the model_apply / runtime_apply shape). The old standalone
            #    .locked() pre-check was removed to avoid a redundant double check.
            #    This is the highest-blast-radius member of the set: compact()
            #    rewrites the live in-context buffer, which a mid-turn prompt
            #    assembly may be reading.

            # d. lifecycle gate.
            gov = _derive_governance(manifest_status=manifest.get("status"),
                                     is_probe=(kind == "probe"))
            purpose_profile = gov["purpose_profile"]
            lifecycle_state = gov["lifecycle_state"]
            if kind == "probe":
                pm = _probe_manifest(name) or {}
                lifecycle_state = _derive_governance(
                    manifest_status=pm.get("status"), is_probe=True,
                )["lifecycle_state"]
            if purpose_profile not in ("prepared_home", "probe"):
                return _refuse(f"purpose_profile {purpose_profile!r} is not eligible")
            if lifecycle_state != "active":
                return _refuse(f"lifecycle_state {lifecycle_state!r} is not 'active'")

            # e. snapshot gate (self-satisfying, REQUIRED — clone /compaction/apply).
            #    Captures the pre-compaction state before the live buffer mutates.
            purpose = "probe" if kind == "probe" else "prepared_home"
            snap_parent = (probes_root / name / "snapshots" if kind == "probe"
                           else SNAPSHOTS_ENTITIES_ROOT / name)
            snapshot_id, _snap_err = _snapshot_gate(
                name, kind, req.snapshot_id, probes_root)
            if _snap_err is not None:
                return _refuse(_snap_err)

            return {"agent_id": agent_id, "snapshot_id": snapshot_id}

        def _mutate(prepared: dict) -> JSONResponse:
            # CONC-D: runs under the in-process lock + cross-process lease held by
            # _guarded_mutation. The before-counts, the compact() call, the
            # after-counts, and the durability verdict ALL stay here — the verdict
            # (persisted_after >= persisted_before, summary inserted, recent kept)
            # is only honest if nothing can run between the reads and the compact.
            # All gates ran lock-free in _prep.
            agent_id = prepared["agent_id"]
            snapshot_id = prepared["snapshot_id"]
            # f. RUN compaction now — stored settings, NO per-run override; never
            #    reset. g. read-back. A mid-run failure -> sanitized 500.
            compact_stage = "before"   # before / sent / done: what a failure may mean
            mutation_store = None
            mutation_key = None
            settled = False
            try:
                before_state = client.agents.retrieve(agent_id=agent_id)
                before_ids = list(getattr(before_state, "message_ids", None) or [])
                live_before = len(before_ids)
                persisted_before, _pbcap = _persisted_message_count(agent_id, before_ids)
                before_comp = _compaction_state_dict(before_state)
                before_llm = before_state.llm_config.model_dump()
                before_emb = _emb_dump(getattr(before_state, "embedding_config", None))
                before_system = getattr(before_state, "system", None) or ""
                try:
                    before_blocks = len(list(client.agents.blocks.list(agent_id=agent_id)))
                except Exception:
                    before_blocks = None

                import turn_store
                try:
                    mutation_store = turn_store.TurnStore(turn_lease.turn_store_path())
                    mutation_key = mutation_store.begin_mutation(
                        name, kind="compaction",
                        fields=turn_store.compaction_evidence(before_ids))
                except Exception as rec_err:
                    logger.warning("manual compact receipt could not be written (%s)",
                                   type(rec_err).__name__)
                    return JSONResponse(
                        status_code=500,
                        content={"status": "error", "name": name, "applied": False,
                                 "detail": "Compaction was not started. You may try again."})

                compact_stage = "sent"
                resp = one_shot_client(client).agents.messages.compact(
                    agent_id=agent_id, timeout=MANUAL_COMPACT_WAIT_S)
                compact_stage = "done"
                for _ in range(2):
                    try:
                        mutation_store.settle_mutation(*mutation_key, completed=True)
                        settled = True
                        break
                    except Exception as rec_err:
                        logger.warning("manual compact receipt could not be settled (%s)",
                                       type(rec_err).__name__)

                # W2: a successful compact must be checked on the next eligible
                # main-thread turn even at low fill, including after restart.
                # Queue before read-back: its failure cannot undo compaction.
                weather_check_saved = True
                try:
                    weather_path = being_config.resolve_within(
                        name, "Steward", "context_weather_state.json")
                    try:
                        weather_state = json.loads(weather_path.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        weather_state = {}
                    if not isinstance(weather_state, dict):
                        weather_state = {}
                    weather_state["force_beyond_check"] = True
                    being_config.atomic_write_text(
                        weather_path, json.dumps(weather_state, indent=2, sort_keys=True) + "\n")
                except Exception as e:
                    weather_check_saved = False
                    logger.warning("manual compact reminder save failed (%s)",
                                   type(e).__name__)

                after_state = client.agents.retrieve(agent_id=agent_id)
                after_ids = list(getattr(after_state, "message_ids", None) or [])
                live_after = len(after_ids)
                persisted_after, _pacap = _persisted_message_count(agent_id, after_ids)
                after_comp = _compaction_state_dict(after_state)
                after_llm = after_state.llm_config.model_dump()
                after_emb = _emb_dump(getattr(after_state, "embedding_config", None))
                after_system = getattr(after_state, "system", None) or ""
                try:
                    after_blocks = len(list(client.agents.blocks.list(agent_id=agent_id)))
                except Exception:
                    after_blocks = None
            except Exception as e:
                logger.warning("manual compact run failed (%s)", type(e).__name__)
                # A received HTTP error means the summarize handler has ended.
                # It must not keep the being paused. A lost answer (timeout,
                # dropped connection, crash) still leaves the receipt open.
                # The names are bound on the live route. The one-shot check
                # runs this handler alone, without them; a missing name is
                # not a second outcome.
                received = None
                try:
                    if (compact_stage == "sent" and isinstance(e, APIStatusError)
                            and mutation_store is not None and mutation_key is not None):
                        received = _settle_received_compaction_error(
                            mutation_store, mutation_key, client, agent_id,
                            before_ids, name)
                except NameError:
                    received = None
                if received is not None:
                    return received
                try:
                    _compaction_receipt_after(mutation_store, mutation_key,
                                              compact_stage, e)
                except NameError:
                    pass
                answered = False
                try:
                    answered = settled
                except NameError:
                    answered = False
                # Once the compact call has gone out, its outcome is unknown
                # unless it was provably refused or never reached Letta — and
                # a failure AFTER it returned means it did happen. A second
                # run would summarize the already-summarized context. A lost
                # answer leaves the receipt open, so every lease stays closed.
                if compact_stage == "done" and answered:
                    return JSONResponse(
                        status_code=500,
                        content={"status": "error", "name": name, "applied": True,
                                 "outcome": "answered",
                                 "detail": "Compaction was sent and Letta answered, "
                                           "but the check afterwards did not finish. "
                                           "It was not run again."})
                if compact_stage == "done" or (
                        compact_stage == "sent" and write_outcome_unknown(e)):
                    return JSONResponse(
                        status_code=500,
                        content={"status": "error", "name": name,
                                 "applied": None, "outcome": "unknown",
                                  "detail": "We could not tell whether compaction "
                                            "happened. New work stays paused until "
                                            "it is confirmed. If it stays paused, "
                                            "restart Letta, then press Finish "
                                            "checking in the Lounge. Read the notice."})
                return JSONResponse(
                    status_code=500,
                    content={"status": "error", "name": name, "applied": False,
                             "detail": "manual compaction did not complete; "
                                       "you may re-run it"})
            finally:
                try:
                    _compaction_receipt_abandon(mutation_store, mutation_key)
                except NameError:
                    pass

            # Counts/flags only — never the summary text or message ids.
            num_before = getattr(resp, "num_messages_before", None)
            num_after = getattr(resp, "num_messages_after", None)
            summary = getattr(resp, "summary", None)
            summary_length = len(summary) if isinstance(summary, str) else None

            before_set, after_set = set(before_ids), set(after_ids)
            new_ids = after_set - before_set            # inserted (expect the summary)
            summary_inserted = len(new_ids) >= 1
            recent = before_ids[-3:]
            recent_kept = all(mid in after_set for mid in recent) if recent else True
            # BUG-32: both counts saturate at the 1000-row cap for a long
            # history, so "after >= before" is vacuously true — blind exactly for
            # the long-history beings manual compaction targets. Report
            # durable:null (unverified) instead of a false all-clear.
            if _pbcap or _pacap:
                durable = None
            else:
                durable = (isinstance(persisted_before, int) and isinstance(persisted_after, int)
                           and persisted_after >= persisted_before)

            settings_unchanged = before_comp == after_comp
            llm_unchanged = before_llm == after_llm
            embedding_unchanged = before_emb == after_emb
            system_unchanged = before_system == after_system
            blocks_unchanged = before_blocks == after_blocks

            content = {
                "status": "ok", "name": name, "applied": True, "mode": "live",
                "snapshot_id": snapshot_id,
                "live_before": live_before, "live_after": live_after,
                "persisted_before": persisted_before, "persisted_after": persisted_after,
                "num_messages_before": num_before, "num_messages_after": num_after,
                "summary_length": summary_length,
                "summary_inserted": bool(summary_inserted),
                "recent_kept": bool(recent_kept),
                "durable": (None if durable is None else bool(durable)),
                "settings_unchanged": bool(settings_unchanged),
                "llm_config_unchanged": bool(llm_unchanged),
                "embedding_unchanged": bool(embedding_unchanged),
                "system_unchanged": bool(system_unchanged),
                "blocks_unchanged": bool(blocks_unchanged),
                "message": "Conversation compacted.",
            }
            warnings: list[str] = []
            if not settled:
                warnings.append("New work stays paused until the house confirms it.")
            if not weather_check_saved:
                warnings.append("The conversation was compacted, but the reminder "
                                "for the next conversation could not be saved.")
            if durable is None:
                warnings.append("durability unverified — history exceeds the "
                                "1000-row count cap")
            elif not durable:
                warnings.append("persisted history count did not confirm durability — review")
            if not recent_kept:
                warnings.append("most-recent messages were not all retained — review")
            if not summary_inserted:
                warnings.append("no summary appeared in the live buffer — nothing may have compacted")
            if not settings_unchanged:
                warnings.append("compaction settings changed unexpectedly")
            if not llm_unchanged:
                warnings.append("llm_config changed unexpectedly")
            if not embedding_unchanged:
                warnings.append("embedding config changed unexpectedly")
            if not system_unchanged:
                warnings.append("system prompt changed unexpectedly")
            if not blocks_unchanged:
                warnings.append("block count changed unexpectedly")
            if warnings:
                content["warning"] = "; ".join(warnings)
            return JSONResponse(status_code=200, content=content)

        # CONC-D: gates ran lock-free in _prep; the whole before-count / compact /
        # after-count / verdict sandwich runs under the in-process lock + cross-
        # process turn lease (default hold_lease=True — an in-process Letta
        # mutation, not a subprocess). A _prep refusal JSONResponse returns
        # directly, never touching the guard.
        prepared = await asyncio.to_thread(_prep)
        if isinstance(prepared, JSONResponse):
            return prepared
        agent_id = prepared["agent_id"]

        def _run() -> JSONResponse:
            # A plain callable: _guarded_mutation runs it on the owned job's
            # thread, under the lock + lease that job holds (I1).
            return _mutate(prepared)

        return await _guarded_mutation(name, agent_id, "compaction-manual", _run)

    @router.get("/agents/{name}/compaction/prompt/plan")
    async def compaction_prompt_plan(name: str) -> dict:
        """GATED seed endpoint for the summary-prompt editor. Returns the CURRENT
        compaction summarize-prompt TEXT (the editor needs it to populate its
        textarea) plus its length + hash + presence, the read-only
        `prompt_acknowledgement` value, the same eligibility gate as the other
        plans, and a mid-turn busy flag. The prompt TEXT is returned ONLY through
        this gated endpoint and is **never logged**. Pure read — _resolve + a
        single agents.retrieve (via _retrieve, which never raises); never updates,
        never 503/500. On a gone/unreachable agent it returns 200 with the prompt
        null and a live_state blocking reason. No agent_id."""
        _safe_name(name)

        def _work() -> dict:
            agent_id, kind, manifest = _resolve(name)
            if manifest.get("status") == "probe":
                kind = "probe"
            gov = _derive_governance(manifest_status=manifest.get("status"),
                                     is_probe=(kind == "probe"))
            purpose_profile = gov["purpose_profile"]
            lifecycle_state = gov["lifecycle_state"]
            if kind == "probe":
                pm = _probe_manifest(name) or {}
                lifecycle_state = _derive_governance(
                    manifest_status=pm.get("status"), is_probe=True,
                )["lifecycle_state"]

            state, live_state = _retrieve(agent_id)
            cd = _compaction_state_dict(state) if state is not None else {}
            prompt = cd.get("prompt")
            prompt_present = isinstance(prompt, str) and len(prompt) > 0
            prompt_length = len(prompt) if isinstance(prompt, str) else None

            # Mid-turn busy flag (best-effort; same lock the apply enforces).
            lock = get_lock(agent_id) if get_lock else None
            mid_turn_busy = bool(lock is not None and lock.locked())

            blocking: list[str] = []
            if live_state != "ok":
                blocking.append(f"live_state is {live_state!r} (must be 'ok')")
            if purpose_profile not in ("prepared_home", "probe"):
                blocking.append(
                    f"purpose_profile {purpose_profile!r} is not eligible")
            if lifecycle_state != "active":
                blocking.append(
                    f"lifecycle_state {lifecycle_state!r} is not 'active'")
            if mid_turn_busy:
                blocking.append("agent is busy (mid-turn)")

            return {
                "name": name,
                "kind": kind,
                "purpose_profile": purpose_profile,
                "lifecycle_state": lifecycle_state,
                "live_state": live_state,
                "mode": "dry-run",
                # The prompt TEXT is surfaced ONLY here (the gated editor seed) —
                # never logged; presence/length/hash accompany it.
                "prompt": prompt if isinstance(prompt, str) else None,
                "prompt_present": prompt_present,
                "prompt_length": prompt_length,
                "prompt_hash": _prompt_hash(prompt),
                "prompt_acknowledgement": cd.get("prompt_acknowledgement"),
                "mid_turn_busy": mid_turn_busy,
                "coupled_effects": [
                    "only the compaction summarize prompt changes",
                    "mode, sliding_window_percentage, clip_chars, summarizer model, "
                    "provider settings, llm_config, memory blocks, and embedding "
                    "are unchanged",
                ],
                "eligible_for_live_apply": not blocking,
                "blocking_reasons": blocking,
            }

        return await asyncio.to_thread(_work)

    @router.post("/agents/{name}/compaction/prompt/apply")
    async def compaction_prompt_apply(
        name: str, req: CompactionPromptApplyRequest
    ) -> JSONResponse:
        """Gated LIVE compaction summarize-prompt edit. Fail-closed — nothing
        mutates until EVERY gate passes, in order (cloned from system_apply;
        partial-merge write cloned from compaction_apply):
          a. typed confirm (confirm_phrase == "SUMMARY PROMPT <name>") -> 400,
          b. live read + live_state == ok (gone/unreachable -> 422),
          c. mid-turn guard -> sanitized 409 (CONC-D: the in-process lock +
             cross-process turn lease wrap the live mutation, via
             _guarded_mutation),
          d. lifecycle gate (purpose in {prepared_home, probe}, active) -> 422,
          e. no-op rejection (new text == current) -> 400,
          f. required self-satisfying snapshot gate -> 422 on failure,
          g. PARTIAL-MERGE write `agents.update(compaction_settings={"prompt": …})`
             ONLY — the 0.16.7 field-merge preserves `prompt_acknowledgement` and
             every other compaction setting (probe-confirmed); no other field and
             no `prompt_acknowledgement` is sent,
          h. read-back verify by length/hash/equality, plus every other compaction
             field (mode / sliding_window_percentage / clip_chars / model /
             provider presence) AND llm_config / embedding / system / block-count /
             tool-count / message-buffer preserved; sanitized 500 on a mid-call
             failure.

        The new/old prompt TEXT is NEVER echoed or logged — the response carries
        only lengths + hashes + char-diff counts + the preserved-field booleans +
        the snapshot_id. No agent_id, no manifest write (live-only)."""
        _safe_name(name)
        # A whitespace-only prompt is almost certainly a mistake; require at least
        # one non-space character.
        if not (req.prompt or "").strip():
            raise HTTPException(status_code=400,
                                detail="summarize prompt is required")

        script = Path(__file__).resolve().parent / "snapshot_create.py"
        repo_root = Path(__file__).resolve().parent.parent

        def _sanitize(text: str) -> str:
            safe: list[str] = []
            for raw in (text or "").splitlines():
                ln = raw.strip()
                if not ln or "/" in ln or "\\" in ln or "agent_id" in ln.lower():
                    continue
                for pfx in ("error:", "validation:"):
                    if ln.lower().startswith(pfx):
                        ln = ln[len(pfx):].strip()
                if ln:
                    safe.append(ln)
            return " ".join(safe).strip() or "snapshot creation failed"

        def _emb_dump(emb):
            if emb is None:
                return None
            if hasattr(emb, "model_dump"):
                return emb.model_dump(mode="json")
            return emb

        def _prep():
            agent_id, kind, manifest = _resolve(name)   # 400 / 404
            if manifest.get("status") == "probe":
                kind = "probe"

            def _refuse(reason: str, status_code: int = 422) -> JSONResponse:
                return JSONResponse(
                    status_code=status_code,
                    content={"status": "refused", "name": name,
                             "applied": False, "detail": reason})

            # a. typed confirm.
            if req.confirm_name != name or req.confirm_phrase != f"SUMMARY PROMPT {name}":
                raise HTTPException(
                    status_code=400,
                    detail=(f"confirmation failed: send confirm_name={name!r} and "
                            f'confirm_phrase="SUMMARY PROMPT {name}"'))

            # b. live read (also the live_state probe).
            state, live_state = _retrieve(agent_id)
            if live_state != "ok":
                return _refuse(f"live_state is {live_state!r} — cannot apply")
            current_prompt = _compaction_state_dict(state).get("prompt") or ""

            # c. mid-turn safety (CONC-D): the in-process lock + cross-process
            #    turn lease now wrap ONLY the live mutation, via _guarded_mutation
            #    below (the model_apply / runtime_apply shape). The old standalone
            #    .locked() pre-check was removed to avoid a redundant double check.

            # d. lifecycle gate.
            gov = _derive_governance(manifest_status=manifest.get("status"),
                                     is_probe=(kind == "probe"))
            purpose_profile = gov["purpose_profile"]
            lifecycle_state = gov["lifecycle_state"]
            if kind == "probe":
                pm = _probe_manifest(name) or {}
                lifecycle_state = _derive_governance(
                    manifest_status=pm.get("status"), is_probe=True,
                )["lifecycle_state"]
            if purpose_profile not in ("prepared_home", "probe"):
                return _refuse(f"purpose_profile {purpose_profile!r} is not eligible")
            if lifecycle_state != "active":
                return _refuse(f"lifecycle_state {lifecycle_state!r} is not 'active'")

            # e. no-op rejection (before the snapshot — don't snapshot a no-op).
            if req.prompt == current_prompt:
                raise HTTPException(
                    status_code=400,
                    detail="requested summarize prompt equals the current one (no-op)")

            # f. snapshot gate (self-satisfying, REQUIRED — clone /compaction/apply).
            purpose = "probe" if kind == "probe" else "prepared_home"
            snap_parent = (probes_root / name / "snapshots" if kind == "probe"
                           else SNAPSHOTS_ENTITIES_ROOT / name)
            snapshot_id, _snap_err = _snapshot_gate(
                name, kind, req.snapshot_id, probes_root)
            if _snap_err is not None:
                return _refuse(_snap_err)

            return {"agent_id": agent_id, "snapshot_id": snapshot_id,
                    "current_prompt": current_prompt}

        def _mutate(prepared: dict) -> JSONResponse:
            # CONC-D: runs under the in-process lock + cross-process lease held by
            # _guarded_mutation. The before-read + prompt merge write + after-read
            # + read-back verification all stay here (the before/after comparison
            # is only honest if nothing runs between them); all gates ran
            # lock-free in _prep.
            agent_id = prepared["agent_id"]
            snapshot_id = prepared["snapshot_id"]
            current_prompt = prepared["current_prompt"]

            # g. PARTIAL-MERGE write — ONLY the prompt field. 0.16.7 merges
            #    field-by-field (probe-confirmed), so prompt_acknowledgement + all
            #    other compaction settings are preserved untouched. A mid-write
            #    failure may leave a partial change; re-running converges -> 500.
            #    The prompt TEXT is never logged or placed in an error body.
            try:
                before_state = client.agents.retrieve(agent_id=agent_id)
                before_cd = _compaction_state_dict(before_state)
                before_pub = _compaction_public(before_cd)
                before_prompt = before_cd.get("prompt") or ""
                before_ack = before_cd.get("prompt_acknowledgement")
                before_llm = before_state.llm_config.model_dump()
                before_emb = _emb_dump(getattr(before_state, "embedding_config", None))
                before_system = getattr(before_state, "system", None) or ""
                try:
                    before_blocks = len(list(client.agents.blocks.list(agent_id=agent_id)))
                except Exception:
                    before_blocks = None
                try:
                    # BUG-31: dedupe-by-ID (the mandated count), so a spurious
                    # duplicate tools.list row can't fire a false "tool count
                    # changed" warning.
                    before_tools = len(_dedupe_tools(agent_id))
                except Exception:
                    before_tools = None
                mids_b = getattr(before_state, "message_ids", None)
                before_msgs = len(mids_b) if mids_b is not None else None

                client.agents.update(agent_id=agent_id,
                                     compaction_settings={"prompt": req.prompt})

                after_state = client.agents.retrieve(agent_id=agent_id)
                after_cd = _compaction_state_dict(after_state)
                after_pub = _compaction_public(after_cd)
                after_prompt = after_cd.get("prompt") or ""
                after_ack = after_cd.get("prompt_acknowledgement")
                after_llm = after_state.llm_config.model_dump()
                after_emb = _emb_dump(getattr(after_state, "embedding_config", None))
                after_system = getattr(after_state, "system", None) or ""
                try:
                    after_blocks = len(list(client.agents.blocks.list(agent_id=agent_id)))
                except Exception:
                    after_blocks = None
                try:
                    after_tools = len(_dedupe_tools(agent_id))   # BUG-31: dedupe-by-ID
                except Exception:
                    after_tools = None
                mids_a = getattr(after_state, "message_ids", None)
                after_msgs = len(mids_a) if mids_a is not None else None
            except Exception as e:
                logger.warning("compaction prompt apply update failed (%s)",
                               type(e).__name__)
                return JSONResponse(
                    status_code=500,
                    content={"status": "error", "name": name, "applied": False,
                             "detail": "summary prompt update failed; "
                                       "re-run to converge"})

            # h. read-back verification — lengths/hashes/booleans only, never text.
            changed = after_prompt != current_prompt
            prompt_took = (after_prompt == req.prompt)
            other_compaction_preserved = (
                after_pub["mode"] == before_pub["mode"]
                and after_pub["sliding_window_percentage"] == before_pub["sliding_window_percentage"]
                and after_pub["clip_chars"] == before_pub["clip_chars"]
                and after_pub["model"] == before_pub["model"]
                and after_pub["model_settings_present"] == before_pub["model_settings_present"])
            ack_preserved = (before_ack == after_ack)
            llm_unchanged = before_llm == after_llm
            embedding_unchanged = before_emb == after_emb
            system_unchanged = before_system == after_system
            blocks_unchanged = before_blocks == after_blocks
            tools_unchanged = before_tools == after_tools
            messages_unchanged = before_msgs == after_msgs
            # Char-level diff counts via difflib (counts only — no diff content
            # is returned or logged).
            sm = difflib.SequenceMatcher(a=current_prompt, b=after_prompt,
                                         autojunk=False)
            chars_added = chars_removed = 0
            for tag, i1, i2, j1, j2 in sm.get_opcodes():
                if tag in ("replace", "delete"):
                    chars_removed += (i2 - i1)
                if tag in ("replace", "insert"):
                    chars_added += (j2 - j1)

            if not prompt_took:
                return JSONResponse(
                    status_code=500,
                    content={"status": "error", "name": name, "applied": False,
                             "detail": "summary prompt did not read back as set"})

            content = {
                "status": "ok", "name": name, "applied": True, "mode": "live",
                "snapshot_id": snapshot_id,
                "before_length": len(current_prompt),
                "after_length": len(after_prompt),
                "before_hash": _prompt_hash(current_prompt),
                "after_hash": _prompt_hash(after_prompt),
                "chars_added": chars_added,
                "chars_removed": chars_removed,
                "changed": bool(changed),
                "prompt_took": bool(prompt_took),
                "other_compaction_preserved": bool(other_compaction_preserved),
                "prompt_acknowledgement_preserved": bool(ack_preserved),
                "llm_config_unchanged": bool(llm_unchanged),
                "embedding_unchanged": bool(embedding_unchanged),
                "system_unchanged": bool(system_unchanged),
                "blocks_unchanged": bool(blocks_unchanged),
                "tools_unchanged": bool(tools_unchanged),
                "messages_unchanged": bool(messages_unchanged),
                "message": "Compaction summary prompt updated.",
            }
            warnings: list[str] = []
            if not other_compaction_preserved:
                warnings.append("another compaction setting changed unexpectedly")
            if not ack_preserved:
                warnings.append("prompt_acknowledgement changed unexpectedly")
            if not llm_unchanged:
                warnings.append("llm_config changed unexpectedly")
            if not embedding_unchanged:
                warnings.append("embedding config changed unexpectedly")
            if not system_unchanged:
                warnings.append("system prompt changed unexpectedly")
            if not blocks_unchanged:
                warnings.append("block count changed unexpectedly")
            if not tools_unchanged:
                warnings.append("tool count changed unexpectedly")
            if not messages_unchanged:
                warnings.append("message buffer changed unexpectedly")
            if warnings:
                content["warning"] = "; ".join(warnings)
            return JSONResponse(status_code=200, content=content)

        # CONC-D: gates ran lock-free in _prep; the before-read + prompt merge
        # write + after-read + verification run under the in-process lock +
        # cross-process turn lease (default hold_lease=True — an in-process Letta
        # mutation, not a subprocess). A _prep refusal JSONResponse returns
        # directly, never touching the guard.
        prepared = await asyncio.to_thread(_prep)
        if isinstance(prepared, JSONResponse):
            return prepared
        agent_id = prepared["agent_id"]

        def _run() -> JSONResponse:
            # A plain callable: _guarded_mutation runs it on the owned job's
            # thread, under the lock + lease that job holds (I1).
            return _mutate(prepared)

        return await _courtesy_orientation_refresh(
            client, name, agent_id,
            await _guarded_mutation(name, agent_id, "compaction-prompt", _run))

    @router.get("/agents/{name}/system/plan")
    async def system_plan(name: str) -> dict:
        """Read-only system-instructions plan: current system-prompt LENGTH (not
        text), the same eligibility gate as the other plans, and a mid-turn busy
        flag. Pure read — _resolve + a single agents.retrieve (via _retrieve,
        which never raises); never updates, never 503/500. The system text is NOT
        returned here — the editor seeds from the existing /config payload (system
        prompt is non-secret in the inspector); this plan deals only in
        lengths/booleans. No agent_id."""
        _safe_name(name)

        def _work() -> dict:
            agent_id, kind, manifest = _resolve(name)
            if manifest.get("status") == "probe":
                kind = "probe"
            gov = _derive_governance(manifest_status=manifest.get("status"),
                                     is_probe=(kind == "probe"))
            purpose_profile = gov["purpose_profile"]
            lifecycle_state = gov["lifecycle_state"]
            if kind == "probe":
                pm = _probe_manifest(name) or {}
                lifecycle_state = _derive_governance(
                    manifest_status=pm.get("status"), is_probe=True,
                )["lifecycle_state"]

            state, live_state = _retrieve(agent_id)
            system_text = getattr(state, "system", None) if state is not None else None
            current_length = len(system_text) if isinstance(system_text, str) else None

            # Mid-turn busy flag (best-effort; same lock the apply enforces).
            lock = get_lock(agent_id) if get_lock else None
            mid_turn_busy = bool(lock is not None and lock.locked())

            blocking: list[str] = []
            if live_state != "ok":
                blocking.append(f"live_state is {live_state!r} (must be 'ok')")
            if purpose_profile not in ("prepared_home", "probe"):
                blocking.append(
                    f"purpose_profile {purpose_profile!r} is not eligible")
            if lifecycle_state != "active":
                blocking.append(
                    f"lifecycle_state {lifecycle_state!r} is not 'active'")
            if mid_turn_busy:
                blocking.append("agent is busy (mid-turn)")

            return {
                "name": name,
                "kind": kind,
                "purpose_profile": purpose_profile,
                "lifecycle_state": lifecycle_state,
                "live_state": live_state,
                "mode": "dry-run",
                "current_length": current_length,
                "mid_turn_busy": mid_turn_busy,
                "coupled_effects": [
                    "only the system prompt changes",
                    "llm_config (incl. max_reasoning_tokens), memory blocks, and "
                    "embedding config are unchanged",
                ],
                "eligible_for_live_apply": not blocking,
                "blocking_reasons": blocking,
            }

        return await asyncio.to_thread(_work)

    @router.post("/agents/{name}/system/apply")
    async def system_apply(name: str, req: SystemApplyRequest) -> JSONResponse:
        """Gated LIVE system-instructions edit. Fail-closed — nothing mutates
        until EVERY gate passes, in order:
          a. typed confirm (confirm_phrase == "INSTRUCTIONS <name>") -> 400,
          b. live read of current system + live_state (gone/unreachable -> 422),
          c. mid-turn lock -> 409 (best-effort, via the factory get_lock, as
             block_apply does),
          d. lifecycle gate (purpose in {prepared_home, probe}, active) -> 422,
          e. no-op rejection (new text == current) -> 400,
          f. required self-satisfying snapshot gate -> 422 on failure,
          g. agents.update(system=...) — a plain update; probe-confirmed on
             0.16.7 to change only the system prompt (llm_config incl.
             max_reasoning_tokens, blocks, embedding all preserved),
          h. read-back verify + sanitized 500 on a mid-call failure,
          i. recompile, so the being reads the new instructions from its next
             turn (best-effort; `in_view` in the response, a warning if false).

        The new/old system TEXT is never echoed or logged — the response carries
        only lengths + char-diff counts (chars added/removed), the snapshot_id,
        and the model_unchanged / embedding_unchanged read-back flags. No
        agent_id, no manifest write (live-only)."""
        _safe_name(name)
        # A whitespace-only system prompt is almost certainly a mistake; require
        # at least one non-space character.
        if not (req.system or "").strip():
            raise HTTPException(status_code=400, detail="system prompt is required")

        script = Path(__file__).resolve().parent / "snapshot_create.py"
        repo_root = Path(__file__).resolve().parent.parent

        def _sanitize(text: str) -> str:
            safe: list[str] = []
            for raw in (text or "").splitlines():
                ln = raw.strip()
                if not ln or "/" in ln or "\\" in ln or "agent_id" in ln.lower():
                    continue
                for pfx in ("error:", "validation:"):
                    if ln.lower().startswith(pfx):
                        ln = ln[len(pfx):].strip()
                if ln:
                    safe.append(ln)
            return " ".join(safe).strip() or "snapshot creation failed"

        def _prep():
            agent_id, kind, manifest = _resolve(name)   # 400 / 404
            if manifest.get("status") == "probe":
                kind = "probe"

            def _refuse(reason: str, status_code: int = 422) -> JSONResponse:
                return JSONResponse(
                    status_code=status_code,
                    content={"status": "refused", "name": name,
                             "applied": False, "detail": reason})

            # a. typed confirm.
            if req.confirm_name != name or req.confirm_phrase != f"INSTRUCTIONS {name}":
                raise HTTPException(
                    status_code=400,
                    detail=(f"confirmation failed: send confirm_name={name!r} and "
                            f'confirm_phrase="INSTRUCTIONS {name}"'))

            # b. live read of the current system prompt (also the live_state probe).
            state, live_state = _retrieve(agent_id)
            if live_state != "ok":
                return _refuse(f"live_state is {live_state!r} — cannot apply")
            current_system = getattr(state, "system", None) or ""

            # c. mid-turn safety (CONC-B): the in-process lock + cross-process turn
            #    lease now wrap ONLY the live mutation, via _guarded_mutation below
            #    (the model_apply / runtime_apply shape). The old standalone
            #    .locked() pre-check was removed to avoid a redundant double check.

            # d. lifecycle gate.
            gov = _derive_governance(manifest_status=manifest.get("status"),
                                     is_probe=(kind == "probe"))
            purpose_profile = gov["purpose_profile"]
            lifecycle_state = gov["lifecycle_state"]
            if kind == "probe":
                pm = _probe_manifest(name) or {}
                lifecycle_state = _derive_governance(
                    manifest_status=pm.get("status"), is_probe=True,
                )["lifecycle_state"]
            if purpose_profile not in ("prepared_home", "probe"):
                return _refuse(f"purpose_profile {purpose_profile!r} is not eligible")
            if lifecycle_state != "active":
                return _refuse(f"lifecycle_state {lifecycle_state!r} is not 'active'")

            # e. no-op rejection (before the snapshot — don't snapshot a no-op).
            if req.system == current_system:
                raise HTTPException(
                    status_code=400,
                    detail="requested system prompt equals the current one (no-op)")

            # f. snapshot gate (self-satisfying, REQUIRED — identity-affecting).
            purpose = "probe" if kind == "probe" else "prepared_home"
            snap_parent = (probes_root / name / "snapshots" if kind == "probe"
                           else SNAPSHOTS_ENTITIES_ROOT / name)
            snapshot_id, _snap_err = _snapshot_gate(
                name, kind, req.snapshot_id, probes_root)
            if _snap_err is not None:
                return _refuse(_snap_err)

            return {"agent_id": agent_id, "state": state,
                    "current_system": current_system, "snapshot_id": snapshot_id}

        def _mutate(prepared: dict) -> JSONResponse:
            # CONC-B: runs under the in-process lock + cross-process lease held by
            # _guarded_mutation. Only the live update + read-back is here; all
            # gates ran lock-free in _prep.
            agent_id = prepared["agent_id"]
            state = prepared["state"]
            current_system = prepared["current_system"]
            snapshot_id = prepared["snapshot_id"]
            # g. Mutate — plain update(system=...). Probe-confirmed on 0.16.7 to
            #    change only the system prompt (llm_config incl.
            #    max_reasoning_tokens, blocks, embedding all preserved); we still
            #    read back and verify those invariants. A mid-call failure may
            #    leave a partial change; re-running converges -> sanitized 500.
            #    The system TEXT is never logged or placed in an error body.
            try:
                before_llm = state.llm_config
                before_handle = (getattr(before_llm, "handle", None)
                                 or getattr(before_llm, "model", None))
                before_emb = getattr(state, "embedding_config", None)

                client.agents.update(agent_id=agent_id, system=req.system)

                after_state = client.agents.retrieve(agent_id=agent_id)
                after_system = getattr(after_state, "system", None) or ""
                after_llm = after_state.llm_config
                after_handle = (getattr(after_llm, "handle", None)
                                or getattr(after_llm, "model", None))
                after_emb = getattr(after_state, "embedding_config", None)
            except Exception as e:
                logger.warning("system apply update failed (%s)", type(e).__name__)
                return JSONResponse(
                    status_code=500,
                    content={"status": "error", "name": name, "applied": False,
                             "detail": "system update failed; re-run to converge"})

            # i. the new instructions into the being's view. Letta 0.16.8
            #    stores the new system prompt but does not rebuild the system
            #    message the model reads (only a memory edit, a block PATCH,
            #    compaction or a recompile does — confirmed live 2026-09-29),
            #    so without this the being keeps reading the old instructions.
            #    Best-effort: the update above already took, and a re-run would
            #    be refused as a no-op, so a failure is reported, never a 500.
            in_view = False
            try:
                client.agents.recompile(agent_id=agent_id)
                in_view = True
            except Exception as e:
                logger.warning("system apply recompile failed (%s)", type(e).__name__)
            threads_note = _profile_threads_note(name)

            def _emb_dump(emb):
                if emb is None:
                    return None
                if hasattr(emb, "model_dump"):
                    return emb.model_dump(mode="json")
                return emb

            # Read-back verification — lengths/booleans/counts only, never text.
            changed = after_system != current_system
            # BUG-29: verify the stored value equals what was ASKED, not merely
            # that it differs from before — a truncated/normalized write reads
            # back "changed" but not "took".
            took = after_system == req.system
            model_unchanged = before_handle == after_handle
            embedding_unchanged = _emb_dump(before_emb) == _emb_dump(after_emb)
            # Char-level diff counts via difflib (counts only — no diff content
            # is returned or logged).
            sm = difflib.SequenceMatcher(a=current_system, b=after_system,
                                         autojunk=False)
            chars_added = chars_removed = 0
            for tag, i1, i2, j1, j2 in sm.get_opcodes():
                if tag in ("replace", "delete"):
                    chars_removed += (i2 - i1)
                if tag in ("replace", "insert"):
                    chars_added += (j2 - j1)

            if not took:
                return JSONResponse(
                    status_code=500,
                    content={"status": "error", "name": name, "applied": False,
                             "detail": "system prompt did not read back as set"})

            content = {
                "status": "ok", "name": name, "applied": True, "mode": "live",
                "snapshot_id": snapshot_id,
                "before_length": len(current_system),
                "after_length": len(after_system),
                "chars_added": chars_added,
                "chars_removed": chars_removed,
                "changed": bool(changed),
                "took": bool(took),
                "model_unchanged": bool(model_unchanged),
                "embedding_unchanged": bool(embedding_unchanged),
                "in_view": in_view,
                "message": "System instructions updated.",
            }
            warnings: list[str] = []
            if not in_view:
                warnings.append("new instructions not yet in the being's view — "
                                "the next block save, memory edit or compaction "
                                "brings them in")
            if threads_note:
                warnings.append(threads_note)
            if not model_unchanged:
                warnings.append("model handle changed unexpectedly")
            if not embedding_unchanged:
                warnings.append("embedding config changed unexpectedly")
            if warnings:
                content["warning"] = "; ".join(warnings)
            return JSONResponse(status_code=200, content=content)

        # CONC-B: gates ran lock-free in _prep; the live update + read-back run
        # under the in-process lock + cross-process turn lease (default
        # hold_lease=True — an in-process Letta mutation, not a subprocess).
        prepared = await asyncio.to_thread(_prep)
        if isinstance(prepared, JSONResponse):
            return prepared
        agent_id = prepared["agent_id"]

        def _run() -> JSONResponse:
            # A plain callable: _guarded_mutation runs it on the owned job's
            # thread, under the lock + lease that job holds (I1).
            return _mutate(prepared)

        return await _guarded_mutation(name, agent_id, "system-apply", _run)

    @router.get("/agents/{name}/large-input-policy/plan")
    async def large_input_policy_plan(name: str) -> dict:
        """Read-only large-input-policy plan: the effective per-being chat-intake
        policy (mode + threshold), each field tagged per-being vs inherited from
        the global default; the global default itself; the planned_modes list,
        each with a one-line reason (warn is not yet selectable; route_to_file is
        now selectable and also appears in selectable_modes); threshold
        bounds; eligibility + blocking_reasons; and a mid-turn busy flag. Pure
        read — _resolve + a single agents.retrieve (via _retrieve, never raises) +
        a local config read; never updates, never 503/500.

        This is Hearth-side config and IS now enforced on the converse path
        (`enforced: true`; per-being, with a global-default fallback). No agent_id
        / secret — only the policy scalars, sources, and booleans."""
        _safe_name(name)

        def _work() -> dict:
            agent_id, kind, manifest = _resolve(name)
            # Probe-vs-being correction: a probe's beings_root scaffold wins
            # resolution (kind="being"); correct it to "probe" via status.
            if manifest.get("status") == "probe":
                kind = "probe"
            gov = _derive_governance(manifest_status=manifest.get("status"),
                                     is_probe=(kind == "probe"))
            purpose_profile = gov["purpose_profile"]
            lifecycle_state = gov["lifecycle_state"]
            if kind == "probe":
                pm = _probe_manifest(name) or {}
                lifecycle_state = _derive_governance(
                    manifest_status=pm.get("status"), is_probe=True,
                )["lifecycle_state"]

            state, live_state = _retrieve(agent_id)
            gdefault = _global_input_policy()
            # The policy lives on the authoritative beings_root manifest — the same
            # file _resolve loaded (a prepared home's manifest, or a probe's v1
            # scaffold). manifest carries the block if one was written.
            block = manifest.get("large_input_policy")
            nb = _norm_input_block(block)
            per_being_set = (nb["mode"] is not None) or (nb["threshold"] is not None)
            eff = _effective_input_policy(block, gdefault)

            lock = get_lock(agent_id) if get_lock else None
            mid_turn_busy = bool(lock is not None and lock.locked())

            blocking: list[str] = []
            if live_state != "ok":
                blocking.append(f"live_state is {live_state!r} (must be 'ok')")
            if purpose_profile not in ("prepared_home", "probe"):
                blocking.append(
                    f"purpose_profile {purpose_profile!r} is not eligible")
            if lifecycle_state != "active":
                blocking.append(
                    f"lifecycle_state {lifecycle_state!r} is not 'active'")

            return {
                "name": name,
                "kind": kind,
                "purpose_profile": purpose_profile,
                "lifecycle_state": lifecycle_state,
                "live_state": live_state,
                "mode": "dry-run",
                "effective": eff,
                "per_being_set": bool(per_being_set),
                "global_default": {
                    "mode": gdefault["mode"],
                    "threshold": gdefault["threshold"],
                    "enabled": gdefault["enabled"],
                },
                "selectable_modes": list(_INPUT_POLICY_MODES),
                "planned_modes": [
                    {"mode": "warn", "selectable": False,
                     "reason": "needs a non-blocking warning channel on the "
                               "converse path (not built yet)"},
                    {"mode": "route_to_file", "selectable": True,
                     "reason": "parks an oversized message in full to the being's "
                               "Memory/inbox and hands the being a pointer to read it"},
                ],
                "threshold_bounds": {"min": _INPUT_POLICY_MIN_THRESHOLD,
                                     "max": _INPUT_POLICY_MAX_THRESHOLD},
                "enforced": True,
                "note": ("Enforced on the converse path: chat intake is checked "
                         "against this per-being policy, with a global-default "
                         "fallback."),
                "mid_turn_busy": mid_turn_busy,
                "eligible_for_live_apply": not blocking,
                "blocking_reasons": blocking,
            }

        return await asyncio.to_thread(_work)

    @router.post("/agents/{name}/large-input-policy/apply")
    async def large_input_policy_apply(
        name: str, req: LargeInputPolicyApplyRequest
    ) -> JSONResponse:
        """Gated LIVE large-input-policy edit — Hearth-side manifest config. It
        writes ONLY a `large_input_policy` block to the entity's authoritative
        `beings_root/<name>.yaml` manifest; it does **NOT** touch Letta agent state
        but **IS now enforced** on the converse path (per-being, with a
        global-default fallback). Gate order:
          a. typed confirm (confirm_phrase == "INPUT POLICY <name>") -> 400,
          b. live read + live_state == ok -> 422,
          d. lifecycle gate (purpose in {prepared_home, probe}, active) -> 422,
          e. validation: mode in {allow, block, route_to_file} accepted (only
             warn rejected as planned-not-selectable -> 400); threshold, if given,
             a positive int in
             [_INPUT_POLICY_MIN_THRESHOLD, _INPUT_POLICY_MAX_THRESHOLD] (else 400),
          f. no-op rejection (requested block == current stored block) -> 400,
          g. ADDITIVE manifest read-merge-write of the `large_input_policy` block
             only (all other manifest keys preserved), cloned from model/apply —
             a write failure is non-fatal: 200 with `manifest_recorded: false` +
             a warning, **never a 500**,
          h. read-back verify the block persisted and every other key is preserved.

        NO snapshot gate (this is reversible Hearth config, not agent memory). NO
        mid-turn lock: the write is Hearth-side, doesn't touch Letta or the live
        message buffer, and is only read at the next converse turn — a lock would
        protect nothing here. The response is REDACTED: effective before/after +
        the requested block + booleans + the global default; never a manifest key,
        agent_id, or secret."""
        _safe_name(name)

        def _work() -> JSONResponse:
            agent_id, kind, manifest = _resolve(name)   # 400 / 404
            if manifest.get("status") == "probe":
                kind = "probe"

            def _refuse(reason: str, status_code: int = 422) -> JSONResponse:
                return JSONResponse(
                    status_code=status_code,
                    content={"status": "refused", "name": name,
                             "applied": False, "detail": reason})

            # a. typed confirm.
            if req.confirm_name != name or req.confirm_phrase != f"INPUT POLICY {name}":
                raise HTTPException(
                    status_code=400,
                    detail=(f"confirmation failed: send confirm_name={name!r} and "
                            f'confirm_phrase="INPUT POLICY {name}"'))

            # b. live read (also the live_state probe).
            state, live_state = _retrieve(agent_id)
            if live_state != "ok":
                return _refuse(f"live_state is {live_state!r} — cannot apply")

            # d. lifecycle gate.
            gov = _derive_governance(manifest_status=manifest.get("status"),
                                     is_probe=(kind == "probe"))
            purpose_profile = gov["purpose_profile"]
            lifecycle_state = gov["lifecycle_state"]
            if kind == "probe":
                pm = _probe_manifest(name) or {}
                lifecycle_state = _derive_governance(
                    manifest_status=pm.get("status"), is_probe=True,
                )["lifecycle_state"]
            if purpose_profile not in ("prepared_home", "probe"):
                return _refuse(f"purpose_profile {purpose_profile!r} is not eligible")
            if lifecycle_state != "active":
                return _refuse(f"lifecycle_state {lifecycle_state!r} is not 'active'")

            # e. validation — mode.
            if req.mode in _INPUT_POLICY_PLANNED_MODES:
                raise HTTPException(
                    status_code=400,
                    detail=(f"mode {req.mode!r} is planned but not selectable yet"))
            if req.mode not in _INPUT_POLICY_MODES:
                raise HTTPException(
                    status_code=400,
                    detail="mode must be 'allow', 'block', or 'route_to_file'")
            # threshold (optional; positive int in bounds, or null to inherit).
            thr = req.threshold
            if thr is not None and not (
                    isinstance(thr, int) and not isinstance(thr, bool)
                    and _INPUT_POLICY_MIN_THRESHOLD <= thr <= _INPUT_POLICY_MAX_THRESHOLD):
                raise HTTPException(
                    status_code=400,
                    detail=(f"threshold must be a positive integer in "
                            f"[{_INPUT_POLICY_MIN_THRESHOLD}, "
                            f"{_INPUT_POLICY_MAX_THRESHOLD}] or null"))
            requested_block = {"mode": req.mode, "threshold": thr}

            # f. no-op rejection (requested == current stored block, normalized).
            current_block = manifest.get("large_input_policy")
            if _norm_input_block(current_block) == _norm_input_block(requested_block):
                raise HTTPException(
                    status_code=400,
                    detail="requested policy equals the current one (no-op)")

            gdefault = _global_input_policy()
            before_eff = _effective_input_policy(current_block, gdefault)

            # g. ADDITIVE manifest read-merge-write (clone of model/apply). Only the
            #    large_input_policy block is set; every other key is preserved. A
            #    write failure is non-fatal -> manifest_recorded=false + warning,
            #    never a 500 (nothing else happened — this is Hearth-side only).
            manifest_recorded = True
            warning = None
            other_keys_preserved = True
            after_block = None
            try:
                # GPT-NEW-005: locked read-modify-write. The merge sets ONLY
                # large_input_policy on a fresh read, so every other key is
                # preserved by construction, and mutate_manifest's own read-back
                # (h.) confirms the write landed. Fail-soft preserved.
                def _mut(data):
                    data["large_input_policy"] = requested_block
                written = being_config.mutate_manifest(name, _mut, root=beings_root)
                after_block = written.get("large_input_policy")
                other_keys_preserved = True   # merge touches only large_input_policy
            except Exception as e:
                logger.warning("input-policy apply manifest write failed (%s)",
                               type(e).__name__)
                manifest_recorded = False
                warning = "policy could not be recorded to the manifest; nothing changed"

            took = manifest_recorded and (
                _norm_input_block(after_block) == _norm_input_block(requested_block))
            after_eff = _effective_input_policy(
                after_block if manifest_recorded else current_block, gdefault)

            content = {
                "status": "ok", "name": name,
                "applied": bool(manifest_recorded and took), "mode": "live",
                "before": before_eff,
                "after": after_eff,
                "requested": {"mode": req.mode, "threshold": thr},
                "changed": bool(took),
                "manifest_recorded": bool(manifest_recorded),
                "other_keys_preserved": bool(other_keys_preserved),
                "global_default": {
                    "mode": gdefault["mode"],
                    "threshold": gdefault["threshold"],
                    "enabled": gdefault["enabled"],
                },
                "enforced": True,
                "message": ("Large-input policy updated." if (manifest_recorded and took)
                            else "Large-input policy could not be recorded."),
            }
            warns: list[str] = []
            if not manifest_recorded:
                warns.append(warning or "manifest write failed")
            elif not took:
                warns.append("policy did not read back as set")
            if manifest_recorded and not other_keys_preserved:
                warns.append("other manifest keys changed unexpectedly")
            if warns:
                content["warning"] = "; ".join(warns)
            return JSONResponse(status_code=200, content=content)

        return await asyncio.to_thread(_work)

    @router.get("/agents/{name}/profiles/create/plan")
    async def profile_create_plan(
        name: str, label: str | None = None, model: str | None = None,
        role: str | None = None, editable_blocks: str | None = None,
    ) -> dict:
        """Read-only create-a-conversation-profile plan: the being's existing
        profiles (label-facing) vs the single profile that would be appended,
        with label-availability + model allow-list validation and the SAME
        eligibility gate as /large-input-policy/plan. Pure read — _resolve + a
        single agents.retrieve (via _retrieve, never raises) + a local
        model_options.json read; never writes, never 503/500.

        Hearth-side manifest config (the apply writes ONLY the
        conversation_profiles list, via the atomic being_config.upsert_profile
        writer; it creates NO Letta thread or conversation_id). No agent_id /
        conversation_id / secret — only labels, model handles, role text, and
        booleans. `editable_blocks` is a comma-joined soft-hint list of block
        LABELS (preview only)."""
        _safe_name(name)

        def _work() -> dict:
            agent_id, kind, manifest = _resolve(name)
            # Probe-vs-being correction (mirrors /large-input-policy/plan).
            if manifest.get("status") == "probe":
                kind = "probe"
            gov = _derive_governance(manifest_status=manifest.get("status"),
                                     is_probe=(kind == "probe"))
            purpose_profile = gov["purpose_profile"]
            lifecycle_state = gov["lifecycle_state"]
            if kind == "probe":
                pm = _probe_manifest(name) or {}
                lifecycle_state = _derive_governance(
                    manifest_status=pm.get("status"), is_probe=True,
                )["lifecycle_state"]

            state, live_state = _retrieve(agent_id)

            # Existing profiles (label-facing; the conversation_id is structurally
            # never read here). Built from the _resolve manifest so it is uniform
            # for a being and a probe scaffold — mirrors /large-input-policy
            # reading manifest.get rather than re-loading.
            existing = manifest.get("conversation_profiles")
            existing_labels: list[str] = []
            existing_preview: list[dict] = []
            if isinstance(existing, list):
                for e in existing:
                    if not isinstance(e, dict):
                        continue
                    elabel = e.get("label")
                    if not isinstance(elabel, str) or not elabel.strip():
                        continue
                    existing_labels.append(elabel.strip())
                    emodel = e.get("model")
                    erole = e.get("role")
                    existing_preview.append({
                        "label": elabel.strip(),
                        "model": (emodel.strip()
                                  if isinstance(emodel, str) and emodel.strip()
                                  else None),
                        "role": (erole.strip()
                                 if isinstance(erole, str) and erole.strip()
                                 else None),
                    })

            req_label = (label or "").strip()
            req_model = (model or "").strip()
            req_role = (role or "").strip()
            req_blocks = [b.strip() for b in (editable_blocks or "").split(",")
                          if b.strip()]

            # Allow-list (filesystem; independent of Letta). Empty / missing ->
            # unavailable, so model_in_allow_list stays null.
            allow = _load_model_allowlist()
            if not req_model or not allow:
                model_in_allow_list = None
            else:
                model_in_allow_list = req_model in allow
            label_available = bool(req_label) and req_label not in existing_labels

            # Eligibility gate — large-input-policy's gate plus profile-specific
            # checks (label present + available, model present + allow-listed).
            blocking: list[str] = []
            if live_state != "ok":
                blocking.append(f"live_state is {live_state!r} (must be 'ok')")
            if purpose_profile not in ("prepared_home", "probe"):
                blocking.append(
                    f"purpose_profile {purpose_profile!r} is not eligible")
            if lifecycle_state != "active":
                blocking.append(
                    f"lifecycle_state {lifecycle_state!r} is not 'active'")
            if not req_label:
                blocking.append("no profile label specified")
            elif req_label in existing_labels:
                blocking.append(
                    f"a profile labelled {req_label!r} already exists")
            if not req_model:
                blocking.append("no model specified")
            elif model_in_allow_list is None:
                blocking.append(
                    "model allow-list unavailable — cannot validate the model")
            elif model_in_allow_list is False:
                blocking.append(
                    f"model {req_model!r} is not in the allow-list")

            return {
                "name": name,
                "kind": kind,
                "purpose_profile": purpose_profile,
                "lifecycle_state": lifecycle_state,
                "live_state": live_state,
                "mode": "dry-run",
                "existing_profiles": existing_preview,
                "existing_count": len(existing_labels),
                "profile_to_add": {
                    "label": req_label or None,
                    "model": req_model or None,
                    "role": req_role or None,
                    "editable_blocks": req_blocks,
                },
                "label_available": label_available,
                "model_in_allow_list": model_in_allow_list,
                "coupled_effects": [
                    "a new conversation thread is created lazily on first entry "
                    "(no thread or conversation_id is created now)",
                    "the pinned model takes effect when the thread is first entered",
                    "agent-level settings (context window, blocks, embedding) "
                    "are unchanged",
                ],
                "eligible_for_live_apply": not blocking,
                "blocking_reasons": blocking,
            }

        return await asyncio.to_thread(_work)

    @router.post("/agents/{name}/profiles/create/apply")
    async def profile_create_apply(
        name: str, req: ProfileCreateRequest
    ) -> JSONResponse:
        """Gated create of a NEW conversation profile — Hearth-side manifest
        config. Appends ONE entry to the being's `conversation_profiles` list via
        the atomic being_config.upsert_profile writer (temp-file + os.replace);
        it does NOT touch Letta agent state and creates NO conversation_id (the
        thread is created lazily on first /api/profiles/enter). Gate order mirrors
        /large-input-policy/apply:
          a. typed confirm (confirm_phrase == "ADD PROFILE <name>") -> 400,
          b. label non-empty -> 400,
          c. live read + live_state == ok -> 422,
          d. lifecycle gate (purpose in {prepared_home, probe}, active) -> 422,
          e. model present + in model_options.json allow-list (unavailable -> 422;
             not in list -> 400),
          f. label not already present on the being -> 400 (upsert re-checks),
          g. atomic append via being_config.upsert_profile (ValueError -> 400; any
             other write error -> 422, nothing changed — the write is atomic),
          h. read-back verify (label-facing) the label now resolves with the
             requested model.

        NO snapshot gate (reversible Hearth config, not agent memory). NO mid-turn
        lock (the write is Hearth-side; the new profile is only read at the next
        enter/converse). The response is REDACTED: the label, model, role,
        editable_blocks, and before/after counts — never a conversation_id (none
        exists), agent_id, or secret."""
        _safe_name(name)

        def _work() -> JSONResponse:
            agent_id, kind, manifest = _resolve(name)   # 400 / 404
            if manifest.get("status") == "probe":
                kind = "probe"

            def _refuse(reason: str, status_code: int = 422) -> JSONResponse:
                return JSONResponse(
                    status_code=status_code,
                    content={"status": "refused", "name": name,
                             "applied": False, "detail": reason})

            # a. typed confirm.
            if req.confirm_name != name or req.confirm_phrase != f"ADD PROFILE {name}":
                raise HTTPException(
                    status_code=400,
                    detail=(f"confirmation failed: send confirm_name={name!r} and "
                            f'confirm_phrase="ADD PROFILE {name}"'))

            # b. label non-empty.
            req_label = (req.label or "").strip()
            if not req_label:
                raise HTTPException(status_code=400, detail="label is required")

            # c. live read (also the live_state probe).
            state, live_state = _retrieve(agent_id)
            if live_state != "ok":
                return _refuse(f"live_state is {live_state!r} — cannot apply")

            # d. lifecycle gate.
            gov = _derive_governance(manifest_status=manifest.get("status"),
                                     is_probe=(kind == "probe"))
            purpose_profile = gov["purpose_profile"]
            lifecycle_state = gov["lifecycle_state"]
            if kind == "probe":
                pm = _probe_manifest(name) or {}
                lifecycle_state = _derive_governance(
                    manifest_status=pm.get("status"), is_probe=True,
                )["lifecycle_state"]
            if purpose_profile not in ("prepared_home", "probe"):
                return _refuse(f"purpose_profile {purpose_profile!r} is not eligible")
            if lifecycle_state != "active":
                return _refuse(f"lifecycle_state {lifecycle_state!r} is not 'active'")

            # e. model present + allow-listed.
            req_model = (req.model or "").strip()
            if not req_model:
                raise HTTPException(status_code=400, detail="model is required")
            allow = _load_model_allowlist()
            if not allow:
                return _refuse("model allow-list unavailable — cannot validate")
            if req_model not in allow:
                raise HTTPException(
                    status_code=400,
                    detail="requested model is not in the allow-list")

            # f. label availability (pre-check for a clean 400; upsert re-checks).
            existing = manifest.get("conversation_profiles")
            existing_labels = [
                e["label"].strip() for e in existing
                if isinstance(e, dict) and isinstance(e.get("label"), str)
                and e["label"].strip()
            ] if isinstance(existing, list) else []
            count_before = len(existing_labels)
            if req_label in existing_labels:
                raise HTTPException(
                    status_code=400,
                    detail="a profile with that label already exists")

            req_role = (req.role or "").strip() or None
            req_blocks = [b.strip() for b in (req.editable_blocks or [])
                          if isinstance(b, str) and b.strip()]

            # g. atomic append (being_config.upsert_profile; conversation_id=None —
            #    the thread is created lazily on first enter). ValueError (empty /
            #    duplicate label) -> 400; any other write error -> 422 (nothing
            #    changed; the write is atomic).
            try:
                being_config.upsert_profile(
                    name, req_label, model=req_model, role=req_role,
                    editable_blocks=req_blocks, conversation_id=None)
            except ValueError as e:
                raise HTTPException(status_code=400, detail=error_surface.validation_detail(
                    logger, e, stage="profile_write", being=name))
            except Exception as e:
                logger.warning("profile create write failed (%s)", type(e).__name__)
                return _refuse("profile could not be recorded to the manifest; "
                               "nothing changed")

            # h. read-back verify (label-facing; never reads a conversation_id).
            applied = False
            after_model = None
            count_after = count_before
            try:
                after = being_config.conversation_profiles(name)
                count_after = len(after)
                for p in after:
                    if p.get("label") == req_label:
                        applied = True
                        after_model = p.get("model")
                        break
            except Exception as e:
                logger.warning("profile create read-back failed (%s)",
                               type(e).__name__)

            content = {
                "status": "ok", "name": name,
                "applied": bool(applied), "mode": "live",
                "label": req_label,
                "model": after_model if applied else req_model,
                "role": req_role,
                "editable_blocks": req_blocks,
                "profile_count_before": count_before,
                "profile_count_after": count_after,
                "message": ("Conversation profile created." if applied
                            else "Profile write did not read back as created."),
            }
            if not applied:
                content["warning"] = "profile did not read back as created"
            return JSONResponse(status_code=200, content=content)

        return await asyncio.to_thread(_work)

    def _existing_profile_labels(manifest: dict) -> list[str]:
        """Label-facing list of a being's existing profile labels (manifest
        read; structurally never a conversation_id). Shared by the light edit
        endpoints below."""
        existing = manifest.get("conversation_profiles")
        if not isinstance(existing, list):
            return []
        return [e["label"].strip() for e in existing
                if isinstance(e, dict) and isinstance(e.get("label"), str)
                and e["label"].strip()]

    @router.post("/agents/{name}/profiles/rename/apply")
    async def profile_rename_apply(
        name: str, req: ProfileRenameRequest
    ) -> dict:
        """LIGHT rename of an EXISTING conversation profile — Hearth-side manifest
        config. One-click (no typed phrase / plan): renames in place via the
        atomic being_config.rename_profile (temp + os.replace); every sibling
        field (conversation_id, model, role, editable_blocks, life_log_append)
        carries across untouched. It does NOT touch the live thread or Letta agent
        state. Validation: old label resolves (404), new label non-empty (400)
        and — if changed — not already taken (400). The response is REDACTED:
        the new + previous labels and the total count — never a conversation_id
        (none is read), agent_id, or secret."""
        _safe_name(name)

        def _work() -> dict:
            _agent_id, _kind, manifest = _resolve(name)   # 400 / 404
            old = (req.label or "").strip()
            new = (req.new_label or "").strip()
            if not old:
                raise HTTPException(status_code=400, detail="label is required")
            if not new:
                raise HTTPException(status_code=400, detail="new_label is required")
            labels = _existing_profile_labels(manifest)
            if old not in labels:
                raise HTTPException(
                    status_code=404, detail=f"unknown profile label: {old}")
            if new != old and new in labels:
                raise HTTPException(
                    status_code=400,
                    detail="a profile with that label already exists")
            try:
                being_config.rename_profile(name, old, new)
            except ValueError as e:
                raise HTTPException(status_code=400, detail=error_surface.validation_detail(
                    logger, e, stage="profile_write", being=name))
            except KeyError:
                raise HTTPException(
                    status_code=404, detail=f"unknown profile label: {old}")
            except Exception:
                logger.warning("profile rename write failed (%s)", name)
                raise HTTPException(
                    status_code=422,
                    detail="rename could not be recorded; nothing changed")
            after = being_config.conversation_profiles(name)
            applied = any(p.get("label") == new for p in after)
            return {
                "status": "ok", "name": name, "applied": bool(applied),
                "label": new, "previous_label": old,
                "profile_count": len(after),
                "message": "Conversation profile renamed.",
            }

        return await asyncio.to_thread(_work)

    @router.post("/agents/{name}/profiles/note/apply")
    async def profile_note_apply(
        name: str, req: ProfileNoteRequest
    ) -> dict:
        """LIGHT edit of an EXISTING profile's PURPOSE (role text). One-click (no
        typed phrase / plan): writes role ONLY via the atomic
        being_config.update_profile_fields — editable_blocks is deliberately NOT
        passed, so the writer's _UNSET leaves any existing manifest value
        untouched (the editable_blocks surface was a proven no-op and was
        removed). Does NOT touch model, the live thread, or Letta agent state. An
        empty role clears the purpose. Validation: label resolves (404). The
        response is REDACTED: the label + the new role — never a conversation_id,
        agent_id, model, editable_blocks, or secret."""
        _safe_name(name)

        def _work() -> dict:
            _agent_id, _kind, manifest = _resolve(name)   # 400 / 404
            label = (req.label or "").strip()
            if not label:
                raise HTTPException(status_code=400, detail="label is required")
            if label not in _existing_profile_labels(manifest):
                raise HTTPException(
                    status_code=404, detail=f"unknown profile label: {label}")
            role = (req.role or "").strip() or None       # empty -> clears the purpose
            try:
                # role ONLY — editable_blocks omitted so _UNSET preserves it.
                being_config.update_profile_fields(name, label, role=role)
            except KeyError:
                raise HTTPException(
                    status_code=404, detail=f"unknown profile label: {label}")
            except Exception:
                logger.warning("profile purpose write failed (%s)", name)
                raise HTTPException(
                    status_code=422,
                    detail="purpose could not be recorded; nothing changed")
            after = being_config.conversation_profiles(name)
            p = next((x for x in after if x.get("label") == label), {})
            return {
                "status": "ok", "name": name, "applied": True, "label": label,
                "role": p.get("role"),
                "message": "Conversation purpose updated.",
            }

        return await asyncio.to_thread(_work)

    @router.post("/agents/{name}/profiles/retire/apply")
    async def profile_retire_apply(
        name: str, req: ProfileRetireRequest
    ) -> dict:
        """DELIBERATE retire of an EXISTING conversation — removes the manifest
        entry via the atomic being_config.remove_profile. Gate: confirm_label must
        equal label (re-type the chat's name) -> 400; the label must resolve ->
        404.

        RETIRE IS NOT A HARD DELETE. The underlying Letta conversation thread is
        LEFT INTACT (detach, not delete — AGENTS.md §20 caution): this route NEVER
        calls conversations.delete and never touches the thread or its
        conversation_id. SOFT-RETIRE: the chat MOVES to the manifest's
        retired_conversations list (reversible via /restore/apply) — the cid
        pointer is kept there so a restore reattaches the same thread. The
        response is REDACTED: the retired label + the remaining ACTIVE count —
        never a conversation_id (none is read here), agent_id, or secret."""
        _safe_name(name)

        def _work() -> dict:
            _agent_id, _kind, manifest = _resolve(name)   # 400 / 404
            label = (req.label or "").strip()
            confirm = (req.confirm_label or "").strip()
            if not label:
                raise HTTPException(status_code=400, detail="label is required")
            # Deliberate gate: re-type the chat's name to confirm.
            if confirm != label:
                raise HTTPException(
                    status_code=400,
                    detail=(f"confirmation failed: re-type the conversation name "
                            f"{label!r} to confirm"))
            if label not in _existing_profile_labels(manifest):
                raise HTTPException(
                    status_code=404, detail=f"unknown profile label: {label}")
            try:
                # MOVE to retired_conversations — the Letta thread is preserved
                # (cid pointer kept so a restore reattaches the same thread).
                being_config.retire_profile(name, label)
            except KeyError:
                raise HTTPException(
                    status_code=404, detail=f"unknown profile label: {label}")
            except Exception:
                logger.warning("profile retire write failed (%s)", name)
                raise HTTPException(
                    status_code=422,
                    detail="retire could not be recorded; nothing changed")
            after = being_config.conversation_profiles(name)
            return {
                "status": "ok", "name": name, "applied": True, "label": label,
                "profile_count": len(after),
                "thread_preserved": True, "restorable": True,
                "message": "Conversation retired (restorable). Its thread is kept in Letta.",
            }

        return await asyncio.to_thread(_work)

    @router.get("/agents/{name}/profiles/retired")
    async def profiles_retired_list(name: str) -> dict:
        """List a being's RETIRED conversations — LABEL-FACING only (mirrors
        /api/profiles): being_config.retired_conversations() structurally omits
        conversation_id, so this response can never leak a cid. Newest-first
        (by retired_at). A being with none returns an empty list."""
        _safe_name(name)

        def _work() -> dict:
            _resolve(name)   # 400 / 404 — also validates the being exists
            retired = being_config.retired_conversations(name)
            # Newest-first; entries without a stamp sort last (stable).
            retired.sort(key=lambda r: r.get("retired_at") or "", reverse=True)
            return {"name": name, "retired": retired}

        return await asyncio.to_thread(_work)

    @router.post("/agents/{name}/profiles/restore/apply")
    async def profile_restore_apply(
        name: str, req: ProfileRestoreRequest
    ) -> dict:
        """CALM restore of a RETIRED conversation — moves it back to the active
        list via the atomic being_config.restore_profile (additive/safe, no typed
        confirm). Gate: label must be in retired_conversations -> 404; an active
        profile already carrying that label -> 409 (rename one first). The same
        Letta thread is reattached (the cid pointer travels back with the entry);
        this route makes NO Letta calls. The response is REDACTED: the restored
        label + the new active count — never a conversation_id, agent_id, or
        secret."""
        _safe_name(name)

        def _work() -> dict:
            _agent_id, _kind, manifest = _resolve(name)   # 400 / 404
            label = (req.label or "").strip()
            if not label:
                raise HTTPException(status_code=400, detail="label is required")
            retired_labels = [r["label"] for r in being_config.retired_conversations(name)]
            if label not in retired_labels:
                raise HTTPException(
                    status_code=404, detail=f"unknown retired conversation: {label}")
            if label in _existing_profile_labels(manifest):
                raise HTTPException(
                    status_code=409,
                    detail=(f"a chat named {label!r} already exists — rename it "
                            f"first, then restore"))
            try:
                being_config.restore_profile(name, label)
            except ValueError as e:                       # active collision (race)
                raise HTTPException(status_code=409, detail=error_surface.validation_detail(
                    logger, e, stage="profile_write", being=name))
            except KeyError:
                raise HTTPException(
                    status_code=404, detail=f"unknown retired conversation: {label}")
            except Exception:
                logger.warning("profile restore write failed (%s)", name)
                raise HTTPException(
                    status_code=422,
                    detail="restore could not be recorded; nothing changed")
            after = being_config.conversation_profiles(name)
            return {
                "status": "ok", "name": name, "applied": True, "label": label,
                "profile_count": len(after),
                "message": "Conversation restored.",
            }

        return await asyncio.to_thread(_work)

    @router.get("/agents/{name}/doctor")
    async def agent_doctor(name: str) -> dict:
        """Read-only health/reconciliation aggregator for a being or probe.

        Folds the existing signals — Letta reachability, live state, the /diff
        comparisons (capability<->tool, model), tool-registry orphans — together
        with two filesystem-derived signals (.af snapshot age, Vault-surface
        folder presence) into one findings list, each tagged with a truth_source
        and a severity. Pure read: no writes, no repair, and no agent_id /
        secrets / block values / tool source in the body.

        Response:
          { name, kind, live_state, letta_reachable, generated_at,
            findings: [ {check, observed, truth_source, severity, recommended} ] }
          severity     in ok | info | warn | error
          truth_source in services | letta | manifest_vs_letta | vault_fs | backup
          recommended  is human text only ("none", "review manually",
                       "run: <cli>", "verify via ops", "future repair — not yet
                       wired") — never an executable action.

        Letta being unreachable is reported as an error finding, NOT a 503: the
        filesystem-derived findings are still returned."""
        _safe_name(name)

        def _work() -> dict:
            # _resolve validates the name (re-checks _NAME_OK + rejects
            # ./\\% ) and maps it to the manifest safe-name before any FS path
            # is built from it. Every glob/is_dir below keys off this resolved
            # `name`, never the raw request parameter.
            agent_id, kind, manifest = _resolve(name)
            # _resolve labels a probe kind="being" (the probe carries a
            # status:probe scaffold in beings_root that wins resolution);
            # correct it so the probe takes the probe path (mirrors /config,
            # /diff).
            if manifest.get("status") == "probe":
                kind = "probe"

            findings: list[dict] = []
            generated_at = datetime.now(tz=timezone.utc).isoformat()

            # 1. Letta reachability (services) — reuse the router's own probe.
            letta_up = _letta_reachable()
            findings.append({
                "check": "letta",
                "observed": "reachable" if letta_up else "unreachable",
                "truth_source": "services",
                "severity": "ok" if letta_up else "error",
                "recommended": "none" if letta_up else "verify via ops",
            })

            # Live tool names + agent state, in one pass (mirrors /diff). Only
            # attempted when Letta is up; a dead Letta yields no Letta-derived
            # findings but still falls through to the FS findings below.
            attached: set | None = None
            state = None
            live_state = "ok" if letta_up else "unreachable"
            if letta_up:
                try:
                    attached = {getattr(t, "name", None)
                                for t in _dedupe_tools(agent_id)}
                except NotFoundError:
                    live_state = "deleted"
                except (APIConnectionError, APITimeoutError):
                    live_state = "unreachable"
                except Exception as e:
                    logger.warning("doctor tools.list failed (%s)",
                                   type(e).__name__)
                    live_state = "unreachable"
                state, st_live = _retrieve(agent_id)
                if live_state == "ok" and st_live != "ok":
                    live_state = st_live

            # 2. live state (letta). deleted is a real reconciliation error;
            #    unreachable is a transient services issue already flagged by
            #    the letta finding above, so it stays a warn (no double error).
            findings.append({
                "check": "live_state",
                "observed": live_state,
                "truth_source": "letta",
                "severity": ("ok" if live_state == "ok"
                             else "error" if live_state == "deleted"
                             else "warn"),
                "recommended": ("none" if live_state == "ok"
                                else "review manually" if live_state == "deleted"
                                else "verify via ops"),
            })

            # 3. drift (manifest_vs_letta) — only comparable with live state,
            #    matching /diff (which returns early otherwise). One finding per
            #    /diff item, carrying its existing severity.
            if live_state == "ok":
                if kind == "being":
                    tool_map = apply_capabilities.capability_tool_map(name)
                    for cap, tnames in tool_map.items():
                        want = being_config.capability(name, cap, default=False)
                        for tname in tnames:
                            present = attached is not None and tname in attached
                            if want and not present:
                                findings.append({
                                    "check": f"drift:capability:{cap}",
                                    "observed": (f"{cap}=true but tool "
                                                 f"'{tname}' not attached"),
                                    "truth_source": "manifest_vs_letta",
                                    "severity": "warn",
                                    "recommended": "review manually",
                                })
                            elif not want and present:
                                findings.append({
                                    "check": f"drift:capability:{cap}",
                                    "observed": (f"{cap}=false but tool "
                                                 f"'{tname}' attached"),
                                    "truth_source": "manifest_vs_letta",
                                    "severity": "warn",
                                    "recommended": "review manually",
                                })
                    for cap, tnames in (
                            apply_capabilities.retired_tool_map().items()):
                        for tname in tnames:
                            if attached is not None and tname in attached:
                                findings.append({
                                    "check": f"drift:capability:{cap}",
                                    "observed": (f"retired tool '{tname}' "
                                                 "is attached"),
                                    "truth_source": "manifest_vs_letta",
                                    "severity": "warn",
                                    "recommended": "apply capabilities",
                                })
                else:  # probe — no being manifest, mirrors /diff info stub
                    findings.append({
                        "check": "drift:capabilities",
                        "observed": "n/a — probe has no being manifest",
                        "truth_source": "manifest_vs_letta",
                        "severity": "info",
                        "recommended": "none",
                    })

                # model: manifest-recorded vs live handle (v1 manifests record
                # none -> info; mismatch -> warn; equal -> no finding).
                recorded = (manifest.get("runtime") or {}).get("model") \
                    or manifest.get("model")
                live_model = _model_of(state) if state is not None else None
                if recorded is None:
                    findings.append({
                        "check": "drift:model",
                        "observed": f"manifest records no model; live={live_model}",
                        "truth_source": "manifest_vs_letta",
                        "severity": "info",
                        "recommended": "none",
                    })
                elif recorded != live_model:
                    findings.append({
                        "check": "drift:model",
                        "observed": f"manifest={recorded}; live={live_model}",
                        "truth_source": "manifest_vs_letta",
                        "severity": "warn",
                        "recommended": "review manually",
                    })

                # 4. orphaned tools (letta) — attached tools absent from the
                #    global registry, matched by name (registry exposes name,
                #    never id). Any orphan -> warn.
                if attached is not None:
                    try:
                        registry: set | None = {
                            getattr(t, "name", None) for t in client.tools.list()
                        }
                    except Exception as e:
                        logger.warning("doctor registry list failed (%s)",
                                       type(e).__name__)
                        registry = None
                    if registry is None:
                        findings.append({
                            "check": "orphaned_tools",
                            "observed": "tool registry unreadable",
                            "truth_source": "letta",
                            "severity": "warn",
                            "recommended": "verify via ops",
                        })
                    else:
                        orphans = sorted(
                            n for n in attached
                            if n is not None and n not in registry
                        )
                        findings.append({
                            "check": "orphaned_tools",
                            "observed": (
                                f"{len(orphans)} attached tool(s) absent from "
                                f"registry: {', '.join(orphans)}"
                                if orphans
                                else "all attached tools present in registry"),
                            "truth_source": "letta",
                            "severity": "warn" if orphans else "ok",
                            "recommended": "review manually" if orphans else "none",
                        })

            # 5. model availability (services) — explicit stub. No Ollama /
            #    provider liveness probing in this step.
            findings.append({
                "check": "model_availability",
                "observed": "availability not verified",
                "truth_source": "services",
                "severity": "info",
                "recommended": "verify via ops",
            })

            # 6. snapshot age (backup) — .af presence/age only; never Restic /
            #    offsite health (not readable here). None found -> warn.
            snap = _last_snapshot(name)
            if snap is None:
                findings.append({
                    "check": "snapshot_age",
                    "observed": "no .af snapshot found",
                    "truth_source": "backup",
                    "severity": "warn",
                    "recommended": f"run: scripts/export_af_snapshot.py --being {name}",
                })
            else:
                findings.append({
                    "check": "snapshot_age",
                    "observed": (f"newest .af '{snap['file']}' — "
                                 f"{snap['age_hours']}h old ({snap['modified']})"),
                    "truth_source": "backup",
                    "severity": "ok",
                    "recommended": "none",
                })

            # 7. Vault-surface presence (vault_fs) — is_dir on the resolved
            #    safe-name. Being: Memory is the baseline working surface
            #    (missing -> warn); Chamber/Lattice/Images are scaffolded
            #    lazily on first use (missing -> info, not error). Probe: its
            #    probes_root/<name>/ dir only appears once a snapshot is
            #    exported, so absence is info.
            if kind == "being":
                being_dir = beings_root / name
                for folder, sev_missing in (
                    ("Memory", "warn"),
                    ("Chamber", "info"),
                    ("Lattice", "info"),
                    ("Images", "info"),
                ):
                    exists = (being_dir / folder).is_dir()
                    findings.append({
                        "check": f"vault_surface:{folder}",
                        "observed": "present" if exists else "absent",
                        "truth_source": "vault_fs",
                        "severity": "ok" if exists else sev_missing,
                        "recommended": ("none" if exists or sev_missing == "info"
                                        else "review manually"),
                    })
            else:  # probe
                exists = (probes_root / name).is_dir()
                findings.append({
                    "check": "vault_surface:probe_dir",
                    "observed": "present" if exists else "absent",
                    "truth_source": "vault_fs",
                    "severity": "ok" if exists else "info",
                    "recommended": "none",
                })

            # 8. Latest snapshot (vault_fs) — read-only; reads snapshot.json only
            #    (never manifest.yaml or the .af). Paths must match
            #    scripts/snapshot_create.py: probe snapshots live under
            #    probes_root/<name>/snapshots/, durable ones under the entities root.
            if kind == "probe":
                snap_parent = probes_root / name / "snapshots"
            else:
                snap_parent = SNAPSHOTS_ENTITIES_ROOT / name
            findings.append(_latest_snapshot_finding(snap_parent))

            # Read-only governance derivation (pure; reuses the resolved
            # manifest + live_state already in scope — no new I/O). Only
            # purpose_profile and lifecycle_state are surfaced; live_state keeps
            # its existing top-level key, and findings / findings[].severity are
            # left completely unchanged.
            gov = _derive_governance(
                manifest_status=manifest.get("status"),
                is_probe=(kind == "probe"),
                live_state=live_state,
            )
            return {
                "name": name,
                "kind": kind,
                "live_state": live_state,
                "letta_reachable": letta_up,
                "generated_at": generated_at,
                "purpose_profile": gov["purpose_profile"],
                "lifecycle_state": gov["lifecycle_state"],
                "findings": findings,
            }

        return await asyncio.to_thread(_work)

    @router.get("/tools")
    async def global_tools() -> list[dict]:
        """Global Letta tool registry, deduplicated. No source code.
        503 if Letta is unreachable (nothing to fall back to here)."""
        def _work() -> list[dict]:
            try:
                tools = list(client.tools.list())
            except (APIConnectionError, APITimeoutError):
                raise HTTPException(status_code=503, detail="letta unreachable")
            except Exception as e:
                logger.warning("tools.list (global) failed (%s)", type(e).__name__)
                raise HTTPException(status_code=503, detail="letta unreachable")
            seen: dict = {}
            for t in tools:
                key = getattr(t, "id", None) or getattr(t, "name", None)
                if key not in seen:
                    seen[key] = t
            return [_tool_summary(t) for t in seen.values()]

        return await asyncio.to_thread(_work)

    # -- write endpoints (Phase 1a probes; Phase 1b beings) ----------------

    @router.post("/probes")
    async def create_probe(req: ProbeCreateRequest) -> JSONResponse:
        """Provision a probe. Body -> provisioner.provision_probe,
        run off the event loop (manage_router pattern). Response is the
        ProvisionResult as JSON — never agent_id/block_id. 201 on ok; 400 on
        a semantic validation failure; 500 on a provision failure that ran
        rollback."""
        result = await asyncio.to_thread(
            provisioner.provision_probe, client, req.model_dump())
        payload = asdict(result)
        if result.status == "ok":
            return JSONResponse(status_code=201, content=payload)
        code = 400 if (result.error or "").startswith("validation:") else 500
        return JSONResponse(status_code=code, content=payload)

    @router.post("/beings")
    async def create_being(req: BeingCreateRequest) -> JSONResponse:
        """Provision a being shell (Phase 1b — live). Body ->
        provisioner.provision_being, run off the event loop (same pattern as
        create_probe). Response is the ProvisionResult as JSON — never
        agent_id/block_id. 201 on ok; 400 on a semantic validation failure;
        500 on a provision failure that ran rollback. Creates a FRESH shell
        only — full vault scaffold + v1 manifest + default tool bundle. No
        clone/copy, .af import, or compaction."""
        result = await asyncio.to_thread(
            provisioner.provision_being, client, req.model_dump())
        payload = asdict(result)
        if result.status == "ok":
            return JSONResponse(status_code=201, content=payload)
        code = 400 if (result.error or "").startswith("validation:") else 500
        return JSONResponse(status_code=code, content=payload)

    # -- snapshot create endpoint (create-only) ----------------------------

    @router.get("/agents/{name}/preservation")
    async def agent_preservation(name: str) -> JSONResponse:
        """Read-only per-being preservation summary: the newest restore-point
        AgentFile and the newest chat-history archive for this entity — read
        from the same restore-point roots as _last_snapshot:

          restore point → probes_root / <name> / "*.af" (move-in/export)
                           and name-matched "*.af" in backups_root
          chat export    → beings_root / <name> / "Memory" /
                           "<name>_Archive_FULL_*.md"  (chat_history_export_apply)

        Neither apply route branches on probe-vs-being for these paths, so
        neither does this reader. Filesystem-only — works regardless of
        live_state. Response is basenames + ISO mtimes + counts ONLY: never a
        full path, .af/transcript contents, agent_id/block id, or any secret.

          200 {name, restore_point: {basename, modified, count}|null,
                     chat_export:   {basename, modified, count}|null}
          400 invalid name
          404 unknown being or probe
        """
        _safe_name(name)

        def _work() -> dict:
            # BUG-28: the manifest resolve + two artifact globs are blocking FS —
            # run them off the event loop. _resolve may raise HTTPException
            # (400/404); it propagates through to_thread to FastAPI unchanged.
            # Manifest-only — no Letta call, so this holds even when the agent is
            # unreachable/deleted.
            _resolve(name)
            homes = _af_home_names(beings_root, probes_root)
            backups = [p for p in backups_root.glob("*.af")
                       if _af_name_matches(name, p.name, homes)]
            restore_point = _newest_artifact(
                probes_root / name, "*.af", extra_candidates=backups)
            chat_export = _newest_artifact(
                beings_root / name / "Memory", f"{name}_Archive_FULL_*.md")
            return {
                "name": name,
                "restore_point": restore_point,
                "chat_export": chat_export,
            }

        return JSONResponse(content=await asyncio.to_thread(_work))

    def _restore_point_steps(name: str):
        """The Create-restore-point work, for a caller that holds the being's
        turn lease: validates the name, then returns (agent_id,
        export_and_write, finish_restore_point). The caller runs
        `finish_restore_point(export_and_write(), held)` under the lease it
        holds — the restore-point route below, and Remove being, which keeps
        that same lease held through to the removal. Everything from here to
        the `return` is the route's own code and docstring, unchanged.

        Charter §9 Create restore point: export a fresh AgentFile, persist
        it under the durable backups stream, and record a Snapshot v1 pointing
        at that exact fresh export. Single-click, additive, read-only on the
        agent — no typed confirm (Charter §6/§9: not destructive, not
        identity-shaping). Refuses archived beings.

        Response is a structured safe summary only. NEVER emits agent_id,
        full filesystem paths (basename only), .af contents, block values,
        tool source, or credentials. Logs export DURATION but never contents.

        Verification semantics — restore_point_verification:
          "ok"         export returned non-empty bytes AND file present
                       AND size > 0 AND header looks like JSON AND
                       snapshot recorded.
          "incomplete" any one of those is false. Response stays 201.
        It does NOT imply: a restore round-trip; .af-header identity match;
        archival/vector coverage. See Charter §9, §10.

          201 {status:"ok", name, snapshot_id, af_exported, af_size_bytes,
               af_basename, restore_point_verification, checked, created_at}
          400 invalid name / unknown entity / archived
          409 being is active (mid-turn / in a Session / held by Orchestra /
              mid a Hands turn) — restore point refused (PRES-002 lock+lease)
          422 fresh-export validation failed (empty / not a ZIP / writer
              refused the supplied path)
          500 writer non-zero / unexpected failure
          503 Letta unreachable
          504 export or writer timed out

        PRES-002 — concurrency + truthful failure:
          • The read-only export + atomic write run under the per-agent
            in-process lock AND the cross-process turn lease (mirrors CONC-001);
            a busy being is refused 409 BEFORE exporting. The export, the
            unique source write and the snapshot subprocess are one owned job
            under that same lock and lease; the lease is handed to the
            snapshot child.
          • Any post-export failure (422 writer-refused / 500 / 504) leaves NO
            counted restore point: the fresh .af is quarantined to a
            '<name>-restorepoint-<ts>.af.incomplete' name (or deleted if the
            rename fails) and the response carries restore_point:"incomplete"
            plus quarantined:<bool>.
        """
        _safe_name(name)

        agent_id, kind, manifest = _resolve(name)
        # Probe-vs-being correction (mirrors runtime_apply / model_apply /
        # system_apply): _resolve returns kind="being" when the being scaffold
        # carries an agent_id, but a probe's scaffold also does — its status
        # field is the authoritative marker. Without this line we derive
        # purpose="prepared_home" for a probe and snapshot_create.py's
        # _purpose_guard refuses.
        if manifest.get("status") == "probe":
            kind = "probe"
        gov = _derive_governance(manifest_status=manifest.get("status"),
                                 is_probe=(kind == "probe"))
        if gov["lifecycle_state"] == "archived":
            raise HTTPException(
                status_code=400,
                detail="entity is archived — restore point refused")
        purpose = "probe" if kind == "probe" else "prepared_home"

        # --- 1+2) Fresh export (read-only on Letta) + durable atomic write, both
        # under the per-agent in-process lock AND the cross-process turn lease
        # (PRES-002, mirroring CONC-001 /model/apply + /runtime/apply). We refuse
        # (409) rather than snapshot a being mid-turn / in a Session / held by
        # Orchestra / mid a Hands turn — the busy check runs BEFORE the export
        # (never export-then-refuse). Export, the unique source write and the
        # snapshot subprocess are one owned job under that lock and lease, so a
        # model or window change cannot land between the two halves. When
        # get_lock is None or no lease bundle was injected, degrade gracefully
        # exactly as model_apply/runtime_apply do.
        import time as _time

        def _export_and_write():
            """Steps 1+2 under the lock+lease. Returns a dict on success or a
            JSONResponse on failure (the existing 503/400/500/422 mappings,
            unchanged). The export and the atomic write are byte-for-byte the
            prior logic — only their enclosing scope moved under the guard."""
            t_start = _time.monotonic()
            try:
                af_payload = client.agents.export_file(agent_id=agent_id)
            except (APIConnectionError, APITimeoutError):
                logger.warning("restore-point: Letta unreachable for %s", name)
                return JSONResponse(
                    status_code=503,
                    content={"status": "error",
                             "error": "Letta unreachable — restore point not created"})
            except NotFoundError:
                logger.warning("restore-point: agent not found in Letta for %s", name)
                return JSONResponse(
                    status_code=400,
                    content={"status": "refused", "agent_gone": True,
                             "error": "agent not found in Letta"})
            except Exception as e:
                logger.warning("restore-point: export_file failed (%s) for %s",
                               type(e).__name__, name)
                return JSONResponse(
                    status_code=500,
                    content={"status": "error",
                             "error": "AgentFile export failed"})
            export_secs = _time.monotonic() - t_start

            if isinstance(af_payload, str):
                af_bytes = af_payload.encode("utf-8")
            elif isinstance(af_payload, (bytes, bytearray)):
                af_bytes = bytes(af_payload)
            else:
                logger.warning("restore-point: unexpected export return type (%s)",
                               type(af_payload).__name__)
                return JSONResponse(
                    status_code=500,
                    content={"status": "error",
                             "error": "AgentFile export returned an unexpected payload"})
            if not af_bytes:
                return JSONResponse(
                    status_code=422,
                    content={"status": "refused",
                             "error": "AgentFile export returned empty bytes"})

            # Durable write — atomic .tmp + fsync + os.replace (UNCHANGED). Path
            # uses the factory's backups_root so test overrides work.
            ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            af_basename = f"{name}-restorepoint-{ts}-{secrets.token_hex(4)}.af"
            final_path = backups_root / af_basename
            tmp_path = final_path.with_suffix(final_path.suffix + ".tmp")
            try:
                backups_root.mkdir(parents=True, exist_ok=True)
                with open(tmp_path, "wb") as fh:
                    os.fchmod(fh.fileno(), 0o600)
                    fh.write(af_bytes)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp_path, final_path)
            except OSError as e:
                logger.warning("restore-point: write failed (%s) for %s",
                               type(e).__name__, name)
                try:
                    if tmp_path.exists():
                        tmp_path.unlink()
                except OSError:
                    pass
                return JSONResponse(
                    status_code=500,
                    content={"status": "error", "error": "could not write AgentFile"})

            return {"af_bytes": af_bytes, "af_basename": af_basename,
                    "final_path": final_path, "export_secs": export_secs}

        def _finish_restore_point(prepared, held):
            if isinstance(prepared, JSONResponse):
                return prepared
            af_bytes = prepared["af_bytes"]
            af_basename = prepared["af_basename"]
            final_path = prepared["final_path"]
            export_secs = prepared["export_secs"]


            # --- 3) Pre-snapshot sanity. On any failure: delete the .af, refuse.
            def _refuse_post_export(reason: str, http: int = 422) -> JSONResponse:
                try:
                    if final_path.is_file():
                        final_path.unlink()
                except OSError:
                    pass
                return JSONResponse(
                    status_code=http,
                    content={"status": "refused", "error": reason})

            try:
                af_size_bytes = final_path.stat().st_size
            except OSError:
                return _refuse_post_export(
                    "fresh-export validation failed: file not readable", 500)
            if af_size_bytes <= 0:
                return _refuse_post_export(
                    "fresh-export validation failed: file is empty")
            # JSON-format check. Letta 0.16.7's export_file returns top-level
            # JSON (probe-confirmed 2026-06-01). Validate the in-memory af_bytes:
            # first non-whitespace byte must be '{' AND json.loads must succeed
            # on the whole payload. Catch json.JSONDecodeError + ValueError and
            # emit a generic refusal — never echo the parse-error text (it can
            # contain a fragment of the bytes) and never log it.
            if not af_bytes[:64].lstrip().startswith(b"{"):
                return _refuse_post_export(
                    "fresh-export validation failed: not a valid AgentFile (expected JSON)")
            try:
                json.loads(af_bytes)
            except (json.JSONDecodeError, ValueError):
                return _refuse_post_export(
                    "fresh-export validation failed: not a valid AgentFile (expected JSON)")

            # --- PRES-002 truthful failure: if the snapshot writer never records a
            # Snapshot v1, the fresh .af must NOT survive as a counted restore point.
            # Quarantine it to a '<name>-restorepoint-<ts>.af.incomplete' name the
            # preservation counter ignores (mirrors the existing '.tmp' suffix idiom);
            # if even the rename fails, delete the orphan. Never leaves a counted
            # artifact, and never raises from cleanup. Returns True iff a quarantine
            # marker landed (False -> the orphan was deleted, or was already gone).
            def _quarantine_af() -> bool:
                q_path = final_path.with_suffix(final_path.suffix + ".incomplete")
                try:
                    os.replace(final_path, q_path)
                    return True
                except OSError:
                    try:
                        if final_path.is_file():
                            final_path.unlink()
                    except OSError:
                        pass
                    return False

            # --- 4) Snapshot writer with the explicit fresh-export path. Reuses the
            # same path-redacting sanitizer + summary parser shape /snapshots uses.
            script = Path(__file__).resolve().parent / "snapshot_create.py"
            repo_root = Path(__file__).resolve().parent.parent

            def _sanitize(text: str) -> str:
                safe: list[str] = []
                for raw in (text or "").splitlines():
                    ln = raw.strip()
                    if not ln:
                        continue
                    low = ln.lower()
                    if "/" in ln or "\\" in ln or "agent_id" in low:
                        continue
                    for pfx in ("error:", "validation:"):
                        if low.startswith(pfx):
                            ln = ln[len(pfx):].strip()
                            low = ln.lower()
                    if ln:
                        safe.append(ln)
                return " ".join(safe).strip() or "snapshot writer refused"

            def _parse_summary(out: str) -> dict:
                fields: dict = {}
                for raw in (out or "").splitlines():
                    ln = raw.strip()
                    if ln.startswith("directory:"):
                        continue
                    if ln.startswith("snapshot_id:"):
                        fields["snapshot_id"] = ln.split(":", 1)[1].strip()
                    elif ln.startswith("verification:"):
                        fields["verification"] = ln.split(":", 1)[1].strip()
                    elif ln.startswith("af:"):
                        val = ln.split(":", 1)[1].strip().lower()
                        fields["af_present"] = val.startswith("present")
                return fields

            def _work() -> tuple[int, str, str]:
                argv = [sys.executable, str(script),
                        "--name", name, "--purpose", purpose, "--reason", "manual",
                        "--af-path", str(final_path)]
                fd = getattr(held, "fd", None)
                pass_fds = ()
                if isinstance(fd, int):
                    argv += ["--lease-fd", str(fd)]
                    pass_fds = (fd,)
                proc = subprocess.run(
                    argv, cwd=str(repo_root),
                    capture_output=True, text=True, timeout=300, pass_fds=pass_fds)
                return proc.returncode, proc.stdout, proc.stderr

            try:
                rc, out, err = _work()
            except subprocess.TimeoutExpired:
                logger.warning("restore-point: snapshot writer timed out for %s", name)
                quarantined = _quarantine_af()
                return JSONResponse(
                    status_code=504,
                    content={"status": "error",
                             "error": ("snapshot writer timed out — fresh AgentFile "
                                       "quarantined as incomplete (no restore point "
                                       "recorded)"),
                             "restore_point": "incomplete",
                             "quarantined": quarantined})
            except Exception as e:
                logger.warning("restore-point: writer launch failed (%s)",
                               type(e).__name__)
                quarantined = _quarantine_af()
                return JSONResponse(
                    status_code=500,
                    content={"status": "error",
                             "error": ("could not start snapshot writer — fresh "
                                       "AgentFile quarantined as incomplete"),
                             "restore_point": "incomplete",
                             "quarantined": quarantined})

            if rc != 0:
                quarantined = _quarantine_af()
                return JSONResponse(
                    status_code=422,
                    content={"status": "refused", "error": _sanitize(err),
                             "restore_point": "incomplete",
                             "quarantined": quarantined})

            parsed = _parse_summary(out)
            if "snapshot_id" not in parsed or "verification" not in parsed:
                logger.warning("restore-point: unparseable writer output for %s", name)
                quarantined = _quarantine_af()
                return JSONResponse(
                    status_code=500,
                    content={"status": "error",
                             "error": ("snapshot writer produced no parseable result "
                                       "— fresh AgentFile quarantined as incomplete"),
                             "restore_point": "incomplete",
                             "quarantined": quarantined})

            checked = {
                "export_completed": True,
                "af_present": True,
                "af_header_looks_like_json": True,
                "snapshot_recorded": parsed.get("verification") == "ok",
            }
            restore_point_verification = "ok" if all(checked.values()) else "incomplete"

            logger.info(
                "restore-point: name=%s export_secs=%.2f size_bytes=%d "
                "verification=%s",
                name, export_secs, af_size_bytes, restore_point_verification)

            # WILD-03 dark layer: a fresh restore point is the facts sidecar's
            # most preservation-relevant moment — refresh it post-release
            # (courtesy, fail-open, body untouched).
            return JSONResponse(
                status_code=201,
                content={
                    "status": "ok",
                    "name": name,
                    "snapshot_id": parsed["snapshot_id"],
                    "af_exported": True,
                    "af_size_bytes": af_size_bytes,
                    "af_basename": af_basename,
                    "restore_point_verification": restore_point_verification,
                    "checked": checked,
                    "created_at": datetime.now(timezone.utc).isoformat(),
                })

        return agent_id, _export_and_write, _finish_restore_point

    @router.post("/agents/{name}/restore-point/apply")
    async def restore_point_apply(name: str) -> JSONResponse:
        """Charter §9 Create restore point (see _restore_point_steps above for
        the full contract: responses, concurrency, truthful failure)."""
        agent_id, _export_and_write, _finish_restore_point = \
            _restore_point_steps(name)

        def _hold_and_finish():
            lease_cm = None
            try:
                held = None
                if lease is not None:
                    if lease.lease_busy(name):
                        return _busy_409(name)
                    try:
                        lease_cm = lease.turn_lease(name, "wbc-mutation", blocking=False)
                        held = lease_cm.__enter__()
                    except turn_lease.LeaseUnresolved:
                        return _pending_change_409(name)
                    except lease.LeaseBusy:
                        return _busy_409(name)
                    except turn_store.TurnStoreUnreadable:
                        logger.warning("restore point: turn store unreadable")
                        return _pending_change_409(name, unreadable=True)
                prepared = _export_and_write()
                return _finish_restore_point(prepared, held)
            finally:
                if lease_cm is not None:
                    lease_cm.__exit__(None, None, None)

        lock = get_lock(agent_id) if get_lock else None
        if lock is not None:
            if lock.locked():
                return _busy_409(name)
            await lock.acquire()
        result = await owned_job.run(
            "restore-point", _hold_and_finish, lock=lock, logger=logger, being=name)
        if getattr(result, "status_code", None) == 201:
            return await _courtesy_preservation_facts(name, result)
        return result


    @router.post("/agents/{name}/chat-history-export/apply")
    async def chat_history_export_apply(name: str) -> JSONResponse:
        """Workstream D — Export chat history beside Create restore point.

        A thin Hearth-strict wrapper over scripts/export_chat_history.py: it
        exports the being's full persisted history to a DATED markdown archive
        in the being's Memory folder (every click writes a NEW file; --force is
        never passed, so an export can never overwrite an earlier one). Single
        click, additive, read-only on the agent — no typed confirm (Charter
        §6/§9: not destructive, not identity-shaping). Refuses archived beings.

        Name-keyed: the agent_id is resolved through the manifest and never
        accepted from the browser. The response is a structured safe summary
        only — it NEVER carries agent_id, any filesystem path (archive_basename
        is the basename only), transcript text, block values, or tool source,
        and neither is logged. Only safe integers (message count) are parsed
        from the script's stdout; the writer's 'target: <full path>' line and
        every other line are discarded. Archive size is read back from the
        filesystem (authoritative), never from stdout.

        Under the being's turn lease (closure audit 2026-10-09, "WBC chat
        export lease" — the Lounge export's pattern, server._export_job): the
        export's OWN worker thread claims the in-flight mark, takes the
        cross-process turn lease non-blocking (holder "wbc-export"), hands it
        down to the script (--lease-fd + pass_fds; the script confirms it
        before it reads any history and keeps it through its atomic replace),
        and lets go of both only once the script is gone. So an export never
        captures half a turn, no turn, day or session starts mid-export, and a
        request cancelled mid-export frees nothing early. A lease that cannot
        be entered refuses (500) — never a leaseless export.

          201 {status:"ok", name, exported, archive_basename, archive_size_bytes,
               message_count, checked, created_at}
          400 invalid name / unknown entity / archived
          409 {status:"refused", name, exported:false, error, detail} — the
              being is active (another surface holds its turn lease), is
              recovering an interrupted turn, or an export is already in
              flight for it; nothing was exported
          422 export script returned non-zero (sanitized; never a path)
          500 unexpected failure launching the script (or entering the lease)
          503 Letta unreachable
          504 export timed out
        """
        _safe_name(name)

        agent_id, kind, manifest = _resolve(name)
        # Probe-vs-being correction (mirrors restore_point_apply / runtime_apply
        # / model_apply): _resolve labels a probe kind="being" because its
        # scaffold carries an agent_id; the manifest status is the authoritative
        # marker. Kept for parity with the sibling routes even though the export
        # script's own behavior does not branch on kind.
        if manifest.get("status") == "probe":
            kind = "probe"
        gov = _derive_governance(manifest_status=manifest.get("status"),
                                 is_probe=(kind == "probe"))
        if gov["lifecycle_state"] == "archived":
            raise HTTPException(
                status_code=400,
                detail="entity is archived — chat-history export refused")

        # Pre-flight Letta reachability. The export runs in a subprocess that
        # cannot return a distinct connection-error code, so we probe in-process
        # here (read-only) to surface a clean 503 — the restore-point route gets
        # 503 for free because it exports via the in-process client.
        _state, live = _retrieve(agent_id)
        if live == "unreachable":
            logger.warning("chat-history-export: Letta unreachable for %s", name)
            return JSONResponse(
                status_code=503,
                content={"status": "error",
                         "error": "Letta unreachable — chat history not exported"})

        # Dated basename — snapshot semantics (every click a NEW file). Matches
        # the timestamp shape POST /api/export/{being} uses for write_policy
        # "snapshot". No --force: a same-name collision (same UTC second) makes
        # the script refuse rather than overwrite.
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%d_%H%M%S_UTC")
        archive_basename = f"{name}_Archive_FULL_{ts}.md"
        # Authoritative size/presence read-back. beings_root mirrors the
        # script's own BEINGS_ROOT in production; using the factory param keeps
        # test overrides consistent (same convention as backups_root above).
        archive_path = beings_root / name / "Memory" / archive_basename

        script = Path(__file__).resolve().parent / "export_chat_history.py"
        repo_root = Path(__file__).resolve().parent.parent

        def _sanitize(text: str) -> str:
            # Drop any line carrying a path or an agent_id; strip known prefixes.
            safe: list[str] = []
            for raw in (text or "").splitlines():
                ln = raw.strip()
                if not ln:
                    continue
                low = ln.lower()
                if "/" in ln or "\\" in ln or "agent_id" in low:
                    continue
                for pfx in ("error:", "validation:"):
                    if low.startswith(pfx):
                        ln = ln[len(pfx):].strip()
                        low = ln.lower()
                if ln:
                    safe.append(ln)
            return " ".join(safe).strip() or "chat-history export refused"

        def _parse_message_count(out: str) -> int | None:
            # The ONLY value taken from stdout: the integer leading the
            # "<N> message(s) in range" line. Everything else — including the
            # "target: <full path>" line and the "wrote <N> bytes to <path>"
            # line — is discarded; size comes from the filesystem stat below.
            for raw in (out or "").splitlines():
                ln = raw.strip()
                if ln.endswith("message(s) in range"):
                    head = ln.split(" ", 1)[0]
                    if head.isdigit():
                        return int(head)
            return None

        # BUG-57: the agent_id is NOT passed on argv (world-readable
        # /proc/<pid>/cmdline); export_chat_history resolves it internally
        # from the being manifest. agent_id above stays this route's own
        # precheck.
        argv = [sys.executable, str(script),
                "--being", name,
                "--all", "--output", archive_basename]

        def _run_script(run_argv: list[str],
                        pass_fds: tuple[int, ...] = ()) -> tuple[int, str, str]:
            # Returns only after the script is gone: subprocess.run waits for
            # it, and at the timeout kills it and reaps it before it raises.
            proc = subprocess.run(
                run_argv, cwd=str(repo_root),
                capture_output=True, text=True,
                timeout=CHAT_EXPORT_TIMEOUT_S, pass_fds=pass_fds)
            return proc.returncode, proc.stdout, proc.stderr

        def _job() -> tuple[str, tuple[int, str, str] | None]:
            """The whole export, on its own thread (_export_on_own_thread):
            claim the in-flight mark, take the being's turn lease non-blocking,
            run the script under it — the held descriptor handed down — and
            let go of both only when the script is gone. Returns ("ran", (rc,
            stdout, stderr)), or the refusal ("running" / "busy" /
            "unresolved", None) when nothing was started. A timeout or a
            launch failure propagates, after both are released."""
            with _chat_exports_lock:
                if name in _chat_exports_in_flight:
                    return "running", None
                _chat_exports_in_flight.add(name)
            try:
                if lease is None:
                    # A lease-less construction (unit tests): as before.
                    return "ran", _run_script(argv)
                try:
                    lease_cm = lease.turn_lease(name, "wbc-export", blocking=False)
                    held = lease_cm.__enter__()
                except lease.LeaseBusy as e:
                    return ("unresolved" if isinstance(
                        e, turn_lease.LeaseUnresolved) else "busy"), None
                except turn_store.TurnStoreUnreadable:
                    logger.warning("chat-history-export: turn store unreadable")
                    return "unreadable", None
                try:
                    fd = getattr(held, "fd", None)
                    if isinstance(fd, int):
                        return "ran", _run_script(
                            argv + ["--lease-fd", str(fd)], (fd,))
                    # A lease stand-in with no descriptor (a test harness) has
                    # nothing to hand down.
                    return "ran", _run_script(argv)
                finally:
                    # _run_script returns (or raises) only after the script is
                    # gone, so this hold is the last one.
                    lease_cm.__exit__(None, None, None)
            finally:
                with _chat_exports_lock:
                    _chat_exports_in_flight.discard(name)

        try:
            outcome, ran = await _export_on_own_thread("chat-history-export", _job)
        except subprocess.TimeoutExpired:
            logger.warning("chat-history-export: timed out for %s", name)
            return JSONResponse(
                status_code=504,
                content={"status": "error",
                         "error": "chat-history export timed out"})
        except Exception as e:
            logger.warning("chat-history-export: launch failed (%s)",
                           type(e).__name__)
            return JSONResponse(
                status_code=500,
                content={"status": "error",
                         "error": "could not start chat-history export"})
        if ran is None:
            # Nothing was started: the being is occupied, or an export of it
            # is already in flight.
            return _chat_export_409(name, outcome)
        rc, out, err = ran

        if rc != 0:
            logger.warning("chat-history-export: rc=%d for %s", rc, name)
            return JSONResponse(
                status_code=422,
                content={"status": "refused", "error": _sanitize(err or out)})

        message_count = _parse_message_count(out)
        try:
            archive_present = archive_path.is_file()
            archive_size_bytes = archive_path.stat().st_size if archive_present else 0
        except OSError:
            archive_present = False
            archive_size_bytes = 0
        checked = {
            "export_completed": True,
            "archive_present": archive_present,
            "archive_size_positive": archive_size_bytes > 0,
        }

        logger.info(
            "chat-history-export: name=%s basename=%s size_bytes=%d msg_count=%s",
            name, archive_basename, archive_size_bytes,
            message_count if message_count is not None else "n/a")

        resp = JSONResponse(
            status_code=201,
            content={
                "status": "ok",
                "name": name,
                "exported": True,
                "archive_basename": archive_basename,
                "archive_size_bytes": archive_size_bytes,
                "message_count": message_count,
                "checked": checked,
                "created_at": datetime.now(timezone.utc).isoformat(),
            })
        # OBS-h: a fresh chat-history archive is a preservation event — courtesy-
        # refresh the WILD-03 preservation-facts sidecar (counts/dates only; the
        # dark card-flag is honored inside refresh_continuity). Fail-open; a
        # non-2xx status skips. Mirrors restore_point_apply's hook.
        return await _courtesy_preservation_facts(name, resp)

    @router.post("/snapshots")
    async def create_snapshot(req: SnapshotCreateRequest) -> JSONResponse:
        """Create a Snapshot v1 record by invoking scripts/snapshot_create.py
        (sys.executable) — the verified append-only writer. CREATE-ONLY and
        read-only-safe for the entity: the writer makes no Letta call and no
        fresh .af export, so this endpoint never mutates the agent. There is
        deliberately no list / get / delete / archive / restore snapshot route.

        The response is a STRUCTURED subset parsed from the writer's stdout
        summary — never raw stdout. It carries no filesystem path, no agent_id,
        no .af basename, and no block values; the writer's 'directory:' line is
        dropped explicitly and the 'af:' basename is reduced to a bool. Neither
        the request nor the response body is logged.

          201 {status:"ok", snapshot_id, purpose, lifecycle_state,
               af_present, verification}  — verification may be "incomplete"
               for a valid first snapshot with no prior .af; that is still 201.
          400 invalid name / purpose / reason (no subprocess is launched)
          500 writer non-zero exit or launch failure (sanitized error)
          504 writer timed out
        """
        # Input validation BEFORE any shell-out (mirrors delete_probe).
        _safe_name(req.name)                          # 400 on a bad / path-y name
        if req.purpose not in ("probe", "prepared_home"):
            raise HTTPException(
                status_code=400,
                detail="purpose must be 'probe' or 'prepared_home'")
        if req.reason != "manual":
            raise HTTPException(
                status_code=400, detail="reason must be 'manual' (v1)")

        script = Path(__file__).resolve().parent / "snapshot_create.py"
        repo_root = Path(__file__).resolve().parent.parent

        def _sanitize(text: str) -> str:
            # Drop any line that could carry a filesystem path or an agent_id;
            # strip Error:/validation: prefixes from what remains. Pure string
            # ops (no regex). Falls back to a generic message when nothing safe
            # is left, so a path or id can never reach the response body.
            safe: list[str] = []
            for raw in (text or "").splitlines():
                ln = raw.strip()
                if not ln:
                    continue
                low = ln.lower()
                if "/" in ln or "\\" in ln or "agent_id" in low:
                    continue
                for pfx in ("error:", "validation:"):
                    if low.startswith(pfx):
                        ln = ln[len(pfx):].strip()
                        low = ln.lower()
                if ln:
                    safe.append(ln)
            return " ".join(safe).strip() or "snapshot creation failed"

        def _parse_summary(out: str) -> dict:
            # Extract ONLY the structured fields. The 'directory:' line (a real
            # path) is skipped, and the 'af:' line is reduced to a bool — the
            # .af basename is never read into the result.
            fields: dict = {}
            for raw in (out or "").splitlines():
                ln = raw.strip()
                if ln.startswith("directory:"):
                    continue                          # never surface a path
                if ln.startswith("snapshot_id:"):
                    fields["snapshot_id"] = ln.split(":", 1)[1].strip()
                elif ln.startswith("purpose:"):
                    rest = ln.split(":", 1)[1]
                    if "lifecycle_state:" in rest:
                        _, ls = rest.split("lifecycle_state:", 1)
                        ls = ls.strip()
                        fields["lifecycle_state"] = None if ls in ("", "None") else ls
                elif ln.startswith("af:"):
                    val = ln.split(":", 1)[1].strip().lower()
                    fields["af_present"] = val.startswith("present")
                elif ln.startswith("verification:"):
                    fields["verification"] = ln.split(":", 1)[1].strip()
            return fields

        def _work() -> tuple[int, str, str]:
            proc = subprocess.run(
                [sys.executable, str(script), "--name", req.name,
                 "--purpose", req.purpose, "--reason", req.reason],
                cwd=str(repo_root),
                capture_output=True, text=True, timeout=300,
            )
            return proc.returncode, proc.stdout, proc.stderr

        try:
            rc, out, err = await asyncio.to_thread(_work)
        except subprocess.TimeoutExpired:
            logger.warning("snapshot create timed out: %s", req.name)
            return JSONResponse(
                status_code=504,
                content={"status": "error", "error": "snapshot creation timed out"})
        except Exception as e:                        # could not even launch it
            logger.warning("snapshot create failed to start (%s)", type(e).__name__)
            return JSONResponse(
                status_code=500,
                content={"status": "error",
                         "error": "could not start snapshot writer"})

        if rc != 0:
            return JSONResponse(
                status_code=500,
                content={"status": "error", "error": _sanitize(err)})

        parsed = _parse_summary(out)
        if "snapshot_id" not in parsed or "verification" not in parsed:
            logger.warning(
                "snapshot create: unparseable success output for %s", req.name)
            return JSONResponse(
                status_code=500,
                content={"status": "error",
                         "error": "snapshot writer produced no parseable result"})

        return JSONResponse(
            status_code=201,
            content={
                "status": "ok",
                "snapshot_id": parsed["snapshot_id"],
                "purpose": req.purpose,
                "lifecycle_state": parsed.get("lifecycle_state"),
                "af_present": bool(parsed.get("af_present", False)),
                "verification": parsed["verification"],
            })

    # -- delete endpoint (Phase 2b probes only) ----------------------------

    @router.delete("/probes/{name}")
    async def delete_probe(name: str) -> JSONResponse:
        """Fully delete a probe by shelling out to scripts/probe_lifecycle.py
        delete (sys.executable). Full removal: live agent, scaffold, per-probe
        tools, manifest, and artifact dir. Delete is full removal — it never
        archives. Rejects any name that is not a hearth-probe-* probe (the
        same regex provisioning uses), so a being can never be
        targeted from the UI/API.

        Output is sanitized before it is returned: any line mentioning
        agent_id is dropped, and no stack trace, secret, .env/.af content, or
        tool source is ever surfaced.
          200 {status:"ok", name, deleted:true, message:"Probe deleted."}
          400 invalid probe name
          422 lifecycle refusal (sanitized reason)
          500 unexpected failure (no stack trace)
        """
        if not provisioner.PROBE_NAME_RE.match(name or ""):
            raise HTTPException(
                status_code=400,
                detail="name must match hearth-probe-[a-z0-9-]+",
            )

        script = Path(__file__).resolve().parent / "probe_lifecycle.py"
        repo_root = Path(__file__).resolve().parent.parent

        def _sanitize(text: str) -> str:
            # Never surface a line that could carry an agent_id (e.g. an
            # agent_id-mismatch quarantine reason prints both IDs).
            lines = [
                ln for ln in (text or "").splitlines()
                if "agent_id" not in ln.lower()
            ]
            return "\n".join(lines).strip()

        def _work() -> tuple[int, str, str]:
            proc = subprocess.run(
                [sys.executable, str(script), "delete", "--name", name],
                cwd=str(repo_root),
                capture_output=True, text=True, timeout=300,
            )
            return proc.returncode, proc.stdout, proc.stderr

        try:
            rc, out, err = await asyncio.to_thread(_work)
        except subprocess.TimeoutExpired:
            logger.warning("probe delete timed out: %s", name)
            return JSONResponse(
                status_code=500,
                content={"status": "error", "name": name, "deleted": False,
                         "detail": "probe delete timed out"},
            )
        except Exception as e:  # could not even launch the subprocess
            logger.warning("probe delete failed to start (%s)", type(e).__name__)
            return JSONResponse(
                status_code=500,
                content={"status": "error", "name": name, "deleted": False,
                         "detail": "probe delete could not be started"},
            )

        if rc == 0:
            # An archive the delete could not remove or check is said in one
            # fixed sentence; nothing else from the command's output is used.
            import sweep_orphan_archives
            note = (" " + sweep_orphan_archives.ARCHIVE_CLEANUP_NOTE
                    if any(line == sweep_orphan_archives.ARCHIVE_CLEANUP_INCOMPLETE
                           for line in (out or "").splitlines()) else "")
            return JSONResponse(
                status_code=200,
                content={"status": "ok", "name": name, "deleted": True,
                         "message": f"Probe deleted.{note}"},
            )
        if rc == 2:
            # die()/quarantine/stop-and-report — a clean lifecycle refusal.
            # Its message is a single "error: ..." line, safe to surface once
            # sanitized of any agent_id.
            sanitized = _sanitize(err) or _sanitize(out)
            return JSONResponse(
                status_code=422,
                content={"status": "refused", "name": name, "deleted": False,
                         "detail": sanitized or "probe deletion refused"},
            )
        # Any other exit code is unexpected (e.g. an uncaught traceback on
        # rc=1). Do NOT surface stdout/stderr — it may contain a stack trace.
        logger.warning("probe delete unexpected rc=%s for %s", rc, name)
        return JSONResponse(
            status_code=500,
            content={"status": "error", "name": name, "deleted": False,
                     "detail": "probe deletion failed unexpectedly"},
        )

    # -- delete endpoint (prepared homes) ---------------------

    @router.delete("/beings/{name}")
    async def delete_being(name: str, req: BeingDeleteRequest) -> JSONResponse:
        """Remove a prepared-home being by shelling out to
        scripts/being_lifecycle.py delete --confirmed (sys.executable),
        mirroring delete_probe's subprocess discipline. Refuses probe-shaped
        names (use the probe endpoint). Requires a typed confirmation. The CLI
        keeps preservation snapshots and backups.

        O4-08 (2026-10-11) — before the CLI is launched, i.e. before anything
        is removed:
          1. a FINAL RESTORE POINT is taken through the Create-restore-point
             route's own code (restore_point_apply: fresh export under the
             lock + lease, Snapshot v1 recorded). If it cannot be taken or
             verified, the removal is refused (422, plain reason) and nothing
             is removed. One case goes on without it: Letta says the agent is
             already gone (a retry of a half-finished removal) — there is
             nothing left to export.
          2. EVERY FILE IN THE HOME (Memory with the journal, the chat
             exports and days; Chamber; Lattice; Images; the rest — the
             removal deletes the whole home and a restore point holds none
             of it) is copied into the backups area beside the restore
             points, in "<name>-home-files-<UTC stamp>-<hex>/", same
             layout, links left out. No room for the copy, or a copy that
             fails or does not match, refuses the removal.
        The typed confirm stays the only gate; this adds no lockout.

        ONE hold of the being's turn lease covers all three — the restore
        point, the copy of the home's files and the removal (review fix 2026-10-11).
        The lease is taken once (a busy being is refused 409 before any
        export), handed down to the snapshot writer and to the removal CLI
        (--lease-fd + pass_fds; AGENTS.md §6), and let go only when the CLI
        is gone. So no turn can finish between the restore point and the
        removal and leave memories that are in neither.

        Output is sanitized before return: any line mentioning agent_id is
        dropped, and no stack trace, secret, .env/.af content, filesystem path,
        or tool source is ever surfaced (being_lifecycle already prints only
        the entity name and type-names).
          200 {status:"ok", name, deleted:true, final_restore_point:bool,
               files_kept:int, kept_folder:str|null, kept:{part:int},
               message:"Being removed. ..."}
          400 invalid name / probe-shaped name / failed confirmation
          409 the being is busy (mid-turn / paused by an unfinished change),
              or its own day or Session is still live
          422 lifecycle refusal, or the final restore point / the copy of
              the home's files could not be made, or a complete copy could
              not be confirmed (sanitized one-line reason; the folder is named)
          500 unexpected failure / timeout / launch failure (no stack trace)
        """
        _safe_name(name)                              # 400 on a bad / path-y name
        if name.startswith("hearth-probe-") or "probe" in name:
            raise HTTPException(
                status_code=400,
                detail="use DELETE /api/manage/probes/{name} for probes")
        if req.confirm_name != name or req.confirm_phrase != f"REMOVE {name}":
            raise HTTPException(
                status_code=400,
                detail=(f"confirmation failed: send confirm_name={name!r} and "
                        f'confirm_phrase="REMOVE {name}"'))

        # A day or Session holds the turn lease only inside a turn, so the
        # lease below does not see a paused day or a Session waiting between
        # turns. Refuse before the final restore point. A missing gate, or
        # one that cannot look, refuses nothing (the model-switch convention).
        if live_run_gate is not None:
            try:
                live = live_run_gate(name)
            except Exception:
                logger.warning("being delete: live-run gate could not look")
                live = None
            if live == "day":
                return JSONResponse(
                    status_code=409,
                    content={"status": "refused", "name": name, "deleted": False,
                             "detail": (
                                 f"{name}'s autonomous day is running. Stop it "
                                 "on the Orchestra page and wait for it to end, "
                                 "then press Remove again. Nothing was removed.")})
            if live == "session":
                return JSONResponse(
                    status_code=409,
                    content={"status": "refused", "name": name, "deleted": False,
                             "detail": (
                                 f"{name}'s Session is running. Stop it on the "
                                 "Sessions page and wait for it to end, then "
                                 "press Remove again. Nothing was removed.")})

        script = Path(__file__).resolve().parent / "being_lifecycle.py"
        repo_root = Path(__file__).resolve().parent.parent

        def _sanitize(text: str) -> str:
            # Drop any line that could carry an agent_id (mirror delete_probe).
            lines = [
                ln for ln in (text or "").splitlines()
                if "agent_id" not in ln.lower()
            ]
            return "\n".join(lines).strip()

        def _not_removed(why: str) -> JSONResponse:
            # O4-08: a preservation step failed, so the removal never started.
            return JSONResponse(
                status_code=422,
                content={"status": "refused", "name": name, "deleted": False,
                         "detail": f"Not removed: {why} Nothing was removed."})

        # The restore point's own name checks (unknown name, archived): still
        # the 422 "refused" this endpoint gave for a home it cannot remove.
        try:
            agent_id, _rp_export, _rp_finish = _restore_point_steps(name)
        except HTTPException as e:
            why = e.detail if isinstance(e.detail, str) else "it was refused"
            return _not_removed(
                f"a final restore point could not be taken first ({why}).")

        def _agent_verifiably_gone() -> bool:
            """True only when two more reads agree the agent is gone: Letta
            answers "not found" for it by id, AND lists no agent under the
            being's name. Anything else — the agent is there, a same-named
            agent is there, Letta cannot be reached, any other error — is
            "not verified" (fail closed). Read-only."""
            try:
                client.agents.retrieve(agent_id=agent_id)
                return False                  # it is there: the 404 was false
            except NotFoundError:
                pass
            except Exception as e:
                logger.warning("being delete: gone-check read failed (%s)",
                               type(e).__name__)
                return False
            try:
                # Kimi L15: only an agent under EXACTLY this name counts. The
                # list is asked by name, but whether Letta matches the whole
                # name is not something this code should rest on: a being
                # whose name merely starts with this one is another being.
                return not [a for a in client.agents.list(name=name)
                            if getattr(a, "name", None) == name]
            except Exception as e:
                logger.warning("being delete: gone-check list failed (%s)",
                               type(e).__name__)
                return False

        def _af_holds_this_being(af_basename) -> bool:
            """Kimi M6 — an offline look inside the final restore point just
            written (no import, nothing sent to Letta): the file on disk
            parses as JSON and has the shape the Transporter and
            check_af_import read from an AgentFile — an "agents" list holding
            an agent under THIS being's name with its system text and its
            messages — plus the top-level memory "blocks" list. False on any
            doubt. Nothing from the file is logged or returned."""
            try:
                if not isinstance(af_basename, str) \
                        or Path(af_basename).name != af_basename:
                    return False
                doc = json.loads((backups_root / af_basename).read_bytes())
                agents = doc.get("agents") if isinstance(doc, dict) else None
                if not isinstance(agents, list) \
                        or not isinstance(doc.get("blocks"), list):
                    return False
                for a in agents:
                    if isinstance(a, dict) and a.get("name") == name:
                        msgs, system = a.get("messages"), a.get("system")
                        return (isinstance(msgs, list) and bool(msgs)
                                and isinstance(system, str)
                                and bool(system.strip()))
                return False
            except (OSError, ValueError):
                return False

        def _final_restore_point(held):
            """O4-08 step 1, under the lease this removal holds: the restore
            point route's own export + snapshot code. Returns (taken: bool,
            None) to go on, or (False, response) to stop."""
            rp = _rp_finish(_rp_export(), held)
            try:
                rp_body = json.loads(rp.body)
            except Exception:
                rp_body = {}
            if not isinstance(rp_body, dict):
                rp_body = {}
            if rp.status_code == 409:
                return False, rp               # busy / paused: the existing words
            taken = (rp.status_code == 201
                     and rp_body.get("restore_point_verification") == "ok")
            if taken and not _af_holds_this_being(rp_body.get("af_basename")):
                # Kimi M6: "ok" above means written + JSON + snapshot
                # recorded. There is no second chance after a removal, so the
                # file is also read back and its contents looked at.
                return False, _not_removed(
                    "a final restore point was written, but reading it back "
                    "did not show this being's agent in it (its name, its "
                    "system text, its messages and its memory blocks). The "
                    "file is kept. Press Remove again to take a fresh one.")
            # Live 0.16.8 (found 2026-10-11): exporting an agent that no longer
            # exists answers 500, not "not found". The export's answer is only
            # a hint either way; the second look below is what proves it.
            gone_claim = rp_body.get("agent_gone") is True or (
                not taken and rp.status_code == 500 and _agent_verifiably_gone())
            if not taken and gone_claim \
                    and not _agent_verifiably_gone():
                # Grok W2c #4: ONE "not found" on the export is not proof.
                # A live agent is never removed without a restore point.
                return False, _not_removed(
                    "a final restore point could not be taken first (Letta "
                    "answered that the agent was not found, but a second "
                    "look could not confirm it is gone).")
            if not taken and not gone_claim:
                why = rp_body.get("error") or rp_body.get("detail")
                if rp.status_code == 201:
                    why = "it was written but could not be verified"
                if not isinstance(why, str) or not why.strip():
                    why = "the restore point step failed"
                return False, _not_removed(
                    "a final restore point could not be taken first "
                    f"({why.strip().splitlines()[0]}).")
            return taken, None

        # --- O4-08 step 2: keep the home's files beside the restore points. ---
        # Kimi N2: the entry of the home being read or copied when the copy
        # failed (a path under the home), so the refusal can name it. None
        # when the failure is not about one entry.
        copy_stopped_at: list = [None]

        class _HomeChanged(OSError):
            copy_kept = True

        class _CopyUnconfirmed(Exception):
            """A complete copy is already in the backups area. Not an OSError,
            so the 'could not be made' refusal does not claim otherwise."""

            def __init__(self, folder: str, why: str) -> None:
                super().__init__(why)
                self.folder = folder
                self.why = why

        def _fsync_kept(dest: Path) -> None:
            """Durably land the copy before the home is removed. Not os.sync()
            — that waits on every filesystem on the box."""
            flags = os.O_RDONLY
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            paths = list(dest.rglob("*")) + [dest, backups_root]
            for path in paths:
                fd = os.open(path, flags)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)

        def _keep_home_files() -> dict:
            """Copy every file in the being's home (Memory with its journal,
            chat exports and days, Chamber, Lattice, Images, Hands, the
            Steward's notes, the day records — whatever is there) into a new
            folder in the backups area, same layout. The removal deletes the
            whole home and the restore point holds none of these files
            (Kimi H1, 2026-10-11: only the chat exports used to be kept).
            Links are not followed and not copied (counted, so the answer can
            say so); neither are special files — a pipe, a socket, a device
            (Kimi N1: counted too, the answer used to say "every file" over
            them). Returns {"folder": name or None, "files": n, "parts":
            {top-level entry: n}, "links": n, "special": n} — or, when the backups area
            cannot hold the copy, {"no_room": (MB needed, MB free)} with
            nothing copied. Raises OSError when a
            file cannot be copied or the copy does not match its source —
            after removing the half-made folder (only ever one this call
            made)."""
            home = beings_root / name

            def _fail(e):
                try:
                    copy_stopped_at[0] = Path(e.filename).relative_to(home)
                except (TypeError, ValueError):
                    pass
                raise e

            def _walk_home():
                """(plan, links, special). Plan rows are (rel, size, mtime_ns)
                so a same-size rewrite is a difference too. Links and special
                files are counted, not copied."""
                walked: list[tuple[Path, int, int]] = []
                n_links = 0
                n_special = 0
                if home.is_dir() and not home.is_symlink():
                    for cur, dirs, fnames in os.walk(home, onerror=_fail,
                                                     followlinks=False):
                        n_links += sum(1 for d in dirs
                                       if (Path(cur) / d).is_symlink())
                        dirs[:] = sorted(d for d in dirs
                                         if not (Path(cur) / d).is_symlink())
                        for fn in sorted(fnames):
                            src = Path(cur) / fn
                            copy_stopped_at[0] = src.relative_to(home)
                            if src.is_symlink():
                                n_links += 1
                            elif src.is_file():
                                st = src.stat()
                                walked.append((src.relative_to(home),
                                               st.st_size, st.st_mtime_ns))
                            else:
                                n_special += 1
                copy_stopped_at[0] = None
                return walked, n_links, n_special

            plan, links, special = _walk_home()
            kept = {"folder": None, "files": 0, "parts": {}, "links": links,
                    "special": special}
            if not plan:
                if home.is_dir() and not home.is_symlink():
                    again, links2, special2 = _walk_home()
                    if (sorted(again) != sorted(plan) or links2 != links
                            or special2 != special):
                        changed = _HomeChanged("home changed before the removal")
                        changed.copy_kept = False
                        raise changed
                return kept
            backups_root.mkdir(parents=True, exist_ok=True)
            need = sum(n for _, n, _m in plan) + _KEEP_HOME_HEADROOM
            free = shutil.disk_usage(backups_root).free
            if free < need:
                mb = 1024 * 1024
                return {"no_room": (need // mb + 1, free // mb)}
            ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            dest = backups_root / f"{name}-home-files-{ts}-{secrets.token_hex(4)}"
            dest.mkdir(parents=True, exist_ok=False)
            try:
                for rel, size, _mtime in plan:
                    copy_stopped_at[0] = rel
                    out = dest / rel
                    out.parent.mkdir(parents=True, exist_ok=True)
                    # Never through a link: a file swapped for one after the
                    # walk above comes out as a link, and is refused below.
                    shutil.copy2(home / rel, out, follow_symlinks=False)
                    if out.is_symlink() or out.stat().st_size != size \
                            or (home / rel).stat().st_size != size:
                        raise OSError("copy size mismatch")
                    part = rel.parts[0]
                    kept["parts"][part] = kept["parts"].get(part, 0) + 1
                copy_stopped_at[0] = None
                made = sum(1 for q in dest.rglob("*")
                           if q.is_file() and not q.is_symlink())
                if made != len(plan):
                    raise OSError("copy count mismatch")
            except OSError:
                shutil.rmtree(dest, ignore_errors=True)
                raise
            try:
                again, links2, special2 = _walk_home()
            except OSError as e:
                why = ("a file vanished while the home was checked again"
                       if isinstance(e, FileNotFoundError)
                       else "the home could not be checked again")
                raise _CopyUnconfirmed(dest.name, why) from e
            if (sorted(again) != sorted(plan) or links2 != links
                    or special2 != special):
                raise _HomeChanged("home changed during copy")
            try:
                _fsync_kept(dest)
            except OSError as e:
                raise _CopyUnconfirmed(
                    dest.name, "it could not be synced to disk") from e
            kept["folder"] = dest.name
            kept["files"] = len(plan)
            return kept

        def _work(held) -> tuple[int, str, str]:
            cmd = [sys.executable, str(script), "delete", "--name", name,
                   "--confirmed"]
            if req.external_ack:
                cmd.append("--external-ack")
            # The lease this route holds goes down to the CLI, which would
            # otherwise take the same lease and refuse the being as mid-turn.
            fd = getattr(held, "fd", None)
            pass_fds = ()
            if isinstance(fd, int):
                cmd += ["--lease-fd", str(fd)]
                pass_fds = (fd,)
            proc = subprocess.run(
                cmd, cwd=str(repo_root),
                capture_output=True, text=True, timeout=300, pass_fds=pass_fds,
            )
            return proc.returncode, proc.stdout, proc.stderr

        handed: dict = {}

        def _run(held) -> JSONResponse:
            # CONC-001: everything from the final restore point to the removal
            # is ONE owned job under the lock and the turn lease that
            # _guarded_mutation holds below (`held`); the confirmation / name
            # gates above stay outside the guard (the CONC-001 principle). A
            # plain callable: it runs on the owned job's thread (I1), so the
            # lock and the lease are held until the subprocess has returned
            # even if the request is cancelled.
            final_restore_point, stop = _final_restore_point(held)
            if stop is not None:
                return stop
            try:
                kept = _keep_home_files()
            except _HomeChanged as e:
                logger.warning("being delete: home changed during the copy")
                if e.copy_kept:
                    return _not_removed(
                        "its home changed while the copy was being made (a file "
                        "was added or rewritten). The copy was kept. Press Remove "
                        "again.")
                return _not_removed(
                    "its home changed while it was being checked. Nothing was "
                    "copied. Press Remove again.")
            except _CopyUnconfirmed as e:
                logger.warning(
                    "being delete: copy kept but not confirmed (%s)",
                    type(e).__name__)
                folder = "".join(
                    c if c.isprintable() and c not in "/\\" else "?"
                    for c in e.folder)[:200]
                why = e.why        # one of this route's own fixed sentences
                return _not_removed(
                    f"a copy of its files was made but {why}. "
                    f"The folder {folder} is kept. Press Remove again.")
            except OSError as e:
                logger.warning("being delete: home files could not be kept (%s)",
                               type(e).__name__)
                why = ("a copy of its files (its Memory, Chamber and the "
                       "rest of its home) could not be made in the backups "
                       "area first")
                if copy_stopped_at[0] is None:
                    return _not_removed(why + ".")
                # Kimi N2: name the entry (the being's own file, a path under
                # its home) and the way forward — the same sentence three
                # times over gave the Steward nothing to act on.
                entry = "".join(c if c.isprintable() else "?"
                                for c in str(copy_stopped_at[0]))[:200]
                return _not_removed(
                    f"{why}: the copy stopped at {entry} in its home folder. "
                    "Fix or remove that file, then press Remove again.")
            if "no_room" in kept:
                need_mb, free_mb = kept["no_room"]
                return _not_removed(
                    "there is not enough free space in the backups area to "
                    "keep a copy of its files first (about "
                    f"{need_mb} MB needed, {free_mb} MB free). Free some "
                    "space there, then press Remove again.")
            try:
                rc, out, err = _work(held)
            except subprocess.TimeoutExpired:
                logger.warning("being delete timed out: %s", name)
                # Kimi L14: the removal was cut off and may be half done. Say
                # what was kept before it started, and that pressing Remove
                # again is safe (a being whose agent is already gone is
                # carried on from there — R4 / F2).
                made = [w for w, yes in (
                    ("a final restore point", final_restore_point),
                    ("a copy of its files", bool(kept["files"]))) if yes]
                kept_first = (f" Before it started, {' and '.join(made)} "
                              f"{'were' if len(made) > 1 else 'was'} made."
                              if made else "")
                return JSONResponse(
                    status_code=500,
                    content={"status": "error", "name": name, "deleted": False,
                             "detail": "The removal timed out and may have "
                                       f"stopped partway.{kept_first} Pressing "
                                       "Remove again is safe: it carries on "
                                       "from where this stopped."},
                )
            except Exception as e:  # could not even launch the subprocess
                logger.warning("being delete failed to start (%s)",
                               type(e).__name__)
                return JSONResponse(
                    status_code=500,
                    content={"status": "error", "name": name, "deleted": False,
                             "detail": "being removal could not be started"},
                )

            if rc == 0:
                # The CLI leaves the lease file alone while this route still
                # holds it; it is swept below, once the lease is let go.
                if isinstance(getattr(held, "fd", None), int):
                    handed["lease_path"] = getattr(held, "path", None)
                took = ("A final restore point was taken first."
                        if final_restore_point else
                        "Its agent was already gone, so no final restore "
                        "point could be taken.")
                if kept["files"]:
                    parts = ", ".join(
                        f"{part} {n} file{'' if n == 1 else 's'}"
                        for part, n in sorted(kept["parts"].items()))
                    # "every file" is untrue when links or special files were
                    # left out, and when no final restore point was taken
                    # (the agent was already gone).
                    if kept["links"] or kept["special"] or not final_restore_point:
                        lead = "A copy of the ordinary files in its home was kept"
                    else:
                        lead = "A copy of every file in its home was kept"
                    kept_words = (f" {lead} "
                                  "in the backups area, beside the restore "
                                  f"points, in the folder {kept['folder']} "
                                  f"({parts}).")
                else:
                    kept_words = (" Its home held no files, so there was "
                                  "nothing more to keep.")
                if kept["links"]:
                    kept_words += (f" {kept['links']} link"
                                   f"{'' if kept['links'] == 1 else 's'} to "
                                   "files elsewhere "
                                   f"{'was' if kept['links'] == 1 else 'were'}"
                                   " not copied (what they point to was not "
                                   "removed).")
                if kept["special"]:
                    one = kept["special"] == 1
                    kept_words += (f" {kept['special']} special "
                                   f"file{'' if one else 's'} (not "
                                   f"{'an ordinary file' if one else 'ordinary files'}"
                                   f") {'was' if one else 'were'} not copied.")
                import being_lifecycle
                incomplete = any(
                    line == being_lifecycle.WARM_CLEANUP_INCOMPLETE
                    for line in (out or "").splitlines())
                note = (" " + being_lifecycle.WARM_CLEANUP_NOTE
                        if incomplete else "")
                # The same for an archive the removal could not remove or check.
                if any(line == being_lifecycle.soa.ARCHIVE_CLEANUP_INCOMPLETE
                       for line in (out or "").splitlines()):
                    note += " " + being_lifecycle.soa.ARCHIVE_CLEANUP_NOTE
                return JSONResponse(
                    status_code=200,
                    content={"status": "ok", "name": name, "deleted": True,
                             "final_restore_point": final_restore_point,
                             "files_kept": kept["files"],
                             "kept_folder": kept["folder"],
                             "kept": kept["parts"],
                             "message": f"Being removed. {took}{kept_words} "
                                        "Earlier restore points and snapshots "
                                        f"are kept.{note}"},
                )
            if rc == 2:
                # being_lifecycle die() — a clean refusal, one sanitized "error:"
                # line (it never prints agent_id or paths).
                sanitized = _sanitize(err) or _sanitize(out)
                return JSONResponse(
                    status_code=422,
                    content={"status": "refused", "name": name, "deleted": False,
                             "detail": sanitized or "being removal refused"},
                )
            # Any other exit code is unexpected. Do NOT surface stdout/stderr —
            # it may contain a stack trace.
            logger.warning("being delete unexpected rc=%s for %s", rc, name)
            return JSONResponse(
                status_code=500,
                content={"status": "error", "name": name, "deleted": False,
                         "detail": "being removal failed unexpectedly"},
            )

        # CONC-001 mid-turn guard, one hold for the whole removal: the
        # in-process per-agent lock, and the being's turn lease (holder
        # "being-delete"), taken non-blocking — a being that is mid-turn
        # (Lounge / Telegram / Session / Orchestra day / Hands run) or paused
        # by an unfinished change gets the fast, sanitized 409 before anything
        # is exported. hand_lease=True: `_run` receives the held lease and
        # hands it down to the snapshot writer and to the being_lifecycle
        # subprocess (which would otherwise take the SAME lease itself and
        # refuse); neither child releases it.
        resp = await _guarded_mutation(name, agent_id, "being-delete", _run,
                                       hand_lease=True)
        # The home is gone and the lease is let go: sweep its orphan lease
        # file (the CLI does this itself only when it took the lease itself).
        # Best-effort; never fatal — the removal already succeeded.
        lease_path = handed.get("lease_path")
        if lease_path is not None:
            try:
                Path(lease_path).unlink(missing_ok=True)
            except OSError:
                pass
        return resp

    return router
