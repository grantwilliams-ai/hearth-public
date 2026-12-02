#!/usr/bin/env python3
"""Pins for instruction sentences that must match the code and the card.

Reads tracked text only. No network, no services, no live house.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parent / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off
import offline_skip as osk  # noqa: E402 — probes/fixtures: SKIP what this copy lacks

REPO = Path(__file__).resolve().parent.parent

PASS = 0
FAIL = 0

CARD_LOG = (
    "the server log has a short entry under the reference. "
    "Full detail is logged only when the diagnostic switch "
    "HEARTH_RAW_ERROR_DIAGNOSTICS is on, and it is off by default."
)


def check(label, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"[PASS] {label}")
    else:
        FAIL += 1
        print(f"[FAIL] {label} — {detail}")


def flat(text):
    return re.sub(r"\s+", " ", text).strip()


def runbook_text():
    return (REPO / "transporter" / "MOVE_IN_RUNBOOK.md").read_text(encoding="utf-8")


def card_log_places():
    text = runbook_text()
    _, _, rest = text.partition("**Reading a `fail` verdict.**")
    para, _, _table = rest.partition("| reason |")
    export = next(ln for ln in text.splitlines() if "export-failed (rc N)" in ln)
    snapshot = next(ln for ln in text.splitlines() if "snapshot-failed (rc N)" in ln)
    check(
        "fail-verdict paragraph uses the card's log sentence",
        CARD_LOG in flat(para),
        flat(para)[:240],
    )
    check(
        "export-failed row uses the card's log sentence",
        CARD_LOG in flat(export),
        flat(export)[:240],
    )
    check(
        "snapshot-failed row uses the card's log sentence",
        CARD_LOG in flat(snapshot),
        flat(snapshot)[:240],
    )


def step7_lines(text):
    lines = text.splitlines()
    start = next(i for i, ln in enumerate(lines) if ln.startswith("7. Busy until done"))
    end = next(i for i in range(start + 1, len(lines)) if lines[i].strip() == "")
    return lines[start:end]


def step7_indent():
    lines = step7_lines(runbook_text())
    cont = lines[1:]
    bad = [ln for ln in cont if not (ln.startswith("   ") and not ln.startswith("    "))]
    orphan = [ln for ln in cont if ln.strip() == "something is holding"]
    check(
        "runbook step 7 continuations use a 3-space indent",
        not bad and not orphan and len(cont) >= 4,
        f"bad={bad[:2]!r} orphan={orphan!r}",
    )


SWITCH_WHERE = (
    "Set it in `.env.letta` (or the process environment for a CLI run). "
    "The Hearth reads it at server start (`scripts/error_surface.py`)"
)


def raw_switch_located():
    text = runbook_text()
    _, _, rest = text.partition("**Reading a `fail` verdict.**")
    para, _, _table = rest.partition("| reason |")
    export = next(ln for ln in text.splitlines() if "export-failed (rc N)" in ln)
    snapshot = next(ln for ln in text.splitlines() if "snapshot-failed (rc N)" in ln)
    for label, chunk in (
        ("fail-verdict paragraph", para),
        ("export-failed row", export),
        ("snapshot-failed row", snapshot),
    ):
        check(
            f"{label} says where the raw-output switch is set and that it is read at server start",
            SWITCH_WHERE in flat(chunk),
            flat(chunk)[:220],
        )


CLEAN_FOR_TTS = (
    "strips markdown and emoji, then collapses whitespace; "
    "a pronunciation map is not implemented"
)


def clean_for_tts_sentence():
    if osk.withheld("AGENTS.md"):
        osk.skip("the clean_for_tts sentence check reads AGENTS.md, left out of this copy")
        return
    text = (REPO / "AGENTS.md").read_text(encoding="utf-8")
    check(
        "AGENTS.md describes clean_for_tts without banning a pronunciation step",
        CLEAN_FOR_TTS in flat(text) and "does not apply a pronunciation map" not in text,
        "missing the descriptive sentence" if CLEAN_FOR_TTS not in flat(text) else "still reads as a ban",
    )


FENCE_QUALIFIED = (
    "once the fence has been applied and checked",
    "Sleeptime stays off until the Steward has confirmed that",
)


def identity_promise():
    bare = []
    for root_name in ("docs", "orientation", "website"):
        root = REPO / root_name
        for path in sorted(root.rglob("*")):
            if path.suffix not in {".md", ".html"} or not path.is_file():
                continue
            text = path.read_text(encoding="utf-8")
            for para in re.split(r"\n\s*\n", text):
                if "cannot read or alter" not in para and "physically cannot read" not in para:
                    continue
                if any(phrase not in para for phrase in FENCE_QUALIFIED):
                    bare.append(str(path.relative_to(REPO)))
    check(
        "every identity-fence promise in docs, orientation, and the website is qualified",
        not bare,
        ", ".join(bare),
    )


def main():
    card_log_places()
    step7_indent()
    raw_switch_located()
    clean_for_tts_sentence()
    identity_promise()
    print(f"PASS {PASS} / FAIL {FAIL}")
    return osk.exit_code(FAIL != 0)


if __name__ == "__main__":
    raise SystemExit(main())
