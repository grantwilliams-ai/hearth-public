# LOUNGE THRESHOLDS — Doorbell + Aftercare v1 (design)

> **[2026-06-16] UI label update — `bb8e3f2`.** The Lounge **"Aftercare"** button and editor
> label were renamed to **"Wrap Up"** (display only). The internal key, the `AFTERCARE_PROMPT`
> constant, the JS variables, the endpoints, and the stored shape `{doorbell, aftercare}` are
> **unchanged** for storage compatibility — the "Aftercare" references throughout this doc
> describe that internal naming. The named-prompt generalization (Wave 1 task C) was **deferred**
> to a later phase; the existing per-being editable Doorbell/Wrap-Up prompts plus per-being notes
> meet current needs.

**Type:** design (Pass 1 + Pass 2 implemented)
**Date:** 2026-06-06
**Status:** **V1 COMPLETE** — Pass 1 (delivery) and Pass 2 (Steward-editable prompt
fields) both implemented + verified. Per-being prompts remain a noted future
destination (not built). (Later on 2026-06-06: built as Pass 3, `db86c05`, §7.)
**Inputs read:** `index.html`, `server.py`, `letta_dispatcher.py`, `config.py`,
`docs/design/TEMPORAL_GROUNDING_V1.md`, `AGENTS.md`, `HEARTH_CHARTER.md`,
`HEARTH_WORKING_STATE.md`
**Guardrails restated (binding):** Lounge `/api/converse` only; **fail-open** (a
threshold press never breaks ordinary chat); **one additive request flag** only; no
new route / runner / orchestrator / dependency / model-switching; reuse existing
styles and the existing send machinery; low-vision floors already satisfied by the
reused `.primary` (16px) and `.speaker` (14px uppercase, not `--ink-faint`).

---

## §1. Purpose

The Lounge is one continuous free-chat stream with no session boundary. There is no
gentle way to **open** an interaction (arrive, gather, say hello to a being who may
have been idle) or to **close** one (a soft landing rather than a hard stop). Lounge
Thresholds give the Steward two small, humane gestures:

- **Doorbell** — arrival / gather. A knock at the door: "I'm here, are you ready."
- **Aftercare** — a soft landing. A closing gesture after a substantial exchange.

These are *thresholds* in the literal sense: the doorway in and the doorway out. The
feature is deliberately small — it is a humane affordance, not an orchestration
system.

## §2. Scope — the thinnest possible V1

**Built (Pass 1):**

- Two buttons in the Lounge: **Doorbell** and **Aftercare**.
- Each press sends **one visible threshold prompt** as a normal `role:"user"`
  message through the **existing `/api/converse`** path — the same endpoint and the
  same streaming machinery ordinary typed chat uses.
- A quiet **"Hearth Threshold —"** marker turn precedes the being's streamed reply,
  so the transcript shows clearly that this was a Hearth gesture, not Grant typing.
- One additive request flag, `skip_temporal_gap_note`, lets Doorbell suppress the
  temporal elapsed-gap note for exactly that one turn.

**Explicitly NOT built (and not implied for later unless the Steward asks):**

- No new route, no threshold *runner*, no orchestrator, no scheduler.
- No multi-turn / multi-step sequences — one press is one turn.
- No automatic model switching — a threshold inherits whatever model is already
  selected; the dropdown is never touched.
- No new dependency.
- No editor UI in Pass 1 (that is Pass 2 — see §7).

## §3. Design decisions

1. **Delivery role = `role:"user"` on the existing path.** The threshold prompt is
   delivered exactly as a typed message would be: in the `message` field of the
   `/api/converse` body, carried by the existing `stream_message(... user_text ...)`
   producer. No new delivery path.

2. **Why `role:"system"` was deferred (not chosen).** A system-role delivery is
   **not free** — the existing producer always appends the turn text as a
   `role:"user"` element and `converse()` rejects an empty `message`, so a pure
   system-role threshold turn would require a new delivery path (relaxing the
   empty-message guard and branching the producer). More importantly, even if built,
   a system-role turn would — exactly like the temporal gap note — be **excluded
   from `/api/history`** (the transcript allow-list is `user_message` /
   `assistant_message` only). That invisibility is correct for an ambient context
   note, but it **fights the transparency goal here**: a threshold gesture *should*
   be visible in the transcript as a distinct, attributable event. So Pass 1 uses
   `role:"user"`. A probed system-role threshold turn remains a possible later pass
   if a reason emerges; it is not needed now.

3. **One additive request flag.** `skip_temporal_gap_note: bool = False` on
   `ConverseRequest`. **Doorbell sends `true`**; **ordinary chat and Aftercare send
   nothing / `false`**. It is optional and defaults `False`, so the Telegram bridge
   (which shares `ConverseRequest` and posts only `{agent_id, message}`) and every
   existing caller are unaffected.

4. **Fail-open.** The flag only ever *short-circuits* the temporal gap-note guard,
   leaving the pre-existing `pre_message = None` default. It cannot block or break a
   turn. Ordinary chat behavior is byte-for-byte unchanged when the flag is absent.

5. **Only Doorbell suppresses the gap note; Aftercare keeps it — by design.**
   Doorbell is an *arrival*: if a being has been idle for a long time, the very next
   thing it would otherwise receive is a "you've been idle N hours" system note,
   which undercuts a warm knock at the door — so Doorbell suppresses it.
   **Aftercare** is a *closing* gesture and has no reason to hide elapsed time, so it
   leaves the gap note untouched (it fires when the threshold is met, as in ordinary
   chat). This asymmetry is deliberate and locked.

6. **Bland placeholder prompts in Pass 1.** The shipped `DOORBELL_PROMPT` /
   `AFTERCARE_PROMPT` are intentionally bland wiring/probe-test text, **not** final
   copy. Real copy is authored later via the Pass 2 editor. Each placeholder carries
   the framing line **"This message comes from the Hearth, not from Grant."** — the
   "this is the Hearth, not Grant" intent is carried by the **prompt text**, not by a
   special transport.

7. **Marker turn styling.** The marker turn uses a new `.turn.threshold` class with a
   single CSS line tinting `.speaker` with the existing **`--moss`** token
   (`#7a8c5e`) — distinct from `you` (`--teal`) and `agent` (`--amber`). No new token
   or color was invented; the `.speaker` low-vision floor (14px uppercase, not
   `--ink-faint`) is unchanged.

8. **Prompt constants live in `index.html` (Pass 1).** They are two `const` backtick
   template literals near the top of the main `<script>`. This is the current home of
   the editable text; Pass 2 moves editing into a UI (see §7).

## §4. Mechanism

**`server.py` (2 small edits):**

- `ConverseRequest` gains `skip_temporal_gap_note: bool = False` (additive, optional).
- The temporal gap-note guard changes from
  `if config.TEMPORAL_GAP_NOTE_ENABLED:` to
  `if config.TEMPORAL_GAP_NOTE_ENABLED and not req.skip_temporal_gap_note:`.
  The existing fail-open `try/except` and the `pre_message = None` default are
  untouched — when the flag is `true`, the block is simply skipped and `pre_message`
  stays `None`.

**`index.html` (additive UI + helper):**

- Two prompt constants (`DOORBELL_PROMPT`, `AFTERCARE_PROMPT`) — bland placeholders.
- `sendThreshold(promptText, markerLabel, { skipGap })` — **mirrors `send()` and
  reuses all of its machinery**: the same `inFlight` / `setBusy()` busy guard (never
  bypasses the one-active-request-per-agent rule), the same `consumeSSE`, the same
  409 / `!resp.ok` handling, and the same context-meter refresh (via `handleEvent`'s
  `stop_reason` path). It differs from `send()` only in: a fixed prompt (no `elInput`
  read/clear), a quiet `'threshold'` marker turn in place of the `'You'` turn, and —
  when `skipGap` is true — `skip_temporal_gap_note: true` added to the POST body.
- Two `.primary` buttons in a row reusing the existing `.input-row` flex pattern,
  labeled **Doorbell** and **Aftercare**, disabled when no being is selected or
  mid-flight (the same gate as Send, minus the typed-text predicate, wired in
  `refreshSendEnabled()`).
- One CSS line: `.turn.threshold .speaker { color: var(--moss); }`.
- Two click handlers:
  `Doorbell → sendThreshold(DOORBELL_PROMPT, 'Hearth Threshold — Doorbell', { skipGap: true })`,
  `Aftercare → sendThreshold(AFTERCARE_PROMPT, 'Hearth Threshold — Aftercare', { skipGap: false })`.
  The marker labels are fixed UI chrome — Pass 2 edits the prompt *body*, not these
  labels.

## §5. Verification

- **Static checks.** `py_compile server.py` PASS; `grep` confirmed the new field +
  guard (exactly 2 occurrences). **Node was absent on the host**, so the canonical
  `node --check` of the `index.html` script could not run; a string/template/comment/
  regex-aware bracket-balance scan came back clean and the live JS was confirmed by
  the operator **browser console / click test** instead.
- **Delivery smoke** (disposable `hearth-probe-thresholds`, standard provisioner so
  it carried the `timezone` field): three turns through `/api/converse` — plain,
  Doorbell (`skip_temporal_gap_note: true`), Aftercare — all **HTTP 200** with a
  non-empty `assistant_message` reply; the Doorbell field was **accepted (no 422)**.
  **No model switch**: the probe's `chat_model` was unchanged across all turns and no
  call was made to `/api/agent/model`.
- **Suppression sub-test** (same probe). Detection = counting `[Hearth context]`
  `system_message`s in the probe's raw `messages.list` (these are excluded from
  `/api/history`). With the threshold transiently lowered, deltas were:
  **plain +1** (note fired) / **Doorbell +0** (suppressed) / **Aftercare +1** (not
  suppressed); after reverting the threshold, **post-revert plain +0** (gap now under
  the default). The transient change lowered `HEARTH_TEMPORAL_GAP_THRESHOLD_HOURS`
  via a temporary `.env` and was **reverted byte-identical** — the file was restored
  to its original **absent** state (no `.env` existed before; the created file was
  deleted at the end).
- **Operator browser click test.** Marker turn renders with the `--moss` speaker
  tint; the being's reply streams into the transcript as normal.
- **Teardown.** The probe was deleted **zero-residue** (live agent, its own memory
  blocks, scaffold, manifest, artifact dir — no tombstone, no archive). Substrate
  confirmed back to **0 live agents / 0 registry blocks / 0 orphans**, doctor all
  zeros, `/api/health` `agent_count: 0`.

## §6. Consequence to record

Because a threshold prompt is a **real `role:"user"` message**, it **appears in
`/api/history` and in chat-history exports** — unlike the temporal gap note, which is
a `role:"system"` message excluded from the transcript. This is the intended
trade-off (see §3.2): visibility / attributability is the point of a threshold
gesture. Anyone reading a being's transcript will see the threshold prompts as user
turns marked by the "Hearth Threshold —" speaker line.

## §7. Pass status — Pass 1, 2, 3 complete (V1 done + per-being)

- **Pass 1: COMPLETE + verified.** Two buttons, one visible `role:"user"`
  prompt per press, the additive `skip_temporal_gap_note` flag, fail-open,
  Doorbell-only suppression, bland placeholder prompts. Files touched: **`server.py`,
  `index.html`**.
- **Pass 2: COMPLETE + verified — V1 is now complete.** The Doorbell / Aftercare
  prompt **bodies are Steward-editable** in the Lounge and persist across reloads,
  no longer hardwired in `index.html`. Mechanism:
  - **Storage:** a Hearth-global server-side JSON store at
    `/mnt/vault/hearth_settings/threshold_prompts.json`, shape
    `{"doorbell": "...", "aftercare": "..."}`, written via the existing
    `_atomic_write_json` helper (mirrors the recipes pattern). No new dependency;
    touches no Letta DB, being data, or secret.
  - **Routes:** `GET /api/threshold-prompts` (returns the stored overrides;
    missing/corrupt/non-dict file → `{}`, never raises) and
    `POST /api/threshold-prompts` (validates both fields are strings within an
    8192-char soft cap → clean `400`/`413` otherwise; atomic write).
  - **Editor:** a collapsed `<details id="threshold-prompts">` in the Lounge cloning
    the Steward Notes component (`.steward-notes` / `.sn-*`, reusing `.field-label`
    for the two textarea labels — no new tokens/colors; low-vision floors already
    met). Two textareas + **Save** + **Reset to default** + a status line.
  - **Fail-open read:** the bland `DOORBELL_PROMPT` / `AFTERCARE_PROMPT` constants
    stay in `index.html` as the default/fallback. `loadThresholdPrompts()` overrides
    a field only with a **non-empty** stored value; any fetch error / missing file /
    corrupt JSON / empty field leaves the default. `sendThreshold()` reads the
    effective `thresholdPrompts.*` **at click time**, so the buttons keep working
    even if the editor, route, or store is unavailable.
  - **Blank reads as default:** a blank/whitespace field is stored but read as the
    in-code default (never sends an empty prompt; `converse()` 400s empty); Save
    shows a brief note that the default will be used (not a hard block).
  - **Reset is client-side only** (sets both textareas to the constants; the Steward
    then Saves). No DELETE route.
  - **Backup posture (accurate):** `/mnt/vault/hearth_settings/` is captured by the
    **weekly full vault snapshot** but **not** the daily `beings/`-only rsync. Low
    criticality — the file is only an override and is fully reconstructable from the
    in-code defaults.
- **Pass 3: COMPLETE + verified — per-being prompts.** The Doorbell / Aftercare
  bodies are now **per-being**: each being has its own saved pair that loads when
  that being is selected from the Lounge dropdown, mirroring the Steward Notes
  per-being pattern 1:1. Files touched: **`scripts/manage_router.py`, `index.html`**
  (`server.py` deliberately untouched — see "global store retired" below). Mechanism:
  - **Storage:** a per-being JSON store at
    `beings/<name>/Steward/threshold_prompts.json`, same `{"doorbell", "aftercare"}`
    shape. It lives **inside `Steward/`** (not a new top-level being file) so the
    existing probe-teardown `Steward/` sweep drains it and `being_dir.rmdir()` stays
    clean — zero residue, zero `probe_lifecycle` change. The store file is private/
    unlogged, but note the **content is being-facing** (it becomes the `/api/converse`
    message at click time) — it sits in `Steward/` for management grouping + teardown
    safety, **not** because the content is Steward-private (unlike Steward Notes).
    Sandbox: the file is outside the being-readable `Memory/` tool sandbox.
  - **Routes:** `GET` / `POST /api/manage/agents/{name}/threshold-prompts` in
    `scripts/manage_router.py`, cloning the Steward Notes routes — `_safe_name` +
    `_resolve` (400 bad name / 404 unknown being-or-probe), filesystem-only (no Letta
    call; resolved `agent_id` discarded), atomic `mkstemp`→`os.replace` write with
    `Steward/` created on demand, an 8192-char per-field cap (`422`, no content
    echoed), and a missing/corrupt/non-dict file → `exists:false` + empty fields
    (never `500`). Responses carry the name + counts/booleans only — never content,
    `agent_id`, or path in any body, error, or log line.
  - **Option A fallback (ratified):** effective prompt = **per-being non-blank stored
    value → in-code default constant**. The Pass 2 **Hearth-global** `server.py` store
    is **RETIRED as the effective source**; its `GET`/`POST /api/threshold-prompts`
    routes are left **dormant + fail-safe** (untouched, harmless). Option B (re-add the
    global store as an intermediate "house-default template" tier) remains cleanly
    re-addable later as one extra tier in the resolver — not built.
  - **Fail-open + click-time read preserved:** `loadThresholdPrompts(agent)` is
    name-keyed, refetches on every being-select, and overrides a field only with a
    **non-blank** stored value; on any error it leaves the in-code defaults in effect
    for the buttons (editor stays disabled so a transient read can't clobber a save).
    It uses the same `reqAgentId`-vs-`selectedAgentId` race-guard as `loadStewardNotes`
    (no cross-being bleed on a fast dropdown swap). `sendThreshold()` still reads the
    effective `thresholdPrompts.*` **at click time**, now per selected being.
  - **Probes are bland-by-absence:** a probe with no saved file → `exists:false` →
    the Lounge falls to the in-code bland default. No software guard and no crafted
    prompts for probes — blandness is guaranteed by absence, one code path
    (`probe == being` in `_resolve`).
  - **Reset is still client-side** (fills both textareas with the in-code default
    *text*; the Steward then Saves). To make a being truly fall back to the in-code
    default, **blank** the field — as the `(blank = use the built-in default)`
    placeholder states.
  - **Editor:** the same `<details id="threshold-prompts">` component, sub-label
    updated to per-being wording; textareas/buttons start `disabled` and enable on
    being-load (mirrors Steward Notes). Reuses `.steward-notes` / `.sn-*` /
    `.field-label` — no new tokens/colors; low-vision floors honored. No new dependency.

## §8. What this is NOT

- **Not a runner / orchestrator / scheduler** — one press, one turn, on the existing
  path.
- **Not model-switching** — thresholds never touch the model dropdown or
  `/api/agent/model`.
- **Not the Sessions runner** — Lounge `/api/converse` only.
- **Not a new delivery path** — `role:"user"` reuses the existing producer; the
  system-role option is explicitly deferred (§3.2).
- **Not final copy** — Pass 1 ships bland placeholders.

---

## RATIFIED DECISIONS — Grant (Steward), 2026-06-06

1. **Delivery = `role:"user"`** on the existing `/api/converse` path; the "Hearth,
   not Grant" intent is carried by the prompt text, not by a system-role transport.
2. **Only Doorbell suppresses** the temporal gap note (`skip_temporal_gap_note:true`);
   **Aftercare does not** (keeps it by design).
3. **Bland placeholder prompts** in Pass 1; real copy authored later via the Pass 2
   editor.
4. **Two files only** in Pass 1: `server.py`, `index.html`. No new route, runner,
   dependency, model-switching, or editor UI.
5. **Pass 2 (editable fields) is required** for V1 to be complete; per-being prompts
   are a later destination.
6. **Pass 3 (per-being prompts), ratified 2026-06-06:** store at
   `beings/<name>/Steward/threshold_prompts.json` (in `Steward/` for teardown safety);
   per-being routes in `scripts/manage_router.py` mirroring Steward Notes;
   **Option A** fallback (per-being non-blank → in-code default); the Pass 2
   Hearth-global `server.py` store is **retired as the effective source, left
   dormant** (Option B re-addable later as an extra tier); probes bland-by-absence.
   Two files: `scripts/manage_router.py`, `index.html`.
