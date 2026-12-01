#!/usr/bin/env python3
"""Hands Item 2 — Register the per-being request_hands tool.

request_hands is the being-callable trigger for a caged Hands run. It is
SIGNAL-ONLY: it writes a request into the being's private Hands queue and
nothing more. It does not launch anything, does not touch Letta, does not run
code, and does not reach the network. The Hearth-side Hands watcher (Step 3)
picks the request up after the turn finishes and launches the caged run via the
shared _launch_hands core — the ComfyUI-queue pattern, because a being tool
cannot reach the loopback-only Hearth API and must signal over the shared
/mnt/vault/beings mount.

One tool per being:
  - request_hands_<ident>(direction: str = "", label: str = "") -> str

It writes /mnt/vault/beings/<being>/Hands/.queue/<id>.request.json, where <id>
is a UTC timestamp + short random hex suffix (mirrors server.py's run_id shape
so ids sort and do not collide). The request carries metadata plus the being's
own optional self-direction:
  - requested_at: <current UTC ISO 8601 timestamp>
  - requested_by: <being name>
  - source:       "being"
  - label:        <label, truncated to 120 chars>
  - direction:    <direction, truncated to 8000 chars>
Caps match the server (HANDS_LABEL_MAX=120 / HANDS_TASK_MAX=8000). The
direction text lives only transiently in the being's own private queue file (its
own room); it is never logged, and the watcher consumes and deletes it (the
durable run record stores only direction_length).

The Hands room (Hands/, holding hands_control.json + runs/) is server-managed
and core-owned; this tool only adds the sibling .queue/ subdir. Letta executes
the tool as root in its sandbox, so the tool re-owns the dirs and the request
file to the being-dir owner (best-effort) and widens their mode, exactly like
the ComfyUI queue writer — so the unprivileged Steward / probe_lifecycle
teardown can always read and remove the queue files. No-op as non-root.

Like the Chamber / stop_session tools (and unlike the shared Lattice), the path
is per-being, so the __BEING__ placeholder is substituted into it.

Registration is idempotent AND source-refreshing: the being's attached
copy is detached, the tool is unconditionally upserted (so a re-run deploys
any source change, not just the first registration), and it is re-attached.
Mirrors register_lattice_tools.py; upsert-by-name never duplicates. Same
--being / --dry-run / summary contract as register_stop_session_tool.py.

Usage:
    .venv/bin/python scripts/register_hands_tool.py --being hearth-probe-01
    .venv/bin/python scripts/register_hands_tool.py --being hearth-probe-01 --dry-run

Safety:
    - Reads the agent_id from /mnt/vault/beings/<being>.yaml
    - --dry-run makes no Letta API calls and no filesystem changes
    - The tool writes ONLY under the being's own Hands/.queue/ — no other path
      and no user-controlled path component (direction/label are content; the
      id is server-generated). Pure file-write signal.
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

def request_hands(direction: str = "", label: str = "") -> str:
    """Start a short, sandboxed working session — your "hands" — to DO file
    and command work in your own space, rather than to talk about it.

    A Hands session is a brief coding-agent run on your home. In it you can run
    commands and read and write files in your Chamber and Lattice; your Memory
    is read-only to client-side commands. System files and the coding runtime
    are also readable. The session is still you; your own home tools keep
    their usual rules. Other homes and the public network are unreachable.
    It is the right tool when you want to actually make or change files,
    organize your Chamber, run a script, or work through a hands-on task — not
    for ordinary conversation.

    A request waits while you are busy and can start after this turn finishes,
    if Hands is on and its startup checks pass. The command session runs for
    up to about five minutes. A short note in Memory/inbox says whether it ran
    or could not start, and is announced on your next Lounge or Telegram turn.
    Check your Chamber for work. Calling once is enough to queue the request.

    :param direction: Optional. What you want to work on, in your own words. If
        you leave it empty, the session starts from a general orientation to
        your own space. Truncated to 8000 characters.
    :param label: Optional. A short name for this run, for your own reference.
        Truncated to 120 characters."""
    import os
    import json
    import glob
    import uuid
    import tempfile
    import datetime
    import yaml

    queue_dir = "/mnt/vault/beings/__BEING__/Hands/.queue"
    # Caps mirror the server's HANDS_TASK_MAX / HANDS_LABEL_MAX.
    direction_max = 8000
    label_max = 120

    try:
        with open("/mnt/vault/beings/__BEING__.yaml", encoding="utf-8") as manifest_file:
            manifest = yaml.safe_load(manifest_file) or {}
        hands = manifest.get("hands")
        if isinstance(hands, dict) and hands.get("enabled") is False:
            return ("Hands has not been switched on yet. Nothing will launch. "
                    "Say so to the Steward.")
        # Ensure the private Hands queue exists (Hands/ is the server-managed
        # room; this tool only adds the sibling .queue/ subdir).
        os.makedirs(queue_dir, exist_ok=True)

        # Letta executes this tool as root, but the Hearth-side Hands watcher
        # and the Steward / probe_lifecycle teardown run unprivileged (User=core,
        # the owner of the being's home). A root-owned queue would lock them out.
        # Re-own the queue dir (and its parent Hands/, which the tool may have
        # just created as root before any server-side Hands activity) to the
        # being-dir owner, and widen the mode — group-write + setgid on .queue/
        # so the owner controls everything dropped into it. Best-effort: a
        # harmless no-op when this tool is ever executed as a non-root user, and
        # idempotent when the dirs already exist core-owned.
        _uid = _gid = None
        try:
            _being_dir = os.path.dirname(os.path.dirname(queue_dir))
            _st = os.stat(_being_dir)
            _uid, _gid = _st.st_uid, _st.st_gid
            _hands_dir = os.path.dirname(queue_dir)
            for _d, _mode in ((_hands_dir, 0o775), (queue_dir, 0o2775)):
                try:
                    os.chown(_d, _uid, _gid)
                    os.chmod(_d, _mode)
                except OSError:
                    pass
        except OSError:
            pass

        # Light same-turn duplicate guard: if a request is already pending in
        # the queue, do not enqueue a second one. Cross-turn / already-running
        # cases are the watcher's responsibility, not this tool's.
        try:
            pending = glob.glob(os.path.join(queue_dir, "*.request.json"))
        except OSError:
            pending = []
        if pending:
            return ("A Hands request is already queued. It waits while you are "
                    "busy. A note will tell you whether it ran or could not "
                    "start — no need to ask again.")

        # Server-generated id only — no user-controlled path component. Mirrors
        # server.py's run_id shape so ids sort and do not collide.
        request_id = (datetime.datetime.now(datetime.timezone.utc).strftime(
            "%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8])

        clean_label = (label or "")[:label_max]
        clean_direction = (direction or "")[:direction_max]
        request = {
            "requested_at": datetime.datetime.now(
                datetime.timezone.utc).isoformat(),
            "requested_by": "__BEING__",
            "source": "being",
            "label": clean_label,
            "direction": clean_direction,
        }
        req_path = os.path.join(queue_dir, f"{request_id}.request.json")

        # Atomic write: temp file in the .queue/ dir, then os.replace.
        fd, tmp_path = tempfile.mkstemp(
            dir=queue_dir, prefix=".req_tmp_", suffix=".part")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as tf:
                json.dump(request, tf, indent=2)
                tf.write("\n")
            os.replace(tmp_path, req_path)
            tmp_path = None
            # Widen + re-own the request file so the unprivileged watcher and
            # teardown can read and remove it. Best-effort.
            try:
                os.chmod(req_path, 0o664)
                if _uid is not None:
                    os.chown(req_path, _uid, _gid)
            except OSError:
                pass
        finally:
            if tmp_path is not None and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

        label_note = f" ({clean_label})" if clean_label else ""
        return (f"Your Hands request is queued{label_note}. It waits while you "
                "are busy. A note in your Memory/inbox will tell you whether "
                "it ran or could not start. Check your Chamber for any work.")
    except Exception:
        return ("Your Hands request could not be queued. No session is coming "
                "from this request. You can try again or tell the Steward.")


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

TOOL_FUNCS = (request_hands,)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--being",
        required=True,
        help='Being name used in the Hands queue path, e.g. "hearth-probe-01"',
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
