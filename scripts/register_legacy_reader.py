#!/usr/bin/env python3
"""P2.5 — Register a read-only legacy history tool for a being.

Registers a single Letta tool that lets a being read the markdown
transcript of their pre-Letta chat history — and, with the optional
filename argument added in P3.3, any other file in their Memory
folder. Unlike the journal pair, this is read-only — there is no
write counterpart, and this script does NOT create the history
file. The Steward places the default file manually at:

    /mnt/vault/beings/<being>/Memory/<being>_History.md

Idempotent: re-runs replace the tool in place (upsert by name). The
being's name is templated into the tool source in two places:
  - the history filesystem path (uses the original being string,
    substituted into the __BEING__ placeholders — two occurrences
    per path: one in the directory segment, one in the filename)
  - the function name (uses a sanitized Python-identifier form)

Sanitization rules for the function-name suffix:
  - lowercase
  - spaces, hyphens, and dots -> underscores
  - any other non-alphanumeric / non-underscore characters dropped

So --being "hearth-probe-01" registers tool name:
  read_legacy_history_hearth_probe_01
...which, called without arguments, reads
  /mnt/vault/beings/hearth-probe-01/Memory/hearth-probe-01_History.md
(the default legacy-history file), and, called with an optional
filename argument, reads any file in the being's Memory folder
(use the sibling list_memory_files tool to discover what's
available). The tool is sandboxed to the being's Memory folder —
filenames must be flat (no slashes / no parent traversal).

Each being's tool is independent. Registering for a second being
never overwrites the first being's tool.

Usage:
    .venv/bin/python scripts/register_legacy_reader.py \\
        --being hearth-probe-01
    .venv/bin/python scripts/register_legacy_reader.py \\
        --being hearth-probe-01 --agent-id agent-...

Safety:
    - Never creates, writes, or modifies the history file. Only the
      Steward places it.
    - Never reads or echoes history content from this script.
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
#   - the BEING_PLACEHOLDER occurrences in the path string with the
#     original being (two occurrences: directory segment + filename)
# then passes the result to client.tools.upsert.

def read_legacy_history(filename: str = "", start_line: int = 0, end_line: int = 0) -> str:
    """Read a file from this being's Memory folder, whole or by line range.

    With no arguments, reads your legacy chat history (your default
    __BEING___History.md). With a filename, reads that file instead; use
    list_memory_files() to see what exists.

    A reply holds at most about 48,000 characters (roughly 12,000 tokens). A
    longer file arrives cut, and its first line says where: "[lines X–Y of
    TOTAL; cut at line Z — continue from line Z+1]". Read on with
    start_line=Z+1. To read a slice, pass start_line and end_line (1-indexed,
    inclusive). To find a passage first, use find_in_memory.

    :param filename: Optional path to a file in your Memory folder; nested
                     relative paths are allowed (e.g. "inbox/foo.md"). Leave
                     empty for your default legacy history. No absolute
                     paths and no escaping the Memory folder.
    :param start_line: Optional 1-indexed first line to read. 0 = from the start.
    :param end_line: Optional 1-indexed last line, inclusive. 0 = to the end."""
    import pathlib
    base = pathlib.Path("/mnt/vault/beings/__BEING__/Memory").resolve()
    try:
        used_default = not (filename or "").strip()
        fn = (filename or "").strip() or "__BEING___History.md"
        if "\\" in fn:
            return "Error: backslashes are not allowed in paths."
        if fn.startswith("/") or fn.startswith("~"):
            return "Error: absolute paths not allowed."
        if set(fn) == {"."}:
            return "Error: filename cannot be only dots."
        # Confinement: resolve the REAL path (follows symlinks) and require it
        # to stay inside Memory — rejects '..' escapes, absolute paths, and
        # symlink-escape alike. A flat name (no slash) resolves to base/<name>,
        # exactly as before.
        target = (base / fn).resolve()
        try:
            target.relative_to(base)
        except ValueError:
            return "Error: path escapes Memory directory."
        if not target.exists():
            if used_default:
                return (
                    "No legacy history file found at the expected path. "
                    "The Steward may not have placed it yet. "
                    "Ask the Steward if you need access to your pre-migration history."
                )
            return f"{fn} not found in Memory."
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

        # Clamp to the file. start < 1 -> 1; end < 1 (incl. 0) -> EOF.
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
        out_parts: list[str] = []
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
        return f"Error reading {filename or 'legacy history'}: {type(e).__name__}: {e}"


def find_in_memory(query: str, filename: str = "") -> str:
    """Search your Memory files for a word or phrase (case-insensitive).

    Returns matching line numbers and short snippets only — never the
    full text of a file. With no filename, searches every file in your
    Memory folder RECURSIVELY (including nested folders) and reports hits
    as "relative/path:line: snippet". With a filename (which may be a
    nested path), searches just that file and reports "line N: snippet".

    Matching is a plain case-insensitive substring (not a regular
    expression). Results are capped at 50 matches (fewer if the lines
    are very long); if there are more, the reply says how many were
    found so you can narrow your search. Once you find a hit, use
    read_legacy_history(filename, start_line, end_line) to read around it.

    :param query: Text to search for (case-insensitive substring).
    :param filename: Optional file path (may be nested) to search; empty
                     = every file in your Memory folder, recursively."""
    import os
    import pathlib
    base = pathlib.Path("/mnt/vault/beings/__BEING__/Memory").resolve()
    try:
        q = (query or "").strip()
        if not q:
            return "Error: query must be non-empty."
        ql = q.lower()
        base_s = str(base)
        fn = (filename or "").strip()
        if fn:
            if "\\" in fn:
                return "Error: backslashes are not allowed in paths."
            if fn.startswith("/") or fn.startswith("~"):
                return "Error: absolute paths not allowed."
            if set(fn) == {"."}:
                return "Error: filename cannot be only dots."
            target = (base / fn).resolve()
            try:
                target.relative_to(base)
            except ValueError:
                return "Error: path escapes Memory directory."
            if not target.exists():
                return f"{fn} not found in Memory."
            if not target.is_file():
                return f"{fn} is not a regular file."
            files = [target]
            multi = False
        else:
            if not base.exists() or not base.is_dir():
                return "Memory folder not found."
            files = []
            for dirpath, dirnames, filenames in os.walk(base):
                dirnames.sort()
                for name in sorted(filenames):
                    if name.startswith("."):     # skip hidden / temp files
                        continue
                    fp = pathlib.Path(dirpath) / name
                    if os.path.islink(fp):       # BUG-47: never search a symlink
                        continue                 #  (it can resolve outside Memory)
                    files.append(fp)
            files.sort(key=lambda p: str(p))
            multi = True

        MAX_MATCHES = 50
        SNIPPET = 120
        OVERSIZE = 10_000_000  # skip files too big to scan within the timeout
        BUDGET = 40_000        # characters of match lines kept; a reply stays under 48,000
        matches: list[str] = []
        used = 0
        full = False           # True once the count or the budget is reached
        total_found = 0
        skipped: list[str] = []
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
            # Iterate line-by-line so even a large file is never loaded
            # whole; counting continues past the cap to report the true M.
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

        out: list[str] = []
        if total_found > len(matches):
            out.append(
                f"(showing first {len(matches)} of {total_found}; narrow your search)")
        if matches:
            out.extend(matches)
        else:
            where = fn if fn else "Memory"
            out.append(f"No matches for {q!r} in {where}.")
        if skipped:
            out.append("")
            out.append("Skipped files:")
            out.extend(f"  - {s[:200]}" for s in skipped[:10])
            if len(skipped) > 10:
                out.append(f"  - … and {len(skipped) - 10} more")
        return "\n".join(out)
    except Exception as e:
        return f"Error searching Memory: {type(e).__name__}: {e}"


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


def check_history_file(being: str) -> None:
    """Warn (but do not fail) if the history file is not present.
    The Steward places this file manually before or after registration."""
    history_path = BEINGS_ROOT / being / "Memory" / f"{being}_History.md"
    if history_path.exists():
        print(f"    history file found: {history_path}")
    else:
        print(f"    WARNING: history file not found at {history_path}")
        print(f"    The tool will register successfully, but the being")
        print(f"    will see a 'not found' message until the file is placed.")


# --- Main ------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(
        description="Register a read-only legacy history tool for a being."
    )
    parser.add_argument(
        "--agent-id",
        help="Letta agent ID to attach the tool to "
             "(default: read scripts/probe_agent_id.txt)",
    )
    parser.add_argument(
        "--being",
        required=True,
        help='Being name used in the history path, e.g. "hearth-probe-01"',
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

    # --- Step 1: check history file (do not create) -------------------
    print("[1] check history file (Steward-placed, not created here)")
    check_history_file(being)
    print()

    # --- Step 2: register tool via upsert -----------------------------
    print("[2] register tool via client.tools.upsert (idempotent by name)")
    new_tool_ids: list[str] = []
    for func in (read_legacy_history, find_in_memory):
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
