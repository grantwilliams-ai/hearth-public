#!/usr/bin/env python3
"""One-time orphan-block sweep for the Letta registry.

Hearth creates one memory block per agent and attaches it to exactly that
agent (see provisioner.py). Before the probe_lifecycle block-sweep fix
(commit 0f48d24), deleting a probe's agent left its blocks behind, detached
from every agent — orphans. This tool finds those orphans and (only with
--confirmed) deletes them.

Orphan derivation (recon §4): there is no block->agents query in this Letta
version, so orphan status is DERIVED by diffing. Build the union of every live
agent's attached block IDs; any block in the registry whose id is not in that
union is attached to zero live agents — an orphan.

Privacy: labels and counts ONLY. This tool never prints (or logs) a block
value, a block id, or an agent id — those would violate the §2 invariants.

Usage:
  sweep_orphan_blocks.py            # DRY RUN: report orphan counts by label
  sweep_orphan_blocks.py --confirmed  # delete orphans (re-verifies each first)

--confirmed never creates or modifies an agent; it only deletes blocks that it
re-confirms, immediately before each delete, are attached to zero live agents.
"""
from __future__ import annotations

import argparse
import sys
from collections import Counter
from pathlib import Path

import yaml
from letta_client import Letta

ENV_FILE = Path(__file__).resolve().parent.parent / ".env.letta"
# Block labels the provisioner / session runner create as boilerplate; anything
# else is a non-boilerplate named block worth a human glance before deletion.
BOILERPLATE_LABELS = {"persona", "human", "self_state", "threads"}


def die(msg: str) -> "None":
    print(f"error: {msg}", file=sys.stderr)
    raise SystemExit(1)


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


LIST_BOUND = 5000


def bounded_list(fetch, what: str, limit: int = LIST_BOUND) -> list:
    """List with an explicit limit and REFUSE a possibly-truncated page: the
    server caps unlimited list routes, and a silently-partial view under a
    destructive derivation misclassifies attached objects as orphans. Hitting
    the bound raises — callers surface UNVERIFIABLE, never a partial sweep."""
    rows = list(fetch(limit=limit))
    if len(rows) >= limit:
        raise RuntimeError(
            f"{what} listing hit the {limit} bound — refusing a possibly "
            "partial view")
    return rows


def _live_attached_block_ids(client) -> set[str]:
    """Union of every live agent's attached block IDs. Raises on a Letta
    failure OR a possibly-truncated listing so the caller never proceeds on a
    partial/empty union (which would misclassify attached blocks as orphans)."""
    attached: set[str] = set()
    for a in bounded_list(client.agents.list, "agents"):
        aid = getattr(a, "id", None)
        if aid is None:
            continue
        for b in bounded_list(
                lambda limit, _aid=aid: client.agents.blocks.list(
                    agent_id=_aid, limit=limit),
                "agent blocks"):
            bid = getattr(b, "id", None)
            if bid is not None:
                attached.add(bid)
    return attached


def orphan_blocks(client) -> list:
    """Registry blocks attached to zero live agents — the orphan set.

    The single definition of 'orphan block', reused by probe_lifecycle's doctor
    so detection never drifts between the sweeper and the audit. Raises on a
    Letta failure (via _live_attached_block_ids) or a possibly-truncated
    listing so a caller never acts on a partial view of live state."""
    attached = _live_attached_block_ids(client)
    registry = bounded_list(client.blocks.list, "blocks")
    return [b for b in registry if getattr(b, "id", None) not in attached]


def main() -> int:
    ap = argparse.ArgumentParser(description="Sweep orphaned Letta memory blocks.")
    ap.add_argument(
        "--confirmed", action="store_true",
        help="delete orphans (each re-verified as attached to zero live agents "
             "immediately before deletion). Default is a read-only dry run.")
    args = ap.parse_args()

    env = load_env()
    client = Letta(base_url=env.get("LETTA_BASE_URL", "http://127.0.0.1:8283"),
                   api_key=env.get("LETTA_SERVER_PASSWORD"))

    try:
        agents = list(client.agents.list())
        registry = list(client.blocks.list(limit=1000))
        orphans = orphan_blocks(client)
    except Exception as exc:  # never proceed on a partial view of live state
        die(f"could not read live Letta state ({type(exc).__name__}) — aborting")
    by_label = Counter((getattr(b, "label", None) or "(unlabeled)") for b in orphans)
    non_boilerplate = sorted(lbl for lbl in by_label if lbl not in BOILERPLATE_LABELS)

    print("Orphan-block sweep — "
          + ("LIVE (--confirmed)" if args.confirmed else "DRY RUN (no deletion)"))
    print(f"  live agents:            {len(agents)}")
    print(f"  registry blocks total:  {len(registry)}")
    print(f"  orphan blocks total:    {len(orphans)}")
    print("  orphans by label:")
    for label in sorted(by_label):
        print(f"    {by_label[label]:>4}  {label}")
    print("  non-boilerplate labels (not persona/human) — review provenance:")
    if non_boilerplate:
        for label in non_boilerplate:
            print(f"    - {label} ({by_label[label]})")
    else:
        print("    (none)")

    if not args.confirmed:
        print("DRY RUN — no blocks deleted. Re-run with --confirmed to delete.")
        return 0

    # --- Deletion (best-effort per block; re-verify each immediately before). ---
    print(f"Deleting {len(orphans)} orphan block(s)…")
    removed = skipped = failed = 0
    for b in orphans:
        bid = getattr(b, "id", None)
        if bid is None:
            skipped += 1
            continue
        # Re-derive the live union now (defends against an agent created mid-run)
        # and skip any block that has since become attached.
        try:
            if bid in _live_attached_block_ids(client):
                skipped += 1
                continue
        except Exception:
            print("  warning: could not re-verify a block's attachment "
                  "— skipped", file=sys.stderr)
            skipped += 1
            continue
        try:
            client.blocks.delete(bid)
            removed += 1
        except Exception as exc:
            print(f"  warning: a block could not be deleted "
                  f"({type(exc).__name__})", file=sys.stderr)
            failed += 1
    print(f"  removed {removed}, skipped {skipped}, failed {failed} "
          f"(of {len(orphans)})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
