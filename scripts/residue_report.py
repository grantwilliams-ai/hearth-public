#!/usr/bin/env python3
"""residue_report.py — the ONE authoritative, name-agnostic residue audit.

Why this exists (the standing lesson from the rejected 2026-07-16 rehearsal
plan): every disposable entity in this project left residue — orphan tools,
orphan blocks, leftover lock dotfiles — and every per-probe cleanup REPORTED
SUCCESS, because "full cleanup" was re-invented and self-checked each time,
scoped to whatever its author expected. This command replaces per-probe
assertions: cleanliness is proven by ONE read-only report whose expectations
are derived from the system itself (manifests, the Letta registry's own
tool_type field, the registrars' own standing-tool list) — never from a
hand-written name list.

READ-ONLY. Never creates, mutates, or deletes anything.

Verdict + exit code:
  0  CLEAN         no residue found, every check completed
  1  RESIDUE       at least one residue item found
  2  UNVERIFIABLE  a check could not complete — never reported as clean
                   (the R2-003 rule: unknown is not zero)

What counts as RESIDUE (checked):
  - Letta agents matching no registered being/probe manifest agent_id and not
    a sleeptime worker in a group MANAGED by a registered agent
  - sleeptime groups whose manager is not a registered agent
  - orphan blocks (attached to zero live agents — sweep_orphan_blocks's
    derivation; labels + counts only)
  - orphan custom tools (sweep_orphan_tools's derivation: custom, attached to
    zero agents, not standing, owned by no registered name)
  - orphan archives (archival memory stores linked to zero agents —
    sweep_orphan_archives's derivation; Letta 0.16.8's agent delete leaves an
    agent's archive behind; a count only, never a name)
  - probe scaffold dirs under /mnt/vault/probes/ with no matching manifest
  - lifecycle/manifest lock dotfiles (.NAME.lock / .NAME.yaml.lock) for
    unregistered names under beings/ + probes/
  - Orchestra TRANSIENT control files (leases/floor/pauses) keyed to names
    owning no scaffold (probe_lifecycle.find_orphan_orchestra's derivation,
    narrowed to the transient kinds)
  - turn-store rows (a being's durable turn IDs + dispatch receipts) keyed to
    names owning no scaffold and no manifest — what a home's delete left
    behind before 2026-10-09, or a test run without a private store planted.
    Counted through turn_store.record_counts, which opens the store read-only

Reported as INFO (not residue — operator judgment):
  - loose dirs under beings/ (the operator's staging layer, by design)
  - snapshots/entities + backup .af names not currently registered (a former
    resident's preservation persists BY DESIGN; a disposable's should have
    been swept — the operator can tell which is which)
  - Orchestra ledger/runlogs for unregistered names (historical audit)
  - detached-but-owned tools (repairable via the tool manager)

Privacy: names, labels, and counts only — never block values, tool source,
or raw agent/block ids (AGENTS §2.1).

Usage:  .venv/bin/python scripts/residue_report.py
"""
from __future__ import annotations

import json
import os
import stat
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import yaml  # noqa: E402
from letta_client import Letta  # noqa: E402

import probe_lifecycle as pl  # noqa: E402
import snapshot_create  # noqa: E402 — _af_name_matches: the one exact-boundary .af matcher
import sweep_orphan_archives  # noqa: E402
import sweep_orphan_blocks  # noqa: E402
import sweep_orphan_tools  # noqa: E402
import turn_store  # noqa: E402 — record_counts: a strictly read-only look
import warm_state  # noqa: E402 — sha256(agent id)[:16] names a saved prompt

BEINGS_ROOT = Path("/mnt/vault/beings")
PROBES_ROOT = Path("/mnt/vault/probes")
SNAPSHOTS_ROOT = Path("/mnt/vault/snapshots/entities")
AF_BACKUPS_ROOT = Path("/mnt/vault/backups/letta/agents")

# Orchestra artifact kinds that are TRANSIENT control state (residue when
# unowned) vs historical audit record (INFO when unowned).
TRANSIENT_ORCH_KINDS = {"lease", "floor", "pause"}


# ── expectations (derived, never hand-listed) ────────────────────────────────

def manifest_inventory(beings_root: Path = BEINGS_ROOT,
                       probes_root: Path = PROBES_ROOT) -> dict:
    """{name: agent_id|None} for every registered being + probe manifest.
    A manifest that cannot be parsed is recorded with agent_id None and
    listed in ['unreadable'] — an unreadable manifest makes agent checks
    UNVERIFIABLE rather than silently narrowing expectations. roots_readable
    tracks each directory listing separately: surviving names in one root
    cannot prove absence of owners in an unavailable root."""
    inv: dict = {"beings": {}, "probes": {}, "unreadable": [],
                 "roots_readable": {"beings": False, "probes": False}}
    for root, key in ((beings_root, "beings"), (probes_root, "probes")):
        try:
            entries = sorted(root.iterdir())
        except OSError:
            continue
        inv["roots_readable"][key] = True
        for p in entries:
            if not (p.is_file() and p.suffix == ".yaml"
                    and not p.name.startswith(".")):
                continue
            try:
                doc = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
                aid = doc.get("agent_id") if isinstance(doc, dict) else None
            except Exception:
                inv["unreadable"].append(p.stem)
                aid = None
            inv[key][p.stem] = aid
    return inv


def _all_groups(base_url: str, password: str) -> list[dict]:
    """ALL managed-group rows over REST (the SDK exposes no groups resource on
    0.16.x). RAISES on failure — the report must read an unreadable listing as
    UNVERIFIABLE, never as 'no groups' (pl._letta_groups_for swallows to [],
    which is right for its teardown belt but wrong for an audit verdict)."""
    req = urllib.request.Request(
        f"{base_url.rstrip('/')}/v1/groups/?limit=500",
        headers={"Authorization": f"Bearer {password}"})
    with urllib.request.urlopen(req, timeout=30) as r:
        rows = json.loads(r.read() or b"[]")
    if isinstance(rows, list):
        return rows
    return rows.get("groups", rows.get("data", [])) or []


def archive_findings(client, base_url: str, password: str
                     ) -> tuple[list[str], list[str]]:
    """(residue, unverifiable) for archives linked to no agent — the archival
    memory a teardown before 2026-10-22 left behind (Letta's agent delete does
    not remove it). A count only: an archive's default name is its agent's
    name, and the sweep lists the names. A read that fails is UNVERIFIABLE."""
    try:
        orphans = sweep_orphan_archives.orphan_archives(client, base_url, password)
    except Exception as exc:
        return [], [f"archives could not be read ({type(exc).__name__})"]
    if not orphans:
        return [], []
    return [f"ORPHAN ARCHIVES (archival memory linked to no agent): "
            f"{len(orphans)}  → sweep: scripts/sweep_orphan_archives.py"], []


# ── pure classifiers (unit-testable without a client) ────────────────────────

def classify_agents(agents: list, groups: list, registered_ids: set[str]) -> dict:
    """agents: [{id, name}], groups: [{id, manager_type, manager_agent_id,
    agent_ids}]. An agent is EXPECTED if registered, or if it is a member of
    a sleeptime group whose manager is a registered agent (the structural
    worker rule — BUG-06 / FIXW6). Returns {orphan_agents: [names],
    orphan_groups: n, worker_agents: [names]}."""
    worker_ids: set[str] = set()
    orphan_groups = 0
    for g in groups:
        if (g.get("manager_type") == "sleeptime"
                and g.get("manager_agent_id") in registered_ids):
            worker_ids.update(a for a in (g.get("agent_ids") or [])
                              if a != g.get("manager_agent_id"))
        else:
            orphan_groups += 1
    orphan_agents = []
    worker_agents = []
    for a in agents:
        aid = a.get("id")
        if aid in registered_ids:
            continue
        if aid in worker_ids:
            worker_agents.append(a.get("name") or "(unnamed)")
            continue
        orphan_agents.append(a.get("name") or "(unnamed)")
    return {"orphan_agents": orphan_agents, "orphan_groups": orphan_groups,
            "worker_agents": worker_agents}


def registry_unprovable(registered_ids: set[str], live_agent_count: int) -> str | None:
    """The R2-003 rule applied to the manifest registry itself (INSTRUMENTS-08).

    Every agent expectation is derived from manifests. If the registry is EMPTY
    while Letta reports live agents — the bring-up shape, where the DB is
    restored before /mnt/vault/beings is populated — then nothing is known about
    who owns those agents, and calling all of them ORPHAN is 'unknown' reported
    as a finding. Returns the UNVERIFIABLE line to record, or None when the
    registry can be trusted (it has entries, or there are no live agents to
    explain)."""
    if registered_ids or live_agent_count <= 0:
        return None
    return (f"manifest registry is EMPTY while Letta reports "
            f"{live_agent_count} live agent(s) — agent/group ownership cannot "
            f"be judged (is {BEINGS_ROOT} mounted and populated?)")


def unprovable_agent_notes(agent_report: dict) -> list[str]:
    """INFO lines naming what the unprovable-registry branch is NOT calling
    residue (INSTRUMENTS-08, legibility half).

    Withholding the verdict must not also swallow the names. The exact case
    this tool exists for — a probe agent left live after a failed teardown,
    its manifest already deleted — reaches the unprovable branch, and a report
    that says only "the registry is EMPTY" never points at the agent the
    Steward has to go look at. These are INFO (operator judgment): they change
    no verdict and no exit code — it stays UNVERIFIABLE / 2. Names only, never
    agent IDs (§2.1)."""
    notes: list[str] = []
    orphans = agent_report.get("orphan_agents") or []
    if orphans:
        notes.append(f"agents matching no readable manifest ({len(orphans)}): "
                     + ", ".join(sorted(orphans))
                     + " — NOT reported as residue while the registry is "
                       "unprovable; check each by hand")
    groups = agent_report.get("orphan_groups") or 0
    if groups:
        notes.append(f"group(s) whose manager matches no readable manifest: "
                     f"{groups} — same caveat, not residue")
    return notes


def classify_lock_dotfiles(root: Path, registered: set[str]) -> list[str]:
    """Lock dotfiles ('.NAME.lock' / '.NAME.yaml.lock') under root whose NAME
    is not registered — the flock inodes lifecycle/manifest locks key on
    (R2-001 / GPT-NEW-005). Empty advisory files, but they are residue by the
    §13 full-cleanup rule (e.g. the leftover .hearth-probe-wl.lock this tool
    was born pointing at)."""
    out: list[str] = []
    if not root.is_dir():
        return out
    for p in root.iterdir():
        if not (p.is_file() and p.name.startswith(".")
                and p.name.endswith(".lock")):
            continue
        stem = p.name[1:-len(".lock")]
        if stem.endswith(".yaml"):
            stem = stem[:-len(".yaml")]
        if stem and stem not in registered:
            out.append(p.name)
    return sorted(out)


def classify_probe_scaffolds(probes_root: Path, registered_probes: set[str],
                             registered_beings: set[str]) -> list[str]:
    """Dirs under probes/ owned by NO manifest. A registered being's dir here
    is legitimate (.af exports land under probes/<name>/ — the §17 quirk);
    a registered probe's dir is its live scaffold; anything else is residue."""
    out: list[str] = []
    if not probes_root.is_dir():
        return out
    for p in probes_root.iterdir():
        if not p.is_dir():
            continue
        if p.name in registered_probes or p.name in registered_beings:
            continue
        out.append(p.name)
    return sorted(out)


def unregistered_names_in(root: Path, registered: set[str]) -> list[str]:
    """Top-level dir names under root not currently registered (INFO listings
    for snapshots/; never a residue verdict)."""
    if not root.is_dir():
        return []
    return sorted(p.name for p in root.iterdir()
                  if p.is_dir() and p.name not in registered)


def classify_turn_records(counts: dict[str, int],
                          owners: set[str]) -> list[tuple[str, int]]:
    """Turn-store rows keyed to a name that owns nothing: [(name, rows)], sorted.

    The turn store keeps a being's durable turn IDs and dispatch receipts under
    its NAME (the converse door, Sessions, days and Hands all write there). A
    name in `owners` — a scaffold owner or a registered manifest — keeps its
    rows; any other name's rows have no one left to belong to. Pure."""
    return sorted((name, n) for name, n in counts.items()
                  if n > 0 and name not in owners)


def turn_record_findings(store_path: Path,
                         owners: set[str]) -> tuple[list[str], list[str]]:
    """(residue lines, unverifiable lines) for the turn store. READ-ONLY: the
    count is turn_store.record_counts, which opens the file mode=ro and never
    creates, migrates or cleans it. Names and row counts only — never a turn
    id, a conversation key or any text (§2.1).

    The R2-003 rule, twice: a store that cannot be read is UNVERIFIABLE, never
    clean; and when NO owner is readable at all (the bring-up shape — a restored
    store before the beings root is populated) every name would classify as
    unowned, so that too is UNVERIFIABLE rather than a finding pointed at the
    residents' own receipts (the INSTRUMENTS-08 reasoning)."""
    try:
        counts = turn_store.record_counts(store_path)
    except Exception as exc:
        return [], [f"turn store could not be read ({type(exc).__name__})"]
    if not counts:
        return [], []
    if not owners:
        return [], [
            f"turn store holds rows for {len(counts)} name(s) but no scaffold "
            f"owner is readable — which rows are residue cannot be judged (is "
            f"{BEINGS_ROOT} mounted and populated?)"]
    orphans = classify_turn_records(counts, owners)
    if not orphans:
        return [], []
    return [f"TURN-STORE ROWS for names owning no scaffold ({len(orphans)}): "
            + ", ".join(f"{name} ×{n}" for name, n in orphans)
            + "  → remove, one name at a time: turn_store.purge_being(store, "
              "name) (scripts/turn_store.py)"
            ], []


# ── report ────────────────────────────────────────────────────────────────────

def warm_files_unowned(agent_ids, root: Path | None = None):
    """Warm-state files whose key is not a living home's.

    The key is sha256(agent_id)[:16], the same name the warm proxy writes.
    A file whose name is not that key for one of `agent_ids` belongs to no
    living home this report can name. A missing folder is 0. A folder that
    cannot be read is None — unknown, not zero. Never raises."""
    root = Path(root) if root is not None else warm_state.state_dir()
    try:
        st = os.lstat(root)
    except FileNotFoundError:
        return 0
    except OSError:
        return None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return None
    known = {warm_state.being_key_for(a) for a in agent_ids if isinstance(a, str) and a}
    n = 0
    try:
        names = os.listdir(root)
    except OSError:
        return None
    for alias_name in names:
        alias = root / alias_name
        try:
            ast = os.lstat(alias)
        except OSError:
            return None
        if stat.S_ISLNK(ast.st_mode):
            continue
        if not stat.S_ISDIR(ast.st_mode):
            continue
        try:
            children = os.listdir(alias)
        except OSError:
            return None
        for child in children:
            try:
                cst = os.lstat(alias / child)
            except OSError:
                return None
            if stat.S_ISLNK(cst.st_mode) or not stat.S_ISREG(cst.st_mode):
                continue
            name = child[1:] if child.startswith(".") else child
            if name.split(".", 1)[0] not in known:
                n += 1
    return n


def main() -> int:
    residue: list[str] = []      # one line per finding
    info: list[str] = []
    unverifiable: list[str] = []

    inv = manifest_inventory()
    beings = set(inv["beings"])
    probes = set(inv["probes"])
    registered = beings | probes
    registered_ids = {aid for aid in (*inv["beings"].values(),
                                      *inv["probes"].values()) if aid}
    if inv["unreadable"]:
        unverifiable.append(
            f"unreadable manifest(s): {', '.join(sorted(inv['unreadable']))} "
            "— agent expectations incomplete")

    print("Hearth residue report — read-only")
    print(f"  registered beings:  {len(beings)}"
          + (f"  ({', '.join(sorted(beings))})" if beings else ""))
    print(f"  registered probes:  {len(probes)}"
          + (f"  ({', '.join(sorted(probes))})" if probes else ""))

    # ── Letta side ──
    try:
        env = sweep_orphan_blocks.load_env()
        client = Letta(base_url=env.get("LETTA_BASE_URL", "http://127.0.0.1:8283"),
                       api_key=env.get("LETTA_SERVER_PASSWORD"))
    except BaseException as exc:  # load_env die()s (SystemExit) on a missing env
        print(f"\nUNVERIFIABLE: could not reach Letta configuration "
              f"({type(exc).__name__})")
        print("\nVERDICT: UNVERIFIABLE")
        return 2

    try:
        agents = [{"id": getattr(a, "id", None), "name": getattr(a, "name", None)}
                  for a in sweep_orphan_tools._bounded_list(
                      client.agents.list, "agents")]
        groups = _all_groups(env.get("LETTA_BASE_URL", "http://127.0.0.1:8283"),
                             env.get("LETTA_SERVER_PASSWORD"))
        ag = classify_agents(agents, groups, registered_ids)
        print(f"  live Letta agents:  {len(agents)}")
        if ag["worker_agents"]:
            info.append(f"sleeptime workers of registered beings: "
                        f"{len(ag['worker_agents'])}")
        # INSTRUMENTS-08: both agent findings are derived from registered_ids,
        # so an empty registry makes every agent and every group trivially
        # "orphan". Unknown is not zero — record it UNVERIFIABLE instead of
        # naming the beings under a residue heading.
        unprovable = registry_unprovable(registered_ids, len(agents))
        if unprovable:
            unverifiable.append(unprovable)
            # …but still say WHICH agents, as INFO. Suppressing the verdict is
            # honesty; suppressing the names would make the ONE cleanliness
            # command stop pointing at the thing.
            info.extend(unprovable_agent_notes(ag))
        else:
            if ag["orphan_agents"]:
                residue.append(f"ORPHAN AGENTS ({len(ag['orphan_agents'])}): "
                               + ", ".join(sorted(ag["orphan_agents"])))
            if ag["orphan_groups"]:
                residue.append(f"ORPHAN GROUPS (unregistered manager): "
                               f"{ag['orphan_groups']}")
    except Exception as exc:
        unverifiable.append(f"agents/groups could not be read "
                            f"({type(exc).__name__})")

    try:
        orphan_blocks = sweep_orphan_blocks.orphan_blocks(client)
        if orphan_blocks:
            from collections import Counter
            by_label = Counter((getattr(b, "label", None) or "(unlabeled)")
                               for b in orphan_blocks)
            residue.append(
                f"ORPHAN BLOCKS ({len(orphan_blocks)}): "
                + ", ".join(f"{lbl} ×{n}" for lbl, n in sorted(by_label.items()))
                + "  → sweep: scripts/sweep_orphan_blocks.py")
    except Exception as exc:
        unverifiable.append(f"blocks could not be read ({type(exc).__name__})")

    try:
        trep = sweep_orphan_tools.orphan_tool_report(client)
        if trep["orphans"]:
            names = sorted((getattr(t, "name", "?") or "?")
                           for t in trep["orphans"])
            residue.append(f"ORPHAN TOOLS ({len(names)}): " + ", ".join(names)
                           + "  → sweep: scripts/sweep_orphan_tools.py")
        if trep["owned_detached"]:
            names = sorted((getattr(t, "name", "?") or "?")
                           for t in trep["owned_detached"])
            info.append("detached-but-owned tools (re-attach via the tool "
                        "manager): " + ", ".join(names))
    except Exception as exc:
        unverifiable.append(f"tools could not be read ({type(exc).__name__})")

    a_residue, a_unverifiable = archive_findings(
        client, env.get("LETTA_BASE_URL", "http://127.0.0.1:8283"),
        env.get("LETTA_SERVER_PASSWORD"))
    residue.extend(a_residue)
    unverifiable.extend(a_unverifiable)

    # ── filesystem side ──
    scaffolds = classify_probe_scaffolds(PROBES_ROOT, probes, beings)
    if scaffolds:
        residue.append(f"PROBE-DIR RESIDUE (no manifest): "
                       + ", ".join(scaffolds))
    stray_probe_manifests = sorted(
        n for n in probes
        if not (PROBES_ROOT / n).is_dir() and not (BEINGS_ROOT / n).is_dir())
    if stray_probe_manifests:
        info.append("probe manifests with no scaffold dir: "
                    + ", ".join(stray_probe_manifests))

    for root in (BEINGS_ROOT, PROBES_ROOT):
        locks = classify_lock_dotfiles(root, registered)
        if locks:
            residue.append(f"LOCK-DOTFILE RESIDUE under {root.name}/: "
                           + ", ".join(locks))

    try:
        orch = pl.find_orphan_orchestra()
        transient = sorted((k, n) for (k, n) in orch
                           if k in TRANSIENT_ORCH_KINDS)
        historical = sorted((k, n) for (k, n) in orch
                            if k not in TRANSIENT_ORCH_KINDS)
        if transient:
            residue.append("ORCHESTRA TRANSIENT RESIDUE: "
                           + ", ".join(f"{k}:{n}" for k, n in transient)
                           + "  → sweep: scripts/sweep_orphan_orchestra.py")
        if historical:
            info.append("orchestra historical artifacts for unowned names: "
                        + ", ".join(f"{k}:{n}" for k, n in historical))
    except Exception as exc:
        unverifiable.append(f"orchestra artifacts could not be scanned "
                            f"({type(exc).__name__})")

    # Turn-store rows for names that own nothing. Owners = every scaffold owner
    # (find_orphan_orchestra's derivation) plus every registered manifest, so a
    # registered name's receipts are never called residue.
    turn_owners = None
    unavailable = [key for key, readable in inv["roots_readable"].items()
                   if not readable]
    if unavailable:
        unverifiable.append("ownership root(s) unavailable: "
                            + ", ".join(unavailable)
                            + " — turn-store rows not judged")
    else:
        try:
            turn_owners = pl.scaffold_owner_names() | registered
        except Exception as exc:
            unverifiable.append(f"scaffold owners could not be listed "
                                f"({type(exc).__name__}) — turn-store rows not judged")
    if turn_owners is not None:
        t_residue, t_unverifiable = turn_record_findings(
            pl.TURN_STORE_PATH, turn_owners)
        residue.extend(t_residue)
        unverifiable.extend(t_unverifiable)

    snaps = unregistered_names_in(SNAPSHOTS_ROOT, registered)
    if snaps:
        info.append("snapshot trees for unregistered names (a former "
                    "resident's preservation persists by design; a "
                    "disposable's should have been swept): "
                    + ", ".join(snaps))
    afs = []
    if AF_BACKUPS_ROOT.is_dir():
        afs = sorted(p.name for p in AF_BACKUPS_ROOT.iterdir()
                     if p.suffix == ".af"
                     and not any(snapshot_create._af_name_matches(n, p.name)
                                 for n in registered))
    if afs:
        info.append(f"restore-point .af files naming no registered entity "
                    f"({len(afs)}): " + ", ".join(afs[:10])
                    + (" …" if len(afs) > 10 else ""))

    # Saved prompts under the warm-state folder, keyed by the hash of an
    # agent id. Counted as INFO: a living home's file is expected; one
    # that matches no stored id is left behind. It does not fail CLEAN.
    try:
        warm_n = warm_files_unowned(registered_ids)
    except Exception:
        warm_n = None
    if warm_n is None:
        info.append("warm-state folder could not be read")
    elif warm_n:
        info.append(f"warm-state files belonging to no living home: {warm_n}")

    # ── verdict ──
    print()
    if residue:
        print("RESIDUE:")
        for line in residue:
            print(f"  ✗ {line}")
    if info:
        print("INFO (operator judgment, not residue):")
        for line in info:
            print(f"  · {line}")
    if unverifiable:
        print("UNVERIFIABLE (fix the read, then re-run — unknown is not zero):")
        for line in unverifiable:
            print(f"  ? {line}")

    if unverifiable:
        print("\nVERDICT: UNVERIFIABLE")
        return 2
    if residue:
        print(f"\nVERDICT: RESIDUE ({len(residue)} finding(s))")
        return 1
    print("\nVERDICT: CLEAN — zero residue across agents, groups, blocks, "
          "tools, archives, scaffolds, locks, transient orchestra state, and "
          "turn-store rows")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
