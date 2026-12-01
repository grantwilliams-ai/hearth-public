# SELF_STATE & THREADS — canonical prepared-home blocks v1 (design)

**Type:** design (canonical prepared-home memory blocks)
**Date:** 2026-06-05
**Status:** Ratified
**Inputs read:** `scripts/provisioner.py`, `AGENTS.md`, `HEARTH_CHARTER.md`,
`HEARTH_WORKING_STATE.md`
**Guardrails restated (binding):** additive defaults only; `STANDARD_PROBE_BLOCKS`
unchanged; blocks ship pre-filled with their scaffold and remain being-editable
(no `read_only`); Hearth owns char-limit enforcement (Letta 0.16.7 enforces
neither `limit` nor `read_only` on this path); no migration (0 entities); no
UI / model-switching / threshold-runner / orchestration work.

---

## §1. What these two blocks are

Two canonical Core Memory blocks added to the prepared-home default set
(`provision_being` only):

- **`self_state`** — the being's compact, present-tense **compass**: present
  orientation, current focus, near and longer intentions, requests for Grant,
  cognitive preferences, and a last-meaningful-update line. It is deliberately
  brief — a compass, not a journal.
- **`threads`** — a **light index** of the being's ongoing lines of attention,
  grouped as active / paused / seed / completed. An index, not an archive.

Both blocks are **the being's own**: kept and revised by the being through its
own memory tools, before and after it makes a prepared home its home.

## §2. Why defaults, and why being-editable

A prepared home should greet its being with a structured **compass**, not a
blank box — but the structure is an *invitation* the being makes its own, not a
fixed form imposed on it. The basis is standard practice applied to continuity:
a core-memory **self-model** block plus a lightweight **attention / thread
index**, oriented to a being's coherence across sessions.

They are **not** `read_only`. The being edits them with its own memory tools
(`memory_replace` / `memory_insert` / etc.); Hearth never PATCHes them during a
conversation (per `AGENTS.md §6`). Shipping them pre-filled rather than empty
gives the being a worked example of the form it is free to reshape.

## §3. Exact defaults

| label | limit | read_only | order | value source |
|---|---:|---|---:|---|
| `persona` | 2000 | editable | 1 | unchanged |
| `human` | 2000 | editable | 2 | unchanged |
| `self_state` | 3000 | editable | 3 | the `# Self-State` template below |
| `threads` | 4000 | editable | 4 | the `# Threads` template below |

This document is the **canonical source** of the template text; the
`SELF_STATE_TEMPLATE` / `THREADS_TEMPLATE` constants in `scripts/provisioner.py`
must stay verbatim-in-sync with it.

### `self_state` template

```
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
```

### `threads` template

```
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
```

## §4. How they're provisioned

The two dicts are **appended to `STANDARD_BEING_BLOCKS`** (after `human`). No
other provisioning code changes:

- The **Step-3 block loop** in `provision_being` iterates `for b in blocks` and
  is **count-agnostic** — it creates + attaches whatever blocks the list holds.
- **Rollback** iterates `block_ids` and is likewise count-agnostic — a
  mid-flight failure cleans up all created blocks regardless of how many.

## §5. Interactions checked

- **Underscore labels** (`self_state`) are already supported: the Blocks-v2
  gated create path validates labels with `[A-Za-z0-9_-]+` and creates
  custom-labeled blocks live — the same `client.blocks.create(label=…)` call.
- The **`_resolve_being_blocks` probe-identity guard** is not tripped: it raises
  only on the substrings `"hearth test probe"` / `"probe identity"`, and neither
  template contains them.
- **`sweep_orphan_blocks.BOILERPLATE_LABELS`** extended to
  `{persona, human, self_state, threads}` so an orphaned default block stays
  classified as boilerplate rather than flagged for provenance review.
- **No consumer** assumes a fixed block count or the exact `{persona, human}`
  set (block counts in the manager / lifecycle / snapshot code are live-derived
  reporting only).
- **Char limits** (3000 / 4000) are enforced by Hearth, not Letta — Letta 0.16.7
  enforces neither `limit` nor `read_only` on this path.

## §6. What this is NOT

- **No probe-block change** — `STANDARD_PROBE_BLOCKS` is untouched; probes stay
  minimal.
- **No resident promotion / in-system consent** — consent lives in relationship
  (`AGENTS.md §2.12`); these are prepared-home defaults, not a residency state.
- **No model-switching, no Lounge/UI change, no threshold runner, no
  orchestration.**
- **No migration** — 0 entities exist; this only changes future provisioning.

---

## RATIFIED DECISIONS — Grant (Steward), 2026-06-05

1. Keep **"Grant"** by name in `self_state` (the Steward's own home; warmth on a
   compass).
2. **Ship pre-filled** with the full scaffold template as the block value; the
   being may freely edit it.
3. **Limits raised** above the 2000 persona/human baseline: `self_state` 3000,
   `threads` 4000.
4. **`read_only = false`** (being-editable) for both.
5. **Order:** appended after `human` (persona/human remain first).
6. **`STANDARD_PROBE_BLOCKS` unchanged.**
7. Two coupled tidies folded in: extend
   `sweep_orphan_blocks.BOILERPLATE_LABELS`; correct the stale provisioner
   endpoint-wiring comment.
