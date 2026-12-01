#!/usr/bin/env python3
"""Workstream 2 — Layer 1 function-level proof (THROWAWAY; not committed).

Renders the UPDATED tool source from scripts/register_legacy_reader.py against
a TEMP Memory dir (the only substitution: the hardcoded base path is redirected
to the temp folder, and __BEING__ -> 'wren' so the default filename resolves),
then exercises the exact code that Letta will run. Bland synthetic files only.

Proves the 6 required demonstrations with PASS/FAIL.
"""
from __future__ import annotations

import inspect
import sys
import tempfile
import textwrap
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off
import register_legacy_reader as R  # noqa: E402
import register_list_memory_files_tool as LM  # noqa: E402
import reader_cap_checks as RC  # noqa: E402 — the one standard every reader meets

PASS, FAILS = [], []


def check(label, cond, detail=""):
    (PASS_ if cond else FAIL_)(label, detail)


def PASS_(label, detail):
    PASS.append(label)
    print(f"  PASS  {label}" + (f"  — {detail}" if detail else ""))


def FAIL_(label, detail):
    FAILS.append(label)
    print(f"  FAIL  {label}" + (f"  — {detail}" if detail else ""))


PASS = []


def render(func, mem: Path):
    src = textwrap.dedent(inspect.getsource(func))
    src = src.replace("/mnt/vault/beings/__BEING__/Memory", str(mem))
    src = src.replace("__BEING__", "wren")
    ns: dict = {}
    exec(compile(src, f"<{func.__name__}>", "exec"), ns)
    return ns[func.__name__]


def safe(fn, *args):
    """Call a tool; an unexpected exception becomes a visible string (so a missing
    parameter reads as a FAIL line instead of crashing the whole probe)."""
    try:
        return fn(*args)
    except Exception as e:  # noqa: BLE001
        return f"<<{type(e).__name__}: {e}>>"


def build_files(mem: Path):
    # small.md — 300 lines; 'lighthouse' seeded at known lines 12, 47, 200.
    small = []
    for i in range(1, 301):
        if i in (12, 47, 200):
            small.append(f"{i:03d} The keeper climbed the lighthouse stairs before dawn broke.")
        else:
            small.append(f"{i:03d} Synthetic timeline entry, lorem ipsum dolor sit amet, item {i}.")
    (mem / "small.md").write_text("\n".join(small) + "\n", encoding="utf-8")

    # big.md — > 200KB; 'beacon' on 80 lines (to trip the 50-match cap),
    # 'lighthouse' once (line 5) so multi-file search also hits big.md.
    beacon_lines = set(range(100, 100 + 80))  # 80 lines: 100..179
    big = []
    for i in range(1, 3001):
        if i == 5:
            big.append(f"{i:04d} A distant lighthouse blinked over synthetic seas of lorem ipsum text here.")
        elif i in beacon_lines:
            big.append(f"{i:04d} The harbor beacon swept the dark water, lorem ipsum dolor sit amet padding row.")
        else:
            big.append(f"{i:04d} Filler timeline row, lorem ipsum dolor sit amet consectetur adipiscing elit pad.")
    big_text = "\n".join(big) + "\n"
    (mem / "big.md").write_text(big_text, encoding="utf-8")

    # default legacy-history file (small, <200KB) for the no-arg path.
    (mem / "wren_History.md").write_text(
        "Line one of the legacy history.\nLine two.\nLine three about a lighthouse.\n",
        encoding="utf-8")

    # a non-UTF8 / binary file find() must skip gracefully.
    (mem / "blob.bin").write_bytes(bytes([0xff, 0xfe, 0x00, 0x01] * 64))


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        mem = Path(td) / "Memory"
        mem.mkdir()
        build_files(mem)
        read = render(R.read_legacy_history, mem)
        find = render(R.find_in_memory, mem)

        small_bytes = (mem / "small.md").read_text(encoding="utf-8")
        big_bytes = (mem / "big.md").read_text(encoding="utf-8")
        hist_bytes = (mem / "wren_History.md").read_text(encoding="utf-8")
        small_lines = small_bytes.splitlines(keepends=True)

        print("\n[Demo 1] no-arg / filename-only reads are BYTE-IDENTICAL (no header)")
        out_noarg = read()
        check("1a no-arg read == wren_History.md bytes exactly",
              out_noarg == hist_bytes,
              f"len {len(out_noarg)} vs {len(hist_bytes)}")
        out_small = read("small.md")
        check("1b filename-only small.md == file bytes exactly",
              out_small == small_bytes, f"len {len(out_small)} vs {len(small_bytes)}")
        check("1c no header emitted on default reads",
              not out_small.startswith("[lines") and not out_small.startswith("[warning"))

        print("\n[Demo 2] big.md (>200KB) is cut UNDER Letta's 50,000-character cut and says where to continue")
        out_big = read("big.md")
        big_lines = big_bytes.splitlines(keepends=True)
        pb = RC.parse(out_big)
        check("2a big.md whole read stays under 48,000 characters (Letta cuts at 50,000)",
              len(out_big) <= RC.CAP, f"{len(out_big)} characters")
        check("2b it opens with the cut header '[lines 1–Y of 3000; cut at line Y — continue "
              "from line Y+1]', not a size warning",
              pb is not None and not out_big.startswith("[warning") and pb[0] == 1
              and pb[2] == 3000 and f"cut at line {pb[1]} — continue from line {pb[1] + 1}" in pb[3],
              repr(out_big[:90]))
        check("2c the body is exactly the file's first lines (nothing lost, nothing added)",
              pb is not None and pb[4] == "".join(big_lines[:pb[1]]))
        rb, cb, probb = RC.chain(lambda s, e=0: read("big.md", s, e), big_lines)
        check("2d following the header's pointer reaches the file's last line",
              probb is None and cb == set(range(1, 3001))
              and rb[-1].endswith(big_lines[-1]), probb or f"{len(rb)} replies")

        print("\n[Demo 3] ranged read small.md 10–25 -> 16 lines + correct header")
        out_r = read("small.md", 10, 25)
        exp_header = "[lines 10–25 of 300]\n\n"
        exp_body = "".join(small_lines[9:25])
        check("3a header exactly '[lines 10–25 of 300]'", out_r.startswith(exp_header),
              repr(out_r.split(chr(10))[0]))
        check("3b body is exactly those 16 lines", out_r == exp_header + exp_body,
              f"body lines={out_r[len(exp_header):].count(chr(10))}")

        print("\n[Demo 4] past-EOF clamp says so; a huge range hits the reply cap and says so")
        out_clamp = read("small.md", 295, 999)
        check("4a clamp header '[lines 295–300 of 300; clamped to file]'",
              out_clamp.startswith("[lines 295–300 of 300; clamped to file]\n\n"),
              repr(out_clamp.split(chr(10))[0]))
        check("4b clamped body is exactly lines 295..300 (6 lines)",
              out_clamp == "[lines 295–300 of 300; clamped to file]\n\n" + "".join(small_lines[294:300]))
        out_cap = read("big.md", 1, 10_000_000)
        first = out_cap.split("\n")[0]
        pc = RC.parse(out_cap)
        check("4c cap header says where it cut and where to continue",
              pc is not None and f"cut at line {pc[1]} — continue from line {pc[1] + 1}" in first,
              repr(first))
        check("4d the whole capped reply (header included) stays <= 48,000 characters",
              len(out_cap) <= RC.CAP, f"{len(out_cap)} characters")

        print("\n[Demo 5] find_in_memory: line numbers + snippets, cap format, multi-file")
        f1 = find("lighthouse", "small.md")
        f1_lines = f1.split("\n")
        check("5a find('lighthouse','small.md') -> lines 12,47,200 in 'line N:' form",
              f1_lines[:3] == [l for l in f1_lines if l.startswith("line ")][:3]
              and any(l.startswith("line 12: ") for l in f1_lines)
              and any(l.startswith("line 47: ") for l in f1_lines)
              and any(l.startswith("line 200: ") for l in f1_lines),
              repr(f1_lines[:3]))
        f2 = find("beacon", "big.md")
        check("5b cap line '(showing first 50 of 80; narrow your search)'",
              f2.split("\n")[0] == "(showing first 50 of 80; narrow your search)",
              repr(f2.split("\n")[0]))
        check("5c exactly 50 snippet lines returned after the cap line",
              len([l for l in f2.split("\n") if l.startswith("line ")]) == 50)
        f3 = find("lighthouse")  # all files -> filename:line form
        check("5d filename='' yields 'filename:line:' across multiple files",
              any(l.startswith("small.md:12: ") for l in f3.split("\n"))
              and any(l.startswith("big.md:5: ") for l in f3.split("\n")),
              repr([l for l in f3.split(chr(10)) if ":" in l][:4]))
        check("5e binary file noted as skipped, no crash",
              "blob.bin" in f3 and "Skipped files:" in f3, repr(f3.split(chr(10))[-2:]))
        f4 = find("zzz_no_such_term_xyz")
        check("5f no-match returns a clean 'No matches' line, no body dump",
              f4.startswith("No matches for 'zzz_no_such_term_xyz' in Memory."), repr(f4[:70]))

        print("\n[Demo 6] nested-relative reads ALLOWED; realpath/abs/dot escapes REJECTED")
        # The Memory readers now ACCEPT nested relative paths inside Memory
        # (e.g. "inbox/note.md") and reject escapes by RESOLVED-REALPATH
        # containment, not by a flat-name rule (HEARTH_STATE §10–§11).
        nested_dir = mem / "inbox"
        nested_dir.mkdir()
        nested_text = "Nested inbox note.\nA lighthouse in the nested note.\nLine three.\n"
        (nested_dir / "note.md").write_text(nested_text, encoding="utf-8")
        check("6a nested read('inbox/note.md') == file bytes (nested allowed)",
              read("inbox/note.md") == nested_text, repr(read("inbox/note.md")[:40]))
        check("6b find(_, 'inbox/note.md') searches the nested file ('line N:' form)",
              any(l.startswith("line 2: ") for l in find("lighthouse", "inbox/note.md").split("\n")),
              repr(find("lighthouse", "inbox/note.md").split(chr(10))[:2]))
        check("6c recursive find('lighthouse') reports nested hit as 'inbox/note.md:line'",
              any(l.startswith("inbox/note.md:2: ") for l in find("lighthouse").split("\n")),
              repr([l for l in find("lighthouse").split(chr(10)) if l.startswith("inbox/")]))

        # Escapes — expected strings verified against the current guards in
        # scripts/register_legacy_reader.py (order: backslash -> absolute(/,~)
        # -> dots-only -> resolved-realpath containment -> not-found):
        #   "../x"        resolves outside Memory        -> path-escape error
        #   "sneaky.md"   flat name, symlink out of Memory-> path-escape error
        #   "/etc/passwd" absolute                       -> absolute-path error
        #   "~tilde"      home-relative                  -> absolute-path error
        #   ".."          only dots                      -> dots-only error
        #   "a/b"         nested + nonexistent (allowed) -> reaches not-found
        outside = Path(td) / "outside_secret.md"
        outside.write_text("unreachable\n", encoding="utf-8")
        (mem / "sneaky.md").symlink_to(outside)  # flat name, resolves OUT of Memory
        cases = {
            "../x": "Error: path escapes Memory directory.",
            "sneaky.md": "Error: path escapes Memory directory.",
            "/etc/passwd": "Error: absolute paths not allowed.",
            "~tilde": "Error: absolute paths not allowed.",
            "..": "Error: filename cannot be only dots.",
            "a/b": "a/b not found in Memory.",
        }
        for bad, expected in cases.items():
            r_out = read(bad)
            check(f"6r read({bad!r}) -> {expected!r}", r_out == expected, repr(r_out))
            fnd = find("anything", bad)
            check(f"6f find(_, {bad!r}) -> {expected!r}", fnd == expected, repr(fnd))

        print("\n[Demo 7] OCT-06: the shared long-file standard, through the real "
              "read_legacy_history (~300,000 characters, one 60,000-character line)")
        long_path = mem / "long.md"
        RC.check_reader(
            check, "read_legacy_history",
            lambda s=0, e=0: read("long.md", s, e),
            lambda t: long_path.write_text(t, encoding="utf-8"),
            path=long_path)
        RC.check_description(check, "read_legacy_history", R.read_legacy_history,
                             must=("48,000", "continue from line", "start_line"),
                             max_chars=1010)  # was 1,428 before OCT-06

        print("\n[Demo 8] OCT-06: find_in_memory output is bounded, whatever the tree looks like")
        import re
        fm = Path(td) / "FindMemory"          # stress shapes live in their own Memory
        fm.mkdir()
        deep = fm
        for _ in range(14):                   # a ~2,800-character nested path label
            deep = deep / ("d" * 200)
        deep.mkdir(parents=True)
        (deep / "deep.md").write_text(
            "".join(f"needle on a deep line {i}\n" for i in range(60)), encoding="utf-8")
        (fm / "many.md").write_text(
            "".join("needle " + "w" * 400 + f" {i}\n" for i in range(60)), encoding="utf-8")
        find_fm = render(R.find_in_memory, fm)
        o8 = safe(find_fm, "needle")
        match_lines = [l for l in o8.split("\n") if re.search(r"\.md:\d+: ", l)]
        note = re.match(r"\(showing first (\d+) of (\d+); narrow your search\)", o8.split("\n")[0])
        check("8a very long nested labels: the reply stays under 48,000 characters",
              len(o8) <= RC.CAP, f"{len(o8)} characters")
        check("8b the note counts what is actually shown: '(showing first N of 120; narrow your search)'",
              note is not None and int(note.group(2)) == 120
              and int(note.group(1)) == len(match_lines) and 1 <= len(match_lines) < 50,
              repr(o8.split("\n")[0][:80]))
        sk = Path(td) / "SkipMemory"
        sk.mkdir()
        for i in range(2500):
            (sk / f"blob_{i:04d}.bin").write_bytes(bytes([0xff, 0xfe]))
        (sk / "z_note.md").write_text("a needle in a note\n", encoding="utf-8")
        o8b = safe(render(R.find_in_memory, sk), "needle")
        tail8 = o8b.split("Skipped files:\n", 1)[1].split("\n") if "Skipped files:" in o8b else []
        check("8c 2,500 unreadable files: the reply stays under 48,000 characters",
              len(o8b) <= RC.CAP, f"{len(o8b)} characters")
        check("8d the skipped list shows 10 names then says how many more",
              len(tail8) == 11 and tail8[-1] == "  - … and 2490 more", repr(tail8[-2:]))
        check("8e the one real match is still reported",
              "z_note.md:1: a needle in a note" in o8b)
        RC.check_description(check, "find_in_memory", R.find_in_memory,
                             must=("narrow your search",), max_chars=935)

        print("\n[Demo 9] OCT-06: list_memory_files stays under the cap; one level + counts when too long")
        lm = Path(td) / "ListMemory"
        lm.mkdir()
        (lm / "00_ORIENTATION.md").write_text("x\n", encoding="utf-8")
        for folder, n in (("days", 900), ("history", 100), ("inbox", 5)):
            (lm / folder).mkdir()
            for i in range(n):
                (lm / folder / f"{folder[0]}{i:03d}__entry-name-for-length.md").write_text(
                    "x\n", encoding="utf-8")
        ls = render(LM.list_memory_files, lm)
        o9 = safe(ls)
        check("9a a tree too long for one reply comes back under 48,000 characters",
              len(o9) <= RC.CAP, f"{len(o9)} characters")
        check("9b it shows one level, each folder with its file count, and how to go deeper",
              "days/  <dir, 900 files>" in o9 and "history/  <dir, 100 files>" in o9
              and "inbox/  <dir, 5 files>" in o9 and "00_ORIENTATION.md" in o9
              and "list_memory_files('folder')" in o9 and "d000__entry" not in o9,
              repr(o9[:160]))
        o9h = safe(ls, "history")
        check("9c a folder lists its own files, paths relative to Memory (readable as given)",
              o9h.startswith("Files in Memory under history:\n")
              and "  history/h000__entry-name-for-length.md  (2 bytes, modified " in o9h
              and "h099__entry" in o9h and len(o9h) <= RC.CAP, repr(o9h[:120]))
        o9d = safe(ls, "days")
        check("9d a folder that is itself too long is cut, counted, and says so",
              len(o9d) <= RC.CAP and "of 900 entries" in o9d and "(showing the first" in o9d
              and "d000__entry" in o9d and "d899__entry" not in o9d, repr(o9d[-200:]))
        # Behaviour that must NOT change: a small tree lists exactly as before.
        small_ls = Path(td) / "SmallMemory"
        small_ls.mkdir()
        (small_ls / "a.md").write_text("12345", encoding="utf-8")
        (small_ls / "sub").mkdir()
        (small_ls / "sub" / "b.md").write_text("x", encoding="utf-8")
        (small_ls / ".hidden.md").write_text("x", encoding="utf-8")
        (small_ls / ".secret").mkdir()
        (small_ls / ".secret" / "c.md").write_text("x", encoding="utf-8")
        (small_ls / "run.sh").write_text("#!/bin/sh\n", encoding="utf-8")
        (small_ls / "run.sh").chmod(0o755)
        o9s = safe(render(LM.list_memory_files, small_ls))
        # O5-02: a file with an execute bit (typical of files copied from another
        # drive) is a file like any other and is listed; hidden ones still are not.
        check("9e a small tree lists as before (tree, sizes, no hidden) and an execute-bit file is listed",
              re.fullmatch(r"Files in Memory:\n  a\.md  \(5 bytes, modified \d{4}-\d\d-\d\d \d\d:\d\d\)\n"
                           r"  run\.sh  \(10 bytes, modified \d{4}-\d\d-\d\d \d\d:\d\d\)\n"
                           r"  sub/  <dir>\n  sub/b\.md  \(1 bytes, modified \d{4}-\d\d-\d\d \d\d:\d\d\)",
                           o9s) is not None, repr(o9s))
        # Containment for the new subpath argument.
        outside_dir = Path(td) / "outside_dir"
        outside_dir.mkdir()
        (outside_dir / "secret.md").write_text("unreachable\n", encoding="utf-8")
        (lm / "sneaky_dir").symlink_to(outside_dir)
        (lm / ".hidden_dir").mkdir()
        (lm / ".hidden_dir" / "x.md").write_text("x\n", encoding="utf-8")
        sub_cases = {
            "../x": "Error: path escapes Memory directory.",
            "sneaky_dir": "Error: path escapes Memory directory.",
            "/etc": "Error: absolute paths not allowed.",
            "~tilde": "Error: absolute paths not allowed.",
            "a\\b": "Error: backslashes are not allowed in paths.",
            ".hidden_dir": ".hidden_dir not found in Memory.",
            "no_such_folder": "no_such_folder not found in Memory.",
            "00_ORIENTATION.md": "00_ORIENTATION.md is not a folder.",
        }
        for bad, expected in sub_cases.items():
            got = safe(ls, bad)
            check(f"9s list_memory_files({bad!r}) -> {expected!r}", got == expected, repr(got))
        RC.check_description(check, "list_memory_files", LM.list_memory_files,
                             must=("subpath", "48,000", "list_memory_files("), max_chars=930)

    print("\n[Demo 10] OCT-06: the Memory registrars pin Letta's cap at registration")
    for shaped in (R.read_legacy_history, R.find_in_memory, LM.list_memory_files):
        RC.check_schema_shape(check, shaped.__name__, shaped)
    RC.check_sdk_carries_pin(check)
    for pin_name, pin_mod in (("legacy_reader", R), ("list_memory_files", LM)):
        with tempfile.TemporaryDirectory() as pin_td:
            RC.check_pin(check, pin_name, pin_mod, pin_td)

    print("\n" + "=" * 60)
    print(f"LAYER 1 RESULT: {len(PASS)} PASS, {len(FAILS)} FAIL")
    if FAILS:
        for f in FAILS:
            print("   FAILED:", f)
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
