#!/usr/bin/env python3
"""Hermetic units for the Hands cage door (deep-scan BUG-03, FIXW3) — no live
services, no network to a real server (only a refused-connect check).

Before FIXW3 the cage's byte-forwarder targeted the WHOLE Hearth app on
127.0.0.1:8094 — so a caged Letta-Code run could reach the unauthenticated
private routes (/api/converse, /api/history, /api/memory) for ANY being, not
just the scoped /v1 proxy. The fix gives the proxy its OWN dedicated loopback
door (HANDS_PROXY_PORT = 8096), served in-process by a proxy-ONLY FastAPI app,
and repoints the cage bridge + the Hands readiness gate at that door.

This file pins the fix so a regression fails loudly:

  ROUTE SCOPE (rider 1 — scoped by CONSTRUCTION, not by filtering):
    - proxy_app serves ONLY /v1/* — no /api* routes at all; a caged /api/*
      request meets a plain 404 (the private handler is simply absent), and a
      blocked /v1 path meets the proxy's own 405 (the door IS mounted).
    - the main Hearth app no longer serves /v1 (the relocation; the /openai/v1
      façade, which lives under /openai, is untouched).

  CONFIG SYNC (rider 1 — the three port constants cannot drift):
    - server.HANDS_PROXY_PORT == manage_router.HANDS_PROXY_PORT ==
      int(hands_cage.PROXY_PORT) == 8096, and none is the old 8094.
    - the cage host-leg forwarder target is 127.0.0.1:8096 (the SECURITY leg),
      and the bwrap argv sets LETTA_BASE_URL=http://127.0.0.1:8096 (they match).

  FAIL-CLOSED READINESS (rider 2 — a dead door blocks every caged launch):
    - proxy_reachable is a preflight GATE key; hands_preflight_ok() is False when
      proxy_reachable is False and True when every mechanism key holds;
      _hands_proxy_reachable defaults to port 8096 and returns False on a refused
      connection (so if 8096 never bound, readiness fails).
"""
from __future__ import annotations

import inspect
import socket
import sys
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO))

import hands_cage  # noqa: E402 — scripts/, the cage launcher (constants + argv)
import manage_router  # noqa: E402 — scripts/, the Hands readiness gate
import server  # noqa: E402 — lazy Letta client; never called here (no serve())

from fastapi.testclient import TestClient  # noqa: E402

_failures: list[str] = []


def ok(label: str, cond: bool, detail: str = "") -> None:
    print(f"  [{'PASS' if cond else 'FAIL'}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        _failures.append(label)


def _route_paths(app) -> list[str]:
    return [getattr(r, "path", "") for r in app.routes]


def main() -> int:
    print("BUG-03 / FIXW3 — Hands cage door scope units")

    # ── ROUTE SCOPE ──────────────────────────────────────────────────────
    proxy_paths = _route_paths(server.proxy_app)
    ok("proxy_app has routes (the /v1 door is built)", len(proxy_paths) > 0,
       f"routes={proxy_paths}")
    ok("proxy_app serves ONLY /v1/* — no non-/v1 route leaks in",
       all(p.startswith("/v1") for p in proxy_paths),
       f"non-/v1 paths: {[p for p in proxy_paths if not p.startswith('/v1')]}")
    ok("proxy_app exposes NO /api* route (the private app is absent, not filtered)",
       not any(p.startswith("/api") for p in proxy_paths))

    main_paths = _route_paths(server.app)
    ok("main app no longer serves /v1 (proxy relocated off HEARTH_PORT)",
       not any(p == "/v1" or p.startswith("/v1/") for p in main_paths),
       f"stray /v1 on main app: {[p for p in main_paths if p.startswith('/v1')]}")
    ok("the /openai/v1 façade is untouched on the main app",
       any(p.startswith("/openai/v1") for p in main_paths))

    # Drive the door: a caged /api/* meets a plain 404 (no handler), and a
    # blocked /v1 path meets the proxy's own 405 (the router is mounted). Neither
    # reaches upstream Letta — 404 is Starlette's, 405 is the proxy's block_all.
    pc = TestClient(server.proxy_app)
    r_hist = pc.get("/api/history", params={"being": "someone_else"})
    ok("caged GET /api/history -> 404 on the proxy door (cross-being read gone)",
       r_hist.status_code == 404, f"status={r_hist.status_code}")
    r_mem = pc.get("/api/memory/someone_else")
    ok("caged GET /api/memory/<other> -> 404 on the proxy door",
       r_mem.status_code == 404, f"status={r_mem.status_code}")
    r_conv = pc.post("/api/converse", json={})
    ok("caged POST /api/converse -> 404 on the proxy door",
       r_conv.status_code == 404, f"status={r_conv.status_code}")
    r_v1 = pc.get("/v1/__scope_probe__")
    ok("blocked /v1 path -> 405 (the proxy router IS mounted, not a 404)",
       r_v1.status_code == 405, f"status={r_v1.status_code}")

    # ── CONFIG SYNC ──────────────────────────────────────────────────────
    s_port = server.HANDS_PROXY_PORT
    m_port = manage_router.HANDS_PROXY_PORT
    c_port = int(hands_cage.PROXY_PORT)
    ok("server.HANDS_PROXY_PORT == 8096", s_port == 8096, f"got {s_port}")
    ok("manage_router.HANDS_PROXY_PORT == 8096", m_port == 8096, f"got {m_port}")
    ok("hands_cage.PROXY_PORT == 8096", c_port == 8096, f"got {c_port}")
    ok("the three proxy-port constants agree", s_port == m_port == c_port)
    ok("none of them is the old shared app port 8094",
       8094 not in (s_port, m_port, c_port))

    host_leg = f"{hands_cage.PROXY_HOST}:{hands_cage.PROXY_PORT}"
    ok("cage host-leg forwarder targets 127.0.0.1:8096 (the security boundary)",
       host_leg == "127.0.0.1:8096", f"got {host_leg}")

    argv = hands_cage._build_bwrap_argv(
        99, Path("/x/Chamber"), Path("/x/Lattice"), Path("/x/Memory"),
        Path("/x/home"), Path("/x/bridge"), "", ["true"])
    base_url = argv[argv.index("LETTA_BASE_URL") + 1] \
        if "LETTA_BASE_URL" in argv else "<absent>"
    ok("bwrap sets the caged LETTA_BASE_URL to the dedicated proxy door",
       base_url == "http://127.0.0.1:8096", f"got {base_url}")
    ok("no stale :8094 in the cage's proxy wiring",
       "8094" not in base_url and "8094" not in host_leg)

    # ── FAIL-CLOSED READINESS ────────────────────────────────────────────
    ok("proxy_reachable is a Hands preflight GATE key",
       "proxy_reachable" in manage_router._HANDS_PREFLIGHT_GATE_KEYS)
    mech_up = {"cage_script_found": True, "letta_code_found": True,
               "bwrap_found": True, "proxy_reachable": True}
    ok("hands_preflight_ok True when every mechanism key holds",
       manage_router.hands_preflight_ok(mech_up) is True)
    ok("hands_preflight_ok FALSE when the proxy door is unreachable "
       "(no caged run starts against a dead door)",
       manage_router.hands_preflight_ok({**mech_up, "proxy_reachable": False})
       is False)
    reach_default = inspect.signature(
        manage_router._hands_proxy_reachable).parameters["port"].default
    ok("the readiness probe defaults to the dedicated proxy port (8096)",
       reach_default == 8096, f"got {reach_default}")
    ok("_hands_proxy_reachable returns False on a refused connection",
       manage_router._hands_proxy_reachable(port=1, timeout=0.3) is False)

    print()
    if _failures:
        print(f"FAIL — {len(_failures)} check(s) failed: {_failures}")
        return 1
    print("ALL PASS — the Hands cage door serves /v1 only; /api is unreachable "
          "from the cage by construction.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
