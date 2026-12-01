#!/usr/bin/env python3
"""Hearth Hands v1.1 — Layer 1 proof: Chamber content re-ownership + recursive
probe-teardown drain (THROWAWAY).

Part A: render the upgraded chamber tools against a temp base and confirm the
re-own/chmod path runs on create — dirs end setgid+group-write (0o2775), files
0o664 (modes applied where permitted; the chown/chmod is wrapped so it is
crash-safe and a harmless no-op when run as non-root).

Part B: drive probe_lifecycle._drain_chamber_recursive on a temp core-owned
Chamber — it archives a NESTED tree into the artifact dir and removes it, and
still REFUSES a symlink that escapes the room.
"""
from __future__ import annotations

import inspect
import os
import stat
import sys
import tempfile
import textwrap
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off
import register_chamber_tools as C  # noqa: E402
import probe_lifecycle as PL  # noqa: E402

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


def mode(p: Path) -> int:
    return stat.S_IMODE(os.stat(p).st_mode)


def main() -> int:
    # ===== Part A: re-own/chmod on create =====
    print("[A] re-own + chmod applied on create (dirs 0o2775 setgid, files 0o664)")
    with tempfile.TemporaryDirectory() as td:
        base = Path(td) / "Chamber"
        base.mkdir()
        base_owner = (os.stat(base).st_uid, os.stat(base).st_gid)
        write = render(C.chamber_write, base)
        mkdir = render(C.chamber_mkdir, base)
        move = render(C.chamber_move, base)

        ok("nested write succeeds", write("proj/src/a.py", "print(1)\n").startswith("wrote "))
        f = base / "proj" / "src" / "a.py"
        ok("created file mode == 0o664", mode(f) == 0o664, oct(mode(f)))
        ok("created dir mode == 0o2775 (setgid+group-write)",
           mode(base / "proj") == 0o2775 and mode(base / "proj/src") == 0o2775,
           f"{oct(mode(base/'proj'))}, {oct(mode(base/'proj/src'))}")
        ok("setgid bit set on created dir", bool(os.stat(base / "proj").st_mode & stat.S_ISGID))
        ok("created content owned by Chamber base owner",
           (os.stat(f).st_uid, os.stat(f).st_gid) == base_owner)

        ok("mkdir nested sets 0o2775", mkdir("d1/d2") == "created directory d1/d2"
           and mode(base / "d1") == 0o2775 and mode(base / "d1/d2") == 0o2775)

        ok("move dir keeps content manageable (0o2775 / 0o664)",
           move("proj", "lib") == "moved proj -> lib"
           and mode(base / "lib") == 0o2775 and mode(base / "lib/src/a.py") == 0o664,
           f"{oct(mode(base/'lib'))}, {oct(mode(base/'lib/src/a.py'))}")

        # crash-safety: the whole re-own is wrapped — a write still succeeds and
        # returns normally even if chown/chmod could not be applied. We can at
        # least confirm a second (idempotent) write self-heals modes, no raise.
        # lib/src/a.py exists (proj was moved to lib above) -> overwrite path
        ok("idempotent re-write self-heals, no crash",
           write("lib/src/a.py", "print(2)\n").startswith("replaced ")
           and mode(base / "lib/src/a.py") == 0o664)

    # ===== Part B: recursive teardown drain =====
    print("\n[B] _drain_chamber_recursive archives a nested tree + refuses escape")
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        chamber = root / "beings" / "p1" / "Chamber"
        chamber.mkdir(parents=True)
        (chamber / "proj" / "src").mkdir(parents=True)
        (chamber / "proj" / "src" / "main.py").write_text("nested content\n")
        (chamber / "top.txt").write_text("top\n")
        artifact = root / "probes" / "p1"
        artifact.mkdir(parents=True)

        PL._drain_chamber_recursive(chamber, artifact)
        ok("nested tree archived to artifact/Chamber",
           (artifact / "Chamber" / "proj" / "src" / "main.py").read_text() == "nested content\n"
           if (artifact / "Chamber" / "proj" / "src" / "main.py").exists() else False)
        ok("source Chamber removed after archive", not chamber.exists())

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        chamber = root / "beings" / "p2" / "Chamber"
        chamber.mkdir(parents=True)
        secret = root / "OUTSIDE.txt"
        secret.write_text("secret\n")
        os.symlink(str(secret), str(chamber / "escape_link"))   # escapes the room
        artifact = root / "probes" / "p2"
        artifact.mkdir(parents=True)
        refused = False
        try:
            PL._drain_chamber_recursive(chamber, artifact)
        except SystemExit:
            refused = True
        ok("escaping symlink in Chamber -> drain REFUSES (die)", refused)
        ok("Chamber left intact on refusal (not archived)",
           chamber.exists() and not (artifact / "Chamber").exists())

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        artifact = root / "probes" / "p3"
        artifact.mkdir(parents=True)
        missing = False
        try:
            PL._drain_chamber_recursive(root / "beings" / "p3" / "Chamber", artifact)
            missing = True   # silent skip, no raise
        except SystemExit:
            missing = False
        ok("missing Chamber dir -> silent skip (no error)", missing)

    print("\n" + "=" * 56)
    print(f"LAYER 1 RESULT: {len(PASS)} PASS, {len(FAILS)} FAIL")
    for f in FAILS:
        print("   FAILED:", f)
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
