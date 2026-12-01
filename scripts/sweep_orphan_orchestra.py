#!/usr/bin/env python3
"""Sweep orphaned per-being Orchestra artifacts under /mnt/vault/orchestra/.

The Orchestra control plane keeps per-being files keyed by the being's safe
name: leases/<name>.lease, floor/<name>.json, pauses/<name>.json, and the
ledger/<name>/ + runlogs/<name>/ (and flat runlogs/<name>__<date>.log) dirs.
When an entity is torn down by a path that does NOT sweep these (the historical
being_lifecycle gap), they survive as orphans — a name with no live scaffold.

This is the Orchestra counterpart to sweep_orphan_blocks.py: same shape (DRY-RUN
by default; --confirmed to act), and it REUSES the detection + removal that
probe_lifecycle already owns (find_orphan_orchestra + _remove_orchestra_artifacts)
so there is one definition of "orphan" and one guarded remover.

An orphan = an Orchestra artifact whose <name> is not in the scaffold owner set
(beings/*.yaml stems ∪ beings/* dirs — a probe scaffold counts). Filesystem-only;
no Letta call. Privacy: being names + counts only (names are public identifiers).

Usage:
  sweep_orphan_orchestra.py            # DRY RUN: list orphan artifacts by name
  sweep_orphan_orchestra.py --confirmed  # remove them (re-derives the orphan set first)
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import probe_lifecycle as pl  # noqa: E402

# Permissive-but-safe name guard handed to _remove_orchestra_artifacts: it must
# accept BOTH a probe name (hearth-probe-<slug>) and a being name (<name>), while
# _remove_orchestra_path's path guards (resolved parent + leaf match, no symlink)
# remain the real safety. Mirrors orchestra_common's safe-name charset.
NAME_RE = re.compile(r"[A-Za-z0-9._-]+\Z")


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Sweep orphaned per-being Orchestra artifacts.")
    ap.add_argument(
        "--confirmed", action="store_true",
        help="remove orphan artifacts (the orphan set is re-derived immediately "
             "before removal). Default is a read-only dry run.")
    args = ap.parse_args()

    orphans = pl.find_orphan_orchestra()
    by_name: dict[str, set[str]] = {}
    for kind, nm in orphans:
        by_name.setdefault(nm, set()).add(kind)

    print("Orphan-Orchestra sweep — "
          + ("LIVE (--confirmed)" if args.confirmed else "DRY RUN (no deletion)"))
    print(f"  orphan artifacts total: {len(orphans)} across {len(by_name)} name(s)")
    print("  by name (no live being scaffold):")
    for nm in sorted(by_name):
        print(f"    - {nm}: {', '.join(sorted(by_name[nm]))}")
    if not by_name:
        print("    none")

    if not args.confirmed:
        print("DRY RUN — nothing removed. Re-run with --confirmed to remove.")
        return 0

    # Re-derive the orphan set now (defends against a scaffold appearing
    # mid-run); only sweep names still orphaned. Each name goes through
    # probe_lifecycle's guarded _remove_orchestra_artifacts.
    still = {nm for _k, nm in pl.find_orphan_orchestra()}
    swept = 0
    for nm in sorted(by_name):
        if nm not in still:
            print(f"  SKIP {nm} — a scaffold appeared; no longer orphaned")
            continue
        if not NAME_RE.match(nm):
            print(f"  SKIP {nm} — fails the name guard", file=sys.stderr)
            continue
        pl._remove_orchestra_artifacts(nm, dry_run=False, name_re=NAME_RE)
        swept += 1
    print(f"  swept {swept} orphan name(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
