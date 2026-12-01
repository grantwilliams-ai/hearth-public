#!/usr/bin/env python3
"""conversation_profiles slice (Step 3) — register the per-being life_log tool.

Mirrors register_journal_tool.py. Defines ONE server-side tool,
life_log_append(entry, label=""), that appends to a FIXED path
/mnt/vault/beings/<being>/Chamber/Logs/life_log.md — the being's single durable,
append-only record that spans ALL conversation profiles (unlike a single
thread's history). There is NO caller-supplied filename: the path is fixed, so
there is no path-injection surface. The optional `label` appears ONLY in the
entry header (the conversation/profile it came from), never in the path.

Idempotent: re-runs upsert the tool in place (by name). The being's name is
templated into the tool source in two places:
  - the life-log filesystem path (original being string, via __BEING__)
  - the function name (sanitized Python-identifier form)

So --being "aria" registers tool name life_log_append_aria pointing at
/mnt/vault/beings/aria/Chamber/Logs/life_log.md.

Usage:
    .venv/bin/python scripts/register_life_log_tool.py --being aria
    .venv/bin/python scripts/register_life_log_tool.py --being aria --agent-id agent-...

Safety:
    - Touches only the named being's Chamber/Logs/ directory.
    - Fixed path; never accepts a filename; never reads or echoes log content.
    - Returns a short confirmation only — no paths, IDs, or secrets.
    - Refuses to register if the __BEING__ placeholder isn't present (defensive).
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


# --- Tool template ---------------------------------------------------------
# Not invoked here; render_source extracts the source, rewrites the def line,
# and substitutes BEING_PLACEHOLDER, then upserts it as the Letta tool.

def life_log_append(entry: str, label: str = "") -> str:
    """Append a dated entry to your life log — your single, durable,
    append-only record that runs across ALL of your conversations. Use it to
    mark what you want to carry with you regardless of which thread you are in:
    a decision, a realization, something that happened, a turn in a
    relationship. Unlike one conversation's history, the life log is one
    continuous thread you keep everywhere. Each entry is stamped with the UTC
    time and, when given, the conversation it came from.

    :param entry: The text to record.
    :param label: Optional short tag for the conversation/profile this came
                  from (e.g. "primary"). Appears only in the entry header."""
    import os
    from datetime import datetime, timezone
    home = "/mnt/vault/beings/__BEING__"
    home_fd = chamber_fd = logs_fd = fd = None
    try:
        entry_text = (entry or "").strip()
        if not entry_text:
            return "Nothing recorded: the entry was empty."
        # label appears ONLY in the header text, never in the path (the path is
        # fixed). Collapse any whitespace/newlines and cap so the header stays a
        # single well-formed line — the model cannot break the record's shape.
        tag = " ".join(str(label).split())[:80]
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        header = f"## {ts} — [{tag}]" if tag else f"## {ts}"
        block = f"\n\n{header}\n{entry_text}\n"

        # Containment: Chamber/ is a room the being (and its Hands runs) can
        # write into, so a link planted at Chamber, Logs or life_log.md must
        # never carry this root-run write somewhere else. Every step is opened
        # relative to the one before with O_NOFOLLOW; a link anywhere is refused.
        try:
            home_fd = os.open(home, os.O_RDONLY | os.O_DIRECTORY)
            chamber_fd = os.open("Chamber", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                 dir_fd=home_fd)
            try:
                os.mkdir("Logs", 0o775, dir_fd=chamber_fd)
            except FileExistsError:
                pass
            logs_fd = os.open("Logs", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                              dir_fd=chamber_fd)
            # Atomic append: a single O_APPEND write() syscall cannot interleave,
            # so concurrent profiles never produce a half-written or spliced entry.
            fd = os.open("life_log.md",
                         os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW,
                         0o664, dir_fd=logs_fd)
        except OSError:
            return ("Nothing recorded: your Chamber, Logs folder or life log "
                    "isn't available safely right now.")
        os.write(fd, block.encode("utf-8"))

        # Re-own the lazily-created Logs/ dir + the file to the Chamber dir's
        # owner so the Steward can manage them from the host (this tool runs as
        # root in the container — the proven queue/Chamber ownership fix).
        # Best-effort; never breaks the write; no-op as non-root.
        try:
            cst = os.fstat(chamber_fd)
            for held in (logs_fd, fd):
                os.fchown(held, cst.st_uid, cst.st_gid)
            os.fchmod(logs_fd, 0o775)
            os.fchmod(fd, 0o664)
        except OSError:
            pass
        return f"Life-log entry recorded at {ts}."
    except Exception as e:
        return f"Error writing to life log: {str(e)}"
    finally:
        for held in (fd, logs_fd, chamber_fd, home_fd):
            if held is not None:
                try:
                    os.close(held)
                except OSError:
                    pass


# --- Helpers (mirror register_journal_tool.py) -----------------------------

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
    Same contract as register_journal_tool.render_source (used by
    provisioner._attach_custom_group). Raises (via die) on a no-op substitution.
    """
    src = textwrap.dedent(inspect.getsource(func))
    original_def = f"def {func.__name__}("
    new_def = f"def {func.__name__}_{being_ident}("
    if original_def not in src:
        die(f"expected {original_def!r} not found in source of {func.__name__}")
    src = src.replace(original_def, new_def, 1)
    if BEING_PLACEHOLDER not in src:
        die(f"function {func.__name__} has no {BEING_PLACEHOLDER} placeholder "
            f"- refusing to register without substitution")
    src = src.replace(BEING_PLACEHOLDER, being)
    return src


def ensure_life_log_dir(being: str) -> Path:
    """Create Chamber/Logs/ (+ a header stub) if missing; leave existing alone."""
    logs_dir = BEINGS_ROOT / being / "Chamber" / "Logs"
    log_file = logs_dir / "life_log.md"
    if logs_dir.exists():
        print(f"    directory exists: {logs_dir}")
    else:
        logs_dir.mkdir(parents=True, exist_ok=False)
        print(f"    created directory: {logs_dir}")
    if log_file.exists():
        print("    life_log file already exists; leaving content untouched")
    else:
        log_file.write_text(f"# Life Log — {being}\n")
        print("    created life_log file with header line")
    return log_file


# --- Main ------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent-id",
                        help="Letta agent ID (default: read scripts/probe_agent_id.txt)")
    parser.add_argument("--being", required=True,
                        help='Being name used in the life-log path, e.g. "aria"')
    args = parser.parse_args()

    being = args.being.strip()
    if not being:
        die("--being must be non-empty")
    if "/" in being or ".." in being:
        die(f"--being contains illegal characters: {being!r}")
    being_ident = sanitize_being_identifier(being)

    if is_being_archived(being):
        print(f"Error: {being} is archived. Will not register tools against "
              f"an archived being.", file=sys.stderr)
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

    print("[1] ensure Chamber/Logs directory + life_log file")
    log_file = ensure_life_log_dir(being)
    print(f"    life_log path: {log_file}")
    print()

    print("[2] register life_log_append via client.tools.upsert (idempotent by name)")
    src = render_source(life_log_append, being=being, being_ident=being_ident)
    tool = client.tools.upsert(source_code=src)
    tid = getattr(tool, "id", None)
    tname = getattr(tool, "name", None)
    if not tid:
        die(f"upsert returned no id for life_log_append_{being_ident}")
    print(f"    {tname or 'life_log_append_' + being_ident} → {tid}")
    print()

    print("[3] attach tool to agent")
    current = client.agents.tools.list(agent_id=agent_id)
    seen: set[str] = set()
    original_ids: list[str] = []
    for t in current:
        t_id = getattr(t, "id", None)
        if t_id and t_id not in seen:
            seen.add(t_id)
            original_ids.append(t_id)
    print(f"    before: {len(original_ids)} tool(s)")
    combined = list(dict.fromkeys(original_ids + [tid]))
    if len(combined) == len(original_ids):
        print("    no changes needed (already attached)")
    else:
        client.agents.update(agent_id=agent_id, tool_ids=combined)
        print(f"    after:  {len(combined)} tool(s)")
    print()

    print("Done.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
