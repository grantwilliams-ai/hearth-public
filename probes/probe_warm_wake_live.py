#!/usr/bin/env python3
"""Warm-wake live proof — LIVE (Helm server + warm proxy + Letta + the Hearth).

The question the gate left open, answered end to end: does a being's first turn
after its server RESTARTS cost seconds instead of minutes when a warm proxy sits
between Letta and the server (WARM_WAKE_PLAN.md)? Sequence, one Helm key:

  0. --helm-proxy: the Phase 3 shape — the unit's start script launches the proxy
     (<PFX>_WARM_PROXY=1); the probe launches none and expects the unit's proxy at
     port+10000, before and after the restart.
  1. server up (`helm3 start <key>`; its knob file must point <PFX>_SLOT_SAVE_PATH at
     STATE_DIR/<alias> so the server can save/restore its slot — the start script makes
     that directory, llama-server exits 1 without it) and healthy;
  2. the warm proxy up on the bridge (ops/warm_proxy.py --listen P+10000 --target P
     --alias <alias> --state-dir STATE_DIR --warm-on-start);
  3. a BYOK provider registered in Letta at the PROXY's port; a donor probe
     provisioned on the handle; a ~L tokens history seeded (the gate's .af injection);
  4. turn A (cold, measured) and turn B (warm in-process) on the seeded probe;
  5. `helm3 stop` + `helm3 start` — the proxy's warm-on-start restores the saved slot;
  6. turn C after the restart — the number this proof exists for (TTFT, server-side
     prefill tokens from the journal: 0 or a handful = restored);
  7. teardown: probes, provider, proxy, `helm3 stop`, the state dir's files for this alias.
     --keep-server with --helm-proxy hands the running server and claimed test state
     to the admission wrapper; it restores/read-backs the provider before stopping
     the unit and deleting that state. Standalone teardown remains the default.

Bounded, bland, synthetic; never prints ids, secrets or model text. NEVER in
SAFE_OFFLINE_TESTS.

Usage:
    .venv/bin/python3 probes/probe_warm_wake_live.py --key glm47flash --tokens 96000 \
        --state-dir /mnt/vault/services/hearth-state/warm [--out results.json]
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO / "probes"))
import probe_llamacpp_gate as G  # noqa: E402  (the gate's proven helpers)
from probe_lifecycle import load_env  # noqa: E402
import provisioner  # noqa: E402
from letta_client import Letta  # noqa: E402

HOST_IP = G.HOST_IP


def log(m: str) -> None:
    print(m, flush=True)


def proxy_status(port: int) -> dict | None:
    try:
        st, body = G.http("GET", f"http://{HOST_IP}:{port}/warm/status", timeout=10)
        return body if st == 200 and isinstance(body, dict) else None
    except Exception:
        return None


def wait_proxy(port: int, timeout_s: int = 60) -> bool:
    t0 = time.time()
    while time.time() - t0 < timeout_s:
        if proxy_status(port) is not None:
            return True
        time.sleep(1)
    return False



def _roster_keys() -> set:
    """Keys whose provider is a permanent registration (ops/register_llamacpp_providers.py
    ROSTER). A teardown must NOT delete those: Letta soft-deletes the provider and its
    model rows, and the roster handle vanishes from every being's menu until someone
    re-runs the registrar (it happened three times on 2026-09-13)."""
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location("register_llamacpp_providers", str(REPO / "ops/register_llamacpp_providers.py"))
        mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
        return set(mod.ROSTER)
    except Exception:
        return set()

def claim_warm_state(root: Path, expected: str | None, served: str | None) -> Path:
    """Own only the canonical empty alias directory; a refusal grants no cleanup ownership."""
    if not expected or served != expected:
        raise ValueError("missing or mismatched served alias")
    for parent in (root, *root.parents):
        if parent.is_symlink() or not parent.is_dir():
            raise ValueError("warm root is not a plain directory")
    state = root / expected
    if state.is_symlink() or (state.exists() and (not state.is_dir() or any(state.iterdir()))):
        raise ValueError("warm alias state is not empty")
    state.mkdir(exist_ok=True)
    os.chmod(state, 0o700)
    return state


def main() -> int:
    ap = argparse.ArgumentParser(description="Warm-wake live proof (LIVE)")
    ap.add_argument("--key", required=True, choices=sorted(G.ENDPOINTS))
    ap.add_argument("--tokens", type=int, default=96000)
    ap.add_argument("--state-dir", default="/mnt/vault/services/hearth-state/warm")
    ap.add_argument("--out", default=None)
    ap.add_argument("--run-id", default=None, help="admission wrapper's unique run identity")
    ap.add_argument("--keep-server", action="store_true",
                    help="admission wrapper owns final stop and claimed-state cleanup (requires --helm-proxy, --run-id and --out)")
    ap.add_argument("--health-timeout", type=int, default=1500)
    ap.add_argument("--budget", type=int, default=3600)
    ap.add_argument("--helm-proxy", action="store_true",
                    help="Phase 3 shape: the unit's start script launches the proxy (<PFX>_WARM_PROXY=1); "
                         "the probe launches none, expects /warm/status at port+10000, and after the "
                         "restart waits for the unit's NEW proxy to warm")
    args = ap.parse_args()
    if args.keep_server and not (args.helm_proxy and args.run_id and args.out):
        ap.error("--keep-server requires --helm-proxy, --run-id and --out")
    key = args.key
    unit, port = G.ENDPOINTS[key]
    pport = port + 10000
    G.JOURNAL_UNIT = unit
    env = load_env()
    client = Letta(base_url=env["LETTA_BASE_URL"], api_key=env["LETTA_SERVER_PASSWORD"])
    R: dict = {"key": key, "unit": unit, "port": port, "proxy_port": pport, "tokens": args.tokens,
               "run_id": args.run_id,
               "started_utc": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    # The provider name MUST be the one the gate used (llamacpp-<key>): Letta 0.16.8
    # soft-deletes a provider and its model rows, and the provider_models unique
    # constraint ignores is_deleted — a NEW name gets a new provider whose model
    # handle openai-proxy/<alias> is blocked by the old rows ("already exists,
    # skipping"), so the handle never lists. A same-name create restores the old
    # provider, re-points its base_url and undeletes its models (attempt 2, 02:01).
    pname = f"llamacpp-{key}"
    donor = f"hearth-probe-ww-{key}-don"
    subject = f"hearth-probe-ww-{key}-sub"
    workdir = Path("/tmp/claude-1000") if Path("/tmp/claude-1000").is_dir() else Path("/tmp")
    proxy_proc = None
    pid = None
    was_active: list[str] = []   # what this proof's unload took off the card (as the gate records)
    state = None  # No alias-state cleanup until identity and emptiness grant ownership.
    fails: list[str] = []

    def dump():
        if args.out:
            Path(args.out).write_text(json.dumps(R, indent=1))

    # Who lives here (the gate's own read-only check, before anything is touched): this
    # probe unloads the card and deletes/re-creates the key's provider, like the gate.
    occupied, refused, notes = G.check_occupied(env, key, "warm-wake proof")
    if refused:
        for line in refused:
            log(f"[REFUSED] {line}")
        log("[REFUSED] nothing was started, stopped, created or deleted")
        R.update({"occupied": True, "refused": refused, "verdict": "REFUSED"})
        dump()
        return G.EXIT_REFUSED
    R["occupied"] = occupied
    for line in notes:
        log(f"[occupied] {line}")

    try:
        # 1. server
        log(f"[1] {key}: helm3 start (unit {unit}, port {port})")
        if occupied:
            was_active = [k for k in G.active_keys() if k != key]
            if was_active:
                log(f"[occupied] unloading what is on the card now: {', '.join(was_active)}")
        subprocess.run([G.HELM, "unload"], capture_output=True, text=True)
        if not G.unit_active(unit) and G.helm("start", key) != 0:
            fails.append("server start refused"); R["S"] = {"error": "start refused"}; dump(); return 1
        t_health = G.wait_health(port, args.health_timeout)
        if t_health is None:
            fails.append("server never healthy"); R["S"] = {"error": "health timeout"}; dump(); return 1
        facts = G.server_facts(port)
        alias = facts["alias"]
        R["S"] = {"health_s": t_health, **facts, "vram_mib": G.vram_used_mib()}
        log(f"    {json.dumps(R['S'])}")
        try:
            state = claim_warm_state(Path(args.state_dir), G.expected_alias(key), alias)
        except ValueError:
            fails.append("unverified alias or nonempty warm state"); dump(); return 1
        R["handle"] = f"openai-proxy/{alias}"
        R["warm_state_claimed"] = True
        dump()  # Record ownership before any child turn or restart can be interrupted.
        # 2. proxy (ours, or the unit's when --helm-proxy)
        if args.helm_proxy:
            log(f"[2] warm proxy launched by the unit: expecting {HOST_IP}:{pport} -> :{port} (alias {alias})")
        else:
            log(f"[2] warm proxy {HOST_IP}:{pport} -> :{port} (alias {alias})")
            proxy_log = open(workdir / f"warm-proxy-{key}.log", "a")
            proxy_proc = subprocess.Popen([G.VENV_PY, str(REPO / "ops/warm_proxy.py"), "--listen", str(pport), "--target", str(port),
                                           "--alias", alias, "--state-dir", args.state_dir, "--warm-on-start"],
                                          stdout=proxy_log, stderr=subprocess.STDOUT)
        if not wait_proxy(pport):
            fails.append("proxy never answered /warm/status"); dump(); return 1
        R["helm_proxy"] = bool(args.helm_proxy)
        R["proxy_status_start"] = proxy_status(pport)
        # 3. provider at the proxy port + donor + seeded history
        handle = f"openai-proxy/{alias}"
        old = G.provider_find(env, pname)
        if old:
            G.provider_delete(env, old)
        st, pid, err = G.provider_create(env, pname, pport)
        reg = G.registry_lookup(client, handle) if st == 200 else {}
        R["P"] = {"create_status": st, "error": err, **reg}
        log(f"[3] provider via proxy: {json.dumps(R['P'])}")
        if st != 200 or not reg.get("present"):
            fails.append("provider/registry via proxy"); dump(); return 1
        res = provisioner.provision_probe(client, {"name": donor, "category": "api-behavior", "max_turns": 40,
                                                    "purpose": "warm-wake proof donor",
                                                    "tools": ["journal", "chamber", "stop_session"], "model": handle})
        if res.status != "ok":
            fails.append("donor provision failed"); R["donor"] = {"status": res.status}; dump(); return 1
        did = next(iter(client.agents.list(name=donor))).id
        window = G.model_swap.llamacpp_target_window(min(facts["n_ctx"] or 131072, 131072)) if hasattr(G, "model_swap") else 118000
        try:
            import model_swap
            window = model_swap.llamacpp_target_window(min(facts["n_ctx"] or 131072, 131072)) or 118000
        except Exception:
            pass
        G.set_window(client, did, window)
        target = min(args.tokens, window - 10000)
        log(f"[3] seeding ~{target} tokens (window {window})")
        # seed (the gate's long_leg does A + B + C on the subject; we want A and B only, then keep the subject)
        seed = G.long_leg(client, env, key, handle, pport, donor, subject, target, window, args.budget, workdir)
        R["seed"] = {k: v for k, v in seed.items() if k in ("seed_tokens_est", "in_context_rows", "window_live", "pages")}
        R["A_cold"] = seed.get("A_recall")
        R["B_tool"] = seed.get("B_tool_at_depth")
        R["C_warm_before_restart"] = seed.get("C_warm")
        log(f"[4] A cold ttft={R['A_cold'].get('first_content_s')}s recall={R['A_cold'].get('hits')}/3 | "
            f"B ttft={R['B_tool'].get('first_content_s')}s | C warm ttft={R['C_warm_before_restart'].get('first_content_s')}s")
        R["proxy_status_after_turns"] = proxy_status(pport)
        saved = sorted(state.glob("*.bin"))
        R["slot_files"] = [{"bytes": p.stat().st_size} for p in saved]
        log(f"    slot files saved for this alias: {len(saved)} {R['slot_files']}")
        sid = next(iter(client.agents.list(name=subject))).id
        # The save after turn C is still being written when C returns (a 5–10 GB file
        # at the vault's write rate is 20–40 s); a stop that lands mid-write could leave
        # a partial .bin. Wait until every .bin in the alias dir has stopped growing.
        t_b0 = time.time()
        last_sizes = None
        no_save = not (proxy_status(pport) or {}).get("save", True)   # a replay-only alias never writes a .bin
        while time.time() - t_b0 < 300 and not no_save:
            sizes = [p.stat().st_size for p in sorted(state.glob("*.bin"))]
            if sizes and sizes == last_sizes:
                break
            last_sizes = sizes
            time.sleep(5)
        R["bin_settle_s"] = round(time.time() - t_b0, 1)
        R["slot_files"] = [{"bytes": p.stat().st_size} for p in sorted(state.glob("*.bin"))]
        log(f"    slot files settled after {R['bin_settle_s']}s: {R['slot_files']}")
        # 5. restart the SERVER (the proxy stays up and should warm on the health transition)
        log("[5] helm3 stop / start — the wake")
        G.helm("stop", key)
        time.sleep(5)
        t_stop = time.time()
        if G.helm("start", key) != 0:
            fails.append("server restart refused"); dump(); return 1
        t_health2 = G.wait_health(port, args.health_timeout)
        R["restart"] = {"health_s": t_health2}
        if args.helm_proxy:
            # the unit's proxy died with the unit and a new one started with it
            R["restart"]["proxy_back"] = wait_proxy(pport, 120)
            if not R["restart"]["proxy_back"]:
                fails.append("the unit's proxy did not come back after the restart")
        # give the proxy's watcher a moment to notice and warm
        t_w0 = time.time()
        warm_seen = None
        while time.time() - t_w0 < 600:
            ps = proxy_status(pport) or {}
            ev = ps.get("last_warm") or {}   # the proxy's status field (was misnamed here: a 600 s wait, attempt 3)
            if ev and ev.get("ok") is not None and (ps.get("current_slot_key") or ev.get("kind")):
                warm_seen = ps
                break
            time.sleep(2)
        R["proxy_status_after_restart"] = warm_seen or proxy_status(pport)
        log(f"    proxy after restart: {json.dumps(R['proxy_status_after_restart'])}")
        # 6. the turn that matters
        t_turn0 = time.time()
        R["D_after_restart"] = G.turn(client, env, sid, "Reply with the single word: ready.", args.budget)
        R["D_after_restart"]["wall_since_stop_s"] = round(time.time() - t_stop, 1)
        log(f"[6] D after restart: ttft={R['D_after_restart'].get('first_content_s')}s server={R['D_after_restart'].get('server')} "
            f"(wall since stop {R['D_after_restart']['wall_since_stop_s']}s)")
        # a second post-restart turn for the steady state
        R["E_after_restart"] = G.turn(client, env, sid, "Without any tool: which consignment does the first reference code belong to? One line.", args.budget)
        log(f"    E: ttft={R['E_after_restart'].get('first_content_s')}s server={R['E_after_restart'].get('server')}")
        d_ttft = R["D_after_restart"].get("first_content_s") or 9e9
        a_ttft = R["A_cold"].get("first_content_s") or 0
        R["verdict_numbers"] = {"cold_ttft_s": a_ttft, "after_restart_ttft_s": d_ttft,
                                "speedup": round(a_ttft / d_ttft, 1) if d_ttft else None}
        if R["D_after_restart"].get("error"):
            fails.append("post-restart turn errored")
        elif d_ttft > max(15.0, a_ttft * 0.25):
            fails.append(f"post-restart turn not warm (ttft {d_ttft}s vs cold {a_ttft}s)")
    finally:
        X = {}
        for nm in (subject, donor):
            try:
                if list(client.agents.list(name=nm)) or (provisioner.BEINGS_ROOT / nm).exists() \
                        or Path("/mnt/vault/probes").joinpath(f"{nm}.yaml").exists():
                    X[nm] = G.probe_delete(nm)
            except Exception as exc:
                X[nm] = type(exc).__name__
        if pid:
            if key in _roster_keys():
                X["provider_kept"] = True   # a permanent roster provider: leave it registered
            else:
                X["provider_delete_http"] = G.provider_delete(env, pid)
        if proxy_proc:
            proxy_proc.send_signal(signal.SIGINT)
            try:
                proxy_proc.wait(timeout=20)
            except Exception:
                proxy_proc.kill()
            X["proxy_stopped"] = True
        if not args.keep_server:
            G.helm("stop", key)
            time.sleep(4)
        X["server_kept"] = bool(args.keep_server)
        if was_active:
            X["was_running_before"] = was_active
            log("[occupied] running before this proof and stopped by it: " + ", ".join(was_active)
                + " — to put it back: " + " ; ".join(f"helm3 start {k}" for k in was_active))
        X["unit_active_after"] = G.unit_active(unit)
        X["state_cleanup_deferred"] = bool(args.keep_server and state is not None)
        try:
            # The files go; the (empty) alias directory stays: llama-server refuses to start
            # ("not a directory") when its --slot-save-path is missing, and the knob file
            # points the unit here permanently.
            alias_dir = state
            if not args.keep_server and alias_dir is not None and not alias_dir.is_symlink() and alias_dir.is_dir():
                n = 0
                for p in alias_dir.iterdir():
                    p.unlink(); n += 1
                X["state_files_removed"] = n
        except Exception as exc:
            X["state_cleanup"] = type(exc).__name__
        X["leftover_agents"] = len([a for a in client.agents.list() if "ww-" in (getattr(a, "name", "") or "")])
        R["X"] = X
        R["fails"] = fails
        R["verdict"] = "PASS" if not fails else "FAIL"
        R["ended_utc"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        dump()
        log(f"[X] {json.dumps(X)}")
        log(f"[VERDICT] warm-wake {key}: {R['verdict']} {fails} {R.get('verdict_numbers')}")
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
