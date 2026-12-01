"""Shared hermetic checks for the Hearth's room readers (OCT-06, Stream F).

Letta cuts every tool reply at 50,000 characters and says nothing useful about
it. So every reader caps its OWN reply at 48,000 characters, header included,
and says where it stopped. This module holds the checks every reader has to
pass, so the Memory, journal, Chamber, Lattice and Community readers are held
to ONE standard instead of five hand-copied ones.

Pure Python. It writes synthetic files into a caller-supplied temp folder and
calls the real tool functions the caller rendered from the registrars' own
source. No Letta, no network, no vault, no private text.

Loaded by probe_filereader_units.py and probe_room_readers_units.py.
"""
from __future__ import annotations

import hashlib
import random
import re

CAP = 48_000             # characters a reader may return, header included
BODY_BUDGET = CAP - 400  # what a reader keeps of one over-long line
LETTA_CUT = 50_000       # where Letta silently truncates a tool reply

_HEADER = re.compile(r"\A\[lines (\d+)–(\d+) of (\d+)((?:; [^\]]*)?)\]\n\n")
_CONTINUE = re.compile(r"continue from line (\d+)")


def parse(reply: str):
    """(lo, hi, total, tail, body) for a reply that opens with a [lines ...]
    header, else None."""
    m = _HEADER.match(reply)
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)),
            m.group(4), reply[m.end():])


def long_text(normal_chars: int = 240_000, long_len: int = 60_000,
              long_after: int = 1_500):
    """About 300,000 characters: numbered ordinary lines plus ONE long_len
    character line after `long_after` ordinary lines, and a unique last line.

    Returns (lines, long_no): the file's exact lines (each ends in a newline)
    and the 1-based number of the over-long line."""
    lines: list[str] = []
    used = i = 0
    while used < normal_chars:
        i += 1
        ln = f"{i:05d} synthetic entry, lorem ipsum dolor sit amet, item {i}\n"
        lines.append(ln)
        used += len(ln)
    start, end = "LONGLINE-START ", " LONGLINE-END"
    long_line = start + "x" * (long_len - len(start) - len(end)) + end + "\n"
    lines.insert(long_after, long_line)
    lines.append("99999 THE-FINAL-LINE-SENTINEL\n")
    return lines, long_after + 1


def verify(reply: str, lines: list[str]):
    """General invariants for ANY reply that carries a header. Returns None when
    they all hold, else a short reason."""
    if len(reply) > CAP:
        return f"reply is {len(reply)} characters, over the {CAP} cap"
    p = parse(reply)
    if p is None:
        return "no [lines X–Y of TOTAL] header"
    lo, hi, total, tail, body = p
    if total != len(lines):
        return f"header total {total} != {len(lines)}"
    if not (1 <= lo <= hi <= total):
        return f"range {lo}–{hi} is not inside 1–{total}"
    clipped = "only the first" in tail
    if clipped:
        orig = lines[lo - 1]
        if lo != hi:
            return "a clipped reply must be exactly one line"
        if not body or not orig.startswith(body) or len(body) >= len(orig):
            return "the clipped body is not a shorter prefix of its line"
        if "the file itself is untouched" not in tail:
            return "a clipped line must say the file itself is untouched"
    elif body != "".join(lines[lo - 1:hi]):
        return "the body differs from the file's own lines"
    m = _CONTINUE.search(tail)
    if m:
        if int(m.group(1)) != hi + 1:
            return f"continue pointer {m.group(1)} is not {hi + 1}"
        if hi >= total:
            return "a continue pointer past the last line"
        if f"cut at line {hi}" not in tail:
            return "a continue pointer without the 'cut at line' note"
    return None


def chain(read, lines: list[str], start: int = 1, limit: int = 400):
    """Follow 'continue from line N' with start_line=N until a reply no longer
    asks to continue. Returns (replies, covered_line_numbers, problem)."""
    replies: list[str] = []
    covered: set[int] = set()
    nxt = start
    for _ in range(limit):
        r = read(nxt)
        replies.append(r)
        why = verify(r, lines)
        if why:
            return replies, covered, f"reply {len(replies)}: {why}"
        lo, hi, _total, tail, _body = parse(r)
        if lo != nxt:
            return replies, covered, f"reply {len(replies)} starts at {lo}, wanted {nxt}"
        covered.update(range(lo, hi + 1))
        m = _CONTINUE.search(tail)
        if not m:
            return replies, covered, None
        nxt = int(m.group(1))
    return replies, covered, f"no end after {limit} replies"


def check_description(check, name: str, func, must=(), must_not=("200KB", "~200"),
                      max_chars: int = 0):
    """The text Letta shows the being as the tool's description. It has to say
    what is true, never promise ~200KB, and stay short: descriptions are prompt
    tokens on every turn."""
    import inspect
    doc = inspect.getdoc(func) or ""
    flat = " ".join(doc.split())  # a phrase may wrap across docstring lines
    missing = [s for s in must if s not in flat]
    bad = [s for s in must_not if s in flat]
    long = bool(max_chars) and len(doc) > max_chars
    check(f"{name} description is truthful and short (says {list(must)}; "
          f"never {list(must_not)}; <= {max_chars or 'any'} characters)",
          not missing and not bad and not long,
          f"missing={missing} bad={bad} length={len(doc)}")


def check_schema_shape(check, name: str, func):
    """Offline stand-in for what a hermetic probe cannot see directly: Letta builds
    a tool's schema from its signature and docstring and refuses to register a
    tool whose parameter has no type annotation or no ':param name:' description,
    or whose docstring has no first line. A rewritten description must keep all
    of that intact (Letta's own parser is not installed on the host, so this
    checks the same rules by hand)."""
    import inspect
    sig = inspect.signature(func)
    doc = inspect.getdoc(func) or ""
    problems = []
    for p in sig.parameters.values():
        if p.annotation is inspect.Parameter.empty:
            problems.append(f"{p.name}: no type annotation")
        m = re.search(rf"^:param\s+{re.escape(p.name)}:\s*(.*?)(?=^:param\s|\Z)", doc, re.M | re.S)
        if not m or not " ".join(m.group(1).split()):
            problems.append(f"{p.name}: no ':param' description")
    documented = set(re.findall(r"^:param\s+(\w+):", doc, re.M))
    extra = sorted(documented - set(sig.parameters))
    if extra:
        problems.append(f"documents parameters the function lacks: {extra}")
    stray = [l[:40] for l in doc.splitlines() if l.startswith(":") and not l.startswith(":param ")]
    if stray:
        problems.append(f"lines the docstring parser would read as fields: {stray}")
    if not doc.split("\n", 1)[0].strip():
        problems.append("the docstring has no first line")
    check(f"{name} keeps the shape Letta registers (typed params, a ':param' for each, "
          "a first line, no stray fields)", not problems, "; ".join(problems))


def check_sdk_carries_pin(check):
    """The installed Letta SDK's tools.upsert must accept return_char_limit and put
    it in the request body, or the registrars' pin would fail at registration."""
    import inspect
    import letta_client
    from letta_client.resources.tools import ToolsResource
    params = inspect.signature(ToolsResource.upsert).parameters
    body_key = 'return_char_limit": return_char_limit' in inspect.getsource(ToolsResource.upsert)
    check("installed letta_client: tools.upsert takes return_char_limit and sends it in the "
          "request body",
          "return_char_limit" in params and body_key,
          f"letta_client {getattr(letta_client, '__version__', '?')}; params carry it="
          f"{'return_char_limit' in params}, body carries it={body_key}")


def drive_registrar(mod, tmp, being: str = "wave-f-pin-check", community: bool = False):
    """Run a registrar's REAL main() against a recording fake Letta client, with
    every path it would touch redirected into `tmp`.

    `community` says whether this is the Community registrar, whose main()
    bootstraps a SHARED tree (COMMUNITY_ROOT) that belongs to no being's home. The
    flag has to agree with the module: a registrar that has COMMUNITY_ROOT but is
    not flagged, or a flagged one that no longer has it, raises RuntimeError
    BEFORE main() runs, because either way the sandbox patch would not bite and
    main() could write into the real shared tree.

    Returns (exit_code, calls): calls is the list of keyword dicts handed to
    client.tools.upsert. Nothing reaches Letta, the network or the real vault."""
    import contextlib
    import inspect
    import io
    import os
    import sys
    import types
    from pathlib import Path
    from unittest import mock

    calls: list[dict] = []

    def upsert(**kw):
        calls.append(kw)
        m = re.search(r"def\s+(\w+)\s*\(", kw.get("source_code", ""))
        return types.SimpleNamespace(id=f"tool-{len(calls)}", name=m.group(1) if m else None)

    def no_rows(**kw):
        return []

    client = types.SimpleNamespace(
        tools=types.SimpleNamespace(list=no_rows, upsert=upsert),
        agents=types.SimpleNamespace(
            tools=types.SimpleNamespace(list=no_rows, attach=lambda *a, **k: None,
                                        detach=lambda *a, **k: None),
            update=lambda **k: None))
    has_shared_root = hasattr(mod, "COMMUNITY_ROOT")
    if has_shared_root != community:
        raise RuntimeError(
            f"{mod.__name__}: community={community} but the module "
            f"{'has' if has_shared_root else 'has no'} COMMUNITY_ROOT; refusing to "
            "run main() where a shared-tree path could escape the sandbox")
    root = Path(os.path.realpath(tmp))
    beings = root / "beings"
    (beings / being).mkdir(parents=True, exist_ok=True)
    argv = ["prog", "--being", being]
    if "--agent-id" in inspect.getsource(mod.main):
        argv += ["--agent-id", "agent-pin"]
    patches = [
        mock.patch.object(mod, "Letta", lambda *a, **k: client),
        mock.patch.object(mod, "load_env", lambda: {"LETTA_BASE_URL": "http://127.0.0.1:9",
                                                    "LETTA_SERVER_PASSWORD": "placeholder"}),
        mock.patch.object(mod, "BEINGS_ROOT", beings),
        mock.patch.object(sys, "argv", argv),
    ]
    if hasattr(mod, "resolve_agent_id_from_yaml"):
        patches.append(mock.patch.object(mod, "resolve_agent_id_from_yaml", lambda b: "agent-pin"))
    if community:
        patches.append(mock.patch.object(mod, "COMMUNITY_ROOT", root / "CommunitySpace"))
    rc = None
    with contextlib.ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            try:
                rc = mod.main()
            except SystemExit as e:
                rc = e.code
    return rc, calls


def check_pin(check, name: str, mod, tmp, community: bool = False):
    """Every tool a reader registrar registers carries an explicit
    return_char_limit equal to Letta's own cap, so the cap is a Hearth choice on
    record rather than an inherited default.

    Pass community=True for the Community registrar: its main() also bootstraps
    the shared tree, so this proves the sandboxed copy was the one bootstrapped."""
    import os
    from pathlib import Path
    try:
        rc, calls = drive_registrar(mod, tmp, community=community)
    except RuntimeError as e:  # the sandbox guard fired: main() was NOT run
        check(f"{name} registrar test can be sandboxed (main() was not run without it)",
              False, str(e))
        return
    limits = [c.get("return_char_limit") for c in calls]
    check(f"{name} registrar: main() runs clean (offline, fake client) and upserts its tools",
          rc == 0 and len(calls) >= 1, f"rc={rc} upserts={len(calls)}")
    check(f"{name} registrar pins return_char_limit={LETTA_CUT} on every upsert",
          bool(calls) and all(v == LETTA_CUT for v in limits)
          and getattr(mod, "RETURN_CHAR_LIMIT", None) == LETTA_CUT,
          f"RETURN_CHAR_LIMIT={getattr(mod, 'RETURN_CHAR_LIMIT', None)} per-upsert={limits}")
    check(f"{name} registrar test stayed hermetic (nothing created in the real vault)",
          not Path("/mnt/vault/beings/wave-f-pin-check").exists(), "")
    if community:
        # The being-home check above cannot see the shared tree. Prove the
        # COMMUNITY_ROOT patch bit: the tree main() bootstrapped is the sandboxed
        # one (root, Board.md and every area), so the real shared tree was not
        # the target.
        tree = Path(os.path.realpath(tmp)) / "CommunitySpace"
        needed = ["Board.md", *getattr(mod, "SUBDIRS", ())]
        missing = [n for n in needed if not (tree / n).exists()]
        check(f"{name} registrar test: the shared tree it bootstrapped is the sandboxed "
              "one (the COMMUNITY_ROOT patch bit, so the real shared tree was never "
              "the target)", tree.is_dir() and not missing,
              f"sandbox tree exists={tree.is_dir()} missing={missing}")


def _sha(path):
    return hashlib.sha256(open(path, "rb").read()).hexdigest() if path else None


def check_reader(check, name: str, read, put, path=None, fuzz_cases: int = 120):
    """Hold ONE reader to the whole standard.

    check(label, cond, detail="")  the probe's own recorder
    read(start=0, end=0)           the real tool function, bound to one file
    put(text)                      replaces that file's content
    path                           that file, to prove it is never touched"""
    lines, long_no = long_text()
    total = len(lines)
    text = "".join(lines)
    put(text)
    before = _sha(path)
    check(f"{name} fixture: ~300,000 characters with one 60,000-character line",
          290_000 <= len(text) <= 310_000 and len(lines[long_no - 1]) == 60_001,
          f"{len(text)} chars, line {long_no} is {len(lines[long_no - 1]) - 1}")

    # 1. A whole-file read says where it stopped and where to continue.
    r = read()
    why = verify(r, lines)
    p = parse(r)
    check(f"{name} whole-file read of the long file stays under the cap, with a "
          "header that says where to continue",
          why is None and p is not None and "continue from line" in p[3]
          and p[0] == 1,
          why or f"len={len(r)} head={r[:80]!r}")
    check(f"{name} that reply is below Letta's {LETTA_CUT}-character cut",
          len(r) < LETTA_CUT, f"{len(r)} characters")
    r_big = read(1, 10_000_000)
    check(f"{name} an enormous range is cut the same way",
          verify(r_big, lines) is None, verify(r_big, lines) or "")

    # 2. The last range returns the last lines.
    tail_r = read(total - 4, total)
    exp = f"[lines {total - 4}–{total} of {total}]\n\n" + "".join(lines[-5:])
    check(f"{name} the last range returns the last lines (final sentinel included)",
          tail_r == exp and tail_r.rstrip().endswith("THE-FINAL-LINE-SENTINEL"),
          repr(tail_r[:70]))
    check(f"{name} start_line alone reaches the same last lines",
          read(total - 4) == exp, repr(read(total - 4)[:70]))

    # 3. The continuation chain covers every line.
    replies, covered, problem = chain(read, lines)
    check(f"{name} the continuation chain ends cleanly and every reply is valid",
          problem is None, problem or f"{len(replies)} replies")
    check(f"{name} the continuation chain covers every line of the file",
          covered == set(range(1, total + 1)),
          f"{len(covered)} of {total} lines")
    if replies:
        last = parse(replies[-1])
        check(f"{name} the chain's last reply holds the file's final line",
              last is not None and last[1] == total
              and replies[-1].rstrip().endswith("THE-FINAL-LINE-SENTINEL"),
              replies[-1][-60:])
    clipped = [x for x in replies if parse(x) and "only the first" in parse(x)[3]]
    check(f"{name} exactly one reply clipped, and it is the 60,000-character line",
          len(clipped) == 1 and parse(clipped[0])[0] == long_no,
          f"{len(clipped)} clipped replies")
    if clipped:
        c_lo, c_hi, _t, c_tail, c_body = parse(clipped[0])
        check(f"{name} the clipped line says how long it is and keeps its start",
          f"line {long_no} has 60000 characters" in c_tail
          and c_body.startswith("LONGLINE-START ") and len(c_body) == BODY_BUDGET
          and "continue from line" in c_tail,
          c_tail[:120])

    # 4. The over-long line asked for alone.
    r_one = read(long_no, long_no)
    p1 = parse(r_one)
    check(f"{name} the over-long line alone is clipped and says so (no continue)",
          verify(r_one, lines) is None and p1 is not None
          and "only the first" in p1[3] and "continue from line" not in p1[3],
          verify(r_one, lines) or (p1[3][:100] if p1 else r_one[:80]))

    # 5. A normal slice is exact; a range that runs into the long line stops
    #    before it and points at it.
    r_sl = read(10, 25)
    check(f"{name} an ordinary slice is exact",
          r_sl == f"[lines 10–25 of {total}]\n\n" + "".join(lines[9:25]),
          repr(r_sl[:60]))
    r_into = read(long_no - 2, long_no + 2)
    p2 = parse(r_into)
    check(f"{name} a range running into the long line stops before it and points at it",
          verify(r_into, lines) is None and p2 is not None
          and p2[1] == long_no - 1 and f"continue from line {long_no}" in p2[3],
          verify(r_into, lines) or (p2[3] if p2 else r_into[:80]))

    # 5b. Hostile arguments: negative, reversed, beyond the file, float, string, None.
    odd = [0, 1, 3, 700, 999_999, -1, 2.5, "4", "abc", None, 10 ** 12]
    odd_bad: list[str] = []
    for a_start in odd:
        for a_end in odd:
            try:
                ra = read(a_start, a_end)
            except Exception as ex:  # noqa: BLE001
                odd_bad.append(f"({a_start!r},{a_end!r}) raised {type(ex).__name__}")
                continue
            if len(ra) > CAP:
                odd_bad.append(f"({a_start!r},{a_end!r}) is {len(ra)} characters")
            elif ra.startswith("Error"):
                odd_bad.append(f"({a_start!r},{a_end!r}) said {ra[:40]!r}")
            elif parse(ra) is None:
                odd_bad.append(f"({a_start!r},{a_end!r}) has no header")
    check(f"{name} hostile arguments (negative, reversed, beyond the file, float, string, "
          "None) never error and never pass the cap", not odd_bad, "; ".join(odd_bad[:3]))

    # Everything above only READ the long file; its bytes must be untouched.
    if path:
        check(f"{name} reading never changes the file itself (clipping is in the "
              "reply, not on disk)", _sha(path) == before, "")

    # 6. Boundary files (and an empty one).
    put("")
    check(f"{name} an empty file: whole read is empty, a range says 0 lines",
          read() == "" and read(1, 5) == "[lines 0–0 of 0]\n\n",
          f"{read()!r} {read(1, 5)!r}")
    exact = "".join(f"{i:03d} " + "e" * 95 + "\n" for i in range(480))
    put(exact)
    check(f"{name} a file of exactly {CAP} characters comes back whole, no header",
          len(exact) == CAP and read() == exact, f"len={len(exact)}")
    over = exact + "z"
    put(over)
    ro = read()
    check(f"{name} one character more and the reply is headed and cut",
          verify(ro, over.splitlines(keepends=True)) is None
          and "continue from line" in parse(ro)[3], ro[:90])
    wide = "".join("日" * 100 + "\n" for _ in range(600))
    put(wide)
    wl = wide.splitlines(keepends=True)
    rw, cw, pw = chain(read, wl)
    check(f"{name} multi-byte text is counted in characters (Letta's unit), "
          "and the chain still covers it",
          pw is None and cw == set(range(1, len(wl) + 1))
          and all(len(x) <= CAP for x in rw), pw or f"{len(rw)} replies")
    check(f"{name} a multi-byte reply is nearly full in characters (a byte count "
          "would cut it at a third)",
          bool(rw) and len(rw[0]) > 40_000, f"{len(rw[0]) if rw else 0} characters")
    many = "\n" * 1_500_000
    put(many)
    ml = many.splitlines(keepends=True)
    rm1, rm2 = read(1_499_990, 1_500_000), read()
    check(f"{name} seven-digit line counts keep the header inside the cap",
          len(rm1) <= CAP and len(rm2) <= CAP and parse(rm2) is not None
          and parse(rm2)[2] == 1_500_000 and verify(rm2, ml) is None,
          f"{len(rm1)}/{len(rm2)} characters")

    # 7. Deterministic fuzz: random shapes, random in-range requests.
    rng = random.Random(20261003)
    alphabet = "abcdefghij klmnop,.;:-é日😀"
    bad: list[str] = []
    for case in range(fuzz_cases):
        n = rng.randint(1, 400)
        ls = []
        for _ in range(n):
            roll = rng.random()
            if roll < 0.02:
                width = rng.randint(CAP - 600, 70_000)
            elif roll < 0.10:
                width = rng.randint(1_000, 6_000)
            else:
                width = rng.randint(0, 200)
            ls.append("".join(rng.choice(alphabet) for _ in range(width)) + "\n")
        put("".join(ls))
        for _ in range(4):
            s = rng.randint(1, n)
            e = rng.randint(s, n)
            r = read(s, e)
            if parse(r) is None:
                bad.append(f"case {case} ({s},{e}): no header")
                continue
            why = verify(r, ls)
            if why:
                bad.append(f"case {case} ({s},{e}): {why}")
                continue
            lo, hi, _t, tail, _b = parse(r)
            if lo != s:
                bad.append(f"case {case} ({s},{e}): started at {lo}")
            elif "continue from line" not in tail and "only the first" not in tail \
                    and hi != e:
                bad.append(f"case {case} ({s},{e}): stopped at {hi} with no pointer")
    check(f"{name} fuzz: {fuzz_cases} random files x4 requests, every reply under "
          "the cap, exact, and any early stop carries a pointer",
          not bad, "; ".join(bad[:3]))
