#!/usr/bin/env python3
"""Probe — restore-proof large_input_policy round-trip units (GPT-NEW-016).

Hermetic: pure-function + faked-urllib checks against the two restore-proof CLIs
in-process — no live Letta, no live Hearth route, no live ComfyUI, no /mnt/vault
write (the capture side reads a manifest under a tempfile.TemporaryDirectory that
rpc.BEINGS_ROOT is redirected to; the restore side's HTTP call is stubbed).

The gap (GPT-NEW-016): restore_proof_capture._input_policy accepted only
allow|block, so an explicit `route_to_file` policy (the shipping default)
collapsed to None and the pre/post proof PASSED while the policy was lost;
restore_proof_restore's --policy-mode likewise rejected route_to_file and a
requested-but-failed re-apply was non-fatal (silent pass).

  A — capture preserves EVERY supported mode + threshold (route_to_file was the
      RED); junk/absent still redacts to None (not-too-strict control).
  B — restore accepts every mode (shared INPUT_POLICY_MODES) and _reapply_policy
      carries route_to_file + threshold through to the gated route.
  C — fail-closed: a REQUESTED policy re-apply that did not succeed reads
      INCOMPLETE (the restore returns nonzero), a not-requested one does not.

Run:
    python probes/probe_restore_proof_policy_units.py
"""
from __future__ import annotations

import json
import sys
import tempfile
import urllib.request
from pathlib import Path

import yaml

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))

import restore_proof_capture as rpc   # noqa: E402
import restore_proof_restore as rpr   # noqa: E402

_fails = 0


def check(label: str, cond: bool, detail: str = "") -> None:
    global _fails
    if not cond:
        _fails += 1
    print(f"  {'PASS' if cond else 'FAIL'}  {label}" + (f"  — {detail}" if detail else ""))


def _write_manifest(beings_root: Path, name: str, policy: dict | None) -> None:
    doc: dict = {"agent_id": "x"}
    if policy is not None:
        doc["large_input_policy"] = policy
    (beings_root / f"{name}.yaml").write_text(yaml.dump(doc), encoding="utf-8")


def main() -> int:
    print("Probe — restore-proof large_input_policy round-trip units (GPT-NEW-016)")
    saved_beings = rpc.BEINGS_ROOT
    with tempfile.TemporaryDirectory() as td:
        beings = Path(td) / "beings"
        beings.mkdir(parents=True, exist_ok=True)
        rpc.BEINGS_ROOT = beings
        try:
            # ── A — capture preserves every mode + threshold ─────────────────
            _write_manifest(beings, "b-allow", {"mode": "allow", "threshold": 5000})
            got = rpc._input_policy("b-allow")
            check("A01 allow + threshold survives capture",
                  got == {"mode": "allow", "threshold": 5000}, str(got))

            _write_manifest(beings, "b-block", {"mode": "block", "threshold": 12345})
            got = rpc._input_policy("b-block")
            check("A02 block + threshold survives capture",
                  got == {"mode": "block", "threshold": 12345}, str(got))

            # the RED case: route_to_file collapsed to None pre-fix
            _write_manifest(beings, "b-rtf", {"mode": "route_to_file", "threshold": 195312})
            got = rpc._input_policy("b-rtf")
            check("A03 route_to_file + threshold survives capture (the gap)",
                  got == {"mode": "route_to_file", "threshold": 195312}, str(got))

            # mode preserved even when threshold absent
            _write_manifest(beings, "b-rtf2", {"mode": "route_to_file"})
            got = rpc._input_policy("b-rtf2")
            check("A04 route_to_file preserved with no threshold",
                  got == {"mode": "route_to_file", "threshold": None}, str(got))

            # not-too-strict: an unknown/junk mode still redacts to None
            _write_manifest(beings, "b-junk", {"mode": "wat", "threshold": 7})
            got = rpc._input_policy("b-junk")
            check("A05 an unknown mode still redacts to None (control)",
                  got == {"mode": None, "threshold": 7}, str(got))
        finally:
            rpc.BEINGS_ROOT = saved_beings

    # ── B — restore accepts every mode + carries route_to_file through ───────
    cap_modes = getattr(rpc, "INPUT_POLICY_MODES", ())
    res_modes = getattr(rpr, "INPUT_POLICY_MODES", ())
    check("B01 restore + capture share the full mode set incl. route_to_file",
          set(res_modes) == {"allow", "block", "route_to_file"}
          and set(cap_modes) == set(res_modes),
          f"restore={res_modes} capture={cap_modes}")

    captured: dict = {}

    class _FakeResp:
        """R2-010: the fake now carries a BODY — the real route returns 200
        with applied:false on a soft failure, which a bodyless fake could
        never represent (the exact blind spot the retest flagged)."""

        def __init__(self, status: int, payload=None) -> None:
            self.status = status
            self._payload = payload

        def read(self) -> bytes:
            if isinstance(self._payload, (bytes, bytearray)):
                return bytes(self._payload)
            return json.dumps(self._payload if self._payload is not None
                              else {}).encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def _make_urlopen(status: int, payload=None):
        def _fake(req, timeout=None):
            captured["url"] = req.full_url
            captured["method"] = req.get_method()
            captured["body"] = json.loads(req.data.decode("utf-8"))
            return _FakeResp(status, payload)
        return _fake

    saved_urlopen = urllib.request.urlopen
    try:
        urllib.request.urlopen = _make_urlopen(200, {"applied": True})
        ok = rpr._reapply_policy("hearth-probe-x", "route_to_file", 195312,
                                 "http://127.0.0.1:8094")
        check("B02 _reapply_policy carries route_to_file + threshold to the route",
              ok is True and captured.get("method") == "POST"
              and "/large-input-policy/apply" in captured.get("url", "")
              and captured["body"].get("mode") == "route_to_file"
              and captured["body"].get("threshold") == 195312,
              f"ok={ok} body={captured.get('body')}")

        urllib.request.urlopen = _make_urlopen(500, {"applied": True})
        ok = rpr._reapply_policy("hearth-probe-x", "route_to_file", 195312,
                                 "http://127.0.0.1:8094")
        check("B03 _reapply_policy reports False on a non-200 (feeds fail-closed)",
              ok is False, f"ok={ok}")

        # R2-010: the route's DELIBERATE soft-failure shape — HTTP 200 with
        # applied:false (manifest write failed; nothing changed). The status
        # is not the verdict; the body is. RED pre-fix: True.
        urllib.request.urlopen = _make_urlopen(
            200, {"applied": False, "manifest_recorded": False})
        ok = rpr._reapply_policy("hearth-probe-x", "route_to_file", 195312,
                                 "http://127.0.0.1:8094")
        check("B04 R2-010: HTTP 200 + applied:false reads as NOT applied",
              ok is False, f"ok={ok} (RED: True)")

        urllib.request.urlopen = _make_urlopen(200, b"not json {")
        ok = rpr._reapply_policy("hearth-probe-x", "route_to_file", 195312,
                                 "http://127.0.0.1:8094")
        check("B05 R2-010: a 200 whose body can't confirm applied reads as "
              "NOT applied", ok is False, f"ok={ok} (RED: True)")

        # R2-010: a captured threshold:null round-trips — 'inherit' parses,
        # maps to null on the wire, and the route accepts null.
        tharg = getattr(rpr, "_threshold_arg", None)
        if tharg is None:
            check("B06 R2-010: 'inherit' threshold sentinel round-trips",
                  False, "helper absent (pre-fix)")
        else:
            urllib.request.urlopen = _make_urlopen(200, {"applied": True})
            ok = rpr._reapply_policy("hearth-probe-x", "route_to_file",
                                     None, "http://127.0.0.1:8094")
            bad = 0
            try:
                tharg("0")
                bad += 1
            except Exception:
                pass
            try:
                tharg("-5")
                bad += 1
            except Exception:
                pass
            check("B06 R2-010: 'inherit' threshold sentinel round-trips "
                  "(null on the wire; ints validated)",
                  tharg("inherit") == "inherit" and tharg("300") == 300
                  and bad == 0 and ok is True
                  and captured["body"].get("threshold") is None,
                  f"body={captured.get('body')} bad_accepted={bad}")
    finally:
        urllib.request.urlopen = saved_urlopen

    # ── C — fail-closed verdict: requested-but-failed re-apply is INCOMPLETE ──
    incomplete = getattr(rpr, "_policy_restore_incomplete", None)
    if incomplete is None:
        check("C fail-closed helper _policy_restore_incomplete exists", False,
              "missing (pre-fix)")
    else:
        check("C01 requested route_to_file + applied True → complete",
              incomplete("route_to_file", True) is False)
        check("C02 requested route_to_file + applied False → INCOMPLETE",
              incomplete("route_to_file", False) is True)
        check("C03 no policy requested → not incomplete",
              incomplete(None, None) is False)
        check("C04 requested but never marked applied (None) → INCOMPLETE (fail-closed)",
              incomplete("allow", None) is True)

    print()
    if _fails:
        print(f"FAIL — {_fails} restore-proof-policy check(s) failed")
        return 1
    print("PASS — all restore-proof-policy round-trip checks green")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
