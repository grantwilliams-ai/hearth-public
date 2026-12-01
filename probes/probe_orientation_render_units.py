#!/usr/bin/env python3
"""Offline unit checks for scripts/render_orientation.py (the Welcome Kit
renderer). Hermetic: BEINGS_ROOT is monkeypatched to a tmp dir on being_config;
manifests are synthetic; templates are the REAL orientation/templates/ set (so
token coverage is checked against the real CUSTOM_GROUPS) plus tmp clones for
the failure cases. No Letta, no vault writes, no network.

Covers:
  1. full token substitution against the real templates — zero unresolved
  2. unknown-token failure (loud, names the file)
  3. idempotent re-run — byte-identical second static pass
  4. containment — a symlinked home escaping BEINGS_ROOT is refused
  5. never-delete — a foreign file in the destination survives and is counted
  6. passport placeholders from a minimal manifest with no `passport:` key,
     unknown-subkey ignore, and no agent-id leak into the rendered text
  7. the transparent live-turns formula (round(window * 50 / 32768))
"""

from __future__ import annotations

import io
import os
import shutil
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO))

import being_config            # noqa: E402
import render_orientation as ro  # noqa: E402
import snapshot_create         # noqa: E402
import tool_manager            # noqa: E402

# Every run of the renderer also gathers the being's preservation facts from
# snapshot_create's three roots — unpatched, the LIVE backups, probes and
# snapshots folders. Until a section supplies its own (section 9 does), they
# point at folders that do not exist: a missing root simply yields no facts.
_NO_ROOT = Path(tempfile.gettempdir()) / "orientation-render-units-no-roots"
snapshot_create.LETTA_BACKUPS_ROOT = _NO_ROOT / "backups"
snapshot_create.PROBES_ROOT = _NO_ROOT / "probes"
snapshot_create.SNAPSHOTS_ENTITIES_ROOT = _NO_ROOT / "snapshots"

PASS = 0
FAIL = 0


def ok(label: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok  {label}")
    else:
        FAIL += 1
        print(f"  FAIL {label}  {detail}")


def _write_manifest(root: Path, name: str, extra: dict | None = None) -> None:
    lines = ["schema_version: 1", 'agent_id: "unit-test-agent-never-echo"']
    for k, v in (extra or {}).items():
        lines.append(f"{k}: {v}")
    (root / f"{name}.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _run_main(argv: list[str]) -> tuple[int, str]:
    """Run ro.main in-process; return (exit_code, stdout)."""
    buf = io.StringIO()
    try:
        with redirect_stdout(buf):
            rc = ro.main(argv)
    except SystemExit as e:  # die() path
        rc = int(e.code) if e.code is not None else 0
    return rc, buf.getvalue()


def main() -> int:
    real_templates = REPO / "orientation" / "templates"

    print("=== 1. token substitution against the REAL templates ===")
    ident = tool_manager.compute_ident("Kit Probe")
    ok("ident sanitizes as expected", ident == "kit_probe", ident)
    tmap = ro.build_token_map(ident)
    ok("token map is non-trivial (>= 26 registrar funcs)", len(tmap) >= 26, str(len(tmap)))
    ok("find_in_lattice present in map (Stage-3 fix)", "find_in_lattice" in tmap)
    rendered = ro.render_static(real_templates, tmap)
    ok("all ten canonical templates rendered", len(rendered) >= 10,
       ",".join(sorted(rendered)))
    leftovers = [n for n, t in rendered.items() if "{{tool:" in t]
    ok("zero unresolved tokens across the set", not leftovers, str(leftovers))
    braces = [n for n, t in rendered.items() if "{{" in t]
    ok("zero stray '{{' of any kind after substitution", not braces, str(braces))
    ok("a real per-being name landed (journal_write_kit_probe in 03)",
       "journal_write_kit_probe" in rendered["03_using_your_rooms.md"])

    print("=== 2. unknown token fails loudly ===")
    with tempfile.TemporaryDirectory() as td:
        bad_dir = Path(td) / "templates"
        shutil.copytree(real_templates, bad_dir)
        victim = bad_dir / "09_glossary_and_moving_in.md"
        victim.write_text(victim.read_text(encoding="utf-8")
                          + "\n{{tool:not_a_real_tool}}\n", encoding="utf-8")
        try:
            ro.render_static(bad_dir, tmap)
            ok("unknown token raises", False, "no exception")
        except ValueError as e:
            ok("unknown token raises", True)
            ok("error names the file + token",
               "09_glossary" in str(e) and "not_a_real_tool" in str(e), str(e))

    print("=== 3.-5. main(): idempotency, containment, never-delete ===")
    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / "beings"
        root.mkdir()
        with mock.patch.object(being_config, "BEINGS_ROOT", root):
            # -- 3. idempotent static re-run (also proves --static-only needs no Letta)
            _write_manifest(root, "kit-unit")
            (root / "kit-unit").mkdir()
            rc1, out1 = _run_main(["--being", "kit-unit", "--static-only"])
            ok("first static run exits 0", rc1 == 0, out1)
            dest = root / "kit-unit" / "Memory" / "orientation"
            first = {p.name: p.read_bytes() for p in dest.iterdir() if p.is_file()}
            ok("ten files written", len(first) == 10, str(sorted(first)))
            rc2, out2 = _run_main(["--being", "kit-unit", "--static-only"])
            second = {p.name: p.read_bytes() for p in dest.iterdir() if p.is_file()}
            ok("second run exits 0", rc2 == 0)
            ok("re-run is byte-identical", first == second)
            ok("summary reports sizes not contents",
               "bytes" in out1 and "# Start here" not in out1)

            # -- 5. never-delete: foreign file survives and is counted
            foreign = dest / "keepsake_from_before.md"
            foreign.write_text("a letter the Steward placed here\n", encoding="utf-8")
            rc3, out3 = _run_main(["--being", "kit-unit", "--static-only"])
            ok("run with foreign file exits 0", rc3 == 0)
            ok("foreign file survives", foreign.is_file())
            ok("foreign file content untouched",
               foreign.read_text(encoding="utf-8") == "a letter the Steward placed here\n")
            ok("foreign count reported", "foreign files left untouched: 1" in out3, out3)

            # -- 4. containment: a home symlinked outside BEINGS_ROOT is refused
            outside = Path(td) / "outside"
            outside.mkdir()
            _write_manifest(root, "kit-esc")
            os.symlink(outside, root / "kit-esc")
            rc4, _ = _run_main(["--being", "kit-esc", "--static-only"])
            ok("escaping home refused (nonzero exit)", rc4 != 0, str(rc4))
            ok("nothing written through the symlink",
               not (outside / "Memory").exists())

            # missing manifest fails closed
            rc5, _ = _run_main(["--being", "kit-none", "--static-only"])
            ok("absent manifest fails closed (nonzero exit)", rc5 != 0, str(rc5))

    print("=== 6. passport rendering (pure; synthetic live values) ===")
    options = {"api_models": [{"label": "Test Hosted 1", "value": "prov/handle-1"}],
               "local_models": [{"label": "Test Local 24B", "value": "ollama/test:24b"}]}
    live = {"model_handle": "ollama/test:24b", "context_window": 32768,
            "compaction": {"model": None, "sliding_window_percentage": 0.3,
                           "clip_chars": 50000, "has_custom_prompt": False}}
    minimal = {"schema_version": 1, "agent_id": "unit-test-agent-never-echo"}
    text = ro.build_passport(minimal, live, options)
    ok("placeholders when passport: absent", text.count(ro.PLACEHOLDER) == 2, text)
    ok("agent_id never leaks into the passport", "unit-test-agent-never-echo" not in text)
    ok("live handle resolves to the curated label", "Test Local 24B" in text)
    ok("menu carries both labels", "Test Hosted 1" in text and "Test Local 24B" in text)
    ok("turns estimate stated with the rule",
       "50 turns" in text and "round(window × 50 / 32768)" in text, text)
    ok("prompt reported as boolean only", "no custom prompt is set" in text)

    with_passport = dict(minimal)
    with_passport["passport"] = {"born_in": "an open web UI (OWUI)",
                                 "home_model": "a hosted 70B",
                                 "unknown_subkey": "ignored, not an error"}
    text2 = ro.build_passport(with_passport, live, options)
    ok("free-text lineage rendered", "an open web UI (OWUI)" in text2
       and "a hosted 70B" in text2)
    ok("unknown subkeys ignored", "unknown_subkey" not in text2
       and "ignored, not an error" not in text2)
    text3 = ro.build_passport(minimal,
                              {"model_handle": "prov/unlisted", "context_window": None,
                               "compaction": {}}, options)
    ok("unlisted handle rendered verbatim", "prov/unlisted" in text3)
    ok("unknown window -> honest no-estimate", "no live-turns estimate" in text3)

    print("=== 7. the live-turns formula ===")
    ok("32768 -> 50", ro.turns_estimate(32768) == 50, str(ro.turns_estimate(32768)))
    ok("200000 -> 305", ro.turns_estimate(200000) == 305, str(ro.turns_estimate(200000)))
    ok("64000 -> 98", ro.turns_estimate(64000) == 98, str(ro.turns_estimate(64000)))

    print("=== 8. refresh_generated — Living Files (INN-06) ===")
    import asyncio
    from types import SimpleNamespace as NS
    import manage_router as mr

    def _fake_client(window=32768, handle="prov/fake-model"):
        state = NS(llm_config=NS(handle=handle, model=None,
                                 context_window=window),
                   compaction_settings=None)
        return NS(agents=NS(retrieve=lambda agent_id: state))

    DECISIONS = [
        {"key": "journal", "category": "A_standard", "always_on": False,
         "status": "attached", "present_tools": ["journal_read_kit_live"],
         "label": "Journal"},
        {"key": "legacy_reader", "category": "B_memory", "always_on": False,
         "status": "attached",
         "present_tools": ["read_legacy_history_kit_live"],
         "label": "Memory readers"},
    ]

    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / "beings"
        root.mkdir()
        with mock.patch.object(being_config, "BEINGS_ROOT", root), \
             mock.patch.object(tool_manager, "read_state",
                               lambda c, n, a, i: {"bundles": DECISIONS}):
            # (a) kitless home: a mutation must not scatter kit files
            _write_manifest(root, "kit-nokit")
            (root / "kit-nokit").mkdir()
            r_nokit = ro.refresh_generated(_fake_client(), "kit-nokit", "agent-x")
            ok("kitless home -> no-op False, nothing created",
               r_nokit is False
               and not (root / "kit-nokit" / "Memory").exists())

            # (b) laid kit: first refresh writes both generated files
            _write_manifest(root, "kit-live")
            (root / "kit-live").mkdir()
            rc, _ = _run_main(["--being", "kit-live", "--static-only"])
            ok("kit laid for the refresh case", rc == 0)
            r1 = ro.refresh_generated(_fake_client(), "kit-live", "agent-x")
            dest = root / "kit-live" / "Memory" / "orientation"
            q, p = dest / ro.QUICKREF_NAME, dest / ro.PASSPORT_NAME
            ok("first refresh writes 90 + 91, returns True",
               r1 is True and q.is_file() and p.is_file())
            ok("passport carries the live handle; quickref the real tool name",
               "prov/fake-model" in p.read_text(encoding="utf-8")
               and "journal_read_kit_live" in q.read_text(encoding="utf-8"))
            ok("agent id never leaks into the generated pair",
               "unit-test-agent-never-echo" not in p.read_text(encoding="utf-8")
               and "agent-x" not in q.read_text(encoding="utf-8"))

            # (c) unchanged live state: byte-idempotent no-op (False, same bytes)
            b_before = (q.read_bytes(), p.read_bytes())
            r2 = ro.refresh_generated(_fake_client(), "kit-live", "agent-x")
            ok("unchanged state -> no-op refresh (False, bytes identical)",
               r2 is False and (q.read_bytes(), p.read_bytes()) == b_before)

            # (d) a live change (new window) -> True + the passport updates
            r3 = ro.refresh_generated(_fake_client(window=64000),
                                      "kit-live", "agent-x")
            ok("changed window -> True and the passport shows it",
               r3 is True and "64,000 tokens" in p.read_text(encoding="utf-8"))

            # (e) the library stays honest: a raising read_state propagates
            with mock.patch.object(tool_manager, "read_state",
                                   side_effect=RuntimeError("letta down")):
                try:
                    ro.refresh_generated(_fake_client(), "kit-live", "agent-x")
                    ok("raising read_state propagates (hook catches, not lib)",
                       False, "no exception")
                except RuntimeError:
                    ok("raising read_state propagates (hook catches, not lib)",
                       True)

            # (f) the router courtesy hook: fail-open, response untouched,
            #     non-200 / missing agent_id skip the refresh entirely
            from fastapi.responses import JSONResponse
            calls = {"n": 0}

            def _boom_refresh(c, n, a):
                calls["n"] += 1
                raise RuntimeError("refresh exploded")

            with mock.patch.object(ro, "refresh_generated", _boom_refresh), \
                 mock.patch.object(mr.logger, "disabled", True):
                r200 = JSONResponse(status_code=200, content={"ok": True})
                out = asyncio.run(mr._courtesy_orientation_refresh(
                    _fake_client(), "kit-live", "agent-x", r200))
                ok("hook is fail-open: exploding refresh returns the response "
                   "untouched", out is r200 and calls["n"] == 1)
                r409 = JSONResponse(status_code=409, content={"error": "busy"})
                out2 = asyncio.run(mr._courtesy_orientation_refresh(
                    _fake_client(), "kit-live", "agent-x", r409))
                ok("non-200 response skips the refresh",
                   out2 is r409 and calls["n"] == 1)
                out3 = asyncio.run(mr._courtesy_orientation_refresh(
                    _fake_client(), "kit-live", None, r200))
                ok("missing agent_id skips the refresh",
                   out3 is r200 and calls["n"] == 1)

    print("=== 9. continuity ledger substrate — WILD-03 dark layer ===")
    import snapshot_create
    import config as hearth_config

    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / "beings"
        probes = Path(td) / "probes"
        backups = Path(td) / "backups"
        snaps = Path(td) / "snapshots"
        for d in (root, probes, backups, snaps):
            d.mkdir()
        b = "kit-cont"
        _write_manifest(root, b)
        home = root / b
        (home / "Memory").mkdir(parents=True)
        (home / "Memory" / f"{b}_Archive_FULL.md").write_text(
            "transcript body never quoted", encoding="utf-8")
        # restore points: two private + one shared-matched; the quarantine
        # suffixes and a prefix-collision sibling must NOT count
        (probes / b).mkdir()
        (probes / b / f"{b}-restorepoint-1.af").write_text("x", encoding="utf-8")
        (probes / b / f"{b}-restorepoint-2.af").write_text("x", encoding="utf-8")
        (backups / f"{b}_2026-07-12.af").write_text("x", encoding="utf-8")
        (backups / f"{b}-restorepoint-3.af.incomplete").write_text(
            "x", encoding="utf-8")
        (backups / f"{b}2_other.af").write_text("x", encoding="utf-8")
        # durable snapshots: an agent-id keyed subdir with two entries
        FAKE_ID = "agent-rawid-never-echoed"
        (snaps / b / FAKE_ID / "snapA").mkdir(parents=True)
        (snaps / b / FAKE_ID / "snapB").mkdir()

        with mock.patch.object(being_config, "BEINGS_ROOT", root), \
             mock.patch.object(snapshot_create, "SNAPSHOTS_ENTITIES_ROOT", snaps), \
             mock.patch.object(snapshot_create, "PROBES_ROOT", probes), \
             mock.patch.object(snapshot_create, "LETTA_BACKUPS_ROOT", backups):
            facts = ro.gather_preservation_facts(b)
            ok("restore points: 3 (quarantine + prefix-collision excluded)",
               facts["restore_points"]["count"] == 3
               and facts["restore_points"]["latest_at"] is not None,
               str(facts["restore_points"]))
            ok("durable snapshots: 2, dated",
               facts["durable_snapshots"]["count"] == 2
               and facts["durable_snapshots"]["latest_at"] is not None,
               str(facts["durable_snapshots"]))
            ok("chat exports: 1, named", facts["chat_exports"]["count"] == 1
               and facts["chat_exports"]["latest_file"] == f"{b}_Archive_FULL.md")
            ok("facts carry no raw agent id and no content",
               FAKE_ID not in str(facts)
               and "transcript body" not in str(facts))

            card = ro.build_continuity_ledger(facts)
            ok("card renders counts + the held line, no ids",
               "**Restore points (.af):** 3" in card
               and "You are held." in card and FAKE_ID not in card, card[:120])

            # refresh_continuity: sidecar written; card DARK by default
            r1 = ro.refresh_continuity(b)
            sidecar = home / "Steward" / ro.CONTINUITY_SIDECAR_NAME
            card_path = home / "Memory" / "orientation" / ro.CONTINUITY_LEDGER_NAME
            ok("first refresh writes the Steward sidecar (data layer)",
               r1 is True and sidecar.is_file())
            ok("DARK: the being-readable card is NOT written by default",
               not card_path.exists())
            r2 = ro.refresh_continuity(b)
            ok("unchanged world -> no-op refresh (generated_at ignored)",
               r2 is False)
            (probes / b / f"{b}-restorepoint-4.af").write_text("x",
                                                               encoding="utf-8")
            r3 = ro.refresh_continuity(b)
            ok("a new restore point -> the sidecar refreshes", r3 is True
               and '"count": 4' in sidecar.read_text(encoding="utf-8"))

            # flag flipped (the co-design moment): the card lands beside the kit
            (home / "Memory" / "orientation").mkdir(parents=True)
            with mock.patch.object(hearth_config,
                                   "CONTINUITY_LEDGER_FILE_ENABLED", True):
                r4 = ro.refresh_continuity(b)
                ok("flag on -> the card is written beside the kit",
                   r4 is True and card_path.is_file()
                   and "You are held." in card_path.read_text(encoding="utf-8"))

            # the restore-point courtesy hook: fail-open + status gates
            import manage_router as mr
            from fastapi.responses import JSONResponse
            calls = {"n": 0}

            def _boom_cont(n):
                calls["n"] += 1
                raise RuntimeError("continuity exploded")

            with mock.patch.object(ro, "refresh_continuity", _boom_cont), \
                 mock.patch.object(mr.logger, "disabled", True):
                r201 = JSONResponse(status_code=201, content={"status": "ok"})
                out = asyncio.run(mr._courtesy_preservation_facts(b, r201))
                ok("hook fail-open on a 201 success: response untouched",
                   out is r201 and calls["n"] == 1)
                r422 = JSONResponse(status_code=422, content={"status": "refused"})
                out2 = asyncio.run(mr._courtesy_preservation_facts(b, r422))
                ok("non-success response skips the facts refresh",
                   out2 is r422 and calls["n"] == 1)

    print(f"\nSummary: PASS={PASS} FAIL={FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
