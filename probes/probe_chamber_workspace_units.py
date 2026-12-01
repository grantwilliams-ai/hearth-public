#!/usr/bin/env python3
"""Hearth Hands v1 — Layer 1 deterministic proof for the Chamber workspace.

Renders the UPDATED chamber tools against a TEMP Chamber base (the only
substitution: the hardcoded Chamber path → a temp dir) and exercises the exact
code Letta will run. Confinement is the load-bearing property — the full
traversal matrix (every tool, both move args, incl. symlink-escape) must be
rejected. THROWAWAY; bland synthetic files only.
"""
from __future__ import annotations

import inspect
import os
import sys
import tempfile
import textwrap
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off
import register_chamber_tools as C  # noqa: E402

PASS: list[str] = []
FAILS: list[str] = []


def ok(label, cond, detail=""):
    (PASS if cond else FAILS).append(label)
    print(f"  {'PASS' if cond else 'FAIL'}  {label}" + (f"  — {detail}" if detail else ""))


def render(func, base: Path):
    src = textwrap.dedent(inspect.getsource(func))
    src = src.replace('"/mnt/vault/beings/__BEING__/Chamber"', repr(str(base)))
    ns: dict = {}
    exec(compile(src, f"<{func.__name__}>", "exec"), ns)
    return ns[func.__name__]


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        base = root / "Chamber"
        base.mkdir()
        outside = root / "OUTSIDE_SECRET.txt"
        outside.write_text("top secret — must never be reachable\n")

        write = render(C.chamber_write, base)
        read = render(C.chamber_read, base)
        clist = render(C.chamber_list, base)
        delete = render(C.chamber_delete, base)
        move = render(C.chamber_move, base)
        mkdir = render(C.chamber_mkdir, base)
        find = render(C.find_in_chamber, base)

        print("\n[1] backward compat — flat name write/read/list/delete")
        ok("flat write", write("note.md", "hello\nworld\n").startswith("wrote "))
        ok("flat read byte-identical", read("note.md") == "hello\nworld\n")
        ok("flat list shows file", "note.md" in clist())
        ok("flat delete", delete("note.md") == "deleted note.md")
        ok("read after delete -> not found", "not found" in read("note.md"))

        print("\n[2] nested write auto-creates parents; nested + ranged read")
        r = write("project/src/main.py", "".join(f"line{i}\n" for i in range(1, 21)))
        ok("nested write ok", r.startswith("wrote "), r)
        ok("file landed at nested real path", (base / "project" / "src" / "main.py").is_file())
        ok("nested read whole", read("project/src/main.py").startswith("line1\n"))
        rr = read("project/src/main.py", 3, 5)
        ok("nested ranged read header+body",
           rr.startswith("[lines 3–5 of 20]\n\n") and "line3\nline4\nline5\n" in rr, repr(rr.split(chr(10))[0]))

        print("\n[3] chamber_list tree marks dirs vs files")
        write("project/README.md", "readme\n")
        tree = clist()
        ok("tree marks directories with <dir>",
           "project/  <dir>" in tree and "project/src/  <dir>" in tree, )
        ok("tree shows nested files",
           "project/src/main.py" in tree and "project/README.md" in tree)
        ok("list a subdir", clist("project/src").startswith("Chamber tree under project/src:"))

        print("\n[4] chamber_move renames/moves; refuses overwrite + escape")
        ok("move file", move("project/src/main.py", "project/src/app.py") == "moved project/src/main.py -> project/src/app.py")
        ok("moved file present, old gone",
           (base / "project/src/app.py").is_file() and not (base / "project/src/main.py").exists())
        ok("move refuses overwrite (dst exists)",
           move("project/README.md", "project/src/app.py").startswith("Error:")
           and "already exists" in move("project/README.md", "project/src/app.py"))
        ok("move dir", move("project/src", "project/lib") == "moved project/src -> project/lib")
        ok("moved dir present", (base / "project/lib/app.py").is_file())

        print("\n[5] chamber_mkdir + delete file / empty dir / refuse non-empty")
        ok("mkdir nested", mkdir("a/b/c") == "created directory a/b/c")
        ok("mkdir existing no-op", "no-op" in mkdir("a/b/c"))
        ok("delete empty dir", delete("a/b/c") == "deleted directory a/b/c")
        ok("delete non-empty dir refused",
           "non-empty directory" in delete("project/lib"))
        ok("delete nested file", delete("project/lib/app.py") == "deleted project/lib/app.py")

        print("\n[6] find_in_chamber recurses into subdirs")
        write("project/lib/util.py", "def helper():\n    return MAGICWORD\n")
        write("docs/guide.md", "see MAGICWORD here\n")
        f = find("MAGICWORD")
        ok("find recurses, nested rel paths in filename:line form",
           any(l.startswith("project/lib/util.py:2: ") for l in f.split("\n"))
           and any(l.startswith("docs/guide.md:1: ") for l in f.split("\n")), repr(f.split(chr(10))[:3]))
        ok("find single nested file", find("MAGICWORD", "docs/guide.md").startswith("line 1: "))

        print("\n[7] CONFINEMENT — traversal matrix (every tool, both move args)")
        # symlink pointing outside the Chamber
        link = base / "evil_link"
        os.symlink(str(outside), str(link))
        os.symlink(str(root), str(base / "evil_dir"))
        bad_read = ["../OUTSIDE_SECRET.txt", "a/../../OUTSIDE_SECRET.txt",
                    "/etc/passwd", "evil_link", "evil_dir/OUTSIDE_SECRET.txt"]

        def rejected(s):
            return s.startswith("Error:") and ("escapes Chamber" in s or "absolute paths" in s)

        for b in bad_read:
            ok(f"read({b!r}) rejected", rejected(read(b)), repr(read(b)))
            ok(f"write({b!r}) rejected", rejected(write(b, "x")), repr(write(b, "x")))
            ok(f"delete({b!r}) rejected", rejected(delete(b)))
            ok(f"mkdir({b!r}) rejected", rejected(mkdir(b)))
            ok(f"list({b!r}) rejected", rejected(clist(b)))
            ok(f"find(_,{b!r}) rejected", rejected(find('q', b)))
        # move: BOTH args confined (+ absolute dst)
        write("safe.txt", "ok\n")
        ok("move escape via src rejected", rejected(move("../OUTSIDE_SECRET.txt", "x.txt")))
        ok("move escape via dst rejected", rejected(move("safe.txt", "../escaped.txt")))
        ok("move absolute dst rejected", rejected(move("safe.txt", "/tmp/evil.txt")))
        ok("move symlink-escape src rejected", rejected(move("evil_link", "x.txt")))
        # the secret outside was never touched
        ok("OUTSIDE secret untouched",
           outside.read_text() == "top secret — must never be reachable\n"
           and not (root / "escaped.txt").exists())

        print("\n[9] a Memory path asked of the Chamber names the right room and reader")
        mem = root / "Memory"
        (mem / "orientation").mkdir(parents=True)
        (mem / "orientation" / "00_START_HERE.md").write_text("start\n")

        def render_mem(func):
            src = textwrap.dedent(inspect.getsource(func))
            src = src.replace('"/mnt/vault/beings/__BEING__/Chamber"', repr(str(base)))
            src = src.replace('"/mnt/vault/beings/__BEING__/Memory"', repr(str(mem)))
            src = src.replace("__BEING__", "Probe Being-01")
            ns: dict = {}
            exec(compile(src, f"<{func.__name__}>", "exec"), ns)
            return ns[func.__name__]

        mread, mlist = render_mem(C.chamber_read), render_mem(C.chamber_list)
        r = mread("orientation/00_START_HERE.md")
        ok("read of a Memory file points to the Memory reader",
           r == ('orientation/00_START_HERE.md not found in Chamber. It is in your Memory folder: '
                 'read it with read_legacy_history_probe_being_01("orientation/00_START_HERE.md").'), repr(r))
        r = mlist("orientation")
        ok("list of a Memory folder points to list_memory_files",
           r == ('orientation not found in Chamber. It is a folder in your Memory: '
                 'list it with list_memory_files_probe_being_01("orientation").'), repr(r))
        ok("a miss in both rooms keeps the plain reply",
           mread("nowhere.md") == "nowhere.md not found in Chamber."
           and mlist("nowhere") == "nowhere not found in Chamber.")
        ok("a Memory escape gets no hint",
           mread("../OUTSIDE_SECRET.txt").startswith("Error: path escapes"))

    print("\n" + "=" * 60)
    print(f"LAYER 1 RESULT: {len(PASS)} PASS, {len(FAILS)} FAIL")
    for f in FAILS:
        print("   FAILED:", f)
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
