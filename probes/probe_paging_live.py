#!/usr/bin/env python3
"""Opt-in paging check: ONE synthetic import, no turn, verified cleanup.

Not an offline-suite member. Credentials come only from the process environment;
no .env, real export, scaffold, station, home, or vault file is read or written.
Readers are read-only; importing/deleting this disposable probe are the only
Letta writes. No tool, conversation, run, or model is created by a turn.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]


def synthetic_document(name: str, n: int) -> dict:
    """Author the AgentFileSchema envelope without using any donor/export.

    Envelope checked against the local 0.16.8 source snapshot's
    schemas/agent_file.py (AgentFileSchema/AgentSchema/MessageSchema).
    Actual server import remains a live check, never an offline claim.
    """
    start = datetime(2020, 1, 1, tzinfo=timezone.utc)
    messages = []
    for i in range(n):
        role = "system" if i == 0 else ("user" if i % 2 else "assistant")
        messages.append({
            "id": f"message-{i}", "role": role,
            "content": [{"type": "text", "text": "Synthetic paging record."}],
            "created_at": (start + timedelta(seconds=i)).isoformat(),
        })
    blocks = [{"id": f"block-{i}", "label": f"{name}-{i}",
               "value": "Synthetic paging block.", "limit": 2000}
              for i in range(4)]
    agent = {
        "id": "agent-0", "name": name, "agent_type": "letta_v1_agent",
        "system": "Synthetic paging fixture. No response is requested.",
        "messages": messages,
        "in_context_message_ids": [messages[0]["id"]] + [m["id"] for m in messages[-10:]],
        "block_ids": [b["id"] for b in blocks], "tool_ids": [], "tools": [],
        "include_base_tools": False, "include_multi_agent_tools": False,
        "include_base_tool_rules": False, "include_default_source": False,
        "enable_sleeptime": False, "tool_rules": [], "memory_blocks": [],
        # An OpenAI-shaped config on purpose: Letta 0.16.8's import builds the
        # agent's model settings from this, and an `ollama` endpoint type has no
        # settings class there (the import answers 400). No turn is ever taken,
        # so nothing is sent to this endpoint.
        "llm_config": {"model": "gpt-4o-mini", "model_endpoint_type": "openai",
                       "model_endpoint": "https://api.openai.com/v1",
                       "context_window": 32768},
        "embedding_config": {"embedding_model": "mxbai-embed-large",
                             "embedding_endpoint_type": "ollama",
                             "embedding_endpoint": "http://host.docker.internal:11434",
                             "embedding_dim": 1024, "embedding_chunk_size": 300},
    }
    return {"agents": [agent], "blocks": blocks, "groups": [], "tools": [],
            "sources": [], "files": [], "mcp_servers": [], "skills": [],
            "metadata": {"purpose": "synthetic paging check"}}


def page_items(page):
    return list(page if isinstance(page, (list, tuple)) else page.items)


def bounded_inventory(fetch, **kwargs):
    """Explicit one-item pages, at most 32 reads; return unique IDs internally.

    Small resource counts do NOT prove multi-page correctness. A repeated page
    fails instead of hanging inside an SDK iterator.
    """
    seen = set()
    for _ in range(32):
        rows = page_items(fetch(limit=1, **kwargs))
        if not rows:
            return seen
        fresh = {r.id for r in rows} - seen
        if not fresh:
            raise RuntimeError("inventory did not advance")
        seen.update(fresh)
        kwargs["after"] = rows[-1].id
    raise RuntimeError("inventory bound reached")


def cleanup(client, name, labels, known_ids, import_answered=True):
    """Recover ambiguous import by exact random name/labels, then verify 404s.

    Like check_af_import and probe_llamacpp_gate: cleanup belongs in finally,
    even when a check fails. No lifecycle registration means no scaffold,
    manifest, artifact directory, per-probe tool or log exists to remove.
    """
    ok = True
    bids = set()
    aids = set(known_ids)
    try:
        aids.update(a.id for a in client.agents.list(name=name, order="asc") if a.name == name)
    except Exception:
        ok = False
    # Labels are random, probe-owned, and absent before import. This also finds
    # blocks written before an import failed without returning an agent ID.
    # A block is deleted only when its label is EXACTLY one of this probe's own
    # random labels: blocks.delete is a global delete, a `label=` filter is not
    # proven exact on this server, and nothing here may touch a block it did
    # not write (review, 2026-10-12).
    own = set(labels)
    for label in labels:
        try:
            bids.update(b.id for b in client.blocks.list(label=label, order="asc")
                        if getattr(b, "label", None) in own)
        except Exception:
            ok = False
    for aid in aids:
        try:
            bids.update(b.id for b in client.agents.blocks.list(agent_id=aid, order="asc")
                        if getattr(b, "label", None) in own)
        except Exception as exc:
            if getattr(exc, "status_code", None) != 404:
                ok = False
        try:
            client.agents.delete(agent_id=aid)
        except Exception as exc:
            if getattr(exc, "status_code", None) != 404:
                ok = False
    for bid in bids:
        try:
            client.blocks.delete(bid)
        except Exception as exc:
            if getattr(exc, "status_code", None) != 404:
                ok = False
    for retrieve, ids in ((client.agents.retrieve, aids), (client.blocks.retrieve, bids)):
        for item_id in ids:
            try:
                retrieve(item_id)
                ok = False
            except Exception as exc:
                if getattr(exc, "status_code", None) != 404:
                    ok = False
    try:
        if any(a.name == name for a in client.agents.list(name=name, order="asc")):
            ok = False
        for label in labels:
            if any(getattr(b, "label", None) in own for b in client.blocks.list(label=label, order="asc")):
                ok = False
    except Exception:
        ok = False
    # An import that never answered and left no agent of that name to find is
    # not "gone": nothing was deleted or read back as absent. Say so, and fail.
    if ok and not aids and not import_answered:
        print(f"cleanup: agents_checked=0 blocks_checked={len(bids)} gone=unverified")
        return False
    print(f"cleanup: agents_checked={len(aids)} blocks_checked={len(bids)} gone={'yes' if ok else 'no'}")
    return ok


def run(client, n):
    sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "transporter"), str(ROOT)]
    import check_af_import
    import export_probe_transcript
    import probe_lifecycle
    import transporter_router
    import restore_proof_capture
    import conversation_history
    from letta_writes import one_shot_client

    name = "hearth-probe-pg-" + uuid.uuid4().hex[:12]
    doc = synthetic_document(name, n)
    labels = [b["label"] for b in doc["blocks"]]
    # Refuse before taking ownership if the random name/labels already exist.
    # Exact matches only: a name or label filter that is looser than exact must
    # neither stop the probe nor make it treat someone else's row as its own.
    if any(a.name == name for a in client.agents.list(name=name, order="asc")) or any(
            getattr(b, "label", None) == label
            for label in labels for b in client.blocks.list(label=label, order="asc")):
        print("preflight: unique=no")
        return 1
    known_ids = set()
    passed = True
    clean = False
    answered = False
    with tempfile.TemporaryDirectory(prefix="hearth-paging-", dir="/tmp") as tmp:
        af = Path(tmp) / "synthetic.af"
        af.write_text(json.dumps(doc), encoding="utf-8")
        try:
            with af.open("rb") as stream:
                result = one_shot_client(client).agents.import_file(
                    file=stream, name=name, append_copy_suffix=False)
            answered = True
            known_ids.update(getattr(result, "agent_ids", None) or [])
            if len(known_ids) != 1:
                raise RuntimeError("import did not return exactly one agent")
            aid = next(iter(known_ids))

            def check(label, fetch, expected=n):
                nonlocal passed
                try:
                    count, valid = fetch()
                    good = count == expected and valid
                    print(f"{label}: seen={count} expected={expected} N={n} pass={'yes' if good else 'no'}")
                    passed = passed and good
                except Exception as exc:
                    passed = False
                    print(f"{label}: N={n} pass=no error={type(exc).__name__}")

            def verify():
                table = transporter_router._verify_import(client, aid, af)
                return table["counts"]["total"], table["all_pass"]

            check("arrival verify", verify)
            check("trust-check", lambda: (check_af_import.message_type_breakdown(client, aid)[0], True))
            check("transcript export reader", lambda: (len(export_probe_transcript.read_messages(client, aid)), True))
            check("probe lifecycle user turns", lambda: (probe_lifecycle.count_live_turns(client, aid), True), n // 2)
            check("restore proof history", lambda: tuple_count(restore_proof_capture._enumerate_history(client, aid)))
            check("conversation visible history", lambda: (len(conversation_history.list_visible_messages(
                client, aid, mode="implicit")), True), n - 1)

            # The audit's uncertain inventory families are sampled on THIS
            # probe only. No lifecycle/mutation function is invoked just to
            # reach its list call. Empty/one-row sets are explicitly inconclusive.
            inventories = {
                "agents (name-scoped)": (client.agents.list, {"name": name}),
                "agent blocks": (client.agents.blocks.list, {"agent_id": aid}),
                "agent tools": (client.agents.tools.list, {"agent_id": aid}),
                "conversations": (client.conversations.list, {"agent_id": aid}),
                "runs": (client.runs.list, {"agent_id": aid}),
            }
            # Registry queries stay probe-scoped; never read other homes' blocks
            # or the source of their tools. There are deliberately no probe tools.
            inventories["blocks (label-scoped)"] = (client.blocks.list, {"label": labels[0]})
            inventories["tools (name-scoped)"] = (client.tools.list, {"name": name})
            for label, (fetch, scope) in inventories.items():
                try:
                    default = bounded_inventory(fetch, **scope)
                    ascending = bounded_inventory(fetch, order="asc", **scope)
                    enough = len(ascending) > 1
                    same = default == ascending
                    print(f"inventory {label}: default={len(default)} asc={len(ascending)} messages=not-applicable N={n} agrees={'yes' if same else 'no'} multipage_proven={'yes' if enough and same else 'no'}")
                    passed = passed and same
                except Exception as exc:
                    passed = False
                    print(f"inventory {label}: messages=not-applicable N={n} pass=no error={type(exc).__name__}")
            check("archival passages (empty fixture)", lambda: (len(restore_proof_capture._all_passages(client, aid)), True), 0)
        except Exception as exc:
            passed = False
            print(f"paging: pass=no error={type(exc).__name__}")
        finally:
            clean = cleanup(client, name, labels, known_ids, import_answered=answered)
    print(f"message checks and cleanup: pass={'yes' if passed and clean else 'no'}")
    return 0 if passed and clean else 1


def tuple_count(result):
    rows, complete = result
    return len(rows), complete


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--messages", type=int, default=1201)
    parser.add_argument("--base-url", default="http://127.0.0.1:8283")
    args = parser.parse_args(argv)
    if not args.live:
        print("No live calls made. Add --live to import and remove one synthetic probe.")
        return 0
    if not 501 <= args.messages <= 5001:
        parser.error("--messages must be between 501 and 5001")
    url = urlsplit(args.base_url)
    if url.hostname not in ("127.0.0.1", "localhost", "::1") or url.scheme != "http" or url.username or url.password:
        parser.error("--base-url must be a local HTTP endpoint without credentials")
    key = os.environ.get("LETTA_SERVER_PASSWORD")
    if not key:
        parser.error("LETTA_SERVER_PASSWORD must already be in the process environment")
    from letta_client import Letta
    try:
        with Letta(base_url=args.base_url, api_key=key, max_retries=0, timeout=30) as client:
            return run(client, args.messages)
    except Exception as exc:
        print(f"paging: pass=no error={type(exc).__name__}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
