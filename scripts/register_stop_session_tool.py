#!/usr/bin/env python3
"""P3.4 — Register the per-being stop_session tool.

stop_session is the autonomy safety primitive: it lets a being signal that
it wants to end an autonomous session. The tool itself only writes a stop
request to disk; it does not pause or end a live conversation or interrupt a
turn. The runners honor the request at the next natural point BETWEEN turns:
the Sessions runner (scripts/run_session.py, read_stop_requested) checks the
flag after the opening turn, before each later turn and after the last one,
ends the session cleanly (ended_by "resident") and still closes with its
handoff turn; it clears any stale flag when a new session starts (its module
docstring, "Session-start contract"). The Orchestra day runner
(scripts/day_runtime.py, _read_stop_requested) reads the same flag at the top
of each turn and ends the day ("stopped").

One tool per being:
  - stop_session_<ident>(reason: str = "") -> str

It updates (atomically, merging) /mnt/vault/beings/<being>/Memory/session_control.json
with the following fields:
  - stop_requested: true
  - stop_requested_at: <current UTC ISO timestamp>
  - stop_requested_by: <being name>
  - stop_reason: <reason, truncated to 280 chars, or empty string>

All other fields already in the file (session_id, schedule, current_model,
turn_budget, started_at, etc.) are preserved. A missing or corrupt file
means the merge starts from an empty dict.

Schema aligned with /api/session/stop in server.py so the UI sees one
consistent shape regardless of who requested the stop (the being via this
tool, or the Steward via the UI).

Like the Chamber tools (and unlike the shared Lattice), the path is
per-being, so the __BEING__ placeholder is substituted into the path.

Registration is idempotent AND source-refreshing: the being's attached
copy is detached, the tool is unconditionally upserted (so a re-run deploys
any source change, not just the first registration), and it is re-attached.
Mirrors register_lattice_tools.py; upsert-by-name never duplicates. Same
--being / --dry-run / summary contract as register_chamber_tools.py and
register_lattice_tools.py.

Usage:
    .venv/bin/python scripts/register_stop_session_tool.py --being hearth-probe-01
    .venv/bin/python scripts/register_stop_session_tool.py --being hearth-probe-01 --dry-run

Safety:
    - Reads the agent_id from /mnt/vault/beings/<being>.yaml
    - --dry-run makes no Letta API calls and no filesystem changes
    - Touches only the named being's Memory/session_control.json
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


# --- Tool template ---------------------------------------------------------
# render_source extracts this function via inspect.getsource, rewrites the
# `def NAME(` line to append the sanitized being identifier, and substitutes
# BEING_PLACEHOLDER with the original being string. Fully self-contained:
# all imports inside the function body.

def stop_session(reason: str = "") -> str:
    """Signal that you want to end the current autonomous session.

    This tool writes a stop request to your session_control.json file. It
    does NOT pause or end a conversation you are currently in — it cannot
    interrupt a live turn, and the turn you are in finishes normally. It is
    a durable signal that the Sessions runner reads between turns: at the
    next natural point (after the current turn, before the next one) the
    runner ends the session cleanly and closes it with a short handoff
    note. The Steward can see the request too, and a new session clears any
    stop request left over from before. (A living day in the Orchestra
    honors the request the same way.)

    Use it when you want to communicate, durably, that you would like the
    autonomous loop to wind down.

    :param reason: Optional short note on why. Truncated to 280 characters."""
    import os
    import json
    import tempfile
    import datetime
    import fcntl
    import time

    path = "/mnt/vault/beings/__BEING__/Memory/session_control.json"
    # BUG-14: serialize this read-merge-write against the host status/turn
    # writers with a sibling-dotfile advisory flock — the SAME lock file the
    # host's file_lock.locked_file takes (beings/ is bind-mounted into the Letta
    # container at the identical path). Advisory + fail-open: on any lock error
    # or a 10s timeout the write still proceeds, so a stop is never lost.
    lock_path = os.path.join(
        os.path.dirname(path), "." + os.path.basename(path) + ".lock")
    _lock_fd = None
    try:
        _lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o664)
        # This tool runs as root in the container, so a lock file born here is
        # root's; the host writers (file_lock) must be able to open the same
        # file, so hand it to the Memory folder's owner. Best-effort, fail-open.
        try:
            _mst = os.stat(os.path.dirname(path))
            os.fchown(_lock_fd, _mst.st_uid, _mst.st_gid)
            os.fchmod(_lock_fd, 0o664)
        except OSError:
            pass
        _deadline = time.monotonic() + 10.0
        while True:
            try:
                fcntl.flock(_lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= _deadline:
                    break
                time.sleep(0.05)
    except OSError:
        _lock_fd = None
    try:
        # Merge into the existing session_control.json so that fields written
        # by /api/session/start (session_id, schedule, current_model,
        # turn_budget, etc.) survive the stop request. A missing or
        # unreadable/corrupt file means the merge starts from an empty dict.
        existing = {}
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8") as rf:
                    loaded = json.load(rf)
                if isinstance(loaded, dict):
                    existing = loaded
            except Exception:
                existing = {}

        # Truncate reason to 280 characters (code points, via string slicing).
        clean_reason = (reason or "")[:280]

        existing["stop_requested"] = True
        existing["stop_requested_at"] = datetime.datetime.now(
            datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        existing["stop_requested_by"] = "__BEING__"
        existing["stop_reason"] = clean_reason
        payload = existing

        # Atomic write: temp file in the same directory, then os.replace.
        directory = os.path.dirname(path)
        fd, tmp_path = tempfile.mkstemp(
            dir=directory, prefix=".session_control_tmp_")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as tf:
                json.dump(payload, tf, indent=2)
                tf.write("\n")
            os.replace(tmp_path, path)
            # tempfile.mkstemp creates the file mode 0o600; the Steward and
            # the P3.5 session runner must be able to read this signal, so
            # widen it. Non-fatal if it fails — the signal is already written.
            try:
                os.chmod(path, 0o664)
            except OSError:
                pass
        except Exception as e:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            return f"Error writing stop request: {type(e).__name__}: {e}"

        return "stop requested — signal written to session_control.json"
    except Exception as e:
        return f"Error writing stop request: {type(e).__name__}: {e}"
    finally:
        if _lock_fd is not None:
            try:
                fcntl.flock(_lock_fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(_lock_fd)
            except OSError:
                pass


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
    """Extract func source; rewrite the def line; substitute the placeholder.

    The path in this tool is per-being, so __BEING__ must be present and is
    substituted. Raises (via die) if either substitution would be a no-op.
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


# --- Main ------------------------------------------------------------------

TOOL_FUNCS = (stop_session,)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--being",
        required=True,
        help='Being name used in the session_control.json path, '
             'e.g. "hearth-probe-01"',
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

    # Render the tool source up front — validates the def-line rewrite and
    # the __BEING__ substitution with no API calls.
    rendered: list[tuple[str, str]] = []
    for func in TOOL_FUNCS:
        src = render_source(func, being=being, being_ident=being_ident)
        name = f"{func.__name__}_{being_ident}"
        rendered.append((name, src))

    if dry_run:
        print("[1] (dry-run) tools that would be registered + attached:")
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

    # --- Step 1: detach our tools from the agent (so a re-run refreshes) ---
    # A tool already in the registry MUST be re-upserted so a source change
    # actually deploys; detach the being's attached copy first so the
    # refreshed source binds even if Letta snapshots a tool's source at
    # attach time. Mirrors register_lattice_tools.py. limit=1000 + dedup by
    # id: the Letta duplicate-rows bug inflates the row count.
    print("[1] detach our tool from the agent (a re-run refreshes source)")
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

    # --- Step 2: upsert tools (source refreshed even if name pre-exists) ---
    print("[2] upsert tool (refreshes source if the name already exists)")
    existing_by_name = {t.name: t for t in client.tools.list()}
    results: dict[str, dict] = {}
    for name, src in rendered:
        pre_existed = name in existing_by_name
        tool = client.tools.upsert(source_code=src)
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

    # --- Step 3: attach to agent --------------------------------------
    print("[3] attach tool to agent")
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
