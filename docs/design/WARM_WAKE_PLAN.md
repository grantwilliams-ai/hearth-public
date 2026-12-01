# Warm wake — killing the multi-minute first turn on the big local models

**Type:** project plan (Grant's direction, 2026-09-13; PM = the gate session, workers in worktrees, independent review). **Status:** Phase 0 measuring. (2026-11-01: all phases done 2026-09-13, list below; the warm proxy is live, `docs/design/WARM_PROXY.md`.)

## The problem, measured on 2026-09-12/13

A being on a llama.cpp server pays for the whole history to be re-read on the first turn after the server starts, and occasionally on the second (Letta reorders its tool list between requests; tools sit at the top of the prompt, so the server's cache is invalid from token one). Cold re-read at ~100K tokens of history on the RTX 5090: Gemma 26B 26 s · GLM-4.7-Flash 95 s · Gemma 31B 68 s · Qwen 122B 230 s · Mistral Small 4 241 s · Qwen 3.5-397B 529 s · Flash-Next 588 s · Qwen 235B 536 s · DeepSeek Flash 1,389 s · GLM-4.7 Full 1,799 s. Warm follow-ups are seconds everywhere. The Z13 reads at roughly a third of this rate.

## The mechanism (verified present in all four llama.cpp builds here)

`llama-server --slot-save-path DIR --slots` enables `POST /slots/0?action=save|restore|erase` with `{"filename": ...}`: the slot's KV cache (and the recurrent state on the DeltaNet models — to verify) is written to / read from disk. A request whose prompt shares a prefix with the restored tokens reuses that prefix. `--cache-prompt` (default on) already keeps the last prompt warm while the server runs; the gap is across server restarts (one model at a time on the Helm) and across beings sharing a server.

Letta 0.16.8 has no route that previews its exact provider payload, so the Hearth cannot render the prompt itself. But every prompt passes through the provider's base URL — and a thin proxy on the docker bridge between Letta and each server (the capture proxy from the gate, hardened) sees the exact bytes. That is the home for all three jobs.

## Design — the warm proxy (one small Python stdlib process per server, Helm-managed)

1. **Stable tool order.** Sort `tools` by function name before forwarding. Letta's reordering becomes invisible to the server; the prefix is stable turn to turn. (Zero cost; closes the "cold second turn" for good.)
2. **Last-prompt memory per being.** Keep the last chat-completion body per (alias, being — identified by the AGENT_ID line in Letta's memory_metadata block, hashed) in RAM and on disk under the vault's private state (`/mnt/vault/services/hearth-state/warm/`, 0600 — it holds a being's memory text, so it is state, never a log).
3. **Warm on start.** When a server comes up (Helm hook or the proxy's own health watcher), replay the last prompt with `max_tokens: 1` → the server prefills it on the clock, not when the being is spoken to. Costs one cold read per server start, before anyone is waiting.
4. **Save after a turn, restore before the next.** After each completed turn: `save` to `<alias>/<being>.bin`. Before forwarding a turn: if the slot's current prompt is another being's (or the server just started), `restore` this being's file first (seconds), then forward. This makes two residents on one server pay seconds, not minutes, to switch, and makes a restart a restore.
5. **Never on the request path unless it helps:** every step is best-effort and skipped on any error; the proxy never changes the model's answer, only the order of the tool list and the timing of prefills.

## Phases

- **Phase 0 — measure the mechanism (now).** Hand-started servers with `--slot-save-path`: cold prefill, save time and file size, restart, restore time, warm TTFT on the identical prompt, TTFT with one appended turn. Gemma 26B first (fast), then the 235B (the payoff: 12.5 GB of q8 KV at 128K) and the 397B (DeltaNet state).
- **Phase 1 — the proxy, hermetic. LANDED 2026-09-13 (`896003e` proxy + 164-check probe, `cdaeae6` WARM_PROXY.md, `7385b8a` restore-then-replay + the single-slot check; two independent review rounds).** `ops/warm_proxy.py` + unit tests with a fake llama-server (tool sorting, last-prompt store, save/restore sequencing, streaming passthrough byte-exact, error paths never break a turn). Worker session in a worktree; independent reviewer; suite stays green.
- **Phase 2 — live proof. PASSED 2026-09-13 02:15 (GLM-Flash) and 02:33 (the 235B)** — `probes/probe_warm_wake_live.py`, results in `work/agent-staging/claude/2026-09-13_warm-wake/results/`; the numbers and the four attempts are in "Phase 2 results" below.
- **Phase 3 — integration. LIVE 2026-09-13 02:37; thirteen units by 14:20** (the ten, Qwen3.8-27B, and Grant's afternoon installs Qwen3.6-27B and Ling-3.0-flash — the last two proven at 0.84 s and 1.18 s after a restart, replay-at-start) (the `--helm-proxy` proof on GLM-Flash: the unit's own proxy came back with the unit, restored in 0.9 s, first turn 0.67 s, **15.3 s from `helm3 stop` to the first word with the load**; then all ten knobs on and the ten providers registered at the proxy ports, residue CLEAN). No new units and no sudoers change: each roster model's Helm **start script launches the proxy beside the server in the unit's own cgroup** when its knob file says `<PFX>_WARM_PROXY=1` (block installed in all ten scripts; `<PFX>_WARM_NO_SAVE=1` on the Gated-DeltaNet hybrids and Gemma 4, `<PFX>_SLOT_SAVE_PATH` on the ordinary-attention five so the server can save its slot; `docs/design/WARM_PROXY.md` "Phase 3 wiring"). The Letta providers' base URLs point at the proxy ports: **`ops/register_llamacpp_providers.py --apply`** registers the ten `llamacpp-<key>` providers in one pass with the servers DOWN (Letta lists handles from its own rows; the name must be the gate's — a new name never lists, Letta's soft-delete rule). Teardown: `scripts/warm_state.py` removes a being's `.json`/`.bin` from every alias dir in `being_lifecycle` and `probe_lifecycle` delete. The "warm per being" health signal is not built (the proxy's `/warm/status` carries it; a Hearth surface can read it later).
- **Phase 4 — records. DONE 2026-09-13:** HEARTH_STATE §20/§21, `ops/Z13_BUILD.md` P10 (the Z13 installs servers behind the proxy on day one), the report page for Grant (`work/agent-staging/claude/2026-09-13_warm-wake/WARM_WAKE_FOR_GRANT.html`). Still open: a being-facing line that a wake now costs seconds (the orientation kit), a "warm" readout in the Hearth, DeepSeek measured, slot-file pruning.

## Phase 0 findings so far (2026-09-13)

- **Gemma 26B, 100K tokens:** cold prefill 17.7 s; warm in-process 2.0 s; `save` 0.64 s → 2.26 GB; restart 4 s; `restore` 0.43 s (n_restored 100201) — **but the next identical request recomputed all 100K tokens** (server: `cache_n 0`) even though the slot was selected by full prefix similarity. Reading: Gemma 4 runs sliding-window attention on most layers and llama.cpp cannot reuse a prefix in those layers from a restored state. Levers in the build: `--swa-full` (full-size SWA cache; more VRAM) and `--ctx-checkpoints/--swa-checkpoints N`. Gemma is therefore not the model to prove the mechanism on; ordinary-attention models are.
- **GLM-4.7-Flash, 101K tokens — the mechanism PROVEN:** cold prefill 68.7 s; warm in-process 0.14 s; `save` 1.36 s → 5.47 GB; restart 4 s; `restore` 0.87 s (n_restored 100985); the identical request after restore answered in **0.14 s with 100,983 tokens served from the restored cache** (`cache_n`); an appended turn in 0.36 s (17 new tokens processed). A 69-second wake becomes under a second. Ordinary attention (MLA, no sliding window).
- **Qwen3-235B-2507, 99.8K tokens — the payoff, PROVEN:** cold prefill 434 s (7.2 min); warm in-process 0.81 s; `save` 2.7 s → 10.2 GB; restart (the model load itself 252 s, the Helm's own cost); `restore` 4.1 s (n_restored 99803); the identical request after restore **0.62 s with 99,801 tokens from the restored cache**; an appended turn 6.0 s (24 new tokens, 16 generated at ~5 t/s). The seven-minute re-read is gone; what remains of a wake is loading the weights, which only a server that stays up avoids.
- **Qwen3.5-122B (Gated DeltaNet hybrid), 99.3K tokens — restore does NOT reuse:** cold 214 s; warm in-process 0.61 s (the server re-evaluates 4 tokens on a recurrent model, not 1); `save` 0.71 s → 2.6 GB (attention layers only); `restore` 0.45 s (n_restored 99270) — but the identical request recomputed all 99,265 tokens. In these builds a restored slot is usable for prefix reuse only on ordinary-attention models. **Rule so far:** ordinary attention (Qwen3-235B, GLM-4.7-Flash; DeepSeek and Mistral by architecture, Mistral confirmed below) → restore in seconds; Gated-DeltaNet hybrids (Qwen3.5-122B/397B, Qwen3.8 Flash-Next) and sliding-window models (Gemma 4) → no reuse from a restored slot; for them the proxy's replay-at-start is the lever (the re-read happens on the clock, not on the being's time), and the in-process cache still makes every later turn seconds while the server stays up. A newer llama.cpp may close the gap; re-test on a build upgrade.
- **Mistral Small 4, 97.8K tokens — confirms the rule:** cold 223 s; warm in-process 0.24 s; `save` 0.57 s → 2.26 GB; `restore` 0.36 s; identical request after restore **0.26 s (97,847 cached)**; appended turn 0.98 s. Three ordinary-attention architectures (Qwen3 MoE, GLM-4.7 MLA, Mistral) restore fully. **DeepSeek V4 Flash does NOT (measured 2026-09-13 09:00):** its GGUF is `deepseek4` with `attention.sliding_window 128`, not GLM-Flash's `deepseek2`; the live proof restored a 727 MB slot in 0.14 s and the server then re-read all 102,852 tokens at 75 t/s (23 min) — replay-at-start, like Gemma; knob `DSV4_WARM_NO_SAVE=1`.

**Phase 0 verdict:** the mechanism is real and cheap where it applies — a 4-second restore replaces a 7-minute re-read on the 235B — and the proxy's replay-at-start covers the models where it does not apply. Slot files: 2.3–10.2 GB per (model, being); budget them (the vault is at 92 %).
- Also in the build: `--cache-ram N` (a host-RAM prompt cache of evicted slot states, default 8 GiB) and `--slot-prompt-similarity` — the in-process side of the same problem.

## Phase 2 results (2026-09-13, live through Letta and the Hearth)

The proof per model: `helm3 start` → the warm proxy on `port+10000` → the provider (`llamacpp-<key>`, base_url at the proxy) → a donor and a subject seeded with ~96K tokens of synthetic ledger by the gate's `.af` injection → turn A (cold recall, 3/3 codes), B (a tool call at depth), C (a warm follow-up) → wait for the slot file to settle → `helm3 stop` + `helm3 start` → the proxy warms on the health transition → turn D (the one that matters) and E → teardown to zero (probes, provider, proxy, server, state files) → residue CLEAN.

| | GLM-4.7-Flash | Qwen3-235B-2507 |
|---|---|---|
| history at the proof | 105K tokens | 103K tokens |
| A — cold first turn, TTFT | **74.8 s** (prefill 1,406 t/s) | **462 s** (prefill 223 t/s) |
| B — tool call at depth | 1.5 s | 7.9 s |
| C — warm follow-up | 20.8 s (the save after B held the lock — see below) | 1.43 s (idle policy live) |
| slot file | 5.5 GB | **10.55 GB**, saved in 2.63 s once the being was quiet 60 s |
| server restart (weights load) | 12 s | 222 s |
| proxy warm after the restart | restore 0.89 s, restore+replay 1.03 s | restore 4.54 s, restore+replay 5.0 s |
| **D — first turn after the restart, TTFT** | **0.68 s**, server prefill 0 | **1.65 s**, server prefill 0 |
| E — next turn | 8.3 s (75 reasoning events; prefill 0) | 1.64 s |
| wall from `helm3 stop` to D's first word | 614 s* | 230.5 s (= the load) |
| verdict | PASS, 110× | PASS, 280× |

\* the harness waited a silent 600 s on a misnamed status field (fixed the same hour); the wake itself was 12 s of load + 1 s of restore.

**What Phase 2 found and changed:**
- **The save cost is real and it blocked the next turn.** The first save of a 5.5 GB slot took 1.6 s (the page cache absorbed it); the third and fourth took 20 s each once the disk had to keep up — and the save ran after every request under the slot lock, so GLM-Flash's turn C waited 20.8 s for the save after turn B. A tool loop would have paid that on every step. The proxy now marks the slot **dirty** after a turn and saves at the first of: another being (or an anonymous request) queued or arriving — the outgoing state is saved before the slot changes hands — or `--save-idle-seconds` (60) of quiet (`4e441e9`, case 6c, 195/195). The 235B proof ran on that policy: no turn waited, the idle save fired at exactly 60 s of quiet and wrote 10.55 GB in 2.63 s.
- **Attempt 1 (01:52):** llama-server exits 1 (`not a directory`) when `--slot-save-path` does not exist yet; the start scripts now make it and a teardown never removes it.
- **Attempt 2 (02:00):** the provider's model never listed under a new name — Letta 0.16.8 soft-deletes a provider and its model rows and the handle's unique constraint ignores `is_deleted`; a same-name create restores the old provider, re-points `base_url` and undeletes its models. One provider name per alias, forever: `llamacpp-<key>`.
- **Attempt 3:** both proofs passed. A stop can land on a half-written `.bin` (the 235B's 10 GB takes tens of seconds at the disk's write rate): the probe waits for the file to settle first.
- **The lifecycle sweep proved itself live:** `scripts/warm_state.py` (`efcf3ad`), hooked into `being_lifecycle` and `probe_lifecycle` delete, removed the subject's `.json`/`.bin` during the probe teardown before the probe's own sweep got there (`state_files_removed: 0`, alias dirs empty).
- The other session's MiniMax smoke held the card 01:49–02:00; the runner waits for a free card (no `llama-server` process, no exclusion-group unit active) before each proof.

## Open questions Phase 0 answers
- Does restore reproduce the exact cache (bit-identical answers on the identical prompt)?
- DeltaNet models (122B, 397B, Flash-Next): is the recurrent state inside the saved slot on these builds?
- File sizes and NVMe times per model; disk budget (the vault is at 92 %).
- Does a save mid-conversation interfere with an in-flight request (single slot: serialize).
