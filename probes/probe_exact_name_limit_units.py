#!/usr/bin/env python3
"""Hermetic units — exact-name agent lists ask for a full page (Kimi T1).

Letta's agents.list(name=) can return a longer name, and its default page
can drop an exact hit past that page. The router's copy already asks for
limit=1000. These two copies must do the same, or a uniqueness check misses
an exact agent that sits past the default page.

No Letta, no vault, no network. The client is a fake that returns the exact
name only when the list is asked for a page of at least 1000.
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))

import being_lifecycle  # noqa: E402
import provisioner  # noqa: E402

_fails = 0
PAGE = 1000


def check(label: str, cond: bool, detail: str = "") -> None:
    global _fails
    if not cond:
        _fails += 1
    print(f"  {'PASS' if cond else 'FAIL'}  {label}"
          + (f"  — {detail}" if detail and not cond else ""))


class _Agents:
    def __init__(self) -> None:
        self.seen: dict = {}

    def list(self, name=None, limit=None):
        self.seen = {"name": name, "limit": limit}
        longer = SimpleNamespace(id="other", name=(name or "") + "-two")
        if limit is not None and int(limit) >= PAGE:
            return [SimpleNamespace(id="exact", name=name), longer]
        return [longer]


def _asks(fn, label: str) -> None:
    agents = _Agents()
    client = SimpleNamespace(agents=agents)
    found = fn(client, "ash")
    names = [getattr(a, "name", None) for a in found]
    check(f"{label} asks for a page of {PAGE} and keeps only the exact name",
          agents.seen.get("name") == "ash"
          and agents.seen.get("limit") == PAGE
          and names == ["ash"],
          f"seen={agents.seen} names={names}")


def main() -> int:
    print("T1 — exact-name lists ask for the same page the router does")
    _asks(provisioner._agents_named, "provisioner")
    _asks(being_lifecycle._agents_named, "being_lifecycle")
    check("a gone agent is still named by the id the manifest stored",
          being_lifecycle.warm_ids_to_sweep(None, "agent-yaml") == ["agent-yaml"]
          and being_lifecycle.warm_ids_to_sweep("agent-live", "agent-yaml",
                                                ["side"]) == ["agent-live", "side"]
          and being_lifecycle.warm_ids_to_sweep(None, None) == [])
    print(f"\n{'PASS' if _fails == 0 else 'FAIL'}  {_fails} failed")
    return 1 if _fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
