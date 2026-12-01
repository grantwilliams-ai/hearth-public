#!/usr/bin/env python3
"""Probe — Orchestra add-select archived-filter field contract (GPT-NEW-022).

Hermetic: a pure-function check on manage_router._derive_governance (no client,
no filesystem, no network) + a static contract read of orchestra-console.html.
No live Letta / Hearth / vault write.

The gap (GPT-NEW-022): the Orchestra console filtered the add-a-being select on
`x.archived === true`, but /api/manage/beings NEVER returns an `archived` field —
each entry carries `status` (the overloaded raw manifest value) and the normalized
governance field `lifecycle_state` (which is "archived" for an archived being).
So the UI-28 filter was a silent no-op and archived beings still appeared.

This CONTRACT test pins both sides together so it can't silently rot again:
  G01/G02 the API side (_derive_governance) emits lifecycle_state="archived" for an
          archived being and a non-archived value otherwise;
  G03     the route never emits a bare `archived` key (the field the console used
          was phantom);
  G04     the console filters on lifecycle_state==='archived' and no longer
          references the phantom `.archived === true`.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))

import manage_router as m   # noqa: E402  (pure _derive_governance; no server started)

CONSOLE = REPO / "orchestra-console.html"

_fails = 0


def check(label: str, cond: bool, detail: str = "") -> None:
    global _fails
    if not cond:
        _fails += 1
    print(f"  {'PASS' if cond else 'FAIL'}  {label}" + (f"  — {detail}" if detail else ""))


def main() -> int:
    print("Probe — Orchestra archived-filter field contract (GPT-NEW-022)")

    # ── API side: the field + value the route actually returns ───────────────
    arch = m._derive_governance(manifest_status="archived", is_probe=False)
    check("G01 an archived being's entry carries lifecycle_state='archived'",
          arch.get("lifecycle_state") == "archived", str(arch))

    for st, want in (("live", "active"), ("active", "active"),
                     ("quarantined", "quarantined"), (None, None)):
        gov = m._derive_governance(manifest_status=st, is_probe=False)
        check(f"G02 manifest status {st!r} → lifecycle_state {want!r} (not 'archived')",
              gov.get("lifecycle_state") == want and gov.get("lifecycle_state") != "archived",
              str(gov))

    # The route NEVER emits a bare `archived` key — the field the console used.
    check("G03 governance derivation emits no phantom 'archived' key",
          "archived" not in m._derive_governance(manifest_status="archived", is_probe=False)
          and "archived" not in m._derive_governance(manifest_status="live", is_probe=False))

    # ── Console side: it filters on the field the route returns ───────────────
    html = CONSOLE.read_text(encoding="utf-8")
    check("G04a console add-select filters on lifecycle_state==='archived'",
          "lifecycle_state === 'archived'" in html)
    check("G04b console no longer references the phantom `.archived === true`",
          "archived === true" not in html)

    print()
    if _fails:
        print(f"FAIL — {_fails} archived-filter-contract check(s) failed")
        return 1
    print("PASS — Orchestra archived-filter field contract holds")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
