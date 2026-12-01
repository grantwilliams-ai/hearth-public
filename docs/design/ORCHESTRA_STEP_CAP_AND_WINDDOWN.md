# Orchestra — Inner-Step Cap + Graceful Token Wind-Down (build)

**Type:** design + completed, tested implementation.
**Date:** 2026-06-14.
**Substrate:** Letta server 0.16.7 / `letta-client` 1.10.3 (the pinned stack then; Letta 0.16.8 since 2026-06-26).
**Status:** built and proven. `HEARTH_STATE.md` then recorded the
offline suite as 94/94 (157/0 on 2026-10-26); the earlier build-era evidence remains below. One
live-stack confirmation is owed before arming on a real being — the short probe
in §8.
**Scope:** the two cost/control brakes you asked for (an inner-step cap and a
token-budget wind-down), plus the small, separable daybook-reconcile fix from the
Phase-5 "do next" list. No new dependencies. Stays inside the `AGENTS.md` §2 floor.

> Where this doc and the live repo ever disagree, the repo wins. This is the
> intended change set as of the date above.

---

## 1. TL;DR (for the Steward)

**Is it viable? Yes — and the clean version is better than a bare step cap.**

The Phase-5 finding was that a capable model runs the *whole day inside one runner
turn*, so every brake you have (HALT, stop, pause, turn-cap, cost-ceiling) only
gets to fire **between** runner turns — which never happens. The brakes were
real, but the model never gave them a turn.

The fix is one small lever that the pinned stack already supports: tell Letta
**"take at most N steps, then hand control back."** That single change turns every
existing brake from advisory back into enforcing, because the runner now gets a
**heartbeat** every few steps. On top of that heartbeat we add the gentle
**token wind-down** you described — a soft daily token budget that, when crossed,
gives the being a calm "evening is coming on" note and a few turns to finish,
then closes the day with the normal wrap.

Three brakes, layered:

| Tier | Name | Kind | What it does |
|---|---|---|---|
| 1 | **Inner-step cap** | the heartbeat | Bounds Letta's inner tool loop to ~6 steps/turn so control returns regularly. **This is the must-have** — it gives every other brake its teeth. Default **6**, per-being adjustable. |
| 2 | **Token wind-down** | soft / graceful | At ~85% of a daily token budget: a gentle wind-down card + 3 grace turns → normal wrap → end. Works for local *and* API beings. Optional per being. |
| 3 | **Cost ceiling** | hard / `$` | The dollar backstop you already had — now actually enforceable mid-day because of Tier 1. Optional per being. |

All three are already wired through the runtime. The only thing left is to confirm
the server honors the lever on 0.16.7 (§8) — a 10-minute probe that doubles as the
Gemini cadence read you wanted.

---

## 2. The problem, precisely

`day_runtime.run_day()` checks all its guards at the top of the loop:

```
while True:
    if HALT: ...                 # only checked between runner turns
    if stop/pause: ...           # only checked between runner turns
    if turns >= turn_cap: ...    # only checked between runner turns
    if cost > ceiling: ...       # only checked between runner turns
    prompt = render_turn(...)
    text, usage, calls = do_turn(prompt)   # <-- the entire day can happen in here
```

`do_turn` calls `client.agents.messages.create(...)`, and **Letta runs its whole
inner tool loop inside that one call** — read → move → write → publish → save →
`end_day`. A capable model finishes the day in a single `create`, so the loop above
runs essentially once. The guards are structurally sound but never reached.

The exposure is the **open-ended / pathological inner loop** (a model that keeps
going), not the finished-task case (which returns control by choosing to end).

---

## 3. The fix

### Tier 1 — the inner-step cap (the heartbeat)

`messages.create` accepts a **`max_steps`** parameter ("Maximum number of steps the
agent should take to process the request"). We thread it through the single
`do_turn` path so **every** runner turn — arrival, each loop turn, each wrap step —
is bounded:

```python
client.agents.messages.create(..., streaming=True, stream_tokens=True,
                              max_steps=inner_step_cap)   # default 6
```

When the model reaches the cap mid-task, Letta returns control; the runner
re-checks HALT/stop/pause/cost/turn-cap, re-renders the card (the existing
**continuation card** already says "carry on…"), and sends the next turn. The
agent's conversation state persists server-side, so it picks up seamlessly. There
is no special "resume" logic to maintain — a forced return looks exactly like the
next turn of a multi-turn conversation, which the runtime already handles.

**Default 6**, overridable per being via `inner_step_cap`. (Phase-5 suggested
4–6; 6 is a sensible, slightly generous start.)

### Tier 2 — the token-budget wind-down (the graceful handoff)

This is the "gentle handoff" you described, and it's the Phase-5 deferred item #1.
It becomes enforceable *because* Tier 1 returns control regularly.

- Add an optional `daily_token_budget` per being (an integer token count).
- When the day's running token total crosses **85%** of the budget
  (`WINDDOWN_FRACTION`, a module constant), the runner **latches into wind-down**:
  it sends a plain Hearth wind-down card and grants **3 more turns**
  (`WINDDOWN_GRACE_TURNS`) to close out, then runs the **normal end-of-day wrap**
  and ends the day with `ended_by="token_budget"`.
- A being that chooses `end_day` on its own still ends cleanly; the wind-down only
  bounds the being that *wouldn't* stop.

The wind-down card (plain, never a sermon, never a redirect):

> *[Hearth] Evening is coming on — you've had a full day. You're in Chamber. There's
> about 2 more turns to bring things to a gentle close: finish the thought you're on,
> and if there's a thread for tomorrow, leave it with daybook_note("For tomorrow-me",
> …). End when you're ready — end_day(…) — or I'll close the day with you shortly.*

**Why tokens, not dollars, for the soft brake:** tokens are model-agnostic and
always reported (local Ollama bills `$0`, but still reports tokens). So the
wind-down gives a humane pacing rhythm to a **local** being (no bill, but a healthy
"you've done a lot today" close) *and* a graceful ramp-down for an **API** being —
while the dollar ceiling stays the hard safety net.

**Honest caveat:** the token budget is a **soft pacing target**, not a hard cap.
The 3 grace turns and the wrap will overshoot it modestly. For a hard dollar
guarantee, set `daily_cost_ceiling_usd` (Tier 3). (And note from Phase-5:
`estimate_cost` doesn't model prompt caching, so its figure is a *conservative
over-estimate* — safe for a ceiling, not the exact bill.)

### Tier 3 — the hard cost ceiling (already yours, now with teeth)

`daily_cost_ceiling_usd` already existed and already ends the day immediately when
crossed. Nothing about it changed *except* that Tier 1 now lets it fire mid-day.
It remains the hard `$` backstop. (`prices.json` must have an entry for an API
model or the estimate is `$0` and the ceiling can't trip — that's the existing
Phase-5 spend-safety note, unchanged.)

### Why the step cap is the linchpin

The turn cap, the cost ceiling, *and* the new token wind-down are all "check a
number between turns" guards. If the day never yields between turns, none of them
can fire. The inner-step cap is the one change that makes **all** of them real. If
you did nothing else, do Tier 1.

---

## 4. Why this is the right mechanism (and what I rejected)

- **`max_steps` is real on the pinned client.** I installed `letta-client==1.10.3`
  and confirmed `messages.create` (both streaming and non-streaming) accepts
  `max_steps: int`, and that when set it is sent in the request body (verified by a
  fake client that records the outgoing kwargs). The server already returns
  `step_count` in `usage_statistics` (your `letta_dispatcher.py` reads it), which is
  the matching evidence that Letta thinks in "steps." **No new dependency.**
- **The one thing not yet proven:** that **Letta server 0.16.7** *honors* `max_steps`
  (I can verify the client here, not your running server). I'm confident — it's been
  a stable Letta send-message parameter across many versions, and the server reports
  `step_count` — but per `AGENTS.md` §2.6 ("probe before assuming"), §8 is a 10-minute
  live probe that settles it. It is **fail-fast and safe**: if the server somehow
  rejected the field, the probe's very first arrival turn would error out
  immediately — there is no way for it to cause a runaway.
- **Alternatives I considered and did not choose:**
  - *Tool-rule / "must call a heartbeat tool every N steps."* More moving parts, more
    model-dependent, and `max_steps` already does exactly this server-side.
  - *Wall-clock or token cap enforced only between `create` calls.* That's the status
    quo — it can't fire mid-`create`, which is the whole problem.
  - *A hard token cap that kills mid-turn.* Abrupt and ungraceful; it would cut a
    being off mid-thought and mid-write. The soft wind-down + hard `$` ceiling pair is
    both safer and kinder.

---

## 5. How to configure it (schema-v2 day program)

Three optional fields are added to each being's day in `program.json`. All are
optional; existing programs keep working unchanged (defaults apply).

```jsonc
{
  "schema_version": 2,
  "timezone": "America/New_York",
  "armed": false,
  "days": {
    "<being>": {
      "enabled": true,
      "wake": "09:00",
      "model": "anthropic/claude-sonnet-4-6",
      "daily_turn_cap": 240,            // existing — hard runaway guard
      "inner_step_cap": 6,              // NEW — the heartbeat (default 6 if omitted)
      "daily_cost_ceiling_usd": 8.00,   // existing — hard $ stop (API beings)
      "daily_token_budget": 600000,     // NEW — soft wind-down target (optional)
      "places": ["Chamber","Memory","Images","Mailbox","Neighborhood"]
    }
  }
}
```

**Sensible starting points:**

- **Local being (Ollama, `$0`):** `inner_step_cap: 6`, `daily_token_budget`
  optional (e.g. ~400–800k) purely for a healthy daily rhythm; no cost ceiling
  needed. This is your zero-risk way to exercise the whole machine.
- **API being (priced):** `inner_step_cap: 6`, `daily_token_budget` set to the
  comfortable size of a day's work, **and** `daily_cost_ceiling_usd` set as the hard
  `$` backstop. Make sure `prices.json` has the model's rate (Phase-5 note).
- The two tuning knobs `WINDDOWN_FRACTION` (0.85) and `WINDDOWN_GRACE_TURNS` (3) are
  module constants in `day_runtime.py` — easy to change, and trivial to promote to
  per-program fields later if you want them per being (kept as constants for now,
  matching Phase-5 "keep a default").

---

## 6. What changed, file by file

Four source files changed; two new test files added. Full unified diffs are in
`diffs/`, and the complete modified files are in `modified/`. The diffs are small
and additive (no behavior removed); the largest is `day_runtime.py`.

### `orchestra_common.py` (+~13 lines)
- New constant `DEFAULT_INNER_STEP_CAP = 6`.
- `validate_program` now validates the two new optional fields (`inner_step_cap`
  positive int; `daily_token_budget` positive int or null) and documents them in
  the schema docstring.

### `runtime_world.py` (+~67 lines)
- New `render_winddown(place, turns_left)` — the plain wind-down card (works from
  any place; never redirects).
- The **daybook-reconcile fix** (separable — see §7): `prune()` now honors a
  being-written `DONE:` / `✓` / `[x]` convention so a *finished* open loop is no
  longer carried forward as stale work. New pure helper `_reconcile_open_loops`.

### `day_runtime.py` (+~99 lines, the heart)
- `stream_turn` / `do_turn` take `max_steps` and pass it into `messages.create`
  (omitted ⇒ exactly the old behavior).
- `consume_stream` captures `step_count` from `usage_statistics` (observability).
- `run_day` reads `inner_step_cap` + `token_budget`, bounds **every** turn (arrival,
  loop, wrap) with the cap, and runs the wind-down state machine (latch → grace
  turns → graceful end). One ledger read per loop now serves both the cost ceiling
  and the wind-down.
- `_render_turn` shows the wind-down card while winding down.
- `_status_fields` surfaces `winding_down` + `token_budget` (console).
- The dry-run printer and the `--inner-step-cap` / `--token-budget` CLI flags show
  the new settings. A new `reconcile` wrap step (separable) invites the being to
  close finished loops.

### `conductor.py` (+~3 lines)
- `_assemble_state` surfaces `inner_step_cap`, `token_budget`, and `winding_down`
  to the console state. (Metadata/counts only — same redaction floor as before.)

> The Orchestra console HTML is **not** changed here (it's a separate re-skin
> already tracked in Phase-5 §E.3). The new fields are in `state.json` ready for it.

---

## 7. The daybook-reconcile fix (separable, optional)

Phase-5 "do next" paired the step cap with a daybook fix: Day-1 left a stale
"watering still to do" open loop while recording the guide complete — a
self-contradictory handoff. Because the being's daybook tool is **append-only**, it
*can't* rescind a stale loop today.

The fix is two cheap, deterministic pieces (both included, both independent of the
cost-control core so you can land them separately):

1. `prune()` honors a **`DONE:`** convention: a being writes
   `daybook_note("Open loops", "DONE: <the loop>")`; at end-of-day, prune drops the
   matching open loop (exact match first; the forgiving substring match applies
   only when exactly ONE loop overlaps — an ambiguous marker resolves nothing
   and every loop is carried; also accepts `✓` / `[x]`) and never carries the
   `DONE:` marker forward. *(Matching tightened 2026-07-07: the original
   first-overlap-wins substring scan could silently close the WRONG loop when
   two open loops overlapped.)*
2. A new **`reconcile`** wrap step invites exactly that, right after the being looks
   at its day.

If you'd rather keep this deliverable strictly about cost control, simply don't
apply the `runtime_world.py` `prune`/helper hunk and the `reconcile` wrap-step hunk
— the cost-control work stands alone. (The cost tests don't depend on it.)

---

## 8. The one live-stack confirmation (the Gemini probe)

This is the only thing between "built" and "arm it." It confirms the server honors
`max_steps`, and doubles as the cadence read you wanted. Fully `AGENTS.md`-compliant:
disposable `hearth-probe-*`, counts/verdicts only, torn down to 0/0.

**Setup:** one disposable `hearth-probe-*` with the five runtime tools and a tiny
seeded daybook (one in-progress thread), exactly like the Phase-5 probe. Pick a cheap
capable model — **Gemini 3 Flash** is the sensible pick.

**Run a one-day probe with a deliberately small budget**, e.g.
`inner_step_cap: 4`, `daily_turn_cap: 12`, `daily_token_budget` set low enough to
trip wind-down within a few turns, and (if priced) a small `daily_cost_ceiling_usd`.

**What to check (verdicts only):**
1. **Heartbeat works:** the ledger shows **several runner turns**, not one — i.e.
   `by_kind` has multiple loop turns, and `step_count` per turn is **≤ the cap**.
   (Phase-5's tell was the day collapsing into one turn; this should not recur.)
2. **Wind-down fires gracefully:** the runlog shows a `wind-down:` line, the being
   gets the wind-down card, and the day ends `ended_by="token_budget"` with the
   **wrap completed** (an archive file written) — not a hard cut.
3. **Hard stops still work mid-day:** with a tiny cost ceiling, the day ends
   `ended_by="cost_ceiling"` *between* turns (not after the whole day).
4. **No regressions:** no stall, no loop, no streaming/tool errors; daybook
   reads/writes in-turn; the handoff is clean (no stale closed loop if you also
   applied §7).

**Fail-fast safety:** if the server somehow rejected `max_steps`, the probe's first
arrival turn errors immediately and the child exits — there is no runaway path. So
this probe is safe to run even though it's the thing confirming the lever.

> Alternatively (your call), skip the probe and confirm all four points **live during
> the first resident's first supervised day** — but a 10-minute throwaway probe is the
> lower-risk order, and it's the same check.

---

## 9. Test status

All offline suites pass (run from `scripts/`, no Letta, no real beings, no real
`/mnt/vault` — the new suites redirect every control-plane path to a tempdir):

```
test_runtime_world.py        6/6
test_day_runtime.py          9/9
test_conductor.py           22/22
test_orchestra_caps.py      18/18   (NEW)
test_daybook_reconcile.py    8/8    (NEW)
                            -----
                            63/63
```

`test_orchestra_caps.py` proves the behavior end-to-end with a fake Letta client
that records outgoing calls: schema validation; `_day_from_json` mapping;
`max_steps` actually reaching `messages.create` on **every** turn of a full day
(arrival + loop + 8 wrap steps); `step_count` capture; the token-budget day ending
`ended_by="token_budget"` well before the turn cap **and** archiving cleanly; and
the hard cost ceiling tripping right after arrival. `test_daybook_reconcile.py`
proves the `DONE:` convention end-to-end through `prune`.

---

## 10. Deferred / out of scope (unchanged from Phase-5)

- **Per-profile / multi-model autonomous days** — building blocks exist; integration
  + console re-skin deferred (design-with-resident).
- **`WINDDOWN_FRACTION` / grace as per-being fields** — kept as constants for now.
- **Carry-forward engineering already tracked (Phase-5 §E):** the `server.py`
  cross-process lease (so a Lounge turn and an autonomous day on the same being are
  mutually excluded across processes), the `hearth-conductor.service` ExecStart fix
  (still references the retired `day_runner`), and the Orchestra console re-skin. None
  of these are touched here and none block this change.
  > RESOLVED [2026-06-26]: the `hearth-conductor.service` ExecStart fix has landed —
  > installed unit + repo copy both ExecStart `.../scripts/conductor.py`; `day_runner.py` no longer exists.

---

## 11. Two ways to land it

### Option A — hand the prompt in §12 to Claude Code (recommended)
Grant's normal path. Claude Code applies the diffs in the real repo, shows each
diff first (per `AGENTS.md` §2.7), and runs the suites. Repo wins if anything has
drifted since this doc.

### Option B — drop in the finished files
`modified/` holds the four complete files. **Caution:** these were edited against
the repo snapshot of **2026-06-14**; if `scripts/` has changed since, prefer Option A
(surgical diffs) over overwriting. The diffs in `diffs/` show exactly what changed.

Either way: this is **one logical change** (the cost/control brakes) plus **one
clearly-separable optional change** (the daybook reconcile). They can land in two
commits, e.g.:
- `Orchestra: inner-step cap + graceful token wind-down (mid-day brakes regain teeth)`
- `Orchestra: daybook reconcile — close finished open loops at wrap`

---

## 12. Claude Code prompt (paste-ready)

> Copy everything in the block below to Claude Code, run from the repo root.

```
Read AGENTS.md §2 first; this change stays inside that floor (counts/labels only,
streaming preserved, no new dependencies, diff-first, one logical change at a time).
Context: docs/design/ORCHESTRA_PHASE5_FINDINGS_AND_DECISIONS.md §C/§D — a capable
model collapses the whole autonomous day into one runner turn, so run_day's guards
(HALT/stop/pause/turn-cap/cost-ceiling) only fire between runner turns and never get
one. The decided fix is an inner-step cap (a heartbeat) plus a graceful token-budget
wind-down. Implement it as TWO separable commits. Show me each diff before applying,
and run the offline suites after each commit.

I have a reference implementation with full unified diffs and complete modified files
(scripts/day_runtime.py, scripts/orchestra_common.py, scripts/runtime_world.py,
scripts/conductor.py) plus two new test files (scripts/test_orchestra_caps.py,
scripts/test_daybook_reconcile.py). Apply the changes to the CURRENT repo files
(reconcile against any drift; the repo wins).

COMMIT 1 — "Orchestra: inner-step cap + graceful token wind-down":
1) orchestra_common.py:
   - Add DEFAULT_INNER_STEP_CAP = 6 near DEFAULT_DAILY_TURN_CAP.
   - In validate_program, after the daily_turn_cap check, validate two new OPTIONAL
     day fields: inner_step_cap (positive int) and daily_token_budget (positive int
     or null). Update the schema docstring.
2) day_runtime.py:
   - Add module constants: DEFAULT_INNER_STEP_CAP = oc.DEFAULT_INNER_STEP_CAP,
     WINDDOWN_FRACTION = 0.85, WINDDOWN_GRACE_TURNS = 3.
   - consume_stream: add "step_count": getattr(ev,"step_count",None) to the usage dict.
   - stream_turn(... , *, max_steps=None): build the create kwargs and add
     kwargs["max_steps"] = int(max_steps) only when max_steps is not None; otherwise
     identical to today (omit the field). Pass through from do_turn(..., max_steps=None)
     and run_wrap(..., max_steps=None).
   - run_day: read inner_step_cap and token_budget from the day dict; pass
     max_steps=inner_step_cap to the arrival do_turn, the loop do_turn, and run_wrap.
     Add winding_down/winddown_turns_left state. In the loop, do ONE ledger read
     (led_now) serving both the existing cost-ceiling check and a new soft wind-down:
     when token_budget and tokens_today >= WINDDOWN_FRACTION*token_budget, latch
     winding_down=True, set grace turns, runlog it; while winding_down, decrement and
     break with ended_by="token_budget" when grace hits 0. Render the wind-down card
     while winding down. Surface winding_down + token_budget via _status_fields (add
     those optional params) on the per-turn, lease-busy, and final publishes.
   - _print_dry_run + the --inner-step-cap/--token-budget CLI flags + _day_from_json:
     map/print inner_step_cap (default DEFAULT_INNER_STEP_CAP) and daily_token_budget.
3) runtime_world.py: add render_winddown(place, turns_left) — a plain wind-down card.
4) conductor.py: in _assemble_state beings_out, add inner_step_cap
   (day.get("inner_step_cap", oc.DEFAULT_INNER_STEP_CAP)), token_budget
   (day.get("daily_token_budget")), and winding_down (scp.get("winding_down", False)).
5) Add scripts/test_orchestra_caps.py (provided). Run all suites; expect green.

COMMIT 2 — "Orchestra: daybook reconcile — close finished open loops at wrap":
6) runtime_world.py: add the _DONE_RE regex + _strip_bullet/_norm_loop/
   _reconcile_open_loops helpers, and in prune() replace the raw open-loop
   carry-forward with items = _reconcile_open_loops(open_loops[1]).
7) day_runtime.py: insert a "reconcile" step into WRAP_STEPS right after "surface"
   (invite: daybook_note("Open loops","DONE: <the loop>")).
8) Add scripts/test_daybook_reconcile.py (provided). Run all suites; expect green.

Do NOT change the Orchestra console HTML, server.py, or hearth-conductor.service in
this work (those are separately tracked). After both commits, summarize the new
ended_by values (token_budget) and the new program.json fields for me in plain
language.
```

---

## 13. Appendix — quick reference

**New `ended_by` value:** `token_budget` (graceful — runs the wrap, archives).
Existing values unchanged: `ended_by_being`, `turn_cap`, `cost_ceiling`, `halted`
(hard — no wrap), `stopped`, `lease_busy`, `error`, plus the gate results.

**Wind-down trace (defaults: 85% threshold, 3 grace turns):** once tokens cross
~85% of `daily_token_budget`, the being gets the wind-down card and takes 3 more
turns, then the runner runs the 8-step wrap and ends `token_budget`. In the test
(budget 120k, 50k/turn) the day ended at turn 5 and wrote exactly one archive file.

**Files in this package:**
- `modified/` — the four complete changed source files (drop-in reference).
- `new_tests/` — the two new offline test files.
- `diffs/` — unified diffs vs. the 2026-06-14 repo snapshot.
- this doc — design, configuration, the live probe, and the Claude Code prompt.
