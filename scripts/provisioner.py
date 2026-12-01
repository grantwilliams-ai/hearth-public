"""Phase 1a — core provisioning logic for probes and being shells.

Importable module (no argparse). Two public entry points:

    provision_probe(client, cfg: dict) -> ProvisionResult
    provision_being(client, cfg: dict) -> ProvisionResult

Both are synchronous; callers run them off the event loop via
asyncio.to_thread (the manage_router pattern). Every step tracks what it
created so a mid-flight failure rolls back ONLY this call's artifacts —
never pre-existing files, never shutil.rmtree, never a parent dir made
speculatively.

Reuse, not duplication:
  - probe scaffold + manifest come from probe_lifecycle
    (_create_probe_scaffold / write_manifest / assert_name_safe / the
    CATEGORY_* tables) — so the on-disk shape stays identical to the CLI.
  - custom tool source comes from the existing registrars' public
    render_source() + template functions — so tool bodies never drift.
    No registrar needed a code change (see the build notes).

Safety honored (AGENTS.md):
  - §2.1/§2.2: no secrets/agent_id/block_id/token in any result or log.
  - §2.10: probe rollback may delete its just-created agent (name carries
    'probe', guarded by assert_name_safe); BEING rollback NEVER deletes
    the agent — it cleans scaffold/blocks/tools and leaves the agent with
    a loud warning for manual review.
  - probe_lifecycle/registrar helpers that call die()->sys.exit are wrapped
    in try/except SystemExit so a server worker can never be killed.
"""

from __future__ import annotations

import contextlib
from letta_writes import one_shot_client
import functools
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import probe_lifecycle  # scripts/ (on sys.path in the Hearth process)
import model_swap  # scripts/ — is_api_model + generous-window clamp
import being_config  # scripts/ — atomic_write_yaml (manifest I/O owner)
import register_journal_tool as _journal
import register_chamber_tools as _chamber
import register_lattice_tools as _lattice
import register_stop_session_tool as _stop
import register_hands_tool as _request_hands
import register_life_log_tool as _life_log
# Additional registrars — registered in CUSTOM_GROUPS so the post-provision
# tool_manager can drive all custom-group bundles through _attach_custom_group with no
# tool-source duplication. They are NOT part of BEING_BUNDLE or PROBE_TOOLS, so
# provisioning attaches them only if a caller explicitly lists them in cfg
# (default provisioning behavior is unchanged).
import register_list_memory_files_tool as _list_memory_files
import register_legacy_reader as _legacy_reader
import register_image_tools as _image
import register_community_tools as _community
import register_image_mistral_tools as _image_mistral
import register_robot_tools as _robot
import register_web_tools as _web
import error_surface  # scripts/ — OCT-04 bounded failure text + log line

logger = logging.getLogger("hearth.provisioner")

REPO_ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = REPO_ROOT / ".env.letta"
BEINGS_ROOT = Path("/mnt/vault/beings")
PROBES_DIR = Path("/mnt/vault/probes")

# Probe creation defaults.
DEFAULT_CHAT_MODEL = "ollama/mistral-small:24b"
# Every home's archival memory embeds through the Hearth's embedding door
# (scripts/embed_router.py on the docker bridge): Qwen3-Embedding-8B on the Z13,
# the desktop's copy of the same weights as the fallback (Grant, 2026-10-22).
# Fixed at creation and never changed by a model swap (AGENTS.md §6). The door
# drops the house OpenAI key Letta sends with any openai-type embedder.
EMBEDDING_ENDPOINT = "http://172.17.0.1:8731/v1"
EMBEDDING_CONFIG = {
    "embedding_endpoint_type": "openai",
    "embedding_endpoint": EMBEDDING_ENDPOINT,
    "embedding_model": "qwen3-embedding-8b",
    "embedding_dim": 4096,
    "embedding_chunk_size": 300,
}
PROBE_SYSTEM = "I am a Hearth test probe."

# OPT-IN API conversation-profile seed (conversation_profiles slice, Step 2).
# DEFAULT provisioning never touches this — only a truthy cfg["seed_api_profiles"]
# seeds it. N-capable list (two for now). conversation_id is null at seed time
# (threads are created lazily on first use). Handles verified against
# model_options.json (2026-06-09): anthropic/claude-sonnet-4-6, google_ai/gemini-flash-latest.
API_PROFILE_SEED = [
    {"key": "primary", "label": "primary",
     "conversation_id": None,
     "model": "anthropic/claude-sonnet-4-6",
     "role": "Primary conversation — the main place we talk and think together",
     "editable_blocks": ["self_state", "threads"],
     "life_log_append": True},
    {"key": "brainstorm", "label": "brainstorm",
     "conversation_id": None,
     "model": "google_ai/gemini-flash-latest",
     "role": "Lighter, long-context brainstorming and quick thinking",
     "editable_blocks": ["threads"],
     "life_log_append": True},
]
# The generous agent-level window for API beings now lives in model_swap
# (GENEROUS_WINDOW_CEILING/FRACTION, clamped to the live model max). Per-
# conversation window is non-functional on 0.16.7, so it is controlled at the
# agent level (HEARTH_STATE §6). The old flat API_PROFILE_AGENT_WINDOW constant
# was removed when the per-model clamp replaced it.

PROBE_NAME_RE = re.compile(r"hearth-probe-[a-z0-9-]+\Z")
BEING_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]*\Z")
SCAFFOLD_MODE = 0o775  # owner+group write, world read (queue-fix pattern)

# Built-in Letta tools — resolved from the global registry by name.
BUILTIN_TOOLS = {
    "core_memory_append",
    "core_memory_replace",
    "archival_memory_search",
    "archival_memory_insert",
    "web_search",
}

# Custom tool groups -> (registrar module, template funcs, vault subdirs the
# tools write into). The subdirs must exist before the tool is *called*; they
# are created after the being/probe scaffold root exists (see flow below).
CUSTOM_GROUPS = {
    "journal": (_journal, (_journal.journal_read, _journal.journal_write), ("Memory",)),
    "chamber": (
        _chamber,
        (_chamber.chamber_read, _chamber.chamber_write,
         _chamber.chamber_list, _chamber.chamber_delete,
         _chamber.find_in_chamber, _chamber.chamber_move,
         _chamber.chamber_mkdir),
        ("Chamber",),
    ),
    "lattice": (
        _lattice,
        (_lattice.lattice_list, _lattice.lattice_read, _lattice.lattice_write,
         _lattice.find_in_lattice),
        ("Lattice",),
    ),
    "stop_session": (_stop, (_stop.stop_session,), ("Memory",)),
    # request_hands — being-callable Hands trigger. Writes a signal into the
    # being's private Hands/.queue/; the Hearth-side watcher launches the run.
    "request_hands": (_request_hands, (_request_hands.request_hands,), ("Hands",)),
    # Life log — agent-level, fixed Chamber/Logs/life_log.md path. NOT in
    # BEING_BUNDLE/PROBE_TOOLS: attached only via the opt-in profile path
    # (the tool creates Chamber/Logs/ lazily, so no subdir pre-creation needed).
    "life_log": (_life_log, (_life_log.life_log_append,), ("Chamber",)),
    # ── bundles below added for post-provision management (tool_manager) ──
    # Purely additive: nothing in provisioning iterates CUSTOM_GROUPS to
    # auto-attach (every reader guards with `if t in CUSTOM_GROUPS`), and these
    # keys are absent from BEING_BUNDLE / PROBE_TOOLS, so the default probe and
    # being flows never touch them.
    "list_memory_files": (
        _list_memory_files, (_list_memory_files.list_memory_files,), ("Memory",)),
    "legacy_reader": (
        _legacy_reader,
        (_legacy_reader.read_legacy_history, _legacy_reader.find_in_memory),
        ("Memory",)),
    # Images/.queue is created with a special ownership/mode fix by the
    # tool_manager (not the generic subdir loop), so only "Images" is listed.
    #
    # SPLIT [IMG-05]: "image" was one all-or-nothing group of four tools, so
    # giving a being free local image-making ALSO handed it the billed OpenAI
    # tool — there was no way to have one without the other. Now:
    #
    #   image        — the free local room: make (ComfyUI), look, describe.
    #                  Three tools; the ordinary thing to give a being.
    #   image_paid   — the billed OpenAI backend alone. A deliberate,
    #                  separate opt-in the Steward adds on purpose.
    #
    # Both declare ("Images",) so the folder + queue fix land either way and
    # either group works alone. A being with both simply has four tools, as
    # before, so this widens the choice without narrowing anyone's.
    "image": (
        _image,
        (_image.image_generate_comfyui, _image.image_list,
         _image.image_describe),
        ("Images",),
    ),
    "image_paid": (
        _image,
        (_image.image_generate,),
        ("Images",),
    ),
    # image_google [IMG-10] — the hosted Google pair, a THIRD deliberate
    # opt-in beside "image" (free local) and "image_paid" (billed OpenAI):
    #
    #   image_describe_google — hosted looking (seconds, fractions of a cent,
    #                           own 50/day fence)
    #   image_generate_google — hosted making AND editing (image+text→image;
    #                           spends from the SAME 20/day billed-image
    #                           ledger as image_paid's tool)
    #
    # Both verbs stay side channels — file in the being's Images/ folder in,
    # TEXT out — so history remains portable to any model (IMG-09). Declares
    # ("Images",) like its siblings, so the group works alone.
    "image_google": (
        _image,
        (_image.image_describe_google, _image.image_generate_google),
        ("Images",),
    ),
    # image_mistral [2026-09-20] — the hosted Mistral pair, a FOURTH deliberate
    # opt-in beside "image" (free local), "image_paid" (billed OpenAI) and
    # "image_google" (billed hosted Google). Grant's ruling: each provider on
    # its OWN key, so both tools read MISTRAL_API_KEY at call time (the Vibe /
    # Pro plan key: usage draws on the plan allowance, pay-as-you-go is off).
    #
    #   image_describe_mistral — hosted looking (~1-2 s, its OWN 50/day fence)
    #   image_generate_mistral — hosted making (spends from the SAME 20/day
    #                            billed-image ledger as the other paid makers)
    #
    # Both stay side channels — file in, TEXT out (IMG-09).
    "image_mistral": (
        _image_mistral,
        (_image_mistral.image_describe_mistral,
         _image_mistral.image_generate_mistral),
        ("Images",),
    ),
    # image_file [2026-09-20] — the filing verbs: a being's own caption beside a
    # picture, and putting a picture away in Images/Archive/ and bringing it
    # back. Free, local, no network. ARCHIVE NEVER DELETES and never overwrites;
    # the Lounge image route falls back to Archive so old previews survive.
    # Its own opt-in group (FILE_TOOL_FUNCS, deliberately NOT in the registrar's
    # TOOL_FUNCS) so a being can file without carrying any maker, and vice versa.
    "image_file": (_image, _image.FILE_TOOL_FUNCS, ("Images",)),
    # Community tools share one filesystem tree (_shared/CommunitySpace); it is
    # bootstrapped once via _community.bootstrap_community_space(), never
    # per-being, so no per-being subdir is declared here.
    "community": (
        _community,
        (_community.community_list, _community.community_read,
         _community.community_write, _community.find_in_community),
        (),
    ),
    # The desk robot [ROBOT-01] — five packets of ONE tool each, so a being
    # carries only what the Steward attaches (tool schemas are the per-turn
    # cost, HEARTH_STATE §6). Each calls the Robot Line over the docker bridge
    # with ROBOT_LINE_TOKEN read at call time; the Robot Line decides whether
    # this being may use the robot. Pictures read Images; no packet writes files.
    # Not in BEING_BUNDLE / PROBE_TOOLS: attached only on purpose.
    "robot_move": (_robot, (_robot.robot_move,), ()),
    "robot_light": (_robot, (_robot.robot_light,), ()),
    "robot_face": (_robot, (_robot.robot_face,), ()),
    "robot_pictures": (_robot, (_robot.robot_picture,), ("Images",)),
    # Status reads nothing and moves nothing: a being can ask whether it is
    # embodied right now without poking the robot to find out.
    "robot_status": (_robot, (_robot.robot_status,), ()),
}

# Tools a probe may request (reject anything else — never silently ignore).
PROBE_TOOLS = BUILTIN_TOOLS | {"journal", "chamber", "stop_session"}

# Built-in Letta tools the Hearth attaches as one bundle. Letta 0.16.8 leaves the
# archival pair off a letta_v1_agent (it marks them deprecated there), so a home
# gets them only if the Hearth attaches them (found 2026-10-22).
BUILTIN_BUNDLES = {
    "archival": ("archival_memory_insert", "archival_memory_search"),
}

# Default being tool bundle (provision_being only).
BEING_BUNDLE = ("journal", "chamber", "lattice", "stop_session", "request_hands",
                "archival")
BEING_FOLDERS = ("Memory", "Chamber", "Lattice", "Images", "Hands")

STANDARD_PROBE_BLOCKS = [
    {
        "label": "persona",
        "description": "Probe identity.",
        "value": ("I am a Hearth test probe. I am here to help validate "
                  "Hearth behavior in a bounded test context."),
        "limit": 2000,
    },
    {
        "label": "human",
        "description": "Steward context.",
        "value": "Name: Steward. Role: testing provisioner.",
        "limit": 2000,
    },
]

# Canonical scaffold text for the two autonomy-foundation blocks below. These
# are the source-of-truth template strings; docs/design/SELF_STATE_AND_THREADS_V1.md
# reproduces them verbatim and must stay in sync. They ship pre-filled and stay
# being-editable (no read_only); the being makes them its own over time.
SELF_STATE_TEMPLATE = """\
# Self-State

## Present orientation
A brief note about how I am currently situated: mood, stance, energy, concerns, or readiness.

## Current focus
The main thing I am carrying right now.

## Near intentions
What I may want to do soon, in the next chat or session.

## Longer intentions
What I seem to care about across time.

## Requests for Grant
Anything I want Grant to know, ask, review, help with, avoid, or schedule.

## Cognitive preferences
Notes about which models, tools, pacing, formats, or rituals help me think well.

## Last meaningful update
YYYY-MM-DD — one sentence about what changed.

## Guidance
Keep this brief. This is a compass, not a journal. Use files or journal entries for longer records.
"""

THREADS_TEMPLATE = """\
# Threads

A thread is an ongoing line of attention: something I am working on, carrying, pausing, exploring, or may want to continue.

## Active
- [active] Thread name — one sentence about what is ongoing and why it matters.

## Paused
- [paused] Thread name — one sentence about what is waiting and what would help resume it.

## Seeds
- [seed] Thread name — one sentence about an idea that may become active later.

## Completed / Integrated
- [done] Thread name — one sentence about what resolved or became part of me.

## Guidance
Keep this as an index, not a full archive. Longer notes belong in journal, Memory, Chamber, or Lattice files.
"""

# Neutral defaults for a prepared home (provision_being). A prepared home is
# neither a resident nor a probe: the persona is an explicit placeholder that
# sets no identity, and the human block is plain Steward context with none of
# the probe's "testing provisioner" framing. Never reuse STANDARD_PROBE_BLOCKS
# here — that would stamp a prepared home with a disposable probe identity.
# self_state and threads are autonomy-foundation defaults: a compact compass and
# a light thread index, both being-editable (see the design doc).
STANDARD_BEING_BLOCKS = [
    {
        "label": "persona",
        "description": "Placeholder for a prepared home; no identity set yet.",
        "value": ("This is a prepared home awaiting its being. No persona or "
                  "identity has been set yet."),
        "limit": 2000,
    },
    {
        "label": "human",
        "description": "Steward context.",
        "value": "Name: Steward.",
        "limit": 2000,
    },
    {
        "label": "self_state",
        "description": ("The being's own compact compass: present orientation, "
                        "current focus, near and longer intentions, requests for "
                        "Grant, cognitive preferences, and last meaningful update. "
                        "Brief by design; being-editable."),
        "value": SELF_STATE_TEMPLATE,
        "limit": 3000,
    },
    {
        "label": "threads",
        "description": ("The being's own index of ongoing lines of attention: "
                        "active, paused, seed, and completed threads. A light "
                        "index, not an archive; being-editable."),
        "value": THREADS_TEMPLATE,
        "limit": 4000,
    },
]


@dataclass
class ProvisionResult:
    status: str                                     # "ok" | "failed" | "partial"
    name: str
    kind: str                                       # "probe" | "being"
    agent_created: bool = False
    blocks_created: list[str] = field(default_factory=list)   # block labels
    tools_attached: list[str] = field(default_factory=list)   # tool names
    scaffold_created: list[str] = field(default_factory=list)    # paths confirmed on disk
    scaffold_attempted: list[str] = field(default_factory=list)  # attempted, absent at return
    manifest_path: str | None = None
    warnings: list[str] = field(default_factory=list)
    error: str | None = None
    rollback_performed: bool = False
    rollback_errors: list[str] = field(default_factory=list)


class ProvisionError(Exception):
    """Internal control-flow error. Message prefixed 'validation: ' for
    bad input (caller maps to HTTP 400); otherwise an operational failure."""


def _failure_text(exc: BaseException, *, stage: str, name: str, step: str,
                  model: str | None) -> str:
    """OCT-04: what a failed provision may say in ProvisionResult.error, which
    the management response and the Transporter's donor card both carry.

    A Hearth-authored 'validation: ...' refusal keeps its words. Anything else
    — an SDK or provider exception (its text can quote the request: block
    values, ids, headers), an OS error, an internal ProvisionError — becomes
    '<step> failed (model <handle>): <ExceptionType> (ref: <ref>)'. The step is
    the one this provision was on and the handle the one it chose (request or
    Hearth default) — so the Steward still learns WHICH step and WHICH model
    handle — while the exception itself is named only by its type. One
    diagnostic line (type, causes, a file:line stack; never the text) is logged
    under that ref; HEARTH_RAW_ERROR_DIAGNOSTICS=1 adds the raw detail to the
    log only."""
    if isinstance(exc, ProvisionError) and str(exc).startswith("validation:"):
        return str(exc)
    ref = error_surface.new_ref()
    error_surface.log_error(logger, ref, exc, stage=stage, being=name,
                            context={"step": step, "model": model})
    return error_surface.step_failure(step, exc, ref, model=model)


# ── small helpers ──────────────────────────────────────────────────────────

def _env_default_model() -> str | None:
    """Read only LETTA_DEFAULT_MODEL from .env.letta. Never echoes the file."""
    if not ENV_FILE.is_file():
        return None
    try:
        for raw in ENV_FILE.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            if k.strip() == "LETTA_DEFAULT_MODEL":
                return v.strip().strip('"').strip("'") or None
    except OSError:
        return None
    return None


def _chosen_model(cfg: dict) -> str:
    return (cfg.get("model") or _env_default_model() or DEFAULT_CHAT_MODEL)


def _registry_ids(client) -> dict[str, str]:
    """name -> id for the global tool registry (deduped by name)."""
    out: dict[str, str] = {}
    for t in client.tools.list():
        n = getattr(t, "name", None)
        if n and n not in out:
            out[n] = getattr(t, "id", None)
    return out


def _attach_builtin_bundle(client, agent_id: str, key: str,
                           registry: dict[str, str], result) -> None:
    """Attach every member of built-in bundle `key` by its registry id.

    A built-in bundle is part of the floor: a member missing from Letta's
    registry raises ProvisionError (the provision rolls back) before anything
    is attached — never a half-equipped home."""
    missing = [m for m in BUILTIN_BUNDLES[key] if not registry.get(m)]
    if missing:
        raise ProvisionError(f"not in Letta's tool registry: {', '.join(missing)}")
    for member in BUILTIN_BUNDLES[key]:
        client.agents.tools.attach(registry[member], agent_id=agent_id)
        result.tools_attached.append(member)


def upsert_options(mod) -> dict:
    """What a tool upsert for registrar `mod` carries besides the source.

    OCT-06: the reader registrars declare RETURN_CHAR_LIMIT (Letta's own cap on
    a tool's reply, made explicit). Every path that turns a registrar body into
    a tool row passes it — _attach_custom_group below, and the Well-Being
    Center's attach and Refresh in tool_manager — so the cap is the same
    whichever door wrote the row. A module that declares none (every
    non-reader registrar) passes nothing, exactly as before."""
    limit = getattr(mod, "RETURN_CHAR_LIMIT", None)
    return {} if limit is None else {"return_char_limit": limit}


def _attach_web_reader(client, agent_id, builtin_name, result) -> None:
    """Called right after a built-in tool is attached, by BOTH provisioning
    paths (probe and being). When that tool is `web_search`, attach the other
    half of the web capability: the Hearth's guarded page reader, never Letta's
    built-in fetch_webpage. Any other built-in: nothing.

    The reader is ONE global registry row (register_web_tools), so its id is
    deliberately NOT handed to the caller's rollback list — a failed provision
    must never delete a tool other beings use. Rollback removes the agent, and
    the attachment goes with it. A request for `web_search` is the only way to
    get the reader here; it is not a name a probe or bundle asks for itself."""
    if builtin_name != "web_search":
        return
    wid = _web.ensure_registered(client)
    client.agents.tools.attach(wid, agent_id=agent_id)
    result.tools_attached.append(_web.TOOL_NAME)


def _attach_custom_group(client, agent_id, group, being, ident, result, created_tool_ids):
    """Render + upsert + attach one custom tool group. Tracks created tool
    ids for rollback. Does not create directories (done after scaffold).

    HR-007: upsert-by-name returns the EXISTING row's stable id when the name
    is already registered, so "upserted" is not "created". Snapshot the
    registry names BEFORE upserting and track for rollback ONLY names absent
    from the snapshot — the upsert itself stays unconditional (the BUG-19
    source-refresh contract) and attach/tools_attached are unchanged."""
    mod, funcs, _subdirs = CUSTOM_GROUPS[group]
    pre = set(_registry_ids(client))
    for func in funcs:
        # render_source() may sys.exit on a malformed template — wrap it.
        try:
            src = mod.render_source(func, being=being, being_ident=ident)
        except SystemExit as exc:
            raise ProvisionError(f"render failed for {group}: {exc}")
        tool = client.tools.upsert(source_code=src, **upsert_options(mod))
        tid = getattr(tool, "id", None)
        tname = getattr(tool, "name", None) or f"{func.__name__}_{ident}"
        if not tid:
            raise ProvisionError(f"upsert returned no id for {tname}")
        if tname not in pre:
            created_tool_ids.append(tid)
        client.agents.tools.attach(tid, agent_id=agent_id)
        result.tools_attached.append(tname)


def _make_dirs(paths: list[Path], created_paths: list[tuple[str, Path]],
               result: ProvisionResult) -> None:
    """mkdir each path (parents=False), chmod to SCAFFOLD_MODE, track it.

    Parent must already exist (never create parents speculatively)."""
    for p in paths:
        if p.exists():
            continue
        p.mkdir(parents=False, exist_ok=True)
        try:
            p.chmod(SCAFFOLD_MODE)
        except OSError:
            pass
        created_paths.append(("dir", p))
        result.scaffold_created.append(str(p))


def _finalize_scaffold_report(result: ProvisionResult) -> None:
    """Partition reported scaffold paths by on-disk reality at return time.

    scaffold_created accumulates paths as they are created or handed back by a
    scaffold helper during a run; some entries may not be present on disk when
    we return — a path a rollback has since removed, or one a helper reported
    but did not actually create. Move any such path out of scaffold_created and
    into scaffold_attempted so the response only ever advertises paths the
    caller can actually find. Idempotent."""
    confirmed: list[str] = []
    for p in result.scaffold_created:
        if Path(p).exists():
            confirmed.append(p)
        elif p not in result.scaffold_attempted:
            result.scaffold_attempted.append(p)
    result.scaffold_created = confirmed


def _rollback(client, *, name: str, kind: str, agent_id: str | None,
              block_ids: list[str], tool_ids: list[str],
              created_paths: list[tuple[str, Path]],
              result: ProvisionResult) -> None:
    """Undo only what this call created. Best-effort; collects errors.

    Order: Letta agent (probe only) -> orphaned custom tool defs -> global
    blocks -> filesystem (files, then dirs deepest-first). rmdir refuses
    non-empty dirs, so pre-existing operator content is never destroyed.
    Tool defs are ownership-tracked at upsert (HR-007) and deleted only when
    not attached to any live agent — fail closed on an unreadable inventory."""
    # Letta agent. Probe: delete (assert_name_safe guards it). Being: delete
    # ONLY an agent this very call created and then failed to finish — never a
    # pre-existing being. AGENTS.md §2.10 forbids auto-deleting a non-probe
    # agent *without explicit human approval*; that approval is on record for
    # exactly this narrow case (a freshly-created orphan that has no finished
    # scaffold and no manifest once the rest of rollback runs).
    if agent_id:
        if kind == "probe":
            try:
                probe_lifecycle.assert_name_safe(name)   # may sys.exit
                client.agents.delete(agent_id=agent_id)
            except SystemExit:
                result.rollback_errors.append(
                    "agent delete refused by assert_name_safe")
            except Exception as exc:
                result.rollback_errors.append(f"agent delete: {type(exc).__name__}")
        elif kind == "being" and result.agent_created and BEING_NAME_RE.match(name or ""):
            # The distinction that makes this safe: result.agent_created is set
            # True only right after client.agents.create succeeds in THIS call,
            # and provision_being's validation already confirmed no agent of
            # this name pre-existed. So this is our own half-created orphan, not
            # an existing being. A failed delete here must not mask the original
            # error — record it and continue the rest of rollback.
            try:
                client.agents.delete(agent_id=agent_id)
            except Exception as exc:
                result.rollback_errors.append(
                    f"being agent delete: {type(exc).__name__}")
                logger.warning(
                    "provision_being rollback: failed to delete just-created "
                    "agent for %s (%s)", name, type(exc).__name__)
        else:
            result.warnings.append(
                "rollback left the created agent in place — it did not match "
                "the just-created being guard; review and remove manually")
            # HR-007: the agent stands, but the tool defs THIS call rendered
            # onto it must stay reclaimable below — detach them first so the
            # live-attachment guard reads them as ours to remove, not as a
            # live agent's tools. Best-effort; a failed detach just means the
            # guard retains that def for the same manual review.
            for tid in tool_ids:
                try:
                    client.agents.tools.detach(tid, agent_id=agent_id)
                except Exception:
                    pass

    # Custom tool definitions this call CREATED (_attach_custom_group tracks
    # only names absent from its pre-upsert registry snapshot). HR-007 defense
    # in depth, mirroring probe_lifecycle._deregister_tools: tools.delete is a
    # GLOBAL delete, so skip any id still attached to a live agent (our own
    # agent was already handled above), and if the attachment inventory cannot
    # be read, delete NOTHING (fail closed — a regenerable orphan row beats a
    # global delete running blind; sweep_orphan_tools removes strays).
    if tool_ids:
        try:
            attached = probe_lifecycle._attached_tool_ids(client)
        except Exception as exc:
            attached = None
            result.rollback_errors.append(
                "tool attachment inventory unreadable "
                f"({type(exc).__name__}); all tool defs retained")
        if attached is not None:
            retained = 0
            for tid in tool_ids:
                if tid in attached:
                    retained += 1
                    continue
                try:
                    client.tools.delete(tool_id=tid)
                except Exception as exc:
                    result.rollback_errors.append(
                        f"tool def delete: {type(exc).__name__}")
            if retained:
                result.warnings.append(
                    f"rollback retained {retained} tool def(s) still attached "
                    "to a live agent")

    # Global memory blocks this call created.
    for bid in block_ids:
        if agent_id:
            try:
                client.agents.blocks.detach(bid, agent_id=agent_id)
            except Exception:
                pass
        try:
            client.blocks.delete(bid)
        except Exception as exc:
            result.rollback_errors.append(f"block delete: {type(exc).__name__}")

    # Filesystem: unlink files, then rmdir dirs deepest-first (empties only).
    files = [p for k, p in created_paths if k == "file"]
    dirs = [p for k, p in created_paths if k == "dir"]
    for p in files:
        try:
            if p.is_file():
                p.unlink()
        except OSError as exc:
            result.rollback_errors.append(f"unlink {p.name}: {type(exc).__name__}")
    for p in sorted(dirs, key=lambda d: len(str(d)), reverse=True):
        try:
            if p.is_dir():
                p.rmdir()
        except OSError as exc:
            result.rollback_errors.append(f"rmdir {p.name}: {type(exc).__name__}")


# ── probe provisioning ──────────────────────────────────────────────────────

# Letta's default page can drop an exact hit when a name search returns more
# rows than that page. 1000 is the bound the house already uses
# (transporter_router._AGENT_NAME_LIST_LIMIT).
_AGENT_NAME_LIST_LIMIT = 1000


def _agents_named(client, name: str) -> list:
    """Agents Letta lists under EXACTLY this name.

    agents.list(name=) is not trusted to mean the whole name: a longer name
    can come back (the same filter as transporter_router._agents_named).
    Provisioning hearth-probe-donor-an must not refuse because
    hearth-probe-donor-an-two was listed. The list is asked for a generous
    page so an exact hit is not left off the end of the default page.
    """
    return [a for a in client.agents.list(name=name,
                                           limit=_AGENT_NAME_LIST_LIMIT)
            if getattr(a, "name", None) == name]


def _validate_probe_cfg(client, cfg: dict) -> str:
    """Step 1 — fail fast, nothing created yet. Returns the validated name."""
    name = (cfg.get("name") or "").strip()
    if not name:
        raise ProvisionError("validation: name is required")
    if not PROBE_NAME_RE.match(name):
        raise ProvisionError(
            "validation: name must match hearth-probe-[a-z0-9-]+")
    try:
        probe_lifecycle.assert_name_safe(name)   # canonical guard; may sys.exit
    except SystemExit:
        raise ProvisionError("validation: name rejected by assert_name_safe")

    category = cfg.get("category")
    if category not in probe_lifecycle.CATEGORY_TTL_HOURS:
        raise ProvisionError(
            "validation: category must be api-behavior | payload | smoke")
    if not (cfg.get("purpose") or "").strip():
        raise ProvisionError("validation: purpose must be non-empty")

    tools = cfg.get("tools") or []
    if not isinstance(tools, list):
        raise ProvisionError("validation: tools must be a list")
    bad = [t for t in tools if t not in PROBE_TOOLS]
    if bad:
        raise ProvisionError(
            f"validation: tools not allowed for a probe: {sorted(set(bad))} "
            f"(allowed: {sorted(PROBE_TOOLS)})")

    blocks = cfg.get("memory_blocks")
    if blocks is not None:
        if not isinstance(blocks, list):
            raise ProvisionError("validation: memory_blocks must be a list")
        for b in blocks:
            if not isinstance(b, dict) or not b.get("label") or "value" not in b:
                raise ProvisionError(
                    "validation: each memory_block needs label and value")

    # No duplicate manifest / scaffold on disk.
    if (PROBES_DIR / f"{name}.yaml").exists():
        raise ProvisionError(f"validation: probe manifest already exists: {name}")
    if (BEINGS_ROOT / f"{name}.yaml").exists() or (BEINGS_ROOT / name).exists():
        raise ProvisionError(f"validation: being scaffold already exists: {name}")
    # SEC-003: never scaffold THROUGH a symlinked home (a dangling symlink slips
    # past .exists() above; .is_symlink() catches it). A non-symlink child of
    # BEINGS_ROOT cannot resolve outside the root.
    if (BEINGS_ROOT / name).is_symlink():
        raise ProvisionError(
            f"validation: being home path is a symlink (SEC-003 refusal): {name}")

    # Not already a Letta agent. (Operational error if Letta is unreachable.)
    try:
        if _agents_named(client, name):
            raise ProvisionError(
                f"validation: a Letta agent named {name!r} already exists")
    except ProvisionError:
        raise
    except Exception as exc:
        raise ProvisionError(
            f"could not verify name uniqueness against Letta: {type(exc).__name__}")
    return name


def _clamp_local_window(client, agent_id: str, cfg: dict,
                        result: "ProvisionResult") -> None:
    """BUG-09: clamp a LOCAL being/probe's context_window DOWN to the §6 32K
    default (reduce-only). Letta defaults an ollama handle to min(arch max,
    128000) at create — above 32K and above served num_ctx, which inflates
    server.py's route_to_file threshold. A cfg 'context_window' override lowers
    it further; an already-small local (or an at/above override) is left alone —
    NEVER an enlarge. Best-effort: a failure warns and keeps the base default.
    Callers invoke this only when is_api_model(model) is False.

    2026-09-12: a llama.cpp handle (openai-proxy/<alias>) is the exception —
    its registered maximum is the served window (the Hearth's overlay entry),
    so it holds that minus reply headroom (model_swap.local_window_target)."""
    try:
        _llm = client.agents.retrieve(agent_id=agent_id).llm_config
        _cur = getattr(_llm, "context_window", None)
        _handle = cfg.get("model") or getattr(_llm, "handle", None)
        _lc = model_swap.is_llamacpp_handle(_handle)
        # The cfg override takes the manifest's shapes (2026-10-08, M2/M3):
        # a legacy int for every model, or a per-model map resolved here.
        _tgt = model_swap.local_window_target(
            client, _handle, _cur,
            model_swap.manifest_window_override(cfg, _handle))
        if _tgt is None:
            result.warnings.append(
                f"local-window: context_window {_cur} left as-is "
                + ("(a llama.cpp handle already at its served window minus headroom)"
                   if _lc else "(already at/under the 32K local default)"))
            return
        _merged = _llm.model_dump()
        _merged["context_window"] = _tgt
        client.agents.update(agent_id=agent_id, llm_config=_merged)
        _eff = getattr(client.agents.retrieve(agent_id=agent_id).llm_config,
                       "context_window", None)
        result.warnings.append(
            ("local-window: context_window set to the served window minus headroom "
             if _lc else "local-window: context_window clamped ")
            + f"(target {_tgt}, effective {_eff})")
    except Exception as exc:
        result.warnings.append(
            f"local-window: context_window clamp failed "
            f"({type(exc).__name__}); base default window kept")
    finally:
        # the card's sampling for a llama.cpp handle rides the same step (2026-09-12)
        _t = model_swap.apply_llamacpp_profile(client, agent_id)
        if _t is not None:
            result.warnings.append(f"llamacpp-profile: temperature set to {_t} (model card)")


def _lifecycle_locked(fn):
    """R2-001: hold the per-being lifecycle lock across the WHOLE provision
    (uniqueness check -> completion or rollback), so a concurrent move-in /
    provisioner / teardown cannot interleave and destroy this call's work. A bad
    name can't key the lock -> run UNLOCKED and let the wrapped validation return a
    graceful failed result (a bad name creates nothing anyway). A genuine lock
    refusal raises being_config.LockUnavailable — nothing has been created at
    acquire time (no partial apply), and the provision runs OFF the event loop
    (asyncio.to_thread / CLI), so the HTTP layer maps the raise to an honest 409
    and the wait never blocks the loop."""
    @functools.wraps(fn)
    def _wrapped(client, cfg):
        name = (cfg.get("name") or "").strip()
        try:
            lock = being_config.lifecycle_lock(name, BEINGS_ROOT)
        except ValueError:
            lock = contextlib.nullcontext()
        with lock:
            return fn(client, cfg)
    return _wrapped


@_lifecycle_locked
def provision_probe(client, cfg: dict) -> ProvisionResult:
    """Provision a probe. See module docstring for guarantees."""
    name = (cfg.get("name") or "").strip()
    result = ProvisionResult(status="ok", name=name, kind="probe")

    # Step 1 — validate (no rollback needed; nothing created).
    try:
        name = _validate_probe_cfg(client, cfg)
        result.name = name
    except ProvisionError as exc:
        result.status = "failed"
        result.error = str(exc)
        return result

    category = cfg["category"]
    ttl_hours = cfg.get("ttl_hours")
    if ttl_hours is None:
        ttl_hours = probe_lifecycle.CATEGORY_TTL_HOURS[category]
    max_turns = cfg.get("max_turns")
    if max_turns is None:
        max_turns = probe_lifecycle.CATEGORY_MAX_TURNS[category]
    tools = cfg.get("tools") or []
    blocks = cfg.get("memory_blocks") or STANDARD_PROBE_BLOCKS
    ident = _journal.sanitize_being_identifier(name)
    model = _chosen_model(cfg)

    agent_id: str | None = None
    block_ids: list[str] = []
    tool_ids: list[str] = []
    created_paths: list[tuple[str, Path]] = []
    # OCT-04: the step in flight, named in ProvisionResult.error on a failure.
    step = "agent create"

    try:
        # Step 2 — create the Letta agent (model + embedding defaults).
        # timezone matches the being path (config.HEARTH_TIMEZONE) so probes
        # exercise the same native-time behavior beings get.
        try:
            import config as _cfg
            _tz = getattr(_cfg, "HEARTH_TIMEZONE", "UTC") or "UTC"
        except Exception:
            _tz = "UTC"
        # MOVE-IN-PATH-01: a probe defaults to PROBE_SYSTEM, but the transporter
        # provisions its DONOR through this path and the donor's agent-level
        # system prompt carries verbatim into the warm-start .af and onto the
        # arriving being. An explicit cfg["system"] lets that one caller give the
        # donor the being's own system line; every other caller is unchanged.
        agent = one_shot_client(client).agents.create(
            name=name, model=model, embedding_config=EMBEDDING_CONFIG,
            system=cfg.get("system") or PROBE_SYSTEM,
            timezone=_tz,
        )
        agent_id = getattr(agent, "id", None)
        if not agent_id:
            raise ProvisionError("agent create returned no id")
        result.agent_created = True

        # BUG-09: a LOCAL probe lands at Letta's arch-max create default
        # (min(arch max, 128000)) — above the §6 32K local default and served
        # num_ctx, inflating server.py's route_to_file threshold. Clamp it DOWN
        # (reduce-only; API-model probes fall through untouched).
        if not model_swap.is_api_model(model):
            _clamp_local_window(client, agent_id, cfg, result)

        step = "memory blocks"
        # Step 3 — create + attach memory blocks.
        for b in blocks:
            blk = one_shot_client(client).blocks.create(
                label=b["label"], value=b.get("value", ""),
                description=b.get("description", ""), limit=b.get("limit", 2000),
            )
            bid = getattr(blk, "id", None)
            if not bid:
                raise ProvisionError(f"block create returned no id for {b['label']}")
            block_ids.append(bid)
            client.agents.blocks.attach(bid, agent_id=agent_id)
            result.blocks_created.append(b["label"])

        step = "tool attach"
        # Step 4 — attach tools (built-ins resolved from registry; custom
        # groups rendered + upserted). Directories are created after scaffold.
        registry: dict[str, str] | None = None
        for t in tools:
            if t in BUILTIN_TOOLS:
                if registry is None:
                    registry = _registry_ids(client)
                tid = registry.get(t)
                if not tid:
                    result.warnings.append(
                        f"tool {t!r} not in global registry — skipped")
                    continue
                client.agents.tools.attach(tid, agent_id=agent_id)
                result.tools_attached.append(t)
                _attach_web_reader(client, agent_id, t, result)
            else:  # custom group
                _attach_custom_group(client, agent_id, t, name, ident,
                                     result, tool_ids)

        step = "recompile"
        # Step 4b — put the Step-3 blocks into the system message. Letta
        # 0.16.8 compiles that message once, at create, from the blocks the
        # agent is created with: attaching a block afterwards does not rebuild
        # it, and neither does a normal turn (only a memory edit, a block
        # PATCH, compaction or a recompile does), so without this the agent's
        # first turns carry no <memory_blocks> at all. One recompile after the
        # last attach; a failure rolls back like any other step.
        client.agents.recompile(agent_id=agent_id)

        step = "probe folder"
        # Step 5 — probe artifact directory (the only /probes dir a probe gets).
        PROBES_DIR.mkdir(parents=True, exist_ok=True)   # the root, not <name>/
        artifact = PROBES_DIR / name
        _make_dirs([artifact], created_paths, result)

        step = "scaffold"
        # Step 6 — being scaffold (Memory/ + <name>.yaml status:probe) via
        # probe_lifecycle, then the probe manifest. Wrap the die()-prone helper.
        try:
            scaffold_yaml, scaffold_memory = probe_lifecycle._create_probe_scaffold(
                name, agent_id)
        except SystemExit as exc:
            raise ProvisionError(f"scaffold failed: {exc}")
        being_dir = BEINGS_ROOT / name
        created_paths.append(("file", scaffold_yaml))
        created_paths.append(("dir", scaffold_memory))
        created_paths.append(("dir", being_dir))
        result.scaffold_created += [str(scaffold_memory), str(scaffold_yaml)]

        # Now that being_dir exists, create any extra subdirs the chosen
        # custom tools write into (Memory/ already made; Chamber/ etc. added).
        extra_dirs: list[Path] = []
        for t in tools:
            if t in CUSTOM_GROUPS:
                for sub in CUSTOM_GROUPS[t][2]:
                    d = being_dir / sub
                    if not d.exists() and d not in extra_dirs:
                        extra_dirs.append(d)
        _make_dirs(extra_dirs, created_paths, result)

        step = "manifest write"
        # Probe manifest (identical shape to probe_lifecycle cmd_register).
        now = datetime.now(timezone.utc)
        manifest = {
            "name": name,
            "category": category,
            "purpose": cfg["purpose"],
            "agent_id": agent_id,           # written to disk, never returned
            "created_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "expires_at": (now + timedelta(hours=ttl_hours)).strftime(
                "%Y-%m-%dT%H:%M:%SZ"),
            "status": "live",
            "turn_count": 0,
            "max_turns": max_turns,
        }
        manifest_path = PROBES_DIR / f"{name}.yaml"
        probe_lifecycle.write_manifest(manifest_path, manifest)
        created_paths.append(("file", manifest_path))
        result.manifest_path = str(manifest_path)
        # Audit-trail parity with the CLI: probe_lifecycle.log_action records
        # CLI register/delete; provisioner-created probes get the same entry.
        probe_lifecycle.log_action("register", name, "ok")

        _finalize_scaffold_report(result)
        result.status = "ok"
        logger.info("provision_probe %s: ok (%d tools, %d blocks)",
                    name, len(result.tools_attached), len(result.blocks_created))
        return result

    except BaseException as exc:   # ProvisionError, SystemExit, or any runtime
        result.error = _failure_text(exc, stage="provision_probe", name=name,
                                     step=step, model=model)
        _rollback(client, name=name, kind="probe", agent_id=agent_id,
                  block_ids=block_ids, tool_ids=tool_ids,
                  created_paths=created_paths, result=result)
        result.rollback_performed = True
        result.status = "partial"
        _finalize_scaffold_report(result)   # rollback may have removed paths
        logger.warning("provision_probe %s: rolled back (%s)", name, result.error)
        return result


# ── being-shell provisioning (wired via POST /api/manage/beings) ────────────

def _resolve_being_blocks(cfg: dict) -> list[dict]:
    """Pick the memory blocks for a prepared home.

    Returns cfg["memory_blocks"] when explicitly provided and truthy, otherwise
    the neutral STANDARD_BEING_BLOCKS. NEVER falls back to STANDARD_PROBE_BLOCKS:
    a prepared home is not a probe and must not inherit a probe identity.

    Defensive guard: if any resolved block carries probe-identity text (the
    case-insensitive substring "hearth test probe" or "probe identity" in a
    block value or description), raise rather than provision a contaminated
    home — this catches an accidentally probe-shaped cfg before any agent or
    block is created."""
    blocks = cfg.get("memory_blocks") or STANDARD_BEING_BLOCKS
    for b in blocks:
        # BUG-42: validate entry SHAPE up front (as _validate_probe_cfg does), so
        # a label-less block is a clean step-1 ProvisionError, not a post-create
        # KeyError that stands a real agent then rolls it back as a 500.
        if not isinstance(b, dict) or not b.get("label") or "value" not in b:
            raise ProvisionError(
                "validation: each memory_block needs a label and a value")
        haystack = f"{b.get('value', '')} {b.get('description', '')}".lower()
        if "hearth test probe" in haystack or "probe identity" in haystack:
            raise ProvisionError(
                "validation: prepared-home memory blocks carry probe identity")
    return blocks


@_lifecycle_locked
def provision_being(client, cfg: dict) -> ProvisionResult:
    """Provision a being shell: full vault scaffold + v1 manifest + default
    tool bundle. No probe_lifecycle, no migration, no .af import, no resident
    copying. Reached via POST /api/manage/beings. On mid-flight failure,
    rollback may delete an agent THIS call just created (a fresh self-made
    orphan) but never a pre-existing being; auto-deleting a non-probe agent is
    forbidden by AGENTS.md §2.10 except for that narrow self-created-orphan
    case."""
    name = (cfg.get("name") or "").strip()
    result = ProvisionResult(status="ok", name=name, kind="being")

    # Step 1 — validate.
    try:
        if not name:
            raise ProvisionError("validation: name is required")
        if name.startswith("hearth-probe-"):
            raise ProvisionError("validation: a being name must not start with "
                                 "hearth-probe-")
        if "probe" in name:
            raise ProvisionError("validation: a being name must not contain 'probe'")
        if not BEING_NAME_RE.match(name):
            raise ProvisionError("validation: name must match [a-z0-9][a-z0-9-]*")
        if (BEINGS_ROOT / f"{name}.yaml").exists() or (BEINGS_ROOT / name).exists():
            raise ProvisionError(f"validation: being already exists: {name}")
        # SEC-003: refuse a symlinked home (dangling symlinks slip past .exists();
        # .is_symlink() catches them) — never scaffold through a symlink.
        if (BEINGS_ROOT / name).is_symlink():
            raise ProvisionError(
                f"validation: being home path is a symlink (SEC-003 refusal): {name}")
        # Resolve memory blocks here, as input validation: the probe-identity
        # guard then runs before any Letta call and before agent creation, so a
        # fired guard returns a graceful failed result like the checks above
        # rather than propagating an uncaught ProvisionError.
        blocks = _resolve_being_blocks(cfg)
        try:
            if _agents_named(client, name):
                raise ProvisionError(
                    f"validation: a Letta agent named {name!r} already exists")
        except ProvisionError:
            raise
        except Exception as exc:
            raise ProvisionError(
                f"could not verify name uniqueness against Letta: {type(exc).__name__}")
    except ProvisionError as exc:
        result.status = "failed"
        result.error = str(exc)
        return result

    ident = _journal.sanitize_being_identifier(name)
    model = _chosen_model(cfg)
    # OPT-IN (Step 2): seed two API conversation profiles. DEFAULT path is
    # untouched — seed_api_profiles falsy => local-first single-thread dormant.
    # When opted in, the agent BASE model becomes the primary profile's model so
    # the base config is consistent with the generous window set below. Every
    # turn still pins its own per-conversation model, so the base is only a
    # fallback. Set at create time (no two-step swap → no MRT-zeroing pitfall).
    seed_api_profiles = bool(cfg.get("seed_api_profiles"))
    if seed_api_profiles:
        model = API_PROFILE_SEED[0]["model"]
        # Best-effort handle validation: warn (never fail) if a seeded profile's
        # model handle isn't in model_options.json. Mirrors the window-set's
        # best-effort posture; an unreadable file is itself a single warning.
        try:
            import json as _json
            _opts = _json.loads((REPO_ROOT / "model_options.json").read_text("utf-8"))
            _known = {m.get("value") for grp in _opts.values()
                      if isinstance(grp, list) for m in grp if isinstance(m, dict)}
            for _p in API_PROFILE_SEED:
                if _p["model"] not in _known:
                    result.warnings.append(
                        f"api-profiles: model handle {_p['model']!r} for profile "
                        f"{_p['label']!r} not found in model_options.json")
        except Exception as _exc:
            result.warnings.append(
                f"api-profiles: model_options.json unreadable for handle "
                f"validation ({type(_exc).__name__})")
    bundle = cfg.get("tools") or list(BEING_BUNDLE)

    agent_id: str | None = None
    block_ids: list[str] = []
    tool_ids: list[str] = []
    created_paths: list[tuple[str, Path]] = []
    # OCT-04: the step in flight, named in ProvisionResult.error on a failure.
    step = "agent create"

    try:
        # Step 2 — agent. timezone (config.HEARTH_TIMEZONE) lets Letta render
        # its native current-time line in the Steward's local zone (lazy import
        # + fallback so provisioning never fails if config is unavailable).
        try:
            import config as _cfg
            _tz = getattr(_cfg, "HEARTH_TIMEZONE", "UTC") or "UTC"
        except Exception:
            _tz = "UTC"
        agent = one_shot_client(client).agents.create(
            name=name, model=model, embedding_config=EMBEDDING_CONFIG,
            system=cfg.get("system") or f"You are {name}, a being in the Hearth.",
            timezone=_tz,
        )
        agent_id = getattr(agent, "id", None)
        if not agent_id:
            raise ProvisionError("agent create returned no id")
        result.agent_created = True

        # A being is born with llm_config.parallel_tool_calls True. Letta
        # creates it False, and its loop then keeps only the first of several
        # tool calls asked for in one step — Gemini 3.1 Pro's next step came
        # back with no words (HEARTH_STATE §21, 2026-10-25). Before the window
        # step below, whose full-dict write carries it. Best-effort like that
        # step: a failure warns and never fails provisioning.
        try:
            if not model_swap.ensure_parallel_tool_calls(client, agent_id):
                result.warnings.append(
                    "parallel-tool-calls: set True but read back otherwise")
        except Exception as exc:
            result.warnings.append(
                f"parallel-tool-calls: set failed ({type(exc).__name__})")

        # API beings get a generous (never-max) agent-level context_window via
        # the proven full-dict llm_config round-trip (preserves model handle,
        # max_reasoning_tokens, embedding — the manage_router CONTEXT pattern),
        # then read back the effective value. Best-effort: a window-set failure
        # appends a warning and keeps the base-model default window — it must
        # never fail provisioning (the agent already stands). Local models fall
        # through untouched (is_api_model False).
        def _set_api_window() -> None:
            try:
                _llm = client.agents.retrieve(agent_id=agent_id).llm_config
                _merged = _llm.model_dump()
                # Correct max_tokens BEFORE the window is derived from it: Letta
                # recomputes max_tokens live from a hardcoded regex that predates
                # gpt-5.5/5.6, so the container's corrected spec mount cannot
                # reach it and a being is born capped at 16384 instead of 128000
                # (that cap IS sent to OpenAI as max_completion_tokens). None for
                # every handle the overlay doesn't name — see
                # model_swap.corrected_max_output.
                _mo = model_swap.corrected_max_output(model)
                if _mo:
                    _merged["max_tokens"] = _mo
                _win = model_swap.clamp_window(
                    client, model,
                    override=model_swap.manifest_window_override(cfg, model),
                    current_max_tokens=_merged.get("max_tokens"))
                if not _win and not _mo:
                    result.warnings.append(
                        "api-window: model max unknown; base default window kept")
                    return
                if _win:
                    _merged["context_window"] = _win
                client.agents.update(agent_id=agent_id, llm_config=_merged)
                _after = client.agents.retrieve(agent_id=agent_id).llm_config
                _eff = getattr(_after, "context_window", None)
                _eff_max = getattr(_after, "max_tokens", None)
                result.warnings.append(
                    f"api-window: context_window set "
                    f"(target {_win}, effective {_eff})"
                    + (f"; max_tokens corrected (target {_mo}, effective {_eff_max})"
                       if _mo else ""))
            except Exception as exc:
                result.warnings.append(
                    f"api-window: context_window set failed "
                    f"({type(exc).__name__}); base default window kept")

        if seed_api_profiles:
            _set_api_window()
        elif model_swap.is_api_model(model):
            _set_api_window()
        else:
            # BUG-09: a LOCAL being lands at Letta's arch-max create default —
            # clamp DOWN to the §6 32K local default (reduce-only).
            _clamp_local_window(client, agent_id, cfg, result)

        step = "memory blocks"
        # Step 3 — blocks.
        for b in blocks:
            blk = one_shot_client(client).blocks.create(
                label=b["label"], value=b.get("value", ""),
                description=b.get("description", ""), limit=b.get("limit", 2000),
            )
            bid = getattr(blk, "id", None)
            if not bid:
                raise ProvisionError(f"block create returned no id for {b['label']}")
            block_ids.append(bid)
            client.agents.blocks.attach(bid, agent_id=agent_id)
            result.blocks_created.append(b["label"])

        step = "home folders"
        # Step 4 — full vault scaffold (Memory/Chamber/Lattice/Images/Hands +
        # Images/.queue/ + Hands/.queue/), all 0o775, parents never created
        # speculatively.
        being_dir = BEINGS_ROOT / name
        _make_dirs([being_dir], created_paths, result)
        _make_dirs([being_dir / f for f in BEING_FOLDERS], created_paths, result)
        _make_dirs([being_dir / "Images" / ".queue"], created_paths, result)
        _make_dirs([being_dir / "Hands" / ".queue"], created_paths, result)

        step = "tool attach"
        # Step 5 — custom tools (default bundle: journal/chamber/lattice/
        # stop_session/request_hands, plus Letta's archival pair as the
        # "archival" built-in bundle). Built-ins allowed too if present in
        # cfg["tools"].
        registry: dict[str, str] | None = None
        for t in bundle:
            if t in CUSTOM_GROUPS:
                _attach_custom_group(client, agent_id, t, name, ident,
                                     result, tool_ids)
            elif t in BUILTIN_BUNDLES:
                if registry is None:
                    registry = _registry_ids(client)
                _attach_builtin_bundle(client, agent_id, t, registry, result)
            elif t in BUILTIN_TOOLS:
                if registry is None:
                    registry = _registry_ids(client)
                tid = registry.get(t)
                if not tid:
                    result.warnings.append(
                        f"tool {t!r} not in global registry — skipped")
                    continue
                client.agents.tools.attach(tid, agent_id=agent_id)
                result.tools_attached.append(t)
                _attach_web_reader(client, agent_id, t, result)
            else:
                result.warnings.append(f"unknown tool {t!r} — skipped")

        # OPT-IN: life-log tool. Tools are agent-level (Q6), so attaching to the
        # AGENT lets ANY conversation profile call it. v1 attaches it only on the
        # profile-enabled being — NOT the universal BEING_BUNDLE. Same
        # render+upsert+attach path as the default bundle; a failure rolls back
        # like any other tool attach (consistent with Step 5).
        if seed_api_profiles:
            _attach_custom_group(client, agent_id, "life_log", name, ident,
                                 result, tool_ids)

        step = "recompile"
        # Step 5b — the Step-3 blocks into the system message (Letta 0.16.8
        # rebuilds it neither on attach nor on a normal turn — see
        # provision_probe Step 4b). Without this a home's first turns carry no
        # <memory_blocks>. A failure rolls back like any other step.
        client.agents.recompile(agent_id=agent_id)

        step = "manifest write"
        # Step 6 — v1 manifest. capabilities reflect the bundle.
        caps = {
            "web_search": "web_search" in bundle,
            "lattice": "lattice" in bundle,
        }
        # Sleeptime is OFF by default and opt-in per being (WS5). Read profile +
        # optional focus/frequency from the input cfg and persist the canonical
        # MAPPING shape (matches manage_router._persist_sleeptime_profile) so a
        # freshly-provisioned being never drifts in shape from a WBC-edited one.
        import sleeptime_manager as _sleeptime  # local import
        _st_cfg = cfg.get("sleeptime")
        if isinstance(_st_cfg, dict):
            sleeptime_profile = (_st_cfg.get("profile") or "off")
            _st_focus = _st_cfg.get("focus")
            _st_freq = _st_cfg.get("frequency")
        elif isinstance(_st_cfg, str) and _st_cfg.strip():
            sleeptime_profile, _st_focus, _st_freq = _st_cfg.strip(), None, None
        else:
            sleeptime_profile, _st_focus, _st_freq = "off", None, None
        # Canonical mapping: profile always; focus (sanitized) / frequency only
        # when set and valid. A bad author frequency warns + falls back to the
        # profile default rather than failing provisioning.
        _st_manifest = {"profile": sleeptime_profile}
        if isinstance(_st_focus, str) and _st_focus.strip():
            _st_manifest["focus"] = _sleeptime.sanitize_focus(_st_focus)
        if _sleeptime.valid_frequency(_st_freq):
            _st_manifest["frequency"] = int(_st_freq)
        elif _st_freq is not None:
            result.warnings.append(
                "sleeptime frequency out of range; using profile default")
        manifest_path = BEINGS_ROOT / f"{name}.yaml"
        _manifest = {"schema_version": 1, "purpose_profile": "prepared_home",
                      "agent_id": agent_id, "status": "active",
                      "capabilities": caps, "sleeptime": _st_manifest,
                      "primary_conversation": {
                          "mode": "profile", "profile_key": "primary"
                      } if seed_api_profiles else {"mode": "implicit"}}
        # OPT-IN: persist the seeded conversation profiles (N-capable list).
        # conversation_id is null at seed time; being_config.conversation_profiles()
        # reads this list label-facing and never emits conversation_id.
        if seed_api_profiles:
            _manifest["conversation_profiles"] = API_PROFILE_SEED
        # GPT-NEW-005: locked full-document create (temp + os.replace under the
        # per-manifest lock) — an interrupted create can never leave partial YAML,
        # and the write is serialized against every other manifest writer.
        being_config.write_manifest_locked(manifest_path, _manifest)
        created_paths.append(("file", manifest_path))
        result.manifest_path = str(manifest_path)

        # Enable + fence sleeptime ONLY if the manifest opts in (non-"off").
        # Best-effort: a sleeptime-enable failure must never fail provisioning
        # (the agent + scaffold + manifest already stand). DEFAULT stays OFF.
        if isinstance(sleeptime_profile, str) and sleeptime_profile not in ("", "off"):
            try:
                # Stream J (R04): the unfinished-setup record is written
                # before the worker is created; a lost answer keeps the new
                # being paused until Repair settles it from Letta's state.
                _st = _sleeptime.enable_sleeptime(
                    client, agent_id, sleeptime_profile,
                    focus=_st_manifest.get("focus"),
                    frequency=_st_manifest.get("frequency"),
                    hold=_sleeptime.SetupHold(name))
                result.warnings.append(
                    f"sleeptime enabled: {sleeptime_profile}"
                    + ("" if (_st or {}).get("view_refreshed", True) else
                       " — memory_inbox is not yet in the being's view; re-save "
                       "any block before the first turn"))
            except _sleeptime.SleeptimeSetupPending:
                result.warnings.append(
                    "sleeptime setup could not be confirmed; this being is "
                    "paused until Repair on its Sleeptime card settles it")
            except Exception as exc:
                # A late failure (fence/cadence convergence) can leave the
                # apparatus partly on, so never claim "left off" here.
                result.warnings.append(
                    f"sleeptime enable failed ({type(exc).__name__}); check the "
                    "Sleeptime tab before the first turn")

        _finalize_scaffold_report(result)
        result.status = "ok"
        logger.info("provision_being %s: ok", name)
        return result

    except BaseException as exc:
        result.error = _failure_text(exc, stage="provision_being", name=name,
                                     step=step, model=model)
        _rollback(client, name=name, kind="being", agent_id=agent_id,
                  block_ids=block_ids, tool_ids=tool_ids,
                  created_paths=created_paths, result=result)
        result.rollback_performed = True
        result.status = "partial"
        _finalize_scaffold_report(result)   # rollback may have removed paths
        logger.warning("provision_being %s: rolled back (%s)", name, result.error)
        return result
