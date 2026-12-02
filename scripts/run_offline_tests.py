#!/usr/bin/env python3
"""Run the Hearth safe offline verification suite.

This wrapper intentionally excludes live probes, service checks, Docker,
systemd, voice/STT/TTS reachability, and transporter station smoke tests.
It runs each command with bytecode disabled and temp/cache output outside the
tracked source tree by default.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent

# Durable marker consumed by /api/health's House Vitals strip (INN-01). It records
# the LAST offline-suite verdict; a reader treats an absent marker as "never recorded".
SUITE_MARKER = REPO_ROOT / "ops" / ".last_offline_suite.json"

# A failing test that returns in under this many seconds almost never ran real
# assertions — it crashed at import time. A run where nearly every failure looks
# like this is the fingerprint of a broken interpreter environment (the wrong
# Python, missing third-party deps), NOT a product regression. See
# _looks_like_broken_environment / _write_suite_marker.
INSTANT_FAILURE_SECONDS = 0.1

# Third-party imports every safe-offline test needs. If the chosen interpreter
# cannot import these, the whole suite is invalid and its pass/fail counts are
# meaningless — GPT-5.6's 2026-07-15 sandbox hit exactly this (wrong host Python).
# letta_client belongs here [C-suite / ACCEPTANCE-01]: server.py imports it at
# module scope, and measured against this registry 40 of the 80 files die at
# import without it — but AFTER the slower fastapi import, so such a crash is
# never "instant" and the mass-instant-failure signal cannot catch it. Signal 1
# is the only one that sees this case.
CORE_TEST_DEPS = ("yaml", "httpx", "fastapi", "letta_client")

# A file that needs something this copy does not have (a runbook left out of the
# public copy, Git history, the free storage a harness insists on) skips just the
# checks that need it, prints "SKIP: <what it needed>" for each, and exits with
# this code when nothing else failed (probes/fixtures/offline_skip.py). It is
# reported as SKIP with those lines as its reason, and it is not a failure.
EXIT_SKIPPED = 77
SKIP_PREFIX = "SKIP: "

SAFE_OFFLINE_TESTS = [
    "probes/probe_hands_resource_budget_units.py",
    "probes/probe_hands_door_caps_units.py",
    "probes/probe_hands_request_shapes_units.py",
    "probes/probe_hands_command_permissions_units.py",
    "probes/probe_hands_mutation_receipts_units.py",
    "probes/probe_compaction_receipt_units.py",
    "scripts/test_conductor.py",
    "scripts/test_converse_spine.py",
    "scripts/test_letta_proxy_spine.py",
    "scripts/test_day_runtime.py",
    "scripts/test_daybook_reconcile.py",
    "scripts/test_health_timeout.py",
    "scripts/test_openai_facade.py",
    "scripts/test_ops_router_status.py",
    "scripts/test_orchestra_caps.py",
    "scripts/test_orchestra_watchdog.py",
    "scripts/test_post_restart_smoke.py",
    "scripts/test_probe_lifecycle.py",
    "scripts/test_run_session.py",
    "scripts/test_runtime_world.py",
    "scripts/test_telegram_bridge.py",
    "probes/probe_temporal_grounding_units.py",
    "probes/probe_context_weather_units.py",
    "probes/probe_eviction_truth_units.py",
    "probes/probe_weather_latch_units.py",
    "probes/probe_snapshot_gate.py",
    "probes/probe_filereader_units.py",
    "probes/probe_room_readers_units.py",
    "probes/probe_daybook_reader_units.py",
    "probes/probe_chamber_workspace_units.py",
    "probes/probe_chamber_ownership_units.py",
    "probes/probe_model_favorites_units.py",
    "probes/probe_api_roster_units.py",
    "probes/probe_openrouter_pin_units.py",
    "probes/probe_openrouter_fitness_units.py",
    "probes/probe_model_fitness_units.py",
    "probes/probe_swap_guard_units.py",
    "probes/probe_dispatcher_unknown_event_units.py",
    "probes/probe_last_snapshot_match_units.py",
    "probes/probe_large_input_policy_units.py",
    "probes/probe_sessions_switch_units.py",
    "probes/probe_wbc_stale_apply_units.py",
    "probes/probe_ui_legibility_floor_units.py",
    "probes/probe_conc001_mutation_lock_lease_units.py",
    "probes/probe_conc001_being_delete_lock_lease_units.py",
    "probes/probe_conc001_being_delete_cli_guard_units.py",
    "probes/probe_being_delete_turn_rows_units.py",
    "probes/probe_conc001_inprocess_routes_lock_lease_units.py",
    "probes/probe_guarded_mutation_parity_units.py",
    "probes/probe_settlement_ownership_units.py",
    "probes/probe_lounge_model_settle_units.py",
    "probes/probe_lounge_memory_save_units.py",
    "probes/probe_local_body_units.py",
    "probes/probe_place_read_units.py",
    "probes/probe_exact_name_limit_units.py",
    "probes/probe_lounge_history_send_units.py",
    "probes/probe_lounge_being_switch_units.py",
    "probes/probe_lounge_voice_default_units.py",
    "probes/probe_lounge_summary_error_units.py",
    "probes/probe_atomic_write_fsync_units.py",
    "probes/probe_hands_watcher_units.py",
    "probes/probe_hands_resident_units.py",
    "probes/probe_hands_stop_identity_units.py",
    "probes/probe_manage_readback_honesty_units.py",
    "probes/probe_tool_refresh_units.py",
    "probes/probe_tool_single_def_units.py",
    "probes/probe_life_log_containment_units.py",
    "probes/probe_tool_file_handback_units.py",
    "probes/probe_check_af_import_units.py",
    "probes/probe_paging_units.py",
    "probes/probe_model_swap_units.py",
    "probes/probe_parallel_tool_calls_units.py",
    "probes/probe_window_override_units.py",
    "probes/probe_session_export_argv_units.py",
    "probes/probe_export_lease_handdown_units.py",
    "probes/probe_session_liveness_units.py",
    "probes/probe_session_log_redaction_units.py",
    "probes/probe_session_control_publication_units.py",
    "probes/probe_manifest_lock_units.py",
    "probes/probe_park_oversized_race_units.py",
    "probes/probe_program_json_lock_units.py",
    "probes/probe_sleeptime_convergence_units.py",
    "probes/probe_sleeptime_hold_units.py",
    "probes/probe_day_cost_ceiling_units.py",
    "probes/probe_teardown_registrar_safety_units.py",
    "probes/probe_registrar_yaml_resolution_units.py",
    "probes/probe_err_a_converse_error_redaction_units.py",
    "probes/probe_err_b_management_error_redaction_units.py",
    "probes/probe_voice_error_redaction_units.py",
    "probes/probe_voice_probe_hermetic_units.py",
    "probes/probe_af_export_hardening_units.py",
    "probes/probe_pres002_restore_point_lock_truthful_units.py",
    "probes/probe_restore_point_one_job_units.py",
    "probes/probe_priv001_lounge_id_redaction_units.py",
    "probes/probe_priv002_proxy_log_redaction_units.py",
    "probes/probe_sec001_proxy_scope_units.py",
    "probes/probe_proxy_patch_policy_units.py",
    "probes/probe_sec003_path_containment_units.py",
    "probes/probe_sec002_hands_argv_units.py",
    "probes/probe_hands_no_turn_units.py",
    "probes/probe_hands_startup_harness.py",
    "probes/probe_hands_cage_door_scope_units.py",
    "probes/probe_orientation_render_units.py",
    "probes/probe_mailbox_router_units.py",
    "probes/probe_movein_legibility_units.py",
    "probes/probe_owui_parser_units.py",
    "probes/probe_transporter_movein_units.py",
    "probes/probe_transporter_wave_t_units.py",
    "probes/probe_transporter_target_model_units.py",
    "probes/probe_turn_registry_units.py",
    "probes/probe_warnings_ledger_units.py",
    "probes/probe_comfy_watcher_liveness_units.py",
    "probes/probe_comfy_watcher_outcomes_units.py",
    "probes/probe_warnings_dir_isolation_units.py",
    "probes/probe_vitals_age_grading_units.py",
    "probes/probe_image_tools_units.py",
    "probes/probe_image_mistral_tools_units.py",
    "probes/probe_being_image_route_units.py",
    "probes/probe_being_image_ingress_units.py",
    "probes/probe_inbox_note_units.py",
    "probes/probe_almanac_units.py",
    "probes/probe_restore_proof_policy_units.py",
    "probes/probe_orchestra_archived_filter_contract_units.py",
    "probes/probe_orchestra_console_units.py",
    "probes/probe_threshold_console_units.py",
    "probes/probe_offline_suite_marker_guard_units.py",
    "probes/probe_file_lock_strict_units.py",
    "probes/probe_lifecycle_lock_units.py",
    "probes/probe_residue_report_units.py",
    "probes/probe_archive_teardown_units.py",
    "probes/probe_primary_history_units.py",
    "probes/probe_history_pagination_units.py",
    "probes/probe_reply_model_units.py",
    "probes/probe_embed_router_units.py",
    "probes/probe_archival_bundle_units.py",
    "probes/probe_turn_store_units.py",
    "probes/probe_build_env_docs_units.py",
    "probes/probe_sync_packets_units.py",
    "probes/probe_letta_pg_dump_skip_units.py",
    "probes/probe_letta_pg_dump_publish_units.py",
    "probes/probe_cold_start_rollback_units.py",
    "probes/probe_warm_proxy_units.py",
    "probes/probe_memory_freeze_units.py",
    "probes/probe_warm_state_units.py",
    "probes/probe_llamacpp_roster_units.py",
    "probes/probe_admission_signals_units.py",
    "probes/probe_admission_occupied_units.py",
    "probes/probe_standing_note_units.py",
    "probes/probe_robot_tools_units.py",
    "probes/probe_web_fetch_guard_units.py",
    "probes/probe_blocks_in_view_units.py",
    "probes/probe_movein_turn_lease_units.py",
    "probes/probe_generation_retry_policy_units.py",
    "probes/probe_one_shot_writes_units.py",
    "probes/probe_instruction_wording_units.py",
    "probes/probe_crash_recovery_units.py",
    "probes/probe_hermetic_guard_units.py",
]


UNSAFE_TESTS = {
    "scripts/test_teardown_leak.py": "creates/deletes live probe or being state",
    "transporter/test_router_smoke.py": "writes transporter/stations under the source tree",
    "probes/probe_*.py": "most non-unit probes contact live Letta/Hearth or create vault artifacts",
    "voice/service checks": "contact live STT/TTS, Docker, systemd, or runtime services",
}


@dataclass
class Result:
    command: str
    status: str
    seconds: float
    returncode: int
    log_path: Path
    reason: str = ""


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--tmp-root",
        type=Path,
        default=Path("/tmp/hearth-offline-tests"),
        help="Root for TMPDIR, XDG cache, and logs. Default: /tmp/hearth-offline-tests",
    )
    parser.add_argument(
        "--python",
        type=Path,
        default=Path(sys.executable),
        help="Python interpreter to use for each test. Default: this interpreter",
    )
    return parser.parse_args()


def log_name(test_path: str) -> str:
    return test_path.replace("/", "_").replace(".", "_") + ".log"


def run_one(test_path: str, python: Path, env: dict[str, str], log_dir: Path) -> Result:
    log_path = log_dir / log_name(test_path)
    cmd = [str(python), test_path]
    # OCT-02: each test file gets its OWN tmp turn store. A test that breaks a
    # stream on purpose leaves that turn unresolved (as a real crash would), and
    # the turn lease then refuses its being; one file's fixture must never be
    # another file's refusal.
    store = Path(env.get("HEARTH_TURN_STORE", "")).parent
    env = dict(env)
    if store.name == "turn-store":
        env["HEARTH_TURN_STORE"] = str(store / f"{log_path.stem}.sqlite3")
    start = time.monotonic()
    proc = subprocess.run(
        cmd,
        cwd=REPO_ROOT,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    seconds = time.monotonic() - start
    log_path.write_text(proc.stdout, encoding="utf-8")
    reason = ""
    if proc.returncode == 0:
        status = "PASS"
    elif proc.returncode == EXIT_SKIPPED:
        status = "SKIP"
        said = [ln[len(SKIP_PREFIX):].strip() for ln in proc.stdout.splitlines()
                if ln.startswith(SKIP_PREFIX)]
        reason = "; ".join(dict.fromkeys(said)) or "(the file gave no SKIP: line)"
    else:
        status = "FAIL"
    return Result(test_path, status, seconds, proc.returncode, log_path, reason)


def _interpreter_report(python: Path) -> dict:
    """Ask the chosen interpreter to describe itself and prove it can import the
    suite's core dependencies.

    GPT-5.6's 2026-07-15 re-review ran the suite in a sandbox where
    .venv/bin/python resolved to a different host Python (3.13) than the venv was
    built for (3.12.3), so yaml/httpx/fastapi were absent and 59 tests failed at
    import — yet the wrapper still stamped an 8/59 verdict into the durable marker.
    This report is how we (a) record the interpreter that produced a verdict and
    (b) detect that exact broken-environment shape before it can corrupt the marker.

    Best-effort: on any probe failure we return deps_ok=None (unknown) so a healthy
    run whose probe merely hiccuped is never blocked from recording its result.
    """
    code = (
        "import json, sys\n"
        "info = {'version': sys.version.split()[0], 'executable': sys.executable}\n"
        "try:\n"
        f"    import {', '.join(CORE_TEST_DEPS)}  # noqa: F401\n"
        "    info['deps_ok'] = True\n"
        "except Exception as exc:\n"
        "    info['deps_ok'] = False\n"
        "    info['deps_error'] = f'{type(exc).__name__}: {exc}'\n"
        "print(json.dumps(info))\n"
    )
    report = {"requested": str(python), "version": None, "executable": None,
              "deps_ok": None, "deps_error": None}
    try:
        proc = subprocess.run(
            [str(python), "-c", code], text=True, capture_output=True, timeout=60,
        )
        report.update(json.loads((proc.stdout or "").strip().splitlines()[-1]))
    except Exception as e:  # noqa: BLE001 — a probe failure must not block a real run
        report["deps_error"] = f"could not probe interpreter: {type(e).__name__}: {e}"
    return report


ENV_FILE = REPO_ROOT / ".env.letta"
ENV_REQUIRED_KEY = "LETTA_SERVER_PASSWORD"


def _env_preflight(env_file: Path = ENV_FILE) -> tuple[bool, str]:
    """Is the env file the suite needs present at all? [ACCEPTANCE-02]

    19 of the registry files die when server.py raises at module scope because
    .env.letta is absent, or carries no LETTA_SERVER_PASSWORD, or carries one with
    an EMPTY value. 19/80 = 24% is under the broken-environment fail-ratio, and
    those crashes are not instant, so the classifier cannot recognise them — the
    run used to stamp a durable, false {"pass": 61, "fail": 19} verdict. Cheaper
    to refuse the run outright.

    The parse mirrors server.py's _load_env exactly, in both directions, because
    the only useful question here is "would server.py raise?":
      - an empty value must FAIL. `.env.letta.example` ships `LETTA_SERVER_PASSWORD=`
        with no value, so a re-run straight after copying the example — the very fix
        this wrapper's refusal banner recommends — is the likeliest way in.
      - `KEY = value` must PASS. _load_env partitions on '=' and strips the key, so
        that file works; refusing it would be a false refusal with a reason pointing
        at the line the operator is already staring at.
    Last assignment wins, as in _load_env's dict.

    No value ever leaves this function: only a boolean is carried out of the loop,
    and the reason names the file and the key, never the value. Comments never count.
    """
    if not env_file.is_file():
        return False, f"{env_file} is missing"
    try:
        text = env_file.read_text(encoding="utf-8", errors="replace")
    except Exception as e:  # noqa: BLE001 — unreadable is as fatal as absent
        return False, f"{env_file} could not be read ({type(e).__name__})"
    seen = False
    non_empty = False
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        if k.strip() == ENV_REQUIRED_KEY:
            seen = True
            non_empty = bool(v.strip().strip('"').strip("'"))
    if not seen:
        return False, f"{env_file} has no {ENV_REQUIRED_KEY}= line"
    if not non_empty:
        return False, f"{env_file} has an empty {ENV_REQUIRED_KEY}"
    return True, ""


def _looks_like_broken_environment(results: list["Result"], deps_ok) -> tuple[bool, str]:
    """Classify a run as broken-environment (the tests never really ran) vs.
    product-regression (the tests ran and found bugs).

    Two independent signals, either sufficient:
      1. deps_ok is False — the chosen interpreter cannot import the suite's core
         third-party deps. Definitive; this is GPT's exact wrong-Python case.
      2. Mass instant failure — most tests failed AND nearly all of those failures
         crashed in under INSTANT_FAILURE_SECONDS, i.e. at import time. Same
         fingerprint whether the cause is a missing dep or a broken first-party core
         module; either way the counts are not a trustworthy verdict.

    Deliberately conservative: a normal red result (a handful of real failures, or
    failures that take real time) is NEVER mistaken for a broken environment, so
    genuine regressions are still recorded honestly and turn the strip red.
    """
    total = len(results)
    if deps_ok is False:
        return True, (
            "the test interpreter cannot import the suite's core dependencies "
            f"({', '.join(CORE_TEST_DEPS)}) — almost certainly the wrong Python "
            "(e.g. a .venv symlink resolving to a different host interpreter)"
        )
    fails = [r for r in results if r.status == "FAIL"]
    if total == 0 or not fails:
        return False, ""
    instant = [r for r in fails if r.seconds < INSTANT_FAILURE_SECONDS]
    if len(fails) / total >= 0.5 and len(instant) / len(fails) >= 0.9:
        return True, (
            f"{len(fails)}/{total} tests failed and {len(instant)} of those crashed in "
            f"under {INSTANT_FAILURE_SECONDS:g}s — the fingerprint of tests failing at "
            "import time, not a real product regression"
        )
    return False, ""


def _write_suite_marker(
    passes: int,
    fails: int,
    results: list["Result"],
    interpreter: dict,
    *,
    marker: Path = SUITE_MARKER,
) -> bool:
    """Record the last suite result for the House Vitals strip [INN-01, FIXW8].

    Best-effort and side-effect-free by contract on the WRITE itself: a marker write
    can never fail a suite run — any write error is logged and swallowed, and this is
    called after the pass/fail tally is fixed. Atomic (tmp + os.replace) so a reader
    (/api/health) never sees a half-written file. The file is gitignored runtime
    state; /api/health reads it fail-open (absent -> null -> "never recorded").

    Robustness guard [GPT-5.6 re-review, 2026-07-15]: a run in a BROKEN interpreter
    environment must not stamp a durable verdict. If the run looks like a
    broken-environment run (see _looks_like_broken_environment), we REFUSE to
    overwrite the marker and report the mismatch loudly instead — the previous
    verdict is left intact rather than replaced with counts the tests never
    produced. On a real run we also record the interpreter version/path so every
    verdict is self-describing and a wrong-Python run is obvious at a glance.
    Returns True if the marker was written, False if the write was refused.
    """
    broken, reason = _looks_like_broken_environment(results, interpreter.get("deps_ok"))
    if broken:
        bar = "!" * 72
        print(f"\n{bar}")
        print("REFUSING to record an offline-suite marker: the test ENVIRONMENT is broken.")
        print(f"  Interpreter : {interpreter.get('requested')}")
        print(f"  Reports     : Python {interpreter.get('version')} "
              f"(executable {interpreter.get('executable')})")
        if interpreter.get("deps_error"):
            print(f"  Import probe: {interpreter.get('deps_error')}")
        print(f"  Why         : {reason}")
        print(f"  Marker      : {marker} left UNCHANGED (this run is not a real verdict).")
        print("  Fix         : re-run under the host's real .venv/bin/python (Python 3.12).")
        print(bar)
        return False
    tmp = marker.parent / (marker.name + ".tmp")
    try:
        payload = {
            "at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
            "pass": passes,
            "fail": fails,
            # Additive: files that skipped checks needing something this copy
            # lacks. Not failures; readers that know only pass/fail ignore it.
            "skip": sum(1 for r in results if r.status == "SKIP"),
            "python": interpreter.get("version"),
            "python_path": interpreter.get("requested"),
        }
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(tmp, marker)
    except Exception as e:  # noqa: BLE001 — bookkeeping must never affect the run
        print(f"(note: could not record the offline-suite marker: {type(e).__name__} "
              f"— the suite result is unaffected)")
    return True


def main() -> int:
    args = parse_args()

    # Preflight [ACCEPTANCE-02]: without the env file a quarter of the registry
    # dies at `import server` and the counts would be stamped as a product
    # regression. Refuse before running anything, and leave the marker alone.
    env_ok, env_why = _env_preflight()
    if not env_ok:
        bar = "!" * 72
        print(f"\n{bar}")
        print("REFUSING to run the offline suite: the Hearth env file is not in place.")
        print(f"  Why    : {env_why}")
        print("  Effect : 19 of the registry files import server.py, which raises at "
              "module scope without it — the counts would be a false regression.")
        print(f"  Marker : {SUITE_MARKER} left UNCHANGED (no verdict was produced).")
        print(f"  Fix    : copy .env.letta.example to .env.letta and fill in "
              f"{ENV_REQUIRED_KEY} (the example ships it blank), then re-run.")
        print(bar)
        return 2

    tmp_root = args.tmp_root.resolve()
    tmp_dir = tmp_root / "tmp"
    cache_dir = tmp_root / "xdg-cache"
    pip_cache_dir = tmp_root / "pip-cache"
    log_dir = tmp_root / "logs"
    warnings_dir = tmp_root / "warnings"
    for path in (tmp_dir, cache_dir, pip_cache_dir, log_dir, warnings_dir):
        path.mkdir(parents=True, exist_ok=True)
    # OCT-02: every run starts with empty turn stores — an unresolved fixture
    # turn from a previous run must never refuse a being in this one.
    shutil.rmtree(tmp_root / "turn-store", ignore_errors=True)
    (tmp_root / "turn-store").mkdir(parents=True, exist_ok=True)

    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["TMPDIR"] = str(tmp_dir)
    env["XDG_CACHE_HOME"] = str(cache_dir)
    env["PIP_CACHE_DIR"] = str(pip_cache_dir)
    # Warnings ledger (INN-01, Wave V): redirect the fail-soft counter dir to tmp
    # so any test that trips a fail-open site (e.g. _mailbox_unread) never writes
    # to the live Orchestra runtime tree. warnings_ledger reads this lazily.
    env["HEARTH_WARNINGS_DIR"] = str(warnings_dir)
    # OCT-02: the turn lease now reads the turn store on every acquire, the
    # producers write receipts into it, and server.py opens it at import-time
    # path resolution. Point all of them at a tmp store (one per test file —
    # run_one) so no test ever reads or writes the live
    # /mnt/vault/services/hearth-state/turns.sqlite3.
    env["HEARTH_TURN_STORE"] = str(tmp_root / "turn-store" / "turns.sqlite3")

    interpreter = _interpreter_report(args.python)
    print(f"Python: {args.python}")
    print(f"  reports Python {interpreter.get('version')} "
          f"(executable {interpreter.get('executable')}); "
          f"core deps import: {interpreter.get('deps_ok')}")
    if interpreter.get("deps_error"):
        print(f"  import probe: {interpreter.get('deps_error')}")
    print(f"Repo: {REPO_ROOT}")
    print(f"Temp root: {tmp_root}")
    print("Safe offline suite:")
    for test in SAFE_OFFLINE_TESTS:
        print(f"  - {test}")
    print("")

    results: list[Result] = []
    for test in SAFE_OFFLINE_TESTS:
        result = run_one(test, args.python, env, log_dir)
        results.append(result)
        print(
            f"{result.status:4} {result.command} "
            f"({result.seconds:.2f}s, rc={result.returncode}, log={result.log_path})"
        )
        if result.reason:
            print(f"     skipped: {result.reason}")

    print("\nClassified unsafe/not run by this wrapper:")
    for command, reason in UNSAFE_TESTS.items():
        print(f"UNSAFE {command}: {reason}")

    passes = sum(1 for result in results if result.status == "PASS")
    fails = sum(1 for result in results if result.status == "FAIL")
    skips = [result for result in results if result.status == "SKIP"]
    if skips:
        print("\nSkipped (needs something this copy or machine does not have; not a failure):")
        for result in skips:
            print(f"SKIP {result.command}: {result.reason}")
    print(f"\nSummary: PASS={passes} FAIL={fails} SKIP={len(skips)} BLOCKED=0 "
          f"UNSAFE={len(UNSAFE_TESTS)}")
    written = _write_suite_marker(passes, fails, results, interpreter)
    # A refused marker (broken environment) is not a clean pass even if `fails` is
    # somehow low — surface it in the exit code so a caller/CI notices.
    return 1 if fails or not written else 0


if __name__ == "__main__":
    raise SystemExit(main())
