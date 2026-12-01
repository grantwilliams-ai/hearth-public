#!/usr/bin/env python3
"""Snapshot v1 — append-only writer (manual snapshots only).

Materializes an immutable decision record for a probe or prepared_home, per
docs/design/SNAPSHOT_V1_SPEC.md (RATIFIED DECISIONS, 2026-05-24).

What this does:
  - Copies the LATEST EXISTING .af (af_source=existing_last_known). It NEVER
    runs a fresh .af export. If none exists, af_present=false and the
    verification result is "incomplete".
  - Copies the chat/transcript export if present.
  - Freezes a byte-faithful copy of the AUTHORITATIVE manifest only
    (probe -> probes_root/<name>.yaml; prepared_home -> beings_root/<name>.yaml).
  - Collects a BOUNDED vault-surface inventory (counts/sizes + a folder-level
    digest over name:size:mtime — never hashes file contents).
  - Captures doctor_summary via a localhost GET to /api/manage/.../doctor, with
    graceful fallback (never crashes; records captured=false on any failure).
  - Writes snapshot.json ATOMICALLY (temp in the same dir + os.replace).

What this does NOT do: no fresh .af export, no Archive/Restore, no probe
create/delete, no resident handling, no Letta call (doctor_summary comes only
from the localhost /doctor GET), no edits to any other file, no server/UI wiring.

Privacy: the frozen manifest copy on disk is byte-faithful and may contain an
agent_id — it lives in the operator-owned snapshot directory only. snapshot.json,
stdout, and logs NEVER expose agent_id, .af contents, memory-block values, or
secrets.

Stdlib only (yaml is an existing project dependency). reason_label = manual in v1.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import yaml

import error_surface  # scripts/ — OCT-04: no traceback in what a caller captures

# What the entry boundary names if main() fails (OCT-04): stage + entity name.
_ENTRY: dict = {"stage": "snapshot_create", "being": None}

# ── roots (mirror manage_router.py / export_af_snapshot.py constants) ─────────
BEINGS_ROOT = Path("/mnt/vault/beings")
PROBES_ROOT = Path("/mnt/vault/probes")
LETTA_BACKUPS_ROOT = Path("/mnt/vault/backups/letta/agents")
SNAPSHOTS_ENTITIES_ROOT = Path("/mnt/vault/snapshots/entities")

DEFAULT_BASE_URL = "http://127.0.0.1:8094"

# reason_label enum (full set kept for forward-compat; v1 wires only "manual").
REASON_LABELS = (
    "manual", "pre_archive", "pre_restore", "pre_model_change",
    "pre_memory_edit", "pre_epoch", "pre_migration", "pre_repair",
    "doctor_warning",
)

# Conservative name guard: alnum start, then alnum/_/- only; rejects "/" and "..".
_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")

_CHUNK = 65536

# Allow-list for an explicit fresh-export path passed via --af-path. ONLY these
# two roots are accepted; anything else is refused as path-traversal (this guard
# lives in snapshot_create itself, not just the Hearth route, because the script
# is also runnable by hand). PROBES_ROOT and LETTA_BACKUPS_ROOT are the only
# locations Hearth writes .af files; the restore-proof tree is deliberately
# excluded for v1.
_AF_ALLOW_ROOTS = (PROBES_ROOT.resolve(), LETTA_BACKUPS_ROOT.resolve())


def die(msg: str) -> None:
    print(f"Error: {msg}", file=sys.stderr, flush=True)
    sys.exit(1)


def _validate_name(name: str) -> str:
    if not name or "/" in name or ".." in name or not _NAME_RE.fullmatch(name):
        die("invalid --name (allowed: alphanumeric, '-', '_'; no path characters)")
    return name


def _purpose_guard(purpose: str, name: str) -> None:
    """Bidirectional purpose/identity guard — enforced BEFORE any snapshot path
    is built. Stops a probe from being snapshotted into the durable
    /mnt/vault/snapshots/entities/ tree (durable residue would violate D-6)."""
    probe_manifest = PROBES_ROOT / f"{name}.yaml"
    being_manifest = BEINGS_ROOT / f"{name}.yaml"
    if purpose == "probe":
        if not probe_manifest.is_file():
            die(f"--purpose probe but no probe manifest at probes_root/{name}.yaml")
        return
    # purpose == "prepared_home": reject anything that looks like a probe.
    if probe_manifest.is_file():
        die(f"--purpose prepared_home but a probe manifest exists for {name!r} "
            "— refusing to snapshot a probe into the durable tree")
    if name.startswith("hearth-probe-"):
        die(f"--purpose prepared_home but name {name!r} matches hearth-probe-* "
            "— refusing to snapshot a probe into the durable tree")
    if not being_manifest.is_file():
        die(f"--purpose prepared_home but no being manifest at beings_root/{name}.yaml")
    try:
        scaffold = yaml.safe_load(being_manifest.read_text(encoding="utf-8"))
    except (yaml.YAMLError, OSError) as exc:
        die(f"could not read being manifest: {type(exc).__name__}")
    if isinstance(scaffold, dict) and scaffold.get("status") == "probe":
        die(f"--purpose prepared_home but beings_root/{name}.yaml has status: probe "
            "— refusing to snapshot a probe into the durable tree")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(_CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


def _snapshot_id() -> str:
    # Time-sortable, collision-resistant, filesystem-safe (no ULID/uuid7 dep:
    # none is installed and uuid.uuid7 is absent on Python 3.12).
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
    return f"{ts}_{os.urandom(4).hex()}"


# NOTE: this small normalization TEMPORARILY duplicates
# manage_router._derive_governance pending the shared D-4 authoritative-source
# helper. It reads the AUTHORITATIVE manifest's status (probe manifest for a
# probe, being manifest for a prepared_home) — never the beings_root scaffold,
# and never /doctor (which returns null for probes by design).
_LIFECYCLE = {
    "active": "active",
    "live": "active",            # read-only live->active normalization
    "quarantined": "quarantined",
    "archived": "archived",
}


def _derive_lifecycle(manifest_status) -> str | None:
    return _LIFECYCLE.get(manifest_status)  # probe/deleted/unknown/None -> None


# The real producers of .af names in the shared backups stream:
#   - the restore point  '<name>-restorepoint-<YYYYMMDDTHHMMSSZ>-<8 hex>.af'
#     (manage_router restore-point apply: the Well-Being Center button and the
#     move-in crossing) — the ONLY writer into the shared stream today,
#   - the dated export  '<name>-YYYY-MM-DD.af' / '<name>_YYYYMMDD.af', with an
#     optional time (the retired daily backup; a file saved
#     by hand),
#   - a bare             '<name>.af',
#   - export_af_snapshot '<name>_<label>_<YYYYMMDD>_<HHMMSS>.af' (it writes to
#     the entity's private dir; kept here for a file copied across by hand).
# A name that is merely a prefix of another resident's ('lucien' vs
# 'lucien-prime', 'ann' vs 'ann-2026') must never match the other's files, so
# anything after the name must be exactly one of those shapes, and the date
# must be a real calendar date (D2: 'ann-2026-2026-10-11.af' is not ann's —
# '-2026-20-26' is no date).
_AF_DATE = r"(?:19|20)\d{2}-?(?:0[1-9]|1[0-2])-?(?:0[1-9]|[12]\d|3[01])"
_AF_SUFFIX_RE = re.compile(
    r"(?:"
    r"\.af"
    r"|-restorepoint-[A-Za-z0-9._-]+\.af"
    r"|[-_]" + _AF_DATE + r"(?:[T_-]\d{4,6}Z?)?\.af"
    r"|_[A-Za-z0-9][A-Za-z0-9-]*_\d{8}_\d{6}\.af"   # export_af_snapshot (private dir)
    r")")


def _af_shape_matches(name: str, fname: str) -> bool:
    if not name or not fname.startswith(name):
        return False
    return _AF_SUFFIX_RE.fullmatch(fname, len(name)) is not None


def _af_name_matches(name: str, fname: str, home_names=()) -> bool:
    """Exact-boundary .af match against the real producer shapes only (see
    above). Prevents loose-prefix collisions in the shared backups stream
    (name 'hearth-probe-0' must NOT match 'hearth-probe-01-...af'; name
    'lucien' must NOT match 'lucien-prime-restorepoint-...af').

    No pattern can separate every pair of names ('ann-2026-10-11.af' is both
    ann's dated export and the bare file of a home named 'ann-2026-10-11'), so
    a caller that knows the other home names passes them as `home_names`
    (see _af_home_names): the file is then this name's only if no LONGER known
    name also matches it — the longest name wins."""
    if not _af_shape_matches(name, fname):
        return False
    for other in home_names:
        if (len(other) > len(name) and other.startswith(name)
                and _af_shape_matches(other, fname)):
            return False
    return True


def _af_home_names(*roots: Path) -> frozenset:
    """Every home/manifest name under the given roots (default: the beings and
    probes roots), for _af_name_matches' longest-name rule. Directory listing
    only — no file is opened. A root that cannot be listed adds nothing (the
    shape rule still applies on its own)."""
    names: set[str] = set()
    for root in (roots or (BEINGS_ROOT, PROBES_ROOT)):
        try:
            entries = list(root.iterdir())
        except OSError:
            continue
        for p in entries:
            stem = p.name[:-5] if p.name.endswith(".yaml") else p.name
            if _NAME_RE.match(stem):
                names.add(stem)
    return frozenset(names)


def _newest_existing_af(name: str) -> Path | None:
    """Newest .af across the two locations .af files actually land (mirrors
    manage_router._last_snapshot). probes_root/<name>/ is this entity's PRIVATE
    dir, so every .af there is its own (a bare *.af glob is safe); the SHARED
    backups stream needs the boundary filter."""
    afs: list[Path] = []
    probe_dir = PROBES_ROOT / name
    if probe_dir.is_dir():
        afs.extend(probe_dir.glob("*.af"))   # non-recursive: skips snapshots/ subdir
    if LETTA_BACKUPS_ROOT.is_dir():
        homes = _af_home_names()
        afs.extend(p for p in LETTA_BACKUPS_ROOT.glob("*.af")
                   if _af_name_matches(name, p.name, homes))
    if not afs:
        return None
    return max(afs, key=lambda p: p.stat().st_mtime)


def _validate_explicit_af(p: Path) -> Path:
    """Validate a Hearth-supplied --af-path and return the resolved path.

    Refuses path traversal, missing files, non-files, empty files, and
    non-JSON content. Error messages NEVER echo the input path or any
    parsed content — only a generic reason — because this script is
    shelled out to from Hearth and any text in stderr can reach the
    operator's response surface.
    """
    try:
        resolved = p.resolve(strict=True)
    except (OSError, RuntimeError):
        die("invalid --af-path: file does not exist or is not readable")
    if not resolved.is_file():
        die("invalid --af-path: not a regular file")
    if not any(resolved.is_relative_to(root) for root in _AF_ALLOW_ROOTS):
        die("invalid --af-path: path is outside the allowed roots")
    try:
        size = resolved.stat().st_size
    except OSError:
        die("invalid --af-path: file is not readable")
    if size <= 0:
        die("invalid --af-path: file is empty")
    # JSON-format check. Letta 0.16.7's export_file returns top-level JSON
    # (probe-confirmed 2026-06-01). Read the whole file and json.loads it —
    # payloads are small on 0.16.7 (tens to low-hundreds of KB). Catch
    # parse errors and emit a generic message; the json.loads exception
    # text can contain a fragment of the file contents and must NEVER
    # reach stderr or the Hearth response surface.
    if size > 200_000_000:    # generous safety cap before whole-file read
        die("invalid --af-path: file unexpectedly large")
    try:
        with open(resolved, "rb") as fh:
            content = fh.read()
    except OSError:
        die("invalid --af-path: file is not readable")
    if not content[:64].lstrip().startswith(b"{"):
        die("invalid --af-path: not a valid AgentFile (expected JSON)")
    try:
        json.loads(content)
    except (json.JSONDecodeError, ValueError):
        die("invalid --af-path: not a valid AgentFile (expected JSON)")
    return resolved


def _find_chat_export(purpose: str, name: str) -> Path | None:
    if purpose == "prepared_home":
        mem = BEINGS_ROOT / name / "Memory"
        cands = list(mem.glob("*_Archive_*.md")) if mem.is_dir() else []
        return max(cands, key=lambda p: p.stat().st_mtime) if cands else None
    t = PROBES_ROOT / name / "transcript.md"   # probe transcript
    return t if t.is_file() else None


def _folder_inventory(folder: Path, exclude_top: set[str], key_cap: int = 20) -> dict:
    """Metadata-only inventory: never reads file contents. Digest is over a
    sorted name:size:mtime listing, so large Images/ folders stay cheap."""
    entries: list[tuple[str, int, int]] = []
    total = 0
    for root, dirs, names in os.walk(folder):
        if Path(root) == folder:
            dirs[:] = [d for d in dirs if d not in exclude_top]
        for n in names:
            p = Path(root) / n
            try:
                st = p.stat()
            except OSError:
                continue
            entries.append((str(p.relative_to(folder)), st.st_size, int(st.st_mtime)))
            total += st.st_size
    entries.sort()
    listing = "\n".join(f"{rel}:{size}:{mtime}" for rel, size, mtime in entries)
    return {
        "folder": folder.name,
        "file_count": len(entries),
        "total_size": total,
        "key_files": [rel for rel, _, _ in entries[:key_cap]],
        "folder_digest": "sha256:" + hashlib.sha256(listing.encode("utf-8")).hexdigest(),
    }


def _collect_inventory(purpose: str, name: str) -> list[dict]:
    if purpose == "prepared_home":
        base = BEINGS_ROOT / name
        out = []
        for sub in ("Memory", "Chamber", "Lattice", "Images"):
            f = base / sub
            if f.is_dir():
                out.append(_folder_inventory(f, exclude_top=set()))
        return out
    base = PROBES_ROOT / name        # probe artifact dir; exclude the snapshots/ subtree
    return [_folder_inventory(base, exclude_top={"snapshots"})] if base.is_dir() else []


def _capture_doctor(base_url: str, name: str, timeout: float = 10.0) -> dict:
    """GET the existing /doctor endpoint. Embeds a safe subset only; never
    raises. Does NOT take lifecycle_state from /doctor (wrong for probes)."""
    url = f"{base_url.rstrip('/')}/api/manage/agents/{name}/doctor"
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if getattr(resp, "status", 200) != 200:
                return {"captured": False, "reason": f"http_{resp.status}"}
            data = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:                      # connection/timeout/JSON — degrade
        return {"captured": False, "reason": type(exc).__name__}
    findings = data.get("findings") or []
    subset = [
        {"check": f.get("check"), "severity": f.get("severity"),
         "observed": f.get("observed")}
        for f in findings
    ]
    counts: dict[str, int] = {}
    for f in subset:
        counts[f["severity"]] = counts.get(f["severity"], 0) + 1
    return {
        "captured": True,
        "live_state": data.get("live_state"),
        "letta_reachable": data.get("letta_reachable"),
        "findings": subset,
        "severity_counts": counts,
    }


def _copy_and_hash(src: Path, dst: Path) -> tuple[str, int, bool]:
    """Copy src->dst byte-faithfully; return (sha256, size, integrity_ok)."""
    src_hash = _sha256_file(src)
    shutil.copyfile(src, dst)
    os.chmod(dst, 0o600)
    dst_hash = _sha256_file(dst)
    return dst_hash, dst.stat().st_size, (src_hash == dst_hash)


def main() -> int:
    ap = argparse.ArgumentParser(description="Create a v1 manual snapshot record.")
    ap.add_argument("--name", required=True, help="entity name (no path characters)")
    ap.add_argument("--purpose", required=True, choices=["probe", "prepared_home"],
                    help="declared purpose_profile")
    ap.add_argument("--reason", default="manual", choices=["manual"],
                    help="reason_label (v1: manual only)")
    ap.add_argument("--base-url", default=os.environ.get("HEARTH_BASE_URL", DEFAULT_BASE_URL),
                    help=f"Hearth base URL for the /doctor GET (default {DEFAULT_BASE_URL})")
    ap.add_argument("--af-path", default=None,
                    help="Explicit fresh-export path (used by the Hearth "
                         "restore-point flow). When supplied, must live under "
                         "PROBES_ROOT or LETTA_BACKUPS_ROOT, be a non-empty "
                         "top-level JSON file, and is recorded with "
                         "af_source='fresh_export_explicit'. When absent, the "
                         "legacy newest-existing path is used.")
    ap.add_argument("--lease-fd", type=int, default=None,
                    help="Descriptor of this being's turn lease, held by the "
                         "caller and passed down. Confirmed before the manifest "
                         "is copied, and kept until this snapshot is written. "
                         "Omitted by a caller that already holds the lease in "
                         "its own process (move-in).")
    args = ap.parse_args()

    name = _validate_name(args.name)
    _ENTRY["being"] = name
    purpose = args.purpose
    reason = args.reason

    # The Well-Being Center hands its held lease down so the manifest copy
    # cannot race a model or window change. Move-in already holds the outer
    # lease and does not pass a descriptor; that caller is unchanged.
    lease_hold = contextlib.ExitStack()
    if args.lease_fd is not None:
        from turn_lease import LeaseBusy, inherited_turn_lease
        try:
            lease_hold.enter_context(inherited_turn_lease(name, args.lease_fd))
        except LeaseBusy:
            die(f"{name!r}: the caller's turn lease could not be confirmed — "
                "snapshot refused")

    # Bidirectional purpose/identity guard — before any FS path is built.
    _purpose_guard(purpose, name)

    # Authoritative manifest (D-2/D-4): probe -> probes_root; prepared_home -> beings_root.
    manifest_path = (PROBES_ROOT if purpose == "probe" else BEINGS_ROOT) / f"{name}.yaml"
    if not manifest_path.is_file():
        die(f"authoritative manifest not found for {purpose} {name!r}")
    try:
        manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    except (yaml.YAMLError, OSError) as exc:
        die(f"could not read manifest: {type(exc).__name__}")
    if not isinstance(manifest, dict):
        die("manifest did not parse to a mapping")
    lifecycle_state = _derive_lifecycle(manifest.get("status"))

    # Storage dir (D-1/D-6). Probe snapshots ride inside the probe artifact dir
    # so probe full-removal sweeps them (no tombstone).
    snapshot_id = _snapshot_id()
    if purpose == "probe":
        final_dir = PROBES_ROOT / name / "snapshots" / snapshot_id
    else:
        final_dir = SNAPSHOTS_ENTITIES_ROOT / name / snapshot_id
    parent = final_dir.parent

    # Immutability guard: never overwrite an existing snapshot dir.
    if final_dir.exists():
        die(f"snapshot directory already exists; refusing to overwrite: {final_dir}")

    # Build the whole snapshot into a sibling staging dir under the SAME parent
    # (same filesystem -> atomic rename), then rename the dir into place. On any
    # build failure the staging dir is removed — nothing partial is left behind.
    parent.mkdir(parents=True, exist_ok=True)
    stage_dir = Path(tempfile.mkdtemp(dir=str(parent), prefix=".snapstage-"))
    try:
        hashes_ok = True

        # 1) Frozen manifest copy (byte-faithful; contents never echoed).
        manifest_dst = stage_dir / "manifest.yaml"
        m_hash, m_size, m_ok = _copy_and_hash(manifest_path, manifest_dst)
        hashes_ok = hashes_ok and m_ok
        manifest_copy = {"stored_as": manifest_dst.name, "sha256": m_hash, "size_bytes": m_size}

        # 2) The .af to capture. An explicit --af-path (Hearth restore-point
        #    flow) takes precedence over the legacy newest-existing selection.
        #    On supplied-but-invalid we die clean — never silently fall back.
        if args.af_path is not None:
            af_src = _validate_explicit_af(Path(args.af_path))
            af_source = "fresh_export_explicit"
        else:
            af_src = _newest_existing_af(name)
            af_source = "existing_last_known"
        if af_src is not None:
            af_dst = stage_dir / af_src.name
            af_hash, af_size, af_ok = _copy_and_hash(af_src, af_dst)
            hashes_ok = hashes_ok and af_ok
            af_artifact = {
                "af_present": True,
                "af_source": af_source,
                "stored_as": af_dst.name,
                "sha256": af_hash,
                "size_bytes": af_size,
            }
        else:
            af_artifact = {"af_present": False, "af_source": af_source}

        # 3) Chat/transcript export, if present (optional).
        chat_src = _find_chat_export(purpose, name)
        if chat_src is not None:
            chat_dst = stage_dir / chat_src.name
            c_hash, c_size, c_ok = _copy_and_hash(chat_src, chat_dst)
            hashes_ok = hashes_ok and c_ok
            chat_export = {"stored_as": chat_dst.name, "sha256": c_hash, "size_bytes": c_size}
        else:
            chat_export = None

        # 4) Bounded vault-surface inventory (metadata only; excludes snapshots/).
        inventory = _collect_inventory(purpose, name)

        # 5) doctor_summary (graceful fallback; no lifecycle_state inside it).
        doctor_summary = _capture_doctor(args.base_url, name)

        # 6) Verification checklist (D-4 spec).
        af_present = af_artifact.get("af_present", False)
        af_size_positive = af_present and af_artifact.get("size_bytes", 0) > 0
        doctor_captured = bool(doctor_summary.get("captured"))
        required_ok = (
            af_present and af_size_positive and m_ok and bool(inventory)
            and doctor_captured and hashes_ok
        )
        verification = {
            "af_present": af_present,
            "af_size_positive": af_size_positive,
            "chat_export_present": chat_export is not None,   # optional, not required
            "manifest_copy_present": True,
            "vault_surface_inventory_collected": bool(inventory),
            "doctor_summary_captured": doctor_captured,
            "artifact_hashes_verified": hashes_ok,
            "snapshot_json_written_atomically": True,
            "overall": "ok" if required_ok else "incomplete",
        }

        record = {
            "schema_version": 1,
            "snapshot_id": snapshot_id,
            "entity_name": name,
            "purpose_profile": purpose,        # DECLARED
            "lifecycle_state": lifecycle_state,  # DERIVED locally from authoritative manifest
            "created_at": datetime.now(timezone.utc).isoformat(),
            "created_by": "steward",
            "reason_label": reason,
            "manifest_copy": manifest_copy,
            "af_artifact": af_artifact,
            "chat_export": chat_export,
            "vault_surface_inventory": inventory,
            "doctor_summary": doctor_summary,
            "verification": verification,
        }

        # 7) Atomic snapshot.json write INTO the staging dir (temp + os.replace).
        fd, tmp_name = tempfile.mkstemp(dir=str(stage_dir), prefix=".snapshot.", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(record, fh, indent=2, sort_keys=False)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, stage_dir / "snapshot.json")

        # 8) Re-check the abort-if-exists guard, then atomically rename the
        # whole staging dir into the final path (same parent -> atomic).
        if final_dir.exists():
            shutil.rmtree(stage_dir, ignore_errors=True)
            die(f"snapshot directory appeared during build; refusing to overwrite: {final_dir}")
        os.rename(stage_dir, final_dir)
    except Exception:
        shutil.rmtree(stage_dir, ignore_errors=True)
        raise

    # 9) Summary — snapshot_id, dir, verification only. No agent_id, no .af
    # contents, no manifest contents, no block values; .af shown by basename.
    print(f"snapshot_id:   {snapshot_id}")
    print(f"directory:     {final_dir}")
    print(f"purpose:       {purpose}    lifecycle_state: {lifecycle_state}")
    print(f"af:            {'present (' + af_artifact['stored_as'] + ')' if af_present else 'NONE (incomplete)'}")
    print(f"verification:  {verification['overall']}")
    for k, v in verification.items():
        if k != "overall":
            print(f"  - {k}: {v}")
    lease_hold.close()
    return 0


def entry() -> int:
    """OCT-04: an escaping exception ends in ONE bounded line, never a
    traceback — the snapshot and restore-point routes hand this stderr back
    (path- and id-filtered), so no raw line here either."""
    return error_surface.worker_entry(main, context=_ENTRY, raw_line=False)


if __name__ == "__main__":
    raise SystemExit(entry())
