#!/usr/bin/env python3
"""Sync the share packets (`Shared <Month>/claude/` and `Shared <Month>/gpt/`) to a
repo commit — SESSION_WRAPUP.md "Sync (incremental)" steps 1-4 as ONE command.

    python3 scripts/sync_packets.py                # dry run (the default): print the plan, write nothing
    python3 scripts/sync_packets.py --apply        # perform it

Stdlib only; needs `git`. Run it from the main checkout, where the (gitignored)
packets live, once the work has landed on `main`.

What it does, per packet
  1. Reads the packet's PACKET_INDEX.md for the snapshot HEAD it was last synced at
     (the `**Snapshot HEAD:** `xxxx`` line) and diffs that commit against HEAD
     (`git diff --name-status -M <snapshot>..HEAD`, renames included).
  2. Applies SESSION_WRAPUP's rules to what changed:
       - a packet file whose source changed and is still in scope is REFRESHED
         (replaced only if its bytes really differ — a file an earlier partial
         refresh already brought current is left alone);
       - a packet file whose source was deleted, moved to archive/ or became a
         never-copied class is REMOVED;
       - a same-basename move is followed (the packet file is refreshed from the
         new path); a rename that CHANGES the basename is a removal + a new file;
       - a NEW in-scope tracked file is ADDED to the claude packet, but only
         offered as a CURATION CALL for the gpt packet — gpt never gains a file
         automatically;
       - files that did not change are not touched (not even their mtime).
  3. Enforces the gpt ceiling: everything in the gpt folder counts (index and any
     hand-added overlay included); a result over 40 is REFUSED, over the 38 target
     is a warning.
  4. Regenerates each PACKET_INDEX.md (snapshot HEAD, date, honest file count, a
     sorted source map). The old index is copied to `<packets-dir>/_index_history/`
     first when it was hand-kept, because the new index drops its "Partial refresh"
     history lines (and that folder sits OUTSIDE the packets, so it never counts
     toward the 40).
  5. Prints a summary: per packet refreshed/added/removed/kept, the GPT count N/40,
     and the curation calls.

Safety properties (each pinned by probes/probe_sync_packets_units.py)
  - Dry run is the default and writes nothing at all.
  - Only TRACKED files at the target commit are copied, read from git's object
    store — never the working tree, so an uncommitted edit, a staged-but-uncommitted
    edit or an untracked file can never leak into a packet.
  - The never-copied list (below) wins over everything, including --add. A packet
    file that is, or has become, one of those classes is removed WITHOUT being opened.
  - Flat layout: a packet file is its source's basename. Two included files sharing
    a basename STOP the run and are named.
  - All or nothing: if any selected packet has a problem (collision, cap, missing
    or unreadable index) nothing is written, in either packet. `--packet` syncs one.
  - Writes are atomic per file and the index is written last, so an interrupted run
    leaves the old index (old snapshot HEAD) and a re-run converges. A hard kill can
    leave a `.<name>.sync-tmp` scratch file in a packet: the next run ignores it (never
    a member, never indexed, never counted) and `--apply` deletes it.
  - A refresh only ever replaces a packet file that IS some committed version of its
    source (a stale copy: the snapshot's bytes, or any version since). Bytes that never
    existed in git for that path — a hand edit, or a hand-added overlay that shares a
    repo file's name — are reported as DRIFT and never overwritten, whether or not the
    source changed in git; an unreadable file is treated the same. `--add <packet>:<path>`
    is the explicit way to take the repo's copy over yours. The index lists drifted
    files in their own section so it never claims they are byte-copies.

Never copied (hard — beats --add, and also purges a packet that holds one, unopened):
archive/ (any depth), the housekeeping working paper (any ROOT-level `*_WORK.md`, e.g.
the retired OCTOBER_READINESS_WORK.md — name each arc's working paper that way and it is never copied,
nothing to edit; `*_WORKING.md` is not a match), `.env*`, key/credential/sudoers files and
credential-named data files (only `*.example.*` is copied), `*.af`, real voice/pronunciation
configs (only `*.example.json`), transporter stations/exports/databases, logs/caches/.git/
.venv, the packets tree itself (`Shared <Month>/`) and website/. Symlinks and submodules
are not regular files and are skipped. A packet file is judged by its NAME alone first
(secrets etc.), then by its SOURCE's path (archive/, root-level working paper ...); a file
with no source is read as a root-level file, so a stray copy of the working paper goes too.

Declined (a judgement call, so softer — never added on its own, never purged, and an
explicit --add can override): generated HTML report pages (ALL-CAPS stem; the lowercase
UI pages are source) and backup/editor debris (`*.bak*`, `*.orig`, `*.rej`, `*~`).

"Newly in scope" (what claude adds / gpt offers): a file ADDED between the snapshot
and the target, not already in the packet, not never-copied. A file that merely
CHANGED but was never in the packet was left out on purpose and stays out (it is
listed so you can see it). Rename-aware: a file renamed from something that was
deliberately left out is not new.

Curation (gpt): approve one with `--add gpt:<repo path>`; make room with
`--drop gpt:<basename>`. The same flags work for claude (`--drop` is also how to veto
an automatic add). The cap is checked on the final result.

Exit codes: 0 plan ok / applied; 1 blocked or failed (nothing written); 2 usage.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import fnmatch
import hashlib
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Optional

REPO_ROOT = Path(__file__).resolve().parent.parent

DEFAULT_PACKETS_DIRNAME = "Shared July"     # month-named; override with --packets-dir
INDEX_NAME = "PACKET_INDEX.md"
HISTORY_DIRNAME = "_index_history"
GENERATED_MARK = "Generated by `scripts/sync_packets.py`"
TMP_SUFFIX = ".sync-tmp"                    # _atomic_write's scratch file is "." + target name + this


def is_tool_temp(name: str) -> bool:
    """This tool's own scratch file (`.<target>.sync-tmp`). Only a hard kill — SIGKILL, power loss —
    between the write and the rename can leave one in a packet. It is transient debris: never a
    member, never indexed, never counted, and `--apply` deletes it."""
    return len(name) > len(TMP_SUFFIX) + 1 and name.startswith(".") and name.endswith(TMP_SUFFIX)

# SESSION_WRAPUP's "the housekeeping working paper" = any root-level `*_WORK.md` (the October 2026
# arc's OCTOBER_READINESS_WORK.md was one; it is retired to archive/). Name each arc's working paper that way and it is never copied into
# a packet — there is nothing to edit here. (`*_WORKING.md` is NOT a match: MODEL_GEAR_SHIFTER_WORKING.md
# is a design record that belongs in the packets.)
HOUSEKEEPING_GLOB = "*_WORK.md"

GPT_HARD_CAP = 40       # counts EVERYTHING in the folder, no exemptions (SESSION_WRAPUP)
GPT_TARGET = 38         # standing target: the Steward keeps headroom to add a file or two


@dataclass(frozen=True)
class PacketPolicy:
    name: str
    auto_add: bool                       # claude: yes; gpt: curation calls only
    hard_cap: Optional[int] = None
    target: Optional[int] = None


POLICIES = (
    PacketPolicy("claude", auto_add=True),
    PacketPolicy("gpt", auto_add=False, hard_cap=GPT_HARD_CAP, target=GPT_TARGET),
)


class SyncError(Exception):
    """A refusal or failure with a message meant for a human."""


# ── the never-copied list ────────────────────────────────────────────────────

_CACHE_DIRS = frozenset({"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
                         ".cache", "node_modules"})
_KEY_EXTS = frozenset({".pem", ".key", ".p12", ".pfx", ".jks", ".keystore", ".gpg"})
_KEY_NAMES = frozenset({".netrc", ".npmrc", ".pypirc", ".htpasswd", ".pgpass", ".git-credentials"})
_KEY_PREFIXES = ("id_rsa", "id_dsa", "id_ecdsa", "id_ed25519")
_DATA_EXTS = frozenset({".json", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".txt", ".env"})
_CONFIG_EXTS = frozenset({".json", ".yaml", ".yml", ".toml", ".ini", ".cfg"})
_CRED_WORD = re.compile(r"token|secret|credential|password|passwd|api[_-]?key|private[_-]?key")
_DB_EXTS = frozenset({".db", ".sqlite", ".sqlite3", ".db-wal", ".db-shm", ".db-journal",
                      ".mdb", ".pgdump", ".dump"})
_EXPORT_NAMES = frozenset({"test_import.json", "conversations.json"})   # a real move-in export


def _is_example(low: str) -> bool:
    return (".example." in low or ".sample." in low or ".template." in low
            or low.endswith((".example", ".sample", ".template")))


def name_reason(name: str) -> Optional[str]:
    """The never-copied classes a file NAME alone can condemn — secrets, *.af, real voice config,
    databases, logs/caches, the reserved index name. Safe to ask of a packet file whose repo path is
    unknown, and pure: nothing is opened."""
    low = name.lower()
    ext = os.path.splitext(low)[1]

    # secrets
    if low.startswith(".env") or low.endswith(".env"):
        return ".env* file (secrets)"
    if low in _KEY_NAMES or low.startswith(_KEY_PREFIXES):
        return "key or credential file (secret)"
    if ext in _KEY_EXTS:
        return "private key / certificate-store file (secret)"
    if "sudoers" in low:
        return "sudoers (secret; Grant's alone)"
    if ext in _DATA_EXTS and _CRED_WORD.search(low) and not _is_example(low):
        return "credential-like data file (only *.example.* is copied)"
    if low.endswith(".af"):
        return "*.af agent file"
    if ext in _CONFIG_EXTS and ("voice" in low or "pronunciation" in low) and not _is_example(low):
        return "real voice/pronunciation config (only *.example.json is copied)"

    # transporter exports / databases
    if low in _EXPORT_NAMES:
        return "a move-in export file"
    if ext in _DB_EXTS:
        return "database file"

    # logs / caches
    if ext == ".log":
        return "log file"
    if ext in (".pyc", ".pyo"):
        return "compiled-python cache file"
    if low == ".ds_store":
        return "OS cache file"

    if name == INDEX_NAME:
        return "reserved name: the generated index"
    return None


def excluded_reason(path: str, packets_rel: Optional[str] = None) -> Optional[str]:
    """None if `path` (repo-relative, posix) may go into a packet; otherwise the reason it never does:
    the folders it sits in (the packets tree, .git/.venv/caches, archive/, website/, transporter
    stations and exports, logs/), the ROOT-level housekeeping working paper, then whatever its name
    alone condemns (name_reason). Pure: looks at the path only, never opens anything."""
    parts = PurePosixPath(path).parts
    if not parts:
        return "empty path"
    name = parts[-1]
    comps = [c.lower() for c in parts]
    dirs = comps[:-1]

    # the packets tree itself (Shared <Month>/ at any depth, or wherever --packets-dir points)
    if packets_rel:
        rel = packets_rel.strip("/")
        if rel and (path == rel or path.startswith(rel + "/")):
            return "the share-packets folder itself"
    if any(d.startswith("shared ") for d in dirs):
        return "the share-packets folder itself (Shared <Month>/)"

    if ".git" in comps:
        return ".git (version-control internals)"
    if ".venv" in comps or "venv" in comps:
        return ".venv (virtual environment)"
    if any(d in _CACHE_DIRS for d in dirs):
        return "cache / dependency folder"
    if "archive" in dirs:
        return "archive/ (retired work is never copied)"
    if dirs and dirs[0] == "website":
        return "website/ (the public site, not source)"
    # the housekeeping working paper: ROOT level only (a `_WORK.md` below the root is ordinary source/docs)
    if len(parts) == 1 and fnmatch.fnmatchcase(name, HOUSEKEEPING_GLOB):
        return "the housekeeping working paper (a root-level *_WORK.md)"

    if any("sudoers" in c for c in dirs):
        return "sudoers (secret; Grant's alone)"
    if "stations" in dirs:
        return "transporter stations (real move-in data)"
    if comps[0] == "transporter" and "exports" in dirs[1:]:
        return "transporter exports (real move-in data)"
    if "logs" in dirs or "log" in dirs:
        return "log folder"

    return name_reason(name)


_DEBRIS_RE = re.compile(r"\.(bak|orig|rej|swp)([-_.][^/]*)?$")


def declined_reason(path: str) -> Optional[str]:
    """Judgement-call exclusions: files the tool will not ADD on its own, but which are not
    on the hard never-copied list — so an explicit `--add` can still approve one, and a file
    already in a packet is never purged for matching. Both are name heuristics.

      - generated HTML report pages (ALL-CAPS stem): "Full reader HTML pages remain in the
        repository" (the packet indexes); the lowercase UI pages (index.html,
        being-manager.html ...) are source and pass.
      - backup / editor debris (`x.py.bak-2026...`, `*.orig`, `*.rej`, `*~`): a stale copy of
        a file the repo already carries, not source.
    """
    name = PurePosixPath(path).name
    low = name.lower()
    if low.endswith((".html", ".htm")):
        stem = os.path.splitext(name)[0]
        if any(c.isalpha() for c in stem) and stem == stem.upper():
            return "generated HTML report (ALL-CAPS name; reader pages stay in the repo)"
    if _DEBRIS_RE.search(low) or low.endswith("~"):
        return "backup / editor debris (not a source file)"
    return None


# ── the packet index ─────────────────────────────────────────────────────────

_SNAP_RE = re.compile(r"^\*\*Snapshot HEAD:\*\*[ \t]*`?([0-9A-Fa-f]{4,64})`?", re.M)
_ROW_RE = re.compile(r"^\|[ \t]*`([^`|]+)`[ \t]*\|[ \t]*`([^`|]+)`[ \t]*\|[ \t]*$")


@dataclass
class IndexInfo:
    snapshot: Optional[str]
    rows: dict[str, str]


def parse_index(text: str) -> IndexInfo:
    """The snapshot HEAD (the `**Snapshot HEAD:**` line only — the prose around it
    mentions other hashes) and the source map (packet basename -> repo path)."""
    m = _SNAP_RE.search(text)
    rows: dict[str, str] = {}
    for line in text.splitlines():
        mm = _ROW_RE.match(line.rstrip())
        if mm:
            rows.setdefault(mm.group(1), mm.group(2))
    return IndexInfo(m.group(1) if m else None, rows)


# ── git (read-only) ──────────────────────────────────────────────────────────

_GIT_LOCATION_VARS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_PREFIX")


def _git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _GIT_LOCATION_VARS}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    return env


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    try:
        proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                              env=_git_env(), check=False)
    except FileNotFoundError as exc:
        raise SyncError("git is not installed or not on PATH") from exc
    if check and proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace").strip()
        raise SyncError(f"`git {' '.join(args[:3])}` failed in {repo}: {err or 'no message'}")
    return proc


def resolve_commit(repo: Path, rev: str) -> str:
    proc = _git(repo, "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}", check=False)
    out = proc.stdout.decode().strip()
    if proc.returncode != 0 or not out:
        raise SyncError(f"`{rev}` is not a commit in {repo}")
    return out


def short_hash(repo: Path, full: str) -> str:
    return _git(repo, "rev-parse", "--short", full).stdout.decode().strip()


def object_algo(repo: Path) -> str:
    proc = _git(repo, "rev-parse", "--show-object-format", check=False)
    out = proc.stdout.decode().strip()
    return out if out in ("sha1", "sha256") else "sha1"


@dataclass(frozen=True)
class TreeEntry:
    mode: str
    sha: str

    @property
    def regular(self) -> bool:
        return self.mode in ("100644", "100755")


def list_tree(repo: Path, rev: str) -> dict[str, TreeEntry]:
    out = _git(repo, "ls-tree", "-r", "-z", "--full-tree", rev).stdout
    tree: dict[str, TreeEntry] = {}
    for rec in out.split(b"\0"):
        if not rec:
            continue
        meta, _, path = rec.partition(b"\t")
        mode, _kind, sha = meta.decode().split(" ")
        tree[os.fsdecode(path)] = TreeEntry(mode, sha)
    return tree


@dataclass(frozen=True)
class Change:
    status: str                  # A M D T R
    path: str                    # the path at the target commit (the NEW path for a rename)
    old_path: Optional[str] = None


def diff_changes(repo: Path, base: str, head: str) -> list[Change]:
    out = _git(repo, "diff", "--name-status", "-M", "-z", "--no-color", f"{base}..{head}").stdout
    toks = out.split(b"\0")
    changes: list[Change] = []
    i = 0
    while i < len(toks) and toks[i]:
        status = toks[i].decode()
        i += 1
        if status[0] in "RC":
            old, new = os.fsdecode(toks[i]), os.fsdecode(toks[i + 1])
            i += 2
            changes.append(Change("R" if status[0] == "R" else "A", new, old if status[0] == "R" else None))
        else:
            changes.append(Change(status[0], os.fsdecode(toks[i])))
            i += 1
    return changes


def blob_bytes(repo: Path, sha: str) -> bytes:
    return _git(repo, "cat-file", "blob", sha).stdout


def blob_size(repo: Path, sha: str) -> int:
    return int(_git(repo, "cat-file", "-s", sha).stdout.decode().strip())


def git_blob_sha(data: bytes, algo: str) -> str:
    """The object id git would give these bytes — lets a packet file be compared with
    HEAD's blob without reading the blob."""
    h = hashlib.new(algo, usedforsecurity=False)
    h.update(b"blob %d\0" % len(data))
    h.update(data)
    return h.hexdigest()


def uncommitted_warning(repo: Path) -> Optional[str]:
    """Packets hold COMMITTED files only. Tracked files with uncommitted edits (and untracked
    files) are invisible to them — say so, because 'the packets look stale' is usually
    'the change was never committed'. Read-only (no optional locks, so no index refresh)."""
    proc = _git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=normal", check=False)
    if proc.returncode != 0:
        return None
    modified: list[str] = []
    untracked: list[str] = []
    toks = proc.stdout.split(b"\0")
    i = 0
    while i < len(toks) and toks[i]:
        xy, path = toks[i][:2].decode(), os.fsdecode(toks[i][3:])
        i += 1
        if "R" in xy or "C" in xy:
            i += 1                                   # a rename/copy carries its origin as the next token
        (untracked if xy == "??" else modified).append(path)
    if not modified and not untracked:
        return None

    def brief(paths: list[str]) -> str:
        return ", ".join(paths[:5]) + (f", … +{len(paths) - 5} more" if len(paths) > 5 else "")
    parts = []
    if modified:
        parts.append(f"{len(modified)} tracked file(s) with uncommitted changes ({brief(modified)})")
    if untracked:
        parts.append(f"{len(untracked)} untracked file(s) ({brief(untracked)})")
    return ("uncommitted work is NOT in the packets (they hold committed files only): "
            + "; ".join(parts) + ". Commit first if it should be there.")


def unlanded_warning(repo: Path, head_full: str, head_short: str) -> Optional[str]:
    """A packet synced from a commit `main` does not contain would carry unlanded work."""
    main = _git(repo, "rev-parse", "--verify", "--quiet", "refs/heads/main^{commit}", check=False)
    if main.returncode != 0:
        return None
    main_full = main.stdout.decode().strip()
    anc = _git(repo, "merge-base", "--is-ancestor", head_full, main_full, check=False)
    if anc.returncode == 1:
        return (f"{head_short} is not contained in `main` — a packet synced from it would carry "
                f"work that has not landed. Sync from landed commits (main), or pass --head main.")
    return None


# ── the plan ─────────────────────────────────────────────────────────────────

@dataclass
class Act:
    name: str                       # basename in the packet
    source: Optional[str]           # repo path
    why: str = ""
    size: Optional[int] = None


@dataclass
class Curation:
    path: str
    name: str
    size: int
    note: str = ""


@dataclass
class Member:
    name: str
    source: Optional[str]           # repo path, or None (untraced)
    how: str                        # map | adopted | untraced | excluded


@dataclass
class PacketPlan:
    policy: PacketPolicy
    folder: Path
    snapshot: str = ""
    snapshot_full: str = ""
    commits: int = 0
    changed_in_git: int = 0
    old_index_text: str = ""
    refresh: list[Act] = field(default_factory=list)
    already_current: list[Act] = field(default_factory=list)
    moved: list[Act] = field(default_factory=list)
    add: list[Act] = field(default_factory=list)
    remove: list[Act] = field(default_factory=list)
    kept: list[str] = field(default_factory=list)
    curation: list[Curation] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)
    left_out: list[tuple[str, str]] = field(default_factory=list)
    drift: list[str] = field(default_factory=list)
    drift_why: dict[str, str] = field(default_factory=dict)
    untraced: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    final: dict[str, Optional[str]] = field(default_factory=dict)   # basename -> repo path
    final_count: int = 0
    nested: int = 0
    debris: list[str] = field(default_factory=list)       # leftover temp files: ignored by the plan, deleted by --apply


@dataclass
class Context:
    repo: Path
    head_full: str
    head_short: str
    tree: dict[str, TreeEntry]
    packets_dir: Path
    packets_rel: Optional[str]
    algo: str
    date: str
    by_basename: dict[str, list[str]]       # in-scope regular tracked files, by basename
    trees: dict[str, dict[str, TreeEntry]] = field(default_factory=dict)    # cache: tree of other commits


def tree_at(ctx: Context, commit_full: str) -> dict[str, TreeEntry]:
    if commit_full == ctx.head_full:
        return ctx.tree
    if commit_full not in ctx.trees:
        ctx.trees[commit_full] = list_tree(ctx.repo, commit_full)
    return ctx.trees[commit_full]


def path_versions(ctx: Context, snapshot_full: str, paths: set[str]) -> dict[str, set[str]]:
    """Every blob each path has held from the snapshot up to the target: the snapshot's own blob plus
    the new blob of each commit in snapshot..target that touched the path. A packet file whose bytes
    are one of these is a (possibly stale) copy of that file — safe to replace with a newer one.
    Bytes that were never any of them are a hand edit."""
    out: dict[str, set[str]] = {p: set() for p in paths}
    if not paths:
        return out
    snap = tree_at(ctx, snapshot_full)
    for p in paths:
        entry = snap.get(p)
        if entry is not None and entry.regular:
            out[p].add(entry.sha)
    raw = _git(ctx.repo, "--literal-pathspecs", "log", "--raw", "-z", "--no-abbrev", "--no-renames",
               "--full-history", "--format=", f"{snapshot_full}..{ctx.head_full}", "--", *sorted(paths)).stdout
    toks = raw.split(b"\0")
    i = 0
    while i < len(toks):
        if toks[i].startswith(b":") and i + 1 < len(toks):
            fields = toks[i].split()                       # :oldmode newmode oldsha newsha status
            path = os.fsdecode(toks[i + 1])
            new = fields[3].decode() if len(fields) >= 4 else ""
            if path in out and new and set(new) != {"0"}:
                out[path].add(new)
            i += 2
        else:
            i += 1
    return out


def make_context(repo: Path, head_rev: str, packets_dir: Path, date: str) -> Context:
    head_full = resolve_commit(repo, head_rev)
    tree = list_tree(repo, head_full)
    try:
        packets_rel: Optional[str] = packets_dir.resolve().relative_to(repo.resolve()).as_posix()
    except ValueError:
        packets_rel = None
    by_basename: dict[str, list[str]] = {}
    for path, entry in tree.items():
        if entry.regular and excluded_reason(path, packets_rel) is None:
            by_basename.setdefault(PurePosixPath(path).name, []).append(path)
    return Context(repo=repo, head_full=head_full, head_short=short_hash(repo, head_full),
                   tree=tree, packets_dir=packets_dir, packets_rel=packets_rel,
                   algo=object_algo(repo), date=date, by_basename=by_basename)


@dataclass
class FolderScan:
    files: dict[str, Path]
    nested: int
    subdirs: list[str]
    debris: list[str] = field(default_factory=list)      # this tool's own leftover temp files


def scan_folder(folder: Path) -> FolderScan:
    """Everything in the packet folder, dotfiles included (the cap counts EVERYTHING) — except this
    tool's own interrupted-write debris, which is reported separately and is never a member."""
    files: dict[str, Path] = {}
    subdirs: list[str] = []
    debris: list[str] = []
    nested = 0
    with os.scandir(folder) as it:
        entries = sorted(it, key=lambda e: e.name)
    for entry in entries:
        if entry.is_dir(follow_symlinks=False):
            subdirs.append(entry.name)
            for _dp, _dn, fns in os.walk(entry.path):
                nested += len(fns)
        elif is_tool_temp(entry.name):
            debris.append(entry.name)
        elif entry.name != INDEX_NAME:
            files[entry.name] = Path(entry.path)
    return FolderScan(files, nested, subdirs, debris)


def _file_sha(path: Path, algo: str) -> Optional[str]:
    try:
        return git_blob_sha(path.read_bytes(), algo)
    except OSError:
        return None


def _base(path: str) -> str:
    return PurePosixPath(path).name


def build_plan(ctx: Context, policy: PacketPolicy, add_req: list[str], drop_req: list[str]) -> PacketPlan:
    plan = PacketPlan(policy=policy, folder=ctx.packets_dir / policy.name)
    folder = plan.folder
    tag = policy.name
    if not folder.is_dir():
        plan.problems.append(f"{tag}: the packet folder {folder} does not exist")
        return plan
    try:
        plan.old_index_text = (folder / INDEX_NAME).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        plan.problems.append(
            f"{tag}: cannot read {INDEX_NAME} in {folder} ({type(exc).__name__}) — without it there "
            f"is no recorded snapshot HEAD to diff against")
        return plan
    info = parse_index(plan.old_index_text)
    if not info.snapshot:
        plan.problems.append(
            f"{tag}: {INDEX_NAME} has no `**Snapshot HEAD:** `xxxx`` line — cannot tell which commit "
            f"this packet was synced at")
        return plan
    try:
        plan.snapshot_full = resolve_commit(ctx.repo, info.snapshot)
    except SyncError:
        plan.problems.append(
            f"{tag}: the snapshot HEAD `{info.snapshot}` recorded in {INDEX_NAME} is not a commit in this repository")
        return plan
    plan.snapshot = short_hash(ctx.repo, plan.snapshot_full)
    plan.commits = int(_git(ctx.repo, "rev-list", "--count",
                            f"{plan.snapshot_full}..{ctx.head_full}").stdout.decode().strip() or 0)
    if plan.snapshot_full != ctx.head_full:
        if _git(ctx.repo, "merge-base", "--is-ancestor", ctx.head_full, plan.snapshot_full,
                check=False).returncode == 0:
            plan.notes.append(f"{tag}: the target {ctx.head_short} is OLDER than the packet's snapshot "
                              f"{plan.snapshot} — this rolls the packet backwards (files added since "
                              f"{ctx.head_short} will be removed)")
        elif _git(ctx.repo, "merge-base", "--is-ancestor", plan.snapshot_full, ctx.head_full,
                  check=False).returncode != 0:
            plan.notes.append(f"{tag}: {plan.snapshot} and {ctx.head_short} are on diverged histories; "
                              f"the plan compares their trees")

    tree = ctx.tree
    rel = ctx.packets_rel
    changes = diff_changes(ctx.repo, plan.snapshot_full, ctx.head_full)
    plan.changed_in_git = len(changes)
    added: dict[str, Optional[str]] = {}          # new path -> the path it was renamed from, or None
    modified: set[str] = set()
    renamed_to: dict[str, str] = {}
    for ch in changes:
        if ch.status == "A":
            added[ch.path] = None
        elif ch.status == "R" and ch.old_path is not None:
            added[ch.path] = ch.old_path
            renamed_to[ch.old_path] = ch.path
        elif ch.status in ("M", "T"):
            modified.add(ch.path)

    scan = scan_folder(folder)
    plan.nested = scan.nested
    plan.debris = scan.debris
    if scan.debris:
        plan.notes.append(f"{tag}: leftover temp file(s) from an interrupted run, ignored (not counted, not "
                          f"indexed): {', '.join(scan.debris)} — --apply deletes them")
    if scan.subdirs:
        plan.notes.append(f"{tag}: the packet is meant to be flat but holds sub-folders "
                          f"({', '.join(scan.subdirs)}); left alone, their {scan.nested} files count toward the total")

    # ---- who is in the packet, and where did each file come from ----------------
    members: dict[str, Member] = {}
    removed: dict[str, str] = {}
    for name in sorted(scan.files):
        why = name_reason(name)       # what the NAME alone condemns (secrets, *.af ...): never opened
        if why:
            removed[name] = f"never-copied class ({why}); removed without being opened"
            members[name] = Member(name, None, "excluded")
            continue
        row = info.rows.get(name)
        if row and _base(row) == name:
            members[name] = Member(name, row, "map")        # its SOURCE's path is judged below
            continue
        cands = ctx.by_basename.get(name, [])
        if len(cands) == 1:
            members[name] = Member(name, cands[0], "adopted")
        else:
            # No source to judge it by: read the bare name as a root-level file (so a stray copy of the
            # housekeeping working paper goes), never opened. A file WITH a source (above) is judged by
            # that path instead — a `_WORK.md` below the root is ordinary.
            why = excluded_reason(name, rel)
            if why:
                removed[name] = f"never-copied class ({why}); removed without being opened"
                members[name] = Member(name, None, "excluded")
                continue
            members[name] = Member(name, None, "untraced")
            if len(cands) > 1:
                plan.notes.append(f"{tag}: {name} has no source-map row and {len(cands)} tracked files "
                                  f"share that name ({', '.join(cands)}); kept as found, source unknown")

    member_sources = {m.source for n, m in members.items() if m.source and n not in removed}

    # ---- new files since the snapshot -------------------------------------------
    candidates: list[str] = []
    for p in sorted(added):
        entry = tree.get(p)
        if entry is None:
            continue
        if not entry.regular:
            plan.skipped.append((p, "not a regular file (symlink or submodule)"))
            continue
        why = excluded_reason(p, rel)
        if why:
            plan.skipped.append((p, why))
            continue
        if p in member_sources:
            continue                                   # already in the packet
        why = declined_reason(p)
        if why:
            plan.skipped.append((p, f"declined: {why}"))
            continue
        old = added[p]
        if old is not None and old not in member_sources and excluded_reason(old, rel) is None:
            plan.left_out.append((p, f"renamed from {old}, which was never in this packet"))
            continue
        candidates.append(p)

    # ---- members whose source moved, vanished or became excluded ------------------
    moved: dict[str, str] = {}
    for name, m in members.items():
        if name in removed or m.source is None:
            continue
        src = m.source
        entry = tree.get(src)
        if entry is not None and entry.regular:
            why = excluded_reason(src, rel)
            if why:
                removed[name] = f"its source {src} is now excluded ({why})"
            continue
        new = renamed_to.get(src)
        if (new is not None and _base(new) == name and new in tree and tree[new].regular
                and excluded_reason(new, rel) is None):
            moved[name] = new
            if new in candidates:
                candidates.remove(new)
            continue
        if new is None:
            # Deleted outright. Even if a new file elsewhere carries the same name (a move that git
            # did not pair as a rename, e.g. a big edit) it is NOT assumed to be the same file: the
            # old one goes, and the new one is an add (claude) / a curation call (gpt), annotated below.
            removed[name] = ("its source was deleted in git" if src not in tree
                             else f"its source {src} is no longer a regular file")
        else:
            ex = excluded_reason(new, rel)
            removed[name] = (f"renamed to {new}, which is excluded ({ex})" if ex
                             else f"renamed to {new} (a different file name — see the new-file list)")

    # ---- classify every member ----------------------------------------------------
    final: dict[str, Optional[str]] = {}
    facts: dict[str, tuple[Member, str, str, Optional[str], bool]] = {}   # member, source, HEAD sha, packet sha, git-flagged
    for name in sorted(members):
        m = members[name]
        if name in removed:
            plan.remove.append(Act(name, m.source, removed[name]))
            continue
        if m.source is None:
            plan.kept.append(name)
            plan.untraced.append(name)
            final[name] = None
            continue
        src = moved.get(name, m.source)
        have = _file_sha(scan.files[name], ctx.algo)
        flagged = name in moved or src in modified or src in added
        facts[name] = (m, src, tree[src].sha, have, flagged)
        final[name] = src
    # A refresh may replace a packet file only if that file IS some committed version of its source (a
    # stale copy). Bytes that never existed in git for that path are a hand edit — kept as found, DRIFT —
    # whether or not the source also changed in git (when it did, a plain refresh would erase the edit).
    check_paths = {p for (m, src, head_sha, have, flagged) in facts.values()
                   if flagged and have != head_sha for p in (m.source, src) if p}
    versions = path_versions(ctx, plan.snapshot_full, check_paths)
    for name, (m, src, head_sha, have, flagged) in facts.items():
        if name in moved:
            plan.moved.append(Act(name, src, f"moved from {m.source}"))
        if have == head_sha:
            if flagged:
                plan.already_current.append(Act(name, src))
            plan.kept.append(name)
            continue
        if have is None:
            why = "could not be read, so it cannot be judged"
        elif not flagged:
            why = f"differs from the committed {src}, which git shows unchanged since {plan.snapshot}"
        elif have in versions.get(m.source, set()) | versions.get(src, set()):
            plan.refresh.append(Act(name, src, f"moved from {m.source}" if name in moved
                                    else ("added in git" if src in added else "changed in git")))
            continue
        else:
            why = f"its source {src} changed in git, but this copy matches no committed version of it"
        plan.drift.append(name)
        plan.drift_why[name] = why
        plan.kept.append(name)

    # ---- new files: claude takes them, gpt gets curation calls --------------------
    for p in candidates:
        name = _base(p)
        size = blob_size(ctx.repo, tree[p].sha)
        old = added.get(p)
        note = f"renamed from {old}" if old else ""
        if name in removed and not note:
            note = f"same file name as the `{name}` being removed from this packet — probably a move git did not pair"
        if policy.auto_add:
            plan.add.append(Act(name, p, note, size))
        else:
            plan.curation.append(Curation(p, name, size, note))

    # ---- explicit approvals (--add) -----------------------------------------------
    for req in add_req:
        p = PurePosixPath(req.strip()).as_posix()       # drops a leading "./" but keeps dotfiles (.gitignore)
        entry = tree.get(p)
        if entry is None or not entry.regular:
            plan.problems.append(f"{tag}: --add {p}: not a tracked regular file at {ctx.head_short}")
            continue
        why = excluded_reason(p, rel)
        if why:
            plan.problems.append(f"{tag}: --add {p}: never copied ({why})")
            continue
        if p in {s for s in final.values() if s}:
            name = _base(p)
            if name in plan.drift and final.get(name) == p:       # explicit approval: the repo's copy wins
                plan.drift = [n for n in plan.drift if n != name]
                plan.kept = [n for n in plan.kept if n != name]
                plan.refresh.append(Act(name, p, "approved with --add: replaces the differing packet copy"))
            else:
                plan.notes.append(f"{tag}: --add {p}: already in the packet")
            continue
        plan.curation = [c for c in plan.curation if c.path != p]
        if not any(a.source == p for a in plan.add):
            plan.add.append(Act(_base(p), p, "approved with --add", blob_size(ctx.repo, entry.sha)))

    # ---- explicit vetoes / swaps (--drop) -----------------------------------------
    for name in drop_req:
        hit = False
        if name in removed:
            plan.notes.append(f"{tag}: --drop {name}: already being removed")
            continue
        if name in final:
            src = final.pop(name)
            plan.refresh = [a for a in plan.refresh if a.name != name]
            plan.already_current = [a for a in plan.already_current if a.name != name]
            plan.moved = [a for a in plan.moved if a.name != name]
            plan.kept = [n for n in plan.kept if n != name]
            plan.untraced = [n for n in plan.untraced if n != name]
            plan.drift = [n for n in plan.drift if n != name]
            plan.remove.append(Act(name, src, "dropped with --drop"))
            hit = True
        before = len(plan.add)
        plan.add = [a for a in plan.add if a.name != name]
        hit = hit or len(plan.add) != before
        if not hit:
            plan.problems.append(f"{tag}: --drop {name}: nothing with that name is in the packet or in this run's adds")

    # ---- changed in git but never in this packet (informational) ------------------
    sources_now = {s for s in final.values() if s} | {a.source for a in plan.add if a.source}
    for p in sorted(modified):
        entry = tree.get(p)
        if entry is None or not entry.regular or excluded_reason(p, rel) or p in sources_now:
            continue
        plan.left_out.append((p, ""))

    # ---- flat layout: one basename, one file --------------------------------------
    sources: dict[str, list[str]] = {}
    for name, src in final.items():
        sources.setdefault(name, []).append(src or "(a file already in the packet that has no source in the repo)")
    for a in plan.add:
        sources.setdefault(a.name, []).append(a.source or "?")
        final[a.name] = a.source
    for name, srcs in sorted(sources.items()):
        if len(set(srcs)) > 1:
            plan.problems.append(
                f"{tag}: basename collision — `{name}` would come from " + " AND ".join(f"`{s}`" for s in srcs)
                + ". The packets are flat (basename only), so only one can be included: rename one in the repo, "
                  f"or run with `--drop {tag}:{name}` to keep both out.")
    for c in plan.curation:
        if c.name in final:
            c.note = (c.note + "; " if c.note else "") + f"its file name collides with `{final[c.name] or c.name}` already in the packet"

    # ---- the cap ------------------------------------------------------------------
    plan.final = final
    plan.final_count = len(set(final) | {INDEX_NAME}) + scan.nested
    if policy.hard_cap is not None and plan.final_count > policy.hard_cap:
        plan.problems.append(
            f"{tag}: the result would hold {plan.final_count} files — over the hard cap of {policy.hard_cap} "
            f"(everything in the folder counts, index included). --apply refuses. Cut files by hand or swap with "
            f"`--drop {tag}:<basename>` (and `--add {tag}:<path>` for what you want instead).")
    elif policy.target is not None and plan.final_count > policy.target:
        plan.notes.append(
            f"{tag}: {plan.final_count} files — within the hard cap of {policy.hard_cap} but above the target "
            f"of {policy.target} (the Steward's add-a-file headroom is gone)")
    return plan


# ── rendering ────────────────────────────────────────────────────────────────

def _kb(n: Optional[int]) -> str:
    return "" if n is None else f"  ({n / 1024:.1f} KB)"


def _cut(items: list, limit: int = 25) -> tuple[list, int]:
    return items[:limit], max(0, len(items) - limit)


def render_index(ctx: Context, plan: PacketPlan) -> str:
    pol = plan.policy
    rows = sorted(plan.final.items(), key=lambda kv: (kv[0].lower(), kv[0]))
    if pol.hard_cap is not None:
        count = f"{plan.final_count} / {pol.hard_cap} (including this index; target ≤{pol.target})"
    else:
        count = f"{plan.final_count} (including this index)"
    lines = [
        f"# PACKET_INDEX — {pol.name} ({ctx.date})",
        "",
        f"> {GENERATED_MARK} — it replaces the hand-kept \"Partial refresh\" history lines of earlier "
        f"indexes; the snapshot below is a full sync.",
        "",
        f"**Snapshot HEAD:** `{ctx.head_short}`",
        f"**Source commit:** `{ctx.head_full}`",
        f"**Date:** {ctx.date}",
        f"**File count:** {count}",
        "",
        "Flat, curated source snapshot. The canonical repository is the source of truth.",
        "Files come from the recorded commit, not uncommitted runtime or private data.",
        "Private being data, credentials, logs, raw reviewer traces, archive/, website/ and generated "
        "HTML reports are excluded.",
        "`index.html`, when included, is the root Lounge UI. The separate website/index.html is excluded.",
        "",
        "## Source map",
        "",
        "| Packet file | Canonical repository path |",
        "|---|---|",
    ]
    for name, src in rows:
        lines.append(f"| `{name}` | `{src}` |" if src else
                     f"| `{name}` | *(no source in the repo — kept as found)* |")
    if plan.drift:
        lines += ["", "## Not byte-identical to the committed copy", "",
                  "These packet files match no committed version of their source (hand-edited, or hand-added): "
                  "the sync keeps them as found and does not overwrite them.", ""]
        lines += [f"- `{n}`" for n in sorted(plan.drift, key=lambda n: (n.lower(), n))]
    return "\n".join(lines) + "\n"


def render_section(ctx: Context, plan: PacketPlan) -> list[str]:
    pol = plan.policy
    out: list[str] = []
    out.append("")
    if not plan.snapshot:
        out.append(f"── {pol.name} ──")
        for p in plan.problems:
            out.append(f"  PROBLEM: {p}")
        return out
    out.append(f"── {pol.name} ──  synced at {plan.snapshot}  →  {ctx.head_short}   "
               f"({plan.commits} commits; git reports {plan.changed_in_git} changed files)")

    def block(title: str, items: list, line, limit: int = 25) -> None:
        if not items:
            return
        shown, more = _cut(items, limit)
        out.append(f"  {title} ({len(items)}):")
        out.extend(line(i) for i in shown)
        if more:
            out.append(f"      … and {more} more")

    block("REFRESH — changed in git, the packet copy is replaced", plan.refresh,
          lambda a: f"      ~ {a.name}   <-  {a.source}   [{a.why}]")
    block("already current — changed in git, but the packet already has this version (partial refresh)",
          plan.already_current, lambda a: f"      = {a.name}", limit=12)
    block("moved — same file name, new location (the index will point at the new path)", plan.moved,
          lambda a: f"      > {a.name}   {a.why}  →  {a.source}")
    verb = "ADD — new in-scope files, automatic for this packet" if pol.auto_add else "ADD — approved with --add"
    block(verb, plan.add,
          lambda a: f"      + {a.name}   <-  {a.source}{_kb(a.size)}" + (f"   [{a.why}]" if a.why else ""))
    block("REMOVE", plan.remove, lambda a: f"      - {a.name}   [{a.why}]")
    out.append(f"  kept untouched: {len(plan.kept)}")
    if plan.curation:
        after = plan.final_count + 1
        out.append(f"  CURATION CALLS — new in-scope files this packet does NOT take automatically ({len(plan.curation)}).")
        out.append(f"      Adding one makes {after}/{pol.hard_cap}"
                   + (f" (above the target of {pol.target})" if pol.target and after > pol.target else "")
                   + f"; approve with --add {pol.name}:<path>, make room with --drop {pol.name}:<basename>.")
        out.append(f"      A call not approved in this run is not offered again (the snapshot HEAD moves to {ctx.head_short}).")
        shown, more = _cut(plan.curation)
        for c in shown:
            out.append(f"      ? {c.path}{_kb(c.size)}" + (f"   [{c.note}]" if c.note else ""))
        if more:
            out.append(f"      … and {more} more")
    block("not copied — new files the never-copied list excludes (or the tool declines)", plan.skipped,
          lambda s: f"      x {s[0]}   [{s[1]}]")
    block("changed in git but never in this packet — left out on purpose, no action", plan.left_out,
          lambda s: f"      · {s[0]}" + (f"   [{s[1]}]" if s[1] else ""))
    if plan.drift:
        out.append(f"  DRIFT ({len(plan.drift)}): these packet files are not byte-copies of any committed version of "
                   f"their source (a hand edit, or a hand-added overlay that shares a repo file's name) — kept as "
                   f"found, NOT overwritten:")
        out.extend(f"      ! {n}   <-  {plan.final.get(n)}   [{plan.drift_why.get(n, '')}]" for n in plan.drift)
        out.append(f"      To take the repo's copy instead of yours: --add {pol.name}:<that source path> "
                   f"(it replaces your copy).")
    if plan.untraced:
        out.append(f"  not traced to a tracked file ({len(plan.untraced)}), kept as found: " + ", ".join(plan.untraced))
    for n in plan.notes:
        out.append(f"  NOTE: {n}")
    for p in plan.problems:
        out.append(f"  PROBLEM: {p}")
    count = f"{plan.final_count}/{pol.hard_cap}" if pol.hard_cap else str(plan.final_count)
    out.append(f"  after the sync: {count} files in the folder (index included)")
    return out


def render_summary(ctx: Context, plans: list[PacketPlan]) -> list[str]:
    out = ["", "SUMMARY"]
    for pl in plans:
        if not pl.snapshot:
            out.append(f"  {pl.policy.name:<7} (blocked — see the problem above)")
            continue
        total = (f"{pl.final_count}/{pl.policy.hard_cap} files (target ≤{pl.policy.target})"
                 if pl.policy.hard_cap else f"{pl.final_count} files")
        out.append(f"  {pl.policy.name:<7} refreshed {len(pl.refresh)}  added {len(pl.add)}  "
                   f"removed {len(pl.remove)}  kept {len(pl.kept)}   →  {total}")
    for pl in plans:
        if pl.policy.hard_cap and pl.snapshot:
            out.append(f"GPT count: {pl.final_count}/{pl.policy.hard_cap}")
    calls = [(pl.policy.name, c) for pl in plans for c in pl.curation]
    if calls:
        out.append(f"Curation calls (new files the GPT packet does not take on its own): {len(calls)}")
        shown, more = _cut(calls, 12)
        out.extend(f"  ? {c.path}{_kb(c.size)}" for _n, c in shown)
        if more:
            out.append(f"  … and {more} more (listed in full above)")
    return out


# ── apply ────────────────────────────────────────────────────────────────────

def _atomic_write(dest: Path, data: bytes) -> None:
    tmp = dest.with_name(f".{dest.name}{TMP_SUFFIX}")
    if tmp.exists() or tmp.is_symlink():
        tmp.unlink()
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)     # honours the umask
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, dest)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _safe_name(name: str) -> str:
    if not name or name in (".", "..") or "/" in name or "\0" in name or name == INDEX_NAME:
        raise SyncError(f"refusing to write a packet file named {name!r}")
    return name


def preserve_old_index(ctx: Context, plan: PacketPlan) -> Optional[Path]:
    """The hand-kept index carries 'Partial refresh' history the new one drops: keep a copy
    OUTSIDE the packet folder. A tool-written index is reproducible from git, so it is not kept."""
    if GENERATED_MARK in plan.old_index_text:
        return None
    hist = ctx.packets_dir / HISTORY_DIRNAME
    hist.mkdir(exist_ok=True)
    stem = f"{plan.policy.name}_PACKET_INDEX_{plan.snapshot}_replaced_{ctx.date}"
    dest = hist / f"{stem}.md"
    n = 2
    while dest.exists():
        dest = hist / f"{stem}-{n}.md"
        n += 1
    _atomic_write(dest, plan.old_index_text.encode("utf-8"))
    return dest


def apply_plan(ctx: Context, plan: PacketPlan, say) -> None:
    folder = plan.folder
    for name in plan.debris:                       # first: nothing of an earlier interrupted run survives
        p = folder / name
        if p.is_symlink() or p.exists():
            p.unlink()
            say(f"  {plan.policy.name}: deleted leftover temp file {name}")
    kept_copy = preserve_old_index(ctx, plan)
    if kept_copy:
        say(f"  {plan.policy.name}: old index kept at {kept_copy}")
    for a in plan.remove:
        p = folder / _safe_name(a.name)
        if p.is_symlink() or p.exists():
            p.unlink()
            say(f"  {plan.policy.name}: removed {a.name}")
    for a in plan.refresh + plan.add:
        assert a.source is not None
        _atomic_write(folder / _safe_name(a.name), blob_bytes(ctx.repo, ctx.tree[a.source].sha))
        say(f"  {plan.policy.name}: wrote {a.name}")
    new_index = render_index(ctx, plan)
    idx = folder / INDEX_NAME
    if plan.old_index_text != new_index:
        _atomic_write(idx, new_index.encode("utf-8"))
        say(f"  {plan.policy.name}: index regenerated")
    else:
        say(f"  {plan.policy.name}: index already current")
    after = scan_folder(folder)
    expected = set(plan.final)
    if set(after.files) != expected:
        odd = sorted(set(after.files) ^ expected)
        raise SyncError(f"{plan.policy.name}: after writing, the folder differs from the plan at {odd} — investigate")
    if plan.policy.hard_cap is not None:
        total = len(after.files) + 1 + after.nested
        if total > plan.policy.hard_cap:
            raise SyncError(f"{plan.policy.name}: the folder holds {total} files after the sync (cap {plan.policy.hard_cap})")


# ── CLI ──────────────────────────────────────────────────────────────────────

def _split_spec(ap: argparse.ArgumentParser, flag: str, spec: str, names: list[str]) -> tuple[str, str]:
    packet, sep, rest = spec.partition(":")
    if not sep or packet not in names or not rest.strip():
        ap.error(f"{flag} wants PACKET:VALUE with PACKET one of {', '.join(names)} (got {spec!r})")
    return packet, rest.strip()


def build_parser() -> argparse.ArgumentParser:
    names = [p.name for p in POLICIES]
    ap = argparse.ArgumentParser(
        prog="sync_packets.py", formatter_class=argparse.RawDescriptionHelpFormatter,
        description="Sync the share packets to a repo commit (SESSION_WRAPUP.md steps 1-4). "
                    "Dry run unless --apply.",
        epilog="Rules, safety properties and exit codes: see the docstring at the top of this file.")
    ap.add_argument("--apply", action="store_true", help="perform the plan (default: dry run, writes nothing)")
    ap.add_argument("--packets-dir", default=None, metavar="DIR",
                    help=f"folder holding the claude/ and gpt/ packets (default: '{DEFAULT_PACKETS_DIRNAME}' "
                         f"under the repo root; a relative path is taken from the current directory)")
    ap.add_argument("--head", default=None, metavar="REV",
                    help="commit to sync to (default: git rev-parse --short HEAD)")
    ap.add_argument("--repo", default=None, metavar="DIR", help="repo to read (default: the repo this script lives in)")
    ap.add_argument("--date", default=None, metavar="YYYY-MM-DD", help="date written into the indexes (default: today)")
    ap.add_argument("--packet", action="append", choices=names, metavar="NAME",
                    help=f"sync only this packet ({', '.join(names)}); repeatable (default: all)")
    ap.add_argument("--add", action="append", default=[], metavar="PACKET:PATH",
                    help="approve a curation call: include this tracked repo path in that packet")
    ap.add_argument("--drop", action="append", default=[], metavar="PACKET:BASENAME",
                    help="keep this file out of that packet (removes it if present; vetoes a planned add)")
    return ap


def _make_output_safe() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="backslashreplace")
        except Exception:  # noqa: BLE001 — a replaced stream (tests) has no reconfigure
            pass


def find_packets_dir(repo: Path, explicit: Optional[str]) -> tuple[Path, Optional[str]]:
    """The folder holding claude/ and gpt/. An explicit --packets-dir always wins. Otherwise the
    default 'Shared July' under the repo root; the folder is renamed by month, so if the default
    is gone and exactly ONE other 'Shared *' folder exists, use that (and say so). If several
    exist the default is kept, with a note naming the others — never a silent guess."""
    if explicit:
        return Path(explicit).expanduser().resolve(), None
    default = repo / DEFAULT_PACKETS_DIRNAME
    others = sorted(p for p in repo.glob("Shared *") if p.is_dir() and p.name != DEFAULT_PACKETS_DIRNAME)
    if default.is_dir():
        note = (f"other packet folders exist ({', '.join(p.name for p in others)}); using the default "
                f"'{DEFAULT_PACKETS_DIRNAME}' — pass --packets-dir to choose" if others else None)
        return default.resolve(), note
    if len(others) == 1:
        return others[0].resolve(), (f"the default '{DEFAULT_PACKETS_DIRNAME}' does not exist; using the "
                                     f"only 'Shared *' folder found: {others[0].name}")
    raise SyncError(f"packets folder not found: {default}"
                    + (f" (several 'Shared *' folders exist — pass --packets-dir: "
                       f"{', '.join(p.name for p in others)})" if others else
                       " (pass --packets-dir if it lives elsewhere)"))


def run(args: argparse.Namespace, ap: argparse.ArgumentParser) -> int:
    say = print
    names = [p.name for p in POLICIES]
    selected = [p for p in POLICIES if not args.packet or p.name in args.packet]
    chosen = {p.name for p in selected}
    adds: dict[str, list[str]] = {n: [] for n in names}
    drops: dict[str, list[str]] = {n: [] for n in names}
    for spec in args.add:
        packet, rest = _split_spec(ap, "--add", spec, names)
        adds[packet].append(rest)
    for spec in args.drop:
        packet, rest = _split_spec(ap, "--drop", spec, names)
        drops[packet].append(rest)
    for flag, table in (("--add", adds), ("--drop", drops)):
        for n, vals in table.items():
            if vals and n not in chosen:
                ap.error(f"{flag} names the {n} packet, which --packet did not select")

    repo = Path(args.repo).expanduser().resolve() if args.repo else REPO_ROOT
    _git(repo, "rev-parse", "--git-dir")                         # is it a repo at all
    packets_dir, dir_note = find_packets_dir(repo, args.packets_dir)
    if not packets_dir.is_dir():
        raise SyncError(f"packets folder not found: {packets_dir}")
    date = args.date or _dt.date.today().isoformat()
    ctx = make_context(repo, args.head or "HEAD", packets_dir, date)

    mode = "APPLY" if args.apply else "DRY RUN (nothing is written; add --apply to perform the plan)"
    say(f"sync_packets — {mode}")
    say(f"  repo     {repo}")
    say(f"  commit   {ctx.head_short}  ({ctx.head_full})")
    say(f"  packets  {packets_dir}")
    if dir_note:
        say(f"  NOTE     {dir_note}")
    for warn in (unlanded_warning(repo, ctx.head_full, ctx.head_short), uncommitted_warning(repo)):
        if warn:
            say(f"  WARNING  {warn}")

    plans = [build_plan(ctx, p, adds[p.name], drops[p.name]) for p in selected]
    for pl in plans:
        for line in render_section(ctx, pl):
            say(line)
    for line in render_summary(ctx, plans):
        say(line)

    problems = [prob for pl in plans for prob in pl.problems]
    if problems:
        say("")
        say("BLOCKED — nothing was written" + ("" if args.apply else " (and --apply would refuse)") + ":")
        for prob in problems:
            say(f"  - {prob}")
        return 1
    if not args.apply:
        say("")
        say("DRY RUN complete — nothing was written. Re-run with --apply to perform this plan.")
        return 0

    say("")
    say("Applying:")
    for pl in plans:
        apply_plan(ctx, pl, say)
    gpt = next((pl for pl in plans if pl.policy.hard_cap), None)
    say("")
    say(f"APPLIED — the {' and '.join(p.policy.name for p in plans)} "
        f"packet{'s are' if len(plans) > 1 else ' is'} synced to {ctx.head_short}."
        + (f" GPT count: {gpt.final_count}/{gpt.policy.hard_cap}." if gpt else "")
        + " Tell the Steward so he can upload them to the cloud projects.")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    _make_output_safe()
    try:
        return run(args, ap)
    except SyncError as exc:
        print(f"ERROR: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
