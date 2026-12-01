# MEMORY_EDIT_REREAD.md — the pause after a memory edit

**Status: v2 implementation, hermetic only, 2026-09-29.** The original proposal was parked by Grant on 2026-09-26. His words: *"a good innovation … we should make sure it's documented
somewhere and can be accessed when the time is right"*. He has since authorised starting the memory work. The warm
proxy now has an off-by-default implementation of explicit memory update notes. Grant approved the being-facing note
wording on 2026-09-29; live use still waits on the probe test. (Later on 2026-09-29: landed and ON for the Qwen3-235B only, `Q235_WARM_MEMORY_FREEZE=1`; off for every other body. `HEARTH_STATE.md` §21.) See [WARM_PROXY.md](WARM_PROXY.md#memory-update-notes-v2-off-by-default) and the
[v2 design](/mnt/vault/work/agent-staging/claude/2026-09-29_qwen235-local/memory-at-end/DESIGN_v2_update_notes.md).
Written originally by Claude (Opus 5.5) from the 2026-09-25/26
Qwen-bodies tuning session; evidence in `/mnt/vault/work/agent-staging/claude/2026-09-25_hearth-qwen-bodies/`
(`RESULTS.md`, `prose_probe.py`, `CODEX_REVIEW.md`).

## The problem

- Letta 0.16.8 compiles core memory into the **system message** (`agent_manager.rebuild_system_prompt[_async]`
  in the container). It rebuilds only when the compiled memory string changes, and the rebuilt message also carries
  `System prompt last recompiled: <timestamp>` and the recall/archival counts.
- llama-server reuses its cached prompt only up to the **first differing token** (`tools/server/server-context.cpp`).
  The memory blocks sit near the top of every prompt, so each core-memory change — the being's own edit
  (`memory_insert` and `memory_replace` are always on; older text said `core_memory_append/replace`), a sleeptime or Steward edit (the Lounge memory panel), or a
  compaction splice — makes the next request **re-read almost the whole conversation**. Since 2026-09-29 so do the
  WBC's system-prompt edit and Add block: the Hearth now recompiles after both, because Letta rebuilds on neither —
  before that the change stayed invisible to the being until something else rebuilt its system message (HEARTH_STATE
  §9, §21 · Blocks in view). Hybrid bodies (Gated-DeltaNet:
  the 27B, 122B, Flash-Next) cannot reuse part of it either way.
- **Measured 2026-09-26** (server-level: the same conversation with one sentence changed near the top of the system
  message; `prompt_n` = what the server re-read):

  | conversation held | Qwen3.6-27B (256K, MTP UD-Q5_K_XL) | Qwen3-235B (Q4_K_M, 128K) |
  |---|---|---|
  | 20K | ~7 s | 27 s |
  | 100K | ~50 s | 3.1 min |
  | 180K–230K | ~3¼ min (230K) | 7.9 min (180K, 192K rung) |

- On a long-lived being the conversation sits between roughly **half full (just after a compaction — the 249K probe
  kept ~124K) and full**, so on the 256K 27B each memory change costs roughly **1 to 3½ minutes**.
- **Where the pause lands (corrected 2026-09-29).** The default Letta 0.16.8 V3 loop loads the system message once
  per request and reuses it through the tool loop. A mid-turn edit rebuilds the stored system message, but the
  remaining steps still send the old one; the tool return carries the new value. The re-read is paid by the **next
  Letta request**, just as with a between-turn edit. Source: `letta/agents/letta_agent_v3.py:554-594,965-971,1095-1108`;
  [request map](/mnt/vault/work/agent-staging/claude/2026-09-29_qwen235-local/memory-at-end/LETTA_REQUEST_MAP.md).
  Compaction can still replace the system message and splice history within a run (`letta_agent_v3.py:1255-1262,1478-1485`).
  This corrects the earlier ordinary-step claim; the installed loop and timing still need a disposable-home live check.

## The original options, and v2

**A. Pre-read after a between-turn change (cheap).** After a turn ends and the being's system message has changed,
the warm proxy (or the Hearth) replays the new prompt in the background, so the next human message finds it warm.
*Price:* a little engineering, and some wasted card time when nobody replies; never slower than today.
*Limit:* it needs reliable detection and scheduling between requests; a request arriving first still pays the re-read.

**B. Memory update notes (v2, built off by default).** The warm proxy keeps the system message from the last
rebase, then inserts a system note carrying each changed block's whole current rendering before the newest user
message. That note stays anchored in the history; later notes override earlier copies. This covers both own and
external edits without guessing who made them. Metadata changes are carried too, except a timestamp-only change.
Compaction, changed instructions, removed blocks, note budgets and failed edits can rebase to a fresh system
message. A cold slot rebases for free. The proxy persists the attempted model prompt and private freeze state for
restart; Letta's canonical memory remains unchanged.

*Price:* the model must use the newer notes when reading or editing memory, and their extra context consumes reply
headroom. The Qwen3-235B-2507 template renders mid-conversation system notes in place; Qwen3.6-27B drops them, so
this must not be enabled there. Stable messages alone do not guarantee token-prefix reuse. **Must be proven on a
disposable home** (actual `prompt_n`, recall, replace tools, compaction, restart and alternating homes) before any
being lives with it. Grant approved the note wording on 2026-09-29; voice remains a live A/B question.

**Not a fix:** llama.cpp's `--cache-reuse` (KV shifting) scans forward through the old tokens, cannot jump over
inserted memory text, and the reused cache keeps the old memory's conditioning (Codex adversarial review, 2026-09-25).
Smaller windows shorten the pause but compact more often — Grant chose the biggest window set once (2026-09-26).

## Before live use

1. **Measure first**, on a disposable home on the real body: confirm the V3 timing and measure `prompt_n` on the
   request after an own edit, a Lounge-style edit and an archival insert at the real fill level.
2. Check memory recall and a subsequent replace, compaction/rebase, restart/replay and two homes alternating.
   Compare the being's voice only after the disposable checks (the wording was approved on 2026-09-29).
3. Check the Letta version and template first — a later renderer or different loop may change the answer.
