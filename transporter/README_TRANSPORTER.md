# Transporter v1 — OWUI front-end + .af back-end (build, 2026-06-11)

Implements `TRANSPORTER_V1_SPEC.md` for the 10–50-turn warm-start path.
Stdlib-only, no server contact, no live-system writes. Three files:

> **Target model at the Threshold [2026-07-18].** The station may carry a
> *"model to live on"* choice (`target_model.json`; GET/PUT/DELETE
> `/api/transporter/stations/<being>/target-model`, curated-roster-validated).
> Two consumers, neither in these engine files: the **router's emit step**
> passes `--max-live-window-tokens` set to half the target's planned arrival
> window, for an API model and a llama.cpp model alike (not a fixed 100,000).
> A local target with no saved window, or a target whose window cannot be
> read, keeps the donor budget instead. The live tail is sized for the
> window the being will actually hold — a 20–50-turn history rides fully
> live instead of being demoted against the 32K local donor budget below
> (with one limit: a single turn longer than the per-turn cap stays present
> but not live. Since 2026-10-11 the router passes `--max-live-turn-chars`
> scaled to the budget — 55,000 characters at a 110,000 window, 100,000 at
> 200,000 — and the move-in plan says how many turns were left out; with no
> target the engine's 8,000 below stands);
> and **move-in** applies the target via the proven WBC swap+window sequence
> before the initial restore point (keep-arrival + a loud
> `model-apply-failed` verdict on failure). No target → everything below
> behaves exactly as written. The donor stays local and pure either way;
> `backend_af.py` is unchanged.
>
> **A hand-run emit cannot move in [2026-10-11].** The router's emit writes
> a report recording the history and the block drafts a warm-start was built
> from; move-in refuses a warm-start with no such record, or whose history or
> blocks changed since (`warmstart-stale`), and one whose system line does
> not name the being. The command lines under "Usage" below are for the
> bland end-to-end shape and for inspection — a real crossing is built by the
> Threshold card or its Advanced → 5 · Emit (`MOVE_IN_RUNBOOK.md` §7).

| File | Role |
|---|---|
| `transporter_common.py` | Intermediate-format contract: schema validation, window clamp [10,50], hashing. The test seam between halves. |
| `frontend_owui.py` | OWUI export → standard intermediate. De-fork via `history.currentId → parentId` walk (forward first-child fallback), v1 content policy, timestamp + model-handle normalization, chronological merge with `source_conv` markers. Includes `--selftest` (synthetic fixture with a deliberate branch). |
| `backend_af.py` | Intermediate + **donor .af** → one warm-start .af, plus an optional Memory history-package for the archival tier. Encodes the Phase-2 recipe verbatim. |

## The donor decision (the one design call worth flagging)

The spec says the back-end "emits a valid v2 .af." Rather than fabricating
the whole agent envelope, this build takes a **donor .af** — the export of a
freshly `provision_being`'d empty home — and surgically replaces exactly
three things: `agents[0].messages`, `agents[0].in_context_message_ids`, and
the four core-block values. Everything the carry matrix proved CARRY (tool
set, llm handle + context_window, embedding config, block scaffolding) comes
from the donor untouched, so the warm-start .af can never drift from what
the live provisioner actually produces. This also makes the build robust to
0.16.7 schema details we'd otherwise have to guess: authored messages mirror
the **key set of a real donor message** (falling back to the recon 18-key
template only with a loud warning).

## Usage (the bland E2E shape, spec §9 step 2)

```bash
# 0. Self-test the front-end against its synthetic fixture
python3 frontend_owui.py --selftest

# 1. Provision a fresh empty being/probe, export it → donor.af
#    (real provisioner path; the donor is what guarantees tools/config)

# 2. Front-end: bland OWUI export → intermediate
python3 frontend_owui.py bland_export.json --being probe-name \
    -o intermediate.json --window 30 --remainder present-not-in-context \
    --persona persona.txt --human human.txt   # Grant-authored, optional

# 3. Back-end: intermediate + donor → warm-start .af
python3 backend_af.py intermediate.json --donor donor.af -o warmstart.af

# 4. import_file(warmstart.af) → disposable hearth-probe-* → verify the
#    Phase-2 table (present / ordered / roles / back-dated created_at /
#    tail live-in-context) → check_af_import-style trust check →
#    teardown to 0/0.
```

For a 10–50-turn history with `present-not-in-context` remainder, every
turn lands in `messages` and the trailing N (≤ window) go live — i.e. for
≤50 turns the whole history typically rides in the .af and the archival
tier never engages.

## Encoded invariants (from the carry matrix / Phase-2 addendum)

- ids are file-local `message-<int>` (uuid suffix → HTTP 400); renumbered
  over the **final** array so the donor system head and authored history
  share one clean sequence.
- **Array position governs order**: donor system message(s) first, authored
  turns oldest → newest immediately after; `created_at` carries but never
  reorders.
- `in_context_message_ids` = donor system head + the trailing live window;
  oversize turns (default > 8000 chars, `--max-live-turn-chars`) are demoted
  to present-not-in-context, never one live turn (§7 doctrine).
- The donor system head carries the DONOR's text verbatim — this emitter swaps
  block values, never the system text — and `import_file` keeps it. Letta
  0.16.8 does not rebuild it on import, so the router's move-in recompiles the
  arrival once after the model apply (2026-09-29; HEARTH_STATE §9, §21 ·
  Blocks in view). `backend_af.py` is unchanged.
- Authored turns are `user`/`assistant` **text only**, `signature: null`,
  fresh `otid` per turn; tool/approval/system turns are never authored
  (stays off the §13 unsigned-function-call corruption path).
- `system` roles, inline `<details>…Thought…</details>` reasoning, empties,
  and abandoned branches are dropped and **counted** (telemetry only).
- Reports are counts/hashes/verdicts only; the intermediate forbids raw ids
  (uuid-shaped `source_conv` fails validation).
- `remainder: archival` writes a `history_package.md` for the Memory room
  instead of pretending passages survive .af (they don't — carry matrix §3).
  The package is post-import: Grant places it in the being's Memory room.

## Model-handle map (spec §10 — TBD with Grant)

Starter mapping in `frontend_owui.py`: bare tags → `ollama/<tag>`;
`claude_api.*` → `anthropic/*`; `google_gemini.*` → `google_ai/*`;
`openai_api.*` → `openai/*`. Unknown prefixes (e.g. custom pipes like
`gpt4o_gatekeeper_2_py`) fall back to `--fallback-handle`
(`ollama/mistral-small:24b` by default) and are reported. Pin exact ids via
`--handle-map map.json` once the whitelist is ratified.

## Verified locally vs. owed to the live runtime

**Verified here** (sample export + mock donor): self-test green; de-fork
skipped exactly the one abandoned branch in the sample; reasoning blocks
stripped; 16/16 turns normalized with correct handles; warm-start .af
structurally matches the Phase-2 recipe (id shape, ordering, in-context
linkage, block authoring, key-set mirroring); archival tier produces a
clean history package.

**Owed to the bland E2E** (correctness is earned against the live system):
1. A **real donor .af** from a fresh provision — confirm the donor's boot
   message layout matches the assumption here (system head kept; non-system
   boot turns dropped by default, `--donor-turns after` for the append
   variant). If a fresh provision's .af carries boot turns the import
   *requires*, flip the default.
2. Whether `in_context_message_ids` must include the system message id
   (this build includes it; confirm via `GET /context`).
3. The authored key set against a real donor message (the mirror makes this
   automatic, but eyeball one diff).
4. The full Phase-2 verify table on the imported probe, then teardown 0/0.

Nothing here touches real corpus, provisions anything, or imports anything —
those remain deliberate, Grant-led steps per AGENTS.md §2.
