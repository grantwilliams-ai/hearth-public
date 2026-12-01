#!/usr/bin/env python3
"""P3.4 — Shared resident config loader.

Reads /mnt/vault/beings/<being>.yaml (v1 schema) and exposes typed,
fail-closed accessors. Every error path raises rather than returning a
partial or empty result, so callers can trust a returned dict.

The config carries secret fields (agent_id, telegram_chat_id, and each
conversation profile's conversation_id). redact() is provided so callers can
log config state without echoing them. conversation_profiles() returns a
label-facing shape that STRUCTURALLY omits conversation_id; the only path to
the raw id is conversation_id_for(), which is server-internal and never logged.
The module's two writers are both atomic (temp + os.replace, identical dump
kwargs): set_conversation_id() persists a conversation_id by label (never logs
it), and upsert_profile() appends a NEW profile entry (label + model + role +
editable_blocks) — it never creates a Letta conversation (conversation_id is
left None; the thread is created lazily on first /api/profiles/enter).
"""

from __future__ import annotations

import os
import re
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

import yaml

import file_lock  # scripts/ — the shared flock RMW lock (GPT-NEW-005 / BUG-14)
# OCT-04: the one exception type an error surface may show word for word — the
# validation sentences below are raised as it, with content-free text.
from error_surface import SafeValidationError  # scripts/

BEINGS_ROOT = Path("/mnt/vault/beings")

_BEING_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
# Reserved beings-root entries (mirrors being_lifecycle.RESERVED_BEING_NAMES) —
# a name that resolves to a shared/infra dir (or a dot/underscore-prefixed one,
# e.g. '.', '_shared', '_Archive') must never pass the name chokepoint, else a
# future resolve_within caller inherits a cross-being escape (BUG-43).
_RESERVED_BEING_NAMES = frozenset({"shared", "_shared", "_archive", "_lattice",
                                   "archive", "lattice"})


def _safe_being_name(being: str) -> str:
    """Reject anything that isn't a bare being name, so a request-supplied name
    can never escape BEINGS_ROOT via path separators or '..'. Returns the
    cleaned name; raises ValueError on empty, on a name containing '..', or on
    any character outside [A-Za-z0-9._-]. Shared chokepoint: load() calls this,
    so it covers every reader/writer (conversation_profiles, conversation_id_for,
    set_conversation_id) and the /api/profiles endpoint in one place."""
    name = (being or "").strip()
    if (not name or ".." in name or not _BEING_NAME_RE.match(name)
            or name in (".", "..")
            or name.startswith(("_", "."))
            or name.lower() in _RESERVED_BEING_NAMES):
        raise SafeValidationError("invalid being name")
    return name


def being_home(being: str) -> Path:
    """Return the being's home dir, REJECTING a home that escapes BEINGS_ROOT.

    SEC-003 resolved-root containment (the registrars' resolve()+relative_to
    doctrine, server-side): name-validate, then resolve the real path and assert
    it stays under a resolved BEINGS_ROOT. This catches a home dir that is a
    symlink (or sits under a symlinked parent) pointing outside the vault — which
    _safe_being_name (name-only) cannot. A legitimate being whose home is a real
    dir under BEINGS_ROOT behaves exactly as before. Raises ValueError on a bad
    name or an escaping home.

    NOTE: this does NOT require the home to exist yet (resolve() is non-strict);
    it asserts that WHERE the home points stays under the root, so callers may
    assert BEFORE mkdir and never create through a symlink."""
    name = _safe_being_name(being)
    root = BEINGS_ROOT.resolve()
    home = root / name
    try:
        home.resolve().relative_to(root)
    except ValueError:
        raise ValueError("being home escapes BEINGS_ROOT")
    return home


def resolve_within(being: str, *parts: str) -> Path:
    """Resolve BEINGS_ROOT/<being>/<*parts> and assert it stays inside the being's
    home (SEC-003). Returns the RESOLVED target.

    Rejects '..' / absolute parts and a room (or any segment) that is a symlink
    resolving outside the home — same doctrine as being_home() and the
    being-callable file tools (HEARTH_STATE §10). Assert BEFORE any mkdir/write so
    a write never lands through a symlink. Raises ValueError on escape."""
    home = being_home(being)
    home_real = home.resolve()
    target = home.joinpath(*parts)
    try:
        resolved = target.resolve()
        resolved.relative_to(home_real)
    except ValueError:
        raise ValueError("path escapes being home")
    return resolved


def load(being: str) -> dict:
    """Load and validate <being>.yaml. Fails closed on every error path.

    Raises FileNotFoundError if the file is absent; ValueError if the YAML
    is malformed, does not parse to a mapping, or is missing schema_version
    (or schema_version != 1).
    """
    being = _safe_being_name(being)          # path-traversal guard (all callers)
    return _load_from(BEINGS_ROOT / f"{being}.yaml")


def _load_from(path: Path) -> dict:
    """Load + validate a being manifest at an explicit path (root-aware core of
    load(); used by mutate_manifest for a fresh read INSIDE the lock)."""
    if not path.is_file():
        raise FileNotFoundError(f"being config not found: {path}")
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except yaml.YAMLError as e:
        # OCT-04: the parser's text can quote the document (an undefined alias,
        # an unknown tag), so it stays out of this message; the cause is chained.
        raise ValueError(f"malformed YAML in {path}") from e
    if not isinstance(data, dict):
        raise ValueError(f"{path} did not parse to a mapping")
    if data.get("schema_version") != 1:
        # OCT-04: never interpolate the rejected value — it is file content.
        raise ValueError(
            f"{path}: unsupported or missing schema_version (expected 1)")
    return data


def _target_mode(path: Path) -> int:
    """The file mode a plain write would produce: PRESERVE an existing file's
    mode (never silently tighten — a reader may depend on it), else honor the
    current umask over 0o666. GPT-NEW-005: mkstemp defaults to 0600, so we chmod
    the temp to this before the rename."""
    try:
        if path.exists():
            return path.stat().st_mode & 0o777
    except OSError:
        pass
    u = os.umask(0)
    os.umask(u)
    return 0o666 & ~u


def _atomic_write(path: Path, content: str) -> None:
    """Atomically write `content` to `path` via a UNIQUE sibling temp
    (GPT-NEW-005): `tempfile.mkstemp` yields a per-call name, so two concurrent
    writers can NEVER share one '<name>.tmp' and stomp each other's temp — a
    defense-in-depth complement to the per-manifest lock. The temp is a DOTFILE
    ending in '.tmp' ('.<name>.<rand>.tmp'), so it stays scan-safe: glob('*.yaml')
    matches neither a dotfile nor a '.tmp' suffix, so the manifest listing / sweep
    never picks up a half-written temp. The temp is chmod'd to _target_mode(path)
    so the manifest's permissions are never silently tightened by mkstemp's 0600.
    os.replace is atomic on a single filesystem; on error the temp is removed and
    the target left untouched. NO fsync — rename-atomicity is the guarantee."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent),
                               prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        try:
            os.chmod(tmp, _target_mode(path))
        except OSError:
            pass
        os.replace(tmp, str(path))
        tmp = None                    # consumed by replace
    finally:
        if tmp is not None and os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def atomic_write_yaml(path: Path, data) -> None:
    """Atomically write `data` as a YAML manifest to `path` via a unique sibling
    temp (see _atomic_write). Same dump kwargs as every manifest writer
    (sort_keys=False, default_flow_style=False). The shared low-level manifest
    writer — every manifest write in the repo goes through here (or the lock
    helpers below), so no bare full-replace remains."""
    _atomic_write(Path(path),
                  yaml.safe_dump(data, sort_keys=False, default_flow_style=False))


def atomic_write_text(path: Path, text: str) -> None:
    """Atomically write `text` to `path` (UTF-8) via a unique sibling temp (the
    text-mode analogue of atomic_write_yaml; see _atomic_write)."""
    _atomic_write(Path(path), text)


# ── Per-manifest lock (GPT-NEW-005) ──────────────────────────────────────────
# One cross-process advisory lock per <name>.yaml, on the SAME file_lock flock
# pair session_control uses, keyed on the sibling '.<name>.yaml.lock' dotfile.
# EVERY being-manifest writer holds it across the whole read → mutate → write →
# replace, so a full-document RMW can never drop a field a concurrent writer set.

def _manifest_path(name_or_path, root: Path) -> Path:
    """A being/probe NAME (resolved under `root`) or an explicit manifest Path."""
    if isinstance(name_or_path, (str, bytes)):
        return root / f"{_safe_being_name(name_or_path)}.yaml"
    return Path(name_or_path)


def manifest_lock(name_or_path, *, root: Path | None = None):
    """Context manager holding the per-manifest advisory lock for the whole body
    (GPT-NEW-005). Accepts a being/probe NAME (resolved under `root`, default
    BEINGS_ROOT) or a manifest Path — so CREATE (full-write) and DELETE (unlink)
    callers, and probe-manifest writers under PROBES, use the SAME lock. Keyed on
    the '.<name>.yaml.lock' sibling dotfile. NEVER nest (flock self-blocks on a
    re-entrant acquire) — hold it at exactly one level."""
    r = root if root is not None else BEINGS_ROOT
    return file_lock.locked_file(_manifest_path(name_or_path, r), strict=True)  # R2-004


def mutate_manifest(name: str, mutate_fn, *, root: Path | None = None) -> dict:
    """Locked fresh-read → mutate_fn(data) → atomic write of <name>.yaml, with a
    read-back check (GPT-NEW-005). Holds the per-manifest lock across the WHOLE
    read-modify-write, so concurrent writers serialize and none drops another's
    field, and the read is fresh INSIDE the lock — a stale view a caller loaded
    earlier can never cause a lost update. `mutate_fn(data)` mutates the loaded
    dict IN PLACE and MUST be a pure transform: no nested manifest write, no I/O
    (flock self-blocks on re-entry). It may raise (e.g. ValueError) — the lock
    still releases and the manifest is left untouched. Returns the written dict."""
    r = root if root is not None else BEINGS_ROOT
    path = r / f"{_safe_being_name(name)}.yaml"
    # R2-004: fail CLOSED — a manifest RMW that cannot take the lock RAISES
    # (LockUnavailable) rather than run unlocked and risk dropping a field.
    with file_lock.locked_file(path, strict=True):
        data = _load_from(path)                 # fresh read under the lock
        mutate_fn(data)
        atomic_write_yaml(path, data)
        readback = _load_from(path)             # read-back-after-mutation
        if readback != data:
            raise RuntimeError(
                f"manifest read-back mismatch after write for {name!r}")
    return data


def write_manifest_locked(name: str, data: dict, *,
                          root: Path | None = None) -> None:
    """Full-document manifest write (CREATE) under the per-manifest lock
    (GPT-NEW-005) — for provisioning / move-in / probe creation, where the whole
    document is authoritative. Not schema-validated (the being may not exist yet)."""
    r = root if root is not None else BEINGS_ROOT
    path = _manifest_path(name, r)
    with file_lock.locked_file(path, strict=True):   # R2-004: fail closed
        atomic_write_yaml(path, data)


def delete_manifest_locked(name: str, *, root: Path | None = None) -> None:
    """Unlink <name>.yaml under the per-manifest lock (GPT-NEW-005), so a teardown
    delete can never race a concurrent writer into a half-state. Idempotent."""
    r = root if root is not None else BEINGS_ROOT
    path = _manifest_path(name, r)
    with file_lock.locked_file(path, strict=True):   # R2-004: fail closed
        try:
            path.unlink()
        except FileNotFoundError:
            pass


# ── R2-001: the per-being LIFECYCLE lock ─────────────────────────────────────
# One cross-process lock that EVERY creator and destroyer of a being's home +
# manifest holds from its uniqueness check through completion or rollback, so a
# move-in and a provisioner (or a teardown) can never interleave and destroy each
# other's work. Keyed on the HOME dir -> the sibling dotfile <root>/.<name>.lock,
# DISTINCT from the manifest lock (<root>/.<name>.yaml.lock): a manifest write
# nested inside a lifecycle-lock span is a DIFFERENT path, and file_lock's
# re-entry guard is per-path, so that nesting is legal (no false re-entry).
#
# TIMEOUT — unlike every other file_lock use (microsecond RMWs), this span wraps
# Letta network calls (agent create, .af import) + a snapshot, so it can
# legitimately last many seconds. The 10s RMW default would make a concurrent
# creator refuse SPURIOUSLY during a normal slow move-in; 120s comfortably clears
# a realistic creation (~2-4x the worst case) while a crashed holder is still
# kernel-released (advisory flock) so the lock can NEVER wedge permanently. A
# genuine timeout is an honest, retryable busy refusal (LockUnavailable), never a
# silent race. Only ever held OFF the event loop (creators run in a threadpool /
# subprocess / CLI — never an async handler polling with time.sleep).
LIFECYCLE_LOCK_TIMEOUT_S = 120.0

# Re-export so callers catch a lifecycle-lock refusal without importing file_lock.
LockUnavailable = file_lock.LockUnavailable


def lifecycle_lock(name: str, root: Path):
    """The cross-process per-being lifecycle lock (R2-001), STRICT/fail-closed.
    `root` is the CALLER's BEINGS_ROOT so the lock resolves to the same
    <root>/.<name>.lock inode across every process (and honors test redirection);
    pass the caller module's own BEINGS_ROOT, not a copy. Hold it across the WHOLE
    create/destroy operation (uniqueness check -> completion or rollback).

    This is the OUTERMOST of the Hearth's three nesting per-being locks — see the
    LOCK HIERARCHY note in file_lock.py: lifecycle (here) -> turn lease -> manifest
    RMW. Never take it while holding the manifest lock or the turn lease."""
    return file_lock.locked_file(Path(root) / _safe_being_name(name), strict=True,
                                 timeout_s=LIFECYCLE_LOCK_TIMEOUT_S)


def sweep_lock_dotfiles(name: str, *, lifecycle_root: Path,
                        manifest_root: Path) -> list[str]:
    """§13 full cleanup: unlink the advisory lock dotfiles `name`'s lifecycle
    created. Returns the paths removed, for the caller to print.

    A teardown left BOTH behind — '<lifecycle_root>/.<name>.lock' (lifecycle_lock,
    R2-001) and '<manifest_root>/.<name>.yaml.lock' (manifest_lock,
    GPT-NEW-005) — so every probe/being delete leaked two empty dotfiles.
    residue_report.classify_lock_dotfiles rightly calls them RESIDUE for an
    unregistered name, which failed the §13 "full cleanup" rule and any rehearsal
    that proves cleanliness by that command. The 2026-07-16 session swept the
    accumulated ones by hand; this closes the source.

    TWO preconditions the caller MUST honour:

    1. Call this only AFTER the lifecycle lock has been RELEASED. Unlinking a
       flock path while holding it frees the inode, so a concurrent acquirer
       O_CREATs a fresh one and reads the name as idle mid-delete — the CONC-A
       defect-1 race that also keeps a live being's .lease in place. The manifest
       lock releases with its own context manager long before.
    2. Call this only for a name whose manifest is GONE. A surviving manifest
       means the entity still exists (a dry-run, a refusal, a partial teardown)
       and its locks must stay. This function does not check — the caller knows.

    Best-effort: an unlink failure leaves an inert empty file that the standing
    residue_report will name, and never fails a teardown. Never raises.
    """
    removed: list[str] = []
    try:
        safe = _safe_being_name(name)
    except Exception:
        return removed
    for target in (Path(lifecycle_root) / safe,
                   Path(manifest_root) / f"{safe}.yaml"):
        try:
            p = file_lock.lock_path_for(target)
            if p.is_file():
                p.unlink()
                removed.append(str(p))
        except OSError:
            pass
    return removed


def agent_id_for(being: str) -> str:
    """Return the being's Letta agent_id. Raises KeyError if missing."""
    return load(being)["agent_id"]


def capability(being: str, name: str, default: bool = False) -> bool:
    """Return a capability flag, cast to bool.

    An absent capabilities block or absent key yields `default`, so adding
    new capabilities later is non-breaking for existing configs.
    """
    caps = load(being).get("capabilities", {})
    if not isinstance(caps, dict):
        return bool(default)
    return bool(caps.get(name, default))


def set_capability(being: str, name: str, value: bool) -> None:
    """Set a single capability flag in <being>.yaml, preserving every other key.

    The capabilities block's FIRST writer outside provisioning (the WBC
    web_search toggle). Safe read-modify-write: loads the full manifest
    (fail-closed), sets ONLY capabilities[name]=bool(value) (creating the block
    if absent), and writes the whole document back via atomic_write_yaml (temp +
    os.replace) so a crash mid-write can never corrupt the source of truth.
    Every other key, value, and insertion order is preserved — same contract as
    set_conversation_id / upsert_profile.

    `name` is a bare capability key (e.g. "web_search" or "lattice"). Raises
    load()'s FileNotFoundError / ValueError on a missing/malformed manifest (the
    _safe_being_name guard also fires); OSError if the atomic write fails.
    """
    def _mut(data):                            # pure transform under the lock
        caps = data.get("capabilities")
        if not isinstance(caps, dict):
            caps = {}
        caps[name] = bool(value)
        data["capabilities"] = caps
    mutate_manifest(being, _mut)               # GPT-NEW-005: locked RMW + read-back


def tool_bundle(being: str, key: str, default: bool = False) -> bool:
    """Return a tool-bundle desired-state flag, cast to bool.

    Reads the optional `tool_bundles:` mapping (added for post-provision tool
    management). An absent block or absent key yields `default`, so existing
    configs without the block stay valid and adding new bundles later is
    non-breaking — same fail-closed, default-absent contract as capability().
    """
    bundles = load(being).get("tool_bundles", {})
    if not isinstance(bundles, dict):
        return bool(default)
    return bool(bundles.get(key, default))


def sleeptime_profile(being: str, default: str = "off") -> str:
    """Return the being's sleeptime profile name (default "off").

    Reads the optional `sleeptime:` field — either a bare profile string
    (`sleeptime: inbox_only`) or a mapping with a `profile:` key. An absent
    field, a non-string/non-mapping value, or an empty value yields `default`
    ("off"), so existing configs stay valid and a being is never opted into
    sleeptime implicitly — same fail-closed, default-absent contract as
    tool_bundle()/capability(). Default is OFF: interiority is opt-in."""
    val = load(being).get("sleeptime", default)
    if isinstance(val, dict):
        val = val.get("profile", default)
    if not isinstance(val, str) or not val.strip():
        return default
    return val.strip()


def sleeptime_focus(being: str, default: str | None = None) -> str | None:
    """Return the being's sleeptime focus string, or `default` (default None).

    Reads the optional `sleeptime:` field. ONLY the mapping form carries a
    focus — a bare-string `sleeptime: inbox_only` has no focus, so a non-mapping
    value yields `default`. An absent/blank/non-string focus also yields
    `default`. Same fail-closed, default-absent contract as sleeptime_profile().
    This is Steward config (not a secret), but callers must NOT log it."""
    val = load(being).get("sleeptime")
    if not isinstance(val, dict):
        return default
    foc = val.get("focus", default)
    if not isinstance(foc, str) or not foc.strip():
        return default
    return foc.strip()


def sleeptime_frequency(being: str, default: int | None = None) -> int | None:
    """Return the being's sleeptime frequency (steps), or `default` (None).

    Reads the optional `sleeptime:` field. ONLY the mapping form carries a
    frequency, so a non-mapping value yields `default`. A bool is rejected
    explicitly (bool is an int subclass); a non-int yields `default`. Pure
    reader — does NOT range-check: bounds are enforced in sleeptime_manager at
    the mutation boundary, never here."""
    val = load(being).get("sleeptime")
    if not isinstance(val, dict):
        return default
    freq = val.get("frequency", default)
    if isinstance(freq, bool):
        return default
    if isinstance(freq, int):
        return freq
    return default


def conversation_profiles(being: str) -> list[dict]:
    """Return the being's conversation profiles in their LABEL-FACING shape.

    Reads the optional `conversation_profiles:` list. A "profile" is one Letta
    conversation pinned to its own model (per-conversation model is honored at
    turn time with no agent-level swap; the window stays agent-level). N
    profiles are supported.

    Each returned entry is a NEWLY BUILT dict carrying ONLY surfaceable fields:
        label           (str)        — the only handle the UI/API ever uses
        model           (str|None)   — model handle (not secret; cf. model_options.json)
        role            (str|None)   — short human note
        editable_blocks (list[str])  — soft-hint list of block LABELS (never block VALUES)
        life_log_append (bool)
    The entry's `conversation_id` is DELIBERATELY NOT COPIED IN — the exposed
    form structurally cannot carry it, so logging or returning this list can
    never leak a conversation_id (treated exactly like agent_id: manifest-only,
    never to UI/API/logs — AGENTS.md §2.1). The secret path is
    conversation_id_for().

    Fail-soft on optional config (same contract as capability()/tool_bundle()):
    an absent/non-list section yields []; a non-mapping entry, or one with no
    non-empty string `label`, is skipped rather than raising. Duplicate-label
    validation belongs at the write boundary, not here (cf. sleeptime_frequency).
    """
    raw = load(being).get("conversation_profiles", [])
    if not isinstance(raw, list):
        return []
    out: list[dict] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        label = entry.get("label")
        if not isinstance(label, str) or not label.strip():
            continue
        model = entry.get("model")
        role = entry.get("role")
        blocks = entry.get("editable_blocks", [])
        editable_blocks = ([b.strip() for b in blocks
                            if isinstance(b, str) and b.strip()]
                           if isinstance(blocks, list) else [])
        out.append({
            "key": (entry.get("key").strip()
                    if isinstance(entry.get("key"), str)
                    and entry.get("key").strip() else None),
            "label": label.strip(),
            "model": model.strip() if isinstance(model, str) and model.strip() else None,
            "role": role.strip() if isinstance(role, str) and role.strip() else None,
            "editable_blocks": editable_blocks,
            "life_log_append": bool(entry.get("life_log_append", False)),
        })
    return out


class PrimaryConversationUnconfigured(ValueError):
    pass


class PrimaryConversationMissing(ValueError):
    pass


def primary_conversation(being: str) -> dict:
    """Resolve the one explicitly declared Primary Conversation.

    The returned public-safe mapping never contains an agent or conversation ID.
    Missing/invalid declarations and missing configured profiles are distinct and
    never fall back to another conversation.
    """
    data = load(being)
    raw = data.get("primary_conversation")
    if not isinstance(raw, dict):
        raise PrimaryConversationUnconfigured("primary conversation is not configured")
    mode = raw.get("mode")
    if mode == "implicit":
        return {"mode": "implicit", "conversation_key": "implicit",
                "profile_key": None, "label": "Primary Conversation"}
    if mode != "profile":
        raise PrimaryConversationUnconfigured("primary conversation mode is invalid")
    profile_key = raw.get("profile_key")
    if not isinstance(profile_key, str) or not profile_key.strip():
        raise PrimaryConversationUnconfigured("primary profile key is not configured")
    profile_key = profile_key.strip()
    matches = [entry for entry in data.get("conversation_profiles", []) or []
               if isinstance(entry, dict) and entry.get("key") == profile_key]
    # A Primary key must identify exactly one profile. Selecting the first of
    # duplicates would silently redirect a continuity-critical conversation.
    if len(matches) != 1:
        raise PrimaryConversationMissing("configured primary conversation is missing")
    entry = matches[0]
    label = entry.get("label")
    if not isinstance(label, str) or not label.strip():
        raise PrimaryConversationMissing("configured primary conversation is missing")
    cid = entry.get("conversation_id")
    if not isinstance(cid, str) or not cid.strip():
        raise PrimaryConversationMissing("configured primary conversation is missing")
    return {"mode": "profile", "conversation_key": f"profile:{profile_key}",
            "profile_key": profile_key, "label": label.strip()}


def primary_conversation_id(being: str) -> str | None:
    """Internal-only raw conversation ID for the configured primary target."""
    target = primary_conversation(being)
    if target["mode"] == "implicit":
        return None
    key = target["profile_key"]
    for entry in load(being).get("conversation_profiles", []) or []:
        if isinstance(entry, dict) and entry.get("key") == key:
            cid = entry.get("conversation_id")
            return cid.strip() if isinstance(cid, str) and cid.strip() else None
    raise PrimaryConversationMissing("configured primary conversation is missing")


def conversation_id_for(being: str, label: str) -> str | None:
    """Resolve a profile LABEL to its raw conversation_id — the SECRET path.

    Server-internal ONLY: the returned conversation_id must never reach UI, API
    responses, or logs (treat exactly like agent_id_for(); use redact() if a log
    line must mention it at all). Returns None when the matching profile exists
    but has no conversation_id yet (a seeded-but-not-created thread —
    conversation_id is nullable in the manifest). Raises KeyError if no profile
    carries `label`. First match wins (duplicate-label validation is a
    write-boundary concern, not this reader's).
    """
    target = label.strip()
    for entry in load(being).get("conversation_profiles", []) or []:
        if not isinstance(entry, dict):
            continue
        elabel = entry.get("label")
        if isinstance(elabel, str) and elabel.strip() == target:
            cid = entry.get("conversation_id")
            return cid.strip() if isinstance(cid, str) and cid.strip() else None
    raise KeyError(
        f"no conversation profile labelled {label!r} for being {being!r}")


def set_conversation_id(being: str, label: str, conversation_id: str) -> None:
    """Persist a conversation_id onto a profile BY LABEL — the feature's sole
    manifest writer. Safe read-modify-write: loads the full manifest, sets ONLY
    conversation_profiles[<label>]["conversation_id"], and writes the whole
    document back preserving every other key, value, and insertion order
    (yaml.safe_load + safe_dump(sort_keys=False) round-trips order on 3.7+).

    Raises KeyError if no profile carries `label` (consistent with
    conversation_id_for); propagates load()'s FileNotFoundError / ValueError if
    the manifest is missing or malformed (the name guard also fires here).

    ATOMIC: dumps to a temp file in the SAME directory, then os.replace()s it
    over the manifest, so a crash mid-write can never corrupt the being's source
    of truth (mirrors manage_router's Hands-enable writer; dump kwargs match the
    other manifest writers). conversation_id is server-internal — NEVER logged.
    """
    target = label.strip()

    def _mut(data):                         # pure transform under the lock
        entry = None
        profiles = data.get("conversation_profiles")
        if isinstance(profiles, list):
            for e in profiles:
                if (isinstance(e, dict) and isinstance(e.get("label"), str)
                        and e["label"].strip() == target):
                    entry = e
                    break
        if entry is None:
            raise KeyError(
                f"no conversation profile labelled {label!r} for being {being!r}")
        entry["conversation_id"] = conversation_id
        entry.pop("conversation_create_unsure", None)   # the thread is known now
    mutate_manifest(being, _mut)            # GPT-NEW-005: locked RMW + read-back


def _profile_entry(data: dict, label: str, being: str) -> dict:
    target = label.strip()
    profiles = data.get("conversation_profiles")
    if isinstance(profiles, list):
        for e in profiles:
            if (isinstance(e, dict) and isinstance(e.get("label"), str)
                    and e["label"].strip() == target):
                return e
    raise KeyError(
        f"no conversation profile labelled {label!r} for being {being!r}")


def conversation_create_unsure(being: str, label: str) -> bool:
    """True when a thread create for this profile LABEL went out and its answer
    was lost (or came back with no id), so a thread may exist that the manifest
    does not record. Carries no conversation id. Raises KeyError for an unknown
    label, like conversation_id_for."""
    return _profile_entry(load(being), label, being).get(
        "conversation_create_unsure") is True


def mark_conversation_create_unsure(being: str, label: str) -> None:
    """Record, by LABEL and with no id, a pending/uncertain thread create
    BEFORE dispatch. The next entry must not create or adopt another thread.
    set_conversation_id clears it. Same locked atomic manifest write."""
    def _mut(data):
        _profile_entry(data, label, being)["conversation_create_unsure"] = True
    mutate_manifest(being, _mut)


def clear_conversation_create_unsure(being: str, label: str) -> None:
    """Clear only after a definite refusal or confirmed rollback."""
    def _mut(data):
        _profile_entry(data, label, being).pop("conversation_create_unsure", None)
    mutate_manifest(being, _mut)


def upsert_profile(being: str, label: str, *, model: str | None = None,
                   role: str | None = None,
                   editable_blocks: list | None = None,
                   life_log_append: bool = False,
                   conversation_id: str | None = None) -> None:
    """Append a NEW conversation profile to <being>.yaml — the feature's second
    manifest writer (mirrors set_conversation_id's atomic temp + os.replace,
    identical dump kwargs). Safe read-modify-write: loads the full manifest,
    appends ONE entry to conversation_profiles (creating the list if absent),
    and writes the whole document back preserving every other key, value, and
    insertion order.

    The `conversation_profiles` key is added ONLY when the first profile is
    created — a being that never gets a profile stays byte-identical, and a
    single-thread being is untouched. The new entry carries the same field set
    and order as the provisioner's API_PROFILE_SEED (label, conversation_id,
    model, role, editable_blocks, life_log_append).

    conversation_id defaults to None: the thread is created lazily on first
    /api/profiles/enter, so this NEVER creates a Letta conversation (and never
    logs a conversation_id). A value is accepted only for an internal re-seed
    path; the Steward create UI always passes None.

    Raises ValueError on an empty label (after strip) or a duplicate label
    (exact, case-sensitive, against existing entry labels). Propagates load()'s
    FileNotFoundError / ValueError for a missing/malformed manifest (the
    _safe_being_name guard also fires here).

    ATOMIC: dumps to a temp file in the SAME directory, then os.replace()s it
    over the manifest, so a crash mid-write can never corrupt the source of
    truth (identical mechanism + dump kwargs to set_conversation_id).
    """
    lbl = (label or "").strip()
    if not lbl:
        raise SafeValidationError("profile label must be a non-empty string")

    def _mut(data):                         # pure transform under the lock
        profiles = data.get("conversation_profiles")
        if not isinstance(profiles, list):
            profiles = []
        for e in profiles:
            if (isinstance(e, dict) and isinstance(e.get("label"), str)
                    and e["label"].strip() == lbl):
                raise SafeValidationError(
                    "a conversation profile with that label already exists")
        blocks = ([b.strip() for b in editable_blocks
                   if isinstance(b, str) and b.strip()]
                  if isinstance(editable_blocks, list) else [])
        entry = {
            "key": uuid.uuid4().hex,
            "label": lbl,
            "conversation_id": conversation_id,
            "model": (model.strip()
                      if isinstance(model, str) and model.strip() else None),
            "role": (role.strip()
                     if isinstance(role, str) and role.strip() else None),
            "editable_blocks": blocks,
            "life_log_append": bool(life_log_append),
        }
        profiles.append(entry)
        data["conversation_profiles"] = profiles
    mutate_manifest(being, _mut)            # GPT-NEW-005: locked RMW + read-back


_UNSET = object()   # sentinel: "field not passed" (distinct from "set to None")


def update_profile_fields(being: str, label: str, *, model=_UNSET,
                          role=_UNSET, editable_blocks=_UNSET) -> None:
    """Update IN-PLACE fields on an EXISTING conversation profile BY LABEL — the
    feature's third manifest writer. Mirrors set_conversation_id's safe
    read-modify-write + atomic temp + os.replace (identical dump kwargs): loads
    the full manifest, mutates ONLY the named entry's passed fields, and writes
    the whole document back preserving every other key, value, and insertion
    order.

    Only the fields explicitly passed are changed; an _UNSET argument leaves that
    field untouched — so a later step (role / editable_blocks edit) reuses this
    same writer without a new one. NEVER creates a profile (KeyError if no entry
    carries `label`, consistent with conversation_id_for / set_conversation_id)
    and NEVER touches conversation_id (that stays set_conversation_id's sole
    job). An empty/whitespace `model` (when passed) -> ValueError. Propagates
    load()'s FileNotFoundError / ValueError for a missing/malformed manifest.

    label-only: never logs or returns a conversation_id.

    ATOMIC: dumps to a temp file in the SAME directory, then os.replace()s it
    over the manifest, so a crash mid-write can never corrupt the source of
    truth (identical mechanism + dump kwargs to set_conversation_id).
    """
    target = label.strip()

    def _mut(data):                         # pure transform under the lock
        entry = None
        profiles = data.get("conversation_profiles")
        if isinstance(profiles, list):
            for e in profiles:
                if (isinstance(e, dict) and isinstance(e.get("label"), str)
                        and e["label"].strip() == target):
                    entry = e
                    break
        if entry is None:
            raise KeyError(
                f"no conversation profile labelled {label!r} for being {being!r}")
        if model is not _UNSET:
            m = (model or "").strip() if isinstance(model, str) else ""
            if not m:
                raise SafeValidationError("model must be a non-empty handle")
            entry["model"] = m
        if role is not _UNSET:
            entry["role"] = (role.strip() or None) if isinstance(role, str) else None
        if editable_blocks is not _UNSET:
            entry["editable_blocks"] = [
                b.strip() for b in (editable_blocks or [])
                if isinstance(b, str) and b.strip()]
    mutate_manifest(being, _mut)            # GPT-NEW-005: locked RMW + read-back


def rename_profile(being: str, old_label: str, new_label: str) -> None:
    """Rename a conversation profile BY LABEL, in place — the feature's fourth
    manifest writer. Mirrors set_conversation_id's safe read-modify-write +
    atomic temp + os.replace (identical dump kwargs): finds the entry by
    old_label and changes ONLY its `label`, mutating the existing dict IN PLACE
    so conversation_id, model, role, editable_blocks, and life_log_append all
    carry across untouched. Every other key, value, and insertion order is
    preserved.

    Raises KeyError if no entry carries old_label (consistent with
    conversation_id_for). new_label must be non-empty after strip (ValueError).
    If new_label (stripped) differs from old_label and already exists on the
    being, ValueError (collision). new_label == old_label is a harmless no-op
    that still rewrites the file. Propagates load()'s FileNotFoundError /
    ValueError for a missing/malformed manifest.

    label-only: never logs or returns a conversation_id.

    ATOMIC: dumps to a temp file in the SAME directory, then os.replace()s it
    over the manifest (identical mechanism + dump kwargs to set_conversation_id).
    """
    old = old_label.strip()
    new = new_label.strip()
    if not new:
        raise SafeValidationError("new profile label must be a non-empty string")

    def _mut(data):                         # pure transform under the lock
        profiles = data.get("conversation_profiles")
        entry = None
        others: list[str] = []
        if isinstance(profiles, list):
            for e in profiles:
                if not (isinstance(e, dict) and isinstance(e.get("label"), str)):
                    continue
                el = e["label"].strip()
                if el == old and entry is None:
                    entry = e
                else:
                    others.append(el)
        if entry is None:
            raise KeyError(
                f"no conversation profile labelled {old_label!r} for being {being!r}")
        if new != old and new in others:
            raise SafeValidationError(
                "a conversation profile with that label already exists")
        entry["label"] = new                # in place: all sibling fields carry across
    mutate_manifest(being, _mut)            # GPT-NEW-005: locked RMW + read-back


def remove_profile(being: str, label: str) -> None:
    """Remove a conversation profile BY LABEL — the feature's fifth manifest
    writer. Mirrors set_conversation_id's safe read-modify-write + atomic temp +
    os.replace (identical dump kwargs): finds the entry by label and drops ONLY
    that entry from the conversation_profiles list, writing the rest back with
    every other key, value, and insertion order preserved.

    This is RETIRE, NOT a hard delete: it removes the manifest entry only. The
    underlying Letta conversation thread (and any conversation_id this entry
    carried) is LEFT INTACT in Letta — this writer never touches it (detach, not
    delete). The thread simply becomes unreachable through the label surface.

    Raises KeyError if no entry carries `label` (consistent with
    conversation_id_for). Propagates load()'s FileNotFoundError / ValueError for
    a missing/malformed manifest. Leaves the `conversation_profiles` key in place
    (possibly an empty list) — same shape the readers tolerate.

    label-only: never logs or returns a conversation_id.

    ATOMIC: dumps to a temp file in the SAME directory, then os.replace()s it
    over the manifest (identical mechanism + dump kwargs to set_conversation_id).
    """
    target = label.strip()

    def _mut(data):                         # pure transform under the lock
        profiles = data.get("conversation_profiles")
        if not isinstance(profiles, list):
            profiles = []
        kept: list = []
        found = False
        for e in profiles:
            if (not found and isinstance(e, dict)
                    and isinstance(e.get("label"), str)
                    and e["label"].strip() == target):
                found = True                # drop ONLY this first matching entry
                continue
            kept.append(e)
        if not found:
            raise KeyError(
                f"no conversation profile labelled {label!r} for being {being!r}")
        data["conversation_profiles"] = kept
    mutate_manifest(being, _mut)            # GPT-NEW-005: locked RMW + read-back


def retire_profile(being: str, label: str) -> None:
    """SOFT-RETIRE: MOVE a conversation profile from the active
    `conversation_profiles` list to `retired_conversations` — reversible (see
    restore_profile). Mirrors set_conversation_id's atomic temp + os.replace
    (identical dump kwargs); a SINGLE atomic write touches BOTH lists.

    The whole entry dict is carried across INTACT — including `conversation_id`
    and `editable_blocks` — so a restore reattaches the exact same Letta thread
    with its history. A `retired_at` stamp (UTC ISO, the provisioner's
    `%Y-%m-%dT%H:%M:%SZ` convention) is added to the moved entry.

    RETIRED-LIST LABEL UNIQUENESS: restore is keyed by label, so the retired list
    is kept label-unique (symmetric with the active list). If `label` is already
    present in `retired_conversations`, the moved entry's STORED label is
    disambiguated to the first free " (N)" suffix ("draft" taken -> "draft (2)",
    then "draft (3)", …). ONLY the retired-list label changes; the entry keeps its
    own conversation_id and every other field, so each retired card is uniquely
    targetable and restore-by-label always returns the right thread.

    This NEVER touches the Letta thread (detach, not delete — now keeping the
    pointer). Raises KeyError if no ACTIVE entry carries `label`. Propagates
    load()'s FileNotFoundError / ValueError for a missing/malformed manifest.

    label-only: never logs or returns a conversation_id (the moved entry carries
    the cid in the manifest, but this function emits nothing).

    ATOMIC: dumps to a temp file in the SAME directory, then os.replace()s it
    over the manifest (identical mechanism + dump kwargs to set_conversation_id).
    """
    target = label.strip()

    def _mut(data):                         # pure transform under the lock
        profiles = data.get("conversation_profiles")
        if not isinstance(profiles, list):
            profiles = []
        entry = None
        kept: list = []
        for e in profiles:
            if (entry is None and isinstance(e, dict)
                    and isinstance(e.get("label"), str)
                    and e["label"].strip() == target):
                entry = e                   # pop ONLY the first matching active entry
                continue
            kept.append(e)
        if entry is None:
            raise KeyError(
                f"no conversation profile labelled {label!r} for being {being!r}")
        retired = data.get("retired_conversations")
        if not isinstance(retired, list):
            retired = []
        moved = dict(entry)                 # carry ALL fields intact (cid + editable_blocks)
        # Keep the retired list label-unique so restore-by-label is unambiguous:
        # if `target` is already retired, disambiguate ONLY the stored label to
        # the first free " (N)" suffix (cid + all other fields are untouched).
        retired_labels = {e["label"].strip() for e in retired
                          if isinstance(e, dict) and isinstance(e.get("label"), str)
                          and e["label"].strip()}
        stored = target
        if stored in retired_labels:
            n = 2
            while f"{target} ({n})" in retired_labels:
                n += 1
            stored = f"{target} ({n})"
        moved["label"] = stored
        moved["retired_at"] = datetime.now(timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
        retired.append(moved)
        data["conversation_profiles"] = kept
        data["retired_conversations"] = retired
    mutate_manifest(being, _mut)            # GPT-NEW-005: locked RMW + read-back


def restore_profile(being: str, label: str) -> None:
    """RESTORE: MOVE a chat BACK from `retired_conversations` to the active
    `conversation_profiles` list — the inverse of retire_profile. Mirrors
    set_conversation_id's atomic temp + os.replace; a SINGLE atomic write touches
    BOTH lists. The entry carries all its fields across (including
    `conversation_id` and `editable_blocks`); the `retired_at` stamp is dropped.

    Raises KeyError if no entry carries `label` in `retired_conversations`.
    Raises ValueError (collision) if an ACTIVE profile already carries `label` —
    the caller should rename one first. NEVER touches the Letta thread.

    label-only: never logs or returns a conversation_id.

    ATOMIC: dumps to a temp file in the SAME directory, then os.replace()s it
    over the manifest (identical mechanism + dump kwargs to set_conversation_id).
    """
    target = label.strip()

    def _mut(data):                         # pure transform under the lock
        retired = data.get("retired_conversations")
        if not isinstance(retired, list):
            retired = []
        entry = None
        kept_retired: list = []
        for e in retired:
            if (entry is None and isinstance(e, dict)
                    and isinstance(e.get("label"), str)
                    and e["label"].strip() == target):
                entry = e                   # pop ONLY the first matching retired entry
                continue
            kept_retired.append(e)
        if entry is None:
            raise KeyError(
                f"no retired conversation labelled {label!r} for being {being!r}")
        profiles = data.get("conversation_profiles")
        if not isinstance(profiles, list):
            profiles = []
        active_labels = [p["label"].strip() for p in profiles
                         if isinstance(p, dict) and isinstance(p.get("label"), str)
                         and p["label"].strip()]
        if target in active_labels:
            raise SafeValidationError(
                "an active conversation profile with that label already exists")
        restored = dict(entry)
        restored.pop("retired_at", None)    # drop the stamp on the way back
        profiles.append(restored)
        data["conversation_profiles"] = profiles
        data["retired_conversations"] = kept_retired
    mutate_manifest(being, _mut)            # GPT-NEW-005: locked RMW + read-back


def retired_conversations(being: str) -> list[dict]:
    """Return the being's RETIRED conversations in their LABEL-FACING shape —
    the exposed reader for the steward's "Retired chats" surface.

    Mirrors conversation_profiles()'s cid-never-leaks contract: each returned
    entry is a NEWLY BUILT dict carrying ONLY surfaceable fields:
        label      (str)
        model      (str|None)
        role       (str|None)
        retired_at (str|None)   — UTC ISO stamp
    The entry's `conversation_id` is DELIBERATELY NOT COPIED IN — the exposed
    form structurally cannot carry it, exactly like conversation_profiles(); the
    cid stays in the manifest for restore but never reaches UI/API/logs. The
    secret path is conversation_id_for() (which reads the ACTIVE list only).

    Fail-soft (same contract as conversation_profiles): an absent/non-list
    section yields []; a non-mapping entry, or one with no non-empty string
    `label`, is skipped rather than raising.
    """
    raw = load(being).get("retired_conversations", [])
    if not isinstance(raw, list):
        return []
    out: list[dict] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        label = entry.get("label")
        if not isinstance(label, str) or not label.strip():
            continue
        model = entry.get("model")
        role = entry.get("role")
        retired_at = entry.get("retired_at")
        out.append({
            "label": label.strip(),
            "model": model.strip() if isinstance(model, str) and model.strip() else None,
            "role": role.strip() if isinstance(role, str) and role.strip() else None,
            "retired_at": (retired_at if isinstance(retired_at, str) and retired_at.strip()
                           else None),
        })
    return out


def redact(value) -> str:
    """For log output: '<redacted>' if value is truthy, '<empty>' otherwise.

    Never echoes a real agent_id, chat_id, or token.
    """
    return "<redacted>" if value else "<empty>"


if __name__ == "__main__":
    # Smoke test against hearth-probe-01 — never prints secret values.
    b = "hearth-probe-01"
    cfg = load(b)
    assert isinstance(cfg, dict) and cfg["schema_version"] == 1
    assert agent_id_for(b)  # truthy — not printed
    assert capability(b, "lattice") is True
    assert capability(b, "web_search") is False
    assert capability(b, "nonexistent_capability") is False          # default
    assert capability(b, "nonexistent_capability", default=True) is True
    assert redact(agent_id_for(b)) == "<redacted>"
    assert redact("") == "<empty>"
    assert redact(None) == "<empty>"
    # conversation_profiles: exposed form is a list that NEVER carries the secret
    _profs = conversation_profiles(b)
    assert isinstance(_profs, list)
    assert all("conversation_id" not in p for p in _profs)   # structural invariant
    print(f"being_config smoke test OK — {b}: "
          f"schema_version={cfg['schema_version']}, "
          f"agent_id={redact(agent_id_for(b))}, "
          f"profiles={len(_profs)}, "
          f"lattice={capability(b, 'lattice')}, "
          f"web_search={capability(b, 'web_search')}")
