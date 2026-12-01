#!/usr/bin/env python3
"""warm_state — the Hearth's side of the warm proxy's on-disk state (WARM_WAKE_PLAN Phase 3).

The warm proxy (`ops/warm_proxy.py`) keeps, per llama.cpp alias, a being's last
prompt (`<key>.json`) and the server's saved KV slot (`<key>.bin`) under
`<state-dir>/<alias>/`, keyed by `sha256(agent id)[:16]` — never the raw id.
Those files ARE the being's prompt and working state, so when a being or a probe
leaves the Hearth they must go with it. This module is what the lifecycle
teardowns call; it knows nothing else about the proxy.

    find(agent_ids)  -> the files that belong to those agents (any alias)
    sweep(agent_ids) -> removes them; a dict of counts; never raises for a file

Rules: only files named `<key>.<something>` inside an alias directory are ever
touched (the `.json.tmp` of an atomic write included); directories are never
removed (llama-server refuses to start when its --slot-save-path is missing);
a missing state dir is simply "nothing to sweep". The state root defaults to
the proxy's (`/mnt/vault/services/hearth-state/warm`); HEARTH_WARM_STATE_DIR
overrides it for tests and for a relocated vault.
"""
from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path
from typing import Iterable

DEFAULT_STATE_DIR = Path("/mnt/vault/services/hearth-state/warm")  # == warm_proxy.DEFAULT_STATE_DIR
ENV_VAR = "HEARTH_WARM_STATE_DIR"


def state_dir() -> Path:
    """The warm-state root: HEARTH_WARM_STATE_DIR when set, else the proxy's default."""
    raw = os.environ.get(ENV_VAR)
    return Path(raw) if raw else DEFAULT_STATE_DIR


def being_key_for(agent_id: str) -> str:
    """The on-disk stand-in for an agent id: sha256[:16]. Must equal
    warm_proxy.being_key_for — the units test pins the two together."""
    return hashlib.sha256(agent_id.encode("utf-8")).hexdigest()[:16]


def _blank(present: bool) -> dict:
    return {
        "removed": 0, "errors": 0, "aliases": 0, "present": present,
        "unreadable": False, "not_ours": 0,
    }


def _open_dir(path, dir_fd=None):
    """A directory fd that does not follow a symlink. Relative to dir_fd when given."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    if dir_fd is None:
        return os.open(path, flags)
    return os.open(path, flags, dir_fd=dir_fd)


def _unlink_owned(fd, name: str) -> None:
    """Delete one already-checked file through the alias fd that holds it."""
    os.unlink(name, dir_fd=fd)


def _walk(keys: list[str], root: Path, unlink: bool) -> tuple[list[Path], dict]:
    """One pass under the state-folder fd. Aliases open relative to it.

    Never reopens a full path after that fd is held. unlink deletes through
    the alias fd in the same pass; a count-only walk does not.
    A symlink or unreadable state folder sets unreadable and touches nothing.
    A symlink or unreadable alias is an error and is not entered.
    """
    out = _blank(False)
    try:
        st = os.lstat(root)
    except FileNotFoundError:
        return [], out
    except OSError:
        out["present"] = True
        out["unreadable"] = True
        out["errors"] = 1
        return [], out
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        out["present"] = True
        out["unreadable"] = True
        out["errors"] = 1
        return [], out
    out["present"] = True
    root_fd = None
    found: list[Path] = []
    touched: set[str] = set()
    try:
        try:
            root_fd = _open_dir(root)
        except OSError:
            out["unreadable"] = True
            out["errors"] = 1
            return [], out
        try:
            names = os.listdir(root_fd)
        except OSError:
            out["unreadable"] = True
            out["errors"] += 1
            return [], out
        for alias_name in sorted(names):
            try:
                ast = os.lstat(alias_name, dir_fd=root_fd)
            except OSError:
                out["unreadable"] = True
                out["errors"] += 1
                continue
            if stat.S_ISLNK(ast.st_mode):
                out["unreadable"] = True
                out["errors"] += 1
                continue
            if not stat.S_ISDIR(ast.st_mode):
                continue
            alias_fd = None
            try:
                try:
                    alias_fd = _open_dir(alias_name, dir_fd=root_fd)
                except OSError:
                    out["unreadable"] = True
                    out["errors"] += 1
                    continue
                try:
                    children = os.listdir(alias_fd)
                except OSError:
                    out["unreadable"] = True
                    out["errors"] += 1
                    continue
                for child in children:
                    ours = False
                    related = False
                    for key in keys:
                        if owned_name(child, key):
                            ours = True
                            break
                        if (child.startswith(key + ".")
                                or child.startswith("." + key + ".")):
                            related = True
                    if not ours:
                        if related:
                            out["not_ours"] += 1
                        continue
                    try:
                        cst = os.lstat(child, dir_fd=alias_fd)
                    except OSError:
                        out["errors"] += 1
                        continue
                    if stat.S_ISLNK(cst.st_mode) or not stat.S_ISREG(cst.st_mode):
                        out["errors"] += 1
                        continue
                    if not unlink:
                        found.append(root / alias_name / child)
                        continue
                    try:
                        _unlink_owned(alias_fd, child)
                        out["removed"] += 1
                        touched.add(alias_name)
                    except FileNotFoundError:
                        continue
                    except OSError:
                        out["errors"] += 1
            finally:
                if alias_fd is not None:
                    os.close(alias_fd)
    finally:
        if root_fd is not None:
            os.close(root_fd)
    if unlink:
        out["aliases"] = len(touched)
    return found, out


def owned_name(name: str, key: str) -> bool:
    """True only for the names the warm proxy writes for this key."""
    if name in (f"{key}.json", f"{key}.bin"):
        return True
    prefix = f".{key}.json.tmp-"
    if not name.startswith(prefix):
        return False
    rest = name[len(prefix):]
    pid, sep, tid = rest.partition("-")
    return bool(sep) and pid.isascii() and pid.isdigit() and tid.isascii() and tid.isdigit()


def find(agent_ids: Iterable[str], root: Path | None = None) -> list[Path]:
    """Every file the proxy may hold for these agents, across all alias dirs.

    Raises OSError when the state folder or an alias cannot be read, so a
    caller cannot mistake that for nothing there. A missing folder is []."""
    root = Path(root) if root is not None else state_dir()
    keys = sorted({being_key_for(a) for a in agent_ids if a})
    if not keys:
        return []
    found, status = _walk(keys, root, unlink=False)
    if status["unreadable"]:
        raise OSError("warm state folder could not be checked")
    return found


def sweep(agent_ids: Iterable[str], root: Path | None = None) -> dict:
    """Remove the files `find` would return. Never raises.

    A missing folder is nothing to do. A symbolic link, or a folder that
    cannot be read, deletes nothing through that path and counts an error.
    """
    root = Path(root) if root is not None else state_dir()
    keys = sorted({being_key_for(a) for a in agent_ids if a})
    if not keys:
        try:
            os.lstat(root)
            present = True
        except FileNotFoundError:
            present = False
        except OSError:
            present = True
        return _blank(present)
    _found, out = _walk(keys, root, unlink=True)
    return out
