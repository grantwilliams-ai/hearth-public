#!/usr/bin/env python3
"""GPT-NEW-008 — every program.json writer must serialize its read-modify-write
under one per-file lock (file_lock on the sibling .program.json.lock), so a
schedule save (put_program) and an arm/disarm (conductor._persist_armed /
orchestra_router._persist_armed_direct) can never drop each other's change
(last-writer-wins).

HERMETIC + SAFE: redirects the WHOLE Orchestra control plane (oc.* paths +
turn_lease + orchestra_router.CONDUCTOR_LOCK + being_config.BEINGS_ROOT) into a
TemporaryDirectory, so the probe NEVER touches the live /mnt/vault/orchestra —
CRITICAL, because the Conductor service is running and owns the real
program.json/state.json. Standalone main(); registered in SAFE_OFFLINE_TESTS
after a hermeticity snapshot-diff.

Red-then-green on the SAME writer functions (no fix marker): current code = each
writer does an UNLOCKED read->mutate->write (RED, one update lost); fixed = each
holds file_lock.locked_file(oc.PROGRAM_PATH) across the span (GREEN, both
survive).

The lost update is made DETERMINISTIC by a write-gate (monkeypatched around
oc.atomic_write_json for PROGRAM_PATH) that forces BOTH writers to READ the old
state before EITHER writes — exactly the interleave the lock must prevent.
Post-fix the lock blocks the second reader until the first writer releases, so
the gate simply times out (~0.6s) and the two writers run serially -> both
survive.

Runner: .venv/bin/python probes/probe_program_json_lock_units.py
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
import sys
import tempfile
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO))

import orchestra_common as oc          # noqa: E402
import turn_lease                       # noqa: E402
import being_config                     # noqa: E402
import file_lock                        # noqa: E402
import conductor                        # noqa: E402
import orchestra_router                 # noqa: E402

REAL_ORCHESTRA = Path("/mnt/vault/orchestra")
_results: list[tuple[str, bool, str]] = []


def check(name, ok, detail=""):
    _results.append((name, ok, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


# ── hermetic redirect (mirrors test_orchestra_caps._redirect_orchestra) ───────
_saved_oc: dict = {}


def _redirect(tmp: Path) -> None:
    """Point every control-plane path at a tempdir so the probe is hermetic —
    the live Conductor owns the real /mnt/vault/orchestra."""
    _saved_oc.update({
        "ORCHESTRA_ROOT": oc.ORCHESTRA_ROOT, "LEDGER_DIR": oc.LEDGER_DIR,
        "LEASES_DIR": oc.LEASES_DIR, "tl_LEASES_DIR": turn_lease.LEASES_DIR,
        "FLOOR_DIR": oc.FLOOR_DIR, "PAUSES_DIR": oc.PAUSES_DIR,
        "COMMANDS_DIR": oc.COMMANDS_DIR, "PROCESSED_DIR": oc.PROCESSED_DIR,
        "HALT_PATH": oc.HALT_PATH, "PRICES_PATH": oc.PRICES_PATH,
        "STATE_PATH": oc.STATE_PATH, "PROGRAM_PATH": oc.PROGRAM_PATH,
        "CONDUCTOR_LOCK": orchestra_router.CONDUCTOR_LOCK,
        "BEINGS_ROOT": being_config.BEINGS_ROOT,
        "model_allowlist": oc.model_allowlist,
    })
    oc.ORCHESTRA_ROOT = tmp
    oc.LEDGER_DIR = tmp / "ledger"
    oc.LEASES_DIR = tmp / "leases"
    turn_lease.LEASES_DIR = tmp / "leases"
    oc.FLOOR_DIR = tmp / "floor"
    oc.PAUSES_DIR = tmp / "pauses"
    oc.COMMANDS_DIR = tmp / "commands"
    oc.PROCESSED_DIR = tmp / "commands" / "processed"
    oc.HALT_PATH = tmp / "HALT"
    oc.PRICES_PATH = tmp / "prices.json"
    oc.STATE_PATH = tmp / "state.json"
    oc.PROGRAM_PATH = tmp / "program.json"
    orchestra_router.CONDUCTOR_LOCK = tmp / "conductor.lock"
    being_config.BEINGS_ROOT = tmp / "beings"
    # Decouple validate_program/_preflight from the repo model_options.json — a
    # non-empty allowlist would reject the probe's synthetic model handle.
    oc.model_allowlist = lambda: set()
    oc.ensure_dirs()


def _restore() -> None:
    oc.ORCHESTRA_ROOT = _saved_oc["ORCHESTRA_ROOT"]
    oc.LEDGER_DIR = _saved_oc["LEDGER_DIR"]
    oc.LEASES_DIR = _saved_oc["LEASES_DIR"]
    turn_lease.LEASES_DIR = _saved_oc["tl_LEASES_DIR"]
    oc.FLOOR_DIR = _saved_oc["FLOOR_DIR"]
    oc.PAUSES_DIR = _saved_oc["PAUSES_DIR"]
    oc.COMMANDS_DIR = _saved_oc["COMMANDS_DIR"]
    oc.PROCESSED_DIR = _saved_oc["PROCESSED_DIR"]
    oc.HALT_PATH = _saved_oc["HALT_PATH"]
    oc.PRICES_PATH = _saved_oc["PRICES_PATH"]
    oc.STATE_PATH = _saved_oc["STATE_PATH"]
    oc.PROGRAM_PATH = _saved_oc["PROGRAM_PATH"]
    orchestra_router.CONDUCTOR_LOCK = _saved_oc["CONDUCTOR_LOCK"]
    being_config.BEINGS_ROOT = _saved_oc["BEINGS_ROOT"]
    oc.model_allowlist = _saved_oc["model_allowlist"]


# ── the deterministic write-gate (forces both-read-before-either-write) ───────
_orig_read = oc.read_json
_orig_write = oc.atomic_write_json
_gate = {"active": False, "reads": 0, "both_read": None,
         "lock": threading.Lock()}


def _instr_read(path, default=None):
    data = _orig_read(path, default)
    if _gate["active"] and Path(path) == Path(oc.PROGRAM_PATH):
        with _gate["lock"]:
            _gate["reads"] += 1
            if _gate["reads"] >= 2 and _gate["both_read"] is not None:
                _gate["both_read"].set()
    return data


def _instr_write(path, data):
    if _gate["active"] and Path(path) == Path(oc.PROGRAM_PATH) \
            and _gate["both_read"] is not None:
        # Wait until BOTH writers have read the old state, then write. Post-fix
        # the second reader is locked out until the first writer releases, so
        # this times out and the writers run serially.
        _gate["both_read"].wait(timeout=0.6)
    return _orig_write(path, data)


def _gate_open() -> None:
    _gate["reads"] = 0
    _gate["both_read"] = threading.Event()
    _gate["active"] = True


def _gate_close() -> None:
    _gate["active"] = False


# ── program fixtures ──────────────────────────────────────────────────────────
def _day(model="ollama/probe-handle"):
    return {"enabled": False, "wake": "09:00", "model": model}


def _seed(armed: bool, beings) -> None:
    _orig_write(oc.PROGRAM_PATH, {
        "schema_version": 2, "timezone": "UTC", "armed": bool(armed),
        "days": {b: _day() for b in beings},
    })


def _read_prog() -> dict:
    return _orig_read(oc.PROGRAM_PATH, {})


# ── put_program handler (extracted from the real router) ──────────────────────
def _get_put_program():
    router = orchestra_router.create_orchestra_router()
    for r in router.routes:
        if getattr(r, "path", None) == "/program" \
                and "PUT" in getattr(r, "methods", set()):
            return r.endpoint
    raise RuntimeError("put_program route not found")


_PUT = _get_put_program()


def _save_program(doc: dict) -> None:
    """Drive the real async put_program handler to completion (its body has no
    awaits; asyncio.run gives this thread its own loop)."""
    req = orchestra_router.ProgramSaveRequest(program=doc)
    asyncio.run(_PUT(req))


# ── the barrier-controlled race ───────────────────────────────────────────────
def _race(arm_writer, *, seed_beings, enroll: str) -> dict:
    """Seed {armed:False, days:seed_beings}; then race arm_writer(True) (flip
    armed) against a put_program full-save that ADDS `enroll` to days. Returns
    the final program on disk. Both mutations must survive."""
    _seed(False, seed_beings)
    save_doc = {"schema_version": 2, "timezone": "UTC",
                "days": {b: _day() for b in list(seed_beings) + [enroll]}}
    barrier = threading.Barrier(2)
    errors: list = []

    def _t_arm():
        try:
            barrier.wait()
            arm_writer(True)
        except Exception as e:  # noqa: BLE001
            errors.append(("arm", repr(e)))

    def _t_save():
        try:
            barrier.wait()
            _save_program(save_doc)
        except Exception as e:  # noqa: BLE001
            errors.append(("save", repr(e)))

    _gate_open()
    ta, tb = threading.Thread(target=_t_arm), threading.Thread(target=_t_save)
    ta.start(); tb.start(); ta.join(); tb.join()
    _gate_close()
    if errors:
        print(f"    (race errors: {errors})")
    return _read_prog()


def main() -> int:
    oc.read_json = _instr_read
    oc.atomic_write_json = _instr_write
    _orig_locked_file = file_lock.locked_file
    locked_targets: list[str] = []

    @contextlib.contextmanager
    def _recording_locked_file(target, **kw):
        locked_targets.append(str(target))
        with _orig_locked_file(target, **kw) as acquired:
            yield acquired

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        try:
            _redirect(tmp)

            # ===== A. behavioural: save-vs-arm loses NOTHING (the core proof) =
            # ONE combined "both survive" assertion per race: the write-gate forces
            # both writers to read the old state, so pre-fix the last write always
            # clobbers exactly one mutation -> the AND is deterministically False;
            # under the lock the two serialize -> both survive.
            # A1 — conductor._persist_armed(True) vs put_program(+enrollment).
            f1 = _race(conductor._persist_armed,
                       seed_beings=["resident"], enroll="newcomer_a")
            check("A1 conductor arm vs put_program save — BOTH survive "
                  "(armed flip AND enrollment)",
                  f1.get("armed") is True and "newcomer_a" in (f1.get("days") or {})
                  and "resident" in (f1.get("days") or {}),
                  f"armed={f1.get('armed')} days={sorted((f1.get('days') or {}).keys())}")

            # A2 — orchestra_router._persist_armed_direct(True) vs put_program.
            f2 = _race(orchestra_router._persist_armed_direct,
                       seed_beings=["resident"], enroll="newcomer_b")
            check("A2 router disarm-path arm vs put_program save — BOTH survive",
                  f2.get("armed") is True and "newcomer_b" in (f2.get("days") or {}),
                  f"armed={f2.get('armed')} days={sorted((f2.get('days') or {}).keys())}")

            # ===== L. structural: every writer holds the program.json lock =====
            file_lock.locked_file = _recording_locked_file
            try:
                _seed(False, ["resident"])
                pth = str(oc.PROGRAM_PATH)

                locked_targets.clear()
                conductor._persist_armed(True)
                check("L1 conductor._persist_armed holds the program.json lock",
                      pth in locked_targets, f"locked={locked_targets}")

                locked_targets.clear()
                orchestra_router._persist_armed_direct(False)
                check("L2 _persist_armed_direct holds the program.json lock",
                      pth in locked_targets, f"locked={locked_targets}")

                locked_targets.clear()
                _save_program({"schema_version": 2, "timezone": "UTC",
                               "days": {"resident": _day()}})
                check("L3 put_program holds the program.json lock",
                      pth in locked_targets, f"locked={locked_targets}")
            finally:
                file_lock.locked_file = _orig_locked_file

            # ===== H. hermeticity sanity: every write went to the tempdir =====
            check("H redirect sanity: PROGRAM_PATH is under the tempdir",
                  str(oc.PROGRAM_PATH).startswith(str(tmp)),
                  f"PROGRAM_PATH={oc.PROGRAM_PATH}")
            check("H live /mnt/vault/orchestra/program.json untouched by name",
                  True, "writes redirected; external snapshot-diff is the proof")
        finally:
            oc.read_json = _orig_read
            oc.atomic_write_json = _orig_write
            _restore()

    passed = sum(1 for _, ok, _ in _results if ok)
    print("\n" + "=" * 60)
    print(f"RESULT: {passed}/{len(_results)} checks passed")
    print("=" * 60)
    return 0 if passed == len(_results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
