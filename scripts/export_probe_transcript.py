#!/usr/bin/env python3
"""P3.6 — Export a probe's chat history to its artifact directory.

Reads the persisted user_message / assistant_message rows from Letta
for a registered probe and writes:

    /mnt/vault/probes/<name>/transcript.md     Markdown transcript
    /mnt/vault/probes/<name>/usage_summary.txt Plain-text turn counts

Then appends one line to /mnt/vault/probes/_lifecycle.log. This is a
read-only script with respect to Letta — no agent state is modified.
A successful export satisfies probe_lifecycle.py's pre-delete
transcript requirement.

Usage:
    .venv/bin/python scripts/export_probe_transcript.py \\
        --name hearth-probe-<slug> [--force]

Safety:
    - Reads LETTA_BASE_URL and LETTA_SERVER_PASSWORD from .env.letta
      (never printed).
    - Refuses to read a probe whose manifest is 'quarantined' or
      'deleted', or whose name lacks 'probe'.
    - Writes only inside /mnt/vault/probes/<name>/ and the lifecycle
      log.
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path

import yaml
from letta_client import Letta

import error_surface  # OCT-04: a failure named by type (+ errno), never its text

REPO_ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = REPO_ROOT / ".env.letta"

PROBES_DIR = Path("/mnt/vault/probes")
LOG_FILE = PROBES_DIR / "_lifecycle.log"


def die(msg: str, code: int = 2) -> None:
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(code)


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


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log_export(name: str, n_turns: int) -> None:
    """Append one ISO-8601 UTC line to the lifecycle log.

    Replicates the probe_lifecycle.py log_action pattern inline. Skips
    silently if PROBES_DIR is absent — same convention.
    """
    if not PROBES_DIR.is_dir():
        return
    try:
        with LOG_FILE.open("a", encoding="utf-8") as fh:
            fh.write(
                f"{utc_now_iso()} | export | {name} | {n_turns} turns\n"
            )
    except OSError as exc:
        print(
            f"warning: could not write lifecycle log: {error_surface.brief(exc)}",
            file=sys.stderr,
        )


def load_manifest(name: str) -> tuple[Path, dict]:
    manifest_path = PROBES_DIR / f"{name}.yaml"
    if not manifest_path.is_file():
        die(f"manifest not found: {manifest_path}")
    try:
        data = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        die(f"could not read manifest {manifest_path}: {error_surface.brief(exc)}")
    if not isinstance(data, dict):
        die(f"manifest is not a YAML mapping: {manifest_path}")
    return manifest_path, data


def normalize_content(content) -> str:
    """Flatten possibly-list message content to a string.

    Mirrors export_chat_history.py's normalize_content: if the SDK
    returns a list of content blocks, concatenate every block's .text
    field; if it returns a plain string (or None), use as-is.
    """
    if isinstance(content, list):
        parts: list[str] = []
        for p in content:
            text = getattr(p, "text", None)
            if text:
                parts.append(text)
        return "".join(parts)
    return content or ""


def format_date(value) -> str | None:
    """Render a message's `date` field as ISO-8601 UTC, best-effort."""
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return str(value)


def sort_key_for_message(msg) -> tuple[int, datetime]:
    """Defensive sort key: missing date sinks to the front of the list."""
    d = getattr(msg, "date", None)
    if isinstance(d, datetime):
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return (1, d)
    return (0, datetime.fromtimestamp(0, tz=timezone.utc))


def render_transcript(name: str, exported_at: str, messages: list) -> str:
    lines: list[str] = []
    lines.append(f"# Probe Transcript: {name}")
    lines.append("")
    lines.append(f"Exported: {exported_at}")
    lines.append("")

    if not messages:
        lines.append("(no turns recorded)")
        lines.append("")
        return "\n".join(lines)

    for idx, msg in enumerate(messages):
        mtype = getattr(msg, "message_type", None)
        if mtype == "user_message":
            heading = "## User"
        elif mtype == "assistant_message":
            heading = "## Assistant"
        else:
            # Filter step should have removed everything else; defensive.
            heading = f"## {mtype or 'Unknown'}"

        lines.append(heading)
        date_str = format_date(getattr(msg, "date", None))
        if date_str:
            lines.append(date_str)
        lines.append("")
        body = normalize_content(getattr(msg, "content", None)).strip()
        lines.append(body if body else "*(empty)*")
        lines.append("")
        if idx < len(messages) - 1:
            lines.append("---")
            lines.append("")

    return "\n".join(lines)


def render_usage_summary(
    name: str,
    agent_id: str,
    exported_at: str,
    user_turns: int,
    assistant_turns: int,
) -> str:
    total = user_turns + assistant_turns
    lines = [
        f"probe:             {name}",
        f"agent_id:          {agent_id}",
        f"exported_at:       {exported_at}",
        f"user_turns:        {user_turns}",
        f"assistant_turns:   {assistant_turns}",
        f"total_turns:       {total}",
    ]
    return "\n".join(lines) + "\n"


def read_messages(client, agent_id: str) -> list:
    """Read the whole persisted history for transcript export, oldest first."""
    return list(client.agents.messages.list(agent_id=agent_id, order="asc"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="export_probe_transcript.py",
        description=(
            "Export a probe's persisted Letta chat history to its "
            "artifact directory."
        ),
    )
    parser.add_argument("--name", required=True)
    parser.add_argument(
        "--force",
        action="store_true",
        help=(
            "Overwrite an existing non-empty transcript.md. Without "
            "this flag, refuses rather than clobbering."
        ),
    )
    args = parser.parse_args(argv)
    name: str = args.name

    if "probe" not in name:
        die(f"refusing export on non-probe name: {name!r}")

    manifest_path, manifest = load_manifest(name)
    status = str(manifest.get("status", ""))
    if status in ("quarantined", "deleted"):
        die(
            f"refusing export: manifest status is {status!r} "
            "(quarantined/deleted probes require Steward review)"
        )

    yaml_agent_id = str(manifest.get("agent_id", "")).strip()
    if not yaml_agent_id:
        die(f"manifest has no agent_id: {manifest_path}")

    artifact_dir = PROBES_DIR / name
    artifact_dir.mkdir(parents=True, exist_ok=True)
    transcript_path = artifact_dir / "transcript.md"
    if (
        transcript_path.is_file()
        and transcript_path.stat().st_size > 0
        and not args.force
    ):
        die(
            f"transcript already exists and is non-empty: "
            f"{transcript_path} (pass --force to overwrite)"
        )

    env = load_env()
    base_url = env.get("LETTA_BASE_URL", "http://127.0.0.1:8283")
    password = env.get("LETTA_SERVER_PASSWORD")
    if not password:
        die("LETTA_SERVER_PASSWORD missing from .env.letta")
    client = Letta(base_url=base_url, api_key=password)

    matches = list(client.agents.list(name=name))
    if not matches:
        die(
            f"no Letta agent named {name!r} found; not attempting export "
            "(manifest may be stale — consider probe_lifecycle.py "
            "quarantine)"
        )
    live_agent_id = matches[0].id
    if live_agent_id != yaml_agent_id:
        die(
            f"agent_id mismatch: YAML={yaml_agent_id!r} "
            f"live={live_agent_id!r} — refusing export, run "
            "probe_lifecycle.py to quarantine"
        )

    messages = read_messages(client, live_agent_id)
    turns = [
        m for m in messages
        if getattr(m, "message_type", None)
        in ("user_message", "assistant_message")
    ]
    turns.sort(key=sort_key_for_message)

    user_turns = sum(
        1 for m in turns
        if getattr(m, "message_type", None) == "user_message"
    )
    assistant_turns = sum(
        1 for m in turns
        if getattr(m, "message_type", None) == "assistant_message"
    )
    total_turns = user_turns + assistant_turns

    exported_at = utc_now_iso()
    transcript_md = render_transcript(name, exported_at, turns)
    transcript_path.write_text(transcript_md, encoding="utf-8")

    usage_summary_path = artifact_dir / "usage_summary.txt"
    usage_summary_path.write_text(
        render_usage_summary(
            name, live_agent_id, exported_at, user_turns, assistant_turns
        ),
        encoding="utf-8",
    )

    log_export(name, total_turns)

    print(f"exported probe transcript: {name}")
    print(f"  artifact_dir: {artifact_dir}")
    print(f"  transcript:   {transcript_path}")
    print(f"  usage:        {usage_summary_path}")
    print(f"  total_turns:  {total_turns} "
          f"(user={user_turns}, assistant={assistant_turns})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
