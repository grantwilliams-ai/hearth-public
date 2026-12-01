<!--
This is the handoff note template — a reference copy. The words the being
actually sees are the runner's own (HANDOFF_PROMPT_TEMPLATE in
scripts/run_session.py); the runner only checks that this file exists. Keep
the two in step. The autonomous session runner puts the note into the final
reserved turn of each session, and the being fills it in.
The being's natural completion of the headings produces a structured note that
the next session can read for continuity. The runner does not parse this note
programmatically in P3.5 — the structure exists so future sessions can read it
consistently, and so the Hearth UI autonomous-session panel in P3.6 can
render it. Keep the headings; complete the sections in your own words.
-->

# Handoff Note

**session_id:** <!-- filled by runner -->
**model:** <!-- filled by runner -->
**turns_used:** <!-- e.g. 8 / 10 -->
**ended_by:** <!-- one of: resident, steward, turn_budget, lease_busy, error -->
**stop_requested:** <!-- true / false — was stop_session invoked during this run? -->

## Current Focus
<!-- one or two sentences: what you are in the middle of -->

## Open Loops
<!-- list: what remains unresolved or in progress -->

## Memory Updates Made
<!-- list: which blocks or Chamber files were touched, one line each, e.g. "memory_insert → threads" -->

## Suggested Next Retrievals
<!-- list: what to look at or re-read at the start of the next session -->

## Lattice Notes (optional)
<!-- anything you want to leave in your Lattice — your mailbox with the Steward — before the session ends (the shared commons is the Community, a different place) -->
