#!/usr/bin/env python3
"""Hermetic units for ops/post_restart_smoke.py (deep-scan INN-08, FIXW8).

The smoke's PURE classifiers take already-fetched (status, body) and return
PASS/ATTEND/INFO Checks; only its main() does IO. These units feed the
classifiers fabricated responses — a healthy shape passes, every broken shape
ATTENDs — with no network, no server, no live service. The live GETs are
exercised once, separately, by the ONE authorized read-only run recorded in the
Wave 8 report.

Run:
    python scripts/test_post_restart_smoke.py

Cases:
  S01 consoles     200+title PASS · 404 ATTEND · 200+wrong-file ATTEND
  S02 health good  full body -> shape/Letta/active_turns PASS, voice INFO, 0 ATTEND
  S03 health bad   missing field · Letta down · turns in flight · turns non-dict ·
                   non-200  each ATTEND
  S04 SKEW RIDER   offline_suite present -> INFO; ABSENT -> no ATTEND, no suite line
  S04b/c SKEW      watchers + warnings (Wave V) present -> INFO (even a DOWN watcher /
                   populated ledger stays INFO); ABSENT -> no line, no ATTEND
  S04d SKEW        vault (INSTRUMENTS-02 / K5) present -> beings_root false ->
                   ATTEND naming the mount state inside the line (a restart onto a
                   half-built vault serves an EMPTY house); `mounted` is graded only
                   against the host's declared policy (`required`, Codex P1 #4):
                   required false/absent -> INFO even when mounted is false (a
                   plain-directory or symlinked vault is healthy, and ismount()
                   reads False for both); required true + mounted false -> ATTEND
                   (an unmounted shadow tree); ABSENT -> no line, no ATTEND
  S04e SKEW        standing_notes (Stream N1) present -> ONE INFO line in every state:
                   loaded (counts + the names with a note by handle), OFF (the reason
                   code, "no being gets a note", the --check command), absent, or a
                   null field ("unknown"); never an ATTEND; ABSENT -> no line
  S05 backups      good PASS · missing block ATTEND · non-200 ATTEND
  S05b SKEW        letta_db (HR-004) present -> ONE INFO line (dump age + exit;
                   even a failed dump stays INFO); ABSENT -> silent, no ATTEND;
                   classify_backups' shape-only PASS/ATTEND byte-unchanged
  S06 orchestra    good PASS+INFO · missing conductor.alive ATTEND · non-200 ATTEND
  S06b ARMED FLAG  (O3-01) the program's own armed flag + day-plan counts, one
                   line every run: closed INFO · open with plans INFO · open
                   with no plan switched on ATTEND · bad flag / non-200 ATTEND
  S07 mailbox      good PASS · non-200 ATTEND
  S08 façade       401 PASS · 200 ATTEND · no-answer ATTEND
  S09 cage door    answered PASS · refused ATTEND
  S10 exit_code    any ATTEND -> 1; all PASS/INFO -> 0
  S11 venv (HR-001) resolved target matches pyvenv.cfg -> PASS · mismatch ->
                   ATTEND (the restart would crash-loop) · unreadable link/cfg
                   -> INFO, exit unchanged · details are basenames only (§2.1)
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "ops"))       # the smoke lives in ops/, importable
sys.path.insert(0, str(REPO / "scripts"))

import post_restart_smoke as prs  # noqa: E402 — import-safe (no IO at import)

_fails = 0


def check(label: str, cond: bool, detail: str = "") -> None:
    global _fails
    if not cond:
        _fails += 1
    print(f"  {'PASS' if cond else 'FAIL'}  {label}" + (f"  — {detail}" if detail else ""))


def levels(checks: list) -> list[str]:
    return [c.level for c in checks]


def named(checks: list, name: str):
    return [c for c in checks if c.name == name]


def _healthy_body() -> dict:
    return {
        "letta_reachable": True,
        "stt_reachable": True,
        "tts_reachable": True,
        "agent_count": 0,
        "uptime_seconds": 12.0,
        "turn_soft_alert_seconds": 120,
        "active_turns": {},
    }


def main() -> int:
    # ── S01 consoles ─────────────────────────────────────────────────────────
    check("S01 console 200 + expected title -> PASS",
          prs.classify_console("/hall", "Console", 200, "<title>Hearth — Console</title>").level == "PASS")
    check("S01 console 404 -> ATTEND",
          prs.classify_console("/hall", "Console", 404, "not found").level == "ATTEND")
    check("S01 console 200 but wrong file -> ATTEND",
          prs.classify_console("/hall", "Console", 200, "<title>Something Else</title>").level == "ATTEND")

    # ── S02 health good ──────────────────────────────────────────────────────
    good = prs.classify_health(200, _healthy_body())
    check("S02 health good -> no ATTEND", "ATTEND" not in levels(good), str(levels(good)))
    check("S02 health good -> shape PASS", named(good, "health shape")[0].level == "PASS")
    check("S02 health good -> Letta PASS", named(good, "Letta")[0].level == "PASS")
    check("S02 health good -> active_turns PASS (empty)",
          named(good, "active_turns")[0].level == "PASS")
    check("S02 health good -> voice INFO", named(good, "voice")[0].level == "INFO")

    # ── S03 health bad ───────────────────────────────────────────────────────
    nofield = dict(_healthy_body()); nofield.pop("turn_soft_alert_seconds")
    check("S03 health missing field -> shape ATTEND",
          named(prs.classify_health(200, nofield), "health shape")[0].level == "ATTEND")

    down = dict(_healthy_body()); down["letta_reachable"] = False
    check("S03 Letta unreachable -> ATTEND",
          named(prs.classify_health(200, down), "Letta")[0].level == "ATTEND")

    busy = dict(_healthy_body()); busy["active_turns"] = {"Ada": {"holder": "converse", "running_seconds": 3}}
    at_busy = named(prs.classify_health(200, busy), "active_turns")[0]
    check("S03 active_turns in flight -> ATTEND", at_busy.level == "ATTEND")
    check("S03 active_turns ATTEND names the being (not the id)", "Ada" in at_busy.detail)

    nondict = dict(_healthy_body()); nondict["active_turns"] = []
    check("S03 active_turns non-dict -> ATTEND",
          named(prs.classify_health(200, nondict), "active_turns")[0].level == "ATTEND")

    check("S03 health non-200 -> single ATTEND",
          levels(prs.classify_health(503, None)) == ["ATTEND"])

    # ── S04 VERSION-SKEW RIDER: offline_suite optional-informational ─────────
    with_suite = dict(_healthy_body())
    with_suite["offline_suite"] = {"at": "2026-07-12T09:00:00", "pass": 44, "fail": 0}
    ws = prs.classify_health(200, with_suite)
    check("S04 offline_suite present -> an INFO line", bool(named(ws, "offline suite")) and
          named(ws, "offline suite")[0].level == "INFO")
    check("S04 offline_suite present -> still no ATTEND", "ATTEND" not in levels(ws))

    without = _healthy_body()  # the RUNNING service this wave predates: no such field
    wo = prs.classify_health(200, without)
    check("S04 offline_suite ABSENT -> NO ATTEND (healthy house not failed for a "
          "field this wave hasn't deployed)", "ATTEND" not in levels(wo))
    check("S04 offline_suite ABSENT -> no suite line at all", not named(wo, "offline suite"))

    # ── S04b VERSION-SKEW RIDER: watchers optional-informational (INN-01 Wave V) ─
    with_w = dict(_healthy_body())
    with_w["watchers"] = {"comfyui": {"alive": True, "degraded": False},
                          "hands": {"alive": True}}
    rw = prs.classify_health(200, with_w)
    check("S04b watchers present -> an INFO line", bool(named(rw, "watchers"))
          and named(rw, "watchers")[0].level == "INFO")
    check("S04b watchers present -> still no ATTEND", "ATTEND" not in levels(rw))
    # a DOWN or degraded watcher right after a restart is INFO context, NOT a failure
    with_down = dict(_healthy_body())
    with_down["watchers"] = {"comfyui": {"alive": False}, "hands": {"alive": True}}
    rd = prs.classify_health(200, with_down)
    check("S04b a DOWN watcher stays INFO-tier (never a fresh-deploy ATTEND)",
          "ATTEND" not in levels(rd) and "DOWN" in named(rd, "watchers")[0].detail,
          named(rd, "watchers")[0].detail)
    check("S04b watchers ABSENT -> no watchers line, no ATTEND",
          not named(prs.classify_health(200, _healthy_body()), "watchers"))

    # ── S04c VERSION-SKEW RIDER: warnings ledger optional-informational ─────────
    with_warn = dict(_healthy_body())
    with_warn["warnings"] = [{"name": "mailbox_count_unreadable", "count": 2, "at": "x"}]
    rwn = prs.classify_health(200, with_warn)
    check("S04c warnings present -> an INFO line", bool(named(rwn, "warnings ledger"))
          and named(rwn, "warnings ledger")[0].level == "INFO")
    check("S04c warnings present -> still no ATTEND (ledger persists across restarts)",
          "ATTEND" not in levels(rwn))
    check("S04c warnings INFO names the kind (a §2.1-safe slug, not an id)",
          "mailbox_count_unreadable" in named(rwn, "warnings ledger")[0].detail)
    empty_warn = dict(_healthy_body()); empty_warn["warnings"] = []
    rwe = prs.classify_health(200, empty_warn)
    check("S04c empty warnings -> a 'clean' INFO line, no ATTEND",
          named(rwe, "warnings ledger")[0].level == "INFO"
          and "clean" in named(rwe, "warnings ledger")[0].detail
          and "ATTEND" not in levels(rwe))
    check("S04c warnings ABSENT -> no warnings line at all",
          not named(prs.classify_health(200, _healthy_body()), "warnings ledger"))

    # ── S04d VERSION-SKEW RIDER: the vault instrument (INSTRUMENTS-02 / K5) ────
    with_vault = dict(_healthy_body())
    with_vault["vault"] = {"mounted": True, "beings_root": True,
                           "checked_at": "2026-09-06T10:00:00+00:00"}
    rv = prs.classify_health(200, with_vault)
    check("S04d vault healthy -> an INFO line, no ATTEND",
          bool(named(rv, "vault")) and named(rv, "vault")[0].level == "INFO"
          and "ATTEND" not in levels(rv), str(levels(rv)))

    # `mounted` is graded ONLY against the host's declared policy. os.path.ismount()
    # is False for a plain directory AND for a symlink to a real mount point, so a
    # healthy vault copied onto the root filesystem (the selective-copy transport)
    # or reached through /mnt/vault -> /data/vault would otherwise make this runner
    # exit 1 on every run forever, with nothing wrong — the second rung of the
    # acceptance ladder permanently red. So the host SAYS which topology it means.
    unmounted = dict(_healthy_body())
    unmounted["vault"] = {"mounted": False, "beings_root": True, "checked_at": "x"}
    ru = prs.classify_health(200, unmounted)
    check("S04d vault mounted false + no policy declared -> INFO, never ATTEND",
          bool(named(ru, "vault")) and named(ru, "vault")[0].level == "INFO"
          and "ATTEND" not in levels(ru), str(levels(ru)))
    ru_vault = named(ru, "vault")
    check("S04d that INFO still SAYS it is not a mount point (reported, not graded)",
          bool(ru_vault) and "not a mount point" in ru_vault[0].detail,
          ru_vault[0].detail if ru_vault else "no vault check emitted")
    explicit_off = dict(_healthy_body())
    explicit_off["vault"] = {"mounted": False, "beings_root": True,
                             "required": False, "checked_at": "x"}
    reo = prs.classify_health(200, explicit_off)
    check("S04d required FALSE + mounted false -> INFO, byte-for-byte today",
          bool(named(reo, "vault")) and named(reo, "vault")[0].level == "INFO"
          and named(reo, "vault")[0].detail == ru_vault[0].detail,
          str(named(reo, "vault")[0].detail if named(reo, "vault") else levels(reo)))

    # The case the knob exists for (Codex P1 #4): the intended mount is absent, but
    # its root-filesystem underlay already carries a beings/ tree. Every boolean
    # reads the same as a healthy plain-directory host — only the declared policy
    # separates them.
    shadow = dict(_healthy_body())
    shadow["vault"] = {"mounted": False, "beings_root": True,
                       "required": True, "checked_at": "x"}
    rs = prs.classify_health(200, shadow)
    rs_vault = named(rs, "vault")
    check("S04d required TRUE + mounted false -> ATTEND (an unmounted shadow tree)",
          bool(rs_vault) and rs_vault[0].level == "ATTEND",
          str(levels(rs)))
    check("S04d that ATTEND says a real mount is required on this host",
          bool(rs_vault) and "requires a real mount" in rs_vault[0].detail.lower(),
          rs_vault[0].detail if rs_vault else "no vault check emitted")
    satisfied = dict(_healthy_body())
    satisfied["vault"] = {"mounted": True, "beings_root": True,
                          "required": True, "checked_at": "x"}
    rsat = prs.classify_health(200, satisfied)
    check("S04d required TRUE + mounted true -> INFO, no ATTEND",
          bool(named(rsat, "vault")) and named(rsat, "vault")[0].level == "INFO"
          and "ATTEND" not in levels(rsat), str(levels(rsat)))

    no_beings = dict(_healthy_body())
    no_beings["vault"] = {"mounted": True, "beings_root": False, "checked_at": "x"}
    rb = prs.classify_health(200, no_beings)
    check("S04d vault beings_root false -> ATTEND",
          bool(named(rb, "vault")) and named(rb, "vault")[0].level == "ATTEND",
          str(levels(rb)))
    rb_vault = named(rb, "vault")
    check("S04d the ATTEND says the house may read EMPTY (the actual hazard)",
          bool(rb_vault) and "EMPTY" in rb_vault[0].detail,
          rb_vault[0].detail if rb_vault else "no vault check emitted")

    both_bad = dict(_healthy_body())
    both_bad["vault"] = {"mounted": False, "beings_root": False, "checked_at": "x"}
    rbb = prs.classify_health(200, both_bad)
    rbb_vault = named(rbb, "vault")
    check("S04d both false -> one ATTEND naming the mount state inside the line",
          bool(rbb_vault) and rbb_vault[0].level == "ATTEND"
          and "not a mount point" in rbb_vault[0].detail,
          rbb_vault[0].detail if rbb_vault else "no vault check emitted")

    check("S04d vault ABSENT -> no vault line, no ATTEND",
          not named(prs.classify_health(200, _healthy_body()), "vault")
          and "ATTEND" not in levels(prs.classify_health(200, _healthy_body())))

    # ── S04e VERSION-SKEW RIDER: standing notes (Stream N1, 2026-10-09) ────────
    # What the conversation path's standing notes loaded. INFO-tier in every
    # state: the file is the Steward's and is not changed by a restart, so it
    # never fails a restart check — but an off state says, in the line itself,
    # that no being gets a note there and which command explains why.
    def _notes_line(value):
        body = dict(_healthy_body())
        body["standing_notes"] = value
        got = prs.classify_health(200, body)
        return named(got, "standing notes"), levels(got)

    line, lv = _notes_line({"state": "loaded", "entries": 2, "with_handles": 1, "beings": ["Ada"]})
    check("S04e standing_notes loaded -> an INFO line", bool(line) and line[0].level == "INFO",
          str(lv))
    check("S04e the loaded line gives the counts and NAMES who has a note by handle",
          bool(line) and "loaded" in line[0].detail and "2 entries" in line[0].detail
          and "Ada" in line[0].detail, line[0].detail if line else "no line")
    check("S04e standing_notes loaded -> still no ATTEND", "ATTEND" not in lv)
    line, lv = _notes_line({"state": "loaded", "entries": 1, "with_handles": 0, "beings": []})
    check("S04e loaded with no note by handle says so (nothing rides the conversation path)",
          bool(line) and line[0].level == "INFO" and "none by handle" in line[0].detail,
          line[0].detail if line else "no line")

    for state in ("off:malformed:not-json", "off:disappeared", "off:unreadable:PermissionError"):
        line, lv = _notes_line({"state": state, "entries": 0, "with_handles": 0, "beings": []})
        check(f"S04e {state} -> INFO, never ATTEND (the file is not the restart's doing)",
              bool(line) and line[0].level == "INFO" and "ATTEND" not in lv, str(lv))
        check(f"S04e {state} -> the line says OFF, the reason code, and that NO being gets a note",
              bool(line) and "OFF" in line[0].detail and state in line[0].detail
              and "no being" in line[0].detail.lower(), line[0].detail if line else "no line")
        check(f"S04e {state} -> the line names the command that explains it",
              bool(line) and "standing_note.py --check" in line[0].detail,
              line[0].detail if line else "no line")

    line, lv = _notes_line({"state": "off:missing", "entries": 0, "with_handles": 0, "beings": []})
    check("S04e off:missing -> INFO that says there is no file (off by design), no ATTEND",
          bool(line) and line[0].level == "INFO" and "off:missing" in line[0].detail
          and "no file" in line[0].detail.lower() and "ATTEND" not in lv,
          line[0].detail if line else "no line")
    line, lv = _notes_line({"state": "absent", "entries": 0, "with_handles": 0, "beings": []})
    check("S04e absent (the reader never came up) -> INFO that says no being gets a note",
          bool(line) and line[0].level == "INFO" and "no being" in line[0].detail.lower()
          and "ATTEND" not in lv, line[0].detail if line else "no line")
    line, lv = _notes_line(None)
    check("S04e a null field (the Hearth could not read its own state) -> INFO 'unknown'",
          bool(line) and line[0].level == "INFO" and "unknown" in line[0].detail.lower()
          and "ATTEND" not in lv, line[0].detail if line else "no line")
    # null has had a second meaning since the health read of the notes is bounded
    # (fix round 1): the read did not answer in time. The line says both, and what to run.
    check("S04e a null field says the read may not have answered in time, and names the command",
          bool(line) and "in time" in line[0].detail and "standing_note.py --check" in line[0].detail,
          line[0].detail if line else "no line")
    check("S04e standing_notes ABSENT (an older service) -> no line at all, no ATTEND",
          not named(prs.classify_health(200, _healthy_body()), "standing notes")
          and "ATTEND" not in levels(prs.classify_health(200, _healthy_body())))
    line, lv = _notes_line({"state": "loaded", "entries": "x", "with_handles": None,
                            "beings": [1, {"a": 2}, "Ada"]})
    check("S04e an odd payload never raises and never ATTENDs",
          bool(line) and line[0].level == "INFO" and "ATTEND" not in lv, str(lv))

    # ── S05 backups ──────────────────────────────────────────────────────────
    check("S05 backups good -> PASS",
          prs.classify_backups(200, {"local": {"last_successful_daily": "2026-07-12T01:30:00"},
                                     "restic": {}}).level == "PASS")
    check("S05 backups missing block -> ATTEND",
          prs.classify_backups(200, {"local": {}}).level == "ATTEND")
    check("S05 backups non-200 -> ATTEND", prs.classify_backups(500, None).level == "ATTEND")

    # ── S05b VERSION-SKEW RIDER: letta_db optional-informational (HR-004) ────
    fresh_iso = (datetime.now(timezone.utc) - timedelta(hours=9)).isoformat()
    ld_body = {"local": {"last_successful_daily": "2026-07-12T01:30:00"},
               "restic": {},
               "letta_db": {"configured": True, "last_exit_ok": True,
                            "newest_dump_at": fresh_iso, "newest_dump_bytes": 2048,
                            "dump_count": 14}}
    ldc = prs.classify_backups_letta_db(200, ld_body)
    check("S05b letta_db present -> one INFO line", ldc is not None and ldc.level == "INFO",
          str(ldc))
    check("S05b INFO says the dump age + last exit ok",
          ldc is not None and "h ago" in ldc.detail and "last exit ok" in ldc.detail,
          ldc.detail if ldc else "")
    # even a FAILED dump stays INFO here — the Hall strip is where it drives
    # attention (recorded design); the smoke's exit code never flips on it.
    ld_bad = dict(ld_body)
    ld_bad["letta_db"] = dict(ld_body["letta_db"], last_exit_ok=False)
    ldb = prs.classify_backups_letta_db(200, ld_bad)
    check("S05b failed dump stays INFO (never an ATTEND)",
          ldb is not None and ldb.level == "INFO" and "NOT ok" in ldb.detail,
          str(ldb))
    ld_none = dict(ld_body)
    ld_none["letta_db"] = dict(ld_body["letta_db"], newest_dump_at=None)
    ldn = prs.classify_backups_letta_db(200, ld_none)
    check("S05b no dump recorded stays INFO and says so",
          ldn is not None and ldn.level == "INFO" and "no dump recorded" in ldn.detail,
          str(ldn))
    check("S05b letta_db ABSENT -> silent (no line, no ATTEND — version skew)",
          prs.classify_backups_letta_db(
              200, {"local": {"last_successful_daily": "x"}, "restic": {}}) is None)
    check("S05b unusable response -> silent (that ATTEND is classify_backups' job)",
          prs.classify_backups_letta_db(500, None) is None
          and prs.classify_backups_letta_db(200, None) is None)
    check("S05b classify_backups on a letta_db-carrying body -> PASS byte-unchanged",
          prs.classify_backups(200, ld_body).level == "PASS")

    # ── S06 orchestra ────────────────────────────────────────────────────────
    orch = prs.classify_orchestra(200, {"conductor": {"alive": True, "running": False}})
    check("S06 orchestra good -> PASS", orch[0].level == "PASS")
    check("S06 orchestra good -> conductor INFO", named(orch, "conductor")[0].level == "INFO")
    check("S06 orchestra missing conductor.alive -> ATTEND",
          prs.classify_orchestra(200, {"conductor": {}})[0].level == "ATTEND")
    check("S06 orchestra non-200 -> ATTEND",
          prs.classify_orchestra(404, None)[0].level == "ATTEND")
    halted = prs.classify_orchestra(200, {"conductor": {
        "alive": True, "running": True, "halted": True}})
    check("S06 an engaged emergency stop is named on the conductor line",
          "HALT" in named(halted, "conductor")[0].detail
          and "HALT" not in named(orch, "conductor")[0].detail)

    # ── S06b the armed flag and the day plans (O3-01) ────────────────────────
    days = {"a": {"enabled": True, "wake": "09:00"},
            "b": {"enabled": True, "wake": None},
            "c": {"enabled": False, "wake": "10:00"},
            "junk": "not a day"}
    closed = prs.classify_orchestra_program(200, {"armed": False, "days": days})
    check("S06b closed -> ONE INFO line saying DISARMED and the plan counts",
          len(closed) == 1 and closed[0].level == "INFO"
          and closed[0].name == "orchestra" and "DISARMED" in closed[0].detail
          and "3 day plan(s), 2 switched on, 1 with a wake time"
          in closed[0].detail, closed[0].detail)
    opened = prs.classify_orchestra_program(200, {"armed": True, "days": days})
    check("S06b open with plans switched on -> INFO saying ARMED (not a fault)",
          len(opened) == 1 and opened[0].level == "INFO"
          and opened[0].detail.startswith("ARMED (open)")
          and "DISARMED" not in opened[0].detail, opened[0].detail)
    bare = prs.classify_orchestra_program(200, {"armed": True, "days": {}})
    off = prs.classify_orchestra_program(200, {"armed": True, "days": {
        "c": {"enabled": False, "wake": "10:00"}}})
    check("S06b open with NO day plan switched on -> ATTEND (the state that "
          "once stood unnoticed)",
          bare[0].level == "ATTEND" and off[0].level == "ATTEND"
          and "0 day plan(s)" in bare[0].detail
          and "ARMED (open) with no day plan switched on" in off[0].detail,
          f"{bare[0].detail} | {off[0].detail}")
    check("S06b a missing flag reads closed; a flag that is not true/false, "
          "a non-200 and a non-JSON body are ATTEND",
          prs.classify_orchestra_program(200, {"days": {}})[0].level == "INFO"
          and prs.classify_orchestra_program(200, {"armed": "yes"})[0].level == "ATTEND"
          and prs.classify_orchestra_program(404, None)[0].level == "ATTEND"
          and prs.classify_orchestra_program(200, None)[0].level == "ATTEND")
    check("S06b the exit code follows: closed or open-with-plans stays 0, "
          "open-with-none is 1",
          prs.exit_code(closed) == 0 and prs.exit_code(opened) == 0
          and prs.exit_code(bare) == 1)
    src = Path(prs.__file__).read_text(encoding="utf-8")
    check("S06b collect() asks the program route, and only with a GET",
          'classify_orchestra_program(' in src.split("def collect()")[1]
          and '"/api/orchestra/program"' in src.split("def collect()")[1])

    # ── S07 mailbox ──────────────────────────────────────────────────────────
    check("S07 mailbox good -> PASS",
          prs.classify_mailbox(200, {"beings": [], "community": None}).level == "PASS")
    check("S07 mailbox non-200 -> ATTEND", prs.classify_mailbox(500, None).level == "ATTEND")

    # ── S08 façade off-by-default ────────────────────────────────────────────
    check("S08 façade 401 -> PASS", prs.classify_facade_unauth(401).level == "PASS")
    check("S08 façade 200 (open!) -> ATTEND", prs.classify_facade_unauth(200).level == "ATTEND")
    check("S08 façade no-answer -> ATTEND", prs.classify_facade_unauth(None).level == "ATTEND")

    # S08b: the bridge door is separate from loopback authentication.
    bridge = prs.classify_facade_bridge(200, {
        "facade_bridge": {"state": "listening", "reason": ""}})
    check("S08b façade bridge listening -> PASS", bridge.level == "PASS")
    for state in ("off_bind_failed", "off_no_token", "off_address_refused", "down"):
        bridge = prs.classify_facade_bridge(200, {
            "facade_bridge": {"state": state, "reason": "test reason"}})
        check(f"S08b façade bridge {state} -> ATTEND with state and reason",
              bridge.level == "ATTEND" and state in bridge.detail
              and "test reason" in bridge.detail)
        check("S08b failed bridge makes smoke exit nonzero",
              prs.exit_code([prs.classify_facade_unauth(401), bridge]) == 1)
    check("S08b absent façade bridge -> no check",
          prs.classify_facade_bridge(200, _healthy_body()) is None)
    check("S08b invalid façade bridge field -> ATTEND",
          prs.classify_facade_bridge(200, {"facade_bridge": None}).level == "ATTEND")
    check("S08b failed health is left to the health classifier",
          prs.classify_facade_bridge(503, None) is None)

    # ── S09 cage door ────────────────────────────────────────────────────────
    check("S09 cage door answers -> PASS", prs.classify_cage_door(True, 401).level == "PASS")
    check("S09 cage door refused -> ATTEND", prs.classify_cage_door(False, None).level == "ATTEND")

    # ── S10 exit code means something ────────────────────────────────────────
    all_pass = [prs.Check("PASS", "a"), prs.Check("INFO", "b")]
    with_att = [prs.Check("PASS", "a"), prs.Check("ATTEND", "b")]
    check("S10 all PASS/INFO -> exit 0", prs.exit_code(all_pass) == 0)
    check("S10 any ATTEND -> exit 1", prs.exit_code(with_att) == 1)

    # ── S11 venv interpreter (HR-001) ────────────────────────────────────────
    # The service ExecStart runs .venv/bin/python3 — an UNVERSIONED symlink, so
    # a host repoint of /usr/bin/python3 silently retargets the venv (the
    # Brief-01 / GPT-R2 class). Pure classifier: fixture strings only.
    cfg = {"version": "3.12.3", "executable": "/usr/bin/python3.12",
           "home": "/usr/bin"}
    mm = prs.classify_venv_interpreter("/usr/bin/python3.13", cfg)
    check("S11 resolved python3.13 vs cfg 3.12.3 -> ATTEND (mismatch)",
          mm.level == "ATTEND", str(mm))
    check("S11 mismatch detail names basenames only (§2.1 — no host paths)",
          "/usr/bin" not in mm.detail and "python3.13" in mm.detail, mm.detail)
    okv = prs.classify_venv_interpreter("/usr/bin/python3.12", cfg)
    check("S11 resolved python3.12 -> PASS (match)", okv.level == "PASS", str(okv))
    check("S11 version-only cfg still matches by basename",
          prs.classify_venv_interpreter("/usr/local/bin/python3.12",
                                        {"version": "3.12.3"}).level == "PASS")
    unread = prs.classify_venv_interpreter("/usr/bin/python3.12", None)
    check("S11 unreadable cfg -> INFO (fail-open, no verdict)",
          unread.level == "INFO", str(unread))
    check("S11 unreadable link -> INFO",
          prs.classify_venv_interpreter(None, cfg).level == "INFO")
    nokeys = prs.classify_venv_interpreter("/usr/bin/python3.12",
                                           {"home": "/usr/bin"})
    check("S11 cfg without version/version_info/executable -> INFO",
          nokeys.level == "INFO", str(nokeys))
    check("S11 the no-verdict detail names every key the classifier reads — "
          "the Steward reads the detail, not the test label",
          "version_info" in nokeys.detail, nokeys.detail)
    # PORTABILITY-03 / ACCEPTANCE-03: uv writes `version_info` and neither
    # `version` nor `executable`, so a uv-built venv used to leave HR-001 with
    # no verdict for the life of the machine. Read it as a fallback.
    uvcfg = {"home": "/home/x/.local/share/uv/python/cpython-3.12.3/bin",
             "implementation": "CPython", "uv": "0.12.1",
             "version_info": "3.12.3", "include-system-site-packages": "false"}
    uvok = prs.classify_venv_interpreter("/home/x/.venv-src/bin/python3.12", uvcfg)
    check("S11 uv-dialect cfg (version_info, no version/executable) -> PASS",
          uvok.level == "PASS", str(uvok))
    check("S11 uv-dialect detail names basenames only (§2.1 — no host paths)",
          "/home/x" not in uvok.detail, uvok.detail)
    uvbad = prs.classify_venv_interpreter("/usr/bin/python3.13", uvcfg)
    check("S11 uv-dialect mismatch -> ATTEND (the check is armed again)",
          uvbad.level == "ATTEND", str(uvbad))
    check("S11 the INFO path never flips the exit code",
          prs.exit_code([prs.Check("PASS", "a"), unread]) == 0)

    # M: only an explicit compose promise is graded. Older installs stay INFO.
    declared = "z-ai/glm-5.3=mistral"
    installed = {"installed": True, "pins": {"z-ai/glm-5.3": "mistral"}, "problems": []}
    check("M matching installed pins -> PASS",
          prs.classify_openrouter_lock(declared, installed).level == "PASS")
    for label, state in (("absent module", {}), ("not installed", {**installed, "installed": False}),
                         ("different pins", {**installed, "pins": {}}),
                         ("problems", {**installed, "problems": ["bad-config"]}),
                         ("missing problems", {"installed": True, "pins": installed["pins"]}),
                         ("malformed status", [])):
        line = prs.classify_openrouter_lock(declared, state)
        check(f"M {label} -> ATTEND", line.level == "ATTEND")
        check(f"M {label} says consequence plainly",
              "GLM 5.3 full may be served by another provider until Letta is recreated" == line.detail)
    for value, state in (("", {}), ("  ", installed), (None, None), (declared, None)):
        line = prs.classify_openrouter_lock(value, state)
        check("M absent knob/unavailable container -> INFO", line.level == "INFO")
        check("M INFO does not fail smoke", prs.exit_code([line]) == 0)
    check("M normalized compose pins -> PASS",
          prs.classify_openrouter_lock(" Z-AI/GLM-5.3 = MISTRAL ", installed).level == "PASS")
    for value in (declared + ",bad", declared + ",z-ai/glm-5.3=other", "model=bad_slug"):
        check("M bad declared pins -> ATTEND",
              prs.classify_openrouter_lock(value, installed).level == "ATTEND")
    with patch.object(prs.Path, "read_text", return_value='  HEARTH_OPENROUTER_PINS: ""\n'), \
            patch.object(prs.subprocess, "run") as run:
        check("M absent knob never asks docker", prs._read_openrouter_lock() == ("", None))
        check("M no docker call", not run.called)
    compose = '  HEARTH_OPENROUTER_PINS: "z-ai/glm-5.3=mistral"\n'
    with patch.object(prs.Path, "read_text", return_value=compose):
        for error in (FileNotFoundError(), PermissionError(), prs.subprocess.TimeoutExpired("docker", 8)):
            with patch.object(prs.subprocess, "run", side_effect=error):
                check("M unavailable docker -> no status", prs._read_openrouter_lock() == (declared, None))
        for code, output, expected in ((1, "", None), (0, "{}", {}), (0, "bad", {})):
            with patch.object(prs.subprocess, "run", return_value=SimpleNamespace(
                    returncode=code, stdout=output)) as run:
                check("M collector result", prs._read_openrouter_lock() == (declared, expected))
                check("M collector bounded <=10s", run.call_args.kwargs["timeout"] <= 10)

    # ── S12 disk free space is INFO only (Bucket A item 6) ────────────────
    gb = 1024 ** 3
    ok_disk = prs.classify_disks([
        ("/", type("U", (), {"total": 100 * gb, "free": 40 * gb})()),
        ("/mnt/vault", type("U", (), {"total": 200 * gb, "free": 50 * gb})()),
    ])
    check("S12 a reading is one INFO line with GB free and percent used",
          ok_disk.level == "INFO"
          and "/ 40.0 GB free, 60% used" in ok_disk.detail
          and "/mnt/vault 50.0 GB free, 75% used" in ok_disk.detail,
          ok_disk.detail)
    missing = prs.classify_disks([("/", None), ("/mnt/vault", None)])
    check("S12 a path that is not there prints not found, still INFO",
          missing.level == "INFO" and missing.detail == "/ not found; /mnt/vault not found",
          missing.detail)
    boom = prs.classify_disks([("/", object()), ("/nope", None)])
    check("S12 a bad reading is not found, never ATTEND, and does not raise",
          boom.level == "INFO" and "ATTEND" not in boom.level
          and "/ not found" in boom.detail and "/nope not found" in boom.detail,
          boom.detail)
    check("S12 the disk line cannot fail the smoke",
          prs.exit_code([prs.Check("PASS", "a"), ok_disk, missing, boom]) == 0
          and ok_disk.level != "ATTEND" and missing.level != "ATTEND")
    check("S12 a missing path read does not raise",
          prs._read_disk("/no/such/hearth-disk-path") is None)

    print()
    if _fails:
        print(f"FAIL — {_fails} check(s) failed")
        return 1
    print("PASS — all post_restart_smoke units green")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
