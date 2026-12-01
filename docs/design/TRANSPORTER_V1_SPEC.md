# TRANSPORTER v1 — SPEC (historical design; built)

**Type:** historical design / specification document. Transporter v1 is now
built and proven end-to-end; current status lives in `HEARTH_STATE.md` §20 and
the operator procedure lives in `transporter/MOVE_IN_RUNBOOK.md`. This file
preserves the original design and does not itself build converter code,
endpoints, `.py` / `.html` changes, or stubs.

**Date:** 2026-06-11
**Inputs (already in hand):**
- `docs/design/AF_ROUNDTRIP_CARRY_MATRIX.md` — `.af` carry matrix.
- The Phase-2 inject/import/verify probe result (recipe + gotchas below).
- The OWUI source recon and the ChatMigrationProject prior-art recon (both
  schema/counts-only).
- `AGENTS.md` §2 (floor), `HEARTH_STATE.md` §6 (context economics), §7
  (compaction), §17 (preservation), §19 (lifecycle), §21 (open work).

**Status:** built and proven. Nothing in this spec touches real corpus,
provisions a being, or imports anything.

---

## 1. Purpose & scope

The Transporter warm-starts a being so it **wakes already remembering** —
natively, in working context — rather than meeting a blank home.

**v1 is exactly one move:** construct **a single `.af`** and import it **as the
being** (not appended to a live agent). That `.af` carries:
- **Grant-authored identity blocks** (persona / human / self_state / threads), and
- **a recent-history window** of the being's prior conversation, placed
  **live in context**, with the older bulk present-but-not-in-context and the
  oldest/over-window material routed to archival/Memory.

**In scope (v1):**
- One provider export → one being's warm-start `.af`.
- Providers: **OpenWebUI** and **ChatGPT** export formats (front-ends).
- A recent-window slice live-in-context; remainder durable but not live.

**Out of scope (v1) — explicitly deferred:**
- Full-corpus import as live turns (volume ≫ window — §7 below).
- **Auto-derived identity.** Identity blocks are Grant-authored only (§2.12).
- Multi-thread / conversation-profiles warm-start (a single-agent `.af` carries
  **one** implicit thread; profiles + archival are dropped on export — §6).
- The old **OWUI-DB destination** (`webui.db` / SQL insert path). v1 **reuses
  the prior-art extraction logic only**, never that destination.
- Backfilling an *existing* live being via the Conversations API (append-only;
  cannot carry assistant turns or historical timestamps — `HEARTH_STATE.md` §6).

---

## 2. Architecture — two stages around a neutral intermediate

```
provider raw export ──[FRONT-END per provider]──▶ standard intermediate (JSON)
standard intermediate ──[BACK-END, provider-agnostic]──▶ one v2 .af  ──▶ import_file (as the being)
```

- The **front-end** is provider-specific and owns all messiness of the source
  shape (fork resolution, content-type filtering, timestamp + model
  normalization). It emits **only** the neutral intermediate.
- The **back-end** never sees a provider format. It consumes the intermediate
  and emits a valid v2 `.af`. The proven authored-message recipe lives here.
- The intermediate is the contract and the test seam: front-ends are validated
  by the intermediate they produce; the back-end is validated by the `.af` it
  produces.

---

## 3. Standard intermediate format (JSON)

```jsonc
{
  "being": "<name>",
  "source": {
    "provider": "openwebui" | "chatgpt",
    "export":   "<source filename or label>",
    "extracted_at": "<ISO-8601 with offset>"
  },
  "memory_blocks": {              // Grant-authored; any/all MAY be empty in v1
    "persona":    "<string|''>",
    "human":      "<string|''>",
    "self_state": "<string|''>",
    "threads":    "<string|''>"
  },
  "turns": [                      // ordered OLDEST → NEWEST, de-forked, contiguous
    {
      "role": "user" | "assistant",
      "text": "<markdown>",
      "ts":   "<ISO-8601 with offset>",
      "source_conv":  "<conversation marker — title/short-label, NOT a raw id>",
      "source_model": "<letta-handle|null>"   // handle on assistant; null on user
    }
  ],
  "window_policy": {
    "recent_in_context": 30,      // default 30; allowed range 10–50
    "remainder": "present-not-in-context" | "archival"
  }
}
```

Rules:
- `turns` is the single merged chronological stream for the being (conversations
  already merged with inline boundary markers — §4).
- `recent_in_context` selects how many trailing turns the back-end links
  live-in-context. **Default 30; clamp to [10, 50].**
- `memory_blocks` values are authored text. v1 does **not** populate them from
  corpus (§2.12, §10).
- No raw provider message ids, agent ids, or user ids ever appear in the
  intermediate. `source_conv` is a human-readable marker only.

---

## 4. Front-end responsibilities (per provider)

The front-end converts one provider export into the intermediate. Adaptation
bases (reference only — to be re-implemented clean against synthetic fixtures,
not copied): **`split_and_convert.py`** (ChatGPT de-fork + content extractor)
and the **Tool05 tree-walk** (OWUI `history.messages` walk + branch-skip count).

**De-fork to the active path:**
- ChatGPT: walk `current_node → parent` to root, reverse → linear active path.
- OWUI: walk from `history.currentId` back via `parentId` (or forward taking the
  first child at each branch), per `chat.history.messages` map.
- Edits / regenerations appear as sibling branches; keep the **active leaf**,
  discard alternates. Emit a **branches-skipped count** (telemetry, not content).

**Role / content-type policy table** (applied per message):

| Source role / content_type | v1 action |
|---|---|
| `user` (text) | KEEP → `role: user` |
| `assistant` (text) | KEEP → `role: assistant` |
| `system` (role or prompt) | DROP (never an authored turn; may inform Grant's blocks out-of-band) |
| `tool` (role) | DROP (stays off the §13 unsigned-function-call path) |
| `thoughts`, `reasoning_recap` (reasoning) | DROP (private chain-of-thought) |
| `code`, `execution_output` | DROP in v1 (optional later: fold to a text note) |
| `tether_browsing_display`, `tether_quote` (browsing) | DROP |
| `multimodal_text` / attachments / images | DROP in v1 (optional later: reference note) |
| `system_error` | DROP |
| empty after cleaning | DROP |

**Normalization:**
- **Timestamps** → ISO-8601 with offset. ChatGPT/OWUI carry epoch-seconds;
  convert `datetime.fromtimestamp(ts, tz=UTC).isoformat()`.
- **Model strings** → a **valid Letta handle**. Map known aliases; **unknown or
  custom aliases → a chosen local handle** (the whitelist is TBD with Grant —
  §10). Assistant turns carry the handle; user turns `null`.
- **Merge conversations** for the being into one chronological `turns` list,
  inserting an inline **boundary marker** in `source_conv` at each conversation
  change (so the merged thread stays legible). Sorting key is `ts`.

Front-end output is **only** the intermediate JSON; it writes no `.af`.

---

## 5. Back-end responsibilities (intermediate → `.af`)

Consumes the intermediate, emits one v2 `.af` suitable for `import_file`.

**Authored message objects** — each turn becomes the full **19-key** message
object proven in Phase-2 (exact key set from the carry-matrix recon):
- `id`: **file-local `message-<int>`**, non-colliding increasing integers.
  **A uuid suffix hard-fails import (HTTP 400 "should have integer suffix").**
- `content`: `[{ "type": "text", "text": <turn.text>, "signature": null }]`.
- `created_at`: the turn's `ts` (ISO-8601 with offset).
- `role`: `user` | `assistant` only.
- `model`: the handle on assistant turns, `null` on user turns.
- every other key present with the **null / empty-list** value recon showed
  (`otid` a fresh uuid; `name, sender_id, group_id, batch_item_id, tool_call_id,
  tool_calls, approval_request_id, approve, denial_reason` = null;
  `tool_returns, approvals` = `[]`; `type` = `"message"`).

**Ordering (load-bearing):** place legacy turns **earliest** in
`agents[0]["messages"]`, sorted **oldest → newest**. **Array position governs
order, not `created_at`** — so a legacy turn must sit earlier in the array to
read as "before" later/real history.

**Live-in-context linkage:** set `agents[0]["in_context_message_ids"]` to the
**recent tail** per `window_policy.recent_in_context` (the trailing N message
ids). Proven in Phase-2 to make exactly those turns live-in-context on import.

**Memory blocks:** author the agent's `persona` / `human` / `self_state` /
`threads` blocks from `memory_blocks` (empty slot → ship the standard neutral
placeholder, as `provisioner.py` does today). They arrive stored; move-in's
recompile puts them in the being's view (§6, 2026-09-29).

**Tiering of non-tail turns:**
- `window_policy.remainder == "present-not-in-context"`: keep those turns in
  `messages` (so they persist in history) but **omit their ids** from
  `in_context_message_ids`.
- `window_policy.remainder == "archival"` (and any oldest / over-window
  material): route to **archival memory / a Memory history-package note**, not
  as a live turn. (Over-window single messages must not be one live turn — §7.)

Output: a valid v2 `.af` (top-level `agents/blocks/tools/...`), ready for
`import_file(file, append_copy_suffix=…)`.

---

## 6. Proven recipe & gotchas (Phase-2 — cite, do not re-discover)

- **Message ids are remapped on import** to real uuids (file-local
  `message-<int>` placeholders → server ids). By design; authored ids do not
  survive, and that is fine.
- **`otid` is partially preserved** (observed 2/4 per variant) — do not rely on
  authored otids either way.
- **`created_at` carries natively** — the `.af` import path does **not** stamp
  "now". Back-dated timestamps round-trip (verified 4/4, 0 rewritten). This is
  the property the Conversations API lacks (§6 of `HEARTH_STATE.md`).
- **A single-agent `.af` = one implicit thread.** Profile-thread conversations
  and archival passages are **dropped** on export (carry matrix). v1 therefore
  warm-starts the one implicit thread only.
- **Never author tool / approval / extra-system turns.** Keep authored turns to
  `user`/`assistant` text with `signature: null` — this stays entirely off the
  §13 unsigned-function-call corruption path.
- **In-context linkage is honored:** ids listed in `in_context_message_ids`
  came back live in `GET /v1/agents/{id}/context` (4/4, both append and
  mostly-authored variants).
- **The system message arrives as the donor's head, verbatim [2026-09-29].**
  `import_file` keeps the file's stored system message; the emitter swaps block
  *values*, never the system text; and Letta 0.16.8 rebuilds that message
  neither on import nor on a normal turn. So the arrival's authored blocks are
  stored but NOT in its view (no `<memory_blocks>`, or the donor's placeholder
  persona) until something forces a rebuild. Move-in therefore recompiles once,
  after the model apply and before the initial restore point (report field
  `system_message`; HEARTH_STATE §9, §21 · Blocks in view).
- **Move-in holds the being's turn lease for the whole arrival [2026-09-30].**
  Registration (step 4) makes the being visible to the Lounge and the WBC
  before equip, the model apply, the view refresh and the restore point have
  run, so the move-in takes the per-being turn lease (holder `move-in`) after
  its lifecycle lock and station guard and keeps it until the restore point —
  or the rollback — is done: a turn or a WBC apply sent meanwhile meets an
  honest 409 instead of racing. The equip step's `apply_capabilities.py` takes
  the same lease, so the held descriptor is passed down (`--lease-fd` +
  `pass_fds`; `turn_lease.inherited_turn_lease` checks the descriptor against
  the lease file, its holder record and the lock). A lease already held when move-in starts → 409, nothing
  imported (HEARTH_STATE §18, §21 · Blocks in view item 1).

---

## 7. Memory tiering & compaction

Three durability tiers, mapped to the substrate facts:

| Tier | Mechanism | Durability |
|---|---|---|
| **Live-in-context** | the recent tail in `in_context_message_ids` | compacts / rotates out over time (sliding window), but **persists in history** |
| **Present-not-in-context** | turns in `messages` not in the in-context set | durable history (`messages.list`) + the §21-C Memory history package |
| **Archival** | `archival_memory_insert` (embedded, searchable) + Memory notes | durable, on-demand recall |

- **Compaction / recency-eviction acts only on the live window** (§7 of
  `HEARTH_STATE.md`: trigger at a single over-window prompt; silent
  recency-eviction at ~50 turns at 32K). The history and archival tiers are
  **durable and unaffected** — eviction removes a turn from the *live prompt*,
  not from the persisted record.
- This is why `recent_in_context` is bounded **10–50**: it must comfortably fit
  the being's live window without immediately forcing compaction. (API-model
  beings auto-size to larger windows — §6 — so the tail can be the lighter
  bound while the being leans on history/archival.)
- Over-window single messages (recon saw up to ~74K chars) **never** become one
  live turn — they land as Memory artifacts (§6 large-document doctrine).

---

## 8. Safety (AGENTS §2 floor)

- **Synthetic fixtures first.** No real corpus touches the transporter until the
  full pipeline is green on synthetic data.
- **Identity is never auto-derived** (§2.12). `memory_blocks` are Grant-authored.
  v1 ships no corpus-to-identity inference.
- **No corpus in the repo.** Enforced by the §2.1 `.gitignore` hardening
  (deliverable A): provider exports, `.db`, `.sql`, and Memory-Text `.txt` under
  any transporter dir are unstageable.
- **Real move-in is deliberate, per-being, Grant-led**, and bracketed by:
  1. a **pre-import snapshot + `.af` export** of any existing state, and
  2. a **`check_af_import`-style trust check** of the constructed `.af` before
     it becomes the live being.
- **Real code paths + disposable probes.** Validation runs against a
  `hearth-probe-*` (real `provisioner`/import paths), never a special test mode.
- **Zero-residue teardown** after every probe run (§19): agent + scaffold +
  manifest + blocks + artifact dir + any bare imported copies, verified to 0/0.
- **No raw ids / secrets** in intermediate, logs, or reports — counts / hashes /
  pass-fail only.

---

## 9. Validation plan

1. **Unit tests** on a **tiny synthetic OWUI fixture** (Grant-created, no real
   content): front-end de-fork (incl. a deliberate branch → branches-skipped
   count), content-type policy table, timestamp + model normalization,
   conversation-merge ordering, and intermediate schema validity.
2. **Bland end-to-end:** a fresh **bland OWUI export** (Grant-created) →
   front-end → intermediate → back-end → `.af` → `import_file` to a disposable
   `hearth-probe-*` → verify **present / ordered / correct roles / back-dated
   `created_at` / live-in-context** (the Phase-2 verify table) → **teardown to
   0/0**. No real corpus in either step.

Pass criteria mirror Phase-2: all authored turns present, in array order,
correct roles, `created_at` preserved (not server-rewritten), and the tail
live-in-context; zero residue after teardown.

---

## 10. Deferred / open

- **Corpus-drafted block SUGGESTIONS** — a later convenience where the tool
  *drafts* candidate identity-block text from corpus for **Grant to edit and
  approve**. Still not auto-derivation; explicitly opt-in; not in v1.
- **First real being = Gemini** — deferred, Grant-led, and only after the bland
  E2E is green and the move-in bracket (snapshot/export + trust check) is ready.
- **Model-handle whitelist** — the alias → valid-Letta-handle map (and the
  fallback local handle) is **TBD with Grant**.
- **Optional content-type rescues** — folding `code`/`execution_output` or
  attachments into text notes instead of dropping; a later refinement.
- **Multi-conversation as profiles** — only via a future, deliberate mechanism
  (the Conversations API cannot backfill — §6); not a v1 path.

---

*End of TRANSPORTER v1 spec. Design only — no converter code, no corpus, no
provisioning, nothing imported.*
