#!/usr/bin/env python3
"""Restore-proof state capture/compare (READ-ONLY).

capture  : read live Letta state + room files for one being/probe, write a
           REDACTED JSON snapshot (hashes/lengths/counts/booleans/handles only).
compare  : diff a pre vs post capture -> pass/fail table.

Redaction floor (asserted): never emits .af contents, agent/block IDs, .env
secrets, memory-block VALUES, system/summary-prompt TEXT, or tool source.
Block values, descriptions, system text, and message contents appear ONLY as
sha256 + length. Model/embedding handles are non-secret identifiers (already
surfaced by /api/manage .../config) and are emitted verbatim.

History-count integrity: the agent-wide preservation listing is traversed
oldest-first, so SDK `after` pagination reaches older history as well as recent
rows. A separate oldest-first MAIN-thread listing is counted by distinct stored
message identity and compared with Hearth /config's count of that same thread.
An uncapped config count must match exactly; a capped count is a lower bound.
Reasoning fragments do not inflate either stored-message count. The aggregate
fingerprint still covers side threads absent from the manifest, including in
--db-only mode where no Hearth cross-check is available. Iterator exhaustion is
not completeness evidence: invisible raw rows can terminate SDK pagination.
Each enumeration must independently reach a visible newest raw-row boundary;
otherwise its integrity is unverified and comparison cannot PASS.

Usage:
    .venv/bin/python scripts/restore_proof_capture.py capture \\
        --name hearth-probe-restore-xxxx \\
        --out /mnt/vault/restore-proof/<name>/captures/pre.json \\
        [--sentinels-file /path/outside/repo/sentinels.txt] \\
        [--hearth-base-url http://127.0.0.1:8094]
    .venv/bin/python scripts/restore_proof_capture.py compare \\
        --pre  .../pre.json --post .../post.json
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import yaml
from letta_client import Letta

import context_weather
import conversation_history

REPO_ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = REPO_ROOT / ".env.letta"
BEINGS_ROOT = Path("/mnt/vault/beings")
ROOM_SUBDIRS = ("Memory", "Chamber", "Lattice", "Images")
DEFAULT_HEARTH = "http://127.0.0.1:8094"
_CHUNK = 65536
# GPT-NEW-016: the full set of supported large-input policy modes — mirrors the
# authoritative validator `manage_router._INPUT_POLICY_MODES`. A restore proof
# must round-trip EVERY mode (route_to_file is the default — config.py); dropping
# it would let the proof PASS while an explicit policy silently collapsed to None.
INPUT_POLICY_MODES = ("allow", "block", "route_to_file")


def die(msg: str) -> None:
    print(f"ERROR: {msg}", file=sys.stderr)
    sys.exit(2)


def _sha(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def _sha_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for chunk in iter(lambda: fh.read(_CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


def _as_text(v) -> str:
    if v is None:
        return ""
    return v if isinstance(v, str) else str(v)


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


def _agent_id_from_scaffold(name: str) -> str:
    """Internal only — never stored in output, never printed."""
    yp = BEINGS_ROOT / f"{name}.yaml"
    if not yp.is_file():
        die(f"being scaffold not found: {yp}")
    data = yaml.safe_load(yp.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not data.get("agent_id"):
        die("scaffold has no agent_id")
    return str(data["agent_id"])


def _input_policy(name: str) -> dict:
    yp = BEINGS_ROOT / f"{name}.yaml"
    data = yaml.safe_load(yp.read_text(encoding="utf-8")) if yp.is_file() else {}
    blk = (data or {}).get("large_input_policy") or {}
    # GPT-NEW-016: accept EVERY supported mode (was allow|block only — an explicit
    # route_to_file, the shipping default, collapsed to None and the proof lost it).
    mode = blk.get("mode") if blk.get("mode") in INPUT_POLICY_MODES else None
    thr = blk.get("threshold")
    thr = thr if isinstance(thr, int) and not isinstance(thr, bool) else None
    return {"mode": mode, "threshold": thr}


def _room_files(name: str) -> list[dict]:
    base = BEINGS_ROOT / name
    out: list[dict] = []
    for sub in ROOM_SUBDIRS:
        d = base / sub
        if not d.is_dir():
            continue
        for root, _dirs, files in os.walk(d):
            for fn in files:
                p = Path(root) / fn
                if not p.is_file() or p.is_symlink():
                    continue
                try:
                    st = p.stat()
                except OSError:
                    continue
                out.append({
                    "rel": str(p.relative_to(base)),
                    "size": st.st_size,
                    "sha256": _sha_file(p),
                })
    out.sort(key=lambda r: r["rel"])
    return out


def _dedupe_tool_names(client, agent_id: str) -> list[str]:
    raw = client.agents.tools.list(agent_id=agent_id, limit=1000)
    seen: set[str] = set()
    names: list[str] = []
    for t in raw:
        tid = getattr(t, "id", None)
        if tid and tid in seen:
            continue
        if tid:
            seen.add(tid)
        n = getattr(t, "name", None)
        if n:
            names.append(n)
    return sorted(names)


def _compaction(state) -> dict | None:
    comp = getattr(state, "compaction_settings", None)
    if comp is None:
        return None
    d = comp.model_dump(mode="json") if hasattr(comp, "model_dump") else (
        comp if isinstance(comp, dict) else None)
    if d is None:
        return None
    out = {k: d.get(k) for k in
           ("mode", "sliding_window_percentage", "clip_chars", "model")}
    prompt = d.get("prompt")
    out["prompt_present"] = isinstance(prompt, str) and len(prompt) > 0
    out["prompt_length"] = len(prompt) if isinstance(prompt, str) else None
    ms = d.get("model_settings") or d.get("api_model_settings")
    out["model_settings_present"] = bool(ms)
    return out


def _config_persisted(name: str, base_url: str) -> tuple:
    """Read persisted_message_count + capped flag from Hearth /config. Returns
    (count|None, capped|None); never raises (a degraded read yields (None, None))."""
    url = f"{base_url.rstrip('/')}/api/manage/agents/{name}/config"
    try:
        with urllib.request.urlopen(url, timeout=30) as r:
            if getattr(r, "status", 200) != 200:
                return None, None
            cfg = json.loads(r.read().decode("utf-8"))
        return cfg.get("persisted_message_count"), cfg.get("persisted_count_capped")
    except Exception:
        return None, None


_PASSAGE_PAGE = 100  # agents.passages.list is a plain List[Passage] (NOT a
                     # SyncArrayPage), so one call is a single server page; page
                     # it explicitly by cursor (messages.list auto-paginates,
                     # passages.list does not).


def _all_passages(client, agent_id: str) -> list:
    """Return ALL archival passages, cursor-paged to completion.

    Mirrors the messages.list-to-completion intent with an explicit `after`
    cursor (passage `.id`). Terminates on: an empty page, a short page
    (< _PASSAGE_PAGE -> the last page), a last item with no usable `.id` (can't
    advance -> avoids an infinite loop), or a boundary id that did not advance.
    A per-id seen-set makes a boundary item shared across pages (inclusive-vs-
    exclusive `after`) count exactly once. Identical to the old single call for
    a <=1-page agent, so the existing PRE capture stays valid."""
    out: list = []
    seen: set[str] = set()
    cursor: str | None = None
    while True:
        kwargs = {"agent_id": agent_id, "limit": _PASSAGE_PAGE}
        if cursor is not None:
            kwargs["after"] = cursor
        page = list(client.agents.passages.list(**kwargs))
        if not page:
            break
        for p in page:
            pid = getattr(p, "id", None)
            if pid is not None:
                if pid in seen:
                    continue
                seen.add(pid)
            out.append(p)
        last_id = getattr(page[-1], "id", None)
        if last_id is None or last_id == cursor or len(page) < _PASSAGE_PAGE:
            break
        cursor = last_id
    return out


def _resolve_thread_cids(name: str, explicit: dict | None) -> dict:
    """label -> cid map for the threads section (cid is INTERNAL, never output).

    INTEGRATION FORK. A probe driven through the raw conversation API holds a cid
    that is NOT registered in being_config, so its caller passes the map
    explicitly; a real being's threads resolve from its manifest. Explicit map
    wins (the probe path); otherwise resolve via being_config (the being path).
    Fail-soft: any resolution error, or a being with no profiles / no created
    threads, yields {} so the threads section is simply empty — capture never
    raises over an absent thread surface, and a seeded-but-not-created profile
    (conversation_id still null) is skipped rather than emitted.
    """
    if explicit:
        return {str(k): str(v) for k, v in explicit.items() if v}
    out: dict = {}
    try:
        import being_config  # scripts/ on sys.path (same pattern as restore)
        profiles = being_config.conversation_profiles(name)
    except Exception:
        return out
    for prof in profiles:
        label = prof.get("label")
        if not isinstance(label, str):
            continue
        try:
            cid = being_config.conversation_id_for(name, label)
        except KeyError:
            cid = None
        if cid:
            out[label] = cid
    return out


def _enumerate_history(client, agent_id: str, **scope) -> tuple[list, bool]:
    """Walk visible history and independently verify its newest raw-row edge.

    Letta applies limits before converting rows to typed items. A whole page of
    invisible rows ends SDK iteration even when later visible rows exist. A
    newest raw row that is invisible or unavailable cannot certify coverage.
    """
    listed = list(client.agents.messages.list(
        agent_id=agent_id, order="asc", **scope))
    identities = {getattr(m, "id", None) for m in listed}
    identities.discard(None)
    identities.discard("")
    try:
        page = client.agents.messages.list(
            agent_id=agent_id, order="desc", limit=1, **scope)
        # Read just this raw-row boundary, without SDK auto-pagination.
        boundary = getattr(page, "items", page)
        boundary_ids = {getattr(m, "id", None) for m in boundary}
        complete = bool(boundary_ids) and all(
            mid and mid in identities for mid in boundary_ids)
    except Exception:
        complete = False
    return listed, complete


def capture(name: str, out_path: Path, sentinels_file: Path | None,
            base_url: str, thread_cids: dict | None = None,
            *, agent_id: str | None = None,
            letta_base_url: str | None = None,
            letta_api_key: str | None = None) -> int:
    # Scratch-Letta overrides (Layer-B live-boot): when capturing POST from a
    # disposable Letta booted on a restored DB, the live scaffold is gone and
    # there is no Hearth front door — so the caller passes agent_id explicitly
    # and points the client at the scratch server. All three default to None →
    # the live path (and the 0+A flow) is byte-identical.
    env = load_env()
    client = Letta(
        base_url=letta_base_url or env.get("LETTA_BASE_URL", "http://127.0.0.1:8283"),
        api_key=letta_api_key or env["LETTA_SERVER_PASSWORD"])
    if agent_id is None:                               # live: derive from scaffold
        agent_id = _agent_id_from_scaffold(name)       # scratch: caller supplies it

    state = client.agents.retrieve(agent_id=agent_id)

    # blocks -> labels + value/desc hashes + scalar metadata (NO values)
    blocks = []
    for b in client.agents.blocks.list(agent_id=agent_id):
        val = _as_text(getattr(b, "value", None))
        desc = _as_text(getattr(b, "description", None))
        blocks.append({
            "label": getattr(b, "label", None) or "(unlabeled)",
            "value_sha256": _sha(val), "value_len": len(val),
            "desc_sha256": _sha(desc), "desc_len": len(desc),
            "limit": getattr(b, "limit", None),
            "read_only": bool(getattr(b, "read_only", False)),
        })
    blocks.sort(key=lambda r: r["label"])

    system_text = _as_text(getattr(state, "system", None))
    llm = getattr(state, "llm_config", None)
    emb = getattr(state, "embedding_config", None)

    # Agent-wide preservation -> oldest-first, then SyncPage auto-paginates.
    # Default newest-first iteration stops after its newest 100 raw rows.
    # Profile conversations are fingerprinted separately in `threads` below.
    type_counts: dict[str, int] = {}
    msg_hashes: list[dict] = []
    contents: list[str] = []
    listed, enumeration_complete = _enumerate_history(client, agent_id)
    for m in listed:
        mt = getattr(m, "message_type", None) or type(m).__name__
        type_counts[mt] = type_counts.get(mt, 0) + 1
        c = _as_text(getattr(m, "content", None))
        contents.append(c)
        msg_hashes.append({"type": mt, "content_sha256": _sha(c), "len": len(c)})
    persisted_from_list = len(msg_hashes)
    # Stored MESSAGES among those items (distinct ids): Letta lists one reply
    # with reasoning or a tool call as several items under one id. Same helper
    # /config counts with; no cap applies to this already-fetched list.
    stored_from_list, _ = context_weather.persisted_count(listed, sys.maxsize)

    # Cross-check against Hearth /config (its own count caps at 1000). Only
    # meaningful against the LIVE Hearth front door; a scratch Letta booted on a
    # restored DB has no Hearth, so skip it (the --db-only compare ignores this
    # field anyway; count integrity still requires independent coverage).
    # Compare like scopes. Side-thread rows cannot make up missing main-thread
    # history. The complete aggregate above remains the preservation fingerprint.
    if letta_base_url is None:
        cfg_count, cfg_capped = _config_persisted(name, base_url)
    else:
        cfg_count, cfg_capped = None, False
    main_stored_from_list = None
    main_enumeration_complete = None
    if cfg_count is not None:
        main_listed, main_enumeration_complete = _enumerate_history(
            client, agent_id, conversation_id=context_weather.MAIN_THREAD)
        main_stored_from_list, _ = context_weather.persisted_count(
            main_listed, sys.maxsize)
    persisted_mismatch = bool(cfg_count is not None and (
        not main_enumeration_complete or (
            main_stored_from_list < cfg_count if cfg_capped
            else main_stored_from_list != cfg_count)))

    # sentinel survival -> count of messages containing each sentinel; the
    # sentinel TEXT is never stored, only its sha256 (key) + a membership count.
    sentinel_counts: dict[str, int] = {}
    if sentinels_file:
        for raw in Path(sentinels_file).read_text(encoding="utf-8").splitlines():
            s = raw.strip()
            if not s:
                continue
            sentinel_counts[_sha(s)] = sum(1 for c in contents if s in c)

    # archival passages -> count + ordered [text_sha256, len] (NO text). Sorted
    # deterministically (created_at then sha) so the fingerprint is stable even
    # if the server returns passages unordered. Reuses _sha/_as_text — no new
    # redaction surface; passage TEXT never leaves as anything but a hash.
    passages = []
    for p in _all_passages(client, agent_id):
        ptxt = _as_text(getattr(p, "text", None))
        passages.append({
            "created_at": _as_text(getattr(p, "created_at", None)),
            "text_sha256": _sha(ptxt),
            "len": len(ptxt),
        })
    passages.sort(key=lambda r: (r["created_at"], r["text_sha256"]))
    archival = {
        "count": len(passages),
        "passages": [{"text_sha256": r["text_sha256"], "len": r["len"]}
                     for r in passages],
    }

    # per-thread content fingerprints, LABEL-KEYED only (cid stays internal,
    # NEVER emitted). thread_cids resolves the probe vs being fork (see
    # _resolve_thread_cids). Only user/assistant message CONTENT hashes are
    # stored — same redaction floor as the implicit-stream message_hashes above.
    threads: dict = {}
    for label, cid in _resolve_thread_cids(name, thread_cids).items():
        thread_hashes: list[str] = []
        for m in conversation_history.list_visible_messages(
                client, agent_id, mode="profile", conversation_id=cid):
            thread_hashes.append(_sha(_as_text(getattr(m, "content", None))))
        threads[label] = {"count": len(thread_hashes),
                          "content_sha256": thread_hashes}

    record = {
        "schema": "restore-proof-capture/1",
        "name": name,
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "blocks": blocks,
        "system": {"sha256": _sha(system_text), "length": len(system_text)},
        "model": (getattr(llm, "handle", None) or getattr(llm, "model", None))
                 if llm is not None else None,
        "llm": None if llm is None else {
            "temperature": getattr(llm, "temperature", None),
            "context_window": getattr(llm, "context_window", None),
            "max_tokens": getattr(llm, "max_tokens", None),
            "max_reasoning_tokens": getattr(llm, "max_reasoning_tokens", None),
            "enable_reasoner": getattr(llm, "enable_reasoner", None),
            "reasoning_effort": getattr(llm, "reasoning_effort", None),
            "parallel_tool_calls": getattr(llm, "parallel_tool_calls", None),
        },
        "embedding": None if emb is None else {
            "embedding_model": getattr(emb, "embedding_model", None),
            "embedding_dim": getattr(emb, "embedding_dim", None),
            "embedding_chunk_size": getattr(emb, "embedding_chunk_size", None),
            "handle": getattr(emb, "handle", None),
        },
        "compaction": _compaction(state),
        "history": {
            "persisted_count_from_list": persisted_from_list,
            "stored_count_from_list": stored_from_list,
            "enumeration_complete": enumeration_complete,
            "config_persisted_count": cfg_count,
            "main_stored_count_from_list": main_stored_from_list,
            "main_enumeration_complete": main_enumeration_complete,
            "config_persisted_count_capped": cfg_capped,
            "persisted_count_mismatch": persisted_mismatch,
            "type_counts": type_counts,
            "message_hashes": msg_hashes,
            "sentinel_counts": sentinel_counts,
        },
        "tools": _dedupe_tool_names(client, agent_id),
        "large_input_policy": _input_policy(name),
        "room_files": _room_files(name),
        "archival": archival,
        "threads": threads,
    }

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(record, indent=2, sort_keys=False) + "\n",
                        encoding="utf-8")
    print(f"capture written: {out_path}")
    print(f"  blocks={len(blocks)} tools={len(record['tools'])} "
          f"persisted(list)={persisted_from_list} "
          f"persisted(config)={cfg_count} mismatch={persisted_mismatch} "
          f"room_files={len(record['room_files'])}")
    print(f"  archival_passages={archival['count']} threads={len(threads)}")
    return 0


def _row(check, pre, post):
    return {"check": check, "pass": pre == post}


def compare(pre_path: Path, post_path: Path, *, db_only: bool = False) -> int:
    # db_only (Layer-B live-boot): restrict to the Letta-DB-backed rows — the
    # state a Postgres restore is responsible for. Drops the 3 Hearth/filesystem
    # rows (config persisted count, large_input_policy, room files), which live
    # on disk / in Hearth and are legitimately NOT carried by a DB restore (they
    # are Layer-A surfaces). Default False → the full 0+A table is unchanged.
    pre = json.loads(pre_path.read_text(encoding="utf-8"))
    post = json.loads(post_path.read_text(encoding="utf-8"))
    ph, qh = pre["history"], post["history"]
    rows = []

    rows.append(_row("block labels",
                     sorted(b["label"] for b in pre["blocks"]),
                     sorted(b["label"] for b in post["blocks"])))
    rows.append(_row("block value hashes",
                     {b["label"]: b["value_sha256"] for b in pre["blocks"]},
                     {b["label"]: b["value_sha256"] for b in post["blocks"]}))
    rows.append(_row("block metadata",
                     {b["label"]: (b["desc_sha256"], b["limit"], b["read_only"])
                      for b in pre["blocks"]},
                     {b["label"]: (b["desc_sha256"], b["limit"], b["read_only"])
                      for b in post["blocks"]}))
    rows.append(_row("system hash+len", pre["system"], post["system"]))
    rows.append(_row("model handle", pre["model"], post["model"]))
    rows.append(_row("embedding config", pre["embedding"], post["embedding"]))
    rows.append(_row("llm/runtime scalars", pre["llm"], post["llm"]))
    rows.append(_row("compaction settings", pre["compaction"], post["compaction"]))
    rows.append(_row("persisted count (list)",
                     ph["persisted_count_from_list"],
                     qh["persisted_count_from_list"]))
    if not db_only:
        rows.append(_row("persisted count (config)",
                         ph.get("config_persisted_count"),
                         qh.get("config_persisted_count")))
    # Missing coverage evidence (including older captures) must fail in both
    # modes. Matching counts cannot certify two identically truncated histories.
    rows.append({"check": "history enumeration complete (newest boundary verified)",
                 "pass": all(
                     h.get("enumeration_complete") is True
                     and (h.get("config_persisted_count") is None
                          or h.get("main_enumeration_complete") is True)
                     for h in (ph, qh))})
    rows.append({"check": "count integrity (no list/config drift)",
                 "pass": (not ph.get("persisted_count_mismatch"))
                         and (not qh.get("persisted_count_mismatch"))})
    rows.append(_row("history content hashes (ordered)",
                     [m["content_sha256"] for m in ph["message_hashes"]],
                     [m["content_sha256"] for m in qh["message_hashes"]]))
    rows.append(_row("sentinel survival",
                     ph["sentinel_counts"], qh["sentinel_counts"]))
    rows.append(_row("tool set", pre["tools"], post["tools"]))
    if not db_only:
        # Hearth-side / filesystem rows — a DB restore does NOT carry these
        # (they are Layer-A surfaces: the being manifest's input policy and the
        # on-disk room files). Verified separately in the Layer-B driver via a
        # filesystem compare; skipped here so a clean DB restore isn't false-failed.
        rows.append(_row("large_input_policy",
                         pre["large_input_policy"], post["large_input_policy"]))
        rows.append(_row("room files",
                         {r["rel"]: (r["size"], r["sha256"]) for r in pre["room_files"]},
                         {r["rel"]: (r["size"], r["sha256"]) for r in post["room_files"]}))
    # Additive rows. .get() keeps pre-extension captures (no archival/threads
    # keys) comparable: both sides resolve to empty -> PASS, never KeyError.
    rows.append(_row("archival passages (ordered hashes)",
                     [p["text_sha256"]
                      for p in (pre.get("archival") or {}).get("passages", [])],
                     [p["text_sha256"]
                      for p in (post.get("archival") or {}).get("passages", [])]))
    rows.append(_row("per-thread content hashes",
                     {lbl: t.get("content_sha256")
                      for lbl, t in (pre.get("threads") or {}).items()},
                     {lbl: t.get("content_sha256")
                      for lbl, t in (post.get("threads") or {}).items()}))

    width = max(len(r["check"]) for r in rows)
    all_ok = True
    print(f"{'CHECK'.ljust(width)} | RESULT")
    print("-" * (width + 9))
    for r in rows:
        all_ok = all_ok and r["pass"]
        print(f"{r['check'].ljust(width)} | {'PASS' if r['pass'] else 'FAIL'}")
    print("-" * (width + 9))
    print("OVERALL: " + ("PASS" if all_ok else "FAIL"))
    return 0 if all_ok else 1


def main() -> int:
    ap = argparse.ArgumentParser(
        description="restore-proof capture/compare (read-only)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("capture")
    c.add_argument("--name", required=True)
    c.add_argument("--out", required=True)
    c.add_argument("--sentinels-file", default=None)
    c.add_argument("--hearth-base-url", default=DEFAULT_HEARTH)
    # Scratch-Letta overrides (Layer-B live-boot); all optional, default None.
    c.add_argument("--agent-id", default=None,
                   help="explicit agent_id (when the scaffold is gone, e.g. POST "
                        "capture from a scratch Letta after a real-delete)")
    c.add_argument("--letta-base-url", default=None,
                   help="point the Letta client at a scratch server (skips the "
                        "Hearth /config cross-check)")
    c.add_argument("--letta-api-key", default=None,
                   help="api key for the scratch Letta (default: live password)")
    d = sub.add_parser("compare")
    d.add_argument("--pre", required=True)
    d.add_argument("--post", required=True)
    d.add_argument("--db-only", action="store_true",
                   help="Layer-B: compare only the Letta-DB-backed rows (drop "
                        "config-count, large_input_policy, room files)")
    args = ap.parse_args()
    if args.cmd == "capture":
        return capture(args.name, Path(args.out),
                       Path(args.sentinels_file) if args.sentinels_file else None,
                       args.hearth_base_url,
                       agent_id=args.agent_id,
                       letta_base_url=args.letta_base_url,
                       letta_api_key=args.letta_api_key)
    return compare(Path(args.pre), Path(args.post), db_only=args.db_only)


if __name__ == "__main__":
    raise SystemExit(main())
