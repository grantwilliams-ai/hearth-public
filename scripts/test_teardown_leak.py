#!/usr/bin/env python3
"""LIVE teardown leak-check — proves a normal teardown leaves ZERO new orphan
residue (blocks, Orchestra artifacts, conversations).

This is an INTEGRATION check, NOT part of the offline suite: it talks to the
live Letta server and provisions disposable throwaways (a probe and a being),
then tears each down the normal way and asserts nothing leaked. Run it only on a
quiet substrate; it always cleans up after itself (try/finally force-delete).

Two legs:
  - probe leg: provision_probe -> residue -> probe_lifecycle delete
  - being leg: provision_being -> residue -> being_lifecycle delete --confirmed
The being leg is the one that historically leaked Orchestra artifacts (the
being_lifecycle path had no Orchestra sweep); it fails on "Orchestra artifacts
swept" until that fix lands, then passes.

Residue surfaces exercised per leg: a Steward floor, a turn lease, a ledger
entry (all Orchestra), and one bare conversation. No model turn is run — the
agent is created but never inferenced — so this is fast and deterministic.

Redaction (AGENTS §2.1): counts / names / booleans only. The agent_id is
captured internally (to assert conversation cleanup) and NEVER printed.

Run:  .venv/bin/python scripts/test_teardown_leak.py
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "scripts"))

import provisioner  # noqa: E402
import orchestra_common as oc  # noqa: E402
from probe_lifecycle import load_env  # noqa: E402
from sweep_orphan_blocks import orphan_blocks  # noqa: E402
from letta_client import Letta  # noqa: E402
from letta_writes import one_shot_client  # noqa: E402

PY = str(REPO / ".venv" / "bin" / "python3")
MODEL = "ollama/mistral-small:24b"   # local; no inference is run
BEINGS_ROOT = Path("/mnt/vault/beings")
ORCH = Path("/mnt/vault/orchestra")

env = load_env()
client = Letta(base_url=env.get("LETTA_BASE_URL", "http://127.0.0.1:8283"),
               api_key=env["LETTA_SERVER_PASSWORD"])
RESULTS: list[bool] = []


def rec(label, ok, detail=""):
    RESULTS.append(bool(ok))
    print(f"  {'PASS' if ok else 'FAIL'}  {label}" + (f"  — {detail}" if detail else ""))


def orch_present(name: str) -> bool:
    """True if ANY per-being Orchestra artifact exists for `name`."""
    return any([
        (ORCH / "leases" / f"{name}.lease").exists(),
        (ORCH / "floor" / f"{name}.json").exists(),
        (ORCH / "pauses" / f"{name}.json").exists(),
        (ORCH / "ledger" / name).exists(),
        (ORCH / "runlogs" / name).exists(),
    ])


def make_residue(name: str, aid: str) -> None:
    """Create every per-being surface a teardown is supposed to sweep."""
    oc.set_floor(name, holder="leakcheck")              # floor/<name>.json
    with oc.turn_lease(name, "leakcheck"):              # leases/<name>.lease
        pass
    oc.append_ledger(name, oc.now_local().strftime("%Y-%m-%d"),
                     model_handle="ollama/leakcheck", usage=None,
                     movement_kind="leakcheck")          # ledger/<name>/<day>.json
    one_shot_client(client).conversations.create(agent_id=aid)   # one bare conversation


def provision(kind: str, name: str) -> str:
    if kind == "probe":
        res = provisioner.provision_probe(client, {
            "name": name, "category": "smoke",
            "purpose": "teardown leak-check (throwaway)",
            "model": MODEL, "tools": []})
    else:
        res = provisioner.provision_being(client, {"name": name, "model": MODEL})
    if res.status != "ok":
        raise RuntimeError(f"provision {kind} failed: {res.error}")
    return next(iter(client.agents.list(name=name))).id


def teardown_cmd(kind: str, name: str) -> list[str]:
    if kind == "probe":
        return [PY, "scripts/probe_lifecycle.py", "delete", "--name", name]
    return [PY, "scripts/being_lifecycle.py", "delete", "--name", name, "--confirmed"]


def force_cleanup(kind: str, name: str, aid: str | None) -> None:
    """Best-effort teardown if the leg aborted before its normal delete."""
    try:
        subprocess.run(teardown_cmd(kind, name), cwd=str(REPO),
                       capture_output=True, text=True, timeout=300)
    except Exception:
        pass
    # belt-and-suspenders: clear any Orchestra residue our own helpers created
    for p in [ORCH / "leases" / f"{name}.lease", ORCH / "floor" / f"{name}.json",
              ORCH / "pauses" / f"{name}.json"]:
        try:
            p.unlink()
        except OSError:
            pass


def leg(kind: str, name: str) -> None:
    print(f"\n[{kind} leg] {name}")
    pre_orphans = len(orphan_blocks(client))
    aid = None
    try:
        aid = provision(kind, name)
        make_residue(name, aid)
        # setup sanity — the leak surfaces must actually exist before teardown
        rec(f"({kind}) residue created (Orchestra + conversation present)",
            orch_present(name) and len(list(client.conversations.list(agent_id=aid, limit=5))) >= 1)

        r = subprocess.run(teardown_cmd(kind, name), cwd=str(REPO),
                           capture_output=True, text=True, timeout=300)
        rec(f"({kind}) teardown exited 0", r.returncode == 0,
            f"rc={r.returncode}")

        # ---- leak assertions ----
        rec(f"({kind}) no NEW orphan blocks",
            len(orphan_blocks(client)) == pre_orphans,
            f"pre={pre_orphans}")
        rec(f"({kind}) Orchestra artifacts swept", not orch_present(name))
        leftover_convs = len(list(client.conversations.list(agent_id=aid, limit=50)))
        rec(f"({kind}) no leftover conversations", leftover_convs == 0,
            f"left={leftover_convs}")
        rec(f"({kind}) scaffold + manifest gone",
            not (BEINGS_ROOT / f"{name}.yaml").exists()
            and not (BEINGS_ROOT / name).exists())
        rec(f"({kind}) Letta agent gone",
            not list(client.agents.list(name=name)))
    finally:
        # if anything above raised, the entity may still be live — force cleanup
        if (BEINGS_ROOT / f"{name}.yaml").exists() or list(client.agents.list(name=name)):
            print(f"  [{kind} leg] residue detected post-leg — forcing cleanup")
            force_cleanup(kind, name, aid)


def main() -> int:
    leg("probe", "hearth-probe-leakcheck")
    leg("being", "leakcheck")
    print("\n" + "=" * 60)
    print(f"TEARDOWN LEAK-CHECK: {sum(RESULTS)}/{len(RESULTS)} PASS")
    return 0 if all(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
