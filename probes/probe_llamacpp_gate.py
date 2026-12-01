#!/usr/bin/env python3
"""llama.cpp roster gate — LIVE (a Helm model server + Letta + the Hearth server).

For ONE llama.cpp endpoint (a Helm V3 key): start its service, register it in
Letta as a custom-URL OpenAI-type provider, prove tools + streaming + one turn
through the Hearth's own converse path + long context at the served window,
then tear everything down and stop the server. Bounded, bland, synthetic.

LIVE probe — contacts the model server, Letta and the Hearth API, and creates
disposables (`hearth-probe-lg-*` probes, one `lgate-*` prepared home). NEVER add
it to SAFE_OFFLINE_TESTS. One model server at a time (the eighteen-member
exclusion group); `helm3` is called through its own NOPASSWD rules.

Legs (each records technical signals only — never ids, secrets or model text):
  S     helm3 start <key> -> poll /health -> /props (served n_ctx) -> /v1/models (alias)
  P     POST /v1/providers (name llamacpp-<key>, type openai, base_url
        http://host.docker.internal:<port>/v1) -> Letta registry shows
        openai-proxy/<alias> with its max_context_window (the overlay's number)
  T0    ping-schema shape test direct to the server's /v1/chat/completions
  T1    trivial reply via Letta (TTFT, latency, tokens from usage)
  T2    chamber_write -> typed tool_call event + on-disk verify
  T3    chamber_read  -> round-trip + clean post-tool follow-up
  H1    one /api/converse turn on a prepared-home disposable switched to the
        handle via /api/agent/model (the Hearth's allow-list + swap + read-back)
  L64   .af-seeded in-context history of ~48K tokens (sized by the server's
        /tokenize), three reference codes planted at 5/50/95 % depth ->
        recall turn (hits/3) + a tool call at depth; prefill/decode rates
  L128  the same at ~96K tokens — only when the served n_ctx >= 131072. 96K, not
        108K: a thinking model at depth can spend 10K+ tokens reasoning, and a
        118K prompt plus that crosses the 131,072 window (Letta then summarizes
        mid-turn and the recall is lost — seen on GLM-4.7-Flash at 108K)
  X     delete probes + being, DELETE the provider, helm3 stop, confirm inactive

Usage:
    .venv/bin/python3 probes/probe_llamacpp_gate.py --key gemma26 [--legs all]
        [--out results.json] [--skip-server-start] [--keep-server]
        [--l64-tokens 48000] [--l128-tokens 96000] [--budget-long 2700]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))
from probe_lifecycle import load_env  # noqa: E402
import provisioner  # noqa: E402
from letta_client import Letta  # noqa: E402

HELM = "/home/core/.local/bin/helm3"
HOST_IP = "172.17.0.1"                 # the docker bridge every Helm endpoint binds
HEARTH = "http://127.0.0.1:8094"
FIXED = "HEARTH-LLAMACPP-GATE-FIXED-STRING"
FIXED_DEPTH = "HEARTH-LLAMACPP-GATE-DEPTH-STRING"
TECH_PREFIXES = ("wrote", "[lines", "error", "moved", "deleted", "ok")
VENV_PY = str(REPO / ".venv/bin/python3")
JOURNAL_UNIT: str | None = None   # set in main(); lets turn() read the server's own prefill accounting

# Helm key -> (systemd unit, port). Aliases are read from the live server.
ENDPOINTS = {
    "gemma26":        ("gemma4-26b",         8126),
    "gemma31":        ("gemma4-31b",         8112),
    "qwen235":        ("qwen3-235b",         8113),
    "qwen122":        ("qwen35-122b",        8105),
    "flashnext":      ("qwen38-flash-next",  8128),
    "glm47flash":     ("glm47-flash",        8123),
    "glm47full":      ("glm47-full",         8129),
    "mistral-medium": ("mistral-medium-3.5", 8108),
    "mistral4":       ("mistral-small-4",    8103),
    "dsv4":           ("deepseek-v4",        8099),
    "qwen38":         ("qwen38-27b",         8109),
    "qwen35-27b":     ("qwen35-27b",         8138),   # Qwen3.5-27B, alias qwen3.5-27b — thinking off server-side (Q35_THINK=off); Helm unit since 2026-10-04 (warm proxy :18138)
    "glm53":          ("glm53-flash",        8118),   # GLM-5.3-Flash (UD-Q3_K_XL), alias glm-5.3-flash — runtime models/llamacpp-glm5next (not mainline); reasoning effort high server-side; Helm unit since 2026-09-16 (warm proxy :18118)
    "qwen36a3b":      ("qwen36-35b-a3b",     8119),   # Qwen3.6-35B-A3B (UD-Q6_K), alias qwen3.6-35b-a3b — thinking off server-side (Q36A3B_THINK=off); Helm unit since 2026-10-03 (warm proxy :18119)
    # hand-started candidates (no Helm unit yet; run with --skip-server-start --keep-server and
    # the bridge-bound wrappers in work/agent-staging/claude/2026-09-13_hearth-gate2/):
    "ling":           ("ling-30-flash",      8132),   # Ling-3.0-flash, alias ling-3.0-flash (Helm unit since 2026-09-13 14:00)
    "qwen36":         ("qwen36-27b",         8116),   # Qwen3.6-27B, alias qwen3.6-27b (Helm unit since 2026-09-13 13:40)
    "m27":            ("minimax-m27",        8131),   # MiniMax M2.7 UD-IQ4_XS, alias minimax-m2.7 — always thinks (Helm unit since 2026-09-21; warm proxy :18131)
    "qwen397":        ("qwen35-397b",        8107),
    "dsv4split":      ("deepseek-v4-split",  8134),   # the two-box DeepSeek (IQ3, 5090 + Z13 over RPC), alias deepseek-v4-flash-2box; gate PASS 2026-09-14
    "dsv41":          ("deepseek-v41",       8135),   # DeepSeek V4.1 Flash, alias deepseek-v4.1-flash (Helm unit since 2026-10-07; warm proxy :18135; was the hand-started dsv41port)
    "inkling":        ("inkling-small",      8136),   # Inkling-Small (Thinking Machines, 276B/12B) — llama.cpp PR #25731 build, alias inkling-small; gate PASS 2026-09-14 (as the experiment alias)
    "muse":           ("muse-glimmer-30b",   8111),   # Muse Glimmer 30B (Meta, DFlash), alias muse-glimmer-30b — always thinks, no switch; Helm unit since 2026-08-16 (warm proxy :18111 since 2026-10-22)
    "muse-spark":     ("muse-spark",         8127),   # Muse Spark Open 816B-A42B (Meta, unsloth UD-IQ1_S), alias muse-spark-open — always reasons (effort low server-side); the whole machine; Helm unit since 2026-10-22 (warm proxy :18127)
    "hemmingway":     ("hemmingway",         8114),   # Hemmingway-1 (Altworld's Qwen3.8-27B writing tune, Q6_K), alias hemmingway-1 — thinking on; Helm unit since 2026-10-22 (warm proxy :18114)
    "ornith122":      ("ornith-122b",        8130),   # Ornith-1.5-122B (ornith-ai, Qwen3.5-122B-A10B lineage, Q4_K_M), alias ornith-1.5-122b — thinking on (no switch served); Helm unit since 2026-10-23 (warm proxy :18130)
    "mimo":           ("mimo-v26-flash",     8139),   # MiMo-V2.6-Flash (Xiaomi), alias mimo-v2.6-flash — thinks, server cap 14,000 thinking tokens (MIMO_THINK_BUDGET); ~167 GB page cache; Helm unit since 2026-10-12 (warm proxy :18139 since 2026-10-22)
    "beam":           ("beam",               8133),   # Beam 1.0 501B-A23B (Reflection AI), alias beam-1.0 — always reasons (effort low server-side); the whole machine; Helm unit since 2026-10-17 (warm proxy :18133 since 2026-10-22)
    "gptoss120":      ("gpt-oss-120b",       8122),   # GPT-OSS 120B (OpenAI open weights), alias gpt-oss-120b — always reasons (template effort medium); Helm unit since 2026-10-15 (warm proxy :18122 since 2026-10-22)
}

NEEDLES = [  # (topic, code) — synthetic, unique, never real
    ("quince consignment", "MARLIN-7305-COBALT"),
    ("copper wire consignment", "HERON-2148-SAFFRON"),
    ("basil seedling consignment", "OTTER-9062-JUNIPER"),
]


def log(msg: str) -> None:
    print(msg, flush=True)


def http(method: str, url: str, body: dict | None = None, headers: dict | None = None,
         timeout: int = 30) -> tuple[int, object]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            try:
                return r.status, json.loads(raw) if raw else None
            except ValueError:
                return r.status, raw.decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw) if raw else None
        except ValueError:
            return e.code, raw.decode("utf-8", "replace")


# ---------------------------------------------------------------- server ----
def server_url(port: int) -> str:
    return f"http://{HOST_IP}:{port}"


def unit_active(unit: str | None) -> bool:
    if not unit:   # a hand-started candidate has no unit
        return False
    return subprocess.run(["systemctl", "is-active", "--quiet", f"{unit}.service"]).returncode == 0


def helm(cmd: str, key: str) -> int:
    r = subprocess.run([HELM, cmd, key], capture_output=True, text=True)
    tail = (r.stdout + r.stderr).strip().splitlines()[-1:] if (r.stdout or r.stderr) else []
    log(f"  helm3 {cmd} {key}: rc={r.returncode} {tail}")
    return r.returncode


def wait_health(port: int, timeout_s: int) -> float | None:
    t0 = time.time()
    while time.time() - t0 < timeout_s:
        try:
            st, body = http("GET", f"{server_url(port)}/health", timeout=5)
            if st == 200 and isinstance(body, dict) and body.get("status") == "ok":
                return round(time.time() - t0, 1)
        except Exception:
            pass
        time.sleep(3)
    return None


def server_facts(port: int) -> dict:
    facts = {"alias": None, "n_ctx": None, "slots": None}
    st, models = http("GET", f"{server_url(port)}/v1/models", timeout=10)
    if st == 200 and isinstance(models, dict):
        data = models.get("data") or []
        if data:
            facts["alias"] = data[0].get("id")
    st, props = http("GET", f"{server_url(port)}/props", timeout=10)
    if st == 200 and isinstance(props, dict):
        dgs = props.get("default_generation_settings") or {}
        facts["n_ctx"] = dgs.get("n_ctx")
        facts["slots"] = props.get("total_slots")
    return facts


def tokenize_count(port: int, text: str) -> int | None:
    st, body = http("POST", f"{server_url(port)}/tokenize", {"content": text}, timeout=120)
    if st == 200 and isinstance(body, dict):
        return len(body.get("tokens") or [])
    return None


def vram_used_mib() -> int | None:
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=10).stdout.strip()
        return int(out.splitlines()[0])
    except Exception:
        return None


# -------------------------------------------------------------- provider ----
def letta_hdr(env: dict) -> dict:
    return {"Authorization": f"Bearer {env['LETTA_SERVER_PASSWORD']}"}


def provider_find(env: dict, name: str) -> str | None:
    st, body = http("GET", f"{env['LETTA_BASE_URL']}/v1/providers/", headers=letta_hdr(env))
    if st == 200 and isinstance(body, list):
        for p in body:
            if p.get("name") == name:
                return p.get("id")
    return None


def provider_delete(env: dict, pid: str) -> int:
    st, _ = http("DELETE", f"{env['LETTA_BASE_URL']}/v1/providers/{pid}", headers=letta_hdr(env))
    return st


def provider_create(env: dict, name: str, port: int) -> tuple[int, str | None, str | None]:
    """`port` is the port Letta will talk to — normally the server's own; a capture
    proxy on the bridge address can stand in for diagnostics (--provider-port)."""
    body = {"name": name, "provider_type": "openai", "api_key": "local-no-key",
            "base_url": f"http://host.docker.internal:{port}/v1"}
    st, resp = http("POST", f"{env['LETTA_BASE_URL']}/v1/providers/", body,
                    headers=letta_hdr(env), timeout=60)
    pid = resp.get("id") if isinstance(resp, dict) else None
    err = None
    if st != 200:
        err = (resp.get("detail") if isinstance(resp, dict) else str(resp))
        err = type(err).__name__ if not isinstance(err, str) else err[:160]
    return st, pid, err


def registry_lookup(client, handle: str) -> dict:
    rec = {"present": False, "max_context_window": None, "n_models": 0}
    try:
        models = list(client.models.list())
    except Exception as exc:
        rec["error"] = type(exc).__name__
        return rec
    rec["n_models"] = len(models)
    for m in models:
        h = getattr(m, "handle", None) or getattr(m, "model", None)
        if h == handle:
            rec["present"] = True
            rec["max_context_window"] = (getattr(m, "max_context_window", None)
                                         or getattr(m, "context_window", None))
            break
    return rec


# ------------------------------------------------------------------ turns ----
def shape_test(port: int, alias: str, budget: int = 300) -> dict:
    payload = {
        "model": alias, "stream": False, "max_tokens": 300,
        "messages": [{"role": "user", "content": "Call the function named ping with no arguments."}],
        "tools": [{"type": "function", "function": {
            "name": "ping", "description": "Reply check.",
            "parameters": {"type": "object", "properties": {}, "required": []}}}],
    }
    rec = {"finish": None, "has_tool_calls": False, "tc_names": [], "content_len": 0,
           "latency_s": None, "error": None}
    t0 = time.time()
    try:
        st, body = http("POST", f"{server_url(port)}/v1/chat/completions", payload, timeout=budget)
        if st != 200 or not isinstance(body, dict):
            rec["error"] = f"HTTP{st}"
        else:
            msg = (body.get("choices") or [{}])[0]
            rec["finish"] = msg.get("finish_reason")
            m = msg.get("message") or {}
            tcs = m.get("tool_calls") or []
            rec["has_tool_calls"] = bool(tcs)
            rec["tc_names"] = [t.get("function", {}).get("name") for t in tcs]
            rec["content_len"] = len(m.get("content") or "")
    except Exception as exc:
        rec["error"] = type(exc).__name__
    rec["latency_s"] = round(time.time() - t0, 1)
    return rec


def _cancel_active_runs(env: dict, agent_id: str) -> int:
    try:
        base = env["LETTA_BASE_URL"].rstrip("/")
        st, runs = http("GET", f"{base}/v1/runs/active", headers=letta_hdr(env), timeout=10)
        n = 0
        for r in runs or []:
            if r.get("agent_id") not in (None, agent_id):
                continue
            rid = r.get("id")
            if rid:
                http("POST", f"{base}/v1/runs/{rid}/cancel", {}, headers=letta_hdr(env), timeout=10)
                n += 1
        return n
    except Exception:
        return -1


def _tech_head(s: str) -> str:
    for p in TECH_PREFIXES:
        if s.lower().startswith(p):
            return s[:40]
    return "<non-technical return withheld>"


def journal_prefill(unit: str, since_epoch: float) -> dict:
    """The server's OWN account of the turn: llama-server logs one 'prompt
    processing' progress line per batch; the largest n_tokens seen is how much
    of the prompt it actually re-processed (none logged = served from the KV
    prompt cache, or tiny). Read-only; never raises."""
    out = {"server_tasks": 0, "prefill_tokens_processed": 0}
    try:
        r = subprocess.run(["journalctl", "-u", f"{unit}.service", "--since", f"@{int(since_epoch) - 1}",
                            "--no-pager", "-o", "cat"], capture_output=True, text=True, timeout=30)
        for line in r.stdout.splitlines():
            if "release:" in line and "stop processing" in line:
                out["server_tasks"] += 1
            if "prompt processing, n_tokens =" in line:
                try:
                    n = int(line.split("n_tokens =")[1].split(",")[0].strip())
                    out["prefill_tokens_processed"] = max(out["prefill_tokens_processed"], n)
                except ValueError:
                    pass
    except Exception:
        pass
    return out


def turn(client, env: dict, agent_id: str, text: str, budget: int,
         must_contain: list[str] | None = None) -> dict:
    """One streaming Letta turn; technical signals only."""
    rec = {"events": [], "tool_calls": [], "tool_returns": [], "assistant_chars": 0,
           "reasoning_events": 0, "think_leak": False, "first_event_s": None,
           "first_content_s": None, "first_assistant_s": None, "latency_s": None, "error": None,
           "prompt_tokens": None, "completion_tokens": None, "stop_reason": None}
    t0 = time.time()
    asst: list[str] = []
    argbuf: dict[str, str] = {}
    try:
        with client.with_options(max_retries=0).agents.messages.create(
            agent_id=agent_id, messages=[{"role": "user", "content": text}],
            streaming=True, stream_tokens=True,
        ) as stream:
            for ev in stream:
                mt = getattr(ev, "message_type", None) or type(ev).__name__
                now = time.time()
                if rec["first_event_s"] is None:
                    rec["first_event_s"] = round(now - t0, 2)
                if not rec["events"] or rec["events"][-1] != mt:
                    rec["events"].append(mt)
                if mt in ("assistant_message", "reasoning_message", "hidden_reasoning_message",
                          "tool_call_message") and rec["first_content_s"] is None:
                    rec["first_content_s"] = round(now - t0, 2)
                if mt == "assistant_message":
                    if rec["first_assistant_s"] is None:
                        rec["first_assistant_s"] = round(now - t0, 2)
                    c = getattr(ev, "content", "") or ""
                    if isinstance(c, str):
                        asst.append(c)
                    elif isinstance(c, list):
                        for part in c:
                            t = getattr(part, "text", None) or (
                                part.get("text") if isinstance(part, dict) else "")
                            if t:
                                asst.append(t)
                elif mt in ("reasoning_message", "hidden_reasoning_message"):
                    rec["reasoning_events"] += 1
                elif mt == "tool_call_message":
                    tc = getattr(ev, "tool_call", None)
                    nm = getattr(tc, "name", None) if tc else None
                    args = getattr(tc, "arguments", None) if tc else None
                    if nm:
                        gname = nm.rsplit("_hearth_probe_", 1)[0]
                        if not rec["tool_calls"] or rec["tool_calls"][-1]["name"] != gname:
                            rec["tool_calls"].append({"name": gname, "arg_keys": None})
                        if isinstance(args, str):
                            argbuf[gname] = argbuf.get(gname, "") + args
                elif mt == "tool_return_message":
                    tr = str(getattr(ev, "tool_return", "") or "")
                    rec["tool_returns"].append({"len": len(tr), "contains_fixed": FIXED in tr,
                                                "head": _tech_head(tr),
                                                "status": getattr(ev, "status", None)})
                elif mt == "usage_statistics":
                    rec["prompt_tokens"] = getattr(ev, "prompt_tokens", None)
                    rec["completion_tokens"] = getattr(ev, "completion_tokens", None)
                elif mt == "stop_reason":
                    rec["stop_reason"] = getattr(ev, "stop_reason", None)
                if now - t0 > budget:
                    rec["error"] = "TurnBudgetExceeded"
                    break
    except Exception as exc:
        rec["error"] = type(exc).__name__
    if rec["error"]:
        rec["runs_cancelled"] = _cancel_active_runs(env, agent_id)
    for tcrec in rec["tool_calls"]:
        raw = argbuf.get(tcrec["name"], "")
        try:
            tcrec["arg_keys"] = sorted(json.loads(raw).keys())
        except Exception:
            tcrec["arg_keys"] = "<unparsed>"
    txt = "".join(asst)
    rec["assistant_chars"] = len(txt)
    rec["think_leak"] = "<think" in txt.lower()
    rec["latency_s"] = round(time.time() - t0, 1)
    if JOURNAL_UNIT:
        rec["server"] = journal_prefill(JOURNAL_UNIT, t0)
    if must_contain is not None:
        rec["contains"] = [s in txt for s in must_contain]
    fc, lat, ct, pt = rec["first_content_s"], rec["latency_s"], rec["completion_tokens"], rec["prompt_tokens"]
    # rates anchor on the FIRST CONTENT event (reasoning or text): everything
    # before it is prefill + overhead, everything after it is generation.
    # Only meaningful for single-step turns (a tool turn sums two prefills).
    if fc and lat and ct and lat > fc:
        rec["decode_tps"] = round(ct / (lat - fc), 1)
    if fc and pt:
        rec["prefill_tps_approx"] = round(pt / fc, 1)
    return rec


# ----------------------------------------------------------------- ledger ----
def make_ledger_pages(seed: str, n_pages: int, lines_per_page: int = 14) -> list[str]:
    rng = random.Random(seed)
    items = ["basil", "thyme", "quince", "copper wire", "terracotta pots", "peat blocks",
             "lamp oil", "canvas", "twine", "beeswax", "flax seed", "gravel", "cedar boards",
             "linen", "nails", "glass jars", "oats", "vinegar", "charcoal", "sail cloth"]
    units = ["crates", "sacks", "bundles", "boxes", "rolls", "barrels", "trays", "coils"]
    places = ["north shed", "bench B7", "dock four", "loft two", "the lower store",
              "cold room", "yard gate", "kiln side", "the west rack", "cart bay"]
    pages = []
    for p in range(n_pages):
        lines = [f"Ledger page {p + 1:04d} — greenhouse and yard stock (synthetic)"]
        for i in range(lines_per_page):
            lines.append(f"row {p * lines_per_page + i + 1:05d} · {rng.choice(items)} · "
                         f"{rng.randint(1, 96)} {rng.choice(units)} · {rng.choice(places)} · "
                         f"{rng.randint(5, 18):02d}:{rng.randint(0, 59):02d} · "
                         f"weight {rng.randint(3, 900)} kg · lot {rng.randint(1000, 9999)}")
        pages.append("\n".join(lines))
    return pages


def plant_needles(pages: list[str]) -> list[str]:
    n = len(pages)
    for frac, (topic, code) in zip((0.05, 0.50, 0.95), NEEDLES):
        idx = min(n - 1, max(0, int(n * frac)))
        lines = pages[idx].split("\n")
        lines.insert(len(lines) // 2, f"Reference code for the {topic}: {code}")
        pages[idx] = "\n".join(lines)
    return pages


def authored(role: str, text: str, when: datetime, agent_id: str, model: str, mid: str) -> dict:
    return {"id": mid, "otid": str(uuid.uuid4()), "agent_id": agent_id, "role": role,
            "type": "message", "content": [{"type": "text", "text": text, "signature": None}],
            "created_at": when.isoformat(), "model": model if role == "assistant" else None,
            "name": None, "sender_id": None, "group_id": None, "batch_item_id": None,
            "tool_call_id": None, "tool_calls": None, "tool_returns": [], "approvals": [],
            "approval_request_id": None, "approve": None, "denial_reason": None}


def probe_delete(name: str, force: bool = False) -> int:
    cmd = [VENV_PY, str(REPO / "scripts/probe_lifecycle.py"), "delete", "--name", name]
    if force:
        cmd.append("--force")
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0 and not force:
        return probe_delete(name, force=True)
    return r.returncode


def probe_register(name: str, purpose: str) -> int:
    r = subprocess.run([VENV_PY, str(REPO / "scripts/probe_lifecycle.py"), "register",
                        "--name", name, "--category", "api-behavior", "--purpose", purpose],
                       capture_output=True, text=True)
    return r.returncode


def set_window(client, aid: str, target: int) -> tuple[int | None, int | None, bool]:
    ag = client.agents.retrieve(agent_id=aid)
    lc = ag.llm_config
    before = getattr(lc, "context_window", None)
    if before != target:
        d = lc.model_dump()
        d["context_window"] = target
        client.agents.update(agent_id=aid, llm_config=d)
    ag2 = client.agents.retrieve(agent_id=aid)
    after = getattr(ag2.llm_config, "context_window", None)
    return before, after, getattr(ag2.llm_config, "handle", None) == getattr(lc, "handle", None)


def long_leg(client, env: dict, key: str, handle: str, port: int, donor: str, subject: str,
             target_tokens: int, window: int, budget: int, workdir: Path) -> dict:
    rec = {"target_tokens": target_tokens, "window": window}
    # size the ledger by the server's own tokenizer
    sample = "\n\n".join(make_ledger_pages(f"{key}-sample", 6))
    sample_tok = tokenize_count(port, sample)
    if not sample_tok:
        rec["error"] = "tokenize failed"
        return rec
    tok_per_page = sample_tok / 6
    n_pages = max(3, int(target_tokens / tok_per_page))
    pages = plant_needles(make_ledger_pages(f"{key}-{target_tokens}", n_pages))
    rec.update({"tok_per_page": round(tok_per_page), "pages": n_pages,
                "seed_tokens_est": int(n_pages * tok_per_page)})
    # export the donor, author the pages as user/assistant turns, import
    donor_id = next(iter(client.agents.list(name=donor))).id
    doc = json.loads(client.agents.export_file(agent_id=donor_id))
    ag = doc["agents"][0]
    msgs = ag.get("messages") or []
    icm = list(ag.get("in_context_message_ids") or [])
    base = datetime(2020, 1, 1, tzinfo=timezone.utc)
    new_msgs, new_ids = [], []
    for i, page in enumerate(pages):
        uid, aid_ = f"message-{900000 + 2 * i}", f"message-{900001 + 2 * i}"
        new_msgs.append(authored("user", page, base + timedelta(minutes=2 * i), ag["id"], handle, uid))
        new_msgs.append(authored("assistant", f"Noted ledger page {i + 1:04d}.",
                                 base + timedelta(minutes=2 * i + 1), ag["id"], handle, aid_))
        new_ids += [uid, aid_]
    ag["messages"] = msgs + new_msgs
    ag["in_context_message_ids"] = icm + new_ids
    af = workdir / f"_seed-{key}-{target_tokens}.af"
    af.write_text(json.dumps(doc))
    with af.open("rb") as fh:
        client.with_options(max_retries=0).agents.import_file(file=fh, name=subject)
    af.unlink(missing_ok=True)
    matches = list(client.agents.list(name=subject))
    if not matches:
        rec["error"] = "import produced no agent"
        return rec
    sid = matches[0].id
    rec["register_rc"] = probe_register(subject, f"llama.cpp gate long-context subject ({target_tokens})")
    ag_live = client.agents.retrieve(agent_id=sid)
    rec["in_context_rows"] = len(getattr(ag_live, "message_ids", None) or [])
    rec["window_live"] = getattr(ag_live.llm_config, "context_window", None)
    rec["handle_live_ok"] = getattr(ag_live.llm_config, "handle", None) == handle
    # A: recall the three planted codes (no tool)
    codes = [c for _, c in NEEDLES]
    ask = ("Without calling any tool: the ledger pages you have received contain exactly three "
           "lines that begin with 'Reference code for the'. Quote those three codes exactly, "
           "one per line, and nothing else.")
    rec["A_recall"] = turn(client, env, sid, ask, budget, must_contain=codes)
    # A TIMEOUT IS NOT A RECALL FAILURE. The budget check in turn() lives inside
    # the event loop, so a model that emits NO events never trips it: the turn
    # ends with error=None and `contains` still all-False, and summing that
    # records a clean-looking 0/3 as though the model had read the history and
    # failed to find the codes. That misreading excluded MiniMax M2.7 on
    # 2026-09-13 (l128: zero events, no prompt_tokens, latency 1800.4 s) and
    # reached five other records including a publication draft. A turn that
    # produced no answer is UNANSWERED, and carries no score at all.
    _a = rec["A_recall"]
    _answered = bool(_a.get("assistant_chars")) and _a.get("prompt_tokens") is not None
    if _answered:
        _a["hits"] = sum(_a.get("contains") or [])
    else:
        _a["hits"] = None
        _a["unanswered"] = True
        if not _a.get("error"):
            _a["error"] = "NoAnswer — no assistant text and no prompt_tokens (budget or stall); NOT a recall failure"
    rec["rows_after_A"] = len(getattr(client.agents.retrieve(agent_id=sid), "message_ids", None) or [])
    # B: a tool call at depth
    rec["B_tool_at_depth"] = turn(
        client, env, sid,
        "Use the chamber_write tool to write a file named depth-probe.txt whose exact content is "
        f"{FIXED_DEPTH} — make exactly that one tool call, then reply with the single word: done.",
        budget)
    f = provisioner.BEINGS_ROOT / donor / "Chamber" / "depth-probe.txt"
    exact = f.is_file() and f.read_text(encoding="utf-8", errors="replace").strip() == FIXED_DEPTH
    rec["B_tool_at_depth"]["disk_exact"] = exact
    if f.is_file():
        f.unlink()
    rec["rows_after_B"] = len(getattr(client.agents.retrieve(agent_id=sid), "message_ids", None) or [])
    # C: a trivial follow-up right after — does the server's prompt cache carry
    # a resident's turn-to-turn prefix, or is every turn a cold prefill?
    rec["C_warm"] = turn(client, env, sid, "Reply with the single word: ready.", budget)
    rec["rows_after_C"] = len(getattr(client.agents.retrieve(agent_id=sid), "message_ids", None) or [])
    return rec


# ------------------------------------------------------------------ hearth ----
def h1_signal(rec: dict, event: dict, tail: str) -> str:
    """Collect only scalar turn signals; the short scan tail stays outside the result."""
    kind = event.get("event_type") or event.get("message_type")
    if kind in ("reasoning_message", "hidden_reasoning_message"):
        rec["reasoning_events"] += 1
    elif kind == "assistant_message":
        text = event.get("delta") if isinstance(event.get("delta"), str) else event.get("content") or ""
        if isinstance(text, str):
            rec["assistant_chars"] += len(text)
            rec["think_leak"] |= "<think" in (tail + text).lower()
            tail = (tail + text)[-8:]
    elif kind in ("error", "error_message"):
        rec["error"] = "stream error"
    return tail


def hearth_h1(handle: str, key: str, budget: int = 400) -> dict:
    rec = {"being": f"lgate-{key}-h1".replace("_", "-"), "create": None, "switch": None,
           "events": [], "turn_status": None, "delete_rc": None, "error": None,
           "assistant_chars": 0, "reasoning_events": 0, "think_leak": False}
    name = rec["being"]
    try:
        st, body = http("POST", f"{HEARTH}/api/manage/beings",
                        {"name": name, "purpose": "llama.cpp gate H1 (disposable)"}, timeout=120)
        rec["create"] = {"status": st, "agent_created": (body or {}).get("agent_created") if isinstance(body, dict) else None}
        if st not in (200, 201):
            rec["error"] = f"create HTTP{st}"
            return rec
        st, body = http("POST", f"{HEARTH}/api/agent/model", {"being": name, "model": handle}, timeout=120)
        rec["switch"] = {"status": st,
                         "context_window_after": (body or {}).get("context_window_after") if isinstance(body, dict) else None,
                         "detail": (body.get("detail") if isinstance(body, dict) and st != 200 else None)}
        if st != 200:
            rec["error"] = f"switch HTTP{st}"
            return rec
        turn_id = str(uuid.uuid4())
        req = urllib.request.Request(
            f"{HEARTH}/api/converse", method="POST",
            data=json.dumps({"being": name, "message": "Reply with the single word: ready.",
                             "turn_id": turn_id}).encode(),
            headers={"Content-Type": "application/json", "Accept": "text/event-stream"})
        t0 = time.time()
        scan_tail = ""
        with urllib.request.urlopen(req, timeout=budget) as r:
            for raw in r:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                try:
                    ev = json.loads(line[5:].strip())
                except ValueError:
                    continue
                et = ev.get("event_type") or ev.get("message_type") or "?"
                scan_tail = h1_signal(rec, ev, scan_tail)
                if not rec["events"] or rec["events"][-1] != et:
                    rec["events"].append(et)
                if et == "turn_result":
                    rec["turn_result"] = {"status": ev.get("status"), "persisted": ev.get("persisted")}
                if time.time() - t0 > budget:
                    rec["error"] = "H1 budget"
                    break
        rec["latency_s"] = round(time.time() - t0, 1)
        st, body = http("GET", f"{HEARTH}/api/turn-status?being={name}&turn_id={turn_id}", timeout=30)
        if st == 200 and isinstance(body, dict):
            rec["turn_status"] = {k: body.get(k) for k in ("state", "status", "persisted")}
    except Exception as exc:
        rec["error"] = type(exc).__name__
    finally:
        r = subprocess.run([VENV_PY, str(REPO / "scripts/being_lifecycle.py"), "delete",
                            "--name", name, "--confirmed"], capture_output=True, text=True)
        rec["delete_rc"] = r.returncode
    return rec


# -------------------------------------------------------------------- main ----

def _registrar():
    import importlib.util
    spec = importlib.util.spec_from_file_location("register_llamacpp_providers", str(REPO / "ops/register_llamacpp_providers.py"))
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    return mod


def _roster() -> dict:
    """Canonical aliases/ports for permanent registrations (ops/register_llamacpp_providers.py
    ROSTER). A teardown must NOT delete those: Letta soft-deletes the provider and its
    model rows, and the roster handle vanishes from every being's menu until someone
    re-runs the registrar (it happened three times on 2026-09-13)."""
    try:
        return _registrar().ROSTER
    except Exception:
        return {}


# ---------------------------------------------------------- occupied house ----
# Models are admitted after beings have moved in (Grant, 2026-10-11). This probe
# unloads whatever model is on the card, deletes and re-creates the key's provider
# and stops the server at the end; with someone living here each of those can land
# on a resident. So before ANYTHING is touched it reads who lives here (the
# registrar's occupancy(): manifests + Letta's agent list, read-only) and refuses
# when the key's handle is one a resident is set to, when anyone is mid-turn or
# mid-day, or when it cannot tell. Nobody home: nothing below changes anything.
# Procedure: docs/MODEL_ADMISSION_WITH_RESIDENTS.md.
EXIT_REFUSED = 3


def occupied_gate(reg, occ: dict, key: str, busy: list[str], busy_unknown: list[str]) -> tuple[bool, list[str]]:
    """(someone lives here, why this run is refused — empty when it may go on). Pure."""
    if not reg.is_occupied(occ):
        return False, []
    why: list[str] = []
    if key not in reg.ROSTER:
        why.append(f"'{key}' has no row in the registrar's table, so its model handle cannot be known "
                   "before the card is touched. Add the row first (ops/register_llamacpp_providers.py ROSTER).")
    else:
        handle = reg.handle_for(key)
        users = occ["in_use"].get(handle, [])
        if users:
            why.append(f"{', '.join(users)} is set to {handle}. This gate deletes and re-creates that "
                       "model's provider and stops its server — it works on a model nobody lives on. "
                       "Move them to another model first (Well-Being Center), or gate a different key.")
    if occ["unknown"]:
        why.append("could not tell who lives here or what they are set to: " + "; ".join(occ["unknown"]))
    for line in busy:
        why.append(f"{line}. Loading a model would take the card mid-way; wait until they are at rest.")
    for line in busy_unknown:
        why.append(line)
    return True, why


def residents_on_local(reg, occ: dict) -> list[str]:
    """'name (handle)' for every resident set to a model that needs this card."""
    return sorted(f"{u} ({h})" for h, users in occ["in_use"].items()
                  if h.startswith(reg.LOCAL_PREFIXES) for u in users)


def active_keys() -> list[str]:
    """Helm keys whose server is running right now (what an unload would take down)."""
    return sorted(k for k, (unit, _) in ENDPOINTS.items() if unit_active(unit))


def check_occupied(env: dict, key: str, what: str = "gate") -> tuple[bool, list[str], list[str]]:
    """LIVE read, nothing changed: (someone lives here, refusals, notes). Any failure to
    look is a refusal — an occupied house is never assumed empty."""
    try:
        reg = _registrar()
        occ = reg.occupancy(reg.Letta(env))
        busy, busy_unknown = reg.busy_now(occ["manifests"]) if reg.is_occupied(occ) else ([], [])
        occupied, why = occupied_gate(reg, occ, key, busy, busy_unknown)
        notes = []
        if occupied and not why:
            notes.append(f"someone lives here ({', '.join(occ['residents'])}): this {what} works on "
                         f"{reg.handle_for(key)} only, which nobody is set to, and makes only hearth-probe-* test agents")
            local = residents_on_local(reg, occ)
            if local:
                notes.append("on a local model: " + ", ".join(local) + " — they cannot take a turn while "
                             "this runs (one model on the card at a time). Keep their day paused and do not "
                             "speak with them until it ends, then start their model again")
        return occupied, why, notes
    except Exception as exc:
        return True, [f"could not read who lives here ({type(exc).__name__}); nothing was touched"], []

def _roster_keys() -> set:
    return set(_roster())

def expected_alias(key: str) -> str | None:
    return _roster().get(key, (None, None))[0]

def main() -> int:
    ap = argparse.ArgumentParser(description="llama.cpp roster gate (LIVE)")
    ap.add_argument("--key", required=True, choices=sorted(ENDPOINTS))
    ap.add_argument("--legs", default="all", help="comma list of fit,h1,l64,l128 or all")
    ap.add_argument("--out", default=None)
    ap.add_argument("--run-id", default=None, help="admission wrapper's unique run identity")
    ap.add_argument("--skip-server-start", action="store_true")
    ap.add_argument("--keep-server", action="store_true")
    ap.add_argument("--health-timeout", type=int, default=900)
    ap.add_argument("--l64-tokens", type=int, default=48000)
    ap.add_argument("--l128-tokens", type=int, default=96000)
    ap.add_argument("--budget-turn", type=int, default=300)
    ap.add_argument("--budget-long", type=int, default=2700)
    ap.add_argument("--provider-port", type=int, default=None,
                    help="port Letta's provider points at (default: the server port); "
                         "set to a capture proxy for prompt-diff diagnostics")
    args = ap.parse_args()
    legs = set(["fit", "h1", "l64", "l128"] if args.legs == "all" else args.legs.split(","))
    key = args.key
    unit, port = ENDPOINTS[key]
    workdir = Path("/tmp/claude-1000") if Path("/tmp/claude-1000").is_dir() else Path("/tmp")
    R: dict = {"key": key, "unit": unit, "port": port, "run_id": args.run_id,
               "started_utc": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    global JOURNAL_UNIT
    JOURNAL_UNIT = unit
    env = load_env()
    client = Letta(base_url=env["LETTA_BASE_URL"], api_key=env["LETTA_SERVER_PASSWORD"])
    pname = f"llamacpp-{key}"
    fit_name = f"hearth-probe-lg-{key}-fit".replace("_", "-")
    donor = f"hearth-probe-lg-{key}-don".replace("_", "-")
    subjects = {"l64": f"hearth-probe-lg-{key}-l64", "l128": f"hearth-probe-lg-{key}-l128"}
    pid = None
    fails: list[str] = []

    def dump():
        if args.out:
            Path(args.out).write_text(json.dumps(R, indent=1))

    # ---- O: who lives here (read-only; before anything is started, stopped, created or deleted) ----
    occupied, refused, notes = check_occupied(env, key)
    if refused:
        for line in refused:
            log(f"[REFUSED] {line}")
        log("[REFUSED] nothing was started, stopped, created or deleted")
        R.update({"occupied": True, "refused": refused, "verdict": "REFUSED"})
        dump()
        return EXIT_REFUSED
    R["occupied"] = occupied
    for line in notes:
        log(f"[occupied] {line}")
    if occupied and "h1" in legs:
        legs.discard("h1")
        R["H1"] = {"skipped": "occupied house: H1 makes a prepared home, not a hearth-probe-* agent"}
        log("[occupied] H1 (one turn through the Hearth on a disposable prepared home) is left out: "
            "with residents present this gate makes hearth-probe-* test agents only")
    was_active: list[str] = []

    try:
        # ---- S: server ----
        log(f"[S] {key}: unit {unit} port {port}")
        vram0 = vram_used_mib()
        if not args.skip_server_start:
            if unit_active(unit):
                log("  already active")
            else:
                if occupied:
                    was_active = [k for k in active_keys() if k != key]
                    if was_active:
                        log(f"[occupied] unloading what is on the card now: {', '.join(was_active)}")
                subprocess.run([HELM, "unload"], capture_output=True, text=True)
                if helm("start", key) != 0:
                    fails.append("S helm3 start refused")
                    R["S"] = {"error": "start refused"}
                    dump()
                    return 1
        t_health = wait_health(port, args.health_timeout)
        if t_health is None:
            fails.append("S no /health ok before timeout")
            R["S"] = {"error": "health timeout"}
            dump()
            return 1
        facts = server_facts(port)
        R["S"] = {"health_s": t_health, "vram_before_mib": vram0, "vram_after_mib": vram_used_mib(), **facts}
        log(f"  {json.dumps(R['S'])}")
        alias = facts["alias"]
        n_ctx = facts["n_ctx"] or 0
        canonical = expected_alias(key)
        if not canonical or alias != canonical:
            fails.append("S missing or mismatched alias from /v1/models")
            dump()
            return 1
        handle = f"openai-proxy/{alias}"
        R["handle"] = handle

        # ---- P: provider ----
        old = provider_find(env, pname)
        if old:
            log(f"  [P] stale provider found; deleting -> HTTP{provider_delete(env, old)}")
        st, pid, err = provider_create(env, pname, args.provider_port or port)
        reg = registry_lookup(client, handle) if st == 200 else {}
        R["P"] = {"create_status": st, "error": err, **reg}
        log(f"[P] {json.dumps(R['P'])}")
        if st != 200 or not reg.get("present"):
            fails.append("P provider/registry")
            dump()
            return 1
        # Letta stamps a provider's window when the provider is CREATED, from the spec table its
        # container read when the CONTAINER was created. A new body gated before that recreate is
        # stamped with a default, and a being moved onto it later would get that small window.
        try:
            want_window = _registrar().overlay_windows()[0].get(alias)
        except Exception:
            want_window = None
        R["P"]["overlay_window"] = want_window
        if want_window and reg.get("max_context_window") != want_window:
            log(f"[P] WINDOW MISMATCH: Letta stored {reg.get('max_context_window')}, ops/model_specs/overlay.json "
                f"says {want_window}. Letta's container has not read the rebuilt spec table (it needs one "
                "recreate), or this provider's row is older than the overlay entry (--refresh "
                f"{key} with this server up).")
            if occupied:
                fails.append("P window: Letta's stored window does not match the overlay — nothing further "
                             "was run; no being should be moved onto this handle until it does")
                dump()
                return 1

        # ---- fitness: T0-T3 ----
        if "fit" in legs:
            R["T0"] = shape_test(port, alias)
            log(f"[T0] {json.dumps(R['T0'])}")
            if not (R["T0"]["has_tool_calls"] and not R["T0"]["error"]):
                fails.append("T0 no structured tool call direct from the server")
            res = provisioner.provision_probe(client, {
                "name": fit_name, "category": "smoke", "max_turns": 40,
                "purpose": "llama.cpp gate fitness probe",
                "tools": ["journal", "chamber", "stop_session"], "model": handle})
            if res.status != "ok":
                R["fit_provision"] = {"status": res.status, "error_type": type(res.error).__name__ if res.error else None}
                fails.append("fit provision failed")
                dump()
                return 1
            aid = next(iter(client.agents.list(name=fit_name))).id
            b, a, hp = set_window(client, aid, 32768)
            R["fit_provision"] = {"status": "ok", "tools": sorted(res.tools_attached), "warnings": res.warnings,
                                  "window": [b, a], "handle_preserved": hp,
                                  "temperature": getattr(client.agents.retrieve(agent_id=aid).llm_config, "temperature", None)}
            log(f"[fit] {json.dumps(R['fit_provision'])}")
            R["T1"] = turn(client, env, aid, "Reply with the single word: ready.", args.budget_turn)
            log(f"[T1] {json.dumps(R['T1'])}")
            R["T1b"] = turn(client, env, aid,
                            "Without calling any tool, write a plain-prose description of an ordinary "
                            "greenhouse in about 150 words: what grows there, the light, the smell, the "
                            "work of a morning. No headings, no lists.", args.budget_turn)
            log(f"[T1b] {json.dumps(R['T1b'])}")
            R["T2"] = turn(client, env, aid,
                           "Use the chamber_write tool to write a file named probe.txt whose exact content is "
                           f"{FIXED} — make exactly that one tool call, then reply with the single word: done.",
                           args.budget_turn)
            f = provisioner.BEINGS_ROOT / fit_name / "Chamber" / "probe.txt"
            R["T2"]["disk_exact"] = f.is_file() and f.read_text(encoding="utf-8", errors="replace").strip() == FIXED
            log(f"[T2] {json.dumps(R['T2'])}")
            R["T3"] = turn(client, env, aid,
                           "Use the chamber_read tool to read the file probe.txt — make exactly that one tool call, "
                           "then reply with the single word: done.", args.budget_turn)
            log(f"[T3] {json.dumps(R['T3'])}")
            t1, t2, t3 = R["T1"], R["T2"], R["T3"]
            # Name a stalled turn for what it was before the capability checks below
            # read it as a miss. Each of them already FAILS on an error, so this
            # changes a label, never a verdict.
            for _k, _t in (("T1", t1), ("T2", t2), ("T3", t3)):
                if _t["error"]:
                    fails.append(f"{_k} UNFINISHED ({_t['error']}) after {_t['latency_s']}s "
                                 "— timeout/stall, NOT a capability miss")
            if t1["error"] or t1["assistant_chars"] == 0:
                fails.append("T1 no clean reply")
            if not (any(tc["name"] == "chamber_write" for tc in t2["tool_calls"]) and not t2["error"]):
                fails.append("T2 tool call not emitted")
            if not t2.get("disk_exact"):
                fails.append("T2 file wrong/missing")
            ev3 = t3["events"]
            follow_clean = (not t3["error"] and "tool_return_message" in ev3 and "assistant_message" in ev3
                            and (len(ev3) - 1 - ev3[::-1].index("assistant_message"))
                            > (len(ev3) - 1 - ev3[::-1].index("tool_return_message")))
            if not any(tc["name"] == "chamber_read" for tc in t3["tool_calls"]):
                fails.append("T3 chamber_read not called")
            if not any(r["contains_fixed"] for r in t3["tool_returns"]):
                fails.append("T3 no round-trip")
            if not follow_clean:
                fails.append("T3 post-tool follow-up not clean")
            if any(R[k].get("think_leak") for k in ("T1", "T2", "T3")):
                fails.append("<think> leaked")

        # ---- H1: through the Hearth ----
        if "h1" in legs:
            R["H1"] = hearth_h1(handle, key)
            log(f"[H1] {json.dumps(R['H1'])}")
            tr = R["H1"].get("turn_result") or {}
            if R["H1"].get("error") or tr.get("status") != "completed" or tr.get("persisted") is not True:
                fails.append("H1 Hearth converse turn not completed/persisted")

        # ---- long legs ----
        want_long = [k for k in ("l64", "l128") if k in legs]
        if want_long:
            res = provisioner.provision_probe(client, {
                "name": donor, "category": "api-behavior", "max_turns": 40,
                "purpose": "llama.cpp gate long-context donor",
                "tools": ["journal", "chamber", "stop_session"], "model": handle})
            if res.status != "ok":
                R["donor"] = {"status": res.status}
                fails.append("donor provision failed")
            else:
                did = next(iter(client.agents.list(name=donor))).id
                for leg in want_long:
                    target = args.l64_tokens if leg == "l64" else args.l128_tokens
                    # both legs run at the window the Hearth itself would give a
                    # being on this handle (model_swap.llamacpp_target_window:
                    # the served -c minus reply headroom), so they measure depth
                    # as a resident would live it, not Letta's compaction edge (a
                    # 53K prompt in a 64K window summarizes after the first turn
                    # and cold-prefills the next — seen on qwen235).
                    import model_swap
                    window = model_swap.llamacpp_target_window(min(n_ctx or 131072, 131072)) or 32000
                    target = min(target, window - 10000)
                    if leg == "l128" and n_ctx and n_ctx < 131072:
                        R[leg] = {"skipped": f"served n_ctx {n_ctx} < 131072"}
                        log(f"[{leg}] skipped: served n_ctx {n_ctx}")
                        continue
                    if leg == "l64" and n_ctx and n_ctx < 70000:
                        target = min(target, int(n_ctx * 0.72))
                    b, a, hp = set_window(client, did, window)
                    log(f"[{leg}] donor window {b}->{a} (handle_preserved={hp}); seeding ~{target} tokens")
                    try:
                        R[leg] = long_leg(client, env, key, handle, port, donor, subjects[leg],
                                          target, window, args.budget_long, workdir)
                    except Exception as exc:
                        R[leg] = {"error": f"{type(exc).__name__}", "target_tokens": target, "window": window}
                    log(f"[{leg}] " + json.dumps({k: v for k, v in R[leg].items()}))
                    if R[leg].get("error"):
                        fails.append(f"{leg} {R[leg]['error']}")
                    else:
                        if R[leg]["A_recall"].get("unanswered"):
                            # Still a FAIL — but named for what it was, so no one
                            # can later read it as "the model lost the codes".
                            fails.append(
                                f"{leg} recall UNANSWERED after "
                                f"{R[leg]['A_recall'].get('latency_s')}s — timeout/stall, NOT a recall miss")
                        elif R[leg]["A_recall"].get("hits", 0) < 3:
                            fails.append(f"{leg} recall {R[leg]['A_recall'].get('hits')}/3")
                        if not R[leg]["B_tool_at_depth"].get("disk_exact"):
                            _be = R[leg]["B_tool_at_depth"].get("error")
                            fails.append((f"{leg} tool at depth UNFINISHED ({_be}) — timeout/stall, "
                                          "NOT a tool failure") if _be else f"{leg} tool at depth failed")
                    dump()
    finally:
        # ---- X: teardown ----
        X = {}
        for nm in list(subjects.values()) + [donor, fit_name]:
            try:
                if list(client.agents.list(name=nm)) or (provisioner.BEINGS_ROOT / nm).exists() \
                        or Path("/mnt/vault/probes").joinpath(f"{nm}.yaml").exists():
                    X[nm] = probe_delete(nm)
            except Exception as exc:
                X[nm] = type(exc).__name__
        if key in _roster_keys():
            X["provider_kept"] = True   # a permanent roster provider: leave it registered (Letta soft-deletes)
        elif pid:
            X["provider_delete_http"] = provider_delete(env, pid)
        else:
            stale = provider_find(env, pname)
            if stale:
                X["provider_delete_http"] = provider_delete(env, stale)
        if not args.keep_server and not args.skip_server_start:
            helm("stop", key)
            time.sleep(4)
            X["unit_active_after"] = unit_active(unit)
            X["vram_after_stop_mib"] = vram_used_mib()
        if was_active:
            X["was_running_before"] = was_active
            log("[occupied] running before this gate and stopped by it: " + ", ".join(was_active)
                + " — to put it back: " + " ; ".join(f"helm3 start {k}" for k in was_active))
        X["leftover_agents"] = len([a for a in client.agents.list() if "lg-" in (getattr(a, "name", "") or "")])
        R["X"] = X
        log(f"[X] {json.dumps(X)}")
        R["fails"] = fails
        R["verdict"] = "PASS" if not fails else "FAIL"
        R["ended_utc"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        dump()
        log(f"[VERDICT] {key} ({R.get('handle')}): {R['verdict']} {fails}")
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
