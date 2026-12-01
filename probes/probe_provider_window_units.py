#!/usr/bin/env python3
"""Hermetic units for the provider-window drift check and the guarded refresh —
ops/register_llamacpp_providers.py: overlay_windows / stored_windows / being_window /
windows_report / alias_is_listed / refresh. NO Letta, NO server, NO files: a fake
client returns the rows each case needs.

Why these exist. Letta enumerates a BYOK provider's models ONCE, at create time, and
stores each max_context_window. Raising ops/model_specs/overlay.json afterwards does
not move that stored row, so a being silently keeps an old, smaller window — which is
how ling and inkling sat at 118,000 for three days while every document said 249,000.
The refresh that fixes it can also DELETE the handle a being's agent is bound to, and
Letta answers HTTP 200 for that deletion too.

Pins, in the order they matter:
  * a refresh that loses the handle is a LOUD non-zero (bit 4), never "131072 -> None";
    that holds even when the sync raised in transport rather than returning a status
  * the guard probes the provider's OWN STORED base_url — not one recomputed from
    --direct, which would check one port while Letta syncs another
  * a 200 carrying no usable list, an HTTP error, or a dead socket all REFUSE
  * "cannot determine" is exit 2 and is never folded into "no drift" (exit 0)
  * "being gets" calls model_swap.llamacpp_target_window rather than re-implementing
    it, so a stored window under the 12,288 headroom prints "-", never a negative

Run:  .venv/bin/python probes/probe_provider_window_units.py
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent

_spec = importlib.util.spec_from_file_location("reg", REPO / "ops" / "register_llamacpp_providers.py")
reg = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(reg)

HANDLE = "openai-proxy/qwen38-flash-next"
PROVIDERS = [{"name": "llamacpp-flashnext", "id": "provider-abcdef123456",
              "base_url": "http://host.docker.internal:18128/v1"}]

results: list[tuple[str, bool]] = []


def check(name: str, ok: bool) -> None:
    results.append((name, bool(ok)))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}")


class FakeLetta:
    """Only the three calls the code under test makes."""

    def __init__(self, rows, effect=None, providers=PROVIDERS):
        self.rows = rows
        self.effect = effect
        self._providers = providers

    def call(self, method, path, body=None, timeout=120):
        if path == "/v1/models/":
            return 200, self.rows
        if path == "/v1/providers/":
            return 200, self._providers
        if path.endswith("/refresh"):
            if self.effect == "delete":
                self.rows = []
                return 200, {}
            if self.effect == "raise":
                raise TimeoutError("connection timed out")
            if self.effect == "raise-then-delete":
                self.rows = []
                raise TimeoutError("connection timed out")
            self.rows = [{"handle": HANDLE, "max_context_window": 262144}]
            return 200, {}
        raise AssertionError(f"unexpected call {method} {path}")

    def providers(self):
        return self._providers


def rows(window):
    return [{"handle": HANDLE, "max_context_window": window}]


def main() -> int:
    print("=" * 66)
    print("A. windows_report — three states, and 'cannot tell' is not 'agrees'")
    check("A1 overlay == stored            -> 0",
          reg.windows_report(FakeLetta(rows(262144)), ["flashnext"]) == 0)
    check("A2 overlay != stored            -> 1 (drift)",
          reg.windows_report(FakeLetta(rows(131072)), ["flashnext"]) == 1)
    check("A3 handle absent from registry  -> 2, NOT 0",
          reg.windows_report(FakeLetta([]), ["flashnext"]) == 2)
    check("A4 stored window is None        -> 2, NOT 0",
          reg.windows_report(FakeLetta(rows(None)), ["flashnext"]) == 2)
    check("A5 registry answers a non-list  -> 2, NOT 0",
          reg.windows_report(FakeLetta({"oops": 1}), ["flashnext"]) == 2)
    check("A6 a bool is not an int window  -> 2, NOT 0",
          reg.windows_report(FakeLetta(rows(True)), ["flashnext"]) == 2)

    print("\nB. being_window — model_swap's arithmetic, not a copy of it")
    sys.path.insert(0, str(REPO / "scripts"))
    from model_swap import llamacpp_target_window  # noqa: E402
    check("B1 262144 -> 249,000 (matches model_swap)",
          reg.being_window(262144) == f"{llamacpp_target_window(262144):,}")
    check("B2 131072 -> 118,000 (matches model_swap)",
          reg.being_window(131072) == f"{llamacpp_target_window(131072):,}")
    check("B3 16383 under the floor -> '-', never '4,000'",
          reg.being_window(16383) == "-" and llamacpp_target_window(16383) is None)
    check("B4 12288 == headroom      -> '-', never '0'", reg.being_window(12288) == "-")
    check("B5 8192 below headroom    -> '-', never a NEGATIVE", reg.being_window(8192) == "-")
    check("B6 None/bool              -> '?'",
          reg.being_window(None) == "?" and reg.being_window(True) == "?")

    print("\nC. alias_is_listed — every answer that is not 'the alias is there' REFUSES")
    def stub(payload):
        class R:
            def __enter__(s): return s
            def __exit__(s, *a): return False
            def read(s):
                import json as _j
                return _j.dumps(payload).encode()
        return lambda url, timeout=20: R()
    real = reg.urllib.request.urlopen
    try:
        reg.urllib.request.urlopen = stub({"object": "list", "data": [{"id": "qwen38-flash-next"}]})
        ok, _ = reg.alias_is_listed("flashnext", "http://host.docker.internal:18128/v1")
        check("C1 llama.cpp dict shape listing the alias -> allow", ok is True)
        reg.urllib.request.urlopen = stub([{"id": "qwen38-flash-next"}])
        ok, _ = reg.alias_is_listed("flashnext", "http://host.docker.internal:18128/v1")
        check("C2 bare-list shape listing the alias      -> allow (no AttributeError)", ok is True)
        reg.urllib.request.urlopen = stub({"object": "list", "data": []})
        ok, why = reg.alias_is_listed("flashnext", "http://host.docker.internal:18128/v1")
        check("C3 THE HAZARD: empty 200                  -> REFUSE", ok is False and "DELETE" in why)
        reg.urllib.request.urlopen = stub({"error": {"message": "warm proxy: target unreachable"}})
        ok, _ = reg.alias_is_listed("flashnext", "http://host.docker.internal:18128/v1")
        check("C4 a 502-shaped body with no list         -> REFUSE", ok is False)
        reg.urllib.request.urlopen = stub({"object": "list", "data": [{"id": "some-other-model"}]})
        ok, _ = reg.alias_is_listed("flashnext", "http://host.docker.internal:18128/v1")
        check("C5 listing that omits THIS alias          -> REFUSE", ok is False)
        def boom(url, timeout=20):
            raise ConnectionRefusedError("refused")
        reg.urllib.request.urlopen = boom
        ok, _ = reg.alias_is_listed("flashnext", "http://host.docker.internal:18128/v1")
        check("C6 dead socket                            -> REFUSE", ok is False)
    finally:
        reg.urllib.request.urlopen = real

    print("\nD. the probed URL is the provider's STORED one, rewritten for this host")
    check("D1 host.docker.internal -> the docker bridge, /models appended",
          reg.probe_url_for("http://host.docker.internal:18128/v1") == "http://172.17.0.1:18128/v1/models")
    check("D2 a trailing slash does not double up",
          reg.probe_url_for("http://host.docker.internal:8128/v1/") == "http://172.17.0.1:8128/v1/models")
    check("D3 a stored URL on a DIFFERENT port is honoured, not recomputed",
          reg.probe_url_for("http://host.docker.internal:9999/v1") == "http://172.17.0.1:9999/v1/models")

    print("\nE. refresh — HTTP 200 is not the success predicate")
    real_guard = reg.alias_is_listed
    reg.alias_is_listed = lambda key, base_url: (True, "[stubbed] listed")
    try:
        check("E1 happy path: window moves, rc 0",
              reg.refresh(FakeLetta(rows(131072), "ok"), ["flashnext"]) == 0)
        check("E2 Letta returns 200 AND deletes the handle -> rc bit 4 set",
              reg.refresh(FakeLetta(rows(131072), "delete"), ["flashnext"]) & 4 == 4)
        rc = reg.refresh(FakeLetta(rows(131072), "raise"), ["flashnext"])
        check("E3 transport blew up, handle survived -> non-zero but NOT 'lost'",
              rc != 0 and not rc & 4)
        check("E4 transport blew up AND handle gone -> rc bit 4 set",
              reg.refresh(FakeLetta(rows(131072), "raise-then-delete"), ["flashnext"]) & 4 == 4)
        reg.alias_is_listed = real_guard
        reg.alias_is_listed = lambda key, base_url: (False, "[stubbed] not listed")
        check("E5 a refused guard never reaches the PATCH",
              reg.refresh(FakeLetta(rows(131072), "delete"), ["flashnext"]) == 1)
        check("E6 no provider row -> skipped, non-zero, no PATCH",
              reg.refresh(FakeLetta(rows(131072), "delete"), ["ling"]) == 1)
        reg.alias_is_listed = lambda key, base_url: (True, "[stubbed] listed")
        no_url = [{"name": "llamacpp-flashnext", "id": "provider-abcdef123456", "base_url": ""}]
        check("E7 a provider with no base_url refuses BEFORE the PATCH",
              reg.refresh(FakeLetta(rows(131072), "delete", providers=no_url), ["flashnext"]) == 1)
    finally:
        reg.alias_is_listed = real_guard

    passed = sum(1 for _, ok in results if ok)
    print("\n" + "=" * 66)
    print(f"RESULT: {passed}/{len(results)} checks passed")
    print("=" * 66)
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
