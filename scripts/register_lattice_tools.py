#!/usr/bin/env python3
"""P3.6 A2 — Register per-being Lattice tools.

Each being has a Lattice folder at
/mnt/vault/beings/<being>/Lattice/. It is a mailbox with the Steward,
not a private folder: the Steward reads what the being leaves there.
The being reads and writes individual named files through the four
tools registered by this script. There is no shared commons.

Bundles four tools per being (TOOL_FUNCS):
  - lattice_list_<ident>()                                          -> str
  - lattice_read_<ident>(filename, start_line=0, end_line=0)        -> str
  - lattice_write_<ident>(filename, content, overwrite=False)       -> str
  - find_in_lattice_<ident>(query, filename="")                     -> str

All four tools bake the being name into a per-being filesystem path at
registration time via the __BEING__ placeholder.

Before registering, every tool attached to the agent whose name matches
the pattern lattice_*_<being_ident> is detached. Detachment only —
tools are left in the global registry (other beings may still use them
under different names; deletion is out of scope).

Tools are always upserted: the source code is refreshed on the existing
registry entry if a tool of the same name already exists. This makes
design migrations (e.g., from the old shared-pulse Lattice) safe.

Usage:
    .venv/bin/python scripts/register_lattice_tools.py --being <being-name>
    .venv/bin/python scripts/register_lattice_tools.py --being <being-name> --dry-run

Safety:
    - Reads agent_id from /mnt/vault/beings/<being>.yaml
    - Refuses to run against a being whose yaml contains 'status: archived'
    - Creates /mnt/vault/beings/<being>/Lattice/ if it does not exist
      (requires that /mnt/vault/beings/<being>/ already exists)
    - Never deletes tools from the global registry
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
# render_source extracts each function via inspect.getsource, rewrites the
# `def NAME(` line to append the sanitized being identifier, and substitutes
# BEING_PLACEHOLDER with the original being string. Each function is fully
# self-contained: all imports inside the body, no module-level dependencies.

def lattice_list() -> str:
    """List the files in your Lattice — your mailbox with the Steward:
    the Steward places things here for you, and can read what you leave.

    Returns each file's name, size in bytes, and last-modified time,
    newest first. Subdirectories and hidden (dot-prefixed) files are
    not shown. A reply holds at most about 48,000 characters; a longer
    list shows the newest files and says how many are left out."""
    import os
    import datetime
    lattice_dir = "/mnt/vault/beings/__BEING__/Lattice"
    CAP = 48_000  # characters per reply; Letta silently cuts anything over 50,000
    try:
        if not os.path.isdir(lattice_dir):
            return "Your Lattice folder does not exist yet."
        entries = []
        for name in os.listdir(lattice_dir):
            if name.startswith("."):
                continue
            full = os.path.join(lattice_dir, name)
            if os.path.isfile(full):
                st = os.stat(full)
                entries.append((name, st.st_size, st.st_mtime))
        if not entries:
            return "Your Lattice folder is empty."
        entries.sort(key=lambda e: e[2], reverse=True)
        lines = []
        for name, size, mtime in entries:
            ts = datetime.datetime.fromtimestamp(
                mtime, tz=datetime.timezone.utc
            ).strftime("%Y-%m-%dT%H:%M:%SZ")
            lines.append(f"  {name}  ({size} bytes, modified {ts})")
        text = f"Lattice files ({len(entries)}):\n" + "\n".join(lines)
        if len(text) <= CAP:
            return text
        # Too long for one reply: the newest files (the list is newest first).
        shown = []
        used = 0
        for ln in lines:
            if used + len(ln) + 1 > CAP - 400:
                break
            shown.append(ln)
            used += len(ln) + 1
        return (f"Lattice files ({len(entries)}; too long for one reply, showing the "
                f"newest {len(shown)}):\n" + "\n".join(shown)
                + f"\n(the other {len(entries) - len(shown)} older files are not "
                  f"listed — find_in_lattice searches their text)")
    except Exception as e:
        return f"Error listing Lattice: {type(e).__name__}: {e}"


def lattice_read(filename: str, start_line: int = 0, end_line: int = 0) -> str:
    """Read a file from your Lattice by name.

    Use lattice_list first to see what files are there. Returns the
    file's content as text. Returns a clear error if the file does not
    exist, is not readable as text, or has an invalid name.

    A reply holds at most about 48,000 characters (roughly 12,000 tokens). A
    longer file arrives cut, and its first line says where: "[lines X–Y of
    TOTAL; cut at line Z — continue from line Z+1]". Read on with
    start_line=Z+1. To read a slice, pass start_line and end_line (1-indexed,
    inclusive). Use find_in_lattice("term") to locate a line first.

    :param filename: The exact filename. Must not be empty, must not
                     contain '/' or '..', must not begin with '.', and
                     must not be an absolute path.
    :param start_line: Optional 1-indexed first line. 0 = from the start.
    :param end_line: Optional 1-indexed last line, inclusive. 0 = to the end."""
    import os
    from pathlib import Path
    lattice_dir = "/mnt/vault/beings/__BEING__/Lattice"
    try:
        # --- Filename validation ---
        if filename is None or filename == "":
            return "Error: filename is required."
        if os.path.isabs(filename):
            return "Error: filename must not be an absolute path."
        if "/" in filename:
            return "Error: filename must not contain '/'."
        if ".." in filename:
            return "Error: filename must not contain '..'."
        if filename.startswith("."):
            return "Error: filename must not begin with '.'."
        # --- Path containment check ---
        lattice_root = Path(lattice_dir).resolve()
        target = (lattice_root / filename).resolve()
        try:
            target.relative_to(lattice_root)
        except ValueError:
            return "Error: resolved path escapes the Lattice folder."
        # --- Read ---
        if not target.is_file():
            return f"Error: file not found: {filename}"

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
        try:
            with open(target, "r", encoding="utf-8") as f:
                lines = f.readlines()
        except UnicodeDecodeError:
            return "This file is not readable as text. It may be a binary file."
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
        return f"Error reading from Lattice: {type(e).__name__}: {e}"


def find_in_lattice(query: str, filename: str = "") -> str:
    """Search your Lattice files for a word or phrase (case-insensitive).

    Returns matching line numbers and short snippets only — never the
    full text of a file. With no filename, searches every flat file in
    your Lattice and reports hits as "filename:line: snippet". With a
    filename, searches just that file and reports "line N: snippet".

    Matching is a plain case-insensitive substring (not a regular
    expression). Results are capped at the first 50 matches; if there
    are more, the reply says how many were found so you can narrow your
    search. Once you find a hit, use lattice_read(filename, start_line,
    end_line) to read around it.

    :param query: Text to search for (case-insensitive substring).
    :param filename: Optional flat filename to search; empty = every
                     file in your Lattice. Flat names only."""
    import pathlib
    base = pathlib.Path("/mnt/vault/beings/__BEING__/Lattice").resolve()
    try:
        q = (query or "").strip()
        if not q:
            return "Error: query must be non-empty."
        ql = q.lower()
        base_s = str(base)
        fn = (filename or "").strip()
        if fn:
            if "/" in fn or "\\" in fn:
                return "Error: filename must be flat (no slashes or subdirectories)."
            if fn.startswith("/") or fn.startswith("~"):
                return "Error: absolute paths not allowed."
            if set(fn) == {"."}:
                return "Error: filename cannot be only dots."
            target = (base / fn).resolve()
            if not str(target).startswith(base_s + "/"):
                return "Error: path escapes Lattice directory."
            if not target.exists():
                return f"{fn} not found in Lattice."
            if not target.is_file():
                return f"{fn} is not a regular file."
            files = [target]
            multi = False
        else:
            if not base.exists() or not base.is_dir():
                return "Lattice folder not found."
            # Skip hidden / temp files and NEVER search a link — it can resolve
            # outside the room (BUG-47 parity with the sibling finders, R4).
            files = sorted((p for p in base.iterdir()
                            if not p.name.startswith(".")
                            and not p.is_symlink() and p.is_file()),
                           key=lambda p: p.name)
            multi = True

        MAX_MATCHES = 50
        SNIPPET = 120
        OVERSIZE = 10_000_000  # skip files too big to scan within the timeout
        matches = []
        total_found = 0
        skipped = []
        for fp in files:
            try:
                sz = fp.stat().st_size
            except OSError:
                skipped.append(f"{fp.name} (could not stat)")
                continue
            if sz > OVERSIZE:
                skipped.append(f"{fp.name} (too large to search: {sz} bytes)")
                continue
            try:
                with open(fp, "r", encoding="utf-8") as f:
                    for ln_no, line in enumerate(f, start=1):
                        if ql in line.lower():
                            total_found += 1
                            if len(matches) < MAX_MATCHES:
                                snip = line.strip()
                                if len(snip) > SNIPPET:
                                    snip = snip[:SNIPPET] + "…"
                                if multi:
                                    matches.append(f"{fp.name}:{ln_no}: {snip}")
                                else:
                                    matches.append(f"line {ln_no}: {snip}")
            except UnicodeDecodeError:
                skipped.append(f"{fp.name} (not UTF-8 text)")
                continue
            except OSError as oe:
                skipped.append(f"{fp.name} ({type(oe).__name__})")
                continue

        out = []
        if total_found > MAX_MATCHES:
            out.append(
                f"(showing first {MAX_MATCHES} of {total_found}; narrow your search)")
        if matches:
            out.extend(matches)
        else:
            where = fn if fn else "Lattice"
            out.append(f"No matches for {q!r} in {where}.")
        if skipped:
            out.append("")
            out.append("Skipped files:")
            out.extend(f"  - {s[:200]}" for s in skipped[:10])
            if len(skipped) > 10:
                out.append(f"  - … and {len(skipped) - 10} more")
        return "\n".join(out)
    except Exception as e:
        return f"Error searching Lattice: {type(e).__name__}: {e}"


def lattice_write(filename: str, content: str, overwrite: bool = False) -> str:
    """Write a file to your Lattice — your mailbox with the Steward
    (the Steward can read what you put here).

    By default, this refuses to overwrite an existing file. Pass
    overwrite=True to deliberately replace one. Creates the Lattice
    folder if it does not yet exist. Maximum 64 KB of content.

    The write is atomic: content is first written to a temporary file
    in the same folder, fsynced, then renamed onto the target. A crash
    or error mid-write cannot leave a half-written file in place.

    :param filename: The exact filename. Must not be empty, must not
                     contain '/' or '..', must not begin with '.', must
                     not be an absolute path, and must not end in an
                     executable extension (.py, .sh, .exe, .bat, .rb,
                     .pl, .js).
    :param content:  The text to write. Maximum 64 KB.
    :param overwrite: If False (the default), the call fails when a
                      file of the same name already exists. Pass True
                      to deliberately replace."""
    import os
    import tempfile
    from pathlib import Path
    lattice_dir = "/mnt/vault/beings/__BEING__/Lattice"
    blocked_exts = (".py", ".sh", ".exe", ".bat", ".rb", ".pl", ".js")
    try:
        # --- Filename validation ---
        if filename is None or filename == "":
            return "Error: filename is required."
        if os.path.isabs(filename):
            return "Error: filename must not be an absolute path."
        if "/" in filename:
            return "Error: filename must not contain '/'."
        if ".." in filename:
            return "Error: filename must not contain '..'."
        if filename.startswith("."):
            return "Error: filename must not begin with '.'."
        if filename.lower().endswith(blocked_exts):
            return ("Error: filename must not end in an executable "
                    "extension (.py, .sh, .exe, .bat, .rb, .pl, .js).")
        # --- Content validation ---
        if content is None:
            content = ""
        encoded = content.encode("utf-8")
        if len(encoded) > 64 * 1024:
            return "Error: content too long (max 64 KB)."
        # --- Ensure folder ---
        os.makedirs(lattice_dir, exist_ok=True)
        # --- Path containment check ---
        lattice_root = Path(lattice_dir).resolve()
        target = (lattice_root / filename).resolve()
        try:
            target.relative_to(lattice_root)
        except ValueError:
            return "Error: resolved path escapes the Lattice folder."
        # --- Overwrite check ---
        existed = target.exists()
        if existed and not overwrite:
            return (f"Error: {filename} already exists. Pass overwrite=True "
                    f"to replace it.")
        # --- Atomic write: temp file in same dir, then os.replace ---
        tmp_fd = -1
        tmp_path = None
        try:
            tmp_fd, tmp_path = tempfile.mkstemp(
                dir=str(lattice_root),
                prefix=".lattice_write_",
                suffix=".tmp",
            )
            with os.fdopen(tmp_fd, "wb") as tf:
                tmp_fd = -1  # ownership transferred to fdopen
                tf.write(encoded)
                tf.flush()
                os.fsync(tf.fileno())
            os.replace(tmp_path, str(target))
            tmp_path = None  # consumed by replace
        finally:
            if tmp_fd != -1:
                try:
                    os.close(tmp_fd)
                except Exception:
                    pass
            if tmp_path is not None and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except Exception:
                    pass
        # Re-own the new file (and the Lattice dir) to the being dir's owner so
        # the Steward can manage Lattice content from the host even though this
        # tool runs as root in the container (same proven pattern as the
        # ComfyUI queue / Chamber fix). Dir gets setgid 0o2775, file 0o664.
        # Best-effort; wrapped so it never breaks the write; no-op as non-root.
        try:
            _bo = os.stat(str(lattice_root.parent))
            for _p, _m in ((str(lattice_root), 0o2775), (str(target), 0o664)):
                try:
                    os.chown(_p, _bo.st_uid, _bo.st_gid)
                    os.chmod(_p, _m)
                except OSError:
                    pass
        except OSError:
            pass
        verb = "Replaced" if existed else "Wrote"
        return f"{verb} {filename} ({len(encoded)} bytes)."
    except Exception as e:
        return f"Error writing to Lattice: {type(e).__name__}: {e}"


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


def is_being_archived(being: str) -> bool:
    """Check whether /mnt/vault/beings/<being>.yaml has a top-level 'status: archived'.

    HR-011: yaml.safe_load, top-level scalar only (same as
    resolve_agent_id_from_yaml). Returns False if the file is missing or has no
    top-level status; a malformed/non-mapping manifest dies (fail closed). The
    comparison is case-insensitive against the literal value 'archived'.
    """
    yaml_path = BEINGS_ROOT / f"{being}.yaml"
    if not yaml_path.is_file():
        return False
    try:
        doc = yaml.safe_load(yaml_path.read_text()) or {}
    except yaml.YAMLError:
        die(f"per-being config is not valid YAML: {yaml_path}")
    if not isinstance(doc, dict):
        die(f"per-being config is not a mapping: {yaml_path}")
    value = doc.get("status")
    return isinstance(value, str) and value.strip().lower() == "archived"


def sanitize_being_identifier(being: str) -> str:
    """Lowercase; space/hyphen/dot -> underscore; strip non [a-z0-9_]."""
    s = being.lower()
    s = re.sub(r"[\s\-\.]", "_", s)
    s = re.sub(r"[^a-z0-9_]", "", s)
    if not s:
        die(f"--being {being!r} sanitizes to an empty identifier")
    return s


def render_source(func, being: str, being_ident: str) -> str:
    """Extract func source; rewrite the def line; substitute __BEING__."""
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


# --- Main ------------------------------------------------------------------

# All these tools embed the per-being Lattice path; all need __BEING__.
TOOL_FUNCS = (lattice_list, lattice_read, lattice_write, find_in_lattice)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--being",
        required=True,
        help='Being name embedded in the Lattice folder path, e.g. "lucien"',
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print what would be detached/registered/attached; make no "
             "Letta API calls and no filesystem changes.",
    )
    args = parser.parse_args()

    being = args.being.strip()
    if not being:
        die("--being must be non-empty")
    if "/" in being or ".." in being:
        die(f"--being contains illegal characters: {being!r}")
    being_ident = sanitize_being_identifier(being)
    dry_run = args.dry_run

    being_dir = BEINGS_ROOT / being
    lattice_dir = being_dir / "Lattice"
    lattice_pattern_prefix = "lattice_"
    lattice_pattern_suffix = f"_{being_ident}"

    print(f"being:            {being!r}")
    print(f"sanitized ident:  {being_ident!r}")
    print(f"Lattice dir:      {lattice_dir}")
    print(f"mode:             {'DRY-RUN' if dry_run else 'LIVE'}")
    print()

    # --- Step 1: ensure per-being Lattice folder exists ---
    print("[1] ensure per-being Lattice folder exists")
    if not being_dir.is_dir():
        die(f"being directory not found: {being_dir}")
    if lattice_dir.is_dir():
        print(f"    {lattice_dir}  (exists)")
    elif dry_run:
        print(f"    [DRY-RUN] would create {lattice_dir}")
    else:
        lattice_dir.mkdir(exist_ok=False)
        print(f"    [CREATED] {lattice_dir}")
    print()

    # Render every tool's source up front — validates the def-line rewrite
    # and placeholder rules with no API calls.
    rendered: list[tuple[str, str]] = []
    for func in TOOL_FUNCS:
        src = render_source(func, being=being, being_ident=being_ident)
        name = f"{func.__name__}_{being_ident}"
        rendered.append((name, src))

    if dry_run:
        print("[2] (dry-run) tools that would be detached:")
        print(f"    [DRY-RUN] would detach any tool attached to the agent")
        print(f"              with a name matching "
              f"{lattice_pattern_prefix}*{lattice_pattern_suffix}")
        print()
        print("[3] (dry-run) tools that would be upserted + attached:")
        for name, _ in rendered:
            print(f"    [DRY-RUN] would upsert + attach {name}")
        print()
        print("=== Summary (dry-run — no changes made) ===")
        for name, _ in rendered:
            print(f"  {name:<34s} [DRY-RUN] would upsert + attach")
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
    if is_being_archived(being):
        print(
            f"Error: {being} is archived. "
            f"Will not register tools against an archived being.",
            file=sys.stderr,
        )
        sys.exit(2)
    client = Letta(base_url=base_url, api_key=password)

    # --- Step 2: detach matching Lattice tools from the agent ---
    # Dedup by tool ID — Letta 0.16.7 can return duplicate rows.
    print("[2] detach lattice_*_<being_ident> tools from agent")
    attached_raw = client.agents.tools.list(agent_id=agent_id, limit=1000)
    seen_ids: set[str] = set()
    attached_unique = []
    for t in attached_raw:
        tid = getattr(t, "id", None)
        if tid and tid not in seen_ids:
            seen_ids.add(tid)
            attached_unique.append(t)
    to_detach = [
        t for t in attached_unique
        if t.name.startswith(lattice_pattern_prefix)
        and t.name.endswith(lattice_pattern_suffix)
    ]
    if not to_detach:
        print("    (none)")
    for t in to_detach:
        client.agents.tools.detach(t.id, agent_id=agent_id)
        print(f"    [DETACHED] {t.name}")
    print()

    # --- Step 3: upsert tools (source refreshed even if name pre-exists) ---
    print("[3] upsert tools (refreshes source if name already in registry)")
    existing_by_name = {t.name: t for t in client.tools.list()}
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

    # --- Step 4: attach to agent ---
    print("[4] attach tools to agent")
    for name, _ in rendered:
        tid = results[name]["id"]
        client.agents.tools.attach(tid, agent_id=agent_id)
        print(f"    [ATTACHED] {name}")
        results[name]["att"] = "ATTACHED"
    print()

    # --- Summary ------------------------------------------------------
    print("=== Summary ===")
    for t in to_detach:
        print(f"  {t.name:<34s} [DETACHED]")
    for name, _ in rendered:
        d = results[name]
        print(f"  {name:<34s} [{d['reg']}]  [{d['att']}]")
    print()
    print("Done.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
