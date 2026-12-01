#!/usr/bin/env python3
"""Orphan-tool sweep for the Letta registry — the missing half of the residue
tooling (sibling to sweep_orphan_blocks.py).

Every disposable entity in this project has left residue at least once, and
per-probe tool cleanup has been the repeat offender: the 2026-07-15 manual
sweep removed 14 orphan tools by hand, and `probe_filesystem` (from
probes/probe_tool_runtime.py) survived every "full cleanup" since. Teardown
now fail-closes on its OWN entity's tools (GPT-NEW-010 / R2-003), but nothing
name-agnostic swept what older teardowns already leaked — this does.

Orphan derivation (name-agnostic, no hardcoded entity names):
  a registry tool is an ORPHAN iff ALL of
    - tool_type == "custom"           (Letta's own letta_*/builtin rows are
                                       infrastructure, never candidates)
    - attached to ZERO live agents    (union of agents.tools.list, deduped —
                                       raw rows can duplicate on 0.16.x)
    - not a STANDING generic tool     (go_to / leave_room / end_day — the
                                       deliberately bare-named day-runtime
                                       signals from register_runtime_tools;
                                       derived from SIGNAL_FUNCS, not copied)
    - not OWNED by a registered name  (name ends with a registered being's or
                                       probe's ident suffix; a registered
                                       entity's detached tool is repairable
                                       via the tool manager, NOT residue —
                                       reported separately)

Privacy: tool NAMES and counts only (the same surface the tool manager
shows); never tool source, agent ids, or block values (AGENTS §2.1).

Usage:
  sweep_orphan_tools.py              # DRY RUN: report
  sweep_orphan_tools.py --confirmed  # delete orphans (each re-verified
                                     # attached-to-zero immediately before)
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import yaml  # noqa: E402
from letta_client import Letta  # noqa: E402

from sweep_orphan_blocks import load_env, die, bounded_list  # noqa: E402
from register_runtime_tools import sanitize_being_identifier  # noqa: E402
# The deliberately GENERIC (bare, non-suffixed) standing tools: the day signals
# and the web capability's one global page reader. ONE definition, shared with
# per-being teardown (probe_lifecycle), derived from the registrars themselves
# (SIGNAL_FUNCS, register_web_tools.TOOL_NAME) so it can never drift from them.
from standing_tools import STANDING_TOOL_NAMES  # noqa: E402

BEINGS_ROOT = Path("/mnt/vault/beings")
PROBES_ROOT = Path("/mnt/vault/probes")


def registered_names(beings_root: Path = BEINGS_ROOT,
                     probes_root: Path = PROBES_ROOT) -> set[str]:
    """Every currently-registered runtime name: beings/*.yaml + probes/*.yaml
    manifest stems. Loose DIRECTORIES are deliberately not owners here — a
    per-entity tool belongs to a MANIFESTED entity; the operator's staging
    dirs under beings/ have no agents and register no tools."""
    names: set[str] = set()
    for root in (beings_root, probes_root):
        if not root.is_dir():
            continue
        for p in root.iterdir():
            if p.is_file() and p.suffix == ".yaml" and not p.name.startswith("."):
                names.add(p.stem)
    return names


def registered_suffixes(names: set[str]) -> set[str]:
    """The per-entity tool-name suffixes of every registered name
    ('_<sanitized ident>' — the register_journal_tool idiom; the sanitizer
    already maps hyphens/spaces to underscores)."""
    out: set[str] = set()
    for n in names:
        try:
            ident = sanitize_being_identifier(n)
        except (Exception, SystemExit):
            # the registrar's sanitizer die()s (SystemExit) on a name that
            # sanitizes empty — skip such a name, never kill the sweep.
            continue
        if ident:
            out.add("_" + ident)
    return out


def classify_tools(rows: list, attached_ids: set[str],
                   suffixes: set[str],
                   standing: frozenset = STANDING_TOOL_NAMES) -> dict:
    """Pure classifier (unit-testable without a client). rows are deduped
    tool objects with .id/.name/.tool_type. Returns
    {orphans: [...], owned_detached: [...], standing_detached: [...]}."""
    orphans, owned_detached, standing_detached = [], [], []
    for t in rows:
        if getattr(t, "tool_type", None) != "custom":
            continue
        tid = getattr(t, "id", None)
        if tid is None or tid in attached_ids:
            continue
        name = getattr(t, "name", "") or ""
        if name in standing:
            standing_detached.append(t)
        elif any(name.endswith(sfx) for sfx in suffixes):
            owned_detached.append(t)
        else:
            orphans.append(t)
    return {"orphans": orphans, "owned_detached": owned_detached,
            "standing_detached": standing_detached}


# The shared truncation-refusing lister (single definition — the sweepers and
# the residue report must never drift on what "a complete view" means).
_bounded_list = bounded_list


def _dedup_tools(client) -> list:
    """tools.list deduped by id — raw row count is unreliable on 0.16.x
    (duplicate rows; see the letta-tools-list-duplicate-rows finding)."""
    seen: dict = {}
    for t in _bounded_list(client.tools.list, "tools"):
        tid = getattr(t, "id", None)
        if tid is not None:
            seen[tid] = t
    return list(seen.values())


def _live_attached_tool_ids(client) -> set[str]:
    """Union of every live agent's attached tool IDs (deduped). Raises on a
    Letta failure OR a possibly-truncated listing so a caller never acts on a
    partial view (misclassifying an attached tool as an orphan is how
    cross-entity deletion happens)."""
    attached: set[str] = set()
    for a in _bounded_list(client.agents.list, "agents"):
        aid = getattr(a, "id", None)
        if aid is None:
            continue
        for t in _bounded_list(
                lambda limit, _aid=aid: client.agents.tools.list(
                    agent_id=_aid, limit=limit),
                "agent tools"):
            tid = getattr(t, "id", None)
            if tid is not None:
                attached.add(tid)
    return attached


def orphan_tool_report(client) -> dict:
    """The single derivation, reused by residue_report so detection never
    drifts between the sweeper and the audit. Raises on any Letta read
    failure — UNVERIFIABLE is never CLEAN."""
    rows = _dedup_tools(client)
    attached = _live_attached_tool_ids(client)
    suffixes = registered_suffixes(registered_names())
    out = classify_tools(rows, attached, suffixes)
    out["registry_total"] = len(rows)
    out["custom_total"] = sum(
        1 for t in rows if getattr(t, "tool_type", None) == "custom")
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="Sweep orphaned per-entity Letta tools.")
    ap.add_argument(
        "--confirmed", action="store_true",
        help="delete orphans (each re-verified as attached to zero live agents "
             "immediately before deletion). Default is a read-only dry run.")
    args = ap.parse_args()

    env = load_env()
    client = Letta(base_url=env.get("LETTA_BASE_URL", "http://127.0.0.1:8283"),
                   api_key=env.get("LETTA_SERVER_PASSWORD"))
    try:
        rep = orphan_tool_report(client)
    except Exception as exc:
        die(f"could not read live Letta state ({type(exc).__name__}) — aborting")

    orphans = rep["orphans"]
    print("Orphan-tool sweep — "
          + ("LIVE (--confirmed)" if args.confirmed else "DRY RUN (no deletion)"))
    print(f"  registry tools (deduped):  {rep['registry_total']}")
    print(f"  custom tools:              {rep['custom_total']}")
    print(f"  standing generic tools:    {sorted(STANDING_TOOL_NAMES)}")
    print(f"  orphan tools:              {len(orphans)}")
    for t in sorted(orphans, key=lambda t: getattr(t, "name", "") or ""):
        print(f"    - {getattr(t, 'name', '?')}")
    if rep["owned_detached"]:
        print("  detached but OWNED by a registered entity (NOT swept — "
              "re-attach via the tool manager):")
        for t in sorted(rep["owned_detached"],
                        key=lambda t: getattr(t, "name", "") or ""):
            print(f"    - {getattr(t, 'name', '?')}")

    if not args.confirmed:
        print("DRY RUN — no tools deleted. Re-run with --confirmed to delete.")
        return 0

    print(f"Deleting {len(orphans)} orphan tool(s)…")
    removed = skipped = failed = 0
    for t in orphans:
        tid = getattr(t, "id", None)
        if tid is None:
            skipped += 1
            continue
        # Re-derive the live attachment union now (defends against an agent
        # created mid-run) and skip anything that has since become attached.
        try:
            if tid in _live_attached_tool_ids(client):
                skipped += 1
                continue
        except Exception:
            print("  warning: could not re-verify a tool's attachment — skipped",
                  file=sys.stderr)
            skipped += 1
            continue
        try:
            client.tools.delete(tid)
            removed += 1
        except Exception as exc:
            print(f"  warning: {getattr(t, 'name', '?')} could not be deleted "
                  f"({type(exc).__name__})", file=sys.stderr)
            failed += 1
    print(f"  removed {removed}, skipped {skipped}, failed {failed} "
          f"(of {len(orphans)})")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
