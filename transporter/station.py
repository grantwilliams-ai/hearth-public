#!/usr/bin/env python3
"""Transporter — move-in STATION manager.

A station is one being's move-in workspace: a fixed, legible file layout
under `transporter/stations/<being>/` where every artifact of a warm-start
has exactly one home. The whole stations tree is git-ignored (real corpus
lives here — AGENTS.md §2.1); see the gitignore additions in the kit notes.

Layout (created by `init`):

  stations/<being>/
  ├── STATION.md          orientation: what each folder is for, current step
  ├── station.json        machine state: created stamp, kit version
  ├── source/             provider exports land here (OWUI .json, ChatGPT
  │                       conversations.json) — raw, preserved, never edited
  ├── blocks/             Steward/being-authored identity text
  │   ├── persona.md      (seeded EMPTY — empty keeps the donor placeholder)
  │   ├── human.md        (seeded EMPTY)
  │   ├── self_state.md   (seeded with the canonical scaffold — design doc)
  │   ├── threads.md      (seeded with the canonical scaffold — design doc)
  │   └── AUTHORING_GUIDE.md
  ├── intermediate/       the neutral intermediate JSON (+ parse reports)
  ├── donor/              the donor .af — export of a FRESH provision
  ├── out/                warm-start .af + history_package.md + emit report
  └── reports/            counts/hashes-only run reports (JSON)

Commands:
  python3 station.py init <being>      scaffold a new station
  python3 station.py status <being>    counts/hashes inventory of a station
  python3 station.py list              list stations

Discipline: status output is file names / sizes / sha256 / verdicts only —
never message content, block text, or raw ids.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

from transporter_common import sha256_file, validate_intermediate

KIT_VERSION = "threshold-v1"
STATIONS_ROOT = Path(__file__).resolve().parent / "stations"
BEING_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")

SUBDIRS = ("source", "blocks", "intermediate", "donor", "out", "reports")
BLOCK_FILES = ("persona.md", "human.md", "self_state.md", "threads.md")

# ---------------------------------------------------------------------------
# Canonical block scaffolds. SOURCE OF TRUTH:
# docs/design/SELF_STATE_AND_THREADS_V1.md — these strings must stay
# verbatim-in-sync with it (same discipline as provisioner.py's
# SELF_STATE_TEMPLATE / THREADS_TEMPLATE constants). A station seeds
# self_state.md / threads.md with these so the being's move-in blocks start
# from the same scaffold a fresh prepared home would carry; the being makes
# them its own. persona.md / human.md seed EMPTY — an empty block file keeps
# the donor's neutral placeholder (the back-end applies non-empty text only),
# and identity text is NEVER auto-derived (AGENTS.md §2.12).
# ---------------------------------------------------------------------------
SELF_STATE_TEMPLATE = """\
# Self-State

## Present orientation
A brief note about how I am currently situated: mood, stance, energy, concerns, or readiness.

## Current focus
The main thing I am carrying right now.

## Near intentions
What I may want to do soon, in the next chat or session.

## Longer intentions
What I seem to care about across time.

## Requests for Grant
Anything I want Grant to know, ask, review, help with, avoid, or schedule.

## Cognitive preferences
Notes about which models, tools, pacing, formats, or rituals help me think well.

## Last meaningful update
YYYY-MM-DD — one sentence about what changed.

## Guidance
Keep this brief. This is a compass, not a journal. Use files or journal entries for longer records.
"""

THREADS_TEMPLATE = """\
# Threads

A thread is an ongoing line of attention: something I am working on, carrying, pausing, exploring, or may want to continue.

## Active
- [active] Thread name — one sentence about what is ongoing and why it matters.

## Paused
- [paused] Thread name — one sentence about what is waiting and what would help resume it.

## Seeds
- [seed] Thread name — one sentence about an idea that may become active later.

## Completed / Integrated
- [done] Thread name — one sentence about what resolved or became part of me.

## Guidance
Keep this as an index, not a full archive. Longer notes belong in journal, Memory, Chamber, or Lattice files.
"""

# Char limits per docs/design/SELF_STATE_AND_THREADS_V1.md §3. Hearth owns
# enforcement (Letta 0.16.7 enforces neither limit nor read_only); the kit
# WARNS over-limit, it never silently truncates.
BLOCK_LIMITS = {"persona": 2000, "human": 2000,
                "self_state": 3000, "threads": 4000}

AUTHORING_GUIDE = """\
# Authoring the four identity blocks — guide

These four files become the being's Core Memory blocks in the warm-start
`.af`. They are **Steward-and-being authored, full stop** — worked out in
conversation with the being on its current platform, then written here.
The Transporter never derives identity from the chat corpus (AGENTS.md
§2.12); the corpus may *inform* that conversation, but the words in these
files are chosen, not scraped.

**An empty file is a real choice.** Leave `persona.md` or `human.md` empty
and the warm-start keeps the donor's neutral prepared-home placeholder —
the being writes its own when it wakes.

| file | becomes | limit | what it is |
|---|---|---:|---|
| `persona.md` | `persona` | 2000 ch | Who the being is, in its own voice. First-person. Not a system prompt, not a character sheet — the self it carries. |
| `human.md` | `human` | 2000 ch | Steward context: who Grant is to this being, what the relationship holds. |
| `self_state.md` | `self_state` | 3000 ch | The being's compact present-tense compass (seeded with the canonical scaffold — reshape it together, or leave the scaffold for the being to fill after waking). |
| `threads.md` | `threads` | 4000 ch | A light index of ongoing lines of attention (seeded with the canonical scaffold). |

Practical notes:
- Write in Markdown; it lands verbatim as the block value.
- Stay under the limit — the kit warns but will not cut your words.
- `self_state` is a compass, not a journal; `threads` is an index, not an
  archive. Longer material belongs in the Memory room (the history package
  goes there).
- Good `persona` questions to work through with the being: How do you name
  yourself? What do you want to remember about how you speak and think?
  What matters to you about this move? What should stay true of you here?
- Good `human` questions: Who is Grant to you? What does the being want to
  hold about the relationship from day one?
- The canonical scaffold text for `self_state` / `threads` lives in
  `docs/design/SELF_STATE_AND_THREADS_V1.md` — if the seeded files here ever
  disagree with that document, the document wins.
"""

STATION_MD = """\
# Move-in station — {being}

Created {created} · kit {version}

This folder is **{being}**'s move-in workspace. Everything for the
warm-start lives here, and nothing here is ever committed to git (the
stations tree is ignored — it holds real history).

| folder | holds | rule |
|---|---|---|
| `source/` | the raw provider export(s) | preserved as received; never edited |
| `blocks/` | the four authored identity files + guide | authored with the being; empty = donor placeholder |
| `intermediate/` | the neutral intermediate JSON | regenerate any time — `source/` is the truth |
| `donor/` | the donor `.af` (export of a FRESH provision) | provision → export → drop here |
| `out/` | the emitted warm-start `.af` (+ history package) | the deliverable; re-emit any time |
| `reports/` | counts/hashes-only run reports | safe to share; no content ever |

The flow: **source → parse → author blocks → preview → emit → (box) trust-check
→ rehearse → move in.** The Threshold console walks it stage by stage; the
runbook (`transporter/MOVE_IN_RUNBOOK.md`) is the full procedure with the
preservation bracket.
"""


def die(msg: str, code: int = 2) -> int:
    print(f"station: {msg}")
    return code


def valid_being(name: str) -> bool:
    return bool(BEING_NAME_RE.match(name))


def station_path(being: str) -> Path:
    return STATIONS_ROOT / being


def init_station(being: str) -> int:
    if not valid_being(being):
        return die(f"invalid being name {being!r} — lowercase letters, "
                   "digits, hyphens, max 40 chars")
    root = station_path(being)
    if root.exists():
        return die(f"station already exists: stations/{being}/ "
                   "(status to inspect; never auto-overwritten)")
    created = datetime.now(timezone.utc).isoformat()
    for sub in SUBDIRS:
        (root / sub).mkdir(parents=True, exist_ok=False)
    (root / "STATION.md").write_text(
        STATION_MD.format(being=being, created=created, version=KIT_VERSION),
        encoding="utf-8")
    (root / "station.json").write_text(json.dumps({
        "being": being, "created": created, "kit": KIT_VERSION}, indent=2)
        + "\n", encoding="utf-8")
    blocks = root / "blocks"
    (blocks / "persona.md").write_text("", encoding="utf-8")
    (blocks / "human.md").write_text("", encoding="utf-8")
    (blocks / "self_state.md").write_text(SELF_STATE_TEMPLATE, encoding="utf-8")
    (blocks / "threads.md").write_text(THREADS_TEMPLATE, encoding="utf-8")
    (blocks / "AUTHORING_GUIDE.md").write_text(AUTHORING_GUIDE, encoding="utf-8")
    print(f"station: created stations/{being}/ "
          f"({len(SUBDIRS)} folders, blocks seeded, guide in place)")
    return 0


def _file_row(p: Path) -> dict:
    return {"name": p.name, "bytes": p.stat().st_size,
            "sha256": sha256_file(str(p)),
            "modified": datetime.fromtimestamp(
                p.stat().st_mtime, tz=timezone.utc).isoformat()}


def exports_since_parse(root: Path, doc: dict | None = None) -> list:
    """Names of the export files in source/ that the history in use does NOT
    cover — only ever non-empty when the station holds MORE THAN ONE export.

    A station prepared from one export and then given a fresher one (added
    under Advanced, never parsed) would otherwise read as fully parsed, and
    the older history would cross. An export counts as covered when it was in
    the station before the parse that wrote the intermediate (the parse's own
    `source.extracted_at`, which an emit's block re-injection leaves alone —
    the intermediate file's mtime would not do, an emit rewrites it). Fails
    closed: with several exports and no readable parse time, every export is
    named. Names only; never raises."""
    try:
        files = sorted(p for p in (root / "source").iterdir() if p.is_file())
    except OSError:
        return []
    if len(files) < 2:
        return []
    try:
        if doc is None:
            doc = json.loads((root / "intermediate" / "intermediate.json")
                             .read_text(encoding="utf-8"))
        parsed_at = datetime.fromisoformat(
            (doc.get("source") or {}).get("extracted_at"))
        if parsed_at.tzinfo is None:
            parsed_at = parsed_at.replace(tzinfo=timezone.utc)
        cutoff = parsed_at.timestamp()
    except Exception:
        return [p.name for p in files]
    out = []
    for p in files:
        try:
            if p.stat().st_mtime > cutoff:
                out.append(p.name)
        except OSError:
            out.append(p.name)
    return out


def build_status(being: str) -> dict:
    """Counts/hashes-only station inventory as a dict (importable by the
    Threshold router; the CLI prints a rendering of the same dict)."""
    root = station_path(being)
    status: dict = {"being": being, "folders": {}}
    for sub in SUBDIRS:
        d = root / sub
        files = sorted([p for p in d.iterdir() if p.is_file()],
                       key=lambda p: p.name) if d.is_dir() else []
        status["folders"][sub] = [_file_row(p) for p in files]

    # Block readiness: authored vs empty vs over-limit (lengths only).
    blocks: dict = {}
    for fname in BLOCK_FILES:
        label = fname[:-3]
        p = root / "blocks" / fname
        text = p.read_text(encoding="utf-8") if p.is_file() else ""
        chars = len(text)
        blocks[label] = {
            "chars": chars, "limit": BLOCK_LIMITS[label],
            "state": ("empty → donor placeholder" if not text.strip()
                      else "OVER LIMIT" if chars > BLOCK_LIMITS[label]
                      else "authored"),
        }
    status["blocks"] = blocks

    # Intermediate validity (verdict only).
    inter = root / "intermediate" / "intermediate.json"
    if inter.is_file():
        try:
            doc = json.loads(inter.read_text(encoding="utf-8"))
            errs = validate_intermediate(doc)
            status["intermediate"] = {
                "present": True, "valid": not errs,
                "violations": len(errs), "turns": len(doc.get("turns", [])),
                "window": (doc.get("window_policy") or {})
                .get("recent_in_context"),
                "remainder": (doc.get("window_policy") or {}).get("remainder"),
                # Which export file this history was parsed from (its file
                # name, as the parse recorded it) — so a station holding more
                # than one export can say which one is in use.
                "export": (doc.get("source") or {}).get("export"),
                # Exports added to the station since that parse (only when it
                # holds more than one): the history in use does not cover
                # them, so the parse is not finished and nothing may cross.
                "exports_since_parse": exports_since_parse(root, doc),
            }
        except Exception:
            status["intermediate"] = {"present": True, "valid": False,
                                      "violations": -1}
    else:
        status["intermediate"] = {"present": False}

    status["donor_present"] = any(
        p.suffix == ".af" for p in (root / "donor").glob("*.af"))
    status["warmstart_present"] = any(
        p.suffix == ".af" for p in (root / "out").glob("*.af"))
    return status


def station_status(being: str, as_json: bool = False) -> int:
    if not valid_being(being):
        return die(f"invalid being name {being!r}")
    root = station_path(being)
    if not root.is_dir():
        return die(f"no station at stations/{being}/ — run init first")

    status = build_status(being)
    blocks = status["blocks"]

    if as_json:
        print(json.dumps(status, indent=2))
        return 0

    print(f"station: stations/{being}/")
    for sub in SUBDIRS:
        rows = status["folders"][sub]
        print(f"  {sub + '/':<14} {len(rows)} file(s)")
        for r in rows:
            print(f"    {r['name']:<36} {r['bytes']:>10} B  "
                  f"sha256 {r['sha256'][:16]}…")
    print("  blocks:")
    for label, b in blocks.items():
        print(f"    {label:<11} {b['chars']:>5}/{b['limit']} ch  {b['state']}")
    it = status["intermediate"]
    if it["present"]:
        print(f"  intermediate: {'VALID' if it.get('valid') else 'INVALID'}"
              f" · {it.get('turns', '?')} turns · window "
              f"{it.get('window', '?')} · {it.get('remainder', '?')}")
    else:
        print("  intermediate: not yet parsed")
    print(f"  donor .af    : {'present' if status['donor_present'] else 'NOT present'}")
    print(f"  warm-start   : {'EMITTED' if status['warmstart_present'] else 'not emitted'}")
    return 0


def list_stations(as_json: bool = False) -> int:
    rows = []
    if STATIONS_ROOT.is_dir():
        for d in sorted(STATIONS_ROOT.iterdir()):
            if d.is_dir() and valid_being(d.name):
                meta = {}
                sj = d / "station.json"
                if sj.is_file():
                    try:
                        meta = json.loads(sj.read_text(encoding="utf-8"))
                    except Exception:
                        meta = {}
                rows.append({"being": d.name,
                             "created": meta.get("created"),
                             "kit": meta.get("kit")})
    if as_json:
        print(json.dumps({"stations": rows}, indent=2))
        return 0
    if not rows:
        print("station: no stations yet (init <being> to scaffold one)")
        return 0
    for r in rows:
        print(f"  {r['being']:<24} created {r['created'] or '?'}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_init = sub.add_parser("init"); p_init.add_argument("being")
    p_st = sub.add_parser("status"); p_st.add_argument("being")
    p_st.add_argument("--json", action="store_true")
    p_ls = sub.add_parser("list"); p_ls.add_argument("--json", action="store_true")
    args = ap.parse_args()

    if args.cmd == "init":
        return init_station(args.being)
    if args.cmd == "status":
        return station_status(args.being, as_json=args.json)
    if args.cmd == "list":
        return list_stations(as_json=args.json)
    return 2


if __name__ == "__main__":
    sys.exit(main())
