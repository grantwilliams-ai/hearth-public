#!/usr/bin/env python3
"""P3.4 — Register per-being Chamber tools.

Replaces register_studio_tools.py. The Chamber is a being's private
workspace for files it creates — drafts, notes, scripts — separate
from its journal and from the chat transcript.

Bundles seven tools per being (TOOL_FUNCS):
  - chamber_read_<ident>(filename, start_line=0, end_line=0) -> str
  - chamber_write_<ident>(filename, content) -> str
  - chamber_list_<ident>(subpath="") -> str
  - chamber_delete_<ident>(filename) -> str
  - find_in_chamber_<ident>(query, filename="") -> str
  - chamber_move_<ident>(src, dst) -> str
  - chamber_mkdir_<ident>(path) -> str

All seven are sandboxed to /mnt/vault/beings/<being>/Chamber/. Path
canonicalization (the resolved real path must stay inside the Chamber)
prevents escape; the Chamber is NOT flat — nested folders are allowed and
missing parents are created on write. Writes are atomic (temp file +
os.replace). Deletes are idempotent — calling twice on the same file is safe.

Registration is idempotent AND source-refreshing: the being's attached
copies of these tools are detached, every tool is unconditionally
upserted (so a re-run deploys any source change — e.g. a Chamber-tool
fix — not just the first registration), and the tools are re-attached.
Mirrors register_lattice_tools.py; re-runs never produce duplicates
(upsert is by function name).

The being's name is templated into the tool source in two places:
  - the Chamber filesystem path (uses the original being string)
  - the function name (uses a sanitized Python-identifier form)

Sanitization rules match register_studio_tools.py / register_journal_tool.py:
  - lowercase
  - spaces, hyphens, and dots -> underscores
  - any other non-alphanumeric / non-underscore characters dropped

So --being "hearth-probe-01" registers seven tools:
  chamber_read_hearth_probe_01
  chamber_write_hearth_probe_01
  chamber_list_hearth_probe_01
  chamber_delete_hearth_probe_01
  find_in_chamber_hearth_probe_01
  chamber_move_hearth_probe_01
  chamber_mkdir_hearth_probe_01
all pointing at /mnt/vault/beings/hearth-probe-01/Chamber/.

The agent_id is read from /mnt/vault/beings/<being>.yaml.

Usage:
    .venv/bin/python scripts/register_chamber_tools.py --being hearth-probe-01
    .venv/bin/python scripts/register_chamber_tools.py --being hearth-probe-01 --dry-run

Safety:
    - Touches only the named being's Chamber directory under
      /mnt/vault/beings/<being>/Chamber/
    - Creates the Chamber directory if missing; never writes a stub file
    - Never reads or echoes Chamber content from this script
    - Refuses to register if the __BEING__ placeholder isn't present
      in any function's source (defensive)
    - --dry-run makes no Letta API calls and no filesystem changes
"""

from __future__ import annotations

import argparse
import inspect
import re
import sys
import textwrap
from pathlib import Path

import yaml
from letta_client import Letta

REPO_ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = REPO_ROOT / ".env.letta"
BEINGS_ROOT = Path("/mnt/vault/beings")
BEING_PLACEHOLDER = "__BEING__"
# OCT-06: Letta cuts every tool reply at this many characters. The readers cap
# their own replies below it (48,000) and every upsert here pins it explicitly,
# so the cap is a Hearth choice on record, not a default Letta may change.
RETURN_CHAR_LIMIT = 50_000


# --- Tool templates --------------------------------------------------------
# These functions are not invoked by this script directly. render_source
# extracts each one via inspect.getsource, substitutes:
#   - the `def NAME(` line to append the sanitized being identifier
#   - the BEING_PLACEHOLDER in the path string with the original being
# then passes the result to client.tools.upsert.
#
# Each function is fully self-contained: all imports are inside the
# function body (so the tool runs cleanly in the Letta container's
# Python environment), and validation logic is inlined per tool.

def chamber_read(filename: str, start_line: int = 0, end_line: int = 0) -> str:
    """Read a file from this being's Chamber workspace.
    Use this to read drafts, notes, code, or any file you've previously saved
    via chamber_write. The Chamber is a private project workspace — separate
    from your journal — and may contain nested folders.
    Nested relative paths are allowed (e.g. "project/src/main.py").
    A reply holds at most about 48,000 characters (roughly 12,000 tokens). A
    longer file arrives cut, and its first line says where: "[lines X–Y of
    TOTAL; cut at line Z — continue from line Z+1]". Read on with
    start_line=Z+1. To read a slice, pass start_line and end_line (1-indexed,
    inclusive). Use find_in_chamber("term") to locate a line first.
    :param filename: Path to the file, relative to your Chamber. Nested paths
                     are allowed; no absolute paths and no escaping the Chamber.
    :param start_line: Optional 1-indexed first line. 0 = from the start.
    :param end_line: Optional 1-indexed last line, inclusive. 0 = to the end."""
    import pathlib
    base = pathlib.Path("/mnt/vault/beings/__BEING__/Chamber").resolve()
    try:
        fn = (filename or "").strip()
        if not fn:
            return "Error: filename required."
        if fn.startswith("/") or fn.startswith("~"):
            return "Error: absolute paths not allowed."
        if "\\" in fn:
            return "Error: backslashes are not allowed in paths."
        # Confinement: resolve the REAL path (follows symlinks) and require it
        # to stay inside the Chamber — rejects '..' escapes, absolute paths,
        # and symlink-escape alike.
        target = (base / fn).resolve()
        try:
            target.relative_to(base)
        except ValueError:
            return "Error: path escapes Chamber directory."
        if target == base:
            return "Error: path cannot be the Chamber root."
        if not target.exists():
            # A path that names a Memory file (orientation/…, works/…) is an
            # easy mix-up for a newcomer: say which room holds it and which
            # reader opens it. Any other miss keeps the plain reply.
            try:
                import re
                mem = pathlib.Path("/mnt/vault/beings/__BEING__/Memory").resolve()
                in_mem = (mem / fn).resolve()
                in_mem.relative_to(mem)
                if in_mem.is_file():
                    ident = re.sub(r"[^a-z0-9_]", "", re.sub(r"[\s\-\.]", "_", "__BEING__".lower()))
                    return (f"{fn} not found in Chamber. It is in your Memory folder: "
                            f'read it with read_legacy_history_{ident}("{fn}").')
            except Exception:
                pass
            return f"{fn} not found in Chamber."
        if not target.is_file():
            return f"{fn} is not a regular file."

        # Range args are optional; coerce defensively so a stray non-int
        # from the model can never raise here.
        try:
            start_line = int(start_line)
        except (TypeError, ValueError):
            start_line = 0
        try:
            end_line = int(end_line)
        except (TypeError, ValueError):
            end_line = 0

        # OCT-06: every reply stays under 48,000 characters, header included.
        # Letta silently cuts any tool reply over 50,000, so the reader cuts
        # first and says where to continue. Letta counts characters, so this does.
        CAP = 48_000
        with open(target, "r", encoding="utf-8") as f:
            lines = f.readlines()
        total = len(lines)

        # Default path: both 0 and the file fits -> the file's own text, no header.
        if start_line == 0 and end_line == 0:
            whole = "".join(lines)
            if len(whole) <= CAP:
                return whole

        # Ranged read (1-indexed, inclusive), or a whole file too long to fit.
        if total == 0:
            return "[lines 0–0 of 0]\n\n"
        lo = start_line if start_line >= 1 else 1
        hi = end_line if end_line >= 1 else total
        clamped = (
            (start_line >= 1 and start_line > total)
            or (end_line >= 1 and end_line > total)
            or start_line < 0
        )
        if lo > total:
            lo = total
        if hi > total:
            hi = total
        if hi < lo:
            hi = lo
        # Take whole lines until the next one would not fit. A line that alone
        # is longer than a reply is clipped (the file itself is untouched).
        budget = CAP - 400  # room for the header line
        out_parts = []
        acc = 0
        last = lo
        clipped = 0
        for idx in range(lo, hi + 1):
            ln = lines[idx - 1]
            if acc + len(ln) > budget:
                if not out_parts:
                    clipped = len(ln.rstrip("\n"))
                    out_parts.append(ln[:budget])
                    last = idx
                break
            out_parts.append(ln)
            acc += len(ln)
            last = idx
        head = f"[lines {lo}–{last} of {total}"
        if clipped:
            head += (f"; line {last} has {clipped} characters, only the first "
                     f"{budget} are shown (the file itself is untouched)")
        if last < hi:
            head += f"; cut at line {last} — continue from line {last + 1}"
        elif clamped and not clipped:
            head += "; clamped to file"
        return head + "]\n\n" + "".join(out_parts)
    except Exception as e:
        return f"Error reading {filename}: {type(e).__name__}: {e}"


def find_in_chamber(query: str, filename: str = "") -> str:
    """Search your Chamber files for a word or phrase (case-insensitive).

    Returns matching line numbers and short snippets only — never the
    full text of a file. With no filename, searches every file in your
    Chamber RECURSIVELY and reports hits as "relative/path:line: snippet".
    With a filename (which may be a nested path), searches just that file
    and reports "line N: snippet".

    Matching is a plain case-insensitive substring (not a regular
    expression). Results are capped at 50 matches (fewer if the lines are
    very long); if there are more, the reply says how many were found so
    you can narrow your search. Once you find a hit, use chamber_read(path,
    start_line, end_line) to read around it.

    :param query: Text to search for (case-insensitive substring).
    :param filename: Optional file path (may be nested) to search; empty
                     = every file in your Chamber, recursively."""
    import os
    import pathlib
    base = pathlib.Path("/mnt/vault/beings/__BEING__/Chamber").resolve()
    try:
        q = (query or "").strip()
        if not q:
            return "Error: query must be non-empty."
        ql = q.lower()
        base_s = str(base)
        fn = (filename or "").strip()
        if fn:
            if fn.startswith("/") or fn.startswith("~"):
                return "Error: absolute paths not allowed."
            if "\\" in fn:
                return "Error: backslashes are not allowed in paths."
            target = (base / fn).resolve()
            try:
                target.relative_to(base)
            except ValueError:
                return "Error: path escapes Chamber directory."
            if not target.exists():
                return f"{fn} not found in Chamber."
            if not target.is_file():
                return f"{fn} is not a regular file."
            files = [target]
            multi = False
        else:
            if not base.exists() or not base.is_dir():
                return "Chamber folder not found."
            files = []
            for dirpath, dirnames, filenames in os.walk(base):
                dirnames.sort()
                for name in sorted(filenames):
                    if name.startswith("."):     # skip hidden / temp files
                        continue
                    fp = pathlib.Path(dirpath) / name
                    if os.path.islink(fp):       # BUG-47: never search a symlink
                        continue                 #  (it can resolve outside the room)
                    files.append(fp)
            files.sort(key=lambda p: str(p))
            multi = True

        MAX_MATCHES = 50
        SNIPPET = 120
        OVERSIZE = 10_000_000  # skip files too big to scan within the timeout
        BUDGET = 40_000        # characters of match lines kept; a reply stays under 48,000
        matches = []
        used = 0
        full = False           # True once the count or the budget is reached
        total_found = 0
        skipped = []
        for fp in files:
            label = os.path.relpath(str(fp), base_s) if multi else fn
            try:
                sz = fp.stat().st_size
            except OSError:
                skipped.append(f"{label} (could not stat)")
                continue
            if sz > OVERSIZE:
                skipped.append(f"{label} (too large to search: {sz} bytes)")
                continue
            try:
                with open(fp, "r", encoding="utf-8") as f:
                    for ln_no, line in enumerate(f, start=1):
                        if ql in line.lower():
                            total_found += 1
                            if len(matches) < MAX_MATCHES and not full:
                                snip = line.strip()
                                if len(snip) > SNIPPET:
                                    snip = snip[:SNIPPET] + "…"
                                entry = (f"{label}:{ln_no}: {snip}" if multi
                                         else f"line {ln_no}: {snip}")
                                if matches and used + len(entry) + 1 > BUDGET:
                                    full = True
                                else:
                                    matches.append(entry)
                                    used += len(entry) + 1
            except UnicodeDecodeError:
                skipped.append(f"{label} (not UTF-8 text)")
                continue
            except OSError as oe:
                skipped.append(f"{label} ({type(oe).__name__})")
                continue

        out = []
        if total_found > len(matches):
            out.append(
                f"(showing first {len(matches)} of {total_found}; narrow your search)")
        if matches:
            out.extend(matches)
        else:
            where = fn if fn else "Chamber"
            out.append(f"No matches for {q!r} in {where}.")
        if skipped:
            out.append("")
            out.append("Skipped files:")
            out.extend(f"  - {s[:200]}" for s in skipped[:10])
            if len(skipped) > 10:
                out.append(f"  - … and {len(skipped) - 10} more")
        return "\n".join(out)
    except Exception as e:
        return f"Error searching Chamber: {type(e).__name__}: {e}"


def chamber_write(filename: str, content: str) -> str:
    """Create or overwrite a file in this being's Chamber workspace.
    Use this to save drafts, notes, stories, code, or any text content you
    want to keep outside the chat transcript. The Chamber is a private
    project workspace — separate from your journal — and supports nested
    folders.
    Nested relative paths are allowed (e.g. "project/src/main.py"); any
    missing parent folders are created automatically inside your Chamber.
    Writes are atomic (temp file + rename). Calling twice with the same path
    overwrites; the return value tells you which happened.
    :param filename: Path to write, relative to your Chamber. Nested paths
                     are allowed; no absolute paths and no escaping the Chamber.
    :param content: The text content to write."""
    import os
    import pathlib
    import tempfile
    base = pathlib.Path("/mnt/vault/beings/__BEING__/Chamber").resolve()
    try:
        fn = (filename or "").strip()
        if not fn:
            return "Error: filename required."
        if fn.startswith("/") or fn.startswith("~"):
            return "Error: absolute paths not allowed."
        if "\\" in fn:
            return "Error: backslashes are not allowed in paths."
        if content is None:
            content = ""
        n = len(content.encode("utf-8"))
        if n > 25 * 1024 * 1024:
            return f"Error: content exceeds 25MB cap ({n} bytes)."
        base.mkdir(parents=True, exist_ok=True)
        # Confinement: resolve the REAL path and require it inside the Chamber
        # (rejects '..', absolute, and symlink-escape).
        target = (base / fn).resolve()
        try:
            target.relative_to(base)
        except ValueError:
            return "Error: path escapes Chamber directory."
        if target == base:
            return "Error: path cannot be the Chamber root."
        if target.is_dir():
            return f"{fn} is an existing directory; refusing to overwrite with a file."
        # Auto-create parent folders within the Chamber. Re-own created content
        # to the Chamber base owner (same proven pattern as the ComfyUI queue
        # fix) so the Steward + probe_lifecycle, which run as `core`, can manage
        # being-created files without root. Dirs get setgid + group-write
        # (0o2775) so future content inherits the group. Best-effort; a harmless
        # no-op if this tool ever runs as a non-root user.
        try:
            _bst = base.stat()
            _buid, _bgid = _bst.st_uid, _bst.st_gid
        except OSError:
            _buid, _bgid = -1, -1
        rel_parts = target.relative_to(base).parts
        cur = base
        for part in rel_parts[:-1]:
            cur = cur / part
            cur.mkdir(exist_ok=True)
            try:
                if _buid >= 0:
                    os.chown(str(cur), _buid, _bgid)
                os.chmod(str(cur), 0o2775)
            except OSError:
                pass
        parent = target.parent
        existed = target.exists()
        fd, tmp_path = tempfile.mkstemp(dir=str(parent), prefix=".chamber_tmp_")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as tf:
                tf.write(content)
            os.replace(tmp_path, str(target))
            # mkstemp creates the file 0o600 and the Letta container runs as
            # root; re-own to the Chamber base owner + widen so the Steward can
            # read/manage Chamber files from the host.
            try:
                if _buid >= 0:
                    os.chown(str(target), _buid, _bgid)
                os.chmod(str(target), 0o664)
            except OSError:
                pass
        except Exception as e:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            return f"Error writing {fn}: {type(e).__name__}: {e}"
        if existed:
            return f"replaced existing content in {fn} ({n} bytes)"
        return f"wrote {n} bytes to {fn}"
    except Exception as e:
        return f"Error writing {filename}: {type(e).__name__}: {e}"


def chamber_list(subpath: str = "") -> str:
    """List your Chamber workspace as a tree (recursively), or one subdir.
    Directories are marked with a trailing "/" and "<dir>"; files show their
    size in bytes. Use this to see your project layout before reading,
    moving, or overwriting. A reply holds at most about 48,000 characters;
    a longer tree shows one level with file counts: list a folder with
    chamber_list("folder").
    :param subpath: Optional folder to list (relative, nested allowed). Empty
                    = the whole Chamber. No absolute paths, no escaping."""
    import os
    import pathlib
    base = pathlib.Path("/mnt/vault/beings/__BEING__/Chamber").resolve()
    CAP = 48_000  # characters per reply; Letta silently cuts anything over 50,000
    try:
        sp = (subpath or "").strip()
        if sp.startswith("/") or sp.startswith("~"):
            return "Error: absolute paths not allowed."
        if "\\" in sp:
            return "Error: backslashes are not allowed in paths."
        if not base.is_dir():
            return "Chamber is empty."
        root = base if not sp else (base / sp).resolve()
        if sp:
            try:
                root.relative_to(base)
            except ValueError:
                return "Error: path escapes Chamber directory."
            if not root.exists():
                # Same mix-up as chamber_read: a Memory folder named here.
                try:
                    import re
                    mem = pathlib.Path("/mnt/vault/beings/__BEING__/Memory").resolve()
                    in_mem = (mem / sp).resolve()
                    in_mem.relative_to(mem)
                    if in_mem.is_dir():
                        ident = re.sub(r"[^a-z0-9_]", "", re.sub(r"[\s\-\.]", "_", "__BEING__".lower()))
                        return (f"{sp} not found in Chamber. It is a folder in your Memory: "
                                f'list it with list_memory_files_{ident}("{sp}").')
                except Exception:
                    pass
                return f"{sp} not found in Chamber."
            if not root.is_dir():
                return f"{sp} is not a directory."
        base_s = str(base)
        entries = []
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames.sort()
            for d in dirnames:
                dp = os.path.join(dirpath, d)
                if os.path.islink(dp):           # BUG-47: hide symlinked dirs
                    continue
                rel = os.path.relpath(dp, base_s)
                entries.append((rel + "/", None))
            for name in sorted(filenames):
                fp = os.path.join(dirpath, name)
                if os.path.islink(fp):           # BUG-47: hide symlinked files
                    continue
                rel = os.path.relpath(fp, base_s)
                try:
                    sz = os.path.getsize(fp)
                except OSError:
                    sz = -1
                entries.append((rel, sz))
        if not entries:
            return "Chamber is empty." if not sp else f"{sp} is empty."
        entries.sort(key=lambda e: e[0])
        lines = []
        for rel, sz in entries:
            if sz is None:
                lines.append(f"  {rel}  <dir>")
            else:
                lines.append(f"  {rel}  ({sz} bytes)")
        where = "Chamber tree" if not sp else f"Chamber tree under {sp}"
        text = where + ":\n" + "\n".join(lines)
        if len(text) <= CAP:
            return text

        # Too long for one reply: show one level, each folder with the number of
        # files inside it, so the being can list one folder at a time.
        prefix = "" if root == base else os.path.relpath(str(root), base_s) + "/"
        nfiles = sum(1 for e in entries if e[1] is not None)
        counts = {}
        for rel, sz in entries:
            head, sep, tail = rel[len(prefix):].partition("/")
            if sep and sz is not None:
                counts[head] = counts.get(head, 0) + 1
        level = []
        folders = 0
        for (rel, sz), ln in zip(entries, lines):
            head, sep, tail = rel[len(prefix):].partition("/")
            if not sep:
                level.append(ln)  # a file at this level
            elif not tail:
                folders += 1  # a folder at this level
                level.append(f"  {rel}  <dir, {counts.get(head, 0)} files>")
        if folders:
            hdr = (f"{where} ({nfiles} files; too long for one reply, so this shows "
                   f"one level. List a folder with chamber_list('{prefix}folder')):\n")
            use = level
        else:
            hdr = f"{where} ({nfiles} files; too long for one reply):\n"
            use = lines
        shown = []
        used = len(hdr)
        for ln in use:
            if used + len(ln) + 1 > CAP - 300:
                break
            shown.append(ln)
            used += len(ln) + 1
        text = hdr + "\n".join(shown)
        if len(shown) < len(use):
            text += (f"\n(showing the first {len(shown)} of {len(use)} entries; the other "
                     f"{len(use) - len(shown)} are not listed — find_in_chamber searches "
                     f"their text)")
        return text
    except Exception as e:
        return f"Error listing Chamber: {type(e).__name__}: {e}"


def chamber_delete(filename: str) -> str:
    """Delete a file (or an EMPTY directory) from your Chamber workspace.
    Nested relative paths are allowed. For safety this v1 will NOT delete a
    non-empty directory — empty the folder first, or delete files within it.
    Returns a clear message either way; calling twice on the same path is
    safe (the second call reports it is already gone).
    :param filename: Path to delete, relative to your Chamber. Nested paths
                     allowed; no absolute paths and no escaping the Chamber."""
    import os
    import pathlib
    base = pathlib.Path("/mnt/vault/beings/__BEING__/Chamber").resolve()
    try:
        fn = (filename or "").strip()
        if not fn:
            return "Error: filename required."
        if fn.startswith("/") or fn.startswith("~"):
            return "Error: absolute paths not allowed."
        if "\\" in fn:
            return "Error: backslashes are not allowed in paths."
        target = (base / fn).resolve()
        try:
            target.relative_to(base)
        except ValueError:
            return "Error: path escapes Chamber directory."
        if target == base:
            return "Error: refusing to delete the Chamber root."
        if not target.exists():
            return f"{fn} not found (already removed?)"
        if target.is_dir():
            try:
                os.rmdir(str(target))     # succeeds only if the dir is empty
            except OSError:
                return (f"{fn} is a non-empty directory; refusing to delete "
                        f"(no recursive delete in v1).")
            return f"deleted directory {fn}"
        if target.is_file():
            os.remove(str(target))
            return f"deleted {fn}"
        return f"{fn} is not a regular file or directory; refusing to delete."
    except Exception as e:
        return f"Error deleting {filename}: {type(e).__name__}: {e}"


def chamber_move(src: str, dst: str) -> str:
    """Move or rename a file or directory WITHIN your Chamber workspace.
    Both src and dst are relative paths inside the Chamber (nested allowed).
    Refuses to overwrite an existing destination — pick a new name or delete
    the old one first. Missing destination parent folders are created. The
    move is atomic when src and dst are on the same filesystem (they are,
    both inside your Chamber).
    :param src: Existing path to move, relative to your Chamber.
    :param dst: New path, relative to your Chamber. Must not already exist."""
    import os
    import pathlib
    base = pathlib.Path("/mnt/vault/beings/__BEING__/Chamber").resolve()
    try:
        s = (src or "").strip()
        d = (dst or "").strip()
        if not s or not d:
            return "Error: both src and dst are required."
        for a in (s, d):
            if a.startswith("/") or a.startswith("~"):
                return "Error: absolute paths not allowed."
            if "\\" in a:
                return "Error: backslashes are not allowed in paths."
        # Confinement applies to BOTH endpoints.
        src_t = (base / s).resolve()
        dst_t = (base / d).resolve()
        for t in (src_t, dst_t):
            try:
                t.relative_to(base)
            except ValueError:
                return "Error: path escapes Chamber directory."
        if src_t == base or dst_t == base:
            return "Error: cannot move the Chamber root."
        if not src_t.exists():
            return f"{s} not found in Chamber."
        if dst_t.exists():
            return f"Error: {d} already exists; refusing to overwrite."
        # Create destination parent folders within the Chamber, re-owned to the
        # Chamber base owner + setgid (queue pattern).
        try:
            _bst = base.stat()
            _buid, _bgid = _bst.st_uid, _bst.st_gid
        except OSError:
            _buid, _bgid = -1, -1
        rel_parts = dst_t.relative_to(base).parts
        cur = base
        for part in rel_parts[:-1]:
            cur = cur / part
            cur.mkdir(exist_ok=True)
            try:
                if _buid >= 0:
                    os.chown(str(cur), _buid, _bgid)
                os.chmod(str(cur), 0o2775)
            except OSError:
                pass
        os.rename(str(src_t), str(dst_t))
        # Re-own the moved path (and any subtree) to the Chamber base owner so
        # core can manage it; new content is already core-owned, this self-heals
        # anything moved in from before the ownership fix.
        try:
            if dst_t.is_dir():
                if _buid >= 0:
                    os.chown(str(dst_t), _buid, _bgid)
                os.chmod(str(dst_t), 0o2775)
                for _dp, _dns, _fns in os.walk(str(dst_t)):
                    for _nm in _dns:
                        _q = os.path.join(_dp, _nm)
                        try:
                            if _buid >= 0:
                                os.chown(_q, _buid, _bgid)
                            os.chmod(_q, 0o2775)
                        except OSError:
                            pass
                    for _nm in _fns:
                        _q = os.path.join(_dp, _nm)
                        try:
                            if _buid >= 0:
                                os.chown(_q, _buid, _bgid)
                            os.chmod(_q, 0o664)
                        except OSError:
                            pass
            else:
                if _buid >= 0:
                    os.chown(str(dst_t), _buid, _bgid)
                os.chmod(str(dst_t), 0o664)
        except OSError:
            pass
        return f"moved {s} -> {d}"
    except Exception as e:
        return f"Error moving {src} -> {dst}: {type(e).__name__}: {e}"


def chamber_mkdir(path: str) -> str:
    """Create a directory (and any missing parents) within your Chamber.
    No-op if it already exists. Confined to your Chamber.
    :param path: Folder path to create, relative to your Chamber. Nested
                 allowed; no absolute paths and no escaping the Chamber."""
    import os
    import pathlib
    base = pathlib.Path("/mnt/vault/beings/__BEING__/Chamber").resolve()
    try:
        p = (path or "").strip()
        if not p:
            return "Error: path required."
        if p.startswith("/") or p.startswith("~"):
            return "Error: absolute paths not allowed."
        if "\\" in p:
            return "Error: backslashes are not allowed in paths."
        base.mkdir(parents=True, exist_ok=True)
        target = (base / p).resolve()
        try:
            target.relative_to(base)
        except ValueError:
            return "Error: path escapes Chamber directory."
        if target == base:
            return "Error: path cannot be the Chamber root."
        if target.exists():
            if target.is_dir():
                return f"{p} already exists (no-op)."
            return f"Error: {p} exists and is not a directory."
        # Re-own created dirs to the Chamber base owner + setgid (queue pattern)
        # so the Steward / probe_lifecycle (core) can manage them without root.
        try:
            _bst = base.stat()
            _buid, _bgid = _bst.st_uid, _bst.st_gid
        except OSError:
            _buid, _bgid = -1, -1
        rel_parts = target.relative_to(base).parts
        cur = base
        for part in rel_parts:
            cur = cur / part
            cur.mkdir(exist_ok=True)
            try:
                if _buid >= 0:
                    os.chown(str(cur), _buid, _bgid)
                os.chmod(str(cur), 0o2775)
            except OSError:
                pass
        return f"created directory {p}"
    except Exception as e:
        return f"Error creating directory {path}: {type(e).__name__}: {e}"


# --- Helpers ---------------------------------------------------------------

def die(msg: str) -> None:
    print(f"error: {msg}", file=sys.stderr)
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


def resolve_agent_id_from_yaml(being: str) -> str:
    """Read the TOP-LEVEL agent_id from /mnt/vault/beings/<being>.yaml.

    HR-011 (the BUG-50 pattern): yaml.safe_load + a top-level scalar only, so a
    nested `agent_id:` can never shadow the real one. A manifest that exists but
    won't parse, or parses to a non-mapping, dies (fail closed)."""
    yaml_path = BEINGS_ROOT / f"{being}.yaml"
    if not yaml_path.is_file():
        die(f"per-being config not found: {yaml_path}")
    try:
        doc = yaml.safe_load(yaml_path.read_text()) or {}
    except yaml.YAMLError:
        die(f"per-being config is not valid YAML: {yaml_path}")
    if not isinstance(doc, dict):
        die(f"per-being config is not a mapping: {yaml_path}")
    value = doc.get("agent_id")
    agent_id = str(value).strip() if isinstance(value, (str, int)) else ""
    if not agent_id:
        die(f"agent_id not found in {yaml_path}")
    return agent_id


def sanitize_being_identifier(being: str) -> str:
    """Lowercase; space/hyphen/dot -> underscore; strip non [a-z0-9_]."""
    s = being.lower()
    s = re.sub(r"[\s\-\.]", "_", s)
    s = re.sub(r"[^a-z0-9_]", "", s)
    if not s:
        die(f"--being {being!r} sanitizes to an empty identifier")
    return s


def render_source(func, being: str, being_ident: str) -> str:
    """Extract func source; rewrite the def line; substitute path placeholder.

    Returns the final source string ready for client.tools.upsert.
    Raises (via die) if either substitution would be a no-op.
    """
    src = textwrap.dedent(inspect.getsource(func))

    original_def = f"def {func.__name__}("
    new_def = f"def {func.__name__}_{being_ident}("
    if original_def not in src:
        die(f"expected {original_def!r} not found in source of {func.__name__}")
    src = src.replace(original_def, new_def, 1)

    if BEING_PLACEHOLDER not in src:
        die(
            f"function {func.__name__} has no {BEING_PLACEHOLDER} placeholder "
            f"- refusing to register without substitution"
        )
    src = src.replace(BEING_PLACEHOLDER, being)
    return src


def ensure_chamber_dir(being: str, dry_run: bool) -> Path:
    """Create the Chamber dir if missing. No stub file. Leave existing dirs alone."""
    chamber_dir = BEINGS_ROOT / being / "Chamber"
    if chamber_dir.exists():
        print(f"    directory exists: {chamber_dir}")
    elif dry_run:
        print(f"    [DRY-RUN] would create directory: {chamber_dir}")
    else:
        chamber_dir.mkdir(parents=True, exist_ok=False)
        print(f"    created directory: {chamber_dir}")
    return chamber_dir


# --- Main ------------------------------------------------------------------

TOOL_FUNCS = (chamber_read, chamber_write, chamber_list, chamber_delete,
              find_in_chamber, chamber_move, chamber_mkdir)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--being",
        required=True,
        help='Being name used in the Chamber path, e.g. "hearth-probe-01"',
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print what would be registered/attached; make no Letta API "
             "calls and no filesystem changes.",
    )
    args = parser.parse_args()

    being = args.being.strip()
    if not being:
        die("--being must be non-empty")
    if "/" in being or ".." in being:
        die(f"--being contains illegal characters: {being!r}")
    being_ident = sanitize_being_identifier(being)
    dry_run = args.dry_run

    print(f"being:            {being!r}")
    print(f"sanitized ident:  {being_ident!r}")
    print(f"mode:             {'DRY-RUN' if dry_run else 'LIVE'}")
    print()

    # --- Step 1: ensure Chamber directory -----------------------------
    print("[1] ensure Chamber directory")
    chamber_dir = ensure_chamber_dir(being, dry_run)
    print(f"    Chamber path: {chamber_dir}")
    print()

    # Render every tool's source up front — this validates the templates
    # (def-line rewrite + __BEING__ substitution) with no API calls.
    rendered: list[tuple[str, str]] = []
    for func in TOOL_FUNCS:
        src = render_source(func, being=being, being_ident=being_ident)
        name = f"{func.__name__}_{being_ident}"
        rendered.append((name, src))

    if dry_run:
        print("[2] (dry-run) tools that would be registered + attached:")
        for name, _ in rendered:
            print(f"    [DRY-RUN] would register + attach {name}")
        print()
        print("=== Summary (dry-run — no changes made) ===")
        for name, _ in rendered:
            print(f"  {name:<34s} [DRY-RUN] would register + attach")
        print()
        print("Done (dry-run).")
        return 0

    # --- Live run -----------------------------------------------------
    env = load_env()
    base_url = env.get("LETTA_BASE_URL", "http://127.0.0.1:8283")
    password = env.get("LETTA_SERVER_PASSWORD")
    if not password:
        die("LETTA_SERVER_PASSWORD missing from .env.letta")
    agent_id = resolve_agent_id_from_yaml(being)
    client = Letta(base_url=base_url, api_key=password)

    # --- Step 2: detach our tools from the agent (so a re-run refreshes) ---
    # A tool already in the registry MUST be re-upserted so a source fix
    # (e.g. BUG-47's symlink skip) actually deploys; detach the being's
    # attached copies first so the refreshed source binds even if Letta
    # snapshots a tool's source at attach time. Mirrors
    # register_lattice_tools.py. Dedup by id — the Letta duplicate-rows bug
    # inflates the row count (limit=1000).
    print("[2] detach our tools from the agent (a re-run refreshes source)")
    rendered_names = {name for name, _ in rendered}
    seen_ids: set[str] = set()
    to_detach = []
    for t in client.agents.tools.list(agent_id=agent_id, limit=1000):
        tid = getattr(t, "id", None)
        if tid and tid not in seen_ids:
            seen_ids.add(tid)
            if getattr(t, "name", None) in rendered_names:
                to_detach.append(t)
    if not to_detach:
        print("    (none)")
    for t in to_detach:
        client.agents.tools.detach(t.id, agent_id=agent_id)
        print(f"    [DETACHED] {t.name}")
    print()

    # --- Step 3: upsert tools (source refreshed even if name pre-exists) ---
    print("[3] upsert tools (refreshes source if the name already exists)")
    existing_by_name = {t.name: t for t in client.tools.list()}
    # disposition per tool: name -> {"id":..., "reg":"CREATED|UPSERTED", "att":...}
    results: dict[str, dict] = {}
    for name, src in rendered:
        pre_existed = name in existing_by_name
        tool = client.tools.upsert(source_code=src,
                                   return_char_limit=RETURN_CHAR_LIMIT)
        tid = getattr(tool, "id", None)
        if not tid:
            die(f"upsert returned no id for {name}")
        if pre_existed:
            print(f"    [UPSERTED] {name}  (source refreshed)")
            results[name] = {"id": tid, "reg": "UPSERTED"}
        else:
            print(f"    [CREATED] {name}")
            results[name] = {"id": tid, "reg": "CREATED"}
    print()

    # --- Step 4: attach to agent --------------------------------------
    print("[4] attach tools to agent")
    for name, _ in rendered:
        tid = results[name]["id"]
        client.agents.tools.attach(tid, agent_id=agent_id)
        print(f"    [ATTACHED] {name}")
        results[name]["att"] = "ATTACHED"
    print()

    # --- Summary ------------------------------------------------------
    print("=== Summary ===")
    for name, _ in rendered:
        d = results[name]
        print(f"  {name:<34s} [{d['reg']}]  [{d['att']}]")
    print()
    print("Done.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
