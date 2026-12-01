#!/usr/bin/env python3
"""Hands cage launcher — the OS BOUNDARY for Letta Code "hands".

WS4 proved Letta Code executes its own client-side Bash/Read/Write tools on the
host as `core` via the approval mechanism, bypassing the proxy + server-side
tool-gating. This launcher contains that bypass with a bubblewrap cage and a
single-port network bridge, so a Letta-Code "hands" session can only touch the
being's own rooms and can only reach the Hearth proxy.

ACCESS POLICY (per being):
  Chamber  -> rw  (and = cwd: caged Bash runs/executes here)
  Lattice  -> rw
  Memory   -> READ-ONLY  (journaling stays writable via the server-side
              journal_write tool, which runs in the Letta container, not here —
              so no Memory write-hole is carved)
  letta-code node_modules + bundled Node runtime, /usr /bin /lib /lib64 /etc -> ro
  /proc /dev /tmp(tmpfs); fresh writable HOME (throwaway)
  NOTHING else of /mnt/vault or the repo is bound (no .env.letta, no _shared,
  no other beings, no pgdata).
  Runs AS CORE -> outputs are core-owned by construction.

NETWORK CONTAINMENT (BUG-03 fix, FIXW3):
  --unshare-net (own netns) + a stdlib TCP<->unix bridge whose HOST leg targets
  ONLY the Letta proxy's DEDICATED loopback port 127.0.0.1:8096 — a proxy-ONLY
  app that serves /v1 and nothing else. The Hearth server's own port (8094 — the
  private /api routes + UI) is NOT bridged into the cage and is unreachable from
  it, so a caged run can no longer reach /api/converse|history|memory for any
  being. 8283 (direct Letta) / 11434 (Ollama) / public internet are unreachable
  (own netns). The cage-internal listener and the caged client's LETTA_BASE_URL
  both use 127.0.0.1:8096 (they must match the host-leg target). Auth: the cage
  gets a DUMMY LETTA_API_KEY; the proxy injects the real upstream password. The
  real LETTA_SERVER_PASSWORD never enters the cage (--clearenv + explicit safe
  setenv only).

Usage:
  hands_cage.py --being <name> -- <command> [args...]
e.g.
  hands_cage.py --being wren -- bash -lc 'echo hi > note.txt'
  hands_cage.py --being wren -- <letta-code argv...>
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import stat
import resource
from functools import partial
import signal
from contextlib import ExitStack
import uuid
import tempfile
import time
from pathlib import Path

import error_surface  # scripts/ (stdlib only) — OCT-04 entry boundary

BEINGS_ROOT = Path("/mnt/vault/beings")
EVAL = Path("/mnt/vault/work/letta-code-eval")
# Explicit subpaths only: never bind the install root, its config, or leftovers.
# New top-level entries must remain invisible without any masking maintenance.
INSTALL_READ_SUBPATHS = ("node_modules", "node-v24.16.0-linux-x64")
NODE_BIN = EVAL / "node-v24.16.0-linux-x64/bin"
# Bash's ulimit -f uses 1024-byte units: 256 MiB per regular file, inherited
# as both soft and hard limits. This is a per-file bound, not a home quota.
FILE_SIZE_LIMIT_KIB = 262144
# BUG-03 (FIXW3): the Letta proxy's DEDICATED loopback port. The SECURITY
# boundary is the HOST-side forwarder leg (run(): unix2tcp -> PROXY_HOST:PROXY_PORT)
# — it MUST target the proxy-only door (8096), NEVER the whole Hearth app on 8094
# (which also serves the private /api routes). The cage-internal listener and the
# caged client's LETTA_BASE_URL use the same port (they must match the host-leg
# target). Kept in sync with server.HANDS_PROXY_PORT / manage_router.HANDS_PROXY_PORT
# (drift is caught by probe_hands_cage_door_scope_units).
PROXY_HOST, PROXY_PORT = "127.0.0.1", "8096"
DUMMY_KEY = "hearth-cage-dummy-key"   # the proxy replaces auth with the real pw

# A tiny bidirectional TCP<->unix forwarder, written into the bridge dir so it
# is runnable both on the host and (via bind) inside the cage's own netns.
_FORWARDER = r'''
import socket, sys, threading, os
def pipe(a, b):
    try:
        while True:
            d = a.recv(65536)
            if not d:
                break
            b.sendall(d)
    except OSError:
        pass
    finally:
        for s in (a, b):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        for s in (a, b):
            try:
                s.close()
            except OSError:
                pass
def handle(client, mode, target):
    try:
        if mode == "unix2tcp":
            host, port = target.rsplit(":", 1)
            up = socket.create_connection((host, int(port)))
        else:  # tcp2unix
            up = socket.socket(socket.AF_UNIX)
            up.connect(target)
    except OSError:
        client.close(); return
    threading.Thread(target=pipe, args=(client, up), daemon=True).start()
    pipe(up, client)
def main():
    mode, listen, target = sys.argv[1], sys.argv[2], sys.argv[3]
    if mode == "unix2tcp":
        try: os.unlink(listen)
        except OSError: pass
        ls = socket.socket(socket.AF_UNIX); ls.bind(listen); os.chmod(listen, 0o600)
    else:
        host, port = listen.rsplit(":", 1)
        ls = socket.socket(); ls.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        ls.bind((host, int(port)))
    ls.listen(64)
    while True:
        c, _ = ls.accept()
        threading.Thread(target=handle, args=(c, mode, target), daemon=True).start()
main()
'''


# H4: rlimits are per process; the cgroup is the aggregate memory/task boundary.
# Address space is NOT memory: Node/V8 reserves it up front and never touches most
# of it. Measured 2026-10-10 with the real Letta Code client (Node 24) in this
# cage: it starts at 18 GiB and fails to connect at 17 GiB. 32 GiB leaves room
# for that reservation and a little more. It is only a per-process ceiling on
# address space; the REAL memory limit is the cgroup's (MEMORY_BYTES, below).
# No rlimit can bound memory or process count under Node, which is why the
# cage does not start a run at all unless the per-run cgroup limit is available.
ADDRESS_SPACE_KIB = 32 * 1024 * 1024
CPU_SECONDS = 180
OPEN_FILES = 256
MEMORY_BYTES = 2 * 1024**3
TASKS_MAX = 64
DISK_BYTES = 512 * 1024**2
DISK_FILES = 4096
# The vault is shared with every being and the Hearth itself. A sampled watcher
# can be passed by a fast writer, so the floor is set high enough that the worst
# burst measured between two checks cannot take the last of the space (round 2).
FREE_BYTES = 20 * 1024**3
FREE_INODES = 262144
# Write speed ceiling per run, for the disks behind Chamber and Lattice, where the
# machine allows it (best effort). It limits the SUSTAINED rate at which written
# data reaches the disk, nothing more. It does not bound how far a file can grow
# between two checks: a burst of up to about a GiB was measured landing in the
# file first, before the kernel's writeback slowed the writer (2026-10-10). The
# 20 GiB free-space floor, the growth budget and the per-file limit are what
# protect the house from that burst.
IO_WRITE_BPS = 64 * 1024**2
CHECK_INTERVAL = 0.25
BUDGET_EXIT_CODES = dict(zip((
    'memory', 'tasks', 'cpu', 'disk_bytes', 'disk_files', 'disk_space',
    'disk_inodes', 'disk_unreadable', 'isolation', 'wall_time', 'command_limit',
    'limits_unconfirmed'),
    range(80, 92)))
BUDGET_NOTES = {
    'memory': 'Hands ended because its memory budget was reached.',
    'tasks': 'Hands ended because its process budget was reached.',
    'cpu': 'Hands ended because its computing time budget was reached.',
    'disk_bytes': 'Hands ended because its storage growth budget was reached.',
    'disk_files': 'Hands ended because its new file budget was reached.',
    'disk_space': 'Hands could not continue because free storage was too low.',
    'disk_inodes': 'Hands could not continue because too few file slots were free.',
    'disk_unreadable': 'Hands ended because its storage use could not be checked.',
    'isolation': ('Hands could not start: this machine could not give the run its own '
                  'memory and process limits. Nothing was changed.'),
    'wall_time': 'Hands ended because its five-minute time budget was reached.',
    'command_limit': 'A Hands command stopped at a resource limit; the session ended.',
    # A process had already started: this is a stop, not a refusal to start.
    'limits_unconfirmed': ("Hands was stopped because this machine could not confirm the run's "
                           "memory and process limits. Files it had already changed stay as they are."),
}


THROTTLE_OFF_NOTE = ('Write speed is not limited for this run on this machine, so a very fast write '
                     'can go further past the storage budget before the run is stopped.')


def budget_surface(reason):
    """The bounded reason code and its fixed sentence, or (None, None).
    Anything that is not a known code is not a reason — free text never crosses."""
    if isinstance(reason, str) and reason in BUDGET_NOTES:
        return reason, BUDGET_NOTES[reason]
    return None, None


def _resource_boot() -> str:
    # Bash without -S/-H sets BOTH. A nonprivileged descendant cannot raise hard
    # limits. Always prepended by the argv builder, including custom boot code.
    return (f'umask 077 || exit 1; ulimit -v {ADDRESS_SPACE_KIB} || exit 1; '
            f'ulimit -t {CPU_SECONDS} || exit 1; ulimit -n {OPEN_FILES} || exit 1; '
            f'ulimit -f {FILE_SIZE_LIMIT_KIB} || exit 1; ulimit -c 0 || exit 1; ')


def _disk_floor(paths: list[Path]) -> str | None:
    for path in paths:
        try:
            fs = os.statvfs(path)
            if fs.f_bavail * fs.f_frsize < FREE_BYTES:
                return 'disk_space'
            if fs.f_favail < FREE_INODES:
                return 'disk_inodes'
        except OSError:
            return 'disk_unreadable'
    return None


def _whole_disk_number(dev, sysfs: Path = Path('/sys/dev/block')) -> str | None:
    """'MAJOR:MINOR' of the whole disk behind a device number (a partition is
    looked up through its parent: the kernel's write limit works on disks)."""
    try:
        node = (sysfs / f'{dev[0]}:{dev[1]}').resolve(strict=True)
        if (node / 'partition').exists():
            node = node.parent
        number = (node / 'dev').read_text().strip()
        return number if number.count(':') == 1 else None
    except (OSError, ValueError):
        return None


def _io_devices(paths) -> list[str]:
    """The disks behind these paths (nearest existing parent when a room is not
    made yet). A path with no resolvable disk adds nothing: the throttle is
    best effort and never blocks a run."""
    found: list[str] = []
    for path in paths:
        probe = Path(path)
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        try:
            device = os.stat(probe).st_dev
            number = _whole_disk_number((os.major(device), os.minor(device)))
        except OSError:
            number = None
        if number and number not in found:
            found.append(number)
    return found


class RoomBudget:
    """Metadata only; no file contents, no symlink following or deletion credit.

    Count directories and symlinks too. Size is max(logical, allocated) so sparse
    expansion and allocation both count. Charge growth per entry against its
    baseline, not net room size: deleting an old file buys no new budget.
    This is a sampled footprint bound, not a cumulative write/quota guarantee.
    """
    def __init__(self, paths, byte_limit=DISK_BYTES, file_limit=DISK_FILES):
        self.paths = list(paths)
        self.byte_limit, self.file_limit = byte_limit, file_limit
        try:
            self.baseline = self._scan()
        except OSError:
            self.baseline = None

    def _scan(self):
        entries = {}
        deadline = time.monotonic() + 2
        def visit(fd, directory, depth=0):
            if depth > 128:
                raise OSError('storage tree too deep to measure')
            with os.scandir(fd) as rows:
                for entry in rows:
                    if time.monotonic() > deadline:
                        raise OSError('storage scan exceeded its time budget')
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    name = directory / entry.name
                    entries[str(name)] = (st.st_dev, st.st_ino,
                                          max(st.st_size, st.st_blocks * 512))
                    if stat.S_ISDIR(st.st_mode):
                        # Every step is relative to an open parent descriptor.
                        # Renaming an ancestor to a symlink cannot redirect this.
                        child = os.open(entry.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                        dir_fd=fd)
                        try:
                            visit(child, name, depth + 1)
                        finally:
                            os.close(child)
        for root in self.paths:
            fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                visit(fd, root)
            finally:
                os.close(fd)
        return entries

    def reason(self):
        if self.baseline is None:
            return 'disk_unreadable'
        try:
            current = self._scan()
        except OSError:
            return 'disk_unreadable'
        growth = count = 0
        for name, value in current.items():
            old = self.baseline.get(name)
            if old is None or old[:2] != value[:2]:
                count += 1
                growth += value[2]
            else:
                growth += max(0, value[2] - old[2])
            if growth > self.byte_limit:
                return 'disk_bytes'
            if count > self.file_limit:
                return 'disk_files'
        return None


class BudgetUnavailable(OSError):
    pass


class CageStopped(Exception):
    """A Stop request is not an availability failure to try another backend."""


def _delegated_parent() -> Path:
    # The repo unit's DelegateSubgroup keeps the Hearth in its own leaf. Never
    # move the Hearth or enable controllers on a populated/shared cgroup.
    relative = next(line[3:] for line in Path('/proc/self/cgroup').read_text().splitlines()
                    if line.startswith('0::'))
    leaf = Path('/sys/fs/cgroup') / relative.lstrip('/')
    if leaf.name != 'hearth-main':
        raise BudgetUnavailable('no delegated Hands parent')
    return leaf.parent


# What the real group's own files must say once the cage is running. A manager
# that took the properties but did not apply them must not leave a run unlimited.
LIMIT_FILES = {'memory.max': str(MEMORY_BYTES), 'memory.swap.max': '0',
               'pids.max': str(TASKS_MAX), 'cpu.max': '100000 100000'}


class CageResources:
    def __init__(self, path=None, unit=None, env=None, io_devices=()):
        self.path, self.unit, self.env = path, unit, env
        self.io_devices = list(io_devices)     # disks whose write speed is limited
        self.io_throttle = bool(self.io_devices)

    def verify_limits(self):
        """Re-read the real group's limit files. Any other number ends the run."""
        for name, wanted in LIMIT_FILES.items():
            if self.path.joinpath(name).read_text().strip() != wanted:
                raise BudgetUnavailable('a resource limit is not what was asked for')

    @classmethod
    def user_scope(cls, io_devices=()):
        # A system service normally has no user bus. Detect a reachable user
        # manager at launch, without exposing its environment or requiring root.
        runtime = f'/run/user/{os.getuid()}'
        if not Path(runtime, 'bus').exists() or not shutil.which('systemd-run'):
            raise BudgetUnavailable('no user manager')
        env = {**os.environ, 'XDG_RUNTIME_DIR': runtime,
               'DBUS_SESSION_BUS_ADDRESS': f'unix:path={runtime}/bus'}
        result = subprocess.run(['systemctl', '--user', 'show', '--property=Version'],
                                env=env, capture_output=True, timeout=2)
        if result.returncode:
            raise BudgetUnavailable('user manager unavailable')
        resources = cls(unit='hands-cage-' + uuid.uuid4().hex + '.scope', env=env)
        # Verify the kernel values inside a bland scope, not just that the
        # manager accepts properties. A missing controller fails closed.
        expected = {'memory.max': str(MEMORY_BYTES), 'memory.swap.max': '0',
                    'memory.oom.group': '1', 'pids.max': str(TASKS_MAX),
                    'cpu.max': '100000 100000'}
        check = (
            "from pathlib import Path; "
            "relative=next(line[3:] for line in Path('/proc/self/cgroup').read_text().splitlines() "
            "if line.startswith('0::')); "
            "group=Path('/sys/fs/cgroup') / relative.lstrip('/'); "
            f"expected={expected!r}; "
            "raise SystemExit(0 if all(group.joinpath(name).read_text().strip()==value "
            "for name,value in expected.items()) else 1)"
        )
        probe = subprocess.run(resources.argv([sys.executable, '-c', check]), env=env,
                               capture_output=True, timeout=3)
        if probe.returncode:
            raise BudgetUnavailable('limited user scopes unavailable')
        devices = list(io_devices)
        if devices:
            # Best effort. The user manager may not hand out the io controller, so
            # keep the write throttle only if a scope WITH it shows the limit.
            trial = cls(unit='hands-cage-' + uuid.uuid4().hex + '.scope', env=env,
                        io_devices=devices)
            io_check = (
                "from pathlib import Path; "
                "relative=next(line[3:] for line in Path('/proc/self/cgroup').read_text().splitlines() "
                "if line.startswith('0::')); "
                "rows=Path('/sys/fs/cgroup', relative.lstrip('/'), 'io.max').read_text().splitlines(); "
                f"devices={devices!r}; "
                "raise SystemExit(0 if all(any(r.split()[:1] == [d] and "
                f"'wbps={IO_WRITE_BPS}' in r.split() for r in rows) for d in devices) else 1)"
            )
            try:
                io_probe = subprocess.run(trial.argv([sys.executable, '-c', io_check]), env=env,
                                          capture_output=True, timeout=3)
                if io_probe.returncode:
                    devices = []
            except (OSError, subprocess.SubprocessError):
                devices = []
        return cls(unit='hands-cage-' + uuid.uuid4().hex + '.scope', env=env, io_devices=devices)

    @classmethod
    def delegated(cls, io_devices=()):
        parent = _delegated_parent()
        if parent.joinpath('cgroup.procs').read_text().strip():
            raise BudgetUnavailable('delegated parent is populated')
        controllers = {'cpu', 'memory', 'pids'}
        if not controllers <= set(parent.joinpath('cgroup.controllers').read_text().split()):
            raise BudgetUnavailable('required controllers unavailable')
        if not controllers <= set(parent.joinpath('cgroup.subtree_control').read_text().split()):
            parent.joinpath('cgroup.subtree_control').write_text('+cpu +memory +pids')
        path = parent / ('hands-cage-' + uuid.uuid4().hex)
        path.mkdir(mode=0o700)
        resources = cls(path=path)
        try:
            for name, value in dict(LIMIT_FILES, **{'memory.oom.group': '1'}).items():
                path.joinpath(name).write_text(value)
            resources.io_throttle = resources._throttle_writes(parent, io_devices)
            # cgroup.kill is needed to reap all tasks, even a fork/setsid loop.
            if not path.joinpath('cgroup.kill').exists() and str(path).startswith('/sys/'):
                raise BudgetUnavailable('whole-cage kill unavailable')
            return resources
        except OSError:
            resources.close()
            raise

    def _throttle_writes(self, parent, devices) -> bool:
        """Best effort: limit write speed to the disks behind the rooms. Any
        failure leaves the run with its memory, task and CPU limits and no throttle."""
        if not devices:
            return False
        try:
            if 'io' not in parent.joinpath('cgroup.controllers').read_text().split():
                return False
            if 'io' not in parent.joinpath('cgroup.subtree_control').read_text().split():
                parent.joinpath('cgroup.subtree_control').write_text('+io')
            for device in devices:      # the kernel takes one device per write
                self.path.joinpath('io.max').write_text(f'{device} wbps={IO_WRITE_BPS}')
        except OSError:
            return False
        self.io_devices = list(devices)
        return True

    @classmethod
    def acquire(cls, io_paths=()):
        devices = _io_devices(io_paths)
        try:
            return cls.user_scope(io_devices=devices)
        except (OSError, subprocess.SubprocessError):
            try:
                return cls.delegated(io_devices=devices)
            except (OSError, StopIteration):
                # Rlimits alone cannot safely constrain a hostile fork sequence.
                # With no per-run group there is no run: run() ends with the
                # isolation refusal before any process exists.
                raise BudgetUnavailable('separate resource limits unavailable') from None

    def argv(self, argv):
        if not self.unit:
            return argv
        return ['systemd-run', '--user', '--scope', '--quiet', '--unit=' + self.unit,
                '--property=MemoryMax=' + str(MEMORY_BYTES), '--property=MemorySwapMax=0',
                '--property=MemoryOOMGroup=yes', '--property=TasksMax=' + str(TASKS_MAX),
                '--property=CPUQuota=100%',
                *[f'--property=IOWriteBandwidthMax=/dev/block/{d} {IO_WRITE_BPS}'
                  for d in self.io_devices], '--'] + argv

    def attach(self):
        self.path.joinpath('cgroup.procs').write_text(str(os.getpid()))

    def _scope_path(self):
        if self.path is not None:
            return
        # The manager applies scope limits before exec. Allow its bookkeeping
        # to appear before starting the host bridge, which joins the SAME group.
        for _ in range(30):
            result = subprocess.run(['systemctl', '--user', 'show', self.unit,
                '--property=ControlGroup', '--value'], env=self.env,
                capture_output=True, text=True, timeout=2)
            relative = result.stdout.strip()
            if not result.returncode and relative.startswith('/'):
                self.path = Path('/sys/fs/cgroup') / relative.lstrip('/')
                return
            time.sleep(0.05)
        raise BudgetUnavailable('scope could not be checked')

    def reason(self):
        try:
            self._scope_path()
            def counters(name):
                return dict(line.split() for line in self.path.joinpath(name).read_text().splitlines())
            if int(counters('memory.events').get('max', 0)):
                return 'memory'
            if int(counters('pids.events').get('max', 0)):
                return 'tasks'
            if int(counters('cpu.stat').get('usage_usec', 0)) > CPU_SECONDS * 1000000:
                return 'cpu'
        except (OSError, ValueError, subprocess.SubprocessError):
            return 'limits_unconfirmed'   # only asked while a process runs
        return None

    def kill(self):
        if self.unit:
            subprocess.run(['systemctl', '--user', 'kill', '--signal=KILL',
                            '--kill-whom=all', self.unit], env=self.env,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        else:
            self.path.joinpath('cgroup.kill').write_text('1')

    def close(self):
        if self.unit:
            subprocess.run(['systemctl', '--user', 'stop', self.unit], env=self.env,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        elif self.path:
            try:
                self.path.rmdir()
            except OSError:
                pass  # a populated group remains limited, never loosened


def _child_setup(resources, join=True):
    """Called only after fork, before exec; limits cover the host bridge too.
    `join` puts the process in a delegated group. A user scope is entered by
    systemd-run itself, so there the process only sets its own limits."""
    if join:
        resources.attach()
    for key, value in ((resource.RLIMIT_AS, ADDRESS_SPACE_KIB * 1024),
                       (resource.RLIMIT_CPU, CPU_SECONDS), (resource.RLIMIT_NOFILE, OPEN_FILES),
                       (resource.RLIMIT_FSIZE, FILE_SIZE_LIMIT_KIB * 1024), (resource.RLIMIT_CORE, 0)):
        resource.setrlimit(key, (value, value))


def _monitor(proc, resources, budget, timeout):
    deadline = time.monotonic() + min(timeout, 300)
    while True:
        rc = proc.poll()
        resource_reason = resources.reason()
        # systemd may collect an empty scope before the final poll. Its normal
        # child exit is still a normal exit; storage checks remain in force.
        if resource_reason == 'limits_unconfirmed':
            rc = proc.poll()  # close the exit-vs-scope-collection race
            if rc is not None:
                resource_reason = None
        reason = resource_reason or budget.reason() or _disk_floor(budget.paths)
        if not reason and rc is not None:
            # Signal deaths at kernel CPU/file limits get a fixed explanation.
            if rc in (-9, -24, -25, 137, 152, 153):
                return BUDGET_EXIT_CODES['command_limit']
            # Reserved codes belong to the monitor, not an arbitrary command.
            return 1 if rc in BUDGET_EXIT_CODES.values() else rc
        if not reason and time.monotonic() >= deadline:
            reason = 'wall_time'
        if reason:
            resources.kill()
            if proc.poll() is None:
                proc.kill()   # if the group kill did not end it, the cage process still must
            proc.wait()
            return BUDGET_EXIT_CODES[reason]
        time.sleep(CHECK_INTERVAL)


def resolve_rooms(being: str) -> dict:
    # SEC-003: the cage defends itself — never build a --bind to a path outside the
    # being's resolved home. This intentionally mirrors being_config.resolve_within
    # (resolve()+relative_to doctrine); keep the two in sync. Kept inline so the
    # cage stays self-contained (no being_config import). Assert BEFORE mkdir, so a
    # symlinked home/room can never be created-through or bound.
    if not being or ".." in being or "/" in being:
        raise ValueError(f"invalid being name: {being!r}")
    root = BEINGS_ROOT.resolve()
    base = root / being
    try:
        base.resolve().relative_to(root)              # reject a symlinked-out home
    except ValueError:
        raise ValueError("being home escapes BEINGS_ROOT")
    base_real = base.resolve()
    rooms = {k: base / k for k in ("Chamber", "Lattice", "Memory")}
    for k, p in rooms.items():
        try:
            p.resolve().relative_to(base_real)        # reject a symlinked-out room
        except ValueError:
            raise ValueError(f"{k} room escapes being home")
        if p.is_symlink():
            raise ValueError(f"{k} room is a symlink")
        p.mkdir(parents=True, exist_ok=True)          # safe to create now
    return rooms


def _write_settings(home: Path, chamber: Path, lattice: Path,
                    agent_id: str | None = None) -> None:
    """Letta Code's own files in the cage's throwaway HOME. None of this is the
    boundary — the cage is.

    settings.local.json — defense-in-depth (soft): scope Letta Code's own file
    tools to Chamber+Lattice. The hard outside-deny is the cage itself.

    settings.json (N7, 2026-10-09) — WHICH AGENT the headless client uses.
    Letta Code 0.25.11 takes its agent from `--agent`, else from the last
    session saved in the working directory or in ~/.letta/settings.json, else
    it CREATES a default agent. LETTA_AGENT_ID selects nothing there (it is
    only a fallback for the client's sub-commands and tools), so a run given
    the agent in the environment alone asked the door to create one, was
    refused, and ended 0 having taken no turn. `lastAgent` names the run's
    agent where the client reads it — off argv, like the env pipe (SEC-002),
    in a 0700 temp folder that is removed with the run. `createDefaultAgents:
    false` is written whether or not an agent was given: a client that cannot
    read its agent says "No agent found" and exits 1; it never asks to create
    one. The door admits only the run's own agent whatever a settings file
    says (SEC-001).

    hooks (H4R3) — `"hooks": {"disabled": true}` in this same file switches the
    client's command hooks off for the whole run. A hook is a shell command the
    client starts by itself when it is about to use a tool, and the Chamber (the
    working folder, which a being can write and which lasts between runs) is
    where it looks for hook files. Letta Code 0.25.11 decides in ONE place,
    areHooksDisabled (letta.js 158872-158901), that every hook event passes
    through (getHooksForEvent, 158903): a user-level `hooks.disabled` of true
    ends the question there, before the project and local files are looked at,
    and those two files can only ADD a disable, never lift one. The user-level
    setting is read once at start-up from this throwaway HOME and kept in
    memory (SettingsManager.initialize, 5215-5262); the client only writes back
    keys it changed itself (persistSettings, 5573-5600), and this HOME is
    removed with the run and written afresh by the next, so nothing a run
    writes can switch hooks on for a later run. (A command inside a run can
    rewrite this file for processes the client starts afterwards in the same
    run, but such a command already runs with the run's own limits.)

    sessionContextEnabled (H4R3) — the other command the client starts on its
    own. At the start of a run it tells the model where it is (time, device,
    and, when the working folder is a git folder, its branch and changes) and
    for that it runs `git status` there (letta.js 156471-156512, called from
    buildSessionContextReminder, 249446). Git reads the folder's own
    `.git/config`, which a being can write, and a `core.fsmonitor` line there
    makes `git status` run a command of the being's choosing. The harness
    (H15) showed it running in the cage. `false` stops the client asking git
    (the gate is 249450). The cost: the model is no longer given that
    start-of-run context (local time, device type, git summary).

    .bootstrapped (N7) — Letta Code's marker for "the server's base tools are
    registered". A fresh home has none, so every run asked the door
    POST /v1/tools/add-base-tools twice at start-up; the door refuses that
    (a caged run registers no tools) and the client only warned, twice, on
    stderr. With the marker it does not ask. (A healthy run's stderr is still
    not empty: the client's look for a stale approval, GET /v1/messages/{id},
    is not a route the door serves; it prints "Error getting resume data"
    and goes on.)"""
    import json
    d = home / ".letta"
    d.mkdir(parents=True, exist_ok=True)
    (d / "settings.local.json").write_text(json.dumps({
        "permissions": {"additionalDirectories": [str(chamber), str(lattice)]}
    }), encoding="utf-8")
    (d / ".bootstrapped").write_text("hands-cage\n", encoding="utf-8")
    settings: dict = {"createDefaultAgents": False, "hooks": {"disabled": True},
                      "sessionContextEnabled": False}
    if agent_id:
        settings = {"lastAgent": agent_id, **settings}
    fd = os.open(d / "settings.json", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(settings, fh)


def _api_key() -> str:
    """The cage's LETTA_API_KEY value: the per-run scope token handed in by the
    launcher via the HEARTH_HANDS_TOKEN env var, else the static DUMMY_KEY for
    direct-CLI use. The proxy resolves a per-run token to the ONE agent this run
    may reach (SEC-001); a dummy is denied unless a token/override is present."""
    return os.environ.get("HEARTH_HANDS_TOKEN") or DUMMY_KEY


def _cage_env() -> dict[str, str]:
    """In-cage env delivered OFF argv via the `--args FD` payload. LETTA_API_KEY is
    the SEC-001 per-run scope token (or the static DUMMY_KEY for direct-CLI use).
    LETTA_AGENT_ID (SEC-002) is the run's agent — handed in by the launcher as
    HEARTH_HANDS_AGENT_ID so it never rides argv. Both ride the SAME pipe.
    N7: the variable alone does NOT select the agent — headless letta-code
    0.25.11 reads it only for its sub-commands and tools — so run() also names
    the agent in the throwaway home's settings (_write_settings)."""
    env = {"LETTA_API_KEY": _api_key()}
    agent_id = os.environ.get("HEARTH_HANDS_AGENT_ID")
    if agent_id:
        env["LETTA_AGENT_ID"] = agent_id
    return env


def _args_fd_payload(env) -> bytes:
    """NUL-separated bwrap `--setenv NAME VALUE` triples carrying cage env, fed to
    bwrap via `--args FD` so NO value ever appears on the command line (SEC-002).
    bwrap 0.11.0 has no --setenv-from-host, but `--args FD` parses args from a pipe.
    Accepts a {NAME: VALUE} dict (the SEC-002 multi-env form); a bare str is treated
    as the LETTA_API_KEY value (back-compat). Order is preserved (LETTA_API_KEY
    first, then LETTA_AGENT_ID), all after --clearenv so they survive."""
    if isinstance(env, str):
        env = {"LETTA_API_KEY": env}
    out = b""
    for name, value in env.items():
        out += b"--setenv\0" + name.encode() + b"\0" + str(value).encode() + b"\0"
    return out


def _build_bwrap_argv(args_fd: int, chamber: Path, lattice: Path, memory: Path,
                      home: Path, bridge_dir: Path, cage_boot: str,
                      command: list[str]) -> list[str]:
    """The bwrap argv. LETTA_API_KEY is NOT here — it is delivered env-to-env via
    `--args args_fd` (see _args_fd_payload), so no secret rides on argv. Fences
    (--clearenv, the Chamber/Lattice/Memory binds, --unshare-all/proxy-only netns)
    are unchanged; only the LETTA_API_KEY delivery moved off the command line."""
    install_binds = [arg for name in INSTALL_READ_SUBPATHS
                     for arg in ("--ro-bind", str(EVAL / name), str(EVAL / name))]
    return [
        "bwrap",
        "--clearenv",
        "--ro-bind", "/usr", "/usr", "--ro-bind", "/bin", "/bin",
        "--ro-bind", "/lib", "/lib", "--ro-bind", "/lib64", "/lib64",
        "--ro-bind", "/etc", "/etc",
        "--proc", "/proc", "--dev", "/dev", "--size", "67108864", "--tmpfs", "/tmp",
        "--bind", str(chamber), str(chamber),      # Chamber rw (cwd)
        "--bind", str(lattice), str(lattice),      # Lattice rw
        "--ro-bind", str(memory), str(memory),     # Memory ro
        *install_binds,                           # runtime only, no real HOME/config
        "--bind", str(home), "/home/core",         # writable throwaway HOME
        "--bind", str(bridge_dir), "/hbridge",     # bridge dir (forwarder + sock)
        "--setenv", "HOME", "/home/core",
        "--setenv", "USER", "core",
        "--setenv", "PATH", f"{NODE_BIN}:/usr/bin:/bin",
        "--setenv", "LETTA_BASE_URL", f"http://{PROXY_HOST}:{PROXY_PORT}",
        # N7: Letta Code's telemetry OFF. With it on, the client installs its
        # own uncaughtException / unhandledRejection handlers, which SWALLOW a
        # fatal start-up error: the run ended 0 with nothing on stderr (what
        # the 2026-10-09 rehearsal saw). Off, the same error ends 1 with its
        # text in the run's stderr.log. It also stops the client's telemetry
        # attempts (unreachable from the cage anyway) and its /v1/health
        # version check, which Letta answers with a redirect the door reports
        # as an upstream error on every run.
        "--setenv", "LETTA_CODE_TELEM", "0",
        # LETTA_API_KEY (the per-run scope token) is injected here FROM the fd,
        # value off-argv (SEC-002). Positioned after --clearenv so it survives.
        "--args", str(args_fd),
        "--chdir", str(chamber),
        "--unshare-all",                           # incl. net: own netns
        "--unshare-user",                          # required by --disable-userns
        "--die-with-parent", "--disable-userns",
        "--",
        "bash", "-c", _resource_boot() + cage_boot, "hands-cage",
    ] + command


def run(being: str, command: list[str], timeout: int = 300, *,
        extra_env: dict[str, str] | None = None,
        prompt_stdin: bytes | None = None) -> subprocess.CompletedProcess:
    try:
        resources = CageResources.acquire(
            [BEINGS_ROOT / being / 'Chamber', BEINGS_ROOT / being / 'Lattice'])
    except BudgetUnavailable:
        # No separate memory/process limit for this run, so there is no run: no
        # client, no cage, no host bridge, nothing made in the being's home.
        return subprocess.CompletedProcess(command, BUDGET_EXIT_CODES['isolation'])
    if not resources.io_throttle:
        print(THROTTLE_OFF_NOTE, file=sys.stderr, flush=True)
    with ExitStack() as cleanup:
        cleanup.callback(resources.close)
        rooms = resolve_rooms(being)
        chamber, lattice, memory = (rooms[k] for k in ('Chamber', 'Lattice', 'Memory'))
        cage_env = extra_env if extra_env is not None else _cage_env()
        br = Path(cleanup.enter_context(tempfile.TemporaryDirectory(prefix='hands-bridge-')))
        home = Path(cleanup.enter_context(tempfile.TemporaryDirectory(prefix='hands-home-')))
        (br / 'forwarder.py').write_text(_FORWARDER, encoding='utf-8')
        _write_settings(home, chamber, lattice,
                        cage_env.get('LETTA_AGENT_ID') if isinstance(cage_env, dict) else None)
        budget = RoomBudget([chamber, lattice, home, br])
        refusal = _disk_floor(budget.paths) or budget.reason()
        if refusal:
            return subprocess.CompletedProcess(command, BUDGET_EXIT_CODES[refusal])
        sock = br / 'bridge.sock'
        cage_boot = (
            '/usr/bin/python3 /hbridge/forwarder.py tcp2unix '
            f'{PROXY_HOST}:{PROXY_PORT} /hbridge/bridge.sock >/tmp/fwd.log 2>&1 & '
            'for i in $(seq 1 60); do /usr/bin/python3 -c '
            f"'import socket;socket.create_connection((\"{PROXY_HOST}\",{PROXY_PORT}),0.2).close()' "
            '2>/dev/null && break; sleep 0.1; done; exec "$@"'
        )
        args_r, args_w = os.pipe()
        cleanup.callback(os.close, args_r)
        with os.fdopen(args_w, 'wb') as pipe:
            pipe.write(_args_fd_payload(cage_env))
        argv = _build_bwrap_argv(args_r, chamber, lattice, memory, home, br, cage_boot, command)
        proc = subprocess.Popen(resources.argv(argv), pass_fds=(args_r,),
            env=resources.env, preexec_fn=partial(_child_setup, resources, not resources.unit),
            stdin=subprocess.PIPE if prompt_stdin is not None else None)
        def reap():
            try:
                resources.kill()
            finally:
                if proc.poll() is None:
                    proc.kill()
                proc.wait()
        # Kill all cgroup tasks BEFORE removing the writable scratch folders.
        cleanup.callback(reap)
        try:
            resources._scope_path()
            resources.verify_limits()
        except (OSError, subprocess.SubprocessError):
            # A process was started (it is ended by the cleanup above): not "could not start".
            return subprocess.CompletedProcess(argv, BUDGET_EXIT_CODES['limits_unconfirmed'])
        host_fwd = subprocess.Popen(
            ['/usr/bin/python3', str(br / 'forwarder.py'), 'unix2tcp',
             str(sock), f'{PROXY_HOST}:{PROXY_PORT}'], preexec_fn=partial(_child_setup, resources))
        # The bridge is included in the task/memory budget: connection flooding
        # cannot create unlimited host threads outside the cage's group.
        cleanup.callback(host_fwd.wait)
        cleanup.callback(host_fwd.kill)
        for _ in range(50):
            if sock.exists():
                break
            time.sleep(0.05)
        if prompt_stdin is not None:
            try:
                proc.stdin.write(prompt_stdin)
                proc.stdin.close()
            except BrokenPipeError:
                pass
        rc = _monitor(proc, resources, budget, timeout)
        return subprocess.CompletedProcess(argv, rc)


def main() -> int:
    ap = argparse.ArgumentParser(description="Run a command inside a being's hands cage.")
    ap.add_argument("--being", required=True)
    ap.add_argument("--timeout", type=int, default=300)
    ap.add_argument("command", nargs=argparse.REMAINDER,
                    help="-- <command> [args...] to run inside the cage")
    args = ap.parse_args()
    _ENTRY["being"] = args.being
    cmd = args.command
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        print("error: no command (use: --being NAME -- CMD ...)", file=sys.stderr)
        return 2
    def interrupted(_signum, _frame):
        raise CageStopped('Hands stopped')
    signal.signal(signal.SIGTERM, interrupted)
    result = run(args.being, cmd, timeout=args.timeout)
    reason = next((key for key, code in BUDGET_EXIT_CODES.items() if code == result.returncode), None)
    if reason:
        print(BUDGET_NOTES[reason], file=sys.stderr)
    return result.returncode


# What the entry boundary names if main() fails (OCT-04): stage + being name.
_ENTRY: dict = {"stage": "hands_cage", "being": None}


def entry() -> int:
    """OCT-04: the launcher's own failure ends in ONE bounded line in the run's
    stderr.log, never a traceback. No raw line (that log sits in the being's
    Hands folder) and no .env.letta read (the launcher never opens it)."""
    return error_surface.worker_entry(main, context=_ENTRY, raw_line=False)


if __name__ == "__main__":
    raise SystemExit(entry())
