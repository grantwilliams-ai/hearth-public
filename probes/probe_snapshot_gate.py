#!/usr/bin/env python3
"""Probe — _snapshot_gate behavior on default-OFF / explicit-id / flag-ON paths.

Exercises scripts/manage_router._snapshot_gate directly (module-level helper, no
Letta, no HTTP, no real entity). Uses a temp scratch dir to stand in for both
the probes_root and the SNAPSHOTS_ENTITIES_ROOT layout, so we can assert
exact-id verification + path-traversal hardening without touching /mnt/vault.

Run:
    python probes/probe_snapshot_gate.py

Cases:
  A1 — flag=False, no supplied id, no snap dir -> (None, None) (passthrough)
  A2 — flag=False, supplied id but no matching record -> (None, exact-id refusal)
  A3 — flag=False, supplied id with matching <id>/snapshot.json on disk AND
       intact recorded artifacts -> (id, None) (the HR-012 control)
  A4 — flag=False, supplied id with bad shape -> (None, "invalid shape") (no path leak)
  A5 — flag=True, no supplied id, snapshot_create.py mocked to return rc=1 -> (None, None)
       (best-effort: auto-snapshot fails open, never blocks the edit)

HR-012 (the supplied-id gate re-verifies artifacts, not just metadata): a
verified-ok snapshot.json can outlive its artifacts (snapshot trees are swept
manually), so the gate now stats + hashes the recorded af_artifact and
manifest_copy against the record's own stored_as/sha256/size_bytes before
accepting the id as preservation. Fail-closed, generic refusal, never echoing
paths/basenames/hashes (BUG-33). chat_export stays optional (verified only if
present). The AUTO path (FIP-2 best-effort) is untouched.
  A8  — verified-ok record, .af deleted after creation      -> refused
  A9  — verified-ok record, .af truncated (size mismatch)   -> refused
  A10 — verified-ok record, .af altered same-size (hash)    -> refused
  A11 — hostile stored_as ('../x', 'a/b') with a byte-perfect decoy planted at
        the traversal target -> refused on containment, no echo of the value
  A12 — verified-ok record missing its af_artifact stanza   -> refused (fail closed)

Prints PASS/FAIL per case and an overall result. Exits 0 if all pass, 1 otherwise.
"""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
SCRIPTS = REPO / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(REPO))

# Importing the module brings in _snapshot_gate, _SNAPSHOT_ID_OK, and the
# SNAPSHOTS_ENTITIES_ROOT constant. We patch SNAPSHOTS_ENTITIES_ROOT per case so
# the prepared_home branch can hit a scratch directory instead of /mnt/vault.
import manage_router  # noqa: E402  (sys.path adjusted above)


_results: list[tuple[str, bool, str]] = []


def _record(case: str, ok: bool, detail: str = "") -> None:
    _results.append((case, ok, detail))
    mark = "PASS" if ok else "FAIL"
    line = f"  [{mark}] {case}"
    if detail:
        line += f" — {detail}"
    print(line)


# Synthetic artifact bytes (HR-012). Tiny, hermetic, and obviously fake — the
# .af is a stand-in blob, never a real agent export.
_AF_BYTES = b'{"agent_file": "demo-entity", "version": "v2", "blocks": []}\n'
_MANIFEST_BYTES = b"schema_version: 1\nstatus: active\n"
_AF_NAME = "demo-entity.af"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _make_record(snap_parent: Path, snap_id: str, *,
                 overall: str = "ok", af_present: bool = True,
                 af_stored_as: str | None = None,
                 damage: str | None = None) -> None:
    """Create a recorded snapshot at snap_parent/<snap_id>/ with REAL synthetic
    artifacts — a small fake .af and a manifest.yaml, their TRUE sha256 and
    size_bytes recorded in snapshot.json (mirroring snapshot_create's record
    shape). The verification block defaults to a fully-verified record, which
    the gate requires for an explicit id (BUG-33). HR-012 knobs:

      af_stored_as — override the RECORDED stored_as only (hostile-containment
                     cases; the intact .af still lands under its real name and
                     the caller may plant a decoy at the traversal target).
      damage       — post-record artifact damage, applied AFTER the true
                     values are recorded (the stale-metadata accident class):
                       'af_missing'    delete the .af
                       'af_truncated'  rewrite it shorter (size mismatch)
                       'af_altered'    same size, different bytes (hash mismatch)
                       'no_af_stanza'  drop the af_artifact stanza entirely
    """
    d = snap_parent / snap_id
    d.mkdir(parents=True, exist_ok=True)
    (d / "manifest.yaml").write_bytes(_MANIFEST_BYTES)
    record: dict = {
        "snapshot_id": snap_id, "schema_version": 1,
        "manifest_copy": {"stored_as": "manifest.yaml",
                          "sha256": _sha256_bytes(_MANIFEST_BYTES),
                          "size_bytes": len(_MANIFEST_BYTES)},
        "chat_export": None,
        "verification": {"overall": overall, "af_present": af_present},
    }
    if af_present:
        (d / _AF_NAME).write_bytes(_AF_BYTES)
        record["af_artifact"] = {
            "af_present": True, "af_source": "existing_last_known",
            "stored_as": af_stored_as or _AF_NAME,
            "sha256": _sha256_bytes(_AF_BYTES),
            "size_bytes": len(_AF_BYTES)}
    else:
        record["af_artifact"] = {"af_present": False,
                                 "af_source": "existing_last_known"}
    if damage == "no_af_stanza":
        del record["af_artifact"]
    (d / "snapshot.json").write_text(json.dumps(record) + "\n",
                                     encoding="utf-8")
    if damage == "af_missing":
        (d / _AF_NAME).unlink()
    elif damage == "af_truncated":
        (d / _AF_NAME).write_bytes(_AF_BYTES[: len(_AF_BYTES) // 2])
    elif damage == "af_altered":
        (d / _AF_NAME).write_bytes(b"X" + _AF_BYTES[1:])


def case_a1(tmp: Path) -> None:
    """flag=False, no supplied id, no snap dir -> (None, None)."""
    probes_root = tmp / "probes"
    (probes_root / "demo-entity").mkdir(parents=True, exist_ok=True)
    with mock.patch.object(manage_router, "SNAPSHOTS_ENTITIES_ROOT",
                           tmp / "snapshots" / "entities"):
        # Default flag is False; do not patch config.
        snap_id, err = manage_router._snapshot_gate(
            "demo-entity", "probe", None, probes_root)
    ok = (snap_id is None and err is None)
    _record("A1 flag=False, no supplied id, no snap dir",
            ok, f"got ({snap_id!r}, {err!r})")


def case_a2(tmp: Path) -> None:
    """flag=False, supplied id but no record -> exact-id refusal."""
    probes_root = tmp / "probes"
    (probes_root / "demo-entity").mkdir(parents=True, exist_ok=True)
    with mock.patch.object(manage_router, "SNAPSHOTS_ENTITIES_ROOT",
                           tmp / "snapshots" / "entities"):
        snap_id, err = manage_router._snapshot_gate(
            "demo-entity", "probe",
            "20260531T000000_000000Z_deadbeef",  # well-formed but absent
            probes_root)
    expected = ("snapshot_id supplied but no matching snapshot "
                "record exists for this entity")
    ok = (snap_id is None and err == expected)
    _record("A2 flag=False, supplied id no record",
            ok, f"got ({snap_id!r}, {err!r})")


def case_a3(tmp: Path) -> None:
    """flag=False, supplied id with matching <id>/snapshot.json -> (id, None)."""
    probes_root = tmp / "probes"
    snap_parent = probes_root / "demo-entity" / "snapshots"
    snap_id_in = "20260531T120000_000000Z_a1b2c3d4"
    _make_record(snap_parent, snap_id_in)
    with mock.patch.object(manage_router, "SNAPSHOTS_ENTITIES_ROOT",
                           tmp / "snapshots" / "entities"):
        snap_id, err = manage_router._snapshot_gate(
            "demo-entity", "probe", snap_id_in, probes_root)
    ok = (snap_id == snap_id_in and err is None)
    _record("A3 flag=False, supplied id matches record",
            ok, f"got ({snap_id!r}, {err!r})")


def case_a6(tmp: Path) -> None:
    """BUG-33: an explicit id whose record is verification.overall != 'ok'
    (incomplete) must NOT satisfy the preservation gate."""
    probes_root = tmp / "probes"
    snap_parent = probes_root / "demo-entity" / "snapshots"
    snap_id_in = "20260531T130000_000000Z_c0ffee11"
    _make_record(snap_parent, snap_id_in, overall="incomplete")
    with mock.patch.object(manage_router, "SNAPSHOTS_ENTITIES_ROOT",
                           tmp / "snapshots" / "entities"):
        snap_id, err = manage_router._snapshot_gate(
            "demo-entity", "probe", snap_id_in, probes_root)
    ok = (snap_id is None and err is not None
          and "unverified or incomplete" in err)
    _record("A6 BUG-33 incomplete snapshot -> refused",
            ok, f"got ({snap_id!r}, {err!r})")


def case_a7(tmp: Path) -> None:
    """BUG-33: an explicit id whose record has af_present=false must NOT
    satisfy the preservation gate."""
    probes_root = tmp / "probes"
    snap_parent = probes_root / "demo-entity" / "snapshots"
    snap_id_in = "20260531T140000_000000Z_dddd0000"
    _make_record(snap_parent, snap_id_in, af_present=False)
    with mock.patch.object(manage_router, "SNAPSHOTS_ENTITIES_ROOT",
                           tmp / "snapshots" / "entities"):
        snap_id, err = manage_router._snapshot_gate(
            "demo-entity", "probe", snap_id_in, probes_root)
    ok = (snap_id is None and err is not None
          and "unverified or incomplete" in err)
    _record("A7 BUG-33 .af-less snapshot -> refused",
            ok, f"got ({snap_id!r}, {err!r})")


def case_a4(tmp: Path) -> None:
    """flag=False, supplied id with bad shape -> 'invalid shape', no path leak."""
    probes_root = tmp / "probes"
    (probes_root / "demo-entity").mkdir(parents=True, exist_ok=True)
    bad_ids = [
        "../escape",         # path traversal
        "a b",                # whitespace
        "id/with/slash",      # path separators
        ".hidden",            # leading dot
        "",                   # empty handled by the truthy check earlier; skip
    ]
    all_ok = True
    detail = []
    for bad in bad_ids:
        if not bad:
            continue
        with mock.patch.object(manage_router, "SNAPSHOTS_ENTITIES_ROOT",
                               tmp / "snapshots" / "entities"):
            snap_id, err = manage_router._snapshot_gate(
                "demo-entity", "probe", bad, probes_root)
        ok = (snap_id is None and err == "snapshot_id has an invalid shape")
        if not ok:
            all_ok = False
            detail.append(f"input={bad!r} got ({snap_id!r}, {err!r})")
        # Also check the offending input is NOT echoed in the error message.
        if err and bad in err:
            all_ok = False
            detail.append(f"input={bad!r} leaked into error message")
    _record("A4 flag=False, supplied id bad shape (no leak)",
            all_ok, "; ".join(detail) if detail else "rejected: ../escape, 'a b', "
                                                    "'id/with/slash', '.hidden'")


# The generic HR-012 refusal — fail-closed, never echoing paths/basenames/
# hashes (BUG-33 hygiene).
_ARTIFACT_REFUSAL = ("supplied snapshot's recorded artifacts are missing or "
                     "altered — cannot satisfy the preservation gate")


def _gate_supplied(tmp: Path, probes_root: Path, snap_id_in: str):
    with mock.patch.object(manage_router, "SNAPSHOTS_ENTITIES_ROOT",
                           tmp / "snapshots" / "entities"):
        return manage_router._snapshot_gate(
            "demo-entity", "probe", snap_id_in, probes_root)


def case_a8(tmp: Path) -> None:
    """HR-012: verified-ok record whose .af was deleted after creation ->
    refused (a metadata-only record is not preservation)."""
    probes_root = tmp / "probes"
    snap_parent = probes_root / "demo-entity" / "snapshots"
    snap_id_in = "20260716T080000_000000Z_a8a8a8a8"
    _make_record(snap_parent, snap_id_in, damage="af_missing")
    snap_id, err = _gate_supplied(tmp, probes_root, snap_id_in)
    ok = (snap_id is None and err == _ARTIFACT_REFUSAL)
    _record("A8 HR-012 missing .af behind a verified-ok record -> refused",
            ok, f"got ({snap_id!r}, {err!r})")


def case_a9(tmp: Path) -> None:
    """HR-012: verified-ok record whose .af was truncated after creation
    (size mismatch) -> refused."""
    probes_root = tmp / "probes"
    snap_parent = probes_root / "demo-entity" / "snapshots"
    snap_id_in = "20260716T090000_000000Z_a9a9a9a9"
    _make_record(snap_parent, snap_id_in, damage="af_truncated")
    snap_id, err = _gate_supplied(tmp, probes_root, snap_id_in)
    ok = (snap_id is None and err == _ARTIFACT_REFUSAL)
    _record("A9 HR-012 truncated .af (size mismatch) -> refused",
            ok, f"got ({snap_id!r}, {err!r})")


def case_a10(tmp: Path) -> None:
    """HR-012: verified-ok record whose .af was altered SAME-SIZE after
    creation (only the hash catches it) -> refused."""
    probes_root = tmp / "probes"
    snap_parent = probes_root / "demo-entity" / "snapshots"
    snap_id_in = "20260716T100000_000000Z_a10a10a1"
    _make_record(snap_parent, snap_id_in, damage="af_altered")
    snap_id, err = _gate_supplied(tmp, probes_root, snap_id_in)
    ok = (snap_id is None and err == _ARTIFACT_REFUSAL)
    _record("A10 HR-012 altered same-size .af (hash mismatch) -> refused",
            ok, f"got ({snap_id!r}, {err!r})")


def case_a11(tmp: Path) -> None:
    """HR-012: hostile stored_as in an otherwise verified-ok record -> refused
    on containment, even with a byte-perfect decoy PLANTED at the traversal
    target (so existence/size/hash could never save it); the offending value
    never leaks into the error."""
    probes_root = tmp / "probes"
    snap_parent = probes_root / "demo-entity" / "snapshots"
    hostile = {"../x": "20260716T110000_000000Z_a11a0001",
               "a/b": "20260716T110000_000000Z_a11a0002"}
    all_ok = True
    detail = []
    for stored_as, snap_id_in in hostile.items():
        _make_record(snap_parent, snap_id_in, af_stored_as=stored_as)
        decoy = snap_parent / snap_id_in / stored_as
        decoy.parent.mkdir(parents=True, exist_ok=True)
        decoy.write_bytes(_AF_BYTES)
        snap_id, err = _gate_supplied(tmp, probes_root, snap_id_in)
        if not (snap_id is None and err == _ARTIFACT_REFUSAL):
            all_ok = False
            detail.append(f"stored_as={stored_as!r} got ({snap_id!r}, {err!r})")
        if err and stored_as in err:
            all_ok = False
            detail.append(f"stored_as={stored_as!r} leaked into error message")
    _record("A11 HR-012 hostile stored_as -> refused on containment (no echo)",
            all_ok, "; ".join(detail) if detail else "rejected: '../x', 'a/b'")


def case_a12(tmp: Path) -> None:
    """HR-012: a verified-ok record MISSING its af_artifact stanza -> refused
    (fail closed — a record that cannot vouch for its artifacts is not
    preservation, whatever its verification block claims)."""
    probes_root = tmp / "probes"
    snap_parent = probes_root / "demo-entity" / "snapshots"
    snap_id_in = "20260716T120000_000000Z_a12a12a1"
    _make_record(snap_parent, snap_id_in, damage="no_af_stanza")
    snap_id, err = _gate_supplied(tmp, probes_root, snap_id_in)
    ok = (snap_id is None and err == _ARTIFACT_REFUSAL)
    _record("A12 HR-012 missing af_artifact stanza -> refused (fail closed)",
            ok, f"got ({snap_id!r}, {err!r})")


def case_a5(tmp: Path) -> None:
    """flag=True, snapshot_create.py mocked to rc=1 -> (None, None) (best-effort)."""
    probes_root = tmp / "probes"
    (probes_root / "demo-entity").mkdir(parents=True, exist_ok=True)

    # Patch the config flag to True for this case.
    import config as cfg
    with mock.patch.object(cfg, "SNAPSHOT_BEFORE_MUTATION", True), \
         mock.patch.object(manage_router, "SNAPSHOTS_ENTITIES_ROOT",
                           tmp / "snapshots" / "entities"), \
         mock.patch.object(manage_router.subprocess, "run") as mock_run:
        # Simulate the writer exiting nonzero.
        mock_run.return_value = mock.Mock(
            returncode=1, stdout="", stderr="boom: simulated failure")
        snap_id, err = manage_router._snapshot_gate(
            "demo-entity", "probe", None, probes_root)
    ok = (snap_id is None and err is None)
    _record("A5 flag=True, writer rc=1 (best-effort non-blocking)",
            ok, f"got ({snap_id!r}, {err!r})")


def case_fip2(tmp: Path) -> None:
    """FIP-2: the AUTO path records an auto-snapshot id ONLY when verification is
    'ok' (the same bar the supplied path enforces, BUG-33). rc=0 + incomplete (or a
    missing/unreadable verification line) -> (None, None) = proceed WITHOUT a
    snapshot (best-effort; the edit is NEVER blocked — err stays None, not a
    refusal). Only a verified-ok auto-snapshot's id is recorded as preservation."""
    probes_root = tmp / "probes"
    (probes_root / "demo-entity").mkdir(parents=True, exist_ok=True)
    import config as cfg

    def _gate_with_stdout(stdout: str):
        with mock.patch.object(cfg, "SNAPSHOT_BEFORE_MUTATION", True), \
             mock.patch.object(manage_router, "SNAPSHOTS_ENTITIES_ROOT",
                               tmp / "snapshots" / "entities"), \
             mock.patch.object(manage_router.subprocess, "run") as mock_run:
            mock_run.return_value = mock.Mock(returncode=0, stdout=stdout, stderr="")
            return manage_router._snapshot_gate(
                "demo-entity", "probe", None, probes_root)

    # F1 control (not too strict) — a verified-ok auto-snapshot IS recorded.
    sid, err = _gate_with_stdout("snapshot_id: snap-ok\nverification: ok\n")
    _record("FIP-2 F1 rc=0 + verification=ok -> records the id (control)",
            sid == "snap-ok" and err is None, f"got ({sid!r}, {err!r})")

    # F2 SAFETY (RED pre-fix) — an incomplete auto-snapshot is NOT recorded, and
    # the edit still proceeds (best-effort: (None, None), no refusal error).
    sid, err = _gate_with_stdout("snapshot_id: snap-inc\nverification: incomplete\n"
                                 "af: NONE (incomplete)\n")
    _record("FIP-2 F2 rc=0 + verification=incomplete -> (None, None), id NOT "
            "recorded (best-effort, not blocked)", sid is None and err is None,
            f"got ({sid!r}, {err!r})")

    # F3 fail-closed — a missing/unreadable verification line reads NOT ok.
    sid, err = _gate_with_stdout("snapshot_id: snap-nover\ndirectory: d\n")
    _record("FIP-2 F3 rc=0 + NO verification line -> fail closed (None, None)",
            sid is None and err is None, f"got ({sid!r}, {err!r})")


def main() -> int:
    print("Probe — _snapshot_gate (manage_router)")
    with tempfile.TemporaryDirectory(prefix="probe-snap-gate-") as raw:
        tmp = Path(raw)
        case_a1(tmp)
        case_a2(tmp)
        case_a3(tmp)
        case_a6(tmp)
        case_a7(tmp)
        case_a4(tmp)
        case_a8(tmp)
        case_a9(tmp)
        case_a10(tmp)
        case_a11(tmp)
        case_a12(tmp)
        case_a5(tmp)
        case_fip2(tmp)

    total = len(_results)
    passed = sum(1 for _, ok, _ in _results if ok)
    failed = total - passed
    print()
    print(f"Overall: {passed}/{total} passed, {failed} failed.")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
