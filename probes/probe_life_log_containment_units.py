#!/usr/bin/env python3
"""probe_life_log_containment_units — K-B1: life_log_append refuses links.

HERMETIC: renders the real tool body, points its fixed home path at a temp
folder, and runs it. No Letta, no network, no vault. The tool runs as root in
the Letta container while Chamber/ is a room the being (and its Hands runs) can
write into, so a link planted at Chamber, Logs or life_log.md must never carry
the append somewhere else (another resident's life log).

Run: .venv/bin/python3 probes/probe_life_log_containment_units.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO))

import register_life_log_tool as rll  # noqa: E402

_checks = 0
_fails = 0


def check(label: str, cond: bool, detail: str = "") -> None:
    global _checks, _fails
    _checks += 1
    if not cond:
        _fails += 1
    print(f"  {'PASS' if cond else 'FAIL'}  {label}" + (f"  — {detail}" if detail else ""))


def _tool_for(home: Path):
    src = rll.render_source(rll.life_log_append, being="tbeing", being_ident="tbeing")
    assert "/mnt/vault/beings/tbeing" in src
    src = src.replace("/mnt/vault/beings/tbeing", str(home))
    ns: dict = {}
    exec(compile(src, "<life_log_tool>", "exec"), ns)
    return ns["life_log_append_tbeing"]


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)

        # 1. the ordinary path: Logs/ and the file are created, entries append.
        home = root / "a"
        (home / "Chamber").mkdir(parents=True)
        tool = _tool_for(home)
        r1 = tool("first entry", "primary")
        r2 = tool("second entry")
        log = home / "Chamber" / "Logs" / "life_log.md"
        text = log.read_text(encoding="utf-8") if log.is_file() else ""
        check("L01 a normal call records the entry and creates Logs/ and the file",
              r1.startswith("Life-log entry recorded") and "first entry" in text
              and "[primary]" in text, r1)
        check("L02 a second call appends after the first",
              r2.startswith("Life-log entry recorded")
              and log.read_text(encoding="utf-8").count("## ") == 2)
        check("L03 an empty entry records nothing",
              tool("   ").startswith("Nothing recorded: the entry was empty"))

        # 2. a victim's life log that a link must never reach.
        victim = root / "victim"
        (victim / "Chamber" / "Logs").mkdir(parents=True)
        v_log = victim / "Chamber" / "Logs" / "life_log.md"
        v_log.write_text("# victim\n", encoding="utf-8")

        # 2a. Logs is a link to the victim's Logs.
        h = root / "b"
        (h / "Chamber").mkdir(parents=True)
        os.symlink(victim / "Chamber" / "Logs", h / "Chamber" / "Logs")
        out = _tool_for(h)("planted via Logs")
        check("L04 a linked Logs folder is refused and the victim's log is untouched",
              out.startswith("Nothing recorded") and v_log.read_text() == "# victim\n",
              out)

        # 2b. life_log.md itself is a link to the victim's file.
        h = root / "c"
        (h / "Chamber" / "Logs").mkdir(parents=True)
        os.symlink(v_log, h / "Chamber" / "Logs" / "life_log.md")
        out = _tool_for(h)("planted via file")
        check("L05 a linked life_log.md is refused and the victim's log is untouched",
              out.startswith("Nothing recorded") and v_log.read_text() == "# victim\n",
              out)

        # 2c. Chamber is a link to the victim's Chamber.
        h = root / "d"
        h.mkdir()
        os.symlink(victim / "Chamber", h / "Chamber")
        out = _tool_for(h)("planted via Chamber")
        check("L06 a linked Chamber is refused and the victim's log is untouched",
              out.startswith("Nothing recorded") and v_log.read_text() == "# victim\n",
              out)

        # 2d. a dangling link at the file name must not be created through.
        h = root / "e"
        (h / "Chamber" / "Logs").mkdir(parents=True)
        target = root / "elsewhere.md"
        os.symlink(target, h / "Chamber" / "Logs" / "life_log.md")
        out = _tool_for(h)("planted dangling")
        check("L07 a dangling link at life_log.md is not created through",
              out.startswith("Nothing recorded") and not target.exists(), out)

        # 3. an existing real log keeps its content and gains the entry.
        h = root / "f"
        (h / "Chamber" / "Logs").mkdir(parents=True)
        (h / "Chamber" / "Logs" / "life_log.md").write_text("# Life Log\n", encoding="utf-8")
        _tool_for(h)("kept")
        body = (h / "Chamber" / "Logs" / "life_log.md").read_text()
        check("L08 an existing real log keeps its header and gains the entry",
              body.startswith("# Life Log\n") and "kept" in body)

    print()
    if _fails:
        print(f"FAIL — {_fails} of {_checks} life-log containment check(s) failed")
        return 1
    print(f"PASS — all {_checks} life-log containment checks green")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
