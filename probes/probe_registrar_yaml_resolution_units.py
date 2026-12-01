#!/usr/bin/env python3
"""Probe — HR-011 adjacency: registrar being-YAML resolution is depth-safe.

Hermetic units (no live Letta, no network, no real /mnt/vault — every module
root is monkeypatched to a tempdir). Pins the HR-011 fix (BUG-50 pattern,
export_chat_history.resolve_agent_id_from_yaml) across the eleven host-side tool
registrars that still used the depth-blind `k, _, v = line.partition(":")` flat
parser:

  register_chamber_tools, register_image_tools, register_stop_session_tool,
  register_life_log_tool, register_hands_tool, register_journal_tool,
  register_legacy_reader, register_runtime_tools, register_list_memory_files_tool,
  register_lattice_tools, register_community_tools.

The flat parser matched an `agent_id:` (or `status:`) line at ANY indentation,
so a NESTED occurrence placed before the top-level scalar shadowed it — worst
case another agent's id resolved for this being. The fix reads the manifest with
yaml.safe_load and takes the TOP-LEVEL scalar only, failing closed (die) on a
malformed or non-mapping manifest.

Contracts preserved per site:
  - die-variant resolvers (chamber/image/stop_session/hands/lattice/community):
    absent manifest -> die; no top-level agent_id -> die.
  - `-> str | None` fallback resolvers (life_log/journal/legacy_reader/
    list_memory): absent manifest -> None; no top-level agent_id -> None (the
    legacy probe_agent_id.txt fallback path). Malformed/non-mapping still dies
    (the HR-011 "never fall through to the probe file on a corrupt manifest"
    hardening — the one deliberate behavior change from the old None-on-anything).
  - is_being_archived (image/life_log/journal/legacy_reader/lattice/community):
    absent -> False; top-level `status:` only; malformed/non-mapping -> die
    (fail closed — a corrupt manifest is never silently read as "not archived").
  - register_runtime_tools.resolve_agent_id keeps its probes-then-beings
    candidate order and top-level-only semantics per candidate.

RED at HEAD 32efa2a (flat parser): the nested-shadow / nested-only cases leak the
nested value, and the fallback resolvers return None (not die) on malformed.
GREEN after the sweep.

Run:  .venv/bin/python probes/probe_registrar_yaml_resolution_units.py
"""
from __future__ import annotations

import contextlib
import io
import sys
import tempfile
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO))

from unittest import mock  # noqa: E402

import register_chamber_tools as rct  # noqa: E402
import register_image_tools as rimg  # noqa: E402
import register_stop_session_tool as rss  # noqa: E402
import register_life_log_tool as rll  # noqa: E402
import register_hands_tool as rht  # noqa: E402
import register_journal_tool as rjt  # noqa: E402
import register_legacy_reader as rlr  # noqa: E402
import register_runtime_tools as rrt  # noqa: E402
import register_list_memory_files_tool as rlm  # noqa: E402
import register_lattice_tools as rlt  # noqa: E402
import register_community_tools as rcom  # noqa: E402
import export_chat_history as ech  # noqa: E402

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, bool(ok), detail))
    line = f"  [{'PASS' if ok else 'FAIL'}] {name}"
    if detail and not ok:
        line += f" — {detail}"
    print(line)


def _result(fn, *args):
    """('value', v) on a normal return, or ('die',) when fn calls die()
    (raises SystemExit). Output is suppressed."""
    try:
        with contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            v = fn(*args)
        return ("value", v)
    except SystemExit:
        return ("die",)


@contextlib.contextmanager
def _roots(mod, being: str, beings_text=None, probes_text=None):
    """Point mod.BEINGS_ROOT (and mod.PROBES_DIR if present) at a fresh tempdir
    and optionally drop <being>.yaml manifests into each."""
    with tempfile.TemporaryDirectory() as td:
        beings = Path(td) / "beings"
        beings.mkdir()
        probes = Path(td) / "probes"
        probes.mkdir()
        if beings_text is not None:
            (beings / f"{being}.yaml").write_text(beings_text, encoding="utf-8")
        if probes_text is not None:
            (probes / f"{being}.yaml").write_text(probes_text, encoding="utf-8")
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(mod, "BEINGS_ROOT", beings))
            if hasattr(mod, "PROBES_DIR"):
                stack.enter_context(mock.patch.object(mod, "PROBES_DIR", probes))
            yield


REAL = "agent-REAL"
NEST = "agent-NESTED"
SHADOW = f"runtime:\n  agent_id: {NEST}\nagent_id: {REAL}\n"   # nested FIRST
NESTED_ONLY = f"runtime:\n  agent_id: {NEST}\n"                # no top-level
MALFORMED = "foo: [1, 2\n"                                     # YAMLError
NON_MAPPING = "- a\n- b\n"                                     # a list, not a dict


def test_resolver(mod, label: str, variant: str) -> None:
    fn = mod.resolve_agent_id_from_yaml
    with _roots(mod, "b", f"agent_id: {REAL}\n"):
        r = _result(fn, "b")
    check(f"{label}: top-level agent_id resolves", r == ("value", REAL), repr(r))

    with _roots(mod, "b", SHADOW):
        r = _result(fn, "b")
    check(f"{label}: nested agent_id never shadows top-level",
          r == ("value", REAL), repr(r))

    with _roots(mod, "b", NESTED_ONLY):
        r = _result(fn, "b")
    if variant == "die":
        check(f"{label}: nested-only (no top-level) -> die", r == ("die",), repr(r))
    else:
        check(f"{label}: nested-only (no top-level) -> None",
              r == ("value", None), repr(r))

    with _roots(mod, "b", MALFORMED):
        r = _result(fn, "b")
    check(f"{label}: malformed YAML fails closed (die)", r == ("die",), repr(r))

    with _roots(mod, "b", NON_MAPPING):
        r = _result(fn, "b")
    check(f"{label}: non-mapping YAML fails closed (die)", r == ("die",), repr(r))

    with _roots(mod, "b", None):
        r = _result(fn, "b")
    if variant == "die":
        check(f"{label}: absent manifest -> die", r == ("die",), repr(r))
    else:
        check(f"{label}: absent manifest -> None", r == ("value", None), repr(r))


def test_archived(mod, label: str) -> None:
    fn = mod.is_being_archived
    with _roots(mod, "b", "status: archived\n"):
        r = _result(fn, "b")
    check(f"{label}[archived]: top-level status archived -> True",
          r == ("value", True), repr(r))

    with _roots(mod, "b", "runtime:\n  status: archived\nstatus: active\n"):
        r = _result(fn, "b")
    check(f"{label}[archived]: nested status never shadows top-level",
          r == ("value", False), repr(r))

    with _roots(mod, "b", "runtime:\n  status: archived\n"):
        r = _result(fn, "b")
    check(f"{label}[archived]: nested-only status archived -> False",
          r == ("value", False), repr(r))

    with _roots(mod, "b", None):
        r = _result(fn, "b")
    check(f"{label}[archived]: absent manifest -> False",
          r == ("value", False), repr(r))

    with _roots(mod, "b", MALFORMED):
        r = _result(fn, "b")
    check(f"{label}[archived]: malformed YAML fails closed (die)",
          r == ("die",), repr(r))


def test_runtime(mod) -> None:
    label = "register_runtime_tools"
    fn = mod.resolve_agent_id
    with _roots(mod, "b", None):
        r = _result(fn, "agent-ARG", "b")
    check(f"{label}: --agent-id passthrough", r == ("value", "agent-ARG"), repr(r))

    with _roots(mod, "b", SHADOW):
        r = _result(fn, None, "b")
    check(f"{label}: beings nested never shadows top-level",
          r == ("value", REAL), repr(r))

    pn = "hearth-probe-x"
    with _roots(mod, pn, beings_text=f"agent_id: {REAL}\n",
                probes_text="agent_id: agent-PROBE\n"):
        r = _result(fn, None, pn)
    check(f"{label}: probe manifest wins over beings (candidate order preserved)",
          r == ("value", "agent-PROBE"), repr(r))

    with _roots(mod, pn, beings_text=f"agent_id: {REAL}\n",
                probes_text=SHADOW):
        r = _result(fn, None, pn)
    check(f"{label}: nested in the probe manifest never shadows its top-level",
          r == ("value", REAL), repr(r))

    with _roots(mod, "b", MALFORMED):
        r = _result(fn, None, "b")
    check(f"{label}: malformed candidate fails closed (die)", r == ("die",), repr(r))

    with _roots(mod, "b", None):
        r = _result(fn, None, "b")
    check(f"{label}: no agent_id anywhere -> die", r == ("die",), repr(r))


def test_export_arg_ownership() -> None:
    """K-S3: --agent-id may not override a manifest that names the being's agent."""
    b = "lucien"
    with _roots(ech, b, beings_text=f"agent_id: {REAL}\n"):
        check("export_chat_history: --agent-id disagreeing with the manifest dies",
              _result(ech.resolve_agent_id, NEST, b) == ("die",))
        check("export_chat_history: --agent-id equal to the manifest's is accepted",
              _result(ech.resolve_agent_id, f" {REAL} ", b) == ("value", REAL))
        check("export_chat_history: no --agent-id reads the manifest",
              _result(ech.resolve_agent_id, None, b) == ("value", REAL))
    with _roots(ech, b, beings_text="name: lucien\n"):
        check("export_chat_history: manifest without an agent_id leaves --agent-id usable",
              _result(ech.resolve_agent_id, NEST, b) == ("value", NEST))
    with _roots(ech, b):
        check("export_chat_history: no manifest leaves --agent-id usable",
              _result(ech.resolve_agent_id, NEST, b) == ("value", NEST))


def main() -> int:
    print("HR-011 adjacency — registrar being-YAML resolution is depth-safe\n")

    print("register_chamber_tools (die-variant, no archived check):")
    test_resolver(rct, "register_chamber_tools", "die")
    print("register_stop_session_tool (die-variant, no archived check):")
    test_resolver(rss, "register_stop_session_tool", "die")
    print("register_hands_tool (die-variant, no archived check):")
    test_resolver(rht, "register_hands_tool", "die")

    print("register_image_tools (die-variant + archived):")
    test_resolver(rimg, "register_image_tools", "die")
    test_archived(rimg, "register_image_tools")
    print("register_lattice_tools (die-variant + archived):")
    test_resolver(rlt, "register_lattice_tools", "die")
    test_archived(rlt, "register_lattice_tools")
    print("register_community_tools (die-variant + archived):")
    test_resolver(rcom, "register_community_tools", "die")
    test_archived(rcom, "register_community_tools")

    print("register_life_log_tool (fallback + archived):")
    test_resolver(rll, "register_life_log_tool", "fallback")
    test_archived(rll, "register_life_log_tool")
    print("register_journal_tool (fallback + archived):")
    test_resolver(rjt, "register_journal_tool", "fallback")
    test_archived(rjt, "register_journal_tool")
    print("register_legacy_reader (fallback + archived):")
    test_resolver(rlr, "register_legacy_reader", "fallback")
    test_archived(rlr, "register_legacy_reader")
    print("register_list_memory_files_tool (fallback + archived):")
    test_resolver(rlm, "register_list_memory_files_tool", "fallback")
    test_archived(rlm, "register_list_memory_files_tool")

    print("register_runtime_tools (inline candidate-order resolver):")
    test_runtime(rrt)

    print("export_chat_history (K-S3 --agent-id ownership):")
    test_export_arg_ownership()

    passed = sum(1 for _, ok, _ in results if ok)
    total = len(results)
    print(f"\n{passed}/{total} checks passed")
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
