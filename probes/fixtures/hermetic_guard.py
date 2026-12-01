"""The guard every hermetic test and unit probe imports first.

A hermetic file must be unable to touch the live house, however it is started.
`scripts/run_offline_tests.py` gives each file it runs a private turn store,
warnings folder and temp folder; a file run BY ITSELF used to fall back to the
live defaults — the live turn store and `/mnt/vault/orchestra/warnings`. On
2026-10-08/09 standalone runs left a synthetic turn row and a 24-count warnings
file there, each found and removed by hand.

Importing this module, before any Hearth module, does two things.

1. Private defaults. Each of HEARTH_TURN_STORE, HEARTH_WARNINGS_DIR and TMPDIR
   that is NOT already set is pointed into one fresh private folder under the
   system temp folder (removed when the process exits; set
   HEARTH_HERMETIC_KEEP=1 to keep it and have its path printed). A value that
   is already set — the offline runner's — is left exactly as it is, and when
   all three are set no folder is made. HEARTH_WARM_STATE_DIR (where a
   being's or probe's teardown looks for warm-proxy files to remove; the
   runner does not set it) is pointed at a private path too, one that is never
   created — a missing warm folder is "nothing to sweep". A value that is
   already set but points INTO the live house is refused before the file runs
   (exit 96). `server` and `probe_lifecycle` resolve the turn store when they
   are imported, which is why this import has to come first
   (probes/probe_hermetic_guard_units.py checks the order in every file).

2. A fence around the live house, for the life of the process. Most live paths
   have no variable at all — the turn leases, the Orchestra control folder,
   the beings' homes are constants in the modules that own them — so a
   variable cannot cover them. Under /mnt/vault this process cannot create,
   change, remove or open-for-writing anything, cannot open a database, and
   cannot read a file or list a folder either. Three places under it are not
   the house and stay open: /mnt/vault/work (checkouts and agent scratch), this
   checkout wherever it sits, and the Python installation in use. An attempt
   raises LiveHouseTouched (a PermissionError), is printed at once, and —
   because the Hearth is full of fail-soft `except Exception` sites that would
   swallow it — makes the file exit 97 even when the test itself carried on.
   A test that reads a live file ON PURPOSE (the deployed price table, the
   Steward's standing notes) names that one file with `allow_live_read(path)`;
   nothing of the house can be allowed for writing. (A harness that re-runs
   itself inside its own mount namespace, with a folder it made mounted where
   a house folder would be, proves that with a marker file it planted there:
   `accept_synthetic_tree(path, marker)`.)

What the fence does not see: a check for existence (`exists`, `is_file`,
`stat`) raises no event and passes — the containment asserts rely on that — and
a child process is a new interpreter without this hook (it does inherit the
variables). The fence is a Python audit hook (PEP 578), so it also does not see
a file opened by non-Python code other than sqlite3, and it does not watch the
network. Descriptor-relative `os.open` is checked at its Python call boundary
as well, since its audit event omits the directory descriptor. Writes follow
symlinks when the operation does; unlink/rename check the final directory
entry instead. Reads are judged by the path as it was written.

Nothing here changes a production default, and nothing is created inside the
checkout.
"""
from __future__ import annotations

import atexit
import errno
import os
import shutil
import sys
import tempfile
import threading
from pathlib import Path
from urllib.parse import unquote, urlsplit

LIVE_ROOT = Path("/mnt/vault")
EXEMPT_ROOT = LIVE_ROOT / "work"           # checkouts and agent scratch — not the house
ISOLATION_VARS = ("HEARTH_TURN_STORE", "HEARTH_WARNINGS_DIR", "TMPDIR")
WARM_STATE_VAR = "HEARTH_WARM_STATE_DIR"   # scripts/warm_state.py: what a teardown sweeps
EXIT_REFUSED = 96                          # a preset variable points into the live house
EXIT_TOUCHED = 97                          # this file reached for the live house
REPO = Path(__file__).resolve().parents[2]

# The private folder this process made (None when the runner supplied all three).
PRIVATE_DIR: Path | None = None
_owner_pid: int | None = None
_defaults_set: list[bool] = []             # non-empty once every variable has a value


class LiveHouseTouched(PermissionError):
    """A hermetic file reached for a path in the live house."""


# ── which paths are the live house ──────────────────────────────────────────
def _absolute(path) -> str:
    """Make absolute without collapsing .. before the kernel follows symlinks."""
    p = os.fsdecode(path)
    return p if os.path.isabs(p) else os.path.join(os.getcwd(), p)


def _spellings(path) -> list[str]:
    """A path as given (made absolute) and with its symlinks resolved."""
    p = _absolute(path)
    given, real = os.path.normpath(p), os.path.realpath(p)
    return [given] if given == real else [given, real]


# (fenced tree, the subtrees inside it that are not the house)
_fenced: list[tuple[str, tuple[str, ...]]] = []
_allowed_reads: set[str] = set()
_synthetic: list[str] = []                        # see accept_synthetic_tree
_violations: list[tuple[str, str, str]] = []      # (what, path, event)


def _fence(root, exempt=()) -> None:
    free = tuple(s for e in exempt for s in _spellings(e))
    for r in _spellings(root):
        if (r, free) not in _fenced:
            _fenced.append((r, free))


# Not the house: the work area, this checkout wherever it sits, and the Python
# installation the file runs on (its imports are reads of those folders).
_fence(LIVE_ROOT, (EXEMPT_ROOT, REPO, sys.prefix, sys.base_prefix))


def _under(p: str, root: str) -> bool:
    return p == root or p.startswith(root + "/")


def _in_fence(p: str) -> bool:
    for root, free in _fenced:
        if _under(p, root) and not any(_under(p, f) for f in free) \
                and not any(_under(p, s) for s in _synthetic):
            return True
    return False


def is_live(path) -> bool:
    """Would the fence treat `path` as the live house? (Pure: touches nothing
    but symlink names.)"""
    return any(_in_fence(p) for p in _spellings(path))


def allow_live_read(path) -> None:
    """Let THIS process read one named live file (never a folder, never a
    write). For the few tests that pin the deployed configuration on purpose."""
    _allowed_reads.add(os.path.abspath(os.fsdecode(path)))


def accept_synthetic_tree(path, marker) -> None:
    """For a harness that runs part of itself inside its own mount namespace,
    where a folder under /mnt/vault is not the house's but one the harness
    made and mounted in its place. The harness plants a marker file in that
    folder BEFORE it is mounted and names both here, from inside. The claim is
    accepted only when the marker is a regular file directly in the folder —
    something a fenced process could never have put into the real one — and
    from then on that tree is left alone. Without the marker the claim itself
    counts as reaching for the house: it raises, and the file fails."""
    p = os.path.abspath(os.fsdecode(path))
    name = os.fsdecode(marker)
    planted = os.path.join(p, name)
    if not name or name in (".", "..") or "/" in name \
            or os.path.islink(planted) or not os.path.isfile(planted):
        _violations.append(("CLAIM", p, "accept_synthetic_tree"))
        raise LiveHouseTouched(
            errno.EACCES, "no marker file in this folder — it is taken to be the "
            "house's own, not a synthetic stand-in", p)
    for spelling in _spellings(p):
        if spelling not in _synthetic:
            _synthetic.append(spelling)


def fence_also(root, exempt=None) -> None:
    """Fence one more tree (it can only add). The guard's own unit probe uses a
    temp folder here, so it never has to aim a real write at the live house to
    prove the fence holds."""
    _fence(root, () if exempt is None else (exempt,))


def violations() -> list[tuple[str, str, str]]:
    return list(_violations)


# ── the fence (a PEP 578 audit hook) ────────────────────────────────────────
_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND

# event -> (kind, (path argument index, its dir_fd argument index or None) pairs)
_EVENTS: dict[str, tuple[str, tuple[tuple[int, int | None], ...]]] = {
    "open": ("open", ((0, None),)),
    "sqlite3.connect": ("database", ((0, None),)),
    "os.mkdir": ("entry", ((0, 2),)),
    "os.rmdir": ("entry", ((0, 1),)),
    "os.remove": ("entry", ((0, 1),)),
    "os.rename": ("entry", ((0, 2), (1, 3))),
    "os.link": ("write", ((0, 2), (1, 3))),
    "os.symlink": ("entry", ((1, 2),)),
    "os.truncate": ("write", ((0, None),)),
    "os.chmod": ("write", ((0, 2),)),
    "os.chown": ("write", ((0, 3),)),
    "os.utime": ("write", ((0, 3),)),
    "os.setxattr": ("write", ((0, None),)),
    "os.removexattr": ("write", ((0, None),)),
    "shutil.rmtree": ("write", ((0, 1),)),
    "shutil.move": ("write", ((0, None), (1, None))),
    "os.listdir": ("read", ((0, None),)),
    "os.scandir": ("read", ((0, None),)),
    "os.walk": ("read", ((0, None),)),
    "os.chdir": ("read", ((0, None),)),
}


def _fd_dir(fd: int) -> str:
    return os.readlink(f"/proc/self/fd/{fd}")


def _database_path(database):
    """sqlite3.connect's target as a path (a `file:` URI included); None for an
    in-memory or temporary database."""
    name = os.fsdecode(database)
    if name.startswith("file:"):
        name = unquote(urlsplit(name).path)
    if not name or name == ":memory:":
        return None
    return name


def _judge(event: str, raw, write: bool, dir_fd=None, *, entry=False) -> None:
    if raw is None or isinstance(raw, int):
        return                      # a descriptor: judged when its path was opened
    p = os.fsdecode(raw)
    if not p:
        return
    if not p.startswith("/"):
        base = _fd_dir(dir_fd) if isinstance(dir_fd, int) and dir_fd >= 0 else os.getcwd()
        p = os.path.join(base, p)
    live = _in_fence(os.path.normpath(p))
    if write and not live:
        # unlink/rename alter the final directory entry, not a symlink's
        # target. Parent symlinks and .. must still resolve in filesystem order.
        parent, name = os.path.split(p)
        resolved = os.path.join(os.path.realpath(parent), name) if entry \
            else os.path.realpath(p)
        live = _in_fence(resolved)
    if not live:
        return
    if not write and os.path.normpath(p) in _allowed_reads:
        return
    what = "WRITE" if write else "READ"
    _violations.append((what, p, event))
    try:
        os.write(2, f"hermetic_guard: REFUSED a {what} in the live house: {p} [{event}]\n"
                 .encode("utf-8", "replace"))
    except OSError:
        pass
    raise LiveHouseTouched(
        errno.EACCES,
        f"a hermetic file may not {'change' if write else 'read'} the live house "
        "— point this path at a temp folder (probes/fixtures/hermetic_guard.py)", p)


def _audit(event: str, args) -> None:
    spec = _EVENTS.get(event)
    if spec is None:
        return
    kind, paths = spec
    try:
        if kind == "open":
            flags, mode = args[2], args[1]
            write = bool(flags & _WRITE_FLAGS) if isinstance(flags, int) \
                else isinstance(mode, str) and any(c in mode for c in "wax+")
            _judge(event, args[0], write, getattr(_open_context, "dir_fd", None))
        elif kind == "database":
            target = _database_path(args[0])
            if target is not None:
                _judge(event, target, True)       # any connection counts as a write
        else:
            for i, fd_index in paths:
                if i < len(args):
                    dir_fd = args[fd_index] if fd_index is not None and len(args) > fd_index else None
                    _judge(event, args[i], kind in ("write", "entry"), dir_fd,
                           # Hard links may dereference the source, increasing
                           # its target's link count; only the destination is
                           # always a directory entry.
                           entry=kind == "entry" or (event == "os.link" and i == 1))
    except LiveHouseTouched:
        raise
    except Exception:  # noqa: BLE001 — a slip in the fence must never break the file it guards
        return


# The open audit event omits dir_fd. Keep it at the Python call boundary and
# carry it into that event per thread, so its relative path is never judged
# against an unrelated cwd. The original call retains all OS error behavior.
_original_open = os.open
_open_context = threading.local()


def _guarded_open(path, flags, mode=0o777, *, dir_fd=None):
    previous = getattr(_open_context, "dir_fd", None)
    _open_context.dir_fd = dir_fd
    try:
        _judge("open", path, bool(flags & _WRITE_FLAGS), dir_fd)
        return _original_open(path, flags, mode, dir_fd=dir_fd)
    finally:
        _open_context.dir_fd = previous


# ── private defaults ────────────────────────────────────────────────────────
def _refuse(message: str) -> None:
    sys.stderr.write(f"hermetic_guard: {message}\n")
    sys.stderr.flush()
    raise SystemExit(EXIT_REFUSED)


def _install_defaults() -> None:
    global PRIVATE_DIR, _owner_pid
    for var in ISOLATION_VARS + (WARM_STATE_VAR,):
        value = os.environ.get(var, "").strip()
        if value and is_live(value):
            _refuse(f"{var} is set to a path in the live house ({value}) — a hermetic "
                    "file will not run against it. Unset it, or point it at a temp folder.")
    missing = [v for v in ISOLATION_VARS if not os.environ.get(v, "").strip()]
    # With all three supplied (the runner's case) nothing is looked for or made:
    # the warm path below is only NAMED, under the TMPDIR that was given.
    base = Path(os.environ["TMPDIR"]) if not missing else Path(tempfile.gettempdir()).resolve()
    if missing:
        if base == REPO or REPO in base.parents:
            _refuse(f"the only usable temp folder is inside the checkout ({base}) — "
                    "set TMPDIR to a folder outside it.")
        if is_live(base):
            _refuse(f"the temp folder ({base}) is in the live house — set TMPDIR elsewhere.")
        private = Path(tempfile.mkdtemp(prefix="hearth-hermetic-", dir=str(base)))
        PRIVATE_DIR, _owner_pid = private, os.getpid()
        if "HEARTH_TURN_STORE" in missing:
            (private / "turn-store").mkdir()
            os.environ["HEARTH_TURN_STORE"] = str(private / "turn-store" / "turns.sqlite3")
        if "HEARTH_WARNINGS_DIR" in missing:
            (private / "warnings").mkdir()
            os.environ["HEARTH_WARNINGS_DIR"] = str(private / "warnings")
        if "TMPDIR" in missing:
            (private / "tmp").mkdir()
            os.environ["TMPDIR"] = str(private / "tmp")
            tempfile.tempdir = None        # drop the cached answer; ask TMPDIR again
    if not os.environ.get(WARM_STATE_VAR, "").strip():
        # Named, never created: warm_state treats a missing folder as nothing to sweep.
        os.environ[WARM_STATE_VAR] = str(
            (PRIVATE_DIR or base) / f"hearth-hermetic-warm-{os.getpid()}")
    _defaults_set.append(True)


def _finish() -> None:
    """Runs last at exit (registered first): the private folder goes, and a
    file that reached for the live house fails — whatever its own verdict."""
    if PRIVATE_DIR is not None and _owner_pid == os.getpid():
        if os.environ.get("HEARTH_HERMETIC_KEEP", "").strip() not in ("", "0"):
            sys.stderr.write(f"hermetic_guard: kept {PRIVATE_DIR}\n")
        else:
            shutil.rmtree(PRIVATE_DIR, ignore_errors=True)
    # A variable that is unset when the file ends was unset by the file: from
    # that line on, its code pointed at the live default again (the defect of
    # INSTRUMENTS-07 — "set it for one case, then pop it"). (Not asked of a
    # file that was refused before its variables were ever set.)
    dropped = [v for v in ISOLATION_VARS + (WARM_STATE_VAR,)
               if _defaults_set and not os.environ.get(v, "").strip()]
    if not _violations and not dropped:
        return
    try:
        sys.stdout.flush()
    except Exception:  # noqa: BLE001
        pass
    lines = []
    if dropped:
        lines.append(f"\nhermetic_guard: FAIL — this file unset {', '.join(dropped)} and did "
                     "not put it back; unset means the live house. Restore the value the "
                     "file started with instead of removing the variable.")
    seen: dict[tuple[str, str], int] = {}
    for what, path, _event in _violations:
        seen[(what, path)] = seen.get((what, path), 0) + 1
    if seen:
        lines.append(f"\nhermetic_guard: FAIL — this file reached for the live house "
                     f"{len(_violations)} time(s); every attempt was refused:")
    for (what, path), n in list(seen.items())[:40]:
        lines.append(f"  {what:5} {path}" + (f"  x{n}" if n > 1 else ""))
    if len(seen) > 40:
        lines.append(f"  … and {len(seen) - 40} more path(s)")
    try:
        sys.stderr.write("\n".join(lines) + "\n")
        sys.stderr.flush()
    except Exception:  # noqa: BLE001
        pass
    os._exit(EXIT_TOUCHED)


atexit.register(_finish)        # registered first, so it runs after every other exit handler
sys.addaudithook(_audit)        # the fence first: finding a temp folder (below) probes by writing
os.open = _guarded_open
_install_defaults()
