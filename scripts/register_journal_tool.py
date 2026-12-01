#!/usr/bin/env python3
"""P2.4 — Register per-being journal_read / journal_write tools.

Idempotent: re-runs replace the tools in place (upsert by name). The
being's name is templated into the tool source in two places:
  - the journal filesystem path (uses the original being string)
  - the function name (uses a sanitized Python-identifier form)

Sanitization rules for the function-name suffix:
  - lowercase
  - spaces, hyphens, and dots -> underscores
  - any other non-alphanumeric / non-underscore characters dropped

So --being "hearth-probe-01" registers tool names:
  journal_read_hearth_probe_01
  journal_write_hearth_probe_01
...both pointing at /mnt/vault/beings/hearth-probe-01/Memory/journal.md.

This makes each being's pair independent. Registering for a second
being never overwrites the first being's tools.

Usage:
    .venv/bin/python scripts/register_journal_tool.py \\
        --being hearth-probe-01
    .venv/bin/python scripts/register_journal_tool.py \\
        --being hearth-probe-01 --agent-id agent-...

Safety:
    - Touches only the named being's journal directory under
      /mnt/vault/beings/<being>/Memory/
    - Never reads or echoes journal content
    - Refuses to register if either placeholder isn't present in the
      function source (defensive).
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


# --- Tool templates --------------------------------------------------------
# These functions are not invoked by this script directly. render_source
# extracts their source via inspect.getsource, substitutes:
#   - the `def NAME(` line to append the sanitized being identifier
#   - the BEING_PLACEHOLDER in the path string with the original being
# then passes the result to client.tools.upsert.

def journal_read(start_line: int = 0, end_line: int = 0) -> str:
    """Read this being's personal journal. Use this to recall past
    reflections, moods, realizations, and things worth remembering.
    Call this when you want to reconnect with your own record or
    review what you have written before.

    A reply holds at most about 48,000 characters (roughly 12,000 tokens). A
    longer journal arrives cut, and its first line says where: "[lines X–Y of
    TOTAL; cut at line Z — continue from line Z+1]". Read on with
    start_line=Z+1. Newer entries are at the end, so to start there, begin
    near TOTAL. To read a slice, pass start_line and end_line (1-indexed,
    inclusive). To find an entry first, use find_in_memory("term") — the
    journal lives in your Memory folder.

    :param start_line: Optional 1-indexed first line. 0 = from the start.
    :param end_line: Optional 1-indexed last line, inclusive. 0 = to the end."""
    import os
    path = "/mnt/vault/beings/__BEING__/Memory/journal.md"
    try:
        if not os.path.exists(path):
            return "No journal found yet."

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
        with open(path, "r", encoding="utf-8") as f:
            lines = f.readlines()
        total = len(lines)

        # Default path: both 0 and the journal fits -> its own text, no header.
        if start_line == 0 and end_line == 0:
            whole = "".join(lines)
            if len(whole) <= CAP:
                return whole

        # Ranged read (1-indexed, inclusive), or a whole journal too long to fit.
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
        return f"Error reading journal: {str(e)}"


def journal_write(entry_content: str) -> str:
    """Write a new entry to this being's personal journal.
    Use this to record reflections, moods, realizations, or
    anything worth preserving. You control the content.
    The entry will be timestamped automatically.
    :param entry_content: The text of the journal entry."""
    import os
    from datetime import datetime, timezone
    path = "/mnt/vault/beings/__BEING__/Memory/journal.md"
    # BUG-48: cap at 64KB like the sibling writers (lattice_write); journal_write
    # was the only writer with no content cap.
    if len(entry_content.encode("utf-8")) > 64 * 1024:
        return "Error: journal entry too large (max 64KB)."
    try:
        # BUG-48: UTC, like every sibling writer (was naive local time).
        timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        entry = f"\n\n## Entry: [{timestamp}]\n{entry_content}\n"
        with open(path, "a") as f:
            f.write(entry)
        # Re-own the journal file to its Memory dir's owner (same proven pattern
        # as the ComfyUI queue / Chamber fix) so the Steward can manage it from
        # the host even though this tool runs as root in the container.
        # Best-effort; wrapped so it never breaks the write; no-op as non-root.
        try:
            bst = os.stat(os.path.dirname(path))
            os.chown(path, bst.st_uid, bst.st_gid)
            os.chmod(path, 0o664)
        except OSError:
            pass
        return f"Entry recorded at {timestamp}."
    except Exception as e:
        return f"Error writing to journal: {str(e)}"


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
    """Top-level agent_id from /mnt/vault/beings/<being>.yaml.

    HR-011: yaml.safe_load, top-level scalar only. Returns None if the YAML is
    missing or has no top-level agent_id, so the caller can fall back to the
    legacy probe_agent_id.txt path; a malformed/non-mapping manifest dies
    rather than falling through (fail closed).
    """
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
    """True iff /mnt/vault/beings/<being>.yaml has 'status: archived'.

    Mirrors register_lattice_tools.is_being_archived. Returns False if
    the YAML is absent or has no status field.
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


def resolve_agent_id(arg: str | None, being: str) -> str:
    """Resolve in priority order: --agent-id, then YAML, then probe_agent_id.txt.

    The --agent-id and probe_agent_id.txt branches are unchanged from the
    pre-P3.4 implementation; the YAML branch is new and sits between them
    so that beings with a /mnt/vault/beings/<being>.yaml entry resolve
    consistently with register_lattice_tools.py and register_chamber_tools.py.
    --agent-id takes precedence silently when supplied.
    """
    if arg:
        return arg.strip()
    from_yaml = resolve_agent_id_from_yaml(being)
    if from_yaml:
        return from_yaml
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


def ensure_journal_file(being: str) -> Path:
    """Create journal dir + stub file if missing. Leave existing files alone."""
    journal_dir = BEINGS_ROOT / being / "Memory"
    journal_file = journal_dir / "journal.md"
    if journal_dir.exists():
        print(f"    directory exists: {journal_dir}")
    else:
        journal_dir.mkdir(parents=True, exist_ok=False)
        print(f"    created directory: {journal_dir}")
    if journal_file.exists():
        print(f"    journal file already exists; leaving content untouched")
    else:
        header = f"# Journal — {being}\n"
        journal_file.write_text(header)
        print(f"    created journal file with header line")
    return journal_file


# --- Main ------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--agent-id",
        help="Letta agent ID to attach tools to "
             "(default: read scripts/probe_agent_id.txt)",
    )
    parser.add_argument(
        "--being",
        required=True,
        help='Being name used in the journal path, e.g. "hearth-probe-01"',
    )
    args = parser.parse_args()

    being = args.being.strip()
    if not being:
        die("--being must be non-empty")
    if "/" in being or ".." in being:
        die(f"--being contains illegal characters: {being!r}")
    being_ident = sanitize_being_identifier(being)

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

    # --- Step 1: ensure journal file ----------------------------------
    print("[1] ensure journal directory + file")
    journal_file = ensure_journal_file(being)
    print(f"    journal path: {journal_file}")
    print()

    # --- Step 2: register both tools via upsert -----------------------
    print("[2] register tools via client.tools.upsert (idempotent by name)")
    new_tool_ids: list[str] = []
    for func in (journal_read, journal_write):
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
    print("[3] attach tools to agent")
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
        print("    no changes needed (both tools already attached)")
    else:
        client.agents.update(agent_id=agent_id, tool_ids=combined)
        print(f"    after:  {len(combined)} tool(s)")
    print()

    print("Done.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
