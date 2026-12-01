"""Synthetic configuration for importing the Hearth server in a hermetic probe.

Importing `server` runs its `.env.letta` loader at module scope (it needs a
non-empty LETTA_SERVER_PASSWORD), and `config` reads `.env` when it exists. A
hermetic probe must neither need nor read the real configuration, so
`synthetic_env_files(repo)` intercepts exactly those paths while the import
runs:

  * <repo>/.env.letta  — reported present; its text is SYNTHETIC values
                          (a dead local port, a placeholder password);
  * <repo>/.env and any other .env* file directly under <repo> — reported
    absent; reading or opening one raises (a tripwire, recorded).

Nothing is created on disk and the real files are never opened. Interception
is by exact path on pathlib.Path.is_file / exists / read_text plus
builtins.open, and everything is restored when the block exits — use it around
the import only:

    with synthetic_env_files(REPO) as env_fixture:
        import server
    assert env_fixture.served and not env_fixture.blocked

The record also lists, in `probed`, the guarded names whose existence was
asked about and answered "absent" (e.g. config's `.env` lookup) — so a harness
whose import reads no .env.letta can still prove its import went through here.
"""
from __future__ import annotations

import builtins
import contextlib
import os
import types
from pathlib import Path

SYNTHETIC_ENV_LETTA = {
    "LETTA_BASE_URL": "http://127.0.0.1:9",      # a dead port: nothing reachable
    "LETTA_SERVER_PASSWORD": "probe-synthetic-placeholder",
}


@contextlib.contextmanager
def synthetic_env_files(repo, values: dict | None = None):
    repo = Path(repo).resolve()
    target = repo / ".env.letta"
    text = "".join(f"{k}={v}\n" for k, v in (values or SYNTHETIC_ENV_LETTA).items())
    record = types.SimpleNamespace(served=0, blocked=[], probed=[])

    orig_is_file = Path.is_file
    orig_exists = Path.exists
    orig_read_text = Path.read_text
    orig_open = builtins.open

    def _guarded(p) -> bool:
        """Any .env* file directly under the repo (the file itself is not
        resolved, so a symlinked .env.letta still counts as guarded)."""
        try:
            path = Path(os.fsdecode(p))
            return path.name.startswith(".env") and path.parent.resolve() == repo
        except Exception:
            return False

    def is_file(self, *a, **k):
        if self == target:
            return True
        if _guarded(self):
            record.probed.append(self.name)
            return False
        return orig_is_file(self, *a, **k)

    def exists(self, *a, **k):
        if self == target:
            return True
        if _guarded(self):
            record.probed.append(self.name)
            return False
        return orig_exists(self, *a, **k)

    def read_text(self, *a, **k):
        if self == target:
            record.served += 1
            return text
        if _guarded(self):
            record.blocked.append(self.name)
            raise RuntimeError(f"hermetic fixture: refusing to read {self.name}")
        return orig_read_text(self, *a, **k)

    def guarded_open(file, *a, **k):
        if isinstance(file, (str, bytes, os.PathLike)) and _guarded(file):
            name = Path(os.fsdecode(file)).name
            record.blocked.append(name)
            raise RuntimeError(f"hermetic fixture: refusing to open {name}")
        return orig_open(file, *a, **k)

    Path.is_file = is_file
    Path.exists = exists
    Path.read_text = read_text
    builtins.open = guarded_open
    try:
        yield record
    finally:
        Path.is_file = orig_is_file
        Path.exists = orig_exists
        Path.read_text = orig_read_text
        builtins.open = orig_open
