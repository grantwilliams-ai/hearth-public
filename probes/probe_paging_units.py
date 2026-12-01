#!/usr/bin/env python3
"""Bounded multi-page regressions; --original loads main's functions in memory.

No checkout rewrites or git metadata writes. No live server or sockets.
"""
from __future__ import annotations

import ast
import contextlib
import io
import json
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures"))
import hermetic_guard  # noqa: E402,F401
from letta_message_paging import MessagePages, message_page

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "transporter"), str(ROOT)]
import check_af_import as cai
import export_probe_transcript as transcript
import probe_lifecycle as lifecycle
import transporter_router as router
import probe_transporter_movein_units as movein
import probe_transporter_wave_t_units as wave
import probe_transporter_target_model_units as target_model
import context_weather
import restore_proof_capture
import conversation_history
import probe_paging_live


def original_function(module, path, name):
    source = subprocess.check_output(
        ["git", "show", f"main:{path}"], cwd=ROOT, text=True)
    tree = ast.parse(source, filename=f"main:{path}")
    node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name)
    namespace = dict(vars(module))
    exec(compile(ast.Module(body=[node], type_ignores=[]), f"main:{path}", "exec"), namespace)
    return namespace[name]


def run(original=False):
    verify = router._verify_import
    breakdown = cai.message_type_breakdown
    turns = lifecycle.count_live_turns
    export = transcript.main
    if original:
        verify = original_function(router, "transporter/transporter_router.py", "_verify_import")
        breakdown = original_function(cai, "scripts/check_af_import.py", "message_type_breakdown")
        turns = original_function(lifecycle, "scripts/probe_lifecycle.py", "count_live_turns")
        export = original_function(transcript, "scripts/export_probe_transcript.py", "main")
    results = []

    def check(label, condition):
        results.append(condition)
        print(f"{'PASS' if condition else 'FAIL'} {label}")

    with tempfile.TemporaryDirectory(prefix="hearth-paging-") as td:
        root = Path(td)
        af = movein.emit(root, wave.build_long_intermediate(1200), movein.build_donor())
        live = movein.MockLive(af)
        rows = live._msgs
        for row in rows:
            row.content = "Synthetic record."
        pages = MessagePages(rows, default_limit=37)
        live.agents.messages.list = pages.list
        live.conversations = NS(messages=NS(list=pages.list))

        # The fake itself must reproduce the failure, including SDK iteration.
        default = message_page(rows, limit=37)
        check("fake defaults to newest 37, newest last", default == rows[-37:])
        check("default after newest is empty", not message_page(rows, limit=37, after=default[-1].id))
        check("SDK-style default iterator silently sees only 37", len(list(pages.list())) == 37)
        pages.calls.clear()
        check("ascending iterator sees all 1201", len(list(pages.list(order="asc"))) == 1201)

        # Same assertion on original and repaired functions; original fails by count.
        pages.calls.clear()
        with patch.dict(verify.__globals__, {"_VERIFY_PAGE": 37}):
            table = verify(live, "synthetic", af)
        check("arrival: all 1201 messages pass every verify row",
              table["all_pass"] and table["counts"]["total"] == 1201)
        check("target-model arrival fake follows server paging",
              router._verify_import(target_model.MoveInMock(af), "synthetic", af)["all_pass"])
        pages.calls.clear()
        total, counts = breakdown(live, "synthetic")
        check("trust-check: all 1201 counted", total == 1201 and sum(counts.values()) == 1201)
        pages.calls.clear()
        check("lifecycle: all 600 user turns counted", turns(live, "synthetic") == 600)

        # Execute the real export entry point with only its I/O redirected.
        # No real manifest/env/log is opened, and no identifiers enter output.
        pages.calls.clear()
        live.agents.list = lambda **kw: [NS(id="synthetic", name="hearth-probe-paging-unit")]
        recorded = {}

        def usage(name, agent_id, exported_at, user_turns, assistant_turns):
            recorded.update(users=user_turns, assistants=assistant_turns)
            return "synthetic counts only"

        replacements = {
            "PROBES_DIR": root,
            "load_manifest": lambda name: (root / "synthetic.yaml", {"agent_id": "synthetic"}),
            "load_env": lambda: {"LETTA_SERVER_PASSWORD": "synthetic"},
            "Letta": lambda **kw: live,
            "log_export": lambda *a: None,
            "render_usage_summary": usage,
        }
        with patch.dict(export.__globals__, replacements), contextlib.redirect_stdout(io.StringIO()):
            rc = export(["--name", "hearth-probe-paging-unit"])
        check("export: all 1200 conversational rows written",
              rc == 0 and recorded == {"users": 600, "assistants": 600})

        # Already-correct neighboring readers stay whole or explicitly bounded.
        pages.calls.clear()
        listed, complete = restore_proof_capture._enumerate_history(live, "synthetic")
        check("restore proof: all 1201 and boundary verified", len(listed) == 1201 and complete)
        pages.calls.clear()
        visible = conversation_history.list_visible_messages(live, "synthetic", mode="implicit")
        check("conversation history: all 1200 visible rows", len(visible) == 1200)
        pages.calls.clear()
        listed, stored, capped, beyond = context_weather.read_stored_history(
            live, "synthetic", live.message_ids, cap=37)
        check("context weather: 37 is explicitly a lower bound", stored == 37 and capped and beyond)

        # Exercise the existing paging-only transporter blocks even on a sandbox
        # where their full suites cannot enter FastAPI's socketpair portal.
        movein._results.clear()
        wave._results.clear()
        with contextlib.redirect_stdout(io.StringIO()):
            movein.run_page_block(root)
            wave.run_p_block(root)
        check("existing page guards: no-progress, page bound, 20000 ceiling",
              len(movein._results) == 5 and all(ok for _, ok, _ in movein._results))
        check("existing Wave-T paging block", len(wave._results) == 5 and all(ok for _, ok, _ in wave._results))

    # Test the actual installed pager in memory, without sockets.
    import httpx
    from letta_client import Letta
    asked = []
    synthetic = [NS(id=f"message-{i}") for i in range(1201)]

    def handler(request):
        params = request.url.params
        asked.append(dict(params))
        assert len(asked) < 40
        selected = message_page(synthetic, limit=int(params.get("limit", 37)),
                                after=params.get("after"), order=params.get("order"))
        return httpx.Response(200, json=[{"id": m.id, "message_type": "user_message",
                                         "content": "Synthetic record.",
                                         "date": "2020-01-01T00:00:00Z"} for m in selected])

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        client = Letta(base_url="http://synthetic.invalid", api_key="synthetic",
                       http_client=http, max_retries=0)
        check("installed SDK default iterator sees 37", len(list(client.agents.messages.list("synthetic"))) == 37)
        check("installed SDK sends after=last ID", asked[1].get("after") == synthetic[-1].id)
        asked.clear()
        check("installed SDK asc iterator sees 1201", len(list(client.agents.messages.list("synthetic", order="asc"))) == 1201)

    with contextlib.redirect_stdout(io.StringIO()), patch.dict(os_environ(), {}, clear=True):
        check_no_live = probe_paging_live.main([]) == 0
    check("live probe without --live needs no credentials/client", check_no_live)
    doc = probe_paging_live.synthetic_document("hearth-probe-pg-unit", 1201)
    check("live synthetic file has one agent, 1201 rows, four blocks, no tools",
          len(doc["agents"]) == 1 and len(doc["agents"][0]["messages"]) == 1201
          and len(doc["blocks"]) == 4 and doc["tools"] == []
          and not doc["agents"][0]["include_base_tools"])
    for failure in (None, "lost-import", "read", "delete", "survivor"):
        cl = LiveFake(failure)
        with contextlib.redirect_stdout(io.StringIO()) as captured:
            rc = probe_paging_live.run(cl, 1201)
        check(f"live harness cleanup: {failure or 'success'}",
              rc == (0 if failure is None else 1)
              and cl.imports == 1 and cl.delete_attempts == 1
              and (failure in ("delete", "survivor") or (not cl.agent and not cl.blocks_rows)))
        check(f"live harness never deletes a block it did not write: {failure or 'success'}",
              "private-block-foreign" not in cl.deleted_blocks)
        check(f"live harness output redacted: {failure or 'success'}",
              "private-agent" not in captured.getvalue()
              and "private-block" not in captured.getvalue()
              and "Synthetic paging record." not in captured.getvalue())
    # A label filter that is not exact hands back someone else's block: it stays.
    cl = LiveFake("loose-label")
    with contextlib.redirect_stdout(io.StringIO()) as captured:
        rc = probe_paging_live.run(cl, 1201)
    check("live harness: a loose label filter cannot make it delete a foreign block",
          "private-block-foreign" not in cl.deleted_blocks and len(cl.deleted_blocks) == 4
          and not cl.blocks_rows and "private-block" not in captured.getvalue())
    # An import that never answered and left nothing to find is not reported as gone.
    cl = LiveFake("vanished-import")
    with contextlib.redirect_stdout(io.StringIO()) as captured:
        rc = probe_paging_live.run(cl, 1201)
    check("live harness: an unanswered import with no agent to find says unverified, not gone",
          rc == 1 and "gone=unverified" in captured.getvalue() and "gone=yes" not in captured.getvalue())
    return 0 if all(results) else 1


def os_environ():
    import os
    return os.environ


class Missing(Exception):
    status_code = 404


class LiveFake:
    """Synthetic-only API; absence of create() prohibits every model turn.

    Inventory ordering is a test assumption, deliberately separate from the
    observed message fake. No claim about live non-message defaults is made.
    """
    def __init__(self, failure):
        self.failure = failure
        self.imports = self.delete_attempts = 0
        self.agent = None
        self.blocks_rows = []
        self.foreign = NS(id="private-block-foreign", label="someone-elses-block", value="not ours")
        self.deleted_blocks = []
        self.messages = MessagePages([])
        self.agents = NS(list=self.agents_list, import_file=self.import_file,
                         retrieve=self.retrieve, delete=self.delete,
                         messages=NS(list=self.message_list),
                         blocks=NS(list=self.attached_blocks),
                         tools=NS(list=lambda **kw: self.inventory([], **kw)),
                         passages=NS(list=lambda **kw: []))
        self.blocks = NS(list=self.blocks_list, retrieve=self.block_retrieve, delete=self.block_delete)
        self.tools = NS(list=lambda **kw: self.inventory([], **kw))
        self.runs = NS(list=lambda **kw: self.inventory([], **kw))
        self.conversations = NS(list=lambda **kw: [], messages=NS(list=self.message_list))

    def inventory(self, rows, **kw):
        kw.pop("order", None)
        return MessagePages(rows).list(order="asc", **kw)

    def agents_list(self, name=None, **kw):
        return self.inventory([self.agent] if self.agent and self.agent.name == name else [], **kw)

    def attached_blocks(self, **kw):
        return self.inventory(self.blocks_rows, **kw)

    def blocks_list(self, label=None, **kw):
        # "loose-label": a server whose label filter is NOT exact also answers
        # with a block that belongs to someone else (it must never be deleted).
        rows = [b for b in self.blocks_rows if label is None or b.label == label]
        if self.failure == "loose-label":
            rows = rows + [self.foreign]
        return self.inventory(rows, **kw)

    def import_file(self, file, name, **kw):
        from datetime import datetime
        self.imports += 1
        doc = json.load(file)
        ag = doc["agents"][0]
        self.agent = NS(id="private-agent", name=name, system=ag["system"],
                        message_ids=ag["in_context_message_ids"])
        rows = [NS(id=m["id"], message_type=m["role"] + "_message",
                   date=datetime.fromisoformat(m["created_at"]), content="Synthetic paging record.")
                for m in ag["messages"]]
        self.messages = MessagePages(rows)
        self.blocks_rows = [NS(id=f"private-block-{i}", label=b["label"], value=b["value"])
                            for i, b in enumerate(doc["blocks"])]
        if self.failure == "lost-import":
            raise TimeoutError("private-agent")
        if self.failure == "vanished-import":
            # the call never answers AND no agent of that name can be found after
            self.agent = None
            raise TimeoutError("private-agent")
        return NS(agent_ids=[self.agent.id])

    def message_list(self, **kw):
        if self.failure == "read":
            raise RuntimeError("private-agent")
        return self.messages.list(**kw)

    def retrieve(self, agent_id):
        if self.agent is None:
            raise Missing()
        return self.agent

    def delete(self, agent_id):
        self.delete_attempts += 1
        if self.failure == "delete":
            raise RuntimeError("private-agent")
        if self.failure != "survivor":
            self.agent = None

    def block_retrieve(self, block_id):
        for b in self.blocks_rows:
            if b.id == block_id:
                return b
        raise Missing()

    def block_delete(self, block_id):
        self.deleted_blocks.append(block_id)
        self.blocks_rows = [b for b in self.blocks_rows if b.id != block_id]


if __name__ == "__main__":
    raise SystemExit(run(original="--original" in sys.argv))
