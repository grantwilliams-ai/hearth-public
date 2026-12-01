#!/usr/bin/env python3
"""Probe — a hermetic file cannot touch the live house, however it is started.

Hermetic: no Letta, no network, no vault. Every child process this probe
starts runs a few lines it wrote into its own temp folder, and everything a
child is aimed at is a FAKE house in that temp folder — the fence through
hermetic_guard.fence_also, the refusal of a preset value through a copy of the
guard whose root is moved there. Proving that the guard holds never hands a
child a real path under /mnt/vault, so a broken guard could not turn this
probe into the leak it is here to prevent.

The defect this pins (closure audit 2026-10-09, "Standalone probe isolation"):
`scripts/run_offline_tests.py` gives each file a private turn store, warnings
folder and temp folder, but a file run by itself fell back to the live
defaults. Standalone runs of scripts/test_orchestra_caps.py and
scripts/test_day_runtime.py wrote synthetic receipts into the live turn store;
a move-in probe wrote a 24-count file into the live warnings folder.

  A  THE STANDING CHECK — every file in SAFE_OFFLINE_TESTS, and every
     probes/probe_*_units.py, imports probes/fixtures/hermetic_guard.py at
     module level BEFORE anything else of the Hearth: only the docstring,
     `from __future__`, imports of non-Hearth modules and `sys.path` lines may
     come first. (`server` and `probe_lifecycle` resolve the turn store when
     they are imported, so a later guard would be too late.) The checker is
     itself checked against small wrong files.
  B  PRIVATE DEFAULTS — unset variables (the runner's three, and the warm-state
     folder a teardown sweeps) are pointed into one private folder outside the
     checkout, which is gone when the process ends; values that are already
     set are left alone and then nothing is created; a value that points into
     the live house is refused before the file runs; a file that ENDS with one
     of them unset fails (the "set it for one case, then pop it" defect).
  C  THE FENCE — under a fenced tree the process cannot create, change, remove,
     open for writing, open as a database, read or list; an exempt subtree and
     one explicitly allowed file still work; a check for existence still
     answers; a refusal the code swallowed still fails the file (exit 97). A
     folder is accepted as a harness's own synthetic stand-in only on a marker
     file planted in it beforehand, which a fenced process cannot plant.
  D  PATH SEMANTICS — symlinks followed by .., preset paths and directory
     descriptors cannot escape the fence; scratch symlinks can be unlinked
     or renamed without dereferencing their targets.

Run:
    python probes/probe_hermetic_guard_units.py
"""
from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
FIXTURES = REPO / "probes" / "fixtures"
RUNNER = REPO / "scripts" / "run_offline_tests.py"
GUARD = "hermetic_guard"
THE_TWO_LINES = (
    'sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))\n'
    "import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off")

_fails = 0


def check(label: str, cond: bool, detail: str = "") -> None:
    global _fails
    if not cond:
        _fails += 1
    print(f"  {'PASS' if cond else 'FAIL'}  {label}" + (f"  — {detail}" if detail and not cond else ""))


# ── A: the standing check ───────────────────────────────────────────────────
def hearth_modules(repo: Path) -> set[str]:
    """Every module name the checkout itself provides (the modules that can
    resolve a live path are among them; the rule does not try to tell which)."""
    names: set[str] = set()
    for sub in ("", "scripts", "ops", "transporter", "probes", "probes/fixtures"):
        if sub:
            names.add(sub.split("/")[0])
        names.update(p.stem for p in (repo / sub).glob("*.py"))
    return names


def hermetic_files(repo: Path) -> list[str]:
    """SAFE_OFFLINE_TESTS (read from the runner's source, not imported) plus
    every unit probe on disk, registered or not."""
    safe: list[str] = []
    for node in ast.parse(RUNNER.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "SAFE_OFFLINE_TESTS" for t in node.targets):
            safe = [e.value for e in node.value.elts]
    units = sorted(str(p.relative_to(repo)) for p in (repo / "probes").glob("probe_*_units.py"))
    return safe + [u for u in units if u not in safe]


def _is_sys_path_line(node: ast.stmt) -> bool:
    if not (isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)):
        return False
    f = node.value.func
    return (isinstance(f, ast.Attribute) and f.attr in ("append", "insert")
            and isinstance(f.value, ast.Attribute) and f.value.attr == "path"
            and isinstance(f.value.value, ast.Name) and f.value.value.id == "sys")


def _import_roots(node: ast.stmt) -> set[str]:
    if isinstance(node, ast.ImportFrom):
        return {(node.module or "").split(".")[0]} if node.level == 0 else {"."}
    if isinstance(node, ast.Import):
        return {a.name.split(".")[0] for a in node.names}
    return set()


def guard_problem(source: str, hearth: set[str]) -> str | None:
    """None when the file imports the guard before anything else of the Hearth;
    otherwise one plain sentence saying what comes first."""
    try:
        body = ast.parse(source).body
    except SyntaxError as e:
        return f"does not parse (line {e.lineno})"
    for i, node in enumerate(body):
        if i == 0 and isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) \
                and isinstance(node.value.value, str):
            continue                                        # the docstring
        if isinstance(node, ast.ImportFrom) and node.module == "__future__":
            continue
        roots = _import_roots(node)
        if GUARD in roots:
            return None if roots == {GUARD} else \
                f"line {node.lineno}: import {GUARD} on a line of its own"
        later = next((n.lineno for n in body[i:] if GUARD in _import_roots(n)), None)
        tail = (f"`import {GUARD}` only comes on line {later}" if later
                else f"the file never imports {GUARD} at module level")
        if roots:
            mine = sorted(roots & (hearth | {"."}))
            if mine:
                return f"line {node.lineno} imports {mine[0]} first; {tail}"
            continue                                        # a non-Hearth import
        if _is_sys_path_line(node):
            continue
        return f"line {node.lineno} runs code first; {tail}"
    return f"the file never imports {GUARD} at module level"


def section_a() -> None:
    print("A — every hermetic file imports the guard first")
    hearth = hearth_modules(REPO)
    files = hermetic_files(REPO)
    check("A1 the registry was read and the unit probes were found",
          len(files) >= 100 and "probes/probe_hermetic_guard_units.py" in files,
          f"{len(files)} files")
    missing = [f for f in files if not (REPO / f).is_file()]
    check("A2 every registered file exists", not missing, f"missing={missing}")
    bad = []
    for f in files:
        if f in missing:
            continue
        why = guard_problem((REPO / f).read_text(encoding="utf-8"), hearth)
        if why:
            bad.append((f, why))
    for f, why in bad:
        print(f"        {f}: {why}")
    check(f"A3 all {len(files)} hermetic files import the guard before any Hearth module",
          not bad,
          f"{len(bad)} file(s) do not. After the file's standard-library imports "
          f"(it needs `import sys` and `from pathlib import Path`), add:\n{THE_TWO_LINES}")
    named = {f: why for f, why in bad}
    check("A4 the two files that wrote to the live turn store are guarded",
          not any(f in named for f in ("scripts/test_orchestra_caps.py",
                                       "scripts/test_day_runtime.py")),
          "; ".join(f"{f}: {named[f]}" for f in ("scripts/test_orchestra_caps.py",
                                                 "scripts/test_day_runtime.py")
                    if f in named))
    guard_src = (FIXTURES / "hermetic_guard.py").read_text(encoding="utf-8")
    imported = set()
    for node in ast.walk(ast.parse(guard_src)):
        if isinstance(node, ast.Import):
            imported.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add((node.module or "").split(".")[0])
    check("A5 the guard itself imports nothing of the Hearth",
          not (imported & hearth), f"{sorted(imported & hearth)}")

    # The checker, checked: each wrong shape is named; the right shapes pass.
    hearth_x = {"server", "turn_lease", "hermetic_env", GUARD}
    head = "import sys\nfrom pathlib import Path\n"
    good = head + "sys.path.append('x')\nimport hermetic_guard\nimport server\n"
    cases = [
        ("a correct header", good, None),
        ("a docstring, __future__ and a third-party import first",
         '"""doc"""\nfrom __future__ import annotations\n' + head + "import yaml\n"
         "sys.path.insert(0, 'x')\nimport hermetic_guard  # noqa\nimport server\n", None),
        ("no guard at all", head + "import server\n",
         "line 3 imports server first; the file never imports"),
        ("the guard after a Hearth import",
         head + "import turn_lease\nimport hermetic_guard\n",
         "line 3 imports turn_lease first; `import hermetic_guard` only comes on line 4"),
        ("a Hearth fixture before the guard",
         head + "from hermetic_env import synthetic_env_files\nimport hermetic_guard\n",
         "imports hermetic_env first"),
        ("the guard inside a try block",
         head + "try:\n    import hermetic_guard\nexcept ImportError:\n    pass\nimport server\n",
         "line 3 runs code first; the file never imports"),
        ("a Hearth import inside a with block first",
         head + "with open('x'):\n    import server\nimport hermetic_guard\n",
         "line 3 runs code first; `import hermetic_guard` only comes on line 5"),
        ("a loader call before the guard",
         head + "import importlib\nm = importlib.import_module('server')\nimport hermetic_guard\n",
         "line 4 runs code first"),
        ("the guard only inside a function",
         head + "def f():\n    import hermetic_guard\nimport server\n",
         "line 3 runs code first; the file never imports"),
        ("the guard sharing its line with a Hearth module",
         head + "import hermetic_guard, server\n", "on a line of its own"),
        ("a file with no Hearth import and no guard", head + "print('x')\n",
         "line 3 runs code first; the file never imports"),
        ("an empty file", "", "never imports"),
    ]
    wrong = []
    for name, src, want in cases:
        got = guard_problem(src, hearth_x)
        if (want is None) != (got is None) or (want and want not in (got or "")):
            wrong.append(f"{name}: got {got!r}")
    check(f"A6 the checker names each of {sum(1 for c in cases if c[2])} wrong headers and "
          f"passes the {sum(1 for c in cases if not c[2])} right ones", not wrong, "; ".join(wrong))

    # Package imports execute the same modules as the short imports above.
    # Use the real inventory so omitting its package roots cannot hide them.
    packages = ["import scripts.turn_lease", "from scripts import turn_lease",
                "import probes.fixtures.hermetic_env", "from ops import warm_state",
                "import transporter.transporter_router"]
    missed = [line for line in packages
              if guard_problem(head + line + "\nimport hermetic_guard\n", hearth) is None]
    check("A7 package imports of Hearth modules also require the guard first",
          not missed, f"unchecked imports={missed}")


# ── B and C: the guard in a child process ───────────────────────────────────
_CHILD_HEAD = (
    "import json, os, sqlite3, sys\n"
    "from pathlib import Path\n"
    f"sys.path.append({str(FIXTURES)!r})\n"
    "import hermetic_guard as g\n")

# The same guard with its live root moved to $FAKE_HOUSE (a folder in this probe's tmp):
# the one line that names /mnt/vault is rewritten before the source is run. Used where
# the thing under test happens AT import (a preset value inside the house), so that the
# case can be made without ever handing a child a real live path.
_RELOCATED_HEAD = (
    "import json, os, sqlite3, sys, types\n"
    "from pathlib import Path\n"
    f"_file = {str(FIXTURES / 'hermetic_guard.py')!r}\n"
    "_src = Path(_file).read_text(encoding='utf-8')\n"
    "_line = 'LIVE_ROOT = Path(\"/mnt/vault\")'\n"
    "assert _src.count(_line) == 1, 'the guard no longer names its root on one line'\n"
    "_src = _src.replace(_line, 'LIVE_ROOT = Path(' + repr(os.environ['FAKE_HOUSE']) + ')')\n"
    "g = types.ModuleType('hermetic_guard')\n"
    "g.__file__ = _file\n"
    "sys.modules['hermetic_guard'] = g\n"
    "exec(compile(_src, _file, 'exec'), g.__dict__)\n")


def run_child(body: str, tmp: Path, env_set: dict[str, str], unset=(),
              head: str = _CHILD_HEAD) -> subprocess.CompletedProcess:
    script = tmp / f"child_{len(list(tmp.glob('child_*.py')))}.py"
    script.write_text(head + body, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k not in unset}
    env.update(env_set)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return subprocess.run([sys.executable, str(script)], env=env, cwd=str(tmp),
                          capture_output=True, text=True, timeout=120)


def last_json(proc: subprocess.CompletedProcess) -> dict:
    for line in reversed(proc.stdout.strip().splitlines()):
        if line.startswith("{"):
            return json.loads(line)
    return {}


_PRINT_ENV = ("print(json.dumps({k: os.environ.get(k) "
              "for k in g.ISOLATION_VARS + (g.WARM_STATE_VAR,)} | "
              "{'private': str(g.PRIVATE_DIR) if g.PRIVATE_DIR else None, "
              "'gettempdir': __import__('tempfile').gettempdir()}))\n")


def section_b(tmp: Path) -> None:
    print("B — private defaults")
    troot = tmp / "temp-root"
    troot.mkdir()
    three = hermetic_guard.ISOLATION_VARS
    warm = hermetic_guard.WARM_STATE_VAR
    # B1 nothing set: TEMP names the temp root, so the private folder lands in this probe's tmp
    p = run_child(_PRINT_ENV, tmp, {"TEMP": str(troot)}, unset=three + (warm, "TMP"))
    got = last_json(p)
    private = got.get("private") or ""
    inside = all((got.get(v) or "").startswith(private + "/") for v in three + (warm,)) \
        and bool(private)
    check("B1 with nothing set, the three variables and the warm folder point into ONE "
          "private folder",
          p.returncode == 0 and inside and Path(private).parent == troot.resolve(),
          f"rc={p.returncode} got={got} err={p.stderr[-200:]}")
    check("B2 …the temp folder Python hands out is inside it too",
          (got.get("gettempdir") or "").startswith(private + "/") and bool(private), f"{got}")
    check("B3 …it is outside the checkout and outside the live house",
          bool(private) and REPO not in Path(private).parents
          and not hermetic_guard.is_live(private), private)
    check("B4 …and it is gone when the process ends (nothing left in the temp root)",
          list(troot.iterdir()) == [], f"{[x.name for x in troot.iterdir()]}")

    # B5 all three set (the offline runner's case): untouched, nothing created
    preset = {"HEARTH_TURN_STORE": str(tmp / "set" / "turns.sqlite3"),
              "HEARTH_WARNINGS_DIR": str(tmp / "set" / "warnings"),
              "TMPDIR": str(troot)}
    p = run_child(_PRINT_ENV, tmp, preset, unset=(warm,))
    got = last_json(p)
    check("B5 values that are already set are left exactly as they are",
          p.returncode == 0 and all(got.get(k) == v for k, v in preset.items())
          and got.get("private") is None, f"rc={p.returncode} got={got}")
    check("B6 …the warm folder (the runner sets none) is named under the given TMPDIR, "
          "and nothing at all is created",
          (got.get(warm) or "").startswith(str(troot.resolve()) + "/")
          and list(troot.iterdir()) == [] and not (tmp / "set").exists(),
          f"warm={got.get(warm)} left={[x.name for x in troot.iterdir()]}")
    kept_warm = str(tmp / "set" / "warm")
    p = run_child(_PRINT_ENV, tmp, {**preset, warm: kept_warm})
    check("B6b a warm folder that is already set is left as it is",
          p.returncode == 0 and last_json(p).get(warm) == kept_warm, f"{last_json(p)}")
    stamp = troot.stat().st_mtime_ns
    p = run_child("print(json.dumps({'looked': __import__('tempfile').tempdir is not None}))\n",
                  tmp, preset, unset=(warm,))
    check("B6c …and the guard does not even look for a temp folder then (Python tests one "
          "by creating a file in it)",
          p.returncode == 0 and last_json(p).get("looked") is False
          and troot.stat().st_mtime_ns == stamp, f"{last_json(p)} err={p.stderr[-200:]}")

    # B7 one missing: only that one is filled in
    partial = {"HEARTH_TURN_STORE": preset["HEARTH_TURN_STORE"], "TMPDIR": str(troot)}
    p = run_child(_PRINT_ENV, tmp, partial, unset=("HEARTH_WARNINGS_DIR", warm))
    got = last_json(p)
    check("B7 with one variable missing, only that one is filled in (under the given TMPDIR)",
          p.returncode == 0 and got.get("HEARTH_TURN_STORE") == partial["HEARTH_TURN_STORE"]
          and got.get("TMPDIR") == str(troot)
          and (got.get("HEARTH_WARNINGS_DIR") or "").startswith(str(troot.resolve()) + "/"),
          f"rc={p.returncode} got={got}")

    # B8 a preset value in the live house is refused before the file runs. The children run
    # the guard with its root moved to a fake house in tmp (_RELOCATED_HEAD), so no child is
    # ever handed a real live path: were the refusal to break, the worst a child could do is
    # leave a file in this probe's own temp folder — and B8b would see it.
    house = tmp / "fake-house-b8"
    for sub in ("orchestra/warnings", "services/hearth-state/warm", "work/tmp-here"):
        (house / sub).mkdir(parents=True)
    for var in three + (warm,):
        inside = {"HEARTH_TURN_STORE": house / "services" / "hearth-state" / "turns.sqlite3",
                  warm: house / "services" / "hearth-state" / "warm"}.get(
                      var, house / "orchestra" / "warnings")
        p = run_child("print('RAN')\n", tmp, {**preset, var: str(inside),
                                               "FAKE_HOUSE": str(house)}, head=_RELOCATED_HEAD)
        check(f"B8 {var} set to a path in the house -> refused (exit 96), the file never runs",
              p.returncode == hermetic_guard.EXIT_REFUSED and "RAN" not in p.stdout
              and var in p.stderr, f"rc={p.returncode} out={p.stdout!r} err={p.stderr[-200:]}")
    # …also when it is the ONLY variable set (the others are not yet defaulted): still the
    # refusal's own exit code and message, not the "unset at exit" one.
    p = run_child("print('RAN')\n", tmp,
                  {"HEARTH_WARNINGS_DIR": str(house / "orchestra" / "warnings"),
                   "TEMP": str(troot), "FAKE_HOUSE": str(house)},
                  unset=("HEARTH_TURN_STORE", "TMPDIR", warm, "TMP"), head=_RELOCATED_HEAD)
    check("B8a …refused the same way when it is the only variable set",
          p.returncode == hermetic_guard.EXIT_REFUSED and "RAN" not in p.stdout
          and "HEARTH_WARNINGS_DIR" in p.stderr and "did not put it back" not in p.stderr,
          f"rc={p.returncode} err={p.stderr[-300:]}")
    # B8c the guard's own search for a temp folder is fenced as well. TEMP is not one of
    # the guarded variables, and Python tests a temp folder by creating a file in it: the
    # fence has to be up before that. (A folder's change time moves when a file is made.)
    watched = house / "orchestra" / "warnings"
    stamp = watched.stat().st_mtime_ns
    p = run_child("print('RAN')\n", tmp,
                  {"TEMP": str(watched), "TMP": str(troot), "FAKE_HOUSE": str(house)},
                  unset=three + (warm,), head=_RELOCATED_HEAD)
    check("B8c a temp folder inside the house is refused BEFORE it is tested by writing "
          "(and the attempt fails the file)",
          watched.stat().st_mtime_ns == stamp and list(watched.iterdir()) == []
          and p.returncode == hermetic_guard.EXIT_TOUCHED and "REFUSED a WRITE" in p.stderr
          and list(troot.iterdir()) == [],
          f"rc={p.returncode} touched={watched.stat().st_mtime_ns != stamp} "
          f"err={p.stderr[-200:]}")

    p = run_child("print('RAN')\n", tmp, {**preset, "FAKE_HOUSE": str(house),
                                           "TMPDIR": str(house / "work" / "tmp-here")},
                  head=_RELOCATED_HEAD)
    check("B8b nothing was created in the fake house by any refused child, and a value in "
          "its exempt work area is accepted",
          sorted(str(x.relative_to(house)) for x in house.rglob("*") if x.is_file()) == []
          and p.returncode == 0 and "RAN" in p.stdout,
          f"rc={p.returncode} files={[str(x.relative_to(house)) for x in house.rglob('*') if x.is_file()]} "
          f"err={p.stderr[-200:]}")

    # B9 kept on request
    p = run_child(_PRINT_ENV, tmp, {"TEMP": str(troot), "HEARTH_HERMETIC_KEEP": "1"},
                  unset=three + (warm, "TMP"))
    kept = last_json(p).get("private") or ""
    check("B9 HEARTH_HERMETIC_KEEP=1 keeps the private folder and says where it is",
          p.returncode == 0 and bool(kept) and Path(kept).is_dir() and kept in p.stderr,
          f"rc={p.returncode} kept={kept!r}")

    # B10 "set it for one case, then pop it" (INSTRUMENTS-07): unset means the live folder
    p = run_child("os.environ['HEARTH_WARNINGS_DIR'] = sys.argv[0] + '.w'\n"
                  "os.environ.pop('HEARTH_WARNINGS_DIR', None)\nprint('done')\n", tmp, preset)
    check("B10 a file that ends with a variable unset FAILS (exit 97) and is told which one",
          p.returncode == hermetic_guard.EXIT_TOUCHED and "done" in p.stdout
          and "unset HEARTH_WARNINGS_DIR" in p.stderr,
          f"rc={p.returncode} err={p.stderr[-200:]}")
    p = run_child("old = os.environ['HEARTH_WARNINGS_DIR']\n"
                  "os.environ.pop('HEARTH_WARNINGS_DIR', None)\n"
                  "os.environ['HEARTH_WARNINGS_DIR'] = old\nprint('done')\n", tmp, preset)
    check("B11 …a file that puts the value back passes",
          p.returncode == 0 and "done" in p.stdout, f"rc={p.returncode} err={p.stderr[-200:]}")


_FENCE_BODY = r"""
fake = Path(sys.argv[1])                      # a stand-in "live house" in this probe's tmp
g.fence_also(fake, exempt=fake / "work")
out = {}

def refused(name, fn):
    seen = len(g.violations())
    try:
        got = fn()
    except g.LiveHouseTouched:
        out[name] = "refused"
    except Exception as e:
        out[name] = f"other:{type(e).__name__}"
    else:
        # Library code may swallow the refusal (pathlib's glob does): it is still
        # refused if it was recorded and the caller was handed nothing.
        out[name] = "refused" if len(g.violations()) > seen and not got else "ALLOWED"

target = fake / "orchestra" / "leases" / "x.lease"
kept = fake / "orchestra" / "state.json"
refused("open for writing", lambda: open(target, "w"))
refused("open for append", lambda: open(kept, "a"))
refused("os.open O_CREAT", lambda: os.open(str(target), os.O_RDWR | os.O_CREAT, 0o664))
refused("mkdir", lambda: (fake / "orchestra" / "new").mkdir())
refused("makedirs", lambda: os.makedirs(fake / "beings" / "a" / "b"))
refused("write_text", lambda: (fake / "orchestra" / "w.json").write_text("{}"))
refused("rename into", lambda: os.replace(sys.argv[2], str(fake / "orchestra" / "moved")))
refused("rename out of", lambda: os.replace(str(kept), sys.argv[2] + ".out"))
refused("remove", lambda: kept.unlink())
refused("rmtree", lambda: __import__("shutil").rmtree(fake / "orchestra"))
refused("symlink into", lambda: os.symlink(sys.argv[2], str(fake / "orchestra" / "ln")))
refused("touch", lambda: kept.touch())
refused("chmod", lambda: os.chmod(str(kept), 0o600))
refused("database", lambda: sqlite3.connect(str(fake / "services" / "turns.sqlite3")))
refused("database uri read-only",
        lambda: sqlite3.connect((fake / "services" / "turns.sqlite3").as_uri() + "?mode=ro", uri=True))
refused("read a file", lambda: kept.read_text())
refused("list a folder", lambda: os.listdir(fake / "orchestra"))
refused("iterdir", lambda: list((fake / "beings").iterdir()))
refused("glob", lambda: list((fake / "beings").glob("*.yaml")))
refused("walk", lambda: list(os.walk(str(fake / "beings"))))
refused("dot-dot from the exempt tree",
        lambda: open(str(fake / "work" / ".." / "orchestra" / "dd.json"), "w"))
refused("dot-dot from the exempt tree, reading",
        lambda: open(str(fake / "work" / ".." / "orchestra" / "state.json")).read())
refused("write through a symlink", lambda: open(os.path.join(sys.argv[3], "x.json"), "w"))
os.chdir(str(fake / "work"))
refused("relative path out of the exempt tree", lambda: open("../orchestra/rel.json", "w"))
refused("relative path out of the exempt tree, reading",
        lambda: open("../orchestra/state.json").read())

# what must still work
refused("exempt: write", lambda: (fake / "work" / "ok.txt").write_text("ok"))
refused("exempt: list", lambda: os.listdir(fake / "work"))
refused("elsewhere: write", lambda: Path(sys.argv[2] + ".free").write_text("ok"))
out["exists still answers"] = bool(kept.exists() and kept.is_file()
                                   and not target.exists() and (fake / "beings").is_dir())
g.allow_live_read(fake / "orchestra" / "prices.json")
refused("allowed file: read", lambda: (fake / "orchestra" / "prices.json").read_text())
refused("allowed file: write", lambda: (fake / "orchestra" / "prices.json").write_text("x"))
refused("allowed file's folder: list", lambda: os.listdir(fake / "orchestra"))
out["recorded"] = len(g.violations())
print(json.dumps(out))
"""


def section_c(tmp: Path) -> None:
    print("C — the fence")
    fake = tmp / "fake-house"
    for d in ("orchestra/leases", "beings", "services", "work"):
        (fake / d).mkdir(parents=True)
    (fake / "orchestra" / "state.json").write_text('{"k": 1}', encoding="utf-8")
    (fake / "orchestra" / "prices.json").write_text('{"p": 1}', encoding="utf-8")
    (fake / "beings" / "a.yaml").write_text("x: 1\n", encoding="utf-8")
    outside = tmp / "outside.txt"
    outside.write_text("outside", encoding="utf-8")
    link_dir = tmp / "link-to-orchestra"
    os.symlink(fake / "orchestra", link_dir)

    def tree() -> list[str]:
        return sorted(str(p.relative_to(fake)) for p in fake.rglob("*"))

    before = tree()
    script = tmp / "fence_child.py"
    script.write_text(_CHILD_HEAD + _FENCE_BODY, encoding="utf-8")
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    p = subprocess.run([sys.executable, str(script), str(fake), str(outside), str(link_dir)],
                       env=env, cwd=str(tmp), capture_output=True, text=True, timeout=120)
    out = last_json(p)
    must_refuse = [k for k in out if k not in ("exists still answers", "recorded")
                   and not k.startswith(("exempt:", "elsewhere:", "allowed file: read"))]
    not_refused = {k: out[k] for k in must_refuse if out[k] != "refused"}
    check(f"C1 all {len(must_refuse)} ways of writing, opening a database, reading and "
          "listing under the fenced tree are refused",
          len(must_refuse) >= 27 and not not_refused,
          f"{not_refused or out} err={p.stderr[-300:]}")
    after = tree()
    check("C2 the fenced tree is byte-for-byte as it was (only the exempt file is new)",
          after == sorted(before + ["work/ok.txt"])
          and (fake / "orchestra" / "state.json").read_text(encoding="utf-8") == '{"k": 1}'
          and (fake / "orchestra" / "prices.json").read_text(encoding="utf-8") == '{"p": 1}',
          f"new={sorted(set(after) - set(before))} gone={sorted(set(before) - set(after))}")
    check("C3 the exempt subtree and paths elsewhere still work",
          out.get("exempt: write") == "ALLOWED" and out.get("exempt: list") == "ALLOWED"
          and out.get("elsewhere: write") == "ALLOWED", f"{out}")
    check("C4 a check for existence still answers (the containment asserts rely on it)",
          out.get("exists still answers") is True, f"{out.get('exists still answers')}")
    check("C5 an allowed file can be read — and still not written, nor its folder listed",
          out.get("allowed file: read") == "ALLOWED" and out.get("allowed file: write") == "refused"
          and out.get("allowed file's folder: list") == "refused", f"{out}")
    check("C6 every refusal was recorded and the file therefore FAILS (exit 97), although "
          "each one was caught",
          p.returncode == hermetic_guard.EXIT_TOUCHED
          and (out.get("recorded") or 0) >= len(must_refuse)
          and "reached for the live house" in p.stderr,
          f"rc={p.returncode} recorded={out.get('recorded')} want>={len(must_refuse)}")

    # C7 the Hearth's own fail-soft shape: except Exception: pass, then a clean exit
    body = ("fake = Path(sys.argv[1])\ng.fence_also(fake, exempt=fake / 'work')\n"
            "try:\n    (fake / 'orchestra' / 'soft.json').write_text('{}')\n"
            "except Exception:\n    pass\nprint('carried on')\nraise SystemExit(0)\n")
    script2 = tmp / "soft_child.py"
    script2.write_text(_CHILD_HEAD + body, encoding="utf-8")
    p2 = subprocess.run([sys.executable, str(script2), str(fake)], env=env, cwd=str(tmp),
                        capture_output=True, text=True, timeout=120)
    check("C7 a refusal swallowed by `except Exception` still fails the file, and names the path",
          p2.returncode == hermetic_guard.EXIT_TOUCHED and "carried on" in p2.stdout
          and "soft.json" in p2.stderr and not (fake / "orchestra" / "soft.json").exists(),
          f"rc={p2.returncode} err={p2.stderr[-200:]}")

    # C8 a clean child is untouched by the fence
    p3 = run_child("Path(sys.argv[0]).read_text(); print('fine')\n", tmp, {})
    check("C8 a file that never reaches for a fenced tree exits 0",
          p3.returncode == 0 and "fine" in p3.stdout, f"rc={p3.returncode} err={p3.stderr[-200:]}")

    # C9 the real house is fenced by the same list the fake tree joined (classification only)
    live = ["/mnt/vault/orchestra/warnings/x.json", "/mnt/vault/orchestra/leases/a.lease",
            "/mnt/vault/services/hearth-state/turns.sqlite3", "/mnt/vault/beings/a/Memory/j.md",
            "/mnt/vault/hearth_settings/standing_notes.json", "/mnt/vault",
            "/mnt/vault/work/../orchestra/program.json", "/mnt/vault/some-new-folder/x"]
    free = ["/mnt/vault/work/hearth-dev/server.py", "/mnt/vault/work", "/tmp/x", str(REPO / "a"),
            "/mnt/vault-other/x", "/mnt/vaultish"]
    check("C9 the real fence: everything under /mnt/vault is the house, except /mnt/vault/work",
          all(hermetic_guard.is_live(x) for x in live)
          and not any(hermetic_guard.is_live(x) for x in free)
          and any(root == "/mnt/vault" and "/mnt/vault/work" in not_house
                  for root, not_house in hermetic_guard._fenced),
          f"live={[x for x in live if not hermetic_guard.is_live(x)]} "
          f"free={[x for x in free if hermetic_guard.is_live(x)]}")

    # C10 a harness that re-runs itself inside its own mount namespace, with a folder it
    # made mounted where a house folder would be. It planted a marker there beforehand;
    # that marker is the proof. (Here the "mounted" folder is simply a folder of the fake
    # house that this unfenced parent prepared, marker and all.)
    mark = ".planted-by-the-harness"
    for name in ("synth", "real", "linkmark", "second"):
        (fake / f"beings-{name}").mkdir()
    (fake / "beings-synth" / mark).write_text("synthetic\n", encoding="utf-8")
    (fake / "beings-second" / mark).write_text("synthetic\n", encoding="utf-8")
    (fake / "beings-synth" / "sub").mkdir()
    (fake / "beings-synth" / "sub" / mark).write_text("synthetic\n", encoding="utf-8")
    os.symlink(outside, fake / "beings-linkmark" / mark)
    body = f"""
fake = Path(sys.argv[1]); mark = {mark!r}
g.fence_also(fake, exempt=fake / "work")
out = {{}}

def claim(name, path, marker):
    try:
        g.accept_synthetic_tree(path, marker)
        out[name] = "accepted"
    except g.LiveHouseTouched:
        out[name] = "refused"

def write(name, path):
    try:
        path.write_text("x")
        out[name] = "ALLOWED"
    except g.LiveHouseTouched:
        out[name] = "refused"

claim("no marker", fake / "beings-real", mark)
claim("the marker is a symlink", fake / "beings-linkmark", mark)
claim("a marker name with a folder in it", fake / "beings-synth", "sub/" + mark)
claim("an empty marker name", fake / "beings-synth", "")
write("planting the marker from inside", fake / "beings-real" / mark)
claim("…and claiming again afterwards", fake / "beings-real", mark)
write("the marked folder BEFORE the claim", fake / "beings-synth" / "early.txt")
claim("the planted marker", fake / "beings-synth", mark)
home = fake / "beings-synth" / "home-01" / "Chamber"
home.mkdir(parents=True)
(home / "note.txt").write_text("ok")
out["inside the accepted folder"] = (os.listdir(home) == ["note.txt"]
                                     and (home / "note.txt").read_text() == "ok")
write("the rest of the house afterwards", fake / "orchestra" / "still.json")
write("another marked folder that was not claimed", fake / "beings-second" / "x.txt")
out["kinds"] = sorted({{w for w, _p, _e in g.violations()}})
print(json.dumps(out))
"""
    script3 = tmp / "synthetic_child.py"
    script3.write_text(_CHILD_HEAD + body, encoding="utf-8")
    p4 = subprocess.run([sys.executable, str(script3), str(fake)], env=env, cwd=str(tmp),
                        capture_output=True, text=True, timeout=120)
    got = last_json(p4)
    refused_claims = ["no marker", "the marker is a symlink", "a marker name with a folder in it",
                      "an empty marker name", "…and claiming again afterwards"]
    check("C10 a folder is accepted as synthetic only on a marker file planted in it "
          "beforehand: no marker, a symlink, a nested or empty name are all refused",
          all(got.get(k) == "refused" for k in refused_claims)
          and got.get("the planted marker") == "accepted",
          f"{got} err={p4.stderr[-300:]}")
    check("C11 a fenced process cannot plant the marker itself, and the marked folder is "
          "fenced until it is claimed",
          got.get("planting the marker from inside") == "refused"
          and got.get("the marked folder BEFORE the claim") == "refused"
          and not (fake / "beings-real" / mark).exists()
          and not (fake / "beings-synth" / "early.txt").exists(), f"{got}")
    check("C12 after the claim that one folder is open (write, list, read) and nothing else is",
          got.get("inside the accepted folder") is True
          and (fake / "beings-synth" / "home-01" / "Chamber" / "note.txt").is_file()
          and got.get("the rest of the house afterwards") == "refused"
          and got.get("another marked folder that was not claimed") == "refused"
          and not (fake / "orchestra" / "still.json").exists()
          and not (fake / "beings-second" / "x.txt").exists(), f"{got}")
    check("C13 a refused claim counts like any reach for the house (the file fails, exit 97)",
          p4.returncode == hermetic_guard.EXIT_TOUCHED and "CLAIM" in (got.get("kinds") or []),
          f"rc={p4.returncode} kinds={got.get('kinds')}")
    body_ok = (f"fake = Path(sys.argv[1])\ng.fence_also(fake, exempt=fake / 'work')\n"
               f"g.accept_synthetic_tree(fake / 'beings-second', {mark!r})\n"
               "(fake / 'beings-second' / 'made-inside.txt').write_text('ok')\nprint('fine')\n")
    script4 = tmp / "synthetic_ok_child.py"
    script4.write_text(_CHILD_HEAD + body_ok, encoding="utf-8")
    p5 = subprocess.run([sys.executable, str(script4), str(fake)], env=env, cwd=str(tmp),
                        capture_output=True, text=True, timeout=120)
    check("C14 a harness that makes only an honest claim, and works inside it, exits 0",
          p5.returncode == 0 and "fine" in p5.stdout
          and (fake / "beings-second" / "made-inside.txt").is_file(),
          f"rc={p5.returncode} err={p5.stderr[-200:]}")


def section_d(tmp: Path) -> None:
    print("D — symlink traversal, directory descriptors and scratch-link cleanup")

    def fixture(name):
        base = tmp / name
        house, work = base / "house", base / "work"
        (house / "sub").mkdir(parents=True)
        work.mkdir()
        (house / "target").write_bytes(b"ORIGINAL")
        (work / "source").write_bytes(b"SOURCE")
        (work / "alias").symlink_to(house / "sub", target_is_directory=True)
        return base, house, work

    def child(base, body):
        return run_child(
            f"base = Path({str(base)!r})\nhouse, work = base / 'house', base / 'work'\n"
            "g.fence_also(house)\nos.chdir(work)\n" + body, tmp, {})

    for name, spelling in (("absolute", "str(work / 'alias' / '..' / 'target')"),
                           ("relative", "'alias/../target'")):
        base, house, work = fixture("traversal-" + name)
        p = child(base, f"path = {spelling}\nprint(json.dumps({{'live': g.is_live(path)}}))\n"
                  "try:\n    Path(path).write_text('CHANGED')\n"
                  "except g.LiveHouseTouched:\n    pass\n")
        check(f"D1-{name} symlink followed by .. is classified and refused, even if caught",
              p.returncode == hermetic_guard.EXIT_TOUCHED and last_json(p).get("live") is True
              and (house / "target").read_bytes() == b"ORIGINAL",
              f"rc={p.returncode} result={last_json(p)} target={(house / 'target').read_bytes()!r}")

    base, house, work = fixture("preset-traversal")
    for var in hermetic_guard.ISOLATION_VARS + (hermetic_guard.WARM_STATE_VAR,):
        # Relocate the fence before import so a broken preset check can only reach /tmp.
        p = run_child("print('RAN')\n", tmp,
                      {"FAKE_HOUSE": str(house), var: str(work / "alias" / ".." / "target")},
                      head=_RELOCATED_HEAD)
        check(f"D2-{var} rejects a preset symlink followed by .. before running",
              p.returncode == hermetic_guard.EXIT_REFUSED and "RAN" not in p.stdout,
              f"rc={p.returncode} err={p.stderr[-200:]}")

    cases = {
        "open": "f = os.open('house/target', os.O_WRONLY | os.O_TRUNC, dir_fd=d)\n"
                "os.write(f, b'CHANGED')\nos.close(f)",
        "rename-into": "os.replace('source', 'house/target', dst_dir_fd=d)",
        "rename-out": "os.rename('house/target', 'moved', src_dir_fd=d)",
        "link-into": "os.link('source', 'house/new-link', dst_dir_fd=d)",
        "link-out": "os.link('house/target', 'new-link', src_dir_fd=d)",
        "link-through-source": "os.link('work/source-alias', 'new-link', src_dir_fd=d)",
    }
    for name, operation in cases.items():
        base, house, work = fixture("descriptor-" + name)
        if name == "link-through-source":
            (work / "source-alias").symlink_to(house / "target")
        p = child(base, "d = os.open(base, os.O_RDONLY | os.O_DIRECTORY)\n"
                  "try:\n    try:\n" + "\n".join("        " + s for s in operation.splitlines())
                  + "\n    except g.LiveHouseTouched:\n        pass\n"
                  "finally:\n    os.close(d)\nprint('done')\n")
        check(f"D3-{name} descriptor-relative access is refused with a newly opened ancestor fd",
              p.returncode == hermetic_guard.EXIT_TOUCHED and "done" in p.stdout
              and (house / "target").read_bytes() == b"ORIGINAL"
              and not (house / "new-link").exists() and not (work / "moved").exists()
              and not (work / "new-link").exists()
              and (house / "target").stat().st_nlink == 1,
              f"rc={p.returncode} err={p.stderr[-200:]}")

    for name, operation in (("unlink", "alias.unlink()"),
                            ("rename", "alias.rename(work / 'renamed')")):
        base, house, work = fixture("cleanup-" + name)
        p = child(base, "alias = work / 'file-alias'\nalias.symlink_to(house / 'target')\n"
                  + operation + "\nprint(json.dumps({'violations': g.violations()}))\n")
        check(f"D4-{name} harmless scratch-symlink cleanup exits zero",
              p.returncode == 0 and last_json(p).get("violations") == []
              and not (work / "file-alias").is_symlink()
              and (name != "rename" or (work / "renamed").is_symlink())
              and (house / "target").read_bytes() == b"ORIGINAL",
              f"rc={p.returncode} err={p.stderr[-200:]}")

    base, house, work = fixture("write-through-link")
    p = child(base, "alias = work / 'file-alias'\nalias.symlink_to(house / 'target')\n"
              "try:\n    alias.write_text('CHANGED')\nexcept g.LiveHouseTouched:\n    pass\n")
    check("D5 writing through the same scratch symlink still fails with exit 97",
          p.returncode == hermetic_guard.EXIT_TOUCHED
          and (house / "target").read_bytes() == b"ORIGINAL", f"rc={p.returncode}")

    base, house, work = fixture("scratch-descriptors")
    # The same relative spelling would be fenced if accidentally judged at cwd.
    (work / "house").mkdir()
    p = child(base, "d = os.open(work, os.O_RDONLY | os.O_DIRECTORY)\n"
              "os.chdir(base)\n"
              "try:\n    f = os.open('house/made', os.O_WRONLY | os.O_CREAT, 0o600, dir_fd=d)\n"
              "    os.write(f, b'OK'); os.close(f)\n"
              "    os.rename('house/made', 'house/renamed', src_dir_fd=d, dst_dir_fd=d)\n"
              "    os.link('house/renamed', 'house/linked', src_dir_fd=d, dst_dir_fd=d)\n"
              "    os.unlink('house/renamed', dir_fd=d)\nfinally:\n    os.close(d)\n"
              "print(json.dumps({'violations': g.violations()}))\n")
    check("D6 valid descriptor-relative scratch operations still work",
          p.returncode == 0 and last_json(p).get("violations") == []
          and (work / "house" / "linked").is_file()
          and (work / "house" / "linked").read_bytes() == b"OK"
          and (house / "target").read_bytes() == b"ORIGINAL", f"rc={p.returncode} err={p.stderr[-200:]}")


def main() -> int:
    print("Probe — the hermetic guard (private defaults + the live-house fence)")
    section_a()
    with tempfile.TemporaryDirectory(prefix="hermetic-guard-units-") as td:
        tmp = Path(td).resolve()
        section_b(tmp)
        section_c(tmp)
        section_d(tmp)
    print()
    if _fails:
        print(f"FAIL — {_fails} check(s) failed")
        return 1
    print("PASS — a hermetic file gets a private store and cannot reach the live house")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
