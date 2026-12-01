#!/usr/bin/env python3
"""Probe — offline-suite marker guard units (GPT-5.6 re-review, 2026-07-15).

Hermetic: exercises run_offline_tests.py's broken-environment classifier and the
self-guarding marker writer in-process, against SYNTHETIC Result sets and a TMP
marker path. No subprocess, no real suite run, and the real
ops/.last_offline_suite.json is never touched.

Background: GPT-5.6's re-review ran the suite in a sandbox whose .venv/bin/python
resolved to Python 3.13 instead of the venv's 3.12.3, so yaml/httpx/fastapi were
absent and 59 tests failed at import. The wrapper nevertheless stamped {"pass": 8,
"fail": 59} into the durable House Vitals marker as if it were a verdict. The guard
here refuses to overwrite the marker on that broken-environment fingerprint and
records the interpreter version/path on a real run.

Run:
    python probes/probe_offline_suite_marker_guard_units.py

Cases:
  G00 all-PASS run                         -> NOT broken
  G01 a few real failures (real time)      -> NOT broken (a genuine red must record)
  G02 GPT's shape: 8/59, sub-0.1s, deps=F  -> broken (the literal regression)
  G03 mass instant failure, deps_ok=True   -> broken (backstop: bad first-party core)
  G04 mass instant failure, deps_ok=None   -> broken (backstop when probe unknown)
  G05 many failures but they took real time -> NOT broken (they actually ran)
  G06 deps_ok=False dominates even a green-looking result -> broken (definitive)
  M00 healthy write records pass/fail AND python + python_path
  M01 broken run leaves an EXISTING marker BYTE-UNCHANGED and reports loudly
  M02 broken run does NOT create a marker where none existed
  D00 CORE_TEST_DEPS probes letta_client (server.py imports it at module scope)
  E00 a well-formed .env.letta passes the preflight
  E01 an ABSENT .env.letta fails the preflight and the reason names the file
  E02 an .env.letta with no LETTA_SERVER_PASSWORD= line fails the preflight
  E03 a COMMENTED-OUT LETTA_SERVER_PASSWORD does not satisfy the preflight
  E04 a FAILING preflight's reason never echoes a secret-shaped value in the file
  E05 an EMPTY LETTA_SERVER_PASSWORD fails the preflight (server.py raises on it)
  E06 spaces around the '=' still pass (server.py's _load_env accepts them)
"""
from __future__ import annotations

import contextlib
import io
import json
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))

import run_offline_tests as rot  # noqa: E402  (sys.path adjusted above)

_fails = 0


def check(label: str, cond: bool, detail: str = "") -> None:
    global _fails
    if not cond:
        _fails += 1
    print(f"  {'PASS' if cond else 'FAIL'}  {label}" + (f"  — {detail}" if detail else ""))


def _res(status: str, seconds: float, n: int = 1) -> list:
    """n synthetic Result rows with the given status/duration."""
    return [
        rot.Result(command=f"probes/p{i}.py", status=status, seconds=seconds,
                   returncode=(0 if status == "PASS" else 1),
                   log_path=Path("/tmp/none"))
        for i in range(n)
    ]


# A well-formed interpreter report for the host's real Python (deps import fine).
GOOD_INTERP = {"requested": ".venv/bin/python", "version": "3.12.3",
               "executable": "/mnt/vault/work/hearth-dev/.venv/bin/python",
               "deps_ok": True, "deps_error": None}
# GPT's broken sandbox: .venv/bin/python actually reports 3.13 and can't import deps.
BAD_INTERP = {"requested": ".venv/bin/python", "version": "3.13.0",
              "executable": "/usr/bin/python3.13", "deps_ok": False,
              "deps_error": "ModuleNotFoundError: No module named 'yaml'"}


def main() -> int:
    root = Path(tempfile.mkdtemp(prefix="hearth-marker-guard-test-"))
    try:
        # ── Classifier ───────────────────────────────────────────────────────
        broken, _ = rot._looks_like_broken_environment(_res("PASS", 0.4, 67), True)
        check("G00 all-PASS run is NOT broken", broken is False)

        results = _res("PASS", 0.4, 64) + _res("FAIL", 1.5, 3)
        broken, _ = rot._looks_like_broken_environment(results, True)
        check("G01 a few real (slow) failures are NOT broken", broken is False)

        gpt_shape = _res("PASS", 0.03, 8) + _res("FAIL", 0.02, 59)
        broken, reason = rot._looks_like_broken_environment(gpt_shape, False)
        check("G02 GPT's 8/59 sub-0.1s deps=False IS broken", broken is True, reason)

        broken, reason = rot._looks_like_broken_environment(gpt_shape, True)
        check("G03 mass instant failure with deps_ok=True IS broken (backstop)",
              broken is True, reason)

        broken, _ = rot._looks_like_broken_environment(gpt_shape, None)
        check("G04 mass instant failure with deps_ok=None IS broken (backstop)",
              broken is True)

        slow_reds = _res("PASS", 0.4, 20) + _res("FAIL", 0.5, 40)
        broken, _ = rot._looks_like_broken_environment(slow_reds, True)
        check("G05 many failures that took real time are NOT broken", broken is False)

        broken, _ = rot._looks_like_broken_environment(_res("PASS", 0.4, 67), False)
        check("G06 deps_ok=False is broken even on a green-looking run", broken is True)

        # ── Writer: healthy path records interpreter identity ────────────────
        m0 = root / "healthy.json"
        wrote = rot._write_suite_marker(67, 0, _res("PASS", 0.4, 67), GOOD_INTERP, marker=m0)
        check("M00 healthy write returned True", wrote is True)
        payload = json.loads(m0.read_text(encoding="utf-8")) if m0.exists() else {}
        check("M00 marker records pass/fail", payload.get("pass") == 67 and payload.get("fail") == 0,
              str(payload))
        check("M00 marker records interpreter version", payload.get("python") == "3.12.3", str(payload))
        check("M00 marker records interpreter path", payload.get("python_path") == ".venv/bin/python",
              str(payload))

        # ── Writer: broken run leaves an EXISTING marker byte-unchanged ──────
        m1 = root / "existing.json"
        sentinel = b'{"at": "2026-07-14T09:00:00-04:00", "pass": 67, "fail": 0}'
        m1.write_bytes(sentinel)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            wrote = rot._write_suite_marker(8, 59, gpt_shape, BAD_INTERP, marker=m1)
        out = buf.getvalue()
        check("M01 broken write returned False (refused)", wrote is False)
        check("M01 existing marker is BYTE-UNCHANGED", m1.read_bytes() == sentinel,
              f"marker now = {m1.read_bytes()!r}")
        check("M01 refusal was reported loudly", "REFUSING" in out and "broken" in out.lower())
        check("M01 loud report names the interpreter mismatch", "3.13.0" in out, out)

        # ── Writer: broken run does not create a fresh marker ────────────────
        m2 = root / "absent.json"
        with contextlib.redirect_stdout(io.StringIO()):
            wrote = rot._write_suite_marker(8, 59, gpt_shape, BAD_INTERP, marker=m2)
        check("M02 broken write returned False", wrote is False)
        check("M02 no marker was created where none existed", not m2.exists())

        # ── Dependency probe covers what the tests actually import ───────────
        check("D00 CORE_TEST_DEPS probes letta_client", "letta_client" in rot.CORE_TEST_DEPS,
              str(rot.CORE_TEST_DEPS))

        # ── Env preflight (ACCEPTANCE-02) ────────────────────────────────────
        # Hermetic: every case passes an explicit tmp path, so the real
        # REPO_ROOT/.env.letta is never opened by this probe.
        good_env = root / "good.env"
        good_env.write_text(
            "# a comment\nPOSTGRES_USER=letta\nLETTA_SERVER_PASSWORD=not-a-real-secret\n",
            encoding="utf-8",
        )
        ok, why = rot._env_preflight(good_env)
        check("E00 a well-formed env file passes the preflight", ok is True, why)

        ok, why = rot._env_preflight(root / "does-not-exist.env")
        check("E01 an absent env file fails the preflight", ok is False)
        check("E01 the reason names the missing file", "does-not-exist.env" in why, why)

        # nokey.env carries a secret-SHAPED value under a different key, so E04
        # can assert redaction on a reason the preflight actually builds (a
        # PASSING preflight's reason is "", which no assertion could ever catch).
        no_key = root / "nokey.env"
        no_key.write_text(
            "POSTGRES_USER=letta\nPOSTGRES_PASSWORD=not-a-real-secret\nPOSTGRES_DB=letta\n",
            encoding="utf-8",
        )
        ok, why = rot._env_preflight(no_key)
        check("E02 an env file without the password key fails", ok is False)
        check("E02 the reason names the missing key",
              "LETTA_SERVER_PASSWORD" in why, why)
        check("E04 a failing reason never echoes a value from the file",
              "not-a-real-secret" not in why, why)

        commented = root / "commented.env"
        commented.write_text("#LETTA_SERVER_PASSWORD=not-a-real-secret\n", encoding="utf-8")
        ok, _ = rot._env_preflight(commented)
        check("E03 a commented-out password line does not satisfy the preflight",
              ok is False)

        # E05: the shape a re-run after `cp .env.letta.example .env.letta` has.
        # server.py:_load_env strips quotes and raises on a falsy value, so the
        # preflight must refuse here or the 19-failure false verdict survives.
        for label, body in (
            ("bare", "LETTA_SERVER_PASSWORD=\nPOSTGRES_USER=letta\n"),
            ("quoted", 'LETTA_SERVER_PASSWORD=""\n'),
            ("whitespace", "LETTA_SERVER_PASSWORD=   \n"),
        ):
            empty = root / f"empty-{label}.env"
            empty.write_text(body, encoding="utf-8")
            ok, why = rot._env_preflight(empty)
            check(f"E05 an empty password value ({label}) fails the preflight",
                  ok is False, why)
            check(f"E05 the reason for ({label}) says empty, not missing",
                  ok is False and "empty" in why.lower(), why)

        # E06: _load_env partitions on '=' then strips the key, so `KEY = value`
        # is a working env file. The preflight must not refuse what server accepts.
        spaced = root / "spaced.env"
        spaced.write_text("LETTA_SERVER_PASSWORD = not-a-real-secret\n", encoding="utf-8")
        ok, why = rot._env_preflight(spaced)
        check("E06 spaces around '=' still pass the preflight", ok is True, why)

    finally:
        shutil.rmtree(root, ignore_errors=True)

    print()
    if _fails:
        print(f"FAIL — {_fails} marker-guard check(s) failed")
        return 1
    print("PASS — all offline-suite marker-guard checks green")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
