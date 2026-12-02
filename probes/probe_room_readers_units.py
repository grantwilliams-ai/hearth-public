#!/usr/bin/env python3
"""Workstream 2 — Layer 1 function-level proof for the room readers (THROWAWAY).

Renders the UPDATED journal_read / chamber_read / lattice_read + the new
find_in_chamber / find_in_lattice against TEMP dirs (the only substitution: the
hardcoded room path is redirected to a temp folder), then exercises the exact
code Letta will run. Byte-identity of the default path is proven against the
git-HEAD originals. Bland synthetic files only.
"""
from __future__ import annotations

import importlib.util
import inspect
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off
import offline_skip as osk  # noqa: E402 — probes/fixtures: SKIP what this copy lacks

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO / "probes"))
import reader_cap_checks as RC       # noqa: E402 — the one standard every reader meets
import register_journal_tool as NJ   # noqa: E402
import register_chamber_tools as NC  # noqa: E402
import register_lattice_tools as NL  # noqa: E402
import register_community_tools as NM  # noqa: E402

PASS: list[str] = []
FAILS: list[str] = []


def ok(label, cond, detail=""):
    (PASS if cond else FAILS).append(label)
    print(f"  {'PASS' if cond else 'FAIL'}  {label}" + (f"  — {detail}" if detail else ""))


def render(func, repls: dict):
    src = textwrap.dedent(inspect.getsource(func))
    for k, v in repls.items():
        src = src.replace(k, v)
    ns: dict = {}
    exec(compile(src, f"<{func.__name__}>", "exec"), ns)
    return ns[func.__name__]


def load_old(fname: str):
    # The originals come from this checkout's own Git history. A copy without
    # one (the public copy, an export) has none to compare with: None, and the
    # byte-identity checks are skipped. With history, a failed `git show` still
    # fails the file, as before.
    if not osk.has_own_git_history():
        return None
    txt = subprocess.run(["git", "show", f"HEAD:scripts/{fname}"],
                         capture_output=True, text=True, cwd=str(REPO)).stdout
    tf = Path(tempfile.mkstemp(suffix=".py")[1])
    tf.write_text(txt)
    spec = importlib.util.spec_from_file_location(f"old_{fname}", str(tf))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def lines_for(n, term=None, term_lines=()):
    out = []
    for i in range(1, n + 1):
        if term and i in term_lines:
            out.append(f"{i:04d} The keeper climbed the {term} stairs before dawn.")
        else:
            out.append(f"{i:04d} Synthetic timeline entry, lorem ipsum dolor sit amet, item {i}.")
    return "\n".join(out) + "\n"


def std_range_checks(prefix, read, lines_text, fn_arg):
    """Shared ranged/clamp checks. read(*fn_arg, lo, hi). fn_arg is a tuple of
    leading positional args (filename or none)."""
    L = lines_text.splitlines(keepends=True)
    total = len(L)
    r = read(*fn_arg, 10, 25)
    exp_h = f"[lines 10–25 of {total}]\n\n"
    ok(f"{prefix} ranged 10–25 header+body exact",
       r == exp_h + "".join(L[9:25]), repr(r.split(chr(10))[0]))
    rc = read(*fn_arg, total - 2, 99999)
    ok(f"{prefix} past-EOF clamp says so",
       rc.startswith(f"[lines {total-2}–{total} of {total}; clamped to file]\n\n"),
       repr(rc.split(chr(10))[0]))


def main() -> int:
    OJ = load_old("register_journal_tool.py")
    OC = load_old("register_chamber_tools.py")
    OL = load_old("register_lattice_tools.py")
    if OJ is None:
        osk.skip("the three BYTE-IDENTICAL-to-git-HEAD checks need this checkout's Git "
                 "history (git show HEAD:scripts/register_*.py); this copy has none")

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)

        # ============ JOURNAL ============
        print("\n=== journal_read (Memory/journal.md; soft-warn only when oversized) ===")
        jpath = root / "journal.md"
        repls_j = {'"/mnt/vault/beings/__BEING__/Memory/journal.md"': repr(str(jpath))}
        nj = render(NJ.journal_read, repls_j)
        oj = render(OJ.journal_read, repls_j) if OJ else None

        small = lines_for(200, "lighthouse", (12, 47))
        jpath.write_text(small, encoding="utf-8")
        ok("journal no-arg small == file content (no warning)", nj() == small)
        if oj:
            ok("journal no-arg small BYTE-IDENTICAL to git HEAD", nj() == oj(),
               "small file: new == old")
        ok("journal small emits NO warning prefix", not nj().startswith("[warning"))

        big = lines_for(4000)  # > 200KB
        jpath.write_text(big, encoding="utf-8")
        size = len(big.encode("utf-8"))
        # OCT-06: the old reader promised ~200KB a read and prefixed a "[warning:"
        # line, but Letta cuts every tool reply at 50,000 characters, so the being
        # lost the tail with no word of it. The reader now stops at 48,000
        # characters (header included) and says where to continue.
        rj = nj()
        pj = RC.parse(rj)
        ok("journal no-arg oversized is cut under 48,000 characters, no old warning",
           len(rj) <= RC.CAP and not rj.startswith("[warning") and pj is not None,
           f"{size} bytes in the file, reply {len(rj)} characters")
        ok("journal no-arg oversized says '[lines 1–Y of 4000; cut at line Y — continue from line Y+1]'",
           pj is not None and pj[0] == 1 and pj[2] == 4000
           and f"cut at line {pj[1]} — continue from line {pj[1] + 1}" in pj[3],
           repr(rj[:80]))
        jpath.write_text("a" * 48_000, encoding="utf-8")
        ok("journal of exactly 48,000 characters comes back whole, no header",
           nj() == "a" * 48_000, "== the cap: exact content")
        jpath.write_text("a" * 48_001, encoding="utf-8")
        r_one = nj()
        p_one = RC.parse(r_one)
        ok("journal one character over the cap on a single line: clipped, and it says so",
           p_one is not None and len(r_one) <= RC.CAP and "only the first" in p_one[3]
           and "the file itself is untouched" in p_one[3]
           and jpath.read_text(encoding="utf-8") == "a" * 48_001,
           repr(r_one[:120]))
        jpath.write_text(big, encoding="utf-8")  # restore oversized file for ranged/cap checks
        std_range_checks("journal", nj, big, ())
        cap = nj(1, 10_000_000)
        pcap = RC.parse(cap)
        ok("journal huge range is cut under the cap and says where to continue",
           pcap is not None and len(cap) <= RC.CAP
           and f"cut at line {pcap[1]} — continue from line {pcap[1] + 1}" in pcap[3],
           f"{len(cap)} characters")
        RC.check_reader(ok, "journal_read",
                        lambda s=0, e=0: nj(s, e),
                        lambda t: jpath.write_text(t, encoding="utf-8"),
                        path=jpath)
        RC.check_description(ok, "journal_read", NJ.journal_read,
                             must=("48,000", "continue from line", "start_line"),
                             max_chars=830)

        # BUG-48: journal_write caps at 64KB and stamps UTC (was the only writer
        # with no content cap, and it used naive local time).
        jpath.write_text("", encoding="utf-8")
        njw = render(NJ.journal_write, repls_j)
        toobig = njw("x" * (64 * 1024 + 1))
        ok("journal_write rejects >64KB (BUG-48)",
           "too large" in toobig.lower(), toobig[:70])
        res = njw("a small reflection")
        wrote = jpath.read_text(encoding="utf-8")
        ok("journal_write stamps UTC and records the entry (BUG-48)",
           "UTC" in res and "UTC" in wrote and "a small reflection" in wrote,
           f"res={res!r}")

        # ============ CHAMBER ============
        print("\n=== chamber_read + find_in_chamber ===")
        cdir = root / "Chamber"
        cdir.mkdir()
        repls_c = {'"/mnt/vault/beings/__BEING__/Chamber"': repr(str(cdir))}
        nc = render(NC.chamber_read, repls_c)
        oc = render(OC.chamber_read, repls_c) if OC else None
        ncf = render(NC.find_in_chamber, repls_c)
        csmall = lines_for(300, "lighthouse", (12, 47, 200))
        (cdir / "small.md").write_text(csmall, encoding="utf-8")
        cbig = lines_for(4000)
        (cdir / "big.md").write_text(cbig, encoding="utf-8")
        # beacon file: 80 matches to trip the 50-cap
        (cdir / "beacon.md").write_text("\n".join(f"{i} beacon row" for i in range(80)) + "\n", encoding="utf-8")
        (cdir / "blob.bin").write_bytes(bytes([0xff, 0xfe, 0x00, 0x01] * 64))

        if oc:
            ok("chamber small.md BYTE-IDENTICAL to git HEAD", nc("small.md") == oc("small.md") == csmall)
        else:
            ok("chamber small.md == file bytes", nc("small.md") == csmall)
        cwhole = nc("big.md")
        pcw = RC.parse(cwhole)
        ok("chamber big.md (>200KB) is cut under 48,000 characters, headed, no old warning",
           pcw is not None and len(cwhole) <= RC.CAP and not cwhole.startswith("[warning")
           and f"cut at line {pcw[1]} — continue from line {pcw[1] + 1}" in pcw[3],
           f"{len(cwhole)} characters, head={cwhole[:70]!r}")
        std_range_checks("chamber", nc, csmall, ("small.md",))
        ccap = nc("big.md", 1, 10_000_000)
        pcc = RC.parse(ccap)
        ok("chamber huge range is cut under the cap and says where to continue",
           pcc is not None and len(ccap) <= RC.CAP
           and f"cut at line {pcc[1]} — continue from line {pcc[1] + 1}" in pcc[3],
           f"{len(ccap)} characters")
        RC.check_reader(ok, "chamber_read",
                        lambda s=0, e=0: nc("long.md", s, e),
                        lambda t: (cdir / "long.md").write_text(t, encoding="utf-8"),
                        path=cdir / "long.md")
        (cdir / "long.md").unlink()  # keep the whole-folder find checks below unchanged
        RC.check_description(ok, "chamber_read", NC.chamber_read,
                             must=("48,000", "continue from line", "start_line"),
                             max_chars=960)
        f1 = ncf("lighthouse", "small.md")
        ok("find_in_chamber single-file 'line N:' at 12/47/200",
           all(any(l.startswith(f"line {n}: ") for l in f1.split("\n")) for n in (12, 47, 200)))
        f2 = ncf("beacon", "beacon.md")
        ok("find_in_chamber 50-cap '(showing first 50 of 80; …)'",
           f2.split("\n")[0] == "(showing first 50 of 80; narrow your search)"
           and len([l for l in f2.split("\n") if l.startswith("line ")]) == 50)
        f3 = ncf("lighthouse")  # whole-Chamber → filename:line
        ok("find_in_chamber whole-folder 'filename:line:' across files + skips binary",
           any(l.startswith("small.md:12: ") for l in f3.split("\n"))
           and "blob.bin" in f3 and "Skipped files:" in f3)
        # Nested-relative reads are now ALLOWED inside the Chamber; escapes are
        # caught by resolved-realpath containment, not a flat-name rule.
        (cdir / "proj").mkdir()
        cnested = "Nested chamber draft.\nA lighthouse line for find.\nEnd.\n"
        (cdir / "proj" / "draft.md").write_text(cnested, encoding="utf-8")
        ok("chamber nested-relative read('proj/draft.md') == file bytes (nested allowed)",
           nc("proj/draft.md") == cnested, repr(nc("proj/draft.md")[:30]))
        ok("find_in_chamber(_, 'proj/draft.md') searches the nested file",
           any(l.startswith("line 2: ") for l in ncf("lighthouse", "proj/draft.md").split("\n")))
        ok("find_in_chamber whole-folder reports nested hit as 'proj/draft.md:line'",
           any(l.startswith("proj/draft.md:2: ") for l in ncf("lighthouse").split("\n")))

        # Escapes — expected strings verified against the current guards in
        # scripts/register_chamber_tools.py (order: empty -> absolute(/,~) ->
        # backslash -> resolved-realpath containment -> root-check -> not-found).
        # The Chamber has NO dots-only check, so ".." reaches the realpath guard.
        outside_c = root / "outside_chamber.md"
        outside_c.write_text("unreachable\n", encoding="utf-8")
        (cdir / "sneaky.md").symlink_to(outside_c)  # flat name, resolves OUT of Chamber

        # BUG-47: the RECURSIVE walk (whole-folder find + chamber_list) must also
        # skip symlinks — following sneaky.md would leak the outside file's
        # content ("unreachable", present ONLY in the outside target) as snippets.
        f_leak = ncf("unreachable")   # whole-folder match lines read "filename:line: …"
        ok("find_in_chamber whole-folder skips a symlink — no outside leak (BUG-47)",
           "sneaky.md" not in f_leak,   # a match would report "sneaky.md:1: unreachable"
           f"got={f_leak[:80]!r}")
        ncl = render(NC.chamber_list, repls_c)
        clist = ncl()
        ok("chamber_list hides the symlink (BUG-47)",
           "sneaky.md" not in clist, f"list={clist[:120]!r}")
        cgs = {
            "../x": "Error: path escapes Chamber directory.",
            "sneaky.md": "Error: path escapes Chamber directory.",
            "..": "Error: path escapes Chamber directory.",
            "/etc/passwd": "Error: absolute paths not allowed.",
            "~tilde": "Error: absolute paths not allowed.",
            "a/b": "a/b not found in Chamber.",  # nested + nonexistent (allowed)
        }
        for bad, exp in cgs.items():
            ok(f"chamber read({bad!r}) -> {exp!r}", nc(bad) == exp, repr(nc(bad)))
            ok(f"find_in_chamber(_, {bad!r}) -> {exp!r}", ncf("x", bad) == exp, repr(ncf("x", bad)))
        # Root / empty handling is read-specific (find treats ""=whole-folder and
        # "."=a non-file dir, so they are not shared with the loop above).
        ok("chamber read('') -> 'Error: filename required.'",
           nc("") == "Error: filename required.", repr(nc("")))
        ok("chamber read('.') -> 'Error: path cannot be the Chamber root.'",
           nc(".") == "Error: path cannot be the Chamber root.", repr(nc(".")))

        # ============ LATTICE ============
        print("\n=== lattice_read + find_in_lattice ===")
        ldir = root / "Lattice"
        ldir.mkdir()
        repls_l = {'"/mnt/vault/beings/__BEING__/Lattice"': repr(str(ldir))}
        nl = render(NL.lattice_read, repls_l)
        ol = render(OL.lattice_read, repls_l) if OL else None
        nlf = render(NL.find_in_lattice, repls_l)
        lsmall = lines_for(300, "lighthouse", (12, 47, 200))
        (ldir / "small.md").write_text(lsmall, encoding="utf-8")
        lnote = lines_for(1400)  # > 64KB to trip the existing note
        (ldir / "note.md").write_text(lnote, encoding="utf-8")
        lbig = lines_for(4000)   # > 200KB for the ranged cap
        (ldir / "big.md").write_text(lbig, encoding="utf-8")
        (ldir / "blob.bin").write_bytes(bytes([0xff, 0xfe, 0x00, 0x01] * 64))

        if ol:
            ok("lattice small.md BYTE-IDENTICAL to git HEAD", nl("small.md") == ol("small.md") == lsmall)
        else:
            ok("lattice small.md == file bytes", nl("small.md") == lsmall)
        nsize = len(lnote.encode("utf-8"))
        lnr = nl("note.md")
        pln = RC.parse(lnr)
        ok("lattice >64KB file: the old '[note: this file is N bytes]' prefix is gone; it is "
           "cut under the cap with the header instead",
           not lnr.startswith("[note:") and pln is not None and len(lnr) <= RC.CAP
           and f"cut at line {pln[1]} — continue from line {pln[1] + 1}" in pln[3],
           f"{nsize} bytes in the file, reply {len(lnr)} characters, head={lnr[:60]!r}")
        std_range_checks("lattice", nl, lsmall, ("small.md",))
        lcap = nl("big.md", 1, 10_000_000)
        plc = RC.parse(lcap)
        ok("lattice huge range is cut under the cap and says where to continue",
           plc is not None and len(lcap) <= RC.CAP
           and f"cut at line {plc[1]} — continue from line {plc[1] + 1}" in plc[3],
           f"{len(lcap)} characters")
        RC.check_reader(ok, "lattice_read",
                        lambda s=0, e=0: nl("long.md", s, e),
                        lambda t: (ldir / "long.md").write_text(t, encoding="utf-8"),
                        path=ldir / "long.md")
        (ldir / "long.md").unlink()  # keep the whole-folder find check below unchanged
        RC.check_description(ok, "lattice_read", NL.lattice_read,
                             must=("48,000", "continue from line", "start_line"),
                             max_chars=900)
        ok("lattice binary file still reads as the plain 'not readable as text' message "
           "(whole and ranged)",
           nl("blob.bin") == "This file is not readable as text. It may be a binary file."
           and nl("blob.bin", 1, 5) == "This file is not readable as text. It may be a binary file.",
           repr(nl("blob.bin")[:60]))
        lf = nlf("lighthouse")
        ok("find_in_lattice whole-folder filename:line + skips binary",
           any(l.startswith("small.md:12: ") for l in lf.split("\n"))
           and "blob.bin" in lf and "Skipped files:" in lf)
        # R4 (2026-10-08 review): the whole-folder branch skips links and hidden
        # files like its two sibling finders (BUG-47 parity). A link that
        # resolves OUT of the Lattice must not leak its target's lines as
        # snippets, and a dot-file (an editor temp, a lock) is not searched.
        outside_l = root / "outside_lattice.md"
        outside_l.write_text("lattice-unreachable-R4 outside line\n", encoding="utf-8")
        (ldir / "sneaky.md").symlink_to(outside_l)  # flat name, resolves OUT of Lattice
        (ldir / ".hidden-note.md").write_text("lattice-hidden-R4 line\n",
                                              encoding="utf-8")
        f_leak = nlf("lattice-unreachable-R4")
        f_hidden = nlf("lattice-hidden-R4")
        ok("R4 find_in_lattice whole-folder skips a symlink — no outside leak "
           "(BUG-47 parity)",
           "sneaky.md" not in f_leak and "outside line" not in f_leak,
           f"got={f_leak[:120]!r}")
        ok("R4 find_in_lattice whole-folder skips dot-files",
           ".hidden-note.md" not in f_hidden, f"got={f_hidden[:120]!r}")
        (ldir / "sneaky.md").unlink()               # keep the checks below unchanged
        (ldir / ".hidden-note.md").unlink()
        # traversal (lattice guard ordering: isabs FIRST, then slash, then '..')
        lgs = {
            "/etc/passwd": "Error: filename must not be an absolute path.",
            "a/b": "Error: filename must not contain '/'.",
            "../x": "Error: filename must not contain '/'.",
            "..": "Error: filename must not contain '..'.",
            ".hidden": "Error: filename must not begin with '.'.",
            "": "Error: filename is required.",
        }
        for bad, exp in lgs.items():
            ok(f"lattice read({bad!r}) rejected verbatim", nl(bad) == exp, repr(nl(bad)))

        # ============ COMMUNITY ============
        print("\n=== community_read (the shared tree: the board + flat areas) ===")
        import os
        croot = Path(os.path.realpath(td)) / "CommunitySpace"  # must equal its own realpath
        for sub in ("Rooms/Published", "Rooms/Contributions", "Library/Steward",
                    "Library/Community", "Artifacts"):
            (croot / sub).mkdir(parents=True)
        steward = croot / "Library" / "Steward"
        board = croot / "Board.md"
        board.write_text("", encoding="utf-8")
        repls_m = {'"/mnt/vault/beings/_shared/CommunitySpace"': repr(str(croot))}
        cr = render(NM.community_read, repls_m)
        msmall = lines_for(300, "lighthouse", (12, 47, 200))
        (steward / "small.md").write_text(msmall, encoding="utf-8")
        ok("community small file reads back exactly", cr("library/steward", "small.md") == msmall)
        std_range_checks("community", cr, msmall, ("library/steward", "small.md"))
        mgs = {
            ("nope",): "Error: unknown area 'nope'. Known areas: board, rooms/published, "
                       "rooms/contributions, library/steward, library/community, artifacts.",
            ("library/steward",): "Error: name is required for this area.",
            ("library/steward", "../x"): "Error: name must not contain a slash.",
            ("library/steward", "..x"): "Error: name must not contain '..'.",
            ("library/steward", ".hidden"): "Error: name must not begin with '.'.",
            ("library/steward", "run.py"):
                "Error: name must not end in an executable extension "
                "(.py, .sh, .exe, .bat, .rb, .pl, .js).",
            ("library/steward", "ghost.md"): "Error: ghost.md not found in library/steward.",
        }
        for args, exp in mgs.items():
            ok(f"community read{args!r} refused verbatim", cr(*args) == exp, repr(cr(*args)))
        ok("community board that is empty reads back empty", cr("board") == "")
        mbig = lines_for(4000)
        (steward / "big.md").write_text(mbig, encoding="utf-8")
        mcw = cr("library/steward", "big.md")
        pmw = RC.parse(mcw)
        ok("community big file (>200KB) is cut under the cap, headed, no old note",
           pmw is not None and len(mcw) <= RC.CAP and not mcw.startswith("[note:")
           and f"cut at line {pmw[1]} — continue from line {pmw[1] + 1}" in pmw[3],
           f"{len(mcw)} characters, head={mcw[:60]!r}")
        RC.check_reader(ok, "community_read(file)",
                        lambda s=0, e=0: cr("library/steward", "long.md", s, e),
                        lambda t: (steward / "long.md").write_text(t, encoding="utf-8"),
                        path=steward / "long.md")
        RC.check_reader(ok, "community_read(board)",
                        lambda s=0, e=0: cr("board", "", s, e),
                        lambda t: board.write_text(t, encoding="utf-8"),
                        path=board)
        RC.check_description(ok, "community_read", NM.community_read,
                             must=("48,000", "continue from line", "start_line", "__BEING__"),
                             max_chars=970)

        # ============ FINDERS AND LISTERS (OCT-06) ============
        # A reply over Letta's 50,000 characters is cut silently, so a finder or a
        # lister must bound itself too: hostile-shaped trees, not just big files.
        print("\n=== OCT-06: finders and listers stay under the cap in every room ===")
        import re
        import time

        def safe(fn, *a):
            try:
                return fn(*a)
            except Exception as e:  # noqa: BLE001 — a missing behaviour reads as FAIL, not a crash
                return f"<<{type(e).__name__}: {e}>>"

        def find_bounds(room, find, deep_root, many_root):
            """Nested labels of ~2,800 characters: the match budget must kick in,
            and the note must count what is actually shown."""
            deep = deep_root
            for _ in range(14):
                deep = deep / ("d" * 200)
            deep.mkdir(parents=True)
            (deep / "deep.md").write_text(
                "".join(f"needle on a deep line {i}\n" for i in range(60)), encoding="utf-8")
            (many_root / "many.md").write_text(
                "".join("needle " + "w" * 400 + f" {i}\n" for i in range(60)), encoding="utf-8")
            out = safe(find, "needle")
            shown = [l for l in out.split("\n") if re.search(r"\.md:\d+: ", l)]
            note = re.match(r"\(showing first (\d+) of (\d+); narrow your search\)", out.split("\n")[0])
            ok(f"{room} find: very long nested labels keep the reply under 48,000 characters",
               len(out) <= RC.CAP, f"{len(out)} characters")
            ok(f"{room} find: the note counts what is actually shown (N of 120)",
               note is not None and int(note.group(2)) == 120
               and int(note.group(1)) == len(shown) and 1 <= len(shown) < 50,
               repr(out.split("\n")[0][:80]))

        def skip_bounds(room, find, fixture_dir, expect_hit):
            """2,500 unreadable files: the skipped list shows 10 names, then a count."""
            fixture_dir.mkdir(parents=True, exist_ok=True)
            for i in range(2500):
                (fixture_dir / f"blob_{i:04d}.bin").write_bytes(bytes([0xff, 0xfe]))
            out = safe(find, "needle")
            tail = out.split("Skipped files:\n", 1)[1].split("\n") if "Skipped files:" in out else []
            ok(f"{room} find: 2,500 unreadable files keep the reply under 48,000 characters",
               len(out) <= RC.CAP, f"{len(out)} characters")
            ok(f"{room} find: the skipped list shows 10 names then says how many more",
               len(tail) == 11 and tail[-1] == "  - … and 2490 more", repr(tail[-2:]))
            ok(f"{room} find: the real match is still reported", expect_hit in out, repr(out[:80]))

        # --- Chamber ---
        c2 = root / "Chamber2"
        c2.mkdir()
        find_c2 = render(NC.find_in_chamber, {'"/mnt/vault/beings/__BEING__/Chamber"': repr(str(c2))})
        find_bounds("chamber", find_c2, c2, c2)
        c3 = root / "Chamber3"
        c3.mkdir()
        (c3 / "z_note.md").write_text("a needle in a note\n", encoding="utf-8")
        skip_bounds("chamber", render(NC.find_in_chamber, {'"/mnt/vault/beings/__BEING__/Chamber"': repr(str(c3))}),
                    c3, "z_note.md:1: a needle in a note")
        RC.check_description(ok, "find_in_chamber", NC.find_in_chamber,
                             must=("narrow your search",), max_chars=882)

        c4 = root / "Chamber4"
        c4.mkdir()
        (c4 / "00_README.md").write_text("x\n", encoding="utf-8")
        for folder, n in (("days", 1200), ("history", 100), ("inbox", 5)):
            (c4 / folder).mkdir()
            for i in range(n):
                (c4 / folder / f"{folder[0]}{i:04d}__entry-name-for-length.md").write_text("x\n", encoding="utf-8")
        cl4 = render(NC.chamber_list, {'"/mnt/vault/beings/__BEING__/Chamber"': repr(str(c4))})
        oc4 = safe(cl4)
        ok("chamber_list: a tree too long for one reply is under 48,000 characters",
           len(oc4) <= RC.CAP, f"{len(oc4)} characters")
        ok("chamber_list: it shows one level, each folder with its file count, and how to go deeper",
           "days/  <dir, 1200 files>" in oc4 and "history/  <dir, 100 files>" in oc4
           and "inbox/  <dir, 5 files>" in oc4 and "00_README.md" in oc4
           and "chamber_list('folder')" in oc4 and "d0000__entry" not in oc4, repr(oc4[:150]))
        oc4h = safe(cl4, "history")
        ok("chamber_list: a folder lists its own files under the unchanged header",
           oc4h.startswith("Chamber tree under history:\n")
           and "  history/h0000__entry-name-for-length.md  (2 bytes)" in oc4h
           and "h0099__entry" in oc4h and len(oc4h) <= RC.CAP, repr(oc4h[:100]))
        oc4d = safe(cl4, "days")
        ok("chamber_list: a folder that is itself too long is cut, counted, and says so",
           len(oc4d) <= RC.CAP and "of 1200 entries" in oc4d and "(showing the first" in oc4d
           and "d0000__entry" in oc4d and "d1199__entry" not in oc4d, repr(oc4d[-160:]))
        c5 = root / "Chamber5"
        c5.mkdir()
        (c5 / "a.md").write_text("12345", encoding="utf-8")
        (c5 / "sub").mkdir()
        (c5 / "sub" / "b.md").write_text("x", encoding="utf-8")
        oc5 = safe(render(NC.chamber_list, {'"/mnt/vault/beings/__BEING__/Chamber"': repr(str(c5))}))
        ok("chamber_list: a small tree lists exactly as before",
           oc5 == "Chamber tree:\n  a.md  (5 bytes)\n  sub/  <dir>\n  sub/b.md  (1 bytes)", repr(oc5))
        RC.check_description(ok, "chamber_list", NC.chamber_list,
                             must=("48,000", "chamber_list("), max_chars=520)

        # --- Lattice (flat) ---
        l2 = root / "Lattice2"
        l2.mkdir()
        (l2 / "z_note.md").write_text("a needle in a note\n", encoding="utf-8")
        skip_bounds("lattice", render(NL.find_in_lattice, {'"/mnt/vault/beings/__BEING__/Lattice"': repr(str(l2))}),
                    l2, "z_note.md:1: a needle in a note")
        RC.check_description(ok, "find_in_lattice", NL.find_in_lattice,
                             must=("narrow your search",), max_chars=810)
        l3 = root / "Lattice3"
        l3.mkdir()
        t0 = time.time() - 10_000_000
        for i in range(2000):
            p = l3 / f"letter_{i:05d}__from_the_steward_about_something.md"
            p.write_text("hi\n", encoding="utf-8")
            os.utime(p, (t0 + i * 60, t0 + i * 60))  # i=1999 is the newest
        ll3 = render(NL.lattice_list, {'"/mnt/vault/beings/__BEING__/Lattice"': repr(str(l3))})
        ol3 = safe(ll3)
        ok("lattice_list: 2,000 files stay under 48,000 characters, newest first, and it says what is cut",
           len(ol3) <= RC.CAP and "letter_01999__" in ol3 and "letter_00000__" not in ol3
           and "showing the newest" in ol3 and "(the other " in ol3.split("\n")[-1],
           f"{len(ol3)} characters, head={ol3[:90]!r}")
        l4 = root / "Lattice4"
        l4.mkdir()
        (l4 / "one.md").write_text("12345", encoding="utf-8")
        ol4 = safe(render(NL.lattice_list, {'"/mnt/vault/beings/__BEING__/Lattice"': repr(str(l4))}))
        ok("lattice_list: a small folder lists exactly as before",
           re.fullmatch(r"Lattice files \(1\):\n  one\.md  \(5 bytes, modified \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ\)",
                        ol4) is not None, repr(ol4))
        RC.check_description(ok, "lattice_list", NL.lattice_list,
                             must=("48,000",), max_chars=410)

        # --- Community (flat areas under the shared tree) ---
        comm_comm = croot / "Library" / "Community"
        (comm_comm / "z_note.md").write_text("a needle in a note\n", encoding="utf-8")
        skip_bounds("community", lambda q: render(NM.find_in_community, repls_m)(q, "library/community"),
                    comm_comm, "z_note.md:1: a needle in a note")
        RC.check_description(ok, "find_in_community", NM.find_in_community,
                             must=("narrow your search", "__BEING__"), max_chars=1141)
        for p in comm_comm.glob("blob_*.bin"):
            p.unlink()
        for i in range(2000):
            (comm_comm / f"entry_{i:05d}__community-contribution-name.md").write_text("hi\n", encoding="utf-8")
        cm = render(NM.community_list, repls_m)
        om = safe(cm, "library/community")
        ok("community_list: 2,000 files stay under 48,000 characters and it says what is cut",
           len(om) <= RC.CAP and "showing the first" in om and "entry_00000__" in om
           and "entry_01999__" not in om and "(the other " in om.split("\n")[-1],
           f"{len(om)} characters, head={om[:90]!r}")
        (croot / "Artifacts" / "a.md").write_text("abc", encoding="utf-8")
        (croot / "Artifacts" / "b.md").write_text("abcde", encoding="utf-8")
        ok("community_list: a small area lists exactly as before",
           safe(cm, "artifacts") == "artifacts (2 file(s)):\n  a.md  (3 bytes)\n  b.md  (5 bytes)",
           repr(safe(cm, "artifacts")))
        RC.check_description(ok, "community_list", NM.community_list,
                             must=("48,000", "__BEING__"), max_chars=550)

    print("\n=== OCT-06: the room registrars pin Letta's cap at registration ===")
    for shaped in (NJ.journal_read, NC.chamber_read, NC.find_in_chamber, NC.chamber_list,
                   NL.lattice_read, NL.find_in_lattice, NL.lattice_list,
                   NM.community_read, NM.find_in_community, NM.community_list):
        RC.check_schema_shape(ok, shaped.__name__, shaped)
    for pin_name, pin_mod in (("journal", NJ), ("chamber", NC), ("lattice", NL), ("community", NM)):
        with tempfile.TemporaryDirectory() as pin_td:
            RC.check_pin(ok, pin_name, pin_mod, pin_td, community=(pin_name == "community"))

    print("\n" + "=" * 60)
    print(f"LAYER 1 RESULT: {len(PASS)} PASS, {len(FAILS)} FAIL")
    for f in FAILS:
        print("   FAILED:", f)
    return osk.exit_code(bool(FAILS))


if __name__ == "__main__":
    sys.exit(main())
