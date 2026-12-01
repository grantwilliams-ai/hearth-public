#!/usr/bin/env python3
"""Orphan-archive sweep for the Letta registry, and the archive step every full
teardown shares (sibling to sweep_orphan_blocks.py / sweep_orphan_tools.py).

The gap (verified 2026-10-22, Letta 0.16.8): an agent's archival memory lives
in an ARCHIVE, created on the agent's first archival insert as
"<agent name>'s Archive" and linked to the agent through the archives_agents
junction. Deleting the agent removes the link but NOT the archive
(agent_manager.delete_agent_async leaves it), so every probe or disposable-home
teardown left an archive holding its archival passages, linked to nothing — and
the residue report did not look at archives, so it still read CLEAN. Deleting
an archive removes its passages with it (the ORM declares the passages'
archive_id foreign key ondelete="CASCADE").

How an archive is tied to an agent — by its LINK, never by its name (the
default name can collide between two agents and can be renamed):
  - THIS agent's archives: client.archives.list(agent_id=...). The server joins
    archives_agents on the agent id. It must be asked while the agent is live:
    once the agent is deleted nothing points at its archive any more.
  - Is an archive linked to ANY agent: GET /v1/archives/{id}/agents?limit=1
    over REST (the SDK has no method for this route). It reads the junction
    directly and does not hide agents marked hidden, which agents.list() does
    by default — so a union of per-agent listings over agents.list() could miss
    a hidden agent's link and call its archive an orphan.

Privacy: archive NAMES and counts only — never an archive id, an agent id or a
passage's text (AGENTS §2.1).

Usage:
  sweep_orphan_archives.py            # DRY RUN: count + names of orphans
  sweep_orphan_archives.py --commit   # delete archives linked to no agent
                                      # (each re-checked immediately before)

--commit never deletes an archive linked to an agent, and keeps (for review by
hand) an orphan whose name is the default archive name of a home that is
registered now — that one could hold a being's own archival memory.
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from letta_client import Letta  # noqa: E402

from sweep_orphan_blocks import bounded_list, die, load_env  # noqa: E402

BEINGS_ROOT = Path("/mnt/vault/beings")

# Printed on its own line by a teardown that could not remove (or could not
# check, or could not find) every archive of the entity it removed; the
# Well-Being Center's Remove being and the probe delete route look for it and
# add ARCHIVE_CLEANUP_NOTE to their answer (the WARM_CLEANUP_INCOMPLETE shape).
ARCHIVE_CLEANUP_INCOMPLETE = "ARCHIVE_CLEANUP_INCOMPLETE"
ARCHIVE_CLEANUP_NOTE = (
    "Its archival memory store could not all be removed or checked; "
    "the residue report counts what is left.")


# ── link reads ───────────────────────────────────────────────────────────────

def agent_archive_ids(client, agent_ids) -> list[str]:
    """Ids of the archives LINKED to any of agent_ids (deduplicated, in order).
    Internal only — never printed. Raises on a failed listing; the caller
    decides what an unreadable inventory means."""
    out: list[str] = []
    for aid in agent_ids:
        if not aid:
            continue
        for a in client.archives.list(agent_id=aid):
            arc = getattr(a, "id", None)
            if arc and arc not in out:
                out.append(arc)
    return out


def archive_linked(base_url: str, password: str, archive_id: str) -> bool:
    """True when ANY agent (hidden ones included) is linked to the archive.
    REST-only (GET /v1/archives/{id}/agents is not in the SDK). RAISES on any
    failure — a destructive decision must read an unreadable answer as
    'unknown', never as 'linked to nothing'."""
    req = urllib.request.Request(
        f"{base_url.rstrip('/')}/v1/archives/"
        f"{urllib.parse.quote(archive_id, safe='')}/agents?limit=1",
        headers={"Authorization": f"Bearer {password}"})
    with urllib.request.urlopen(req, timeout=30) as r:
        rows = json.loads(r.read())
    if not isinstance(rows, list):
        raise RuntimeError("unexpected answer listing an archive's agents")
    return bool(rows)


# ── the teardown step ────────────────────────────────────────────────────────

def delete_unlinked_archives(client, base_url: str, password: str,
                             archive_ids) -> dict:
    """Run AFTER the entity's agent(s) are deleted and confirmed gone. For each
    captured archive: still linked to any agent -> RETAINED (shared; never
    deleted); link check unreadable -> RETAINED and counted 'unchecked';
    otherwise deleted ('removed', or 'failed' with the error's type name).
    Never raises — an archive must not undo or block the agent's removal."""
    res = {"total": len(archive_ids), "removed": 0, "shared": 0,
           "failed": 0, "unchecked": 0, "errors": []}
    for arc in archive_ids:
        try:
            linked = archive_linked(base_url, password, arc)
        except Exception as exc:
            res["unchecked"] += 1
            res["errors"].append(type(exc).__name__)
            continue
        if linked:
            res["shared"] += 1
            continue
        try:
            client.archives.delete(arc)
            res["removed"] += 1
        except Exception as exc:
            res["failed"] += 1
            res["errors"].append(type(exc).__name__)
    res["errors"] = sorted(set(res["errors"]))
    return res


def teardown_archives(client, base_url: str, password: str,
                      archive_ids) -> bool:
    """The teardown's archive step and its report (counts and error type names
    only). archive_ids is what agent_archive_ids returned while the agent was
    live, or None when that listing failed. Returns True when an archive of
    this entity may be left behind — and then prints the
    ARCHIVE_CLEANUP_INCOMPLETE line the delete routes look for."""
    if archive_ids is None:
        print("  warning: archives could not be listed before the delete — any "
              "left are counted by the residue report", file=sys.stderr)
        print(ARCHIVE_CLEANUP_INCOMPLETE)
        return True
    if not archive_ids:
        print("  archives: none")
        return False
    r = delete_unlinked_archives(client, base_url, password, archive_ids)
    why = f" ({', '.join(r['errors'])})" if r["errors"] else ""
    if r["failed"]:
        print(f"  warning: {r['failed']} archive(s) could not be removed{why} "
              "— left in place", file=sys.stderr)
    if r["unchecked"]:
        print(f"  warning: {r['unchecked']} archive(s) left in place — could "
              f"not check whether another agent still uses them{why}",
              file=sys.stderr)
    tail = (f" (retained {r['shared']} still linked to another agent — shared, "
            "not deleted)") if r["shared"] else ""
    print(f"  archives: removed {r['removed']}/{r['total']}{tail}")
    if r["failed"] or r["unchecked"]:
        print(ARCHIVE_CLEANUP_INCOMPLETE)
        return True
    return False


# ── the orphan set ───────────────────────────────────────────────────────────

def orphan_archives(client, base_url: str, password: str) -> list:
    """Registry archives linked to zero agents — the one definition of 'orphan
    archive', shared by the residue report and this sweep. Raises on any failed
    read (or a possibly-truncated listing) so no caller acts on a partial view."""
    registry = bounded_list(client.archives.list, "archives")
    return [a for a in registry
            if not archive_linked(base_url, password, getattr(a, "id", None) or "")]


def registered_home_archive_names(beings_root: Path | None = None) -> set[str] | None:
    """The default archive name of every home registered now (a manifest's file
    name; nothing inside a home is read). An orphan carrying one of these names
    may hold a being's own archival memory, so --commit keeps it. Returns None
    when the registry cannot be read; the caller must not authorize deletion."""
    try:
        return {f"{p.stem}'s Archive" for p in (beings_root or BEINGS_ROOT).iterdir()
                if p.is_file() and p.suffix == ".yaml"
                and not p.name.startswith(".")}
    except OSError:
        return None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="Sweep Letta archives linked to no agent.")
    ap.add_argument(
        "--commit", action="store_true",
        help="delete orphan archives (each re-checked as linked to no agent "
             "immediately before deletion). Default is a read-only dry run.")
    args = ap.parse_args(argv)

    env = load_env()
    base_url = env.get("LETTA_BASE_URL", "http://127.0.0.1:8283")
    password = env.get("LETTA_SERVER_PASSWORD")
    client = Letta(base_url=base_url, api_key=password)

    try:
        orphans = orphan_archives(client, base_url, password)
    except Exception as exc:  # never proceed on a partial view of live state
        die(f"could not read live Letta state ({type(exc).__name__}) — aborting")
    homes = registered_home_archive_names()
    if homes is None:
        if args.commit:
            die("could not read the home registry — aborting; no archive deleted")
        print("UNVERIFIABLE — could not read the home registry; "
              "home-name protection cannot be checked. No archive deleted.")
        return 1
    names = sorted((getattr(a, "name", None) or "(unnamed)") for a in orphans)

    print("Orphan-archive sweep — "
          + ("LIVE (--commit)" if args.commit else "DRY RUN (no deletion)"))
    print(f"  orphan archives (linked to no agent): {len(orphans)}")
    for n in names:
        print(f"    - {n}" + ("   [named for a registered home — kept]"
                              if n in homes else ""))

    if not args.commit:
        print("DRY RUN — no archives deleted. Re-run with --commit to delete.")
        return 0

    print(f"Deleting {len(orphans)} orphan archive(s)…")
    removed = kept = refused = failed = 0
    for a in orphans:
        arc = getattr(a, "id", None)
        if not arc:
            kept += 1
            continue
        if (getattr(a, "name", None) or "") in homes:
            kept += 1
            continue
        # Re-check the link now (an archive attached mid-run is no orphan); an
        # unreadable answer is never read as 'linked to nothing'.
        try:
            if archive_linked(base_url, password, arc):
                refused += 1
                print("  refused: an archive is linked to an agent — left in "
                      "place", file=sys.stderr)
                continue
        except Exception as exc:
            print(f"  warning: could not re-check an archive's links "
                  f"({type(exc).__name__}) — skipped", file=sys.stderr)
            kept += 1
            continue
        try:
            client.archives.delete(arc)
            removed += 1
        except Exception as exc:
            print(f"  warning: an archive could not be deleted "
                  f"({type(exc).__name__})", file=sys.stderr)
            failed += 1
    print(f"  removed {removed}, refused (linked) {refused}, kept {kept}, "
          f"failed {failed} (of {len(orphans)})")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
