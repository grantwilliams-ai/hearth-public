#!/usr/bin/env python3
"""probe_check_af_import_units — K-S7: the .af import check never leaves a copy behind.

HERMETIC: a fake Letta client, a temp .af, no network, no vault.

  * When import_file answers without an id the script can read, it looks the
    copy up by its '<name>_copy' name and deletes what was not there before the
    import (the fallback restore_proof_restore.py already has), then stops.
  * It never deletes the original (an agent with the .af's own name) or a copy
    that was already there before the import.
  * The result file no longer says 'Imported copy deleted: yes' after a failed
    delete.

Run: .venv/bin/python3 probes/probe_check_af_import_units.py
"""
from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO))

import check_af_import as cai  # noqa: E402

_checks = 0
_fails = 0


def check(label: str, cond: bool, detail: str = "") -> None:
    global _checks, _fails
    _checks += 1
    if not cond:
        _fails += 1
    print(f"  {'PASS' if cond else 'FAIL'}  {label}" + (f"  — {detail}" if detail else ""))


class _Agents:
    def __init__(self, rows):
        self.rows = list(rows)
        self.deleted: list[str] = []
        self.list_calls = 0

    def list(self, name=None, limit=None):
        self.list_calls += 1
        return [a for a in self.rows if name is None or a.name == name]

    def delete(self, agent_id):
        self.deleted.append(agent_id)
        self.rows = [a for a in self.rows if a.id != agent_id]


class _Client:
    def __init__(self, rows):
        self.agents = _Agents(rows)


def _row(i, name):
    return NS(id=i, name=name)


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        af = Path(td) / "lucien-restorepoint.af"
        af.write_text(json.dumps({"agents": [{"name": "lucien"}]}), encoding="utf-8")

        check("K01 the copy name is '<name>_copy', read from the .af",
              cai.af_copy_name(af) == "lucien_copy")
        bad = Path(td) / "bad.af"
        bad.write_text("not json", encoding="utf-8")
        check("K02 an unreadable .af gives no copy name",
              cai.af_copy_name(bad) is None)

        # --- the helper ---
        c = _Client([_row("orig", "lucien"), _row("old", "lucien_copy"),
                     _row("new", "lucien_copy")])
        removed = cai.remove_unidentified_copy(c, "lucien_copy", {"old"})
        check("K03 deletes the copy that appeared, not the original or the older copy",
              removed == 1 and c.agents.deleted == ["new"], f"{c.agents.deleted}")
        c = _Client([_row("orig", "lucien")])
        check("K04 nothing found by name -> 0 deleted",
              cai.remove_unidentified_copy(c, "lucien_copy", set()) == 0
              and c.agents.deleted == [])
        c = _Client([_row("new", "lucien_copy")])
        check("K05 if the state before the import is unknown, nothing is deleted",
              cai.remove_unidentified_copy(c, "lucien_copy", None) is None
              and c.agents.deleted == [])

        # --- the whole script ---
        # The import creates the copy server-side but answers with nothing usable.
        class _Answer:
            pass

        # the fake registry gains the copy when import_file is called
        client = _Client([_row("orig", "lucien")])

        def imp(**k):
            client.agents.rows.append(_row("copy-1", "lucien_copy"))
            return _Answer()

        out = io.StringIO()
        err = io.StringIO()
        with mock.patch.object(cai, "Letta", lambda **k: client), \
                mock.patch.object(cai, "load_env", lambda: {"LETTA_SERVER_PASSWORD": "x"}), \
                mock.patch.object(cai, "one_shot_client",
                                  lambda cl: NS(agents=NS(import_file=imp))), \
                mock.patch.object(sys, "argv",
                                  ["check_af_import.py", "--af-file", str(af)]), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = cai.main()
            except SystemExit as exc:
                rc = exc.code
        check("K06 an import answer with no readable id still stops (exit 1)", rc == 1, f"rc={rc}")
        check("K07 ...but the live copy was found by name and deleted, the original kept",
              client.agents.deleted == ["copy-1"]
              and any(a.id == "orig" for a in client.agents.rows), f"{client.agents.deleted}")
        check("K08 the message says what happened",
              "deleted" in err.getvalue() and "agent ID" in err.getvalue(), err.getvalue())

        # --- review fixes (Grok W1b #1, #2) ---
        class _StuckAgents(_Agents):
            def delete(self, agent_id):
                raise RuntimeError("delete refused")

        def run_script(cl, importer):
            o, e = io.StringIO(), io.StringIO()
            with mock.patch.object(cai, "Letta", lambda **k: cl), \
                    mock.patch.object(cai, "load_env", lambda: {"LETTA_SERVER_PASSWORD": "x"}), \
                    mock.patch.object(cai, "one_shot_client",
                                      lambda _c: NS(agents=NS(import_file=importer))), \
                    mock.patch.object(sys, "argv",
                                      ["check_af_import.py", "--af-file", str(af)]), \
                    contextlib.redirect_stdout(o), contextlib.redirect_stderr(e):
                try:
                    code = cai.main()
                except SystemExit as exc:
                    code = exc.code
            return code, e.getvalue()

        stuck = _Client([_row("orig", "lucien")])
        stuck.agents = _StuckAgents(stuck.agents.rows)
        stuck.agents.rows.append(_row("new", "lucien_copy"))
        check("K14 a copy that was found but could not be deleted is not counted as none found",
              cai.remove_unidentified_copy(stuck, "lucien_copy", set()) is None)

        stuck = _Client([_row("orig", "lucien")])
        stuck.agents = _StuckAgents(stuck.agents.rows)

        def imp_stuck(**k):
            stuck.agents.rows.append(_row("copy-2", "lucien_copy"))
            return _Answer()

        rc, said = run_script(stuck, imp_stuck)
        check("K15 no readable id and the delete raises: the message never says 'no copy was found' — "
              "it says a copy may still be live and to check for '_copy'",
              rc == 1 and "no copy was found" not in said
              and "may still be live" in said and "_copy" in said, said)

        late = _Client([_row("orig", "lucien")])

        def imp_raises(**k):
            late.agents.rows.append(_row("copy-3", "lucien_copy"))
            raise TimeoutError("answer lost")

        rc, said = run_script(late, imp_raises)
        check("K16 the import raises after the server made the copy: the copy is found by name and "
              "deleted, the original kept, and the message says so",
              rc == 1 and late.agents.deleted == ["copy-3"]
              and any(a.id == "orig" for a in late.agents.rows)
              and "import_file failed" in said and "1 copy found by name and deleted" in said, said)

        stuck = _Client([_row("orig", "lucien")])
        stuck.agents = _StuckAgents(stuck.agents.rows)

        def imp_raises_stuck(**k):
            stuck.agents.rows.append(_row("copy-4", "lucien_copy"))
            raise TimeoutError("answer lost")

        rc, said = run_script(stuck, imp_raises_stuck)
        check("K17 the import raises and the copy cannot be deleted: says a copy may still be live",
              rc == 1 and "may still be live" in said and "no copy was found" not in said, said)

        # --- the result file ---
        def md(**kw):
            p = cai.write_result_markdown(
                af, imported_name="lucien_copy", final_model="m", blocks=[], tools=[],
                msg_total=0, msg_counts={}, smoke_ran=False, smoke_passed=False,
                smoke_reason="", deletion_attempted=True, **kw)
            return p.read_text(encoding="utf-8")

        text = md(deletion_verified=True)
        check("K09 a confirmed delete still reads 'deleted: yes'",
              "Imported copy deleted: yes" in text and "Verification: imported ID absent" in text)
        text = md(deletion_verified=False, delete_call_ok=False)
        check("K10 a failed delete no longer reads 'deleted: yes'",
              "deleted: yes" not in text and "deleted: NO" in text, "")
        text = md(deletion_verified=False, delete_call_ok=True)
        check("K11 a delete that could not be confirmed says 'not confirmed'",
              "deleted: yes" not in text and "not confirmed" in text, "")

    # ── the message count reads ONE page per request (C01's shape) ──────────
    # A pager that auto-pages when iterated: the count must come from each
    # page's own items and this loop's own cursor — never from iterating.
    class _Pager:
        def __init__(self, items):
            self.items = items

        def __iter__(self):
            raise AssertionError("the pager was iterated (auto-paging)")

    rows_all = [NS(id=f"m{i}", message_type=("user_message" if i % 2 else
                                             "assistant_message"))
                for i in range(1007)]
    asked: list = []

    def _msg_list(agent_id=None, limit=None, after=None, order=None):
        asked.append(after)
        assert len(asked) <= 5, "bounded: no more than five requests"
        # LIVE_A_PROOF.md §A / live/diag_page.py; full evidence path in fixture.
        from letta_message_paging import message_page
        return _Pager(message_page(rows_all, limit=limit, after=after, order=order))

    pc = NS(agents=NS(messages=NS(list=_msg_list)))
    total, counts = cai.message_type_breakdown(pc, "agent-x")
    check("K12 a 1,007-message history is counted whole, one page per request "
          "(three requests, the pager never iterated)",
          total == 1007 and counts == {"assistant_message": 504,
                                       "user_message": 503}
          and asked == [None, "m499", "m999"], f"{total} {counts} {asked}")
    total, counts = cai.message_type_breakdown(
        NS(agents=NS(messages=NS(list=lambda **kw: rows_all[:3]))), "agent-x")
    check("K13 a client that answers with a plain list still counts",
          total == 3, f"{total}")

    print()
    if _fails:
        print(f"FAIL — {_fails} of {_checks} import-check check(s) failed")
        return 1
    print(f"PASS — all {_checks} import-check checks green")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
