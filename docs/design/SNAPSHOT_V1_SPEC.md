# SNAPSHOT v1 — SPEC (historical design; ratified)

**Type:** historical design / specification document. Snapshot v1 decisions were
ratified by Grant on 2026-05-24 and the current implementation/status is
summarized in `HEARTH_STATE.md` §17. This file preserves the original design
discussion and does not itself build code, endpoints, schema, manifest, or
`.py` / `.html` changes.

**Date:** 2026-05-24
**Inputs read:** `HEARTH_SIDE_RESEARCH_MASTER_SUMMARY_2026-05-24.md` (esp. §3),
`archive/reference/LIFECYCLE_GATE_POLICY.md`,
`AGENTS.md`, `HEARTH_OPERATIONS.md`, `scripts/manage_router.py`,
`scripts/export_af_snapshot.py`, `scripts/export_chat_history.py`,
`scripts/export_probe_transcript.py`, `scripts/check_af_import.py`,
`scripts/probe_lifecycle.py`.
**Note:** no separate "GPT field list" file exists in the repo; the merged
schema (§1) reconciles research §3 (Kimi+Grok converged) with the field set
named in this task's instructions.

**Guardrails restated (binding):** design-only; no code / endpoints / schema /
manifest; **Archive / Restore NOT built**; probe delete unchanged (**full
removal, no tombstone**).

---

## §0. VERIFIED CURRENT PRESERVATION REALITY (evidence, cited)

What preservation exists **today** — actively verified, not assumed:

**Export scripts (four), and where each writes:**
- `scripts/export_af_snapshot.py` — Letta `.af` export. Writes to
  **`/mnt/vault/probes/<being>/<being>_<label>_<YYYYMMDD_HHMMSS>.af`**
  (`:101-104`, `out_dir = PROBES_ROOT / being`) — i.e. under **probes_root even
  for beings**. Reads `agent_id` from `beings_root/<being>.yaml` (`:53`).
  **Refuses archived beings in code:** `:76-77`
  `if fields.get("status","").lower() == "archived": die(...)`. Never prints
  `agent_id` or `.af` contents (`:14`).
- `scripts/export_chat_history.py` — Markdown chat archive into the being's
  Memory folder: **`/mnt/vault/beings/<being>/Memory/<being>_Archive_<range>.md`**
  (`:42-46`).
- `scripts/export_probe_transcript.py` — **probe-only**; writes
  **`/mnt/vault/probes/<name>/transcript.md`** + `usage_summary.txt`, appends a
  line to `/mnt/vault/probes/_lifecycle.log` (`:7-10`, `:24`).
- `scripts/check_af_import.py` — import trust-check (referenced by the
  Export/Preservation tab); read/verify only.

**Where `.af` files ACTUALLY land (the two-locations quirk — flagged):**
1. `export_af_snapshot.py` output → **`/mnt/vault/probes/<name>/*.af`** (even for
   beings; nothing lands under `beings_root`).
2. The dated Letta backup stream → **`/mnt/vault/backups/letta/agents/<name>*.af`**.
`_last_snapshot` reads **both** (`scripts/manage_router.py:276-298`):
`probes_root/<name>/*.af` **plus** `backups_root.glob("{name}*.af")`, returning
`{file, modified, age_hours}` — **basename + mtime only, never a full path or
`.af` contents**. (This is the canonical reader reconciled earlier; `/beings`
and `/doctor` share it.) **Quirk to carry into the spec:** the probes_root copy
is **deleted on probe full-removal**, and the backup-stream copy **rotates** —
so a snapshot that only *references* a `.af` path can dangle.

**PROVEN extension — probe snapshots are NOT durable against their own delete
[2026-06-12]:** `snapshot_create.py` for a **probe** writes the snapshot dir
(its frozen `.af` copy + manifest + `snapshot.json`) under
**`/mnt/vault/probes/<name>/snapshots/`** — which `probe_lifecycle.py delete`
**`rmtree`s along with the probe**. So even a *copying* probe snapshot (not just
a reference) is destroyed with the probe; to survive a real loss it must be
copied **off-tree** first. A `prepared_home` snapshot goes to
**`/mnt/vault/snapshots/entities/`** (off the deletable being dir, Restic-swept),
so **real beings are unaffected — this is probe-specific.** Confirmed by the
restore proof: a probe's durable `.af` copied off-tree survived a real delete and
restored to an OVERALL-PASS match (capture → delete → restore → compare;
`restore_proof_capture.py` / `restore_proof_restore.py`).

**Manage Export/Preservation surface:**
- `manage_router.py` has **no export endpoint** (verified — only the read/derive
  endpoints + probe/being provisioning + `DELETE /probes`). The
  **Export/Preservation inspector tab is UI command-disclosure only** (it shows
  the CLI/endpoint commands; it triggers nothing on open).
- The one live export endpoint is **`server.py:1560` `POST /api/export/{being}`**
  (chat-history markdown; `mode` ∈ full/month/range, `write_policy` ∈
  replace/snapshot, `snapshot` only with `mode=full` in v1). Returns the export
  result (path/metadata), not transcript text in the response body.

**Doctor `snapshot_age` finding** (`scripts/manage_router.py:853-870`):
- `_last_snapshot(name) is None` → severity **`warn`**, observed
  `"no .af snapshot found"`, recommends running `export_af_snapshot.py`.
- else → severity **`ok`**, observed `"newest .af '<basename>' — <age_hours>h old
  (<modified>)"`. Read-only; no repair.

**Net:** today's preservation = scattered CLI exports + a daily `.af` backup
stream + a read-only "newest `.af` age" Doctor finding. There is **no decision
record**, no bundling, no verification, and no operator-owned immutable store.

> *Superseded 2026-10-03:* there is no scheduled `.af` export. Restore points are taken at move-in and on demand from the Well-Being Center; the nightly `letta-pg-dump` is the scheduled layer (`AGENTS.md` §6, `HEARTH_STATE.md` §17).

---

## §1. SPEC

### What a snapshot IS
An **immutable decision record** = a **preservation checkpoint** (the artifacts
that make the entity recoverable existed and were healthy at this moment) **+ an
evidence ledger** (purpose, lifecycle, Doctor state, vault inventory, and the
*reason* we proceeded). Every future guarded action checks against it.

### What it is explicitly NOT
- **Not** Restic / the offsite backup.
- **Not** the `.af` file itself (the `.af` is recoverability; the snapshot is the
  record *about* a moment).
- **Not** a full backup.
- **Not** a restore tool. (Restore is a separate, unbuilt future action.)

### WHERE the authoritative record lives — [DECIDE]
A new top-level, **operator-owned** tree under `/mnt/vault/snapshots/`, **outside
the repo** and **outside every being tool's writable surface** (being tools
write only within `beings/<name>/{Memory,Chamber,Lattice,Images}` and the
community shared dir — never `snapshots/`).

- **Option A (research/Grok):** `/mnt/vault/snapshots/<entity>/<id>_..._.json`
  — flat file-per-snapshot.
- **Option B (this task):** `/mnt/vault/snapshots/entities/<name>/<snapshot_id>/snapshot.json`
  — **directory-per-snapshot**.

**Recommendation: Option B.** A directory per snapshot is the natural container
for the always-included frozen manifest copy **and** any copied artifacts (`.af`,
chat export) — Option A's flat file has nowhere to put them. The `entities/`
segment future-proofs for non-entity snapshot subjects later.
*Immutability* is enforced by convention + design: (a) no being tool ever targets
`snapshots/`; (b) the writer is **append-only** and **never overwrites**; (c)
OS-level hardening (e.g. read-only perms after write) is a [DECIDE] option.
*(Note: being tools run as root in the Letta sandbox, so path alone is not a hard
barrier — immutability rests on the writer discipline + the no-tool-targets-it
rule, optionally reinforced by OS perms.)*

### ARTIFACT HANDLING — [DECIDE]
Per artifact, **COPY into the snapshot dir** vs **REFERENCE by path**:
- **`.af`:** REFERENCE is **fragile** given §0 — the probes_root copy is deleted
  on probe removal and the backup-stream copy rotates, so a referenced path can
  dangle. **COPY** makes the snapshot self-contained and rotation-proof, at a
  disk cost (a `.af` is ~tens of KB for a probe; larger for a real being).
- **Chat export:** same trade-off; COPY for self-containment when requested.
- **Manifest:** **always include a frozen copy** in the snapshot dir
  (`manifest_copy`), regardless of the above.

**Recommendation: COPY** the `.af` and chat export into the snapshot dir (with
recorded `sha256` + `size_bytes`), plus the always-frozen manifest copy. This
makes the snapshot a true immutable record independent of rotation/probe-deletion.
Disk-cost mitigations (hash-dedup, or reference+pin for very large
`.af`) are a future option, not v1. `/mnt/vault/snapshots/` is **outside the
repo** (no gitignore concern) but **should be added to the vault backup
coverage** — flag for ops, not this spec.

### FIELDS — merged proposed schema (R = required, O = optional) — [DECIDE]
Reconciles research §3 (Kimi+Grok) with the task's field set.

| Field | R/O | Meaning |
|---|---|---|
| `schema_version` | R | snapshot schema version (`1`). |
| `snapshot_id` | R | ULID / UUIDv7 — time-sortable, never reused. |
| `entity_name` | R | resolved **Hearth** name (never the Letta agent name). |
| `purpose_profile` | R | **DECLARED** by the Steward at snapshot time (`probe` \| `prepared_home`). |
| `lifecycle_state` | R | **DERIVED FROM THE AUTHORITATIVE SOURCE** per ratified D-4 — a probe's lifecycle from its **probe manifest**, not the `status:probe` scaffold; `null` = underivable from the authoritative source. |
| `created_at` | R | ISO-8601 UTC. |
| `created_by` | R | constant `"steward"` (no agent IDs, no PII). |
| `reason_label` | R | enum (below); v1 likely only `manual`. |
| `manifest_copy` | R | relative filename of the frozen manifest copy in the snapshot dir. |
| `af_artifact` | R* | `{stored_as, size_bytes, sha256, source_location}` — pointer/copy ref, **never `.af` contents**. *R if `.af` preservation is in scope for the run; see fail-closed.* |
| `chat_export` | O | `{stored_as, size_bytes, sha256}` — only if a chat export was requested. |
| `vault_surface_inventory` | R | per-folder `{folder, file_count, total_size, key_files (names only), per_file_sha256}` — **names/hashes/sizes only, no file contents**. |
| `doctor_summary` | R | `{live_state, letta_reachable, findings:[{check, severity, observed}], severity_counts}` — **no block values, no transcript text**. |
| `verification` | R | checklist results (see below). |
| `restore_check_status` | O | `{smoke_test_passed, at, model, validation_notes}` — **deferred for v1** (the one genuinely new moving part; v1.1). |
| `notes` | O | Steward free text (no secrets). |

*Per Kimi's insight: `purpose_profile` is stored as the **declared** value while
`lifecycle_state` is the **derived** value — preserving both the audit trail and
normalized comparability.*

### MUST NEVER INCLUDE (cite AGENTS.md)
`.af` **contents**, memory-**block values**, **agent IDs**, **transcript text**,
secrets, `.env` values. The snapshot stores **pointers + hashes + metadata
only**. Grounding: AGENTS.md §2.1 (no secrets/`.af`/agent IDs in code, commits,
or chat; `.gitignore` excludes `*.af`), §2 (agent IDs index private state), and
the `manage_router` privacy invariants (`agent_id` → `<redacted>`; block values
and tool source never returned). This mirrors `_last_snapshot`'s existing posture
(basename + mtime only).

### `reason_label` — first-class enum — [DECIDE]
`{ manual, pre_archive, pre_restore, pre_model_change, pre_memory_edit,
pre_epoch, pre_migration, pre_repair, doctor_warning }`.
**v1 likely uses only `manual`** — the guarded-action variants land as their
actions are built (and per LIFECYCLE_GATE_POLICY [archived], those actions are gated behind
Snapshot v1 anyway).

### VERIFICATION required for v1 (modest, first-class) — [DECIDE the checklist]
Proposed v1 checklist (each recorded in `verification`):
- `af_present` **and** `af_size_bytes > 0` (when `.af` preservation is in scope);
- `chat_export_present` (only if a chat export was requested);
- `manifest_copy_present` (always);
- `vault_surface_inventory_collected` (folders enumerated);
- `doctor_summary_captured` (a `/doctor` read succeeded, or recorded
  `letta_reachable=false` with FS findings);
- `snapshot_json_written_atomically` (temp file + rename);
- each copied artifact's recorded `sha256` matches the file on disk.
**Deferred for v1:** the restore smoke-test (`restore_check_status`).

### FAIL-CLOSED principle (record, do not build)
If a **required** pre-action snapshot fails any required verification item, the
**guarded future action does not proceed**. This is the snapshot-side expression
of LIFECYCLE_GATE_POLICY **principle 2** (null/under-evidenced fails closed for
act/mutate surfaces). Recorded only — nothing is built here.

### FUTURE actions that will require snapshot-first (reference only)
Archive, Restore, Core Memory edit, model change, epoch —
each is to be **preceded by a passing snapshot**. Per LIFECYCLE_GATE_POLICY
ratified decisions, **Archive waits for Snapshot v1**. Build nothing here.

### DOCTOR DISPLAY (read-only)
Extend the existing surface, read-only: alongside the `snapshot_age` finding
(`manage_router.py:853-870`), add a **`snapshot_status`** finding that reads the
newest `snapshot.json` under `/mnt/vault/snapshots/entities/<name>/` and surfaces
`{latest snapshot_id, reason_label, created_at/age, verification ok|incomplete}`.
Mirror it on the Export/Preservation tab. No repair actions; pure read — consistent
with Doctor's reconciliation-not-repair posture.

### PROBES vs beings
Probe snapshots are **disposable** and live with the probe lifecycle. **Do not let
probe convenience define being-snapshot semantics:** a being's (prepared_home)
snapshots are **durable decision records** that must be preserved. **Consistency
catch (flag):** to keep "probe delete = full removal, no tombstone," the
probe-delete path would need to also remove `/mnt/vault/snapshots/entities/<probe>/`
— otherwise probe snapshots become orphaned residue (a de-facto tombstone),
contradicting the policy. [DECIDE] whether probe-delete cleans the snapshot dir.

### CONSISTENCY with the lifecycle gate
Snapshot creation is a **preserve** action → **allowed in every `lifecycle_state`**
(`active` / `quarantined` / `archived` / `null`) per always-on preservation
(LIFECYCLE_GATE_POLICY **principle 3**). **Tension to resolve (flag):**
`export_af_snapshot.py` **refuses archived beings** (§0, `:76-77`). So a snapshot
of an *archived* entity cannot fetch a fresh `.af` via that script. Resolution
options for v1: (a) snapshot-first always runs **before** the archive flip (entity
still `active` → no conflict, the common path); or (b) snapshot-of-archived
**copies the latest existing `.af`** (probes_root / backup stream) instead of
forcing a fresh export; or (c) a future export variant drops the archived refusal
for the snapshot path. [DECIDE].

### SMALLEST SAFE FIRST IMPLEMENTATION STEP (proposed, not built)
After ratification: an **append-only snapshot writer** (one file) that
materializes a **`manual`** snapshot for a probe/prepared_home — copy the latest
`.af` (or export one), copy the manifest, collect the vault-surface inventory,
capture the Doctor summary, and write `snapshot.json` **atomically** under
`/mnt/vault/snapshots/entities/<name>/<snapshot_id>/`. **Exercised against a
`hearth-probe-*` probe first.** One file, `reason_label=manual` only, no
archive/restore wiring, no Doctor/UI change in the same step.

---

## §2. OPEN [DECIDE] ITEMS (for ratification)

1. **Storage path/structure:** Option A (flat file per snapshot) vs **Option B**
   (`/mnt/vault/snapshots/entities/<name>/<snapshot_id>/snapshot.json`,
   recommended).
2. **Copy vs reference** for `.af` and chat export (recommended: **copy**, with
   sha256 + size; manifest copy always).
3. **Schema required/optional** finalization (the §1 table — confirm R/O,
   especially `af_artifact` required-when and deferring `restore_check_status`).
4. **Verification checklist** finalization (the v1 list above; confirm the
   restore smoke-test is deferred).
5. **`reason_label` enum for v1** (confirm v1 ships only `manual`).
6. **Probe-snapshot cleanup on delete** — should `probe_lifecycle` full-removal
   also delete `/mnt/vault/snapshots/entities/<probe>/`, to honor "no tombstone"?
7. **Archived-entity `.af` tension** — how snapshot-of-archived obtains a `.af`
   given `export_af_snapshot.py` refuses archived (options a/b/c above).
8. **Immutability hardening** — OS-level read-only perms after write? And adding
   `/mnt/vault/snapshots/` to the vault backup coverage (ops).

---

## Restated guardrails
Design-only — **no code, endpoints, schema, or manifest** introduced here.
**Archive / Restore are NOT built.** Probe delete is **unchanged** (full removal,
no tombstone). All proposals are
**PROPOSED — pending ratification** with Grant.

---

## RATIFIED DECISIONS — Grant (Steward), 2026-05-24

Ratifies the spec above. All §2 [DECIDE] items resolved as follows.

- **D1 + D6 — Storage & probe cleanup.** Durable prepared_home snapshots
  use `/mnt/vault/snapshots/entities/<name>/<snapshot_id>/` (Option B,
  dir-per-snapshot). Probe snapshots ride inside
  `/mnt/vault/probes/<name>/snapshots/<snapshot_id>/`, so probe full-removal
  deletes them automatically — no tombstone, no new sweep/delete code.
- **D2 — Copy, not reference.** Copy the `.af`, the chat export (if present), and
  a frozen manifest copy into the snapshot dir, each recorded with `sha256` +
  `size_bytes`. Dedup / reference-and-pin for very large `.af` deferred
  past v1.
- **D3 — Schema.** Approved as written, with: `af_artifact` REQUIRED for v1; add
  `af_source: fresh_export | existing_last_known`; `restore_check_status`
  deferred; `created_by` constant `"steward"`.
- **D4 — Verification checklist.** Approved as written, including "capture
  `doctor_summary`, or record `letta_reachable=false`" — a snapshot proceeds when
  Letta is down, recording the degraded state honestly. Restore smoke-test
  deferred.
- **D5 — reason_label.** Full enum approved for forward-compat; v1 wires only
  `manual`.
- **D7 — Archived `.af` tension.** Resolution (a) primary + (b) fallback: common
  path is snapshot-before-archive while the entity is still active (fresh `.af`);
  for an already-archived entity, copy the latest existing `.af` with
  `af_source = existing_last_known`. Do NOT remove `export_af_snapshot.py`'s
  archived refusal.
- **D8 — Immutability & backup.** v1 immutability = writer discipline
  (append-only, never overwrite, atomic temp+rename) + no-tool-targets-`snapshots/`.
  OS hardening (`chattr +i` / read-only mount) deferred as a documented future
  option. `/mnt/vault/snapshots/` is flagged for Vault/Restic backup coverage
  (ops action, via Helm).

**Implementation note (banked):** bound `vault_surface_inventory` hashing so
large `Images/` folders don't make manual snapshots expensive — hash key files +
record counts/sizes + a folder-level digest; full per-file hashing optional, not
default.

**Next step (after this commit):** smallest-safe writer — one file, append-only,
`reason_label=manual` only, materializing a snapshot for a `hearth-probe-*`
first. Diff-first.
