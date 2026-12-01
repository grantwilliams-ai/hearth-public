#!/usr/bin/env python3
"""P3.4 — Reconcile a being's tool attachments against its capability flags.

Reads capabilities from <being>.yaml (via being_config) and brings the
agent's attached tools into line:

  web_search: <bool>  governs Letta's built-in web_search + the Hearth's own
                      guarded page reader read_webpage (register_web_tools.py)
  lattice:    <bool>  governs lattice_list/read/write + find_in_lattice_<being>

A True flag means the governed tools must be attached; a False flag means
they must be detached. Tools already in the desired state are left alone.

Letta's built-in fetch_webpage is RETIRED from the web capability (2026-10-12):
its fallback fetches from inside the Letta container with no check on private
addresses. No Hearth path attaches it, and every reconcile detaches it wherever
it is found, whichever way the flag is set. read_webpage is a Hearth tool, so a
LIVE reconcile that wants the web capability registers it first (an upsert —
the source is refreshed each time); a dry-run registers nothing and says so.

Capabilities NOT enforced here (managed elsewhere):
  autonomous_sessions  — gated by the P3.5 session runner
  telegram_bridge      — managed by the standalone telegram_bridge process

--dry-run makes only read-only Letta calls (list, no attach/detach): it
reads the agent's current tools and prints the actual diff it WOULD apply
(WOULD-DETACH / WOULD-ATTACH / ALREADY-CORRECT). The live run prints the
applied diff (DETACHED / ATTACHED / SKIPPED).

Turn-lease discipline (FIXW5, deep-scan BUG-27): a LIVE run takes the being's
cross-process turn lease (non-blocking, holder "apply-capabilities") around
the whole read+classify+mutate span — the same flock every other mutation
surface holds (HEARTH_STATE §18) — so a reconcile can never interleave with a
live turn. Held -> a legible refusal on stderr and exit code 2; never a
silent wait, never a proceed. --dry-run stays lease-free (read-only, the WBC
plan-route posture). The Transporter's move-in holds the being's lease across the
whole arrival (2026-09-30) and passes it down with --lease-fd; the live reconcile
then runs under that inherited lease (turn_lease.inherited_turn_lease checks the
descriptor against the lease file, its holder record and the lock — never a skip)
instead of taking it anew.

Usage:
    .venv/bin/python scripts/apply_capabilities.py --being hearth-probe-01
    .venv/bin/python scripts/apply_capabilities.py --being hearth-probe-01 --dry-run
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import being_config
import register_web_tools

REPO_ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = REPO_ROOT / ".env.letta"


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


def sanitize_being_identifier(being: str) -> str:
    """Lowercase; space/hyphen/dot -> underscore; strip non [a-z0-9_].

    Matches the sanitization used by the register_*_tools.py scripts.
    """
    s = being.lower()
    s = re.sub(r"[\s\-\.]", "_", s)
    s = re.sub(r"[^a-z0-9_]", "", s)
    return s


def capability_tool_map(being: str) -> dict[str, list[str]]:
    """Map each enforced capability flag to the exact tool names it governs."""
    ident = sanitize_being_identifier(being)
    return {
        # Letta's built-in search + the Hearth's guarded page reader — both
        # global, no per-being suffix
        "web_search": ["web_search", register_web_tools.TOOL_NAME],
        # per-being lattice tools
        "lattice": [
            f"lattice_list_{ident}",
            f"lattice_read_{ident}",
            f"lattice_write_{ident}",
            f"find_in_lattice_{ident}",
        ],
    }


def retired_tool_map() -> dict[str, list[str]]:
    """Tools a capability USED to govern and no Hearth path attaches any more.
    A reconcile detaches each one wherever it is attached, whichever way the
    flag is set, and never attaches it. Today: Letta's built-in fetch_webpage,
    replaced inside the web capability by the Hearth's read_webpage."""
    return {"web_search": [register_web_tools.RETIRED_BUILTIN_FETCH]}


def registrable_tools() -> set[str]:
    """Governed tools the reconcile can put into the registry itself (global
    Hearth tools). A dry-run plans their attach even while the registry does
    not hold them yet; a live run registers them first."""
    return {register_web_tools.TOOL_NAME}


def ensure_capability_tools(client, desired: dict[str, bool],
                            registry: dict) -> None:
    """LIVE runs only: register (upsert — source refreshed) the global Hearth
    tools a wanted capability needs, and record their ids in `registry` (name
    -> id, updated in place). Nothing is registered for a capability that is
    off. Raises whatever the upsert raises; the caller reports it."""
    if desired.get("web_search"):
        registry[register_web_tools.TOOL_NAME] = (
            register_web_tools.ensure_registered(client))


# ── pure reconciliation classifier (shared by the CLI and the apply route) ──
# Canonical intents. Each consumer maps an intent to its own display label
# (the CLI labels below) or to a route's JSON `action`; the classifier itself
# is display-agnostic and does no I/O.
INTENT_ATTACH = "attach"
INTENT_DETACH = "detach"
INTENT_PRESENT_OK = "present_ok"
INTENT_ABSENT_OK = "absent_ok"
INTENT_WARN_MISSING = "warn_missing"


def classify_capabilities(
    tool_map: dict[str, list[str]],
    desired: dict[str, bool],
    attached_names: set[str],
    registry_names: set[str],
    retired: dict[str, list[str]] | None = None,
    registrable: set[str] | None = None,
) -> tuple[list[dict], dict]:
    """Pure reconciliation classifier — no Letta calls, no I/O.

    Inputs: the capability->tool map, the desired flag per capability, the set
    of tool names currently attached to the agent, and the set of tool names
    in the global registry. Two optional inputs: `retired` (capability ->
    tools it no longer governs; one row each, AFTER the governed rows and only
    when the tool is attached — always a detach, whatever the flag says) and
    `registrable` (governed names the caller's apply registers itself — a
    wanted one that is not in the registry yet is still an attach, with a
    note, instead of a warning).

    Returns (decisions, counts):
      decisions — one dict per (capability, tool), in tool_map order, each
        with capability, tool, intent, present (bool), in_registry (bool), and
        an optional bare-text note (the caller parenthesizes / styles it).
      counts — {attach, detach, warnings, before, predicted}: the attach /
        detach tallies, the WARN count, the unique-tool count before, and the
        predicted after-count (before - detach + attach).

    Intent semantics mirror the original main() loop exactly:
      want & attached          -> present_ok    (note "attached")
      want & in registry       -> attach
      want & not in registry    -> warn_missing  (note "not in global registry …")
      not want & attached      -> detach
      not want & not attached   -> absent_ok     (note "absent")
    WARN never moves a count.
    """
    decisions: list[dict] = []
    n_attach = n_detach = n_warn = 0
    for cap, tools in tool_map.items():
        want = desired[cap]
        for tname in tools:
            present = tname in attached_names
            in_registry = tname in registry_names
            note: str | None = None
            if want and present:
                intent = INTENT_PRESENT_OK
                note = "attached"
            elif want and in_registry:
                intent = INTENT_ATTACH
                n_attach += 1
            elif want and registrable and tname in registrable:
                intent = INTENT_ATTACH
                note = "registered first, at apply"
                n_attach += 1
            elif want:
                intent = INTENT_WARN_MISSING
                note = "not in global registry — cannot attach"
                n_warn += 1
            elif present:
                intent = INTENT_DETACH
                n_detach += 1
            else:
                intent = INTENT_ABSENT_OK
                note = "absent"
            decision = {
                "capability": cap,
                "tool": tname,
                "intent": intent,
                "present": present,
                "in_registry": in_registry,
            }
            if note is not None:
                decision["note"] = note
            decisions.append(decision)
    for cap, tools in (retired or {}).items():
        for tname in tools:
            if tname not in attached_names:
                continue
            n_detach += 1
            decisions.append({
                "capability": cap,
                "tool": tname,
                "intent": INTENT_DETACH,
                "present": True,
                "in_registry": tname in registry_names,
                "note": "retired — no longer part of this capability",
            })
    before = len(attached_names)
    counts = {
        "attach": n_attach,
        "detach": n_detach,
        "warnings": n_warn,
        "before": before,
        "predicted": before - n_detach + n_attach,
    }
    return decisions, counts


# Intent -> CLI display label. Two maps because the dry-run and live runs use
# different verbs for the same intents; everything else (note text, ordering,
# the count line) is identical between modes.
DRY_RUN_LABELS = {
    INTENT_ATTACH: "WOULD-ATTACH",
    INTENT_DETACH: "WOULD-DETACH",
    INTENT_PRESENT_OK: "ALREADY-CORRECT",
    INTENT_ABSENT_OK: "ALREADY-CORRECT",
    INTENT_WARN_MISSING: "WARN",
}
LIVE_LABELS = {
    INTENT_ATTACH: "ATTACHED",
    INTENT_DETACH: "DETACHED",
    INTENT_PRESENT_OK: "SKIPPED",
    INTENT_ABSENT_OK: "SKIPPED",
    INTENT_WARN_MISSING: "WARN",
}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--being", required=True,
                        help='Being name, e.g. "hearth-probe-01"')
    parser.add_argument("--dry-run", action="store_true",
                        help="Read-only: print the diff that WOULD be applied; "
                             "make no attach/detach calls.")
    parser.add_argument("--lease-fd", type=int, default=None,
                        help="Move-in only: a descriptor of this being's turn "
                             "lease that the CALLER holds and passed down "
                             "(pass_fds). The live reconcile runs under it — "
                             "checked against the lease file, its holder "
                             "record and the lock, never skipped — "
                             "instead of taking the lease anew.")
    args = parser.parse_args()

    being = args.being.strip()
    if not being:
        die("--being must be non-empty")

    # Config read is filesystem-only. being_config fails closed.
    try:
        being_config.load(being)
    except (FileNotFoundError, ValueError) as e:
        die(str(e))

    tool_map = capability_tool_map(being)
    print(f"being:  {being!r}")
    print(f"mode:   {'DRY-RUN' if args.dry_run else 'LIVE'}")
    print()
    print("enforced capabilities:")
    desired: dict[str, bool] = {}
    for cap in tool_map:
        val = being_config.capability(being, cap)
        desired[cap] = val
        print(f"  {cap} = {val}")
    print("  (autonomous_sessions, telegram_bridge: not enforced here — "
          "managed by the P3.5 runner / telegram_bridge process)")
    print()

    # Connect to Letta. Dry-run uses only read-only calls (list); the live
    # run additionally calls attach/detach.
    from letta_client import Letta
    env = load_env()
    base_url = env.get("LETTA_BASE_URL", "http://127.0.0.1:8283")
    password = env.get("LETTA_SERVER_PASSWORD")
    if not password:
        die("LETTA_SERVER_PASSWORD missing from .env.letta")
    agent_id = being_config.agent_id_for(being)   # not echoed
    client = Letta(base_url=base_url, api_key=password)

    def attached_map() -> dict[str, str]:
        """name -> id for the agent's currently attached tools (deduped).

        limit=1000: agents.tools.list() paginates and the duplicate-rows
        Letta bug inflates the row count (Step 4 carry-forward).
        """
        m: dict[str, str] = {}
        for t in client.agents.tools.list(agent_id=agent_id, limit=1000):
            m[t.name] = t.id
        return m

    def reconcile() -> None:
        # The whole read+classify+mutate span. On a LIVE run this executes
        # UNDER the turn lease (below) so the read the classification is built
        # on and the attach/detach it drives cannot interleave with a turn.
        before = attached_map()
        before_count = len(before)
        registry = {t.name: t.id for t in client.tools.list()}
        if not args.dry_run:
            # A Hearth-owned governed tool is registered (source refreshed)
            # before it can be attached; a dry-run never writes the registry.
            try:
                ensure_capability_tools(client, desired, registry)
            except Exception as e:
                die("could not register the web page reader "
                    f"({type(e).__name__}) — nothing was attached or "
                    "detached; run again")

        # Pure classification is shared with the (forthcoming) apply route; the
        # CLI below is just a renderer over it. Sets of names only — the ids stay
        # in `before` / `registry` for the live attach/detach lookups.
        decisions, counts = classify_capabilities(
            tool_map, desired, set(before), set(registry),
            retired=retired_tool_map(), registrable=registrable_tools())

        labels = DRY_RUN_LABELS if args.dry_run else LIVE_LABELS
        print("[dry-run reconcile — read-only]" if args.dry_run else "[reconcile]")
        for d in decisions:
            tname = d["tool"]
            intent = d["intent"]
            # Live run performs the mutation before printing the label — the same
            # per-tool ordering as before the refactor.
            if not args.dry_run:
                if intent == INTENT_ATTACH:
                    client.agents.tools.attach(registry[tname], agent_id=agent_id)
                elif intent == INTENT_DETACH:
                    client.agents.tools.detach(before[tname], agent_id=agent_id)
            note = f"({d['note']})" if d.get("note") else ""
            print(f"  [{labels[intent]:<15}] {tname} {note}".rstrip())
        print()

        if args.dry_run:
            print(f"unique tool count: {before_count} -> {counts['predicted']} (predicted)")
            print("Done (dry-run — no changes made).")
        else:
            after = attached_map()
            print(f"unique tool count: {before_count} -> {len(after)}")
            print("Done.")

    if args.dry_run:
        # Read-only: no lease (the WBC plan-route posture) — a dry-run must
        # stay usable for inspection while a being is mid-turn.
        reconcile()
    else:
        # FIXW5 (deep-scan BUG-27): the LIVE reconcile holds the being's
        # cross-process turn lease — the same flock the converse owner,
        # Sessions, the Orchestra day, Hands, and every WBC apply route hold
        # (HEARTH_STATE §18) — so it can never interleave with a live turn.
        # Non-blocking BY DESIGN: held -> a legible refusal + rc 2 via die(),
        # never a silent wait, never a proceed. Hand-runs take the lease here;
        # the one caller that holds it around this CLI — the Transporter's
        # move-in, whose equip step runs inside the arrival's lease — passes
        # it down with --lease-fd, so this cannot self-deadlock. A refusal
        # surfaces in a move-in as the honest equip-failed verdict, whose
        # remedy is a re-run (MOVE_IN_RUNBOOK verdict table).
        from turn_lease import LeaseBusy, inherited_turn_lease, turn_lease
        if args.lease_fd is not None:
            try:
                with inherited_turn_lease(being, args.lease_fd):
                    reconcile()
            except LeaseBusy as e:
                die(f"{being!r}: the caller's turn lease could not be confirmed "
                    f"({e}) — reconcile refused")
        else:
            try:
                with turn_lease(being, "apply-capabilities", blocking=False):
                    reconcile()
            except LeaseBusy:
                die(f"{being!r} is mid-turn (turn lease held) — reconcile "
                    "refused; try again when the turn completes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
