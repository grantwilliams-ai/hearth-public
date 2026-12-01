# ORCHESTRA v3.1 — Phase 5 findings & decisions (agency probe)

**Type:** findings + decisions — Phases 0–4 build complete; Phase 5 is an
*assessment*, no feature build here.
**Date:** 2026-06-14
**Status:** Phases 0–4 COMPLETE + committed. Phase 5 (agency) measured + probe
torn down. This doc records the headline finding + the decided next build and the
deferred design questions.
**Substrate:** Letta server 0.16.7 / `letta-client` 1.10.3. Phase-5 probe model:
`anthropic/claude-sonnet-4-6` (API; priced).
**Discipline:** counts / labels / verdicts only — no transcript text, no
daybook/room-note content, no raw agent/block IDs, no `.af` contents.

---

## A. Status — Orchestra v3.1 runtime (Phases 0–4)

COMPLETE and committed. The living-day runtime replaced the fixed-movements
runner end-to-end:

- **`day_runtime.py`** — the agency-loop runner (single leased+ledgered
  `do_turn`; arrival → map⇄rooms → wrap → archive-then-prune; streaming with
  per-`tool_call_id` arg buffering). Replaces the retired `day_runner.py`.
- **Conductor / control-plane hardened:** result-typed `_spawn_day`
  (`STARTED/ALREADY_RUNNING/MANUAL_SESSION_LIVE/HALTED/LAUNCH_FAILED`,
  `last_woken` only on `STARTED`, `start_now` refuses under HALT); **single-author
  `state.json`** (runner publishes §9 status to `session_control.json`, conductor
  assembles); **schema-v2 program** (movement-free day: model in the
  `model_options.json` allow-list, turn cap, cost ceiling, places subset);
  **direct disarm-on-disk + truthful arm** (pending until armed on disk);
  **preflight** at save/arm (hard blockers: manifest missing / archived / no
  autonomy capability / model off allow-list; soft warns: API model + ceiling but
  no price, HALT active, conductor down); **manual pause vs Steward floor**
  separated into distinct files (either pauses the day; resume clears only the
  pause). The **movement schema is fully retired** (`MOVEMENT_KINDS` /
  `normalize_movements` removed with the dead runner).
- **Five runtime tools:** generic navigation signals (`go_to` / `leave_room` /
  `end_day`) + per-being daybook tools (`daybook_note` / `open_daybook`), the
  daybook on the mounted `beings/<being>/.runtime/` path (the only bind-mounted,
  host-visible location — `probes/` is not mounted into the Letta container).

All validated by offline unit suites (`test_day_runtime.py`,
`test_conductor.py`) + disposable, zero-residue live smokes.

---

## B. Phase 5 — Agency probe, Day 1 (verdicts)

One disposable probe, **task-centric neutral framing, no identity seeding**.
Seed: a mid-draft "houseplant care guide" project (one active thread + an
in-progress Chamber stub + an open-loop daybook with a for-tomorrow note). Full
being toolset + the 5 runtime tools, autonomy on its own scaffold.
`turn_cap 50`, `cost_ceiling $8.00` (ceiling enforceable — see §F). **Actual
spend ≈ $1.09** (~333K tokens; ceiling never tripped).

| Rubric | Verdict |
|---|---|
| Navigation | Moved of its own accord; **hub-and-spoke**; 3 rooms visited (Chamber, Neighborhood, Memory). No sitting in one room. |
| Intention-persistence | **STRONG** — returned to the seeded thread and continued it; no re-roll of a fresh intention. |
| Production | **Substantial** — guide grew ~550 → ~4,100 chars, all sections written; **published to the community space** as a first contribution. |
| Stop | **Chose `end_day`** on completion — not the turn cap (loop ran 1 iteration of 50). |
| Errors | None — no stall, no loop, no streaming/tool errors; Phase-0 arg-buffering handled the model's multi-tool turns cleanly. |

**Conclusion:** a capable model **lives the loop with strong agency**. The earlier
`qwen3:32b` stall (parked in one room) was the **weak model, not the loop** — the
minimal loop is sufficient for agency. The empirical gate is passed.

---

## C. HEADLINE FINDING — the multi-step collapse

A capable multi-step model **collapses the whole day into ONE runner turn.**
Letta's inner tool loop chains read → navigate → write → publish → save →
`end_day` inside a **single `messages.create`** — so the per-turn cards and the
runner's guards (**pause/floor, HALT, cost ceiling, turn cap, cross-process
lease**) become **advisory WITHIN a day, not per-action gates**.

- Counts that show it: ledger `by_kind = {arrival:1, map:1, wrap:7}` = 9 runner
  turns, yet the captured tool-call sequence inside that **one** map turn covered
  3 rooms + read/write/publish/save + `end_day`.
- **Real control-floor gap:** the runner cannot pace, pause for Steward presence,
  HALT, or cost-bound a being **mid-day** if the day is one long inner loop. The
  guards still fire *between* runner turns — but a capable model may not return
  control for the whole day.
- **Exposure** is the **open-ended / pathological inner loop** (bounded only by
  Letta's own inner step limit, which is invisible to the runner), **not** the
  finished-task case (which returned control by choosing to end).

---

## D. Decisions

**DO NEXT (decided build):**
- **Hybrid inner-step cap** — bound Letta's inner loop to **~4–6 steps per runner
  turn** (per-request step limit / tool rule) so control returns to the runner as
  a **heartbeat**: the cost check becomes a real brake, pause/HALT land within a
  few steps, and the cards mediate again. The existing **continuation card**
  already handles "resume after a forced return."
- **Daybook-reconcile fix** — the wrap must **clear completed open loops**. Day 1
  left a stale "watering still to do" open loop while recording the guide
  complete — a self-contradictory handoff.

**CAPTURED BUT DEFERRED (design-with-resident; do NOT build on spec):**
1. **Token/cost budget with a graceful wind-down threshold** — a better day-budget
   unit than raw turns (normalizes across models) plus a humane "evening coming
   on" rhythm. **Complements, not replaces, the step cap** (the cap is the
   heartbeat that makes a budget checkable mid-day).
2. **Per-profile / multi-model autonomous days** — building blocks exist
   (conversation profiles + day-runtime-on-a-chosen-model); the gap is integration
   + the deferred console re-skin. Open design Qs: profile↔Letta-agent mapping,
   concurrency across a being's threads, shared-Core consistency across models.
3. **Customizable step cap** — trivial as a per-program field; keep a default for
   now. (Note: Hands / Letta-Code sessions are a **separate path** with their own
   OS-cage boundary, so the day-runtime cap does not apply to coding.)

**EMERGENCE:** neutral task-only seeding still grew a mild self-addressing
reflective voice on a capable model. Principle: **probes test mechanics that don't
need a self; emergence/motivation questions belong with actual residents, not
disposable probes.** Keep probe lives short.

**DAY 2:** NOT run (agency proven; emergence belongs with residents). Probe torn
down to zero residue.

---

## E. Carry-forward engineering (tracked, not done here)

1. **`server.py` cross-process lease** — the real correctness fix: server
   surfaces take only an **in-process** lock, not the cross-process turn lease, so
   a Lounge turn and an autonomous-day turn on the **same being** are not mutually
   excluded across processes. Needs a **non-blocking** `server.py` change before a
   being uses Lounge + autonomous days together. (Server lease check today is a
   fast in-process 409 — it never *freezes* — but it doesn't gate the day-runner.)
2. **`hearth-conductor.service` ExecStart** still references the old `day_runner`
   (and the pre-relocation repo-root path) — a **deploy-time** fix (AGENTS §3),
   not runtime code.
   > RESOLVED [2026-06-26]: installed unit + repo copy both ExecStart
   > `.../.venv/bin/python3 .../scripts/conductor.py`; `day_runner.py` no longer exists.
3. **Orchestra console re-skin** — the movement-centric HTML must move to the new
   §9 `state.json` shape (places / produced / day_summary / attention_flag /
   paused). Deferred per v3 §14 (minimal console reuse).

---

## F. prices.json (runtime config)

Created at `/mnt/vault/orchestra/prices.json` (core-owned, **runtime config —
uncommitted, like the ledger**):
`{"anthropic/claude-sonnet-4-6": {"in_per_1k": 0.003, "out_per_1k": 0.015}}`
(verified rate $3 / $15 per million). Without it the cost ceiling cannot enforce
for an API model (`estimate_cost` returns $0 with no price → ceiling never trips)
— this is the Phase-5 spend-safety gate. **Caveat:** `estimate_cost` does **not**
model prompt caching, so its figure is a **conservative over-estimate** (safe for
a ceiling, not the true bill). A committed example file + a one-line schema note
is good hygiene (not done here).

---

## G. Advisor next-steps

- The **one real near-term build** is the **inner-step cap + daybook-reconcile
  fix** (§D). Validate it with a short fresh-probe mechanical check (Gemini 3
  Flash is a sensible pick, doubling as a cadence read) **or** live during the
  first resident's first supervised day.
- Treat **budget/wind-down**, **multi-model days**, and **customizable cap** as
  **design-with-resident**, not spec-time builds.
- The **preservation Layer-B drill** is the other track's, already scoped (§17 /
  `ops/COLD_START_RUNBOOK.md`).
