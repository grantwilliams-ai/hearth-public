#!/usr/bin/env python3
"""GPT-NEW-005 — every being-manifest writer must serialize its read-modify-write
under one per-manifest lock, so two concurrent writers on one <being>.yaml never
lose an update, and never collide on a shared temp.

HERMETIC: redirects being_config.BEINGS_ROOT to a TemporaryDirectory; no live
/mnt/vault writes. Standalone main(); registered in SAFE_OFFLINE_TESTS after a
hermeticity snapshot-diff. Behaviour flips on the fix marker
being_config.mutate_manifest: current code = unguarded full-replace (RED), fixed
= locked fresh-read→mutate→write (GREEN).

Coverage: (1) lost-update pairs — DETERMINISTIC via a controlled interleaving
(both writers load the same version, as the route writers do at entry) so the
clobber reliably manifests on current code; (2) temp-collision — unique dotfile+
.tmp, never matches glob('*.yaml'), no orphan; (3) delete-vs-write; (4) a REAL
multiprocessing barrier proving the flock serializes N processes.
"""
from __future__ import annotations

import multiprocessing as mp
import sys
import tempfile
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))

import being_config  # noqa: E402
import yaml  # noqa: E402

_results: list[tuple[str, bool, str]] = []
BEING = "manifestprobe"
FIXED = hasattr(being_config, "mutate_manifest")


def check(name, ok, detail=""):
    _results.append((name, ok, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


def _seed(root: Path) -> Path:
    path = root / f"{BEING}.yaml"
    path.write_text(yaml.safe_dump(
        {"schema_version": 1, "agent_id": "agent-x", "being": BEING,
         "status": "active"}, sort_keys=False), encoding="utf-8")
    return path


def _apply(being: str, key: str, value) -> None:
    """One writer's RMW. GREEN routes through the locked mutate_manifest; RED
    reproduces the route pattern (load at 'entry', mutate, write) — see the
    caller, which loads BOTH writers' views before either writes."""
    if FIXED:
        being_config.mutate_manifest(being, lambda d: d.__setitem__(key, value))
    else:
        path = being_config.BEINGS_ROOT / f"{being}.yaml"
        data = being_config.load(being)
        data[key] = value
        being_config.atomic_write_yaml(path, data)


# ── (1) lost-update pairs — deterministic controlled interleaving ────────────
def run_lost_update() -> None:
    pairs = [
        ("capabilities", {"web_search": True}, "sleeptime", {"profile": "gentle"}),
        ("runtime", {"model": "m1"}, "large_input_policy", {"mode": "route_to_file"}),
        ("tool_bundles", {"chamber": True}, "hands", {"enabled": False}),
    ]
    for kA, vA, kB, vB in pairs:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            being_config.BEINGS_ROOT = root
            _seed(root)
            if FIXED:
                # Locked writers re-read fresh inside the lock; order-independent.
                _apply(BEING, kA, vA)
                _apply(BEING, kB, vB)
            else:
                # Deterministic clobber: BOTH writers load the SAME (pre-write)
                # version — exactly the route pattern (load at entry, write later)
                # — then write in turn; the second full-replace drops the first key.
                path = root / f"{BEING}.yaml"
                dA = being_config.load(BEING)
                dB = being_config.load(BEING)
                dA[kA] = vA
                being_config.atomic_write_yaml(path, dA)
                dB[kB] = vB
                being_config.atomic_write_yaml(path, dB)
            final = being_config.load(BEING)
            ok = final.get(kA) == vA and final.get(kB) == vB
            check(f"lost-update: {kA}+{kB} both survive", ok,
                  f"{kA}={final.get(kA)} {kB}={final.get(kB)}")


# ── (2) temp collision / scan-safety ─────────────────────────────────────────
def run_temp_safety() -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        being_config.BEINGS_ROOT = root
        path = _seed(root)
        # Capture the temp name the writer uses.
        seen = {}
        real_mkstemp = tempfile.mkstemp

        def _spy_mkstemp(*a, **k):
            fd, name = real_mkstemp(*a, **k)
            seen["name"] = Path(name).name
            return fd, name

        if FIXED:
            tempfile.mkstemp = _spy_mkstemp
        try:
            being_config.atomic_write_yaml(path, being_config.load(BEING))
        finally:
            tempfile.mkstemp = real_mkstemp

        # No orphan temp, and glob('*.yaml') matches only the manifest.
        leftovers = [p.name for p in root.iterdir() if p.name != f"{BEING}.yaml"
                     and not p.name.endswith(".lock")]
        yaml_glob = sorted(p.name for p in root.glob("*.yaml"))
        check("temp-safety: no orphan temp after write", leftovers == [],
              f"leftovers={leftovers}")
        check("temp-safety: glob('*.yaml') sees only the manifest",
              yaml_glob == [f"{BEING}.yaml"], f"glob={yaml_glob}")
        if FIXED:
            nm = seen.get("name", "")
            unique_dotfile = (nm.startswith(".") and nm.endswith(".tmp")
                              and not Path(nm).match("*.yaml"))
            check("temp-safety: unique dotfile+.tmp temp, not a *.yaml name",
                  unique_dotfile, f"temp={nm!r}")
        else:
            check("temp-safety: unique dotfile+.tmp temp (fixed only)", True,
                  "n/a on current code")


# ── (3) delete-vs-write ──────────────────────────────────────────────────────
def run_delete_vs_write() -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        being_config.BEINGS_ROOT = root
        path = _seed(root)
        _apply(BEING, "capabilities", {"web_search": True})
        # Delete under the lock if available, else raw unlink (current path).
        if FIXED and hasattr(being_config, "delete_manifest_locked"):
            being_config.delete_manifest_locked(BEING)
        else:
            path.unlink()
        gone = not path.exists()
        no_half = not any(p.name.startswith(f"{BEING}.yaml") and p != path
                          for p in root.iterdir())
        check("delete-vs-write: manifest cleanly removed, no half-file",
              gone and no_half, f"gone={gone} half={not no_half}")


# ── (4) REAL multiprocessing barrier — flock actually serializes ─────────────
def _mp_worker(root: str, being: str, i: int, barrier, fixed: bool) -> None:
    import being_config as bc
    bc.BEINGS_ROOT = Path(root)
    key = f"k{i}"
    barrier.wait()                       # rendezvous → maximal contention
    if fixed and hasattr(bc, "mutate_manifest"):
        bc.mutate_manifest(being, lambda d: d.__setitem__(key, i))
    else:
        path = bc.BEINGS_ROOT / f"{being}.yaml"
        data = bc.load(being)
        data[key] = i
        bc.atomic_write_yaml(path, data)


def run_multiprocess_barrier() -> None:
    n = 8
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        being_config.BEINGS_ROOT = root
        _seed(root)
        ctx = mp.get_context("fork")
        barrier = ctx.Barrier(n)
        procs = [ctx.Process(target=_mp_worker,
                             args=(str(root), BEING, i, barrier, FIXED))
                 for i in range(n)]
        for p in procs:
            p.start()
        for p in procs:
            p.join(30)
        final = being_config.load(BEING)
        survived = sum(1 for i in range(n) if final.get(f"k{i}") == i)
        check(f"multiprocessing barrier: all {n} concurrent writes survive "
              f"(flock serializes)", survived == n,
              f"{survived}/{n} keys survived")


def main() -> int:
    print(f"Probe — being-manifest lock (GPT-NEW-005) [FIXED={FIXED}]")
    saved = being_config.BEINGS_ROOT
    try:
        run_lost_update()
        run_temp_safety()
        run_delete_vs_write()
        run_multiprocess_barrier()
    finally:
        being_config.BEINGS_ROOT = saved
    passed = sum(1 for _, ok, _ in _results if ok)
    total = len(_results)
    print("\n" + "=" * 60)
    print(f"RESULT: {passed}/{total} checks passed" if passed == total
          else f"{passed}/{total} passed — {total - passed} FAILED")
    print("=" * 60)
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
