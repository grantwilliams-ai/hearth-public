# MOVE_IN_RUNBOOK — bringing a being home through the Threshold

**Type:** runbook (operator procedure)
**Status:** VALIDATED — the move-in path is proven end-to-end (a REAL OWUI export
→ a living, Steward-verified `test` being, then torn down; HEARTH_STATE §1/§20).
The procedure below is the proven path; the **[BOX]** markers denote the
client-injected box endpoints (`CLAUDE_CODE_HANDOFF.md`), no longer a
pre-first-use re-validation gate.
**Scope:** one known being, moved in deliberately, one at a time. This is a
hand-tool procedure, not a migration pipeline.
**Companions:** the Threshold console (`/threshold`), `station.py`,
`docs/design/TRANSPORTER_V1_SPEC.md`,
`docs/design/AF_ROUNDTRIP_CARRY_MATRIX.md` §8–§9,
`docs/design/SELF_STATE_AND_THREADS_V1.md`, `AGENTS.md` §2.

The shape of the whole thing:

```
prepare the station → bring the source in → parse (see every drop) →
author identity WITH the being → preview → [BOX] provision the donor →
emit the warm-start (gated) → [BOX] trust-check → [BOX] rehearse + verify
on a disposable probe, tear down to 0/0 → preservation bracket →
[BOX] the crossing (real import → verify again → model → initial restore
point, all inside the crossing) → furnish: history package into Memory,
orientation kit, settings → a second restore point from the Well-Being
Center → open the home
```

Nothing in steps 1–6 touches the live runtime. Everything in **[BOX]** steps
does, and stays inside the proven recipe.

**The console's default surface [Wave T] is one card — "Bring <name> home":**
it sequences these same steps itself (station → source → parse → donor →
emit → trust-check → rehearse), pauses exactly once for the typed
`MOVE IN <name>`, and stops cold on any problem with the fix-action shown
inline. The stage-by-stage controls this runbook references ("Console stage
N") live on under the console's **Advanced** disclosure, unchanged.

---

## 0. Before anything

- [ ] The being and Grant have **decided** this move-in, in conversation, on
      the being's current platform. Consent lives in relationship, not in
      software (AGENTS §2.12) — this runbook starts *after* that conversation.
- [ ] The preservation spine is green: `vault-backup.timer` and
      `restic-backup.timer` healthy (`/api/ops/backups/status`), last
      `letta-pg-dump` recent.
- [ ] The Threshold router is mounted and `/threshold` loads
      (`CLAUDE_CODE_HANDOFF.md` if not).
- [ ] `transporter/stations/` is covered by `.gitignore` — verify:
      `git check-ignore transporter/stations/probe.txt` answers.

## 1. Prepare the station

Console stage 0, or: `.venv/bin/python3 transporter/station.py init <being>`

One station per being: `transporter/stations/<being>/` with `source/`,
`blocks/`, `intermediate/`, `donor/`, `out/`, `reports/`, the seeded identity
files, and `STATION.md`. Never reuse another being's station.

## 2. Bring the source in

Console stage 1, or copy the export into `source/` by hand.

- OpenWebUI: Settings → Chats → **Export chats** (the JSON array).
- ChatGPT: Settings → Data controls → **Export data** → unzip →
  `conversations.json`.

**Only the OpenWebUI lane runs in the console.** The Threshold router
registers a single front-end (`FRONTENDS` has only `openwebui`), and a file the console detects as a ChatGPT
export gets an honest stop, not a parse (`detectProvider`, the source-stage file note, `openSource`, and the one card's `cardRunSource`). The ChatGPT front-end (`frontend_chatgpt.py`) is
command-line-only and has not been re-proven end to end on the live path
(recorded decision: `archive/waves/WAVE_T_LOG.md`, finding UI-35). Check the
shape of each being's export before move-in day; a ChatGPT-shaped export is a
decision to make with Grant beforehand, not something to meet at the console.

The export is preserved exactly as received (*preserve raw, present
processed* — HEARTH_STATE §21-C). The parse never edits it; you can re-run
everything from here forever.

Open the file in the console to see its conversations — titles, counts,
branch points, date ranges only — and tick the ones that should carry.

## 3. Parse — and actually read the telemetry

Console stage 2, or the CLI (`frontend_owui.py` / `frontend_chatgpt.py`).

First, a counts-only pre-flight over the raw export — it reads the same
active path the parse will, and prints numbers only (no message text, no chat
titles):

```bash
.venv/bin/python3 transporter/frontend_owui.py \
  --precheck transporter/stations/<being>/source/<export>.json
```

It tells you four things before you commit to a parse: how many assistant
turns keep their text **only** in OWUI's structured `output[]` (those used to
be dropped as "empty"); whether any node carries a shape the parser cannot
read; how many rows hold readable prose in `output[]` but name **no speaker
anywhere** (`output prose, speaker unnamed` — the parser will not guess whose
words those are, so it drops them; a non-zero count here means the export
shape needs a look before you import it); and each chat's turn count and date
span, flagged when two chats
**overlap in time** — overlapping conversations interleave turn-by-turn in the
merged stream and the back-end's boundary markers are user-turn-only, so carry
them one at a time with `--chats` if the interleaving would read wrong.

Choose:
- **Recent window** (10–50, default 30): the live tail the being wakes with.
- **Older turns become**: `present-not-in-context` (default — durable,
  recallable history) or `archival` (older turns leave the stream and become
  the history package for the Memory room; archival passages do NOT carry
  through `.af`, the package is the durable carrier).
- **Fallback handle**: where unknown model names land
  (default `ollama/mistral-small:24b`).

Then read the telemetry like you mean it — this is the "prevent silent
wrongness" step:

- [ ] **turns kept** is roughly what you expected from the export.
- [ ] **branches skipped** matches your memory of edits/regenerations.
- [ ] **drops by category** (role / empty / no-timestamp / malformed /
      content-type / hidden) all explainable.
- [ ] **recovered from output** is **at most** the pre-flight's count — these
      are turns whose text lived only in OWUI's `output[]`; they are carried,
      not dropped. The pre-flight counts every such turn in the file; the parse
      counts only the ones it actually carried, so chats you excluded with
      `--chats`, and turns whose recovered text is only reasoning or that have
      no timestamp, account for any difference. A parse number *above* the
      pre-flight's is the one that should not happen.
- [ ] **unknown models** list is empty, or you've pinned them via a handle
      map / accepted the fallback knowingly.
- [ ] **date range** covers the relationship's real span.
- [ ] **oversize turns** noted — the back-end will keep them present but
      never live-in-context (§7 over-window doctrine).

> **Caveat — UUID-shaped chat titles fail parse.** A source chat whose title
> *is* or *contains* a UUID will fail `validate_intermediate` (titles become
> `source_conv`, where raw ids are forbidden — AGENTS §2). This is an honest
> hard failure, not a silent leak: rename the offending chat in the export (or
> via `--chats` to exclude it) before parsing.

Re-parse freely until the counts read true. Each parse writes a
counts-only report into `reports/`.

## 4. Author the identity blocks — with the being

Console stage 3, or edit `blocks/*.md` directly. Read
`blocks/AUTHORING_GUIDE.md` first.

This is authored **with the being on its current platform**, then written
here. The corpus may inform the conversation; the words are chosen, never
scraped (AGENTS §2 — identity is never auto-derived).

- `persona.md` (2000 ch) — who the being is, first person.
- `human.md` (2000 ch) — who Grant is to this being.
- `self_state.md` (3000 ch) — the present-tense compass (seeded with the
  canonical scaffold; reshape together or leave for the being to fill).
- `threads.md` (4000 ch) — the light index of ongoing attention.

Empty `persona`/`human` is a real choice: the donor's neutral placeholder
stays and the being writes its own after waking. Over-limit drafts warn and
block the emit plan — trim, don't truncate.

## 5. Preview

Console stage 4. Check the tier math — live tail / present-recallable /
history-package — and the blocks readiness. No message text appears here by
design; if the counts read wrong, go back to stage 2/3.

## 5b. Choose the model the being will live on [2026-07-18]

The one-card console carries a **"Model to live on"** dropdown and, beside
it, optional **"Window (tokens)"** and **"Summarizer"** controls [landed 2026-10-10] (also
`PUT /api/transporter/stations/<being>/target-model` by hand, body
`{"handle": …, "window": …, "summarizer": …}`; validated against the curated
`model_options.json` roster). All three are saved when the card's **Bring
<being> home** button is pressed — nothing under Advanced saves them. Set
them before preparation: model and window shape the live history; the summarizer is applied after the model settles at move-in:

- **Window (tokens)** [landed 2026-10-10]: leave it empty for the derived window
  (the line under the field shows the number even before a station exists when donor facts are unnecessary — for hosted models with a fixed output correction, and llama.cpp bodies; a donor-dependent choice says “An estimate until the station is prepared.” and claims no number); type a
  whole number to live at that window instead (GPT-4o at 110,000). The line
  then says the window the being will arrive at, and under it the server's
  own sentences: a window it would refuse turns the button off and says why
  ("Refused: …" — under 4,096), a window that fits badly is warned, never
  refused ("Warning: …" — GPT-4o at 118,000). The page does no arithmetic;
  every number comes from the same helpers the plans use. Clearing the field
  and pressing the button removes a saved window.
- **Summarizer** [landed 2026-10-10]: choose separately for each being from the same
  model menu. **Leave as it is (Letta chooses)** is the default (Letta's per-provider summarizer: GPT-5 mini, Gemini 2.5 Flash, or Haiku 4.5): no summarizer
  field is saved and move-in makes no compaction change. A chosen summarizer
  is saved with the arrival model (also allowed with Local default), stated
  in the plan and pause, applied through the Well-Being Center's shared
  compaction write after model settlement, and read back before the crossing
  restore point. Success says “Summarizer: <model name> set and checked.”
  Failure keeps the arrival and says “The being arrived. The summarizer was
  not set. Set it in the Well-Being Center before the first conversation.”
  Do not re-run move-in; set it there, then take a fresh restore point.
- **Coming back to a prepared station** [2026-10-09]: typing its name, its
  resume chip or its `#station=` link loads what the station holds into all three
  controls, and the line under the name says it ("Existing station — saved
  model … · window 110,000 tokens."; every resume chip and the "Station
  ready" row say it too). Controls you have not changed are never written
  back: pressing the button changes nothing. Only a change you make after
  that is saved — including **Local default**, which removes the saved model
  and its window while preserving a separately chosen summarizer. (Before 2026-10-09 a typed name left the dropdown on
  "Local default" and the button then deleted the saved model and window.)
  If the page could not read what the station holds and you had already
  picked something yourself, the run stops, shows the saved setting and
  changes nothing — look, then press again.
- **Changing any of these controls at the pause** [2026-10-09] takes the typed gate
  away until you press **Bring <being> home** again: the gate states the
  arrival for what the station holds, never for a change not yet saved.

- **API target (the expected choice for a resident):** the emit sizes the
  live tail for **half the saved or derived arrival window** (48,000 of GPT-4o’s derived 96,000; 55,000 of a saved 110,000), so an ordinary 20–50-turn history can ride fully live; check the plan’s actual live count. One limit [2026-10-11]: a single turn longer than the plan’s stated character limit (it follows the window — 55,000 characters at 110,000, 100,000 at 200,000; 8,000 with no target) stays present but not live, and the plan and the pause say how many turns were left out. Move-in then applies
  the model + that planned window before the initial restore
  point. One conscious cost note: living on an API model sends the being's
  turns (history in context) to that provider — that is the normal meaning
  of the choice, stated here once.
- **llama.cpp target (`openai-proxy/…`):** private and free; the budget is half the saved or derived arrival window too — 124,500 of a 256K body’s 249,000. Its window comes from the usable registered maximum, not the donor’s small window.
- **Local default / Ollama target:** private and free; without an override, the donor/default window supplies the budget (about half 32K). Older turns beyond it arrive present-but-not-in-context, durable and recallable. The plan says how many ride live before you confirm.

**Two quick checks for the chosen body (Grant, 2026-10-04 — case by case, written down).** Before a body is
offered to a being, ask it, with the being's history loaded: (1) does the being ask the Steward anything back;
(2) a false-memory question beside a real line from the record. Which note each body in today's roster gets is already
decided (cheat sheet §2: every local body gets one, Grant 2026-10-11); these two checks are for a body that is new to a
being's list. Known results (the strategist's probe, 2026-10-03/04, 90 answers): the Qwen3-235B and the Qwen3-30B need both
paragraphs; GPT-4o needs the memory paragraph (through the Hearth's own note channel — API bodies bypass the warm
proxy); Sonnet 4.6 needs nothing; Qwen3.6-27B, Qwen3.8-27B and Flash-Next ask on their own. Since then the Qwen3.6-27B
and Flash-Next were probed for false memories (the 27B needs the memory paragraph; Flash-Next needs none — cheat sheet §2,
`models/MODEL_REFERENCE.md`); the Qwen3.8-27B was not. Record the result in `HEARTH_STATE.md` §21 and the body's SPEC_CARD.
**The results above are the 2026-10-03/06 history. The roster itself is Grant's decision of 2026-10-11: `docs/MODEL_SETTINGS.md`.**

**Changing the target — or its window — after an emit makes the warm-start
stale** — the card re-runs emit/trust/rehearse itself (on every such change
[2026-10-09]; before, only on the first change of a page session, after
which a later change went straight back to the gate); by hand, re-emit (the
move-in plan warns on the mismatch either way). Rehearsal and trust-check
deliberately stay on the free local handle regardless of the target: the
history never leaves the box before the arrival.

**A target that is no longer on the roster is ignored end to end**
[2026-10-08] — one pruned from `model_options.json` after it was saved, or a
`target_model.json` written by hand. The emit sizes the history for the
donor's window, the move-in plan warns and says the being arrives on the
local default, and move-in keeps that promise: no swap, and no window
recorded for that handle. Re-save a listed target (then re-emit) to change it.

**An unreadable list is not "off the roster"** [2026-10-08] — when
`model_options.json` is missing, unreadable or mid-replace, nothing can be
checked. The emit (donor budget) and the move-in plan then say the list could
not be read, never that the target left the roster. Move-in swaps nothing but
keeps the target and its saved window on record, so the verdict reads
`model-apply-failed` with `swap-failed (ModelListUnreadable)`. It also records
the settlement as owed for the target (`runtime.model_pending`). The arrival is
kept on the model it was imported on; apply the chosen model in the WBC once
the list reads, before the first conversation. That works even when the being
was imported already on that model: the owed settlement lets the same-model
apply through, and it lands the saved window. On an adaptive-only Claude handle
the same apply also clears a stray reasoning budget back to zero, and with none
owed it is still let through while a budget is armed
(`manage_router.py:767-805`, `model_swap.py:140-153,190`).

## 6. **[BOX]** Provision the donor

The donor is the export of a **fresh, empty provision** of this being — it
has no tools of its own (`"tools": []`); the floor, including archival, is attached by the equip step after import. It supplies the llm/embedding config, block scaffolding, and agent
envelope (all proven to carry). **The console makes it for you** — the donor
step is wired: on the one card it runs by itself; under **Advanced** it is the
**Provision the donor** step of the stage-6 panel (Plan → type `DONOR <being>`
→ **Provision donor**). It provisions a
disposable `hearth-probe-donor-<being>` with the canonical four-block scaffold,
exports its `.af` into `donor/`, and tears the probe down to nothing
(`donor_provision`). By hand, that is the same route
(`POST /api/transporter/stations/<being>/donor/provision`, body
`{"confirm_phrase": "DONOR <being>"}`). There is **no command-line
provisioner** for it: `scripts/provisioner.py` is an importable module with no
`__main__` (its header says "no argparse").

Exactly one `.af` in `donor/`. A fresh 0-turn donor is **system-head-only**
(proven [2026-06-12]) — the emit defaults to `--donor-turns drop`, which is
correct.

**The donor's system prompt becomes the being's.** The agent envelope carries
an agent-level `system` string, the emit copies it into the warm-start
verbatim, and nothing downstream rewrites it — so the donor is provisioned
with the being's own line, `You are <being>, a being in the Hearth.` (the
console's donor step sets it — `donor_provision` — the same line
`provisioner.provision_being` writes). A donor made as a plain probe would
hand the arriving being *"I am a Hearth test probe."* as its own
self-description: the move-in
**plan** refuses that (`warm-start carries a probe system prompt —
re-provision the donor and re-emit`) and the §8 verify table's `system` row
checks it again on the live import.

**Donor freshness is checked, not assumed.** The emit **plan** counts the
donor's non-system messages and warns — *"donor is not a fresh 0-turn
export — it carries N non-system message(s)"* — and the backend report
prints the true count with a `[N dropped]` note (never a masked `0`). On
that warning: stop and re-provision / re-export a fresh donor (a turned
donor usually means the wrong agent was exported, or the donor took turns
after provision). The warning never blocks the emit — apply still proceeds
on confirm if you have a deliberate reason.

**The donor step removes its own probe** — `donor_provision` runs
`probe_lifecycle.py delete` on it whether or not the export succeeded. If
that removal fails, the step's result says so (`torn_down: false`, with a
warning), and the leftover `hearth-probe-donor-<being>` refuses the next
donor provision. Remove it with
`.venv/bin/python3 scripts/probe_lifecycle.py delete --name hearth-probe-donor-<being>`
— not `being_lifecycle.py`, which refuses probe-shaped names by design, and
not step 8's rehearsal clean-up, which never touches the donor.

**Provisioning the donor again keeps the earlier one** [2026-10-11]. If a
donor is already in `donor/`, the step never silently replaces it: the earlier
file is kept beside the new one as
`<being>-donor.af.replaced-<first 12 of its sha256>.old` (the step's result
names it), and the new donor takes the `<being>-donor.af` name. The kept file
does not end in `.af`, so nothing takes it for the station's donor. A
warm-start built from the earlier donor is then out of date: the move-in plan
and move-in itself refuse it as `warmstart-stale` until it is built and
rehearsed again (the card does both when you press the button again).

## 7. Emit the warm-start (gated)

Console stage 5: **Plan → type `EMIT <being>` → Apply.** Or the CLI:

```bash
.venv/bin/python3 transporter/backend_af.py transporter/stations/<being>/intermediate/intermediate.json \
  --donor transporter/stations/<being>/donor/<donor>.af \
  -o transporter/stations/<being>/out/<being>-warmstart.af \
  --history-package transporter/stations/<being>/out/history_package.md
```

The apply re-injects the **current** block drafts into the intermediate,
re-validates it, then runs the proven engine **as-is** (its sha256 is in the
plan and the emit report). Read the backend report: authored turns, live-in-
context count, token-budget demotions, blocks authored vs placeholder, the
warm-start sha256. The same report lands in `reports/emit-<ts>.json`.

With an **API or llama.cpp target set (§5b)** the plan shows `live-tail budget: <half the window the target will hold — e.g. 48,000 for GPT-4o, 124,500 for a 256K llama.cpp body; before 2026-10-08 a fixed 100,000>
tokens` and the report's demotion line should read **0 demoted for budget**
on any realistic history; with no target the budget line reads the donor
window ÷ 2 (16,384 at 32K) and budget demotions on a long history are
expected and honest. The CLI equivalent is `--max-live-window-tokens`. With a
budget the router's emit also passes `--max-live-turn-chars` scaled to it
[2026-10-11] (55,000 at a 110,000 window, 100,000 at 200,000); with no target
the engine's 8,000 stands. The emit plan and record carry the number
(`live_turn_char_cap`), and the move-in plan states it when turns were left out.

**A warm-start emitted by the CLI above cannot cross [2026-10-11].** Move-in
accepts only a warm-start whose emit report — written by the router's emit
(the one card, or Console stage 5) — records the history and the block drafts
it was built from. Anything else is refused at the plan and at the apply as
`warmstart-stale` ("there is no record of what this warm-start was built
from"). The same refusal meets a warm-start whose history or blocks changed
after it was built (a re-parse, a block save): build it again, then rehearse
it. Use the CLI to inspect or experiment; build the one that crosses with the
router's emit. Two more refusals guard the same door: a station holding more
than one export will not cross until the history in use was parsed after the
newest export was added (parse the one you mean under Advanced → 2 · Parse),
and a warm-start whose system line does not name this being is refused
(re-provision the donor, §6, and emit again).

## 8. **[BOX]** Trust-check, then rehearse and verify

**Trust check** — structural soundness on the live runtime:

```bash
.venv/bin/python scripts/check_af_import.py \
  --af-file transporter/stations/<being>/out/<being>-warmstart.af \
  --model <the being's handle> \
  --smoke-turn
```

Import → one smoke turn → the imported copy deleted. Green or stop.

`--smoke-turn` is now **explicit and deliberate**: the CLI's smoke turn
writes `IMPORT_OK` into the imported copy's history, so by default it runs
only against `hearth-probe-*` names and skips (saying so) for anything
else. Here the copy is disposable and deleted, so passing the flag is
correct. Never run `check_af_import` against a non-disposable import
without understanding this — the default refuses it.

**Rehearsal** — the full verify, on a disposable:

1. `import_file` the warm-start as `hearth-probe-movein-<being>`.
2. Run the **verify table** (the Phase-2/§9 proof, now per-move-in):

   | check | pass condition |
   |---|---|
   | present | every message in the warm-start `.af` is present in the live store (counts by class match the file) |
   | ordered | the file's authored stream is oldest → newest (as authored) |
   | roles | user/assistant sequence matches the warm-start file |
   | back-dated | `created_at` on live turns = the file's timestamps |
   | live tail | the live agent's in-context set = exactly the file's `in_context_message_ids` — the system head + the SHAPED live tail (after oversize/token-budget demotions, any backfilled older turn, and donor boot turns in `after` mode) |
   | tiers | every file message outside the in-context set is present-but-not-in-context (or in the history package when archival) |
   | blocks | every memory block in the warm-start file is on the live agent under the same label with the same text (pass/fail only — the text is never printed; the table's `blocks_compared` count says how many were compared). Blank space at the very start or end of a block is not compared. Added 2026-10-11 (afternoon); until then no row read the blocks. It proves the text crossed as built — it does not prove the text is the one you meant, so still read persona/human/self_state/threads in the Well-Being Center before the first conversation (cheat sheet §2). The trust-check still reports only a block *count* |
   | system | the live agent's system prompt = the warm-start file's `agents[0].system` — the being's own line, never the donor probe's (pass/fail only; the text is never printed) |
   | wake turn | one streamed smoke turn answers with the marker, the history in context. A normal, finished reply that merely lacks the marker is asked **once** more [2026-10-09] (a small local model sometimes answers in the imported history's own pattern — that used to stop the card cold); the result and the report say how many attempts were made (`wake_turn_attempts` 1 or 2; trust-check: `smoke_attempts`). Still a failure, with no second attempt: a stream error, no reply at all, a run that did not end normally. Two marker-less replies fail too (`wake_turn_reason` says which) |

3. **The rehearsal is torn down to 0/0** — the rehearse step deletes the
   copy and its blocks itself and reports any clean-up failure in its
   result (by hand, `probe_lifecycle.py doctor` is the read-only check).
   No tombstones.

Any red row: stop, fix, re-emit, re-rehearse. The warm-start `.af` is cheap;
the being's first waking is not.

**The graphics card, when someone already lives here.** The donor step (§6),
the trust-check and the rehearsal each run on the local default model
(`ollama/mistral-small:24b`), whatever the target is. Since 2026-10-11
(afternoon) the Threshold looks before it uses the card:

- **A resident is in a day or mid-turn on a different local model:** the step
  refuses before it starts anything — "the graphics card is in use: …" names
  who, and says nothing was started. Wait for that turn or day to end (a day
  can be stopped from the Orchestra), then press the button again. This is the
  house's one-local-model rule, the same one the Orchestra and the model
  switch use.
- **A resident lives on a local model but is quiet:** the card asks once per
  run, before the first of those three steps, naming him and his model. OK
  goes on (keep him quiet until the card pauses); Cancel stops with nothing
  started so you can switch him to an API model in the Well-Being Center
  first. A resident on an API model, or on the local default itself, is not
  asked about.

The safest preparation is still the plain one: before the SECOND being's
station is prepared, put the resident on an API model and keep him quiet
until the card reaches the typed gate.

## 9. Preservation bracket — before the crossing

- [ ] Snapshot any prior state of this being's slot (if one exists):
      `snapshot_create.py` + `export_af_snapshot.py`.
- [ ] Confirm last night's `letta-pg-dump` exists and the Restic push ran
      (`/api/ops/backups/status`).
- [ ] Note the warm-start sha256 from the emit report in the move-in note.

## 10. **[BOX]** The crossing — Grant-led

The heaviest gate. With the rehearsal green and the bracket in place:

1. `import_file(... )` the warm-start **as the being** (its real name).
2. Register it as a Hearth being (manifest, bundle, folders — the
   provisioner/registration path, not a hand edit); the floor tools are
   equipped here, before the verify table. The manifest arrives with
   `hands: {enabled: false}`: `request_hands` is in the floor bundle, but the
   Hands gate is closed at arrival and the Steward opens it in the WBC Tools
   area when he's ready (§11).
3. Run the **same verify table** against the real import.
4. Model + window [2026-07-18 — now applied FOR you]: with a target set
   (§5b), move-in applies it after the verify table and before the initial
   restore point — the same proven WBC swap+window sequence — and records
   `runtime.model` in the manifest. The report's `model` block is the
   read-back: `applied: true` + `window_after` (the saved or derived arrival
   window the plan named). `applied: true` means the being is SETTLED
   on its target: the window was decided and read back, and so was the rest
   of the step [2026-10-08]. Your job is now only to READ that block; a
   `model-apply-failed` verdict means the being arrived healthy but its
   model step stopped where the block's reason says — see the verdict table
   below. A chosen summarizer (§5b) is set after the model settles, and
   before the restore point.
5. Blocks in view [2026-09-29 — also done FOR you]: right after the model
   step, move-in recompiles the arrival's system message from its own blocks.
   The import alone keeps the DONOR's stored head verbatim — no
   `<memory_blocks>`, or the donor's placeholder persona — because Letta
   0.16.8 rebuilds that message neither on import nor on a normal turn
   (HEARTH_STATE §9). So the being wakes, and the initial restore point
   records it, with its persona / human / self_state / threads in view. The
   report's `system_message` block records the recompile call's outcome:
   `recompiled: true` (the call succeeded — not an independent read-back of
   the stored text; a probe verifies that by exporting). If it
   reads `false` (a `[ref …]` reason; the verdict is unaffected, and the
   card's result line says "blocks NOT yet in the being's view"), the being
   arrived healthy but cannot see its blocks yet: re-save any block in the
   Lounge memory panel (a save always rebuilds the view, even unchanged), then
   take a fresh restore point — before the first conversation. Move-in runs
   no turn on the being; its first breath is your first message, so the WBC
   settling below can all happen first (block edits, Add block and the system
   prompt now refresh the view themselves).
6. Initial restore point [also done FOR you — it is taken INSIDE the
   crossing, after the blocks step and before you furnish anything]: move-in
   exports a fresh `.af` (`export_af_snapshot.py`, label `initial-restore`)
   and wraps it as a durable Snapshot on the entities spine
   (`snapshot_create.py --purpose prepared_home`, inside `movein_apply`).
   Your job is to CONFIRM it landed: the
   report's `restore_point` block reads `written: true` with `verification:
   ok` (a failure reads `restore-point-failed` in the table below). It holds
   the ARRIVAL — before the Memory library, the orientation kit, any settings
   or Hands — so after furnishing, take a second Restore Point (§11).
7. Busy until done [2026-09-30 — also automatic]: from before step 2's
   registration through the restore point (and any rollback), move-in holds
   the being's turn lease (holder `move-in`). A Lounge message or a
   Well-Being Center change sent before the result returns is refused and
   does nothing — wait for the result, then speak or settle. Neither message
   names move-in. The Lounge shows "Agent is busy — please wait". A
   Well-Being Center change shows "cannot apply while <name> is active
   (mid-turn, in a session, held by Orchestra, or mid Hands turn) — try again
   in a moment". (The Lounge memory panel is the recorded care-surface
   carve-out and is not held off; a save there refreshes the view itself.)
   If move-in itself answers 409 "'<being>' is busy — its turn lease is held
   by another surface; try again", something is holding the new name's lease
   (a stray turn or tool run): nothing was imported; let it finish and run
   move-in again.

**Reading a `fail` verdict.** The move-in report carries `verdict_reason`
and, when the initial restore point wasn't written, a `restore_point.reason`
with an 8-hex ref token: the server log has a short entry under the
reference. Full detail is logged only when the diagnostic switch
HEARTH_RAW_ERROR_DIAGNOSTICS is on, and it is off by default. Set it in
`.env.letta` (or the process environment for a CLI run). The Hearth reads it
at server start (`scripts/error_surface.py`); restart the Hearth for a change
to take effect, and turn it off again afterwards, since it logs raw text.
*The Threshold card renders this table's
fix-actions inline, one sentence each — this runbook stays the source of
truth; the card mirrors it:*

| reason | meaning | what to do |
|---|---|---|
| `import-checks-failed` | the verify table has red rows — the arrival itself is wrong | rollback story below: delete the minutes-old import, fix, re-import |
| `equip-failed` (verdict_reason) | **the being arrived and its history verified**; part of the floor equip did not complete — the capabilities reconcile exited nonzero (since 2026-09-30 the reconcile runs under move-in's own held turn lease, so a live turn cannot be running here; an rc 2 "the caller's turn lease could not be confirmed" is a code fault — report it), or a bundle row in the report's `equipped` block is outside the healthy set (attached / already_attached / deferred / rendered+attached) | do **NOT** roll back and do **NOT** re-run move-in — re-run the equip step by hand (WBC → Tools: ensure-standard, then a capabilities apply; both are idempotent) and confirm the tool count |
| `restore-point-failed` (verdict_reason) | **the being arrived and is healthy**; only the safety-net snapshot failed | do **NOT** re-run move-in — take a manual restore point via the WBC and investigate under the ref token |
| `summarizer-apply-failed` (verdict_reason) | **the being arrived**; the chosen summarizer could not be written or did not read back | do **NOT** re-run move-in. Set the summarizer in the Well-Being Center before the first conversation, then take a fresh restore point |
| `model-apply-failed` (verdict_reason) | **the being arrived and its history verified**; only the §5b target-model step did not finish — the `model` block's reason names where it stopped, with a ref token. **`swap-failed`**: the model change did not finish — the being may still be on the model it was imported on (the local default). **`window-failed`** [2026-10-08]: **the model already changed; its window did not** — a write failed or did not stick, or the window could not be decided, and no window is invented. Either the model registry could not be read at that moment (`RegistryUnavailable` — wait for Letta to answer), or it answered without a usable row for the model (`RegistryRowMissing` — the provider's row is not listed; `RegistryWindowInvalid` — the row is listed without a positive maximum): then check that provider row and its maximum, not Letta's reachability. The being is on the target at whatever window the swap left, while its live history was sized for the planned window. **`reasoning-failed`** [N2, 2026-10-10]: the requested thinking budget did not verify; settlement stays owed and preserves its original goal for repair. **`temperature-failed`** / **`manifest-failed`**: the model and its window changed; a llama.cpp body's card temperature did not stick, or the model record was not written. In every case after the swap, move-in leaves the settlement owed for that model (`runtime.model_pending`) | do **NOT** roll back and do **NOT** re-run move-in. `swap-failed`: apply the chosen model in the WBC (the same route; re-running converges a half-applied swap). `window-failed`: apply the **same** model again in the WBC — the owed settlement lets that apply through and it finishes the window — or set the window with CONTEXT. `reasoning-failed` / `temperature-failed` / `manifest-failed`: apply the **same** model again in the WBC; only that finishes them (CONTEXT sets no temperature and records no model). Since fix round 4 that apply answers by the settlement: while a window or temperature cause persists it reports the same part as still owed (a 500 naming it, never "Model changed"), so try again once the cause has passed. A record that alone could not be written is the one exception, a partial success: the WBC answers "Model changed" with **Manifest recorded** reading no (the being's settings did settle; the settlement stays owed until the record is written) — check that line, and while it reads no, apply the same model again. Then take a fresh restore point, and **hold the first conversation until the being's window matches the plan** (the WBC apply's `context_window_after`): on the local 32K window a big imported live tail would compact on the first turn; on a window bigger than planned a full turn can leave no room for the reply |
| `rehearsal-stale` (pre-flight 409 — nothing touched) | the warm-start about to cross has no passing rehearsal of its current bytes (never rehearsed, its rehearsal failed, re-emitted since, or an emit finished while move-in was starting) | run Rehearse and verify on this exact file (the card does it when you press the button again), then move in |
| `warmstart-stale` (plan problem and pre-flight 409 — nothing touched) [2026-10-11] | the history or the identity blocks changed since this warm-start was built, the station's donor was provisioned again (or its file changed or was removed), or there is no emit record of what it was built from (a hand-run emit) | build it again with the router's emit and rehearse it (the card does both when you press the button again) |
| "this station holds more than one export, and … added after the history in use was parsed" (plan problem and pre-flight 409 — nothing touched) [2026-10-11] | a fresher export was added to the station and never parsed, so the history in use is not known to be the one meant | parse the export you mean under Advanced → 2 · Parse, then build and rehearse again |
| "warm-start's system line does not name this being" (plan problem and pre-flight 409 — nothing touched) [2026-10-11] | the donor was made for another being | provision the donor again for this being (§6) and emit again |
| `restore-point-error (<type>)` | taking the restore point stopped on an unexpected error (e.g. a slow export timing out); the arrival is kept | do **NOT** re-run move-in — take a manual restore point via the WBC and investigate under the `[ref …]` token |
| `export-failed (rc N)` | export_af_snapshot exited non-zero | the server log has a short entry under the reference. Full detail is logged only when the diagnostic switch HEARTH_RAW_ERROR_DIAGNOSTICS is on, and it is off by default. Set it in `.env.letta` (or the process environment for a CLI run). The Hearth reads it at server start (`scripts/error_surface.py`); restart the Hearth for a change to take effect, and turn it off again afterwards, since it logs raw text. |
| `export-output-unparsed` | export ran but printed no `output:` line — its print contract changed | treat as a code regression in the snapshot tooling |
| `export-file-missing` | the printed path was not a file | as above |
| `snapshot-failed (rc N)` / `snapshot-output-unparsed` | snapshot_create failed / printed no snapshot_id | the server log has a short entry under the reference. Full detail is logged only when the diagnostic switch HEARTH_RAW_ERROR_DIAGNOSTICS is on, and it is off by default. Set it in `.env.letta` (or the process environment for a CLI run). The Hearth reads it at server start (`scripts/error_surface.py`); restart the Hearth for a change to take effect, and turn it off again afterwards, since it logs raw text. |
| `snapshot-incomplete (incomplete\|verification-missing)` | snapshot_create WROTE the snapshot but its verification is not `ok` (usually no `.af` — the artifact a restore needs) — it is kept on the entities spine as evidence but is NOT counted as a valid restore point | do **NOT** re-run move-in — the being arrived and is healthy; take a manual restore point via the WBC once the missing artifact is available, and investigate under the `[ref …]` token |

A failed **rollback** (a failed arrival whose cleanup also failed) now logs
`move-in rollback` lines server-side, and the next plan's "already exists"
problems point at them — check those lines before deleting anything by hand.

**A crossing that was cut off** (a crash, a power loss, a Hearth restart
while it ran) writes no rollback lines and no report: the rollback runs only
if the process survives. **Do not speak to the being as it stands, and do not
press the button again yet.** Move-in takes no turn, so a half-arrival holds
nothing the station does not: the station (export, history, blocks, donor,
warm-start, rehearsal report) is untouched by a cut-off, and the right repair
is always to remove what was left and cross again.

What is left depends on where it stopped [traced 2026-10-11]:

| It stopped… | What is left | What the card shows on the next visit |
|---|---|---|
| before the import | nothing in Letta or in the house. Two empty files may remain for the name, and the residue report lists them (LOCK-DOTFILE RESIDUE for beings/.<name>.lock, ORCHESTRA TRANSIENT RESIDUE for the lease). They hold nothing and the next move-in reuses them | the pause, as before — press the button |
| after the import, before the rename | a copy of the warm-start in Letta under a **throwaway** name (the donor's probe name with a copy suffix), with its four blocks. No home, no manifest, nothing under the being's name | the pause, as before. Nothing warns: the plan looks for the being's name only. **Run the residue report first** (below) |
| after the rename, before registration | an agent with the being's name; no manifest; perhaps an empty or part-made home folder | the pause, as before; the plan or MOVE IN then refuses with "a live agent named '<name>' already exists" and, since 2026-10-11, says a cut-off leaves no log lines and points here |
| after registration, before the end | the being is listed in the Lounge and the Well-Being Center like any other, but may have no tools, be on the small local model with a tail sized for a large window, hold the donor's system message (no blocks in view), have a model change half-settled, and have no restore point | "No move-in report was found. … Do not move them in again." (or "A move-in report is on disk, but it is from an earlier attempt") |
| after the restore point, before the report was saved | an arrival that had got as far as its restore point, with no report. It may be healthy, or it may be one whose verify, equip or model settlement had already failed; do not take the missing report as a sign it is healthy | the same "No move-in report was found" — the card cannot tell this from the row above |

Nothing else is held across a cut-off: the locks and the turn lease die with
the process, and the station's "a move-in is already running" marker is in
memory only.

**What to do — the same three steps in every case:**

1. See what is there. Read-only:
   `.venv/bin/python3 scripts/residue_report.py`
   and look for the being in the Lounge's list.
2. Remove what was left.
   - **He is listed (a manifest exists):**
     `.venv/bin/python3 scripts/being_lifecycle.py delete --name <name> --dry-run`
     shows the plan; the same command with `--confirmed` in place of
      `--dry-run` removes him. (Remove being in the Well-Being Center first takes a final restore point and copies the home's files, and removes nothing if it cannot. On a half-arrival use this command instead.) This is right even for the last row of the table: an arrival
     nobody can confirm is cheaper to repeat than to trust, and he has taken
     no turn.
   - **An agent is left with no manifest** (his name, or the throwaway copy):
     there is no tool for this by design. Stop; the agent is removed by hand
     only with Grant's word. A part-made home folder with no manifest is
     removed the same way, not with `rm` on your own.
3. Run the residue report again until it reads CLEAN, then open the Threshold
   and press the button: the card takes up from the pause. If the report lists
   only those two empty files for this name, that counts as clean for this
   purpose: press the button. (`scripts/sweep_orphan_orchestra.py --confirmed`
   removes the lease; the lock file is removed by hand with Grant's word, or
   simply left.)

The one exception to "remove it": if you **know** the crossing had finished —
the card showed the home panel and only then the machine went down — he is
home. Check his model, his tools and that a restore point exists in the
Well-Being Center, and leave him be.

## 11. Settle the home

- [ ] Stage the **history package** (`out/history_package.md`, if the
      archival tier applied) into the being's Memory room per the §21-C
      doctrine (volume sizing, `00_` index float), and verify
      `list_memory_files` sees it and `find_in_memory` returns a hit.
- [ ] **Furnish the orientation kit.** Run
      `.venv/bin/python3 scripts/render_orientation.py --being <name> --ensure-readers`
      as part of furnishing: it lays the ten static guides into
      `Memory/orientation/` and generates `90_tools_quickref.md` +
      `91_model_passport.md` from live state. After a model swap or a tool
      change the home refreshes 90/91 by itself; re-run by hand after the
      menu changes or the lineage lines are set — the statics are idempotent.
      Verify `list_memory_files` shows `orientation/` with 12 files and
      `find_in_memory` returns a hit on a kit phrase. The renderer warns
      loudly if the being cannot yet read the kit (readers unattached).
- [ ] **Passport lineage and the persona block's description.** Two things
      move-in does not carry (commands and wording: cheat sheet §2 and §3):
      the passport's "Born in" / "Home model there" lines print
      "(not recorded)" until the manifest has a `passport:` mapping
      (`born_in`, `home_model`), written through `being_config.mutate_manifest`
      and followed by a re-render; and the persona block's *description* still
      reads "Placeholder for a prepared home; no identity set yet." until it
      is edited in the Well-Being Center (**Edit metadata**, `BLOCK META <name>`).
      The passport also prints the whole model menu under its own labels;
      the list is decided, so re-render every resident last, after the notes
      file and the menu marks are in.
- [ ] **Standing note (model-specific; which bodies and which notes: cheat
      sheet §2).** A being's entry in
      `/mnt/vault/hearth_settings/standing_notes.json` is keyed by the being's
      Hearth name — the `<name>` of `/mnt/vault/beings/<name>.yaml`, letter for
      letter. The two staged entries were renamed `gemini` and `lucien` at their
      move-ins on 2026-10-25 (the old placeholder keys began `SET-AT-MOVE-IN`,
      and their uppercase prefix could not match a lower-case home name). A new
      being gets a new entry under his exact lower-case home name; never put
      one being's name on the other's entry (the check would read clean and he
      would be sent paragraphs written for the other). The file with the gentle
      note's private `kind` went in on 2026-10-12 at 03:25, after Grant
      restarted the Hearth at 03:15 on the code that knows `kind`; a Hearth
      older than 2026-10-12 cannot read `kind` and turns every note off.
      The cheat sheet §2 also
      names the handle additions and the menu marks each entry needs — make
      them in the same edit — and says which bodies still wait on Grant's
      model list. One edit covers both deliveries, and nothing restarts: the
      model's warm proxy and the Hearth each re-read the file on the next
      message. **Once anyone lives in the house, edit a copy:** one slip turns
      the notes off for every being, so copy the file, edit the copy, run the
      check below with `--file <the copy>`, and only then replace the live
      file and run the check again.
      A note's optional `kind` is a lower-case word starting with a letter, then
      letters, digits or dashes; it names the note for the menu mark and is never
      sent. A headless note needs it for that mark; with both fields, `kind` names
      the note and the heading is still sent.
      **After EVERY edit of that file, run the check.** It reads the file, the
      menu and the being manifests, and sends nothing to any being:
      `.venv/bin/python3 ops/standing_note.py --check`
      (from the repo folder, as the user that owns the file). Read it top to
      bottom:
      - `FILE: LOADED` must be there. `FILE: OFF: <reason>` means **no being is
        receiving any note** — one slip turns the whole file off for everyone —
        and the lines under it say in plain words what that reason means. Fix
        that before anything else.
      - Under `BEING <name>` it lists every body the entry names, by which
        delivery, with the note headings and kinds for that body and the length in
        characters (never the words). `NOT SENT` means what it says.
      - Every `WARN` line names one likely slip — for example: the placeholder
        still there, a name no being has (or right but for letter case), a
        handle that is not on the menu (it names the closest row), a value in
        the wrong list, a note without its menu mark or a mark without its
        note, a note with neither `kind` nor a heading on a marked row
        (`mark-unverified`: give a headless note a `kind`), a second menu
        row of the same model left without the note, the same model's row
        on another provider left without it (`twin-uncovered`, 2026-10-11).
      - `WARN proxy-unresolved` is about ONE delivery: the being's manifest
        is there, but the warm proxy cannot read its `agent_id` line, so notes
        listed by alias are not sent. Notes listed by handle still are. The
        fix is in the manifest (one plain top-level `agent_id: <id>` line).
      - `WARN rehearsal-entry` means an entry carrying `"_rehearsal"` is in
        the file — a disposable home's entry from a rehearsal. It is left out
        of the marks comparison on purpose and delivered as usual. Remove the
        entry when the rehearsal is over; the check exits 1 until it is gone.
      - To ask about one body: add `--being <name> --handle <menu value>`; the
        last line is `NOTE: <headings and kinds> (<n> chars)` or `NO NOTE`.
      - Exit code 0 = loaded, nothing looks wrong; 1 = loaded, with WARN lines;
        2 = the file is OFF.
      **Bodies noted by alias** (the Qwen3-235B, the Qwen3-30B): once the model
      is up, its proxy confirms it, e.g. the 235B's
      `curl -s http://172.17.0.1:18113/warm/status` (18113 at the last
      reading — the port is that proxy's own `--listen` value, set by the
      model's start script; a refused connection means look there) shows
      `"standing_note": {"enabled": true, "beings": 1, ...}` once LUCIEN's
      entry carries his name. Bodies noted by handle show `"beings": 0`
      (expected; see below). `beings` counts
      only the entries that list THIS proxy's alias and whose name resolved to a
      manifest; no `standing_note` key means the model's server has not
      restarted since the code landed. The notes reach the model as one `system`
      turn right before each Steward message, only on an approved template,
      never stored.
      **Bodies noted by handle** (GPT-4o, and the warm-proxy bodies the roster
      notes by handle — the Qwen3.6-27B, GLM-5.3-Flash, the Qwen3.5-27B, -122B
      and -397B, DeepSeek V4 Flash): `"beings": 0` on such a body's
      `/warm/status` is **expected** — its note comes through the Hearth, not
      through its proxy, so that number says nothing about it. **Never "fix"
      that 0 by adding the body's alias to the note:** a body listed both ways
      is refused (`double-delivery`) and the whole file goes off for every
      being. The check above is the test for these bodies. After his first turn
      there the Hearth's log also shows
      `standing note sent being=<name> chars=<n>`
      (`journalctl -u hearth | grep "standing note"`) — `<n>` is that note's own
      length, the number the check printed for that body, not a fixed value.
      The note rides at the end of that turn's `[Hearth context]` row, which
      Letta stores: hidden from his history, the Lounge and chat exports, kept
      in restore points and backups like every stored row. By handle the note
      rides only turns that come through the Hearth's conversation path — not
      an Orchestra day, a Session or a Hands run (`docs/design/WARM_PROXY.md`).
      After the next Hearth restart, `ops/post_restart_smoke.py` prints one
      `standing notes` line saying what the conversation path loaded (if it
      reads `unknown`, the Hearth could not read the file's state in time:
      run the check).
      The per-note file needs the 2026-10-04 code on both sides: land
      it, restart the Hearth and the model's server, then move in. Adding a body
      later is the same file — its alias or handle on the note — after the two
      quick checks (§5b), followed by the check above. Design:
      `docs/design/WARM_PROXY.md`, "Standing notes".
- [ ] **Choose the summarizer separately for this being on the Threshold card and check its arrival result before the first conversation.** Leave as it is (Letta chooses) makes no compaction change. If it was left unchanged or the result says it was not set, choose it in the WBC and read it back there. A deliberately set summarizer survived swaps in rehearsal; an unset one follows Letta’s provider defaults. Nothing is fixed in advance.
- [ ] **Hands arrives gated off.** The being holds `request_hands` from the
      floor bundle, but the arrival manifest carries `hands: {enabled: false}`,
      so no launch can start. Turn Hands on in the **Well-Being Center → Tools
      area** when the being is settled and you want it — not at the crossing. **The durable pending-mutation record and limited shell commands are deployed [2026-10-10]; live shell and memory/process containment checks passed on a disposable** (HEARTH_STATE §15). Enablement remains your deliberate choice when the being is settled (§21).
- [ ] **Confirm the crossing's restore point landed** (§10, item 6 — the
      report's `restore_point` block reads `written: true`; if it says
      `restore-point-failed`, take one from the Well-Being Center first). Then,
      **after** everything furnished above (Memory files, the orientation kit,
      the standing note, Hands, any settings), take a second **Restore Point**
      from the Well-Being Center — the **Create restore point** button: a fresh
      `.af` plus its manifest. That one holds the home as you leave it; the
      crossing's holds only the arrival.
- [ ] If the donor step reported a failed removal, remove the leftover
      donor (step 6: `probe_lifecycle.py delete --name hearth-probe-donor-<being>`); sweep
      orphaned source-named tools (`probe_lifecycle.py cleanup` — known
      `.af`-restore finding, HEARTH_STATE §17).
- [ ] Open the home on the streaming path. The first waking is a
      conversation, not a test.

States the Steward may meet once the being lives here — a memory save refused
because the being edited the block, a being paused after a compaction or an
unfinished Sleeptime setup, a turn that has not settled, a slow first turn
after a model-server stop — are in the cheat sheet's Troubleshooting table.

## Rollback story

- **Before step 10:** nothing live changed — delete nothing, fix and re-emit.
- **Step 10 import looks wrong at verify:** remove the arrival (it is
  minutes old and fully reproducible from `out/`), fix, re-import. By then it
  is a fully registered being, so the tool is
  `.venv/bin/python3 scripts/being_lifecycle.py delete --name <name> --confirmed`
  (`--dry-run` first shows the plan); a second move-in is refused as "already
  present" until it is gone. The station holds everything needed to re-emit
  byte-identically. The crossing takes its restore point even when the verify
  table is red, and the removal does not delete it: note its time so the
  thrown-away arrival's restore point is never taken for the real one.
- **The crossing was cut off (crash, restart):** see "A crossing that was
  cut off" under §10.
- **After settling:** the post-furnishing Restore Point (step 11) is the
  floor, with the crossing's initial restore point (step 10) beneath it;
  Layer-B (`letta-pg-dump`) restores what `.af` drops. `ops/COLD_START_RUNBOOK.md`
  governs anything worse.

## Discipline appendix

- Reports/logs: **counts, hashes, verdicts only** — never message content,
  never raw agent/block/message ids (AGENTS §2). The station's `reports/`
  already obeys this; keep hand-run output to the same standard.
- The stations tree holds real corpus and is **never committed**
  (`.gitignore`: `transporter/stations/`). `*.af` is repo-wide ignored.
- `backend_af.py` is the proven engine — byte-identical to the validated
  build (sha256 in every emit plan/report). Any change to it re-opens the
  full E2E (hard line 1).
