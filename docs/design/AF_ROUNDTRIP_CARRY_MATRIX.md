# AGENTFILE ROUND-TRIP — single-agent carry matrix (findings)

**Type:** findings (measured) — empirical probe result, no code/spec change here.
**Date:** 2026-06-11
**Status:** Measured + teardown-verified. Qualifies `HEARTH_STATE.md` §21-H, §17.
**Probe:** `probes/probe_af_carry_matrix.py` (committed `632da6b`); disposable,
zero-residue, being-scoped survivor verify.
**Substrate:** Letta server 0.16.7 / `letta-client` 1.10.3; local default chat
model (`mistral-small:24b`) + `mxbai-embed-large` embedding; no external spend.
**Discipline:** counts / hashes / verdicts only — no raw agent/block/conversation
IDs, no `.af` contents, no transcript text.

---

## §1. What was tested

One disposable `hearth-probe-*` agent was given a known fixture, exported to
`.af`, re-imported as a fresh agent (`append_copy_suffix=True`), and the import
was interrogated to measure what survived a single-agent export→import
round-trip. Fixture: 6 implicit/default-stream turns; 2 profile threads
(`conversations.create`) of 4 live turns each; 1 archival locator
(`passages.create`) with a controlled `created_at` of 2020-01-01; 1 model-side
core-block edit (`core_memory_append`). Ground truth captured as counts +
SHA-256 content hashes; the implicit/default stream was isolated as
agent-wide-minus-profile-threads (keyed by message id).

## §2. Format reality

- **v2 "multi-entity" is the only available export format.** Server-default
  export emitted v2 (agents=1, tools=7, blocks=2, files=0, groups=0; ~43 KB).
- **v1 legacy export is refused.** `export_file(use_legacy_format=True)` →
  HTTP **400 "Legacy format is not supported"**. There is no v1 fallback on
  this build. (The probe plumbs `--legacy-format` for the day the server adds
  it; today that leg reports UNAVAILABLE.)

## §3. The carry matrix (v2, single-agent export)

| Cell | Verdict | Evidence (counts / hashes) |
|---|---|---|
| Core blocks + edited value | **CARRY** | 2 → 2 blocks; edited `persona` block **SHA-256 matches** (model-side append carried byte-identical) |
| Implicit/default message stream | **CARRY** (content + roles + timestamps) | source-implicit 17 == import agent-wide 17; positional role/date/content-hash sequences **all match**; content carry 17/17 |
| — message `otid` | **NOT preserved** | otid carry 0/17 (regenerated on import) |
| Profile-thread conversations | **NO-CARRY** | import conversations **0 / 2** |
| Archival memory (passages) | **NO-CARRY** | import total passages **0**; seeded locator absent |
| Tool set + llm/embedding config | **CARRY** | 7 → 7 tools (set match); llm handle + context_window + embedding handle all match |

## §4. Resolved caveats (the two previously-inconclusive cells)

- **Implicit-stream `.date` + roles carry — YES (authoritative).** With the
  implicit-only ground truth, counts line up (17 == 17), so the positional
  element-wise compare runs: role sequence, `.date` (per-message timestamp)
  sequence, and content-hash sequence are **all True**. The secondary
  hash-keyed number (`date_preserved 13/17`) was a **content-collision pairing
  artifact** — a few short identical assistant replies share a content hash, so
  the order-independent matcher mis-pairs them; it is **not** a real timestamp
  loss. Authoritative reading: roles + original `created_at` preserved on every
  carried implicit message.
- **`otid` — NOT preserved (0/17).** The import re-generates message otids; the
  original client-trace ids do not round-trip. Do not rely on otid identity
  across `.af`.
- **Archival — NO-CARRY, cleanly (not re-embed).** An **unfiltered**
  `passages.list(agent_id=import)` returned **0** passages. The source honored
  the controlled `created_at` (source row stamped 2020-01-01), so the seed was
  correct — the loss is entirely in the export/import path, not the insert. This
  retires last leg's ambiguity (the earlier "semantic search hit" was a
  permissive-fallback artifact, not a real row).

## §5. Warm-start / backfill verdict

A **single-agent `.af` round-trip alone is not a viable native historical-
backfill vector** for a being that has **profile-thread conversations** or
**archival memory** — both drop entirely. It **does** preserve a being whose
history lives wholly in the **implicit/default stream** (roles + original
timestamps intact), **plus** core blocks, tool set, and llm/embedding config.
There is **no v1 fallback** (server 400). Message `otid`s are not stable across
the round-trip.

**How this qualifies §21-H:** the deferred note ("`.af` import is the only
possible vector … carries role + `created_at`; needs its own probe") is now
probed. "Only possible vector" still holds, but "carries role + `created_at`"
is true **only for the implicit/default stream**; profile threads and archival
are lost. Any backfill pipeline built on `.af` must either restrict to
single-thread histories or pair `.af` with a separate carrier for profile
threads + archival.

## §6. Drops into the MEMORY_MAP "?" cells as:

| MEMORY_MAP cell | Result |
|---|---|
| core blocks (incl. self-edited value) | **CARRY** (hash-identical) |
| implicit/default messages — roles | **CARRY** |
| implicit/default messages — `created_at` | **CARRY** |
| implicit/default messages — `otid` | **DROP** (regenerated) |
| profile-thread conversations + history | **DROP** |
| archival passages (+ `created_at`) | **DROP** |
| tool registry / attachment | **CARRY** |
| llm handle / context_window / embedding | **CARRY** |
| export format available | **v2 only** (v1 → 400) |

## §7. Method / discipline note

Disposable `hearth-probe-*` source; import torn down by a direct wrapper
(no manifest/scaffold, `_copy` name) mirroring `being_lifecycle`'s cascade;
source torn down by `probe_lifecycle` delete; both end in a **being-scoped
survivor verify** (never a global 0/0/0). All runs left zero residue
(probes/, beings/, temp dirs, live-agent count all clean). `--legacy-format`
is plumbed but server-unsupported today.

## §8. Phase-2 addendum (2026-06-11) — authored-injection round-trip

A follow-on probe constructed authored "legacy" turns into a stock `.af`'s
`agents[0]["messages"]` array and imported it as a fresh agent (two variants:
append-after-stock, and mostly-authored). Disposable `hearth-probe-*`, torn
down to 0/0. This refines three details above and adds the feasibility headline.

- **On-disk timestamp field is `created_at`, not `.date`.** The serialized
  `.af` message object's timestamp field is **`created_at`** (ISO-8601 with
  offset). The §4 / §6 note that "the field is `.date`" was true **only of the
  SDK `LettaMessage` object** returned by `messages.list` (`.date` populated,
  `.created_at` None) — **not** of the on-disk `.af` JSON. So the two surfaces
  differ: **SDK read surface `.date` ↔ on-disk `.af` `created_at`.** An authored
  `.af` message must carry **`created_at`** (there is no `date` key on disk).
- **Authored message-id schema.** Message ids in the `.af` are **file-local
  `message-<int>`** placeholders (small integer suffix). Import **hard-fails
  (HTTP 400, "should have integer suffix")** on uuid-suffixed ids, and **remaps**
  the file-local ids to fresh server uuids on import — so **authored ids are not
  preserved** (by design; reconcile via `in_context_message_ids`, not by id
  identity). This corrects the impression (from real exports' masked ids) that
  ids are uuids in the file: they are integer placeholders.
- **`otid` — partially preserved, not fully regenerated.** §3/§4 read otid as
  0/17 (regenerated). In the Phase-2 run otid was **partially preserved (2/4 per
  variant, role/position-correlated)**, so "fully regenerated" overstates it.
  Minor nuance; either way, **do not rely on otid identity** across a round-trip.
- **Feasibility headline.** Authored legacy **user/assistant** turns injected
  into the implicit stream **import present, ordered, correct-role, back-dated,
  and live-in-context** — verified on both variants. The mechanism: file-local
  **`message-<int>`** ids + **`in_context_message_ids`** linkage (the listed tail
  comes back live in `GET /v1/agents/{id}/context`), with **array position — not
  `created_at` — governing order** (a legacy turn must sit earlier in the array
  to read as "before" later history; `created_at` carries but does not reorder).
  `created_at` is preserved natively (the import path does not stamp "now").
  Full recipe and the warm-start design: **`docs/design/TRANSPORTER_V1_SPEC.md`**.

## §9. Warm-start E2E findings (2026-06-12)

The Transporter v1 warm-start path was run end-to-end against a **real donor**
import (synthetic 14-turn history → front-end → donor `.af` → back-end →
`import_file` → verify → teardown), settling two things the addendum left open.

- **Fresh-provision donor stream is system-head-only.** A 0-turn
  `provision_probe` exports a `.af` whose `agents[0].messages` is **exactly one
  `system` message**, and that id is in `in_context_message_ids`. There are **no
  seeded boot/login turns** to preserve. So the warm-start back-end's
  **`--donor-turns drop` is the correct default**: keep the donor system head,
  author the history after it, append nothing else (this resolves the gap-B
  open question — drop vs. after). A practical consequence: with no donor
  user/assistant message to mirror, the emitter falls back to its recon key
  template (and says so); that fallback was exercised here and imported cleanly.
- **Verify in-context membership by message id, NOT by timestamp string.** When
  checking tail-live / in-context membership, match on **message id**. The SDK
  read surface (`messages.list`) exposes `.date` (a datetime repr) while
  `GET /v1/agents/{id}/context` returns `created_at` (ISO-8601 string); the two
  are the *same* timestamp in *different* surface forms, so a naive string
  compare reports false mismatches. This extends the §8 **SDK `.date` ↔ on-disk
  `created_at`** note to a third surface (the live `/context` endpoint) and to
  the verification method itself.
- **Headline — warm-start proven on a real donor.** Every property carried:
  **present / ordered / roles / back-dated `created_at` / tail-live-in-context /
  blocks / tools**. Both durability tiers were confirmed in one run — the
  trailing window came back live-in-context while the earlier turns imported as
  **present-but-not-in-context** (durable history, not in the live prompt). A
  streaming smoke turn passed. Disposable probes only; **torn down to 0/0** with
  zero residue.

## §10. Task C re-prove with the NEW OWUI front-end (2026-06-12)

Re-ran the warm-start E2E using the upgraded `frontend_owui.py` output. Every
property carried again (present / ordered / roles / back-dated / tail-live /
both tiers / blocks / tools / streaming smoke); torn down to 0/0. Two method
findings worth pinning:

- **`export_file` serializes only the IN-CONTEXT messages.** Exporting a freshly
  imported agent returned just the system head + live tail — the earlier
  present-but-not-in-context turns were absent from the `.af`, even though all
  messages were really stored. To verify an import's *full* contents, read the
  live agent: `messages.list` for the complete stored stream and
  `agent.message_ids` for the in-context set — **never re-export to count
  messages** (export is a context-window snapshot, not a message-store dump).
- **The donor must carry all four block labels.** `backend_af.set_block_values`
  only updates blocks that **already exist** in the donor `.af` (label match →
  value), so `self_state` / `threads` need landing blocks or their authored text
  has nowhere to go (the emitter warns "no matching donor block found"). A
  default `provision_probe` seeds only the 2-block probe set (`persona` /
  `human`); provision the donor with the **canonical 4-block being scaffold**
  (`STANDARD_BEING_BLOCKS`) instead.
