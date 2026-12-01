#!/usr/bin/env python3
"""P3.3 — Export a being's chat history to a markdown archive.

Reads persisted messages from Letta and renders them as a readable
markdown archive saved into the being's /Memory/ folder, where the
being can read it through their extended legacy reader by passing
the archive filename.

This is a Steward-side tool. It does not delete or modify anything
in Letta — export only, always.

Usage:
    .venv/bin/python scripts/export_chat_history.py \\
        --being hearth-probe-01 \\
        --month 2026-05

    .venv/bin/python scripts/export_chat_history.py \\
        --being hearth-probe-01 \\
        --from 2026-05-01 --to 2026-05-13

    .venv/bin/python scripts/export_chat_history.py \\
        --being hearth-probe-01 \\
        --all

    .venv/bin/python scripts/export_chat_history.py \\
        --being hearth-probe-01 \\
        --all \\
        --output my_full_archive.md \\
        --include-reasoning \\
        --force

Date semantics: all CLI dates are interpreted as UTC.
  --month YYYY-MM covers [first second of month, first second of
  next month) — end exclusive.
  --from YYYY-MM-DD --to YYYY-MM-DD covers [start-of-from-date,
  start-of-(to-date + 1 day)) — both end dates inclusive.
  --all skips date filtering entirely and includes every persisted
  message (still filtered by message_type).

Exactly one of --all, --month, or the --from/--to pair must be given.

Output: /mnt/vault/beings/<being>/Memory/<being>_Archive_<range>.md
  --all form:       <being>_Archive_FULL.md
  --month form:     <being>_Archive_YYYY-MM.md
  --from/--to form: <being>_Archive_YYYY-MM-DD_to_YYYY-MM-DD.md
  --output overrides the filename. Bare filename → inside Memory.
  Absolute or relative-with-separators paths are validated to stay
  inside the being's Memory folder; escapes exit with code 2.

Refuses to overwrite an existing archive unless --force is given.
Refuses (exit 1) if the selected scope contains no messages.

Mid-turn boundaries: under --month or --from/--to, messages are
filtered by UTC timestamp; a conversational turn that crosses a
date boundary may be split across two archive files. --all is
unaffected.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml
from letta_client import Letta

import being_config
import conversation_history
import error_surface  # OCT-04: no exception text in what a caller captures

REPO_ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = REPO_ROOT / ".env.letta"
PROBE_ID_FILE = REPO_ROOT / "scripts" / "probe_agent_id.txt"
# What the entry boundary names if main() fails (OCT-04): stage + being name.
_ENTRY: dict = {"stage": "chat_export", "being": None}
BEINGS_ROOT = Path("/mnt/vault/beings")
PROBE_NAME_RE = re.compile(r"hearth-probe-[a-z0-9-]+\Z")

ARG_VALUE_CAP = 60
# How long the archive may spend naming each reply's model (the Hearth's
# export route allows the whole run 600 s).
EXPORT_STEP_BUDGET_S = 120.0


# --- Helpers ---------------------------------------------------------------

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


def resolve_agent_id_from_yaml(being: str) -> str | None:
    """Top-level agent_id from /mnt/vault/beings/<being>.yaml via yaml.safe_load.

    HR-011, the BUG-50 pattern (export_af_snapshot.read_being_yaml): the old
    flat line parser matched an `agent_id:` line at ANY depth, so a nested
    occurrence (e.g. under a future `runtime:` block) could shadow the
    top-level value — worst case ANOTHER agent's history exported into this
    being's Memory. Only the top-level scalar counts; nested mappings never
    shadow. A manifest that exists but won't parse, or parses to a
    non-mapping, dies — fail closed, never fall through to the probe file on
    a corrupt manifest. None if the YAML is absent or carries no top-level
    scalar agent_id (the probe-file fallback / real-being die() in
    resolve_agent_id behave exactly as before)."""
    yaml_path = BEINGS_ROOT / f"{being}.yaml"
    if not yaml_path.is_file():
        return None
    try:
        doc = yaml.safe_load(yaml_path.read_text()) or {}
    except yaml.YAMLError:
        die(f"being YAML is not valid YAML: {yaml_path}")
    if not isinstance(doc, dict):
        die(f"being YAML is not a mapping: {yaml_path}")
    value = doc.get("agent_id")
    if isinstance(value, (str, int)):
        return str(value).strip() or None
    return None


def resolve_agent_id(arg: str | None, being: str) -> str:
    """Resolve in priority order: --agent-id (refused when it disagrees with the
    manifest's agent_id), then beings/<being>.yaml, then the
    probe_agent_id.txt fallback (the BUG-07 pattern). The Hearth resolves the id
    INTERNALLY from the being manifest so it never rides subprocess argv (BUG-57:
    /proc/<pid>/cmdline is world-readable — the channel SEC-002 closed for Hands).
    The probe-file fallback is GATED on a hearth-probe-* name; a real being with
    no --agent-id and no YAML dies rather than attach to a stale probe id."""
    from_yaml = resolve_agent_id_from_yaml(being)
    if arg:
        # K-S3: the archive lands in THIS being's Memory, so when the being's
        # manifest names its agent, a different --agent-id is refused (it would
        # write another being's history into this being's own folder).
        if from_yaml and arg.strip() != from_yaml:
            die(f"--agent-id does not match the agent in beings/{being}.yaml — "
                "refusing: that would write another being's history into "
                f"{being}'s Memory (drop --agent-id to use the manifest's)")
        return arg.strip()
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
    """Match register_*.py sanitization exactly."""
    s = being.lower()
    s = re.sub(r"[\s\-\.]", "_", s)
    s = re.sub(r"[^a-z0-9_]", "", s)
    if not s:
        die(f"--being {being!r} sanitizes to an empty identifier")
    return s


# --- Date parsing ----------------------------------------------------------

def parse_iso_date(s: str) -> datetime:
    """Parse YYYY-MM-DD into a tz-aware (UTC) midnight datetime."""
    try:
        d = datetime.strptime(s.strip(), "%Y-%m-%d")
    except ValueError:
        die(f"invalid date {s!r}; expected YYYY-MM-DD")
    return d.replace(tzinfo=timezone.utc)


def parse_month(s: str) -> tuple[datetime, datetime]:
    """Parse YYYY-MM into (start, end) tz-aware UTC datetimes.
    End is exclusive — first second of the following month.
    """
    try:
        d = datetime.strptime(s.strip(), "%Y-%m")
    except ValueError:
        die(f"invalid month {s!r}; expected YYYY-MM")
    start = d.replace(tzinfo=timezone.utc)
    if start.month == 12:
        end = start.replace(year=start.year + 1, month=1)
    else:
        end = start.replace(month=start.month + 1)
    return start, end


def resolve_range(args: argparse.Namespace) -> tuple[datetime, datetime, str]:
    """Return (start_dt, end_dt, range_label). End is exclusive."""
    has_from = bool(args.from_)
    has_to = bool(args.to)
    if args.month and (has_from or has_to):
        die("--month and --from/--to are mutually exclusive")
    if has_from != has_to:
        die("--from and --to must be used together")
    if args.month:
        start, end = parse_month(args.month)
        return start, end, args.month
    if has_from and has_to:
        start = parse_iso_date(args.from_)
        end_inclusive = parse_iso_date(args.to)
        if end_inclusive < start:
            die(f"--to {args.to} is before --from {args.from_}")
        end = end_inclusive + timedelta(days=1)  # exclusive
        return start, end, f"{args.from_}_to_{args.to}"
    die("must specify either --all, --month YYYY-MM, or both --from and --to")


def resolve_output_path(
    output_arg: str | None,
    memory_dir: Path,
    default_filename: str,
) -> Path:
    """Resolve the target archive path and verify it stays inside memory_dir.

    output_arg may be None (use default_filename), a bare filename, an
    absolute path, or a relative path with separators. Symlinks are
    resolved and containment is applied to the target. Exits via
    die(..., code=2) if the resolved path escapes memory_dir or names
    an existing directory.
    """
    memory_resolved = memory_dir.resolve(strict=False)
    if output_arg is None:
        candidate = memory_dir / default_filename
    else:
        p = Path(output_arg)
        candidate = p if p.is_absolute() else (memory_dir / output_arg)
    resolved = candidate.resolve(strict=False)
    if resolved.is_dir():
        die(f"--output target is an existing directory: {resolved}", code=2)
    try:
        resolved.relative_to(memory_resolved)
    except ValueError:
        die(
            f"--output target resolves outside the Memory folder: "
            f"{resolved} not under {memory_resolved}",
            code=2,
        )
    return resolved


# --- Message rendering ----------------------------------------------------

def normalize_content(content) -> str:
    """Flatten possibly-list content to a string. Matches server.py."""
    if isinstance(content, list):
        parts: list[str] = []
        for p in content:
            text = getattr(p, "text", None)
            if text:
                parts.append(text)
        return "".join(parts)
    return content or ""


def strip_being_suffix(tool_name: str, being_ident: str) -> str:
    """Strip the trailing _<being_ident> from per-being tool names."""
    suffix = f"_{being_ident}"
    if tool_name.endswith(suffix):
        return tool_name[: -len(suffix)]
    return tool_name


def truncate(s: str, cap: int = ARG_VALUE_CAP) -> str:
    s = s.replace("\n", " ").strip()
    if len(s) > cap:
        return s[:cap].rstrip() + "..."
    return s


def render_tool_indicator(msg, being_ident: str) -> str | None:
    """Render a tool_call_message as a single-line bracketed indicator.

    Formats:
      [tool_name]                              — no args
      [tool_name — "value"]                    — single string arg
      [tool_name — "filename": "content..."]   — chamber_write special case
      [tool_name — name1="val1", name2="val2"] — multi-arg fallback
    Per-being suffixes (e.g. _hearth_probe_01) are stripped.
    """
    tc = getattr(msg, "tool_call", None)
    if tc is None:
        return None
    name = getattr(tc, "name", None) or "<unknown>"
    bare = strip_being_suffix(name, being_ident)
    raw_args = getattr(tc, "arguments", None) or "{}"
    try:
        args_dict = json.loads(raw_args)
    except (ValueError, TypeError):
        return f"[{bare} — {truncate(str(raw_args))}]"
    if not isinstance(args_dict, dict) or not args_dict:
        return f"[{bare}]"

    # Single arg: show value alone.
    if len(args_dict) == 1:
        only_val = next(iter(args_dict.values()))
        if isinstance(only_val, str):
            return f"[{bare} — \"{truncate(only_val)}\"]"
        return f"[{bare} — {truncate(json.dumps(only_val))}]"

    # chamber_write: filename + content; primary payload is content.
    if bare == "chamber_write" and "filename" in args_dict and "content" in args_dict:
        fn = truncate(str(args_dict["filename"]), 40)
        cv = truncate(str(args_dict["content"]))
        return f"[{bare} — \"{fn}\": \"{cv}\"]"

    # Generic fallback: name="value" pairs.
    pairs: list[str] = []
    for k, v in args_dict.items():
        if isinstance(v, str):
            pairs.append(f'{k}="{truncate(v, 40)}"')
        else:
            pairs.append(f"{k}={truncate(json.dumps(v), 40)}")
    return f"[{bare} — {truncate(', '.join(pairs), 100)}]"


def format_ts(dt) -> str:
    """Format a tz-aware datetime as 'YYYY-MM-DD HH:MM:SS UTC'."""
    if dt is None:
        return "<no timestamp>"
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


# --- Main ------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(
        description="Export a Letta being's chat history to a markdown archive.",
    )
    parser.add_argument(
        "--being", required=True,
        help='Being name, e.g. "hearth-probe-01"',
    )
    parser.add_argument(
        "--agent-id",
        help="Letta agent ID (default: read scripts/probe_agent_id.txt)",
    )
    parser.add_argument(
        "--month",
        help="YYYY-MM — covers [first second of month, first second of next).",
    )
    parser.add_argument(
        "--from", dest="from_",
        help="YYYY-MM-DD start date (inclusive, UTC). Pair with --to.",
    )
    parser.add_argument(
        "--to",
        help="YYYY-MM-DD end date (inclusive, UTC). Pair with --from.",
    )
    parser.add_argument(
        "--all", dest="all_messages", action="store_true",
        help=(
            "Export every persisted message, no date filter. Mutually "
            "exclusive with --month and --from/--to."
        ),
    )
    parser.add_argument(
        "--output",
        help=(
            "Override the default output filename. Bare filename is "
            "placed in the being's Memory folder; absolute or relative "
            "paths are validated to stay inside Memory."
        ),
    )
    parser.add_argument(
        "--include-reasoning", action="store_true",
        help="Include reasoning_message blocks (default: skip).",
    )
    parser.add_argument(
        "--force", action="store_true",
        help="Overwrite an existing archive file at the target path.",
    )
    parser.add_argument(
        "--lease-fd", type=int, default=None,
        help=(
            "The Hearth's chat export only: a descriptor of this being's turn "
            "lease that the CALLER holds and passed down (pass_fds). It is "
            "confirmed — against the lease file, its holder record and the "
            "lock, never skipped — before any history is read, and kept "
            "through the archive's atomic replace."
        ),
    )
    args = parser.parse_args()

    being = args.being.strip()
    if not being:
        die("--being must be non-empty")
    if "/" in being or ".." in being:
        die(f"--being contains illegal characters: {being!r}")
    _ENTRY["being"] = being
    being_ident = sanitize_being_identifier(being)

    env = load_env()
    base_url = env.get("LETTA_BASE_URL", "http://127.0.0.1:8283")
    password = env.get("LETTA_SERVER_PASSWORD")
    if not password:
        die("LETTA_SERVER_PASSWORD missing from .env.letta")

    agent_id = resolve_agent_id(args.agent_id, being)

    if args.all_messages:
        if args.month or args.from_ or args.to:
            die("--all is mutually exclusive with --month and --from/--to")
        start_dt = end_dt = None
        range_label = "FULL"
        default_filename = f"{being}_Archive_FULL.md"
    else:
        start_dt, end_dt, range_label = resolve_range(args)
        default_filename = f"{being}_Archive_{range_label}.md"

    archive_dir = BEINGS_ROOT / being / "Memory"
    if not archive_dir.is_dir():
        die(f"memory directory not found: {archive_dir}")
    archive_path = resolve_output_path(args.output, archive_dir, default_filename)

    if archive_path.exists() and not args.force:
        die(
            f"archive already exists: {archive_path}\n"
            f"  use --force to overwrite",
            code=1,
        )

    # AGENTS.md §2.1: do not echo agent_id.
    print(f"being:      {being!r}")
    if args.all_messages:
        print("range:      FULL (all persisted messages, no date filter)")
    else:
        print(f"range:      {start_dt.isoformat()} → {end_dt.isoformat()} (end exclusive)")
    print(f"target:     {archive_path}")
    print(f"reasoning:  {'INCLUDED' if args.include_reasoning else 'skipped'}")
    print()

    client = Letta(base_url=base_url, api_key=password)

    # P2-S7 fix round 2: the Hearth's export hands its held turn lease down
    # (--lease-fd, the move-in → apply_capabilities.py pattern). Confirm it
    # BEFORE reading any history — turn_lease.inherited_turn_lease checks the
    # descriptor against the lease file, its holder record and the lock — and
    # keep it through the atomic replace below. The descriptor stays open in
    # this process until it exits, so the being stays held even if the Hearth
    # dies mid-export. Not handed one (a hand-run): no lease, as before.
    lease_hold = contextlib.ExitStack()
    if args.lease_fd is not None:
        from turn_lease import LeaseBusy, inherited_turn_lease
        try:
            lease_hold.enter_context(inherited_turn_lease(being, args.lease_fd))
        except LeaseBusy:
            # A fixed sentence (OCT-04: no exception text in what a caller
            # captures); the route reads only the exit code.
            die(f"{being!r}: the caller's turn lease could not be confirmed — "
                "export refused")

    print("[1] fetch messages from Letta")
    try:
        target = being_config.primary_conversation(being)
        conversation_id = being_config.primary_conversation_id(being)
        messages = conversation_history.list_visible_messages(
            client, agent_id, mode=target["mode"],
            conversation_id=conversation_id)
    except Exception as e:
        die(f"messages.list failed: {error_surface.brief(e)}", code=1)
    print(f"    {len(messages)} total persisted message(s)")

    # Filter by message type and date range.
    keep_types = {"user_message", "assistant_message", "tool_call_message"}
    if args.include_reasoning:
        keep_types |= {"reasoning_message", "hidden_reasoning_message"}

    in_range = []
    counts: dict[str, int] = {}
    for m in messages:
        mt = getattr(m, "message_type", None)
        if mt not in keep_types:
            continue
        if not args.all_messages:
            d = getattr(m, "date", None)
            if d is None:
                continue
            if d < start_dt or d >= end_dt:
                continue
        in_range.append(m)
        counts[mt] = counts.get(mt, 0) + 1

    print(f"    {len(in_range)} message(s) in range")
    for t in sorted(counts):
        print(f"      {t}: {counts[t]}")
    print()

    if not in_range:
        die(
            f"no messages found in range {range_label} for {being} — "
            f"nothing to write",
            code=1,
        )

    # Which model wrote each reply, from Letta's record of its step; a reply
    # with none (a moved-in turn, or a record not read within the budget) is
    # written without a name. The budget keeps the archive well inside the
    # caller's time limit, under the lease.
    models = conversation_history.step_models(
        client, [conversation_history.reply_step_id(m) for m in in_range],
        budget_s=EXPORT_STEP_BUDGET_S)
    named = sum(1 for h in models.values() if h)
    print(f"    {named} reply model name(s) read from Letta")

    # Render markdown body.
    print("[2] render markdown")
    out: list[str] = []
    if args.all_messages:
        out.append(f"# {being} — Chat archive (FULL)")
    else:
        out.append(f"# {being} — Chat archive ({range_label})")
    out.append("")
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    out.append(f"Generated {now_utc}.")
    if args.all_messages:
        out.append("Includes all available messages in the declared Primary Conversation.")
    else:
        out.append(
            f"Date range: {start_dt.isoformat()} to {end_dt.isoformat()} "
            f"(end exclusive)."
        )
    summary: list[str] = []
    for t in ("user_message", "assistant_message", "tool_call_message",
              "reasoning_message", "hidden_reasoning_message"):
        if counts.get(t):
            summary.append(f"{counts[t]} {t.replace('_message', '')}")
    out.append(f"Messages included: {len(in_range)} ({', '.join(summary)}).")
    out.append("")
    out.append(
        "Note: on Letta 0.16.7 a compaction summary is persisted as a "
        "user-role message with no distinct message_type, so it cannot be "
        'told apart from a genuine human turn. Entries labelled "User" below '
        "may therefore include such auto-generated summaries, not only "
        "messages a person typed. This archive does not relabel or filter "
        "them; treat User-attributed text with that caveat in mind."
    )
    out.append("")
    if not args.all_messages:
        out.append(
            "Note: messages are filtered by UTC timestamp; a conversational "
            "turn that crosses a date boundary may be split across two "
            "archive files."
        )
        out.append("")
    out.append("---")
    out.append("")

    for m in in_range:
        mt = getattr(m, "message_type", None)
        ts = format_ts(getattr(m, "date", None))

        if mt == "user_message":
            content = normalize_content(getattr(m, "content", None))
            out.append(f"## {ts} — User")
            out.append("")
            out.append(content.rstrip() or "*(empty)*")
            out.append("")

        elif mt == "assistant_message":
            content = normalize_content(getattr(m, "content", None))
            handle = models.get(conversation_history.reply_step_id(m))
            out.append(f"## {ts} — Assistant · {handle}" if handle
                       else f"## {ts} — Assistant")
            out.append("")
            out.append(content.rstrip() or "*(empty)*")
            out.append("")

        elif mt == "tool_call_message":
            indicator = render_tool_indicator(m, being_ident)
            if indicator:
                out.append(indicator)
                out.append("")

        elif mt in ("reasoning_message", "hidden_reasoning_message"):
            reasoning = getattr(m, "reasoning", None) or ""
            if not reasoning.strip():
                continue
            out.append(f"### {ts} — Reasoning")
            out.append("")
            out.append(reasoning.rstrip())
            out.append("")

    body = "\n".join(out).rstrip() + "\n"

    # Atomic write: tempfile + rename (same dir → same filesystem → real rename).
    print("[3] atomic write")
    fd, tmp_path = tempfile.mkstemp(
        dir=str(archive_path.parent),
        prefix=".archive_tmp_",
        suffix=".md",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(body)
            f.flush()
            os.fsync(f.fileno())   # BUG-49: durable on disk BEFORE the rename
        os.replace(tmp_path, str(archive_path))
    except Exception as e:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        die(f"write failed: {error_surface.brief(e)}", code=1)

    lease_hold.close()   # held through the replace (the descriptor stays open)
    size = archive_path.stat().st_size
    print(f"    wrote {size} bytes to {archive_path}")
    print()
    print("Done.")
    return 0


def entry() -> int:
    """OCT-04: an escaping exception ends in ONE bounded line, never a
    traceback — the manage chat-export route can hand this stderr back, so no
    raw line here either."""
    return error_surface.worker_entry(main, context=_ENTRY, raw_line=False)


if __name__ == "__main__":
    raise SystemExit(entry())
