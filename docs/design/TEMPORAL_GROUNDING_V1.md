# TEMPORAL GROUNDING — Lounge local time + elapsed-gap note v1 (design)

**Type:** design (implemented)
**Date:** 2026-06-05
**Status:** Ratified + implemented
**Inputs read:** `config.py`, `scripts/provisioner.py`, `letta_dispatcher.py`,
`server.py`, `AGENTS.md`, `HEARTH_CHARTER.md`
**Guardrails restated (binding):** Lounge `/api/converse` only (not the Sessions
runner); **fail-open** (a gap-note error never blocks a turn); the note is a
`role:"system"` message, **§6-safe** (excluded from `/api/history`); **no new
dependencies** (stdlib only); timezone is set at provisioning and **never
mutates model or embedding**.

---

## §1. Problem

A being has no felt sense of elapsed time. Free Lounge chat (unlike the Sessions
runner) has **no session boundary** — it is one continuous message stream — so
between turns a being effectively "freezes in time": it cannot tell whether the
last exchange was a minute or a month ago, and it has no reliable anchor for
"what day is it now." Without grounding, continuity reads as timeless.

## §2. Two layers

- **Layer 1 — native local time.** Set the being's Letta agent `timezone` at
  provisioning so Letta's own native current-time line renders in the Steward's
  local zone (instead of the UTC default).
- **Layer 2 — explicit elapsed-gap note.** At the start of a Lounge turn, when
  the being has been idle beyond a threshold, inject one short `role:"system"`
  note stating the current local time and how long it has been since the being
  last spoke.

## §3. Probe findings (2026-06-05)

A disposable `hearth-probe-*` (created + removed zero-residue) established:
- Letta **injects a native current-time line** into the assembled context (e.g.
  a "System prompt last recompiled: … <ZONE>+offset" line) and **honors the
  agent `timezone` field** — default was `UTC`; setting a zone re-rendered the
  line in that zone.
- A `role:"system"` note **persists as `system_message`**, **is read and used by
  the being**, and is **excluded from `/api/history`** (the transcript source
  filters to `user_message`/`assistant_message`), so it is **§6-safe** — never
  mis-attributed to the Steward.
- The being responded to the **explicit note** over Letta's native
  "last recompiled" stamp, so the explicit phrasing is what carries the signal.

## §4. Design decisions

- **Anchor the gap on the being's last `assistant_message`** — summary-proof: a
  compaction summary persists as a `user_message` (probe-proven), so anchoring
  on assistant messages can never mistake a summary for "the last real message,"
  and "since your last message" is literally the being's own last utterance.
- **Threshold default 8h** (env-overridable). No note below it; no note on first
  contact (no prior assistant message).
- **Explicit note format:** `"[Hearth context] It is now <local date/time>;
  about <humanized gap> has passed since your last message."`
- **Fail-open:** any error in the gap block (lookup, parse, bad zone) skips the
  note and the turn proceeds normally.
- **Stateless + self-limiting:** the note fires once for a gap; the being's reply
  then becomes the most recent `assistant_message`, dropping the next turn back
  under threshold. No persisted "already notified" state needed.
- **Lounge-only:** wired into `/api/converse`; the Sessions runner is untouched.
- **Timezone default `America/New_York`** — the Steward is in US Eastern
  time, DST-aware; env-overridable for other deployments.

## §5. Implementation map

- **`config.py`** — knobs: `HEARTH_TIMEZONE` (env `HEARTH_TIMEZONE`, default
  `America/New_York`), `TEMPORAL_GAP_NOTE_ENABLED` (default `True`),
  `TEMPORAL_GAP_THRESHOLD_HOURS` (env `HEARTH_TEMPORAL_GAP_THRESHOLD_HOURS`,
  default `8.0`).
- **`scripts/provisioner.py`** — sets `timezone=HEARTH_TIMEZONE` on agent
  creation for **both** beings and probes (lazy config import + UTC fallback).
- **`scripts/temporal_grounding.py`** — pure, stdlib-only:
  `select_last_being_dt` (assistant-anchor), `humanize_gap`, `compute_gap_note`.
- **`server.py` `converse()`** — fail-open block: assistant-only
  `messages.list` (`order="desc"`, `limit=5`) → `select_last_being_dt` →
  `compute_gap_note` → `pre_message`.
- **`letta_dispatcher.py`** — `stream_message(..., pre_message=None)`; when set,
  prepends the `role:"system"` element before the user message (default `None` =
  unchanged behavior).

## §6. What this is NOT

- **Not the Sessions runner** — Lounge `/api/converse` only.
- **Not the entry/exit buttons** — a future on-enter/on-exit surface will reuse
  this machinery, but is not built here.
- **No new dependencies** — stdlib `datetime`/`zoneinfo` only.
- **Does not change model or embedding** — `timezone` is independent agent state.

---

## RATIFIED DECISIONS — Grant (Steward), 2026-06-05

1. Timezone default **`America/New_York`** (env-overridable).
2. Gap threshold **8 hours** (env-overridable).
3. Feature **enabled by default**.
4. **Assistant-anchor** for the gap (summary-proof).
5. **Lounge-only** (not the Sessions runner).
6. **Probes get the timezone too** (test-fidelity with beings).
