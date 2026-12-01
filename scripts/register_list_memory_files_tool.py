#!/usr/bin/env python3
"""P3.3 — Register a per-being list_memory_files tool.

Registers a single Letta tool that lets a being discover what files
are available in their Memory folder — journal, legacy history,
exported chat archives, letters, or any documents the Steward has
placed for them. Read-only listing: no file content is returned and
no file is created or modified by this script.

Idempotent: re-runs replace the tool in place (upsert by name). The
being's name is templated into the tool source in two places:
  - the Memory filesystem path (uses the original being string)
  - the function name (uses a sanitized Python-identifier form)

Sanitization rules match register_journal_tool.py:
  - lowercase
  - spaces, hyphens, and dots -> underscores
  - any other non-alphanumeric / non-underscore characters dropped

So --being "hearth-probe-01" registers tool name:
  list_memory_files_hearth_probe_01
...pointing at /mnt/vault/beings/hearth-probe-01/Memory/.

Each being's tool is independent. Registering for a second being
never overwrites the first being's tool.

Usage:
    .venv/bin/python scripts/register_list_memory_files_tool.py \\
        --being hearth-probe-01
    .venv/bin/python scripts/register_list_memory_files_tool.py \\
        --being hearth-probe-01 --agent-id agent-...

Safety:
    - Reads only the metadata of files in
      /mnt/vault/beings/<being>/Memory/ (filename, size, mtime) —
      never reads or echoes file contents.
    - Does not create, modify, or delete any file.
    - Filters out dotfiles and dot-folders (the execute bit does not hide a file).
    - Refuses to register if the __BEING__ placeholder isn't present
      in the function source (defensive).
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
PROBE_ID_FILE = REPO_ROOT / "scripts" / "probe_agent_id.txt"
BEINGS_ROOT = Path("/mnt/vault/beings")
BEING_PLACEHOLDER = "__BEING__"
# OCT-06: Letta cuts every tool reply at this many characters. The readers cap
# their own replies below it (48,000) and every upsert here pins it explicitly,
# so the cap is a Hearth choice on record, not a default Letta may change.
RETURN_CHAR_LIMIT = 50_000
# BUG-07: the probe_agent_id.txt fallback in resolve_agent_id is gated on this.
PROBE_NAME_RE = re.compile(r"hearth-probe-[a-z0-9-]+\Z")


# --- Tool template ---------------------------------------------------------
# This function is not invoked by this script directly. render_source
# extracts its source via inspect.getsource, substitutes:
#   - the `def NAME(` line to append the sanitized being identifier
#   - the BEING_PLACEHOLDER occurrence in the path string with the
#     original being
# then passes the result to client.tools.upsert.

def list_memory_files(subpath: str = "") -> str:
    """List the files available in this being's Memory folder, as a tree.
    Use this to discover what you can read — your journal, legacy
    history, exported chat archives, letters, or any documents the
    Steward has placed for you.
    Lists RECURSIVELY: files in nested folders are shown with their path
    relative to your Memory root, and folders are marked with a trailing
    "/" and "<dir>". Each file shows its size in bytes and last-modified
    timestamp; entries are sorted alphabetically by path. Hidden files and
    folders (starting with .) are not listed.
    A reply holds at most about 48,000 characters. If the whole tree is
    longer, you get one level, each folder with its file count: list a
    folder with list_memory_files("folder"). Read a file with
    read_legacy_history(path).
    :param subpath: Optional folder to list (relative, nested allowed). Empty
                    = all of Memory. No absolute paths, no escaping Memory."""
    import os
    import pathlib
    from datetime import datetime
    base = pathlib.Path("/mnt/vault/beings/__BEING__/Memory").resolve()
    CAP = 48_000  # characters per reply; Letta silently cuts anything over 50,000
    try:
        if not base.is_dir():
            return "Memory folder is empty (directory not yet created)."
        sp = (subpath or "").strip()
        root = base
        prefix = ""
        where = "Memory"
        if sp:
            if sp.startswith("/") or sp.startswith("~"):
                return "Error: absolute paths not allowed."
            if "\\" in sp:
                return "Error: backslashes are not allowed in paths."
            root = (base / sp).resolve()
            try:
                rel_root = root.relative_to(base)
            except ValueError:
                return "Error: path escapes Memory directory."
            if any(part.startswith(".") for part in rel_root.parts):
                return f"{sp} not found in Memory."  # hidden folders are never listed
            if not root.exists():
                return f"{sp} not found in Memory."
            if not root.is_dir():
                return f"{sp} is not a folder."
            if root != base:
                prefix = rel_root.as_posix() + "/"
                where = f"Memory under {rel_root.as_posix()}"
        base_s = str(base)
        entries = []
        for dirpath, dirnames, filenames in os.walk(root):
            # Skip hidden directories: don't descend into or list them.
            dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
            for d in dirnames:
                rel = os.path.relpath(os.path.join(dirpath, d), base_s)
                entries.append((rel + "/", None, None))
            for name in sorted(filenames):
                if name.startswith("."):
                    continue  # filter out hidden files
                fp = os.path.join(dirpath, name)
                try:
                    st = os.stat(fp)
                except OSError:
                    continue
                rel = os.path.relpath(fp, base_s)
                entries.append((rel, st.st_size, st.st_mtime))
        if not entries:
            return "No files found in Memory folder." if not prefix else f"{sp} is empty."
        entries.sort(key=lambda e: e[0])
        lines = []
        for rel, size, mtime in entries:
            if size is None:
                lines.append(f"  {rel}  <dir>")
            else:
                mod = datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M")
                lines.append(f"  {rel}  ({size} bytes, modified {mod})")
        text = f"Files in {where}:\n" + "\n".join(lines)
        if len(text) <= CAP:
            return text

        # Too long for one reply: show one level, each folder with the number of
        # files inside it, so the being can list one folder at a time.
        nfiles = sum(1 for e in entries if e[1] is not None)
        counts = {}
        for rel, size, mtime in entries:
            head, sep, tail = rel[len(prefix):].partition("/")
            if sep and size is not None:
                counts[head] = counts.get(head, 0) + 1
        level = []
        folders = 0
        for (rel, size, mtime), ln in zip(entries, lines):
            head, sep, tail = rel[len(prefix):].partition("/")
            if not sep:
                level.append(ln)  # a file at this level
            elif not tail:
                folders += 1  # a folder at this level
                level.append(f"  {rel}  <dir, {counts.get(head, 0)} files>")
        if folders:
            hdr = (f"Files in {where} ({nfiles} files; too long for one reply, so this "
                   f"shows one level. List a folder with "
                   f"list_memory_files('{prefix}folder')):\n")
            use = level
        else:
            hdr = f"Files in {where} ({nfiles} files; too long for one reply):\n"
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
                     f"{len(use) - len(shown)} are not listed — find_in_memory searches "
                     f"their text)")
        return text
    except Exception as e:
        return f"Error listing Memory files: {type(e).__name__}: {e}"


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


def resolve_agent_id_from_yaml(being: str) -> str | None:
    """Top-level agent_id from /mnt/vault/beings/<being>.yaml (HR-011:
    yaml.safe_load, top-level scalar only, matching register_journal_tool /
    register_lattice_tools). None if the YAML is absent or carries no top-level
    agent_id; a malformed/non-mapping manifest dies (fail closed)."""
    yaml_path = BEINGS_ROOT / f"{being}.yaml"
    if not yaml_path.is_file():
        return None
    try:
        doc = yaml.safe_load(yaml_path.read_text()) or {}
    except yaml.YAMLError:
        die(f"per-being config is not valid YAML: {yaml_path}")
    if not isinstance(doc, dict):
        die(f"per-being config is not a mapping: {yaml_path}")
    value = doc.get("agent_id")
    if isinstance(value, (str, int)):
        return str(value).strip() or None
    return None


def is_being_archived(being: str) -> bool:
    """True iff /mnt/vault/beings/<being>.yaml has 'status: archived'. Mirrors
    register_journal_tool.is_being_archived; False if the YAML is absent."""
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


def resolve_agent_id(arg: str | None, being: str) -> str:
    """Resolve in priority order: --agent-id, then beings/<being>.yaml, then the
    probe_agent_id.txt fallback (BUG-07).

    The being-YAML branch matches register_journal_tool so a real being with a
    manifest resolves consistently. The probe-file fallback is GATED on a
    hearth-probe-* name: for a real being with no --agent-id and no YAML we DIE
    rather than silently attach this being's Memory reader to whatever agent id
    happens to sit in the untracked scripts/probe_agent_id.txt."""
    if arg:
        return arg.strip()
    from_yaml = resolve_agent_id_from_yaml(being)
    if from_yaml:
        return from_yaml
    if not PROBE_NAME_RE.match(being):
        die(f"no agent_id for {being!r}: pass --agent-id or add a "
            f"beings/{being}.yaml with an agent_id (the probe_agent_id.txt "
            "fallback is for hearth-probe-* names only)")
    if not PROBE_ID_FILE.is_file():
        die(f"--agent-id not given and {PROBE_ID_FILE} missing")
    text = PROBE_ID_FILE.read_text().strip()
    if not text:
        die(f"--agent-id not given and {PROBE_ID_FILE} is empty")
    return text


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


def check_memory_dir(being: str) -> None:
    """Warn if the Memory dir doesn't exist yet. The tool will register
    successfully either way — the being will just see the 'directory
    not yet created' message until the journal tools land."""
    memory_dir = BEINGS_ROOT / being / "Memory"
    if memory_dir.is_dir():
        print(f"    memory directory found: {memory_dir}")
    else:
        print(f"    WARNING: memory directory not found at {memory_dir}")
        print(f"    The tool will register successfully, but until the")
        print(f"    Memory dir exists, the being will see a 'directory")
        print(f"    not yet created' message. Run register_journal_tool.py")
        print(f"    first to create it.")


# --- Main ------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(
        description="Register a list_memory_files tool for a being."
    )
    parser.add_argument(
        "--agent-id",
        help="Letta agent ID to attach the tool to "
             "(default: read scripts/probe_agent_id.txt)",
    )
    parser.add_argument(
        "--being",
        required=True,
        help='Being name used in the Memory path, e.g. "hearth-probe-01"',
    )
    args = parser.parse_args()

    being = args.being.strip()
    if not being:
        die("--being must be non-empty")
    if "/" in being or ".." in being:
        die(f"--being contains illegal characters: {being!r}")
    being_ident = sanitize_being_identifier(being)

    # BUG-07: refuse an archived being (mirrors register_journal_tool).
    if is_being_archived(being):
        print(
            f"Error: {being} is archived. "
            f"Will not register tools against an archived being.",
            file=sys.stderr,
        )
        sys.exit(2)

    env = load_env()
    base_url = env.get("LETTA_BASE_URL", "http://127.0.0.1:8283")
    password = env.get("LETTA_SERVER_PASSWORD")
    if not password:
        die("LETTA_SERVER_PASSWORD missing from .env.letta")

    agent_id = resolve_agent_id(args.agent_id, being)
    client = Letta(base_url=base_url, api_key=password)

    print(f"being:            {being!r}")
    print(f"sanitized ident:  {being_ident!r}")
    print()

    # --- Step 1: check Memory dir (do not create) ---------------------
    print("[1] check Memory directory (created by journal registration)")
    check_memory_dir(being)
    print()

    # --- Step 2: register tool via upsert -----------------------------
    print("[2] register tool via client.tools.upsert (idempotent by name)")
    new_tool_ids: list[str] = []
    for func in (list_memory_files,):
        src = render_source(func, being=being, being_ident=being_ident)
        tool = client.tools.upsert(source_code=src,
                                   return_char_limit=RETURN_CHAR_LIMIT)
        tid = getattr(tool, "id", None)
        tname = getattr(tool, "name", None)
        if not tid:
            die(f"upsert returned no id for {func.__name__}_{being_ident}")
        print(f"    {tname or func.__name__ + '_' + being_ident} → {tid}")
        new_tool_ids.append(tid)
    print()

    # --- Step 3: attach to agent --------------------------------------
    print("[3] attach tool to agent")
    current_tools = client.agents.tools.list(agent_id=agent_id)
    seen: set[str] = set()
    original_ids: list[str] = []
    for t in current_tools:
        tid = getattr(t, "id", None)
        if tid and tid not in seen:
            seen.add(tid)
            original_ids.append(tid)
    print(f"    before: {len(original_ids)} tool(s)")

    combined = list(dict.fromkeys(original_ids + new_tool_ids))  # de-dupe
    if len(combined) == len(original_ids):
        print("    no changes needed (tool already attached)")
    else:
        client.agents.update(agent_id=agent_id, tool_ids=combined)
        print(f"    after:  {len(combined)} tool(s)")
    print()

    print("Done.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
