# Orchestra price table — `prices.json`

**Type:** reproducible record of the runtime cost-estimation config.
**Verified:** 2026-10-08 — the OpenRouter allow-list re-derived by a
forced-routing probe (21 providers, none training — see the routing rule
below), the seven rows adopted that day priced at the worst ALLOWED server of
each route, and every existing row re-checked against its provider's own list
price and that allow-list. Prior passes: 2026-07-16 (every row re-verified
against the provider's own pricing page), 2026-07-02 (three OpenRouter
Anthropic handles), 2026-06-27 (curation), 2026-06-14 (core table). Re-check
periodically — rates drift, previews graduate, "latest" aliases move, **and the
OpenRouter allow-list silently re-prices every `openrouter/*` row when it
changes**.

The live file is **`/mnt/vault/orchestra/prices.json`** — runtime config, **kept
uncommitted** (like the ledger and `program.json`, it lives under
`/mnt/vault/orchestra/`, not in the repo). This doc is the committed, readable
copy so the config can be reconstructed from scratch.

---

## Schema

A JSON object keyed by the **exact** Letta model handle. Each value is
`{"in_per_1k": <USD>, "out_per_1k": <USD>}` — US dollars **per 1,000 tokens**,
input (prompt) and output (completion) respectively.

`orchestra_common.estimate_cost(handle, usage)` computes:

```
cost_usd = prompt_tokens/1000 * in_per_1k  +  completion_tokens/1000 * out_per_1k
```

- An **absent** handle ⇒ `estimate_cost` returns **$0** ⇒ the **cost ceiling
  cannot enforce** for that model, and the ledger records `$0` for its turns.
  (The token-based wind-down still works — it's model-agnostic and uses token
  counts, not dollars.) The Orchestra says so before the day runs: saving or
  arming a day plan whose API model has no row here returns a warning naming
  the being and the model, whether or not the plan sets a cost ceiling
  (`scripts/orchestra_router.py`, `_preflight`; since 2026-10-09). A warning,
  never a refusal — add the row, then run the day.
- The handle must match the day program's `model` field byte-for-byte.

---

## Verified rate table

Rates below are stated **per 1,000,000 tokens** for readability. The file stores
**per 1,000 tokens**, i.e. each figure here **÷ 1000** (e.g. $3.00 /1M → `0.003`
in `in_per_1k`).

| Model handle | Input $/1M | Output $/1M |
|---|---:|---:|
| `anthropic/claude-sonnet-4-6` | 3.00 | 15.00 |
| `anthropic/claude-haiku-4-5` | 1.00 | 5.00 |
| `anthropic/claude-opus-4-6` | 5.00 | 25.00 |
| `google_ai/gemini-3-flash-preview` | 0.50 | 3.00 |
| `google_ai/gemini-3.5-flash` | 1.50 | 9.00 |
| `google_ai/gemini-3.1-pro-preview` | 2.00 | 12.00 |
| `google_ai/gemini-3.1-flash-lite` | 0.25 | 1.50 |
| `google_ai/gemini-3.1-flash-lite-preview` | 0.25 | 1.50 |
| `google_ai/gemini-flash-latest` | 1.50 | 9.00 |
| `google_ai/gemini-pro-latest` | 2.00 | 12.00 |
| `openai/gpt-5.5-2026-04-23` | 5.00 | 30.00 |
| `openai/gpt-5.5` | 5.00 | 30.00 |
| `openai/gpt-5.4` | 2.50 | 15.00 |
| `openai/gpt-4o-2024-11-20` | 2.50 | 10.00 |
| `openai/gpt-4o` | 2.50 | 10.00 |
| `openai/gpt-4o-aug` | 2.50 | 10.00 |
| `openai/gpt-4.1` | 2.00 | 8.00 |
| `openai/gpt-5.1` | 1.25 | 10.00 |
| `openai/gpt-5.1-2025-11-13` | 1.25 | 10.00 |
| `openrouter/anthropic/claude-sonnet-5.5` | 2.00 | 10.00 |
| `openrouter/anthropic/claude-opus-5.5` | 4.00 | 20.00 |
| `openrouter/anthropic/claude-sonnet-5` | 2.00 | 10.00 |
| `openrouter/anthropic/claude-opus-4.8` | 5.00 | 25.00 |
| `openrouter/anthropic/claude-fable-5` | 10.00 | 50.00 |
| `openrouter/deepseek/deepseek-v4.1-flash` | 0.30 | 1.20 |
| `openrouter/deepseek/deepseek-v4-pro-0813` | 1.32 | 3.96 |
| `openrouter/deepseek/deepseek-v4-flash-0731` | 0.44 | 1.32 |
| `openrouter/moonshotai/kimi-k2.6` | 0.95 | 4.00 |
| `openrouter/qwen/qwen3.5-122b-a10b` | 0.26 | 2.08 |
| `openrouter/qwen/qwen3.5-397b-a17b` | 0.55 | 3.50 |
| `openrouter/x-ai/grok-4.5` | 2.00 | 6.00 |
| `openrouter/x-ai/grok-4.3` | 1.25 | 2.50 |
| `openrouter/z-ai/glm-5.3` | 1.40 | 4.40 |

The **full `model_options.json` allow-list is priced** — there are no unpriced
allow-list handles, and **`scripts/test_orchestra_caps.py` B4 now enforces that**
(red-then-green proven 2026-07-16). Before B4 this was maintained by hand only:
an unpriced roster handle makes `estimate_cost` return $0 for every turn, so the
hard daily cost ceiling can never fire and an autonomous day runs money-unbounded.
B4 reads the LIVE table, so it fails on this machine's real config, not a stub.

---

## The OpenRouter routing rule *(load-bearing — read before pricing any `openrouter/*` handle)*

An `openrouter/*` handle does **not** have one price. OpenRouter sends each
request to one of several providers hosting the model, and their rates differ.
**What decides the Hearth's price is the Steward's OpenRouter account
allow-list** — the providers the account lets the router use — plus one proven
fact about the router: **it does not pick the cheapest allowed server.**

### The allow-list, proven 2026-10-08 (forced-routing probe, Grant's go)

One `max_tokens: 1` request per provider, pinned with
`provider: {"order": ["<slug>"], "allow_fallbacks": false}`: HTTP 200 naming
the provider = allowed, HTTP 404 = not allowed. OpenRouter's 404 text lists
every endpoint it dropped as *"not in your account's allowed-providers
setting"*, so a handful of free 404s classified about 60 providers. 38
requests, about $0.004. (Full record: the Phase 2 staging matrix
`API_ROSTER_CHECK.md` §7.)

**Allowed — 21 providers, none flagged as training on prompts:**

| Keeps prompts, no training | Keeps nothing |
|---|---|
| Alibaba · Anthropic (30 days) · Cloudflare · Cohere (30 days) · Google AI Studio (55 days) · Meta (30 days) · Minimax · Mistral (30 days) · OpenAI · Poolside · xAI (30 days) | DeepInfra · DigitalOcean · Fireworks · Google Vertex (global) · Groq · Moonshot AI · OpenInference · Tencent · Together · Z.AI |

Together was not force-probed; it survived the allowed-providers filter in
three routing funnels.

**Not allowed — first-party DeepSeek above all**: it is the only
training-flagged provider that serves any model the Hearth uses, and its
forced probe 404s. Also not allowed: Novita, Azure, Amazon Bedrock, Claude
Platform on AWS, SiliconFlow, Parasail, Venice, Phala, AtlasCloud, GMICloud,
Baseten, Modal, Crusoe, Nebius, Cerebras, SambaNova, Chutes, Friendli and
about twenty more (matrix §7). Never seen in a funnel, so unresolved: Near AI,
NextBit, Tenstorrent, Xiaomi.

**Caution — the privacy switch.** The no-training guarantee rests on this
allow-list alone: the router's funnel shows no data-policy step, and whether
the account's own switch against training providers is on cannot be read
through the API. The Steward can glance at openrouter.ai › Settings › Privacy.
Many allowed providers also keep prompts for a while (abuse review) without
training on them.

**BYOK.** The account holds Anthropic, Moonshot AI, xAI and DeepSeek keys
(added 2026-07-16; BYOK cured Kimi's rate-limit deaths, 0/8 → 8/8, and moved
the Claude rows off Google onto Anthropic). A BYOK endpoint is tried first
*within* the allowed set; a key neither adds a provider to it nor removes one
— so the DeepSeek key changes nothing while first-party DeepSeek stays
disallowed. A BYOK turn is billed by the provider itself, so OpenRouter's own
cost record for it reads $0.

### The rule

**Price every `openrouter/*` handle at the WORST rate any allowed provider
charges** — peak-hour steps included (Alibaba doubles some rates 00:00–14:00
UTC), priority / "fast" service tiers left out (the Hearth never asks for one
— caveat q), regional-surcharge endpoints left out (the account filters them).
**Why the worst and not the cheapest:** routing is not cheapest-first — an
unforced V4 Pro 0813 request went to Cloudflare at 1.32 / 3.96 although
Alibaba serves it at 0.58 / 1.74. Priced at the worst allowed server, the daily
cost ceiling stays a genuinely hard money stop (Charter §7 / GPT-NEW-012);
priced at a cheap one it would fire late.

| Rostered route (`openrouter/…`) | Allowed servers (proven 2026-10-08) | Worst allowed, in / out per 1M |
|---|---|---|
| `anthropic/claude-sonnet-5.5` · `claude-opus-5.5` | Anthropic (BYOK) · Google Vertex global, same price | 2.00 / 10.00 · 4.00 / 20.00 |
| `anthropic/claude-sonnet-5` · `claude-opus-4.8` · `claude-fable-5` | re-checked against the 21: unchanged | 2.00 / 10.00 · 5.00 / 25.00 · 10.00 / 50.00 |
| `deepseek/deepseek-v4.1-flash` | Alibaba · DeepInfra · DigitalOcean · Fireworks · OpenInference · Together | 0.30 / 1.20 (Alibaba peak, Fireworks, Together) |
| `deepseek/deepseek-v4-pro-0813` | Alibaba · Cloudflare · DeepInfra · DigitalOcean · Together | 1.32 / 3.96 (Cloudflare, DigitalOcean, Together) |
| `deepseek/deepseek-v4-flash-0731` | Alibaba · Cloudflare · Cohere · DeepInfra · DigitalOcean · OpenInference · Together | 0.44 / 1.32 (Cloudflare) |
| `moonshotai/kimi-k2.6` | re-checked against the 21: unchanged (caveat f) | 0.95 / 4.00 |
| `qwen/qwen3.5-122b-a10b` | **Alibaba only — no failover** | 0.26 / 2.08 |
| `qwen/qwen3.5-397b-a17b` | Alibaba · DeepInfra · DigitalOcean | 0.55 / 3.50 (DigitalOcean) |
| `x-ai/grok-4.5` · `grok-4.3` | re-checked against the 21: unchanged | 2.00 / 6.00 · 1.25 / 2.50 (short-context, caveat c) |
| `z-ai/glm-5.3` | Alibaba · Cloudflare · DeepInfra · DigitalOcean · Fireworks · Mistral · Together · Z.AI | 1.40 / 4.40 (Mistral, Z.AI, Fireworks, Together, Cloudflare) |

Who actually answered each 2026-10-08 fitness-gate turn is in the adoption
record at the end of this file — the gate now reads it from OpenRouter's own
generation record.

**Diagnose from routing, never from error wording.** Three different messages
have been seen for the same provider-exclusion cause (*"No allowed
providers…"*, *"No endpoints found for <model>"*, and the misleading
*"…guardrail restrictions and data policy"*): force-route, and read the
account-filtered catalog.

**If the Steward changes the OpenRouter allow-list, this table is stale.** Re-derive
it by force-routing (`provider: {"order": ["<name>"], "allow_fallbacks": false}`)
before trusting any figure here. **The fast first check is the account-filtered
catalog:** `GET https://openrouter.ai/api/v1/models/user` (with the account key)
lists exactly the models the account's preferences/privacy/guardrails permit — a
rostered `openrouter/*` handle whose base model is absent from it CANNOT run, no
matter what the public endpoint list says. **Letta cannot pin providers for us**: its only
provider-routing code (`openai_client.py:~733`) is hardcoded to GLM-5 and exposes
no setting — so the account allow-list was the *only* control surface. LETTA-1
keeps the image pinned; the one read-only mounted exception is recorded below.

### One row is locked to one server [2026-10-12]

Grant chose Mistral's copy of **GLM 5.3 full** (`openrouter/z-ai/glm-5.3`).
The mounted request hook sends exactly `provider: {"only": ["mistral"],
"order": ["mistral"], "allow_fallbacks": false, "data_collection": "deny"}`.
This is the **only exception** to the account allow-list being the only control
surface. OpenRouter's key setting alone does not restrict who can serve a turn.

The PM's 2026-10-12 wire checks proved enforcement: an invented provider gave
**HTTP 404**; the settled lock gave **HTTP 200 from Mistral**, `is_byok: true`,
with **0 OpenRouter charge**. Letta-shaped requests with two tools, `user`,
reasoning and streaming also returned 200 with a well-formed tool call.
The table above lists Mistral at **1.40 / 4.40 per 1M**, so the row's price
stays **1.40 / 4.40**.

Knob: `HEARTH_OPENROUTER_PINS: "z-ai/glm-5.3=mistral"` in compose. Delete the
pair or the whole line and **recreate Letta** to undo it; the row then returns
to any allowed server. A recreate, not a restart, deploys this change. The PM
must run `ops/check_openrouter_pin.sh` before and after deployment. With Grant's
key setting “never use OpenRouter's Mistral capacity”, his **own Mistral key
pays every pinned turn**. If it runs out of quota or Mistral is down, the turn
**fails**; there is no fallback by design.

### History — the allow-list before 2026-10-08 (superseded)

- **2026-07-16 morning:** Alibaba · Anthropic · Google · Moonshot AI · xAI
  (force-routing).
- **2026-07-16 evening:** Alibaba and Google dropped off during the day's
  BYOK/settings work; `deepseek-v4-pro` (0423) became unroutable and left the
  roster; the three Claude rows were re-priced from Google's +10% to
  Anthropic's own rate; `deepseek-r1` left the roster (only Azure and Novita
  served it, both blocked — caveat l).
- **2026-07-17:** Grant re-added Alibaba — his privacy-preserving ruling:
  Alibaba hosts its own copy of the open weights and does not train, where
  first-party DeepSeek trains — and `deepseek-v4-pro` returned after re-passing
  both gates (direct 8/8 via Alibaba, the Letta-path gate PASS). Google stayed
  off.
- **By 2026-10-08** the account catalog had grown from 161 to 367 models and
  the allowed set to the 21 above (exactly when is not recorded); the
  six-provider list this file carried until then was stale. Google Vertex
  global is allowed again — at Anthropic's own price, so no Claude row moves.

---

## Caveats

a. **Local models need no entry.** Any `ollama/*` handle is free; with no price
   entry `estimate_cost` returns `$0`, which is correct. Don't add local handles.

b. **The two "latest" aliases are moving pointers.** `gemini-flash-latest` is
   priced at its current target (**Gemini 3.5 Flash** — 1.50 / 9.00) and
   `gemini-pro-latest` at its current target (**Gemini 3.1 Pro** — 2.00 / 12.00).
   These pointers move when the provider re-aims them, so the rate can silently
   become wrong. **Prefer a pinned handle** (e.g. `gemini-3.5-flash`,
   `gemini-3.1-pro-preview`) for precise cost tracking.

c. **Tiered models are priced at the STANDARD short-context rate — and the
   context clamp makes that SAFE, not a gamble [re-derived 2026-07-16].** Three
   families tier by prompt length, but `model_swap.clamp_window` caps every being
   at `GENEROUS_WINDOW_CEILING = 200000` (`min(200000, 0.75 × model_max)`), and
   compaction fires around 74% of that (~148K), so a prompt cannot reach most
   thresholds:
   - **GPT-5.4/5.5/5.6 — tier at >272K input** (2× input, 1.5× output, applied to
     the **full request**, not the overage). A being clamped to 200K **can never
     reach 272K** ⇒ the tier cannot fire. Safe by construction.
   - **Gemini 3.1 Pro — tier at >200K**: input $2.00→$4.00 (2×) but output
     $12.00→$18.00 (**1.5×, NOT double** — the old "roughly doubles" wording was
     half wrong; the same asymmetry holds on Gemini 2.5 Pro). The clamp lands at
     exactly 200,000 and the tier needs *strictly greater*, so it cannot fire.
   - **Grok 4.5 / 4.3 — tier at ≥200K** (`grok-4.5` $2/$6→$4/$12; `grok-4.3`
     $1.25/$2.50→$2.50/$5.00). **This is the one boundary case**: the trigger is
     *≥*, and the clamp is *exactly* 200,000 — so a completely full window would
     tip it. Compaction should prevent that long before. Pricing the tier rate
     instead would double every ordinary turn's estimate for an event that
     realistically never occurs; the short rate is the honest figure. If a Grok
     being is ever given an explicit window override above 200K, re-price it.

c2. **Kimi K3's cost is in its reasoning, not its rate [2026-07-16].** The
   3.00 / 15.00 above is correct and flat (no context tiering), but K3's thinking
   mode is **always on and cannot be turned off or dialled down** — Moonshot's own
   docs: *"K3 always has thinking mode enabled."* (OpenRouter advertising
   `reasoning_effort` in `supported_parameters` is a **red herring** — it is
   accepted and ignored; this was checked specifically because the parameter list
   suggests otherwise.) Every turn therefore burns a large, unavoidable reasoning
   count billed at the **full $15/1M output rate**, so a $5/day being gets roughly
   **18–33 turns instead of ~240**. `estimate_cost` prices this correctly (reasoning
   tokens arrive as completion tokens) — the trap is human: K3 *looks* mid-priced
   next to Opus. The roster label carries the warning at point of use.

d. **No prompt-cache modeling.** `estimate_cost` does not account for prompt
   caching, so for any cache-eligible workload its figure is a **conservative
   OVER-estimate** — safe to use as a ceiling, but not the exact bill.

e. **GPT-5.1 output rate is derived.** Input ($1.25/1M) is explicit; the output
   rate ($10.00/1M) is derived from the documented GPT-5.4-vs-5.1 ratio. Re-check
   against the OpenAI pricing page if exactness matters.

f. **Kimi K2.6 is priced at Moonshot AI's own rate, the worst allowed
   [re-checked 2026-10-08].** 0.95 / 4.00 is Moonshot's own (BYOK) rate. Until
   2026-10-08 the allow-list left Moonshot as K2.6's only server, which made the
   figure exact; the allowed set now also holds cheaper hosts (the account
   catalog lists K2.6 at 0.57 / 2.40, inferred to be DigitalOcean), but
   Moonshot's rate is still the worst allowed, so the row stands as a ceiling —
   a safe over-estimate whenever a cheaper host answers. History [2026-07-16]:
   the row once carried 0.68 / 3.41, a third-party rate the account could not
   reach, so the ceiling fired ~30% late.

g. **DeepSeek V4 Pro — the 0813 snapshot replaced 0423 [2026-10-08].** The
   rostered `openrouter/deepseek/deepseek-v4-pro` was OpenRouter's "V4 Pro
   0423", an older snapshot (not a deprecated one); DeepSeek's own API now
   serves V4 Pro as 0813. The row is `openrouter/deepseek/deepseek-v4-pro-0813`
   at the worst allowed rate, **1.32 / 3.96** (Cloudflare, DigitalOcean,
   Together; Alibaba charges 0.58 / 1.74 off-peak and 1.12 / 3.37 in its
   00:00–14:00 UTC peak). Its output rate is above the old 0423 row's 2.83 —
   the price of the newer snapshot on the servers the router really picks.
   First-party DeepSeek (0.66 / 1.98) stays out: it trains on prompts and the
   allow-list excludes it — do not "correct" toward it. **Why a non-DeepSeek
   host can promise no training:** V4 Pro is open weights; Alibaba,
   Cloudflare, DeepInfra and the rest run their OWN hosted copies (the fp8/fp4
   endpoint variants prove independent hosting), so a request they serve never
   touches DeepSeek-the-company — only the host's data policy applies. History:
   removed 2026-07-16 evening when Alibaba, then its only allowed host, left
   the allowed set; restored 2026-07-17 when Grant re-added Alibaba
   deliberately, choosing it over first-party DeepSeek (direct gate 8/8 via
   Alibaba + the Letta-path gate PASS), priced at Alibaba's 1.42 / 2.83.

h. **GPT-4o aliases share the standard 4o rate.** `gpt-4o` (rolling alias) and
   `gpt-4o-aug` (2024-08-06 snapshot) are both priced at the standard GPT-4o
   rate (2.50 / 10.00), identical to `gpt-4o-2024-11-20`. **Corrected
   2026-10-08:** `gpt-4o-aug`'s reply ceiling is **16,384** tokens, the same as
   the other two — OpenAI's model page and Letta's registry
   (`GET /v1/models/` → `max_tokens` 16384) agree; the old "only 4k" note
   described the 2024-05-13 snapshot, not this one.

i. **GPT-4.1** is priced at OpenAI's standard 2.00 / 8.00.

j. **GPT-5.1 Chat was REMOVED from the roster 2026-07-16.** OpenAI shuts
   `gpt-5.1-chat-latest` down **2026-07-23** (deprecations page; recommended
   replacement `gpt-5.5`). It still answered live on the day it was removed — this
   was a scheduled retirement, not a fault. `openai/gpt-5.1` and
   `openai/gpt-5.1-2025-11-13` remain and are unaffected. **It was also the
   spec-mount canary**, so `probes/probe_openai_context_registry.py` moved its
   CANARY to `openai/gpt-5.3-chat-latest` (128000) — a canary the provider stops
   serving would read as a failed mount. Any replacement canary MUST be absent
   from `letta/constants.py`'s `LLM_MAX_CONTEXT_WINDOW` map (verified: 129 keys;
   `gpt-4.1`/`gpt-4o`/`gpt-4-turbo` ARE in it and would still read correctly with
   the mount broken — they cannot serve as canaries).
   `ops/model_specs/build_model_specs.py`'s `CANARY_KEY` deliberately still names
   `gpt-5.1-chat-latest`: it validates the **base data file from the digest-pinned
   image**, which is static and retains the key regardless of OpenAI's shutdown.

k. **GPT-5.4 rate verified.** 2.50 / 15.00 confirmed 2026-06-27 against OpenAI's
   pricing page (independently corroborated; the earlier partial-extraction
   concern is resolved). Consistent with caveat (e)'s documented GPT-5.4-vs-5.1
   ratio.

l. **DeepSeek R1 was REMOVED from the roster 2026-07-16 — it could not run.**
   DeepSeek no longer serves R1 on OpenRouter; only **Novita** and **Azure** carry
   it, and both are blocked by the account allow-list, so every request returned
   HTTP 404 *"No allowed providers are available for the selected model."* It was
   a dead menu entry that would have failed the moment a being selected it.
   Forcing `provider.order:["DeepSeek"]` also 404s — DeepSeek genuinely has no R1
   endpoint. Restoring it would require allowing Novita or Azure.

m. **Five Anthropic models via OpenRouter.** `openrouter/anthropic/claude-sonnet-5.5`
   and `…/claude-opus-5.5` (adopted 2026-10-08) beside `…/claude-sonnet-5`,
   `…/claude-opus-4.8` and `…/claude-fable-5` (adopted 2026-07-02). Each carries
   the **worst allowed provider's** rate per the routing rule: Anthropic itself
   (BYOK) and, as of 2026-10-08, Google Vertex global at the same price — so
   **2.00/10.00 · 4.00/20.00 · 2.00/10.00 · 5.00/25.00 · 10.00/50.00** (Opus 5.5
   is cheaper than Opus 4.8). History: 2026-07-16 morning the trio carried
   Google's +10%; by evening Google had left the allowed set and they were
   re-priced to Anthropic's own rate. Still **no prompt-cache modeling**, so the
   figure remains a conservative OVER-estimate, safe as a ceiling (caveat d).
   Each was adopted after a fresh-provision gate on the streaming path. All five
   support **adaptive thinking only**: `model_swap.ADAPTIVE_ONLY_HANDLES` is an
   exact-match frozenset of the five `openrouter/anthropic/*` strings
   (`scripts/model_swap.py`), so a swap onto any of them keeps
   max_reasoning_tokens at 0, and `test_orchestra_caps` B3 fails if a rostered
   `openrouter/anthropic/*` handle is missing from it. The native `anthropic/*`
   handles: sonnet-5 native PASSED its probe but native is measurably worse
   (hardcoded ctx/output caps — HEARTH_STATE §5); opus-4-8 native FAILS
   (MRT=1024 armed against adaptive-only thinking). If native is ever adopted
   mind `ADAPTIVE_ONLY_HANDLES` (a native dashed handle would not fire the
   guard, and B3 would not catch the omission).

n. **Sonnet 5 is at an INTRODUCTORY rate through 2026-08-31** — confirmed verbatim
   on Anthropic's pricing page 2026-07-16: *"Introductory pricing of $2/$10 per
   million input/output tokens is in effect through August 31, 2026, after which
   the standard pricing of $3/$15 per million"* applies. **Re-bump on 2026-09-01**:
   the table's first-party figure goes **2.00/10.00 → 3.00/15.00** (were Google
   ever restored to the eligible set, its premium figure would go 2.20/11.00 →
   3.30/16.50). **CANCELLED [verified 2026-09-06 on Anthropic's pricing page]:** *"The $2/$10
   per million input/output token pricing for Claude Sonnet 5, announced at launch as
   introductory pricing through August 31, 2026, is now the standard price. The previously
   scheduled increase to $3/$15 … will not occur."* The table's 2.00/10.00 STANDS; no re-bump
   is owed. Opus 4.8 and Fable 5 are standard rates (no intro). **Anthropic models have NO long-context tier** — explicitly stated: a
   900k-token request bills at the same per-token rate as a 9k one.

o. **New tokenizer — token counts run ~30% higher.** Substantiated verbatim
   2026-07-16: Opus 4.7+, Fable 5, and Sonnet 5 *"use a newer tokenizer… produces
   approximately 30% more tokens for the same text."* **The trap this creates:**
   price and effective cost have decoupled. Opus 4.6 and Opus 4.8 share an
   identical 5.00/25.00 sticker, but the same conversation costs ~30% MORE on 4.8
   because it tokenizes higher. Same for Sonnet 5 vs Sonnet 4.6. `estimate_cost`
   is unaffected (it multiplies actual reported token counts) — the trap is human:
   comparing sticker rates across tokenizer generations understates the newer
   model. Sonnet 4.6 (older tokenizer) does not carry this.

p. **Fable 5 has hard preconditions beyond price [2026-07-16].** It requires
   30-day data retention and is **unavailable under zero-data-retention** — a ZDR
   org gets HTTP 400 on *every* request regardless of payload. Its thinking is
   always-on (explicitly disabling it 400s) and it can return
   `stop_reason:"refusal"` from safety classifiers. Relevant because the table
   otherwise reads as though Fable 5 were merely "the expensive one".

q. **xAI now lists FOUR endpoint variants per Grok on OpenRouter [2026-07-16
   evening] — do not misread the 2× rows as a price change.** The endpoint list
   for `grok-4.5` / `grok-4.3` carries `xai`, `xai/priority`, `xai/zdr`, and
   `xai/zdr/priority` rows; the **priority** variants cost exactly **2×**
   (grok-4.5 4.00/12.00, grok-4.3 2.50/5.00) and the zdr variants match standard
   pricing. An endpoint dump keyed by provider name collapses these rows and can
   surface the priority figure as "the" price — that mistake was made and caught
   this session. The table prices the **standard** tier: the Hearth never
   requests a priority service tier (no `provider.sort`/service-tier field is
   ever sent), and with BYOK the bill is xAI's own list rate. If a future change
   ever requests priority service, re-price at 2×.

r. **API twins of the local bodies [2026-10-08].** OpenRouter copies of four
   bodies Grant runs locally: DeepSeek V4.1 Flash, DeepSeek V4 Flash 0731 (the
   local `deepseek-v4-flash` body is the 0731 weights), Qwen3.5-122B-A10B and
   Qwen3.5-397B-A17B. A twin is the same weights, not the same bytes — hosted
   copies run fp8/fp4 and differ by host; the local GGUFs are what was judged.
   Window: Letta takes OpenRouter's own context length — 1,048,576 for the two
   DeepSeeks (a being gets 200,000 by the clamp), 262,144 for the 122B
   (196,000) and 256,000 for the 397B (192,000). Reply cap: the 16,384 Letta
   gives every OpenRouter handle; the Hearth's spec overlay never reaches an
   OpenRouter handle, because `model_swap.corrected_max_output` keys it by
   everything after the provider segment (until 2026-10-08 it took the last
   path segment, which would have handed `openrouter/deepseek/deepseek-v4.1-flash`
   the local body's 8,192). Fresh provision reads back `enable_reasoner` False
   and `max_reasoning_tokens` 0 on all four; the Qwens still stream reasoning
   (their hosts' default), which bills as output and is priced in. **The 122B
   has a single allowed server (Alibaba) — no failover.** Alibaba's
   00:00–14:00 UTC peak rates are inside the worst-allowed figures.
   **Not adopted: `openrouter/qwen/qwen3.5-27b`** (would be 0.26 / 2.60, worst
   allowed DeepInfra) — it failed the fitness gate three times out of three: it
   calls the tool and the read returns the file, but it never replies after a
   tool return. Price banked here. Not proposed (Grant, 2026-10-08): the
   MiniMax M2.7 and Gemma 4 31B twins.

s. **GLM 5.3 — on the menu through OpenRouter [adopted 2026-10-08, later that
   day]; the Mistral-key route stays blocked.** `openrouter/z-ai/glm-5.3` is the
   FULL GLM 5.3 (Z.ai's open weights) — the full-size twin of the local
   GLM-5.3-Flash body, which is its smaller sibling, not the same weights. Grant
   chose this route once his own Mistral key proved unusable through Letta. It
   is priced at the worst allowed server, **1.40 / 4.40** (Mistral, Z.AI,
   Fireworks, Together, Cloudflare; Alibaba charges 1.19 / 3.74, DeepInfra
   0.5625 / 2.50 at fp4), on the unchanged allow-list (none of its eight allowed
   servers trains). Hosts run their own quantizations (Mistral's copy is NVFP4,
   Z.AI's own FP8): same model, not the same bytes. Window: OpenRouter's
   1,048,576 (a being gets 200,000 by the clamp). Reply cap: the 16,384 Letta
   gives every OpenRouter handle — no overlay entry reaches it (its model part
   `z-ai/glm-5.3` matches no overlay key; the overlay's `glm-5.3-flash` belongs
   to the local Flash body). It thinks: fresh provision reads back
   `enable_reasoner` True with `max_reasoning_tokens` 0 (adaptive reasoning);
   reasoning bills as output and is priced in. It passed the strict fitness gate
   (adoption record below), served by Fireworks.
   **The Mistral-key route is still NOT adopted; its price is banked.** Mistral
   serves the same full model as `zai-glm-5-3` at 1.40 in / 0.14 cached / 4.40
   out per 1M (Mistral's docs), and Grant's Mistral key is the Vibe plan key
   ($30/month API credit; a plan key can stop at the plan's cap). Letta 0.16.8's
   built-in Mistral provider is registered as a BYOK provider named `mistral`
   (the name is permanent) and `mistral/zai-glm-5-3` enumerates (1,048,576
   window, 4,096 reply), but **no turn can run**: Letta's OpenAI-style client
   always sends the OpenAI `user` field and Mistral's API refuses it (HTTP 422
   `extra_forbidden` on `body.user`).

   **2026-10-12 addition:** the direct Letta-to-Mistral route above remains
   blocked, but Grant's Mistral key now works **through OpenRouter BYOK**. He
   chose to lock this existing menu row to Mistral using the request hook
   described above. After the PM deploys it, the eight-server choice no longer
   applies to this row; 1.40 / 4.40 is Mistral's rate. The label stays unchanged.

---

## Intentionally UNPRICED allow-list models

**None** — every handle in `model_options.json` is priced (table above).
If a new model is added to the allow-list later, add its verified rate here too;
until then its cost ceiling won't enforce (ledger shows $0) though the
token-based wind-down still works.

---

## Sanity check (2026-06-14)

`estimate_cost` against the live file with a sample turn of
`{prompt_tokens: 10000, completion_tokens: 2000}` returned sensible non-zero
costs for priced handles and `$0` for absent/local handles — e.g.
`claude-opus-4-6` → $0.10, `gemini-3-flash-preview` → $0.011,
`gpt-4o-2024-11-20` → $0.045; and for the six handles priced in this pass,
`gpt-5.1` → $0.0325, `gpt-5.4-mini` → $0.0165, `kimi-k2.6` → $0.01362,
`kimi-k2-thinking` → $0.011, `deepseek-v4-pro` → $0.02436. `ollama/*` (local,
no entry) → $0.00. All **20** keys match what `estimate_cost` reads.

## Sanity check (2026-06-27, curation pass)

Six API handles added, then the three de-listed mini handles (`gpt-5.4-mini`,
`gpt-4.1-nano`, `gpt-4o-mini-jul`) removed so the price file matches the selector
— table now **23** keys. `estimate_cost` against the live file with
`{prompt_tokens: 10000, completion_tokens: 2000}`: `gpt-5.4` → $0.055,
`gpt-4o` → $0.045, `gpt-4o-aug` → $0.045, `gpt-4.1` → $0.036,
`gpt-5.1-chat-latest` → $0.0325, `deepseek-r1` → $0.012. Both JSON files
validate; **every `model_options.json` API handle resolves to a price** (0
unpriced) and prices.json lists no handle the selector no longer offers. The new
local `ollama/qwen3:235b-instruct` is intentionally unpriced (local convention,
caveat a). GPT-5.4's rate is verified — see caveat (k).

## Adoption (2026-07-02) — three OpenRouter Anthropic handles

Added `openrouter/anthropic/claude-sonnet-5` (2.00 / 10.00),
`openrouter/anthropic/claude-opus-4.8` (5.00 / 25.00), and
`openrouter/anthropic/claude-fable-5` (10.00 / 50.00) to both `prices.json` and
this mirror, keyed byte-for-byte to the `model_options.json` handles. Table now
**26** keys; **every `model_options.json` API handle still resolves to a price**
(0 unpriced). Caveats m/n/o apply (OpenRouter list price / Sonnet-5 intro rate
through 2026-08-31 → re-bump to 3.00 / 15.00 / new-tokenizer ~30% more tokens).
GLM-5.2 was probed the same day and not adopted — narrative in HEARTH_STATE §5.

## Adoption (2026-07-16) — Grok 4.5 / 4.3 in; Kimi K3 gated OUT; two dead handles removed; B4 fence

**Added** — `openrouter/x-ai/grok-4.5` (2.00 / 6.00) and `openrouter/x-ai/grok-4.3`
(1.25 / 2.50). Both **pure by construction** (xAI is their only endpoint) and both
**PASSED the live fitness gate** (`probe_openrouter_thinking_fitness.py`, extended
2026-07-16 to accept `<handle>=<short>` targets so one proven harness gates any
candidate instead of growing a probe per model): clean reply, working tool
round-trip, clean post-tool follow-up, ctx 200000, temp 1.0, substrate back to 0/0.

**NOT ADOPTED — `openrouter/moonshotai/kimi-k3` (would be 3.00 / 15.00). Gated out
TWICE, for two DIFFERENT reasons — the second is the real one.**

**Round 1 (pre-BYOK): rate-limited dead.** Every turn `APIStatusError status=200`,
zero tokens; direct calls returned `429 "temporarily rate-limited upstream"` 5/6.
K3 launched 2026-07-16 and Moonshot is its only provider. **The same congestion took
down the already-rostered `kimi-k2.6` — 0 of 8 calls** — the purity/availability
trade-off made concrete: pinning Kimi to Moonshot removed the 19 fallbacks that used
to absorb a spike.

**Round 2 (post-BYOK): rate limit CURED, but K3 does not call tools through Letta.**
BYOK took both Kimis to **8/8**. Re-gated, K3 now **chats fine** (T1 ✅, T4 ✅,
14,620 tokens, `err=None` — no error at all) and **silently never invokes the tool**
(T2/T3 ✗, 0/2 gate runs). **The model is NOT at fault:** a direct OpenRouter
tool-call request returns `tool_calls=1, finish_reason=tool_calls` on **3 of 3**
attempts, and grok-4.5 (which PASSES the gate) behaves identically on that same
direct request. **So the break is in the Letta streaming path, not the model** —
the `lucien-prime-v2-mistral-24b` shape ("chat-only as packaged"). Letta provisions
K3 `enable_reasoner=True` (its thinking is not disableable), which is the leading
suspect. A being needs tools to live, so K3 stays off — **as an investigation
candidate, not a rejected model**. Its price is banked above the fold for when it
is fixed.

`kimi-k2.6` remains rostered and is now **healthy (8/8 post-BYOK)**.

**THE FIX — BYOK (Grant action, `openrouter.ai/settings/integrations`).** Adding a
Moonshot AI key routes Kimi first-party on **Grant's own rate limits** rather than
OpenRouter's shared pool: the provider bills at its own rate, and OpenRouter's 5%
BYOK fee is **waived below 1M requests/month** (a being runs ~7.2k/month — ~140×
under, so effectively free). BYOK endpoints are tried FIRST, ahead of the
allowed-providers order, and an "Always use for this provider" toggle forbids
fallback entirely = a hard purity lock, which is what the allow-list was reaching
for. **Add DeepSeek and xAI keys too:** DeepSeek BYOK re-prices `deepseek-v4-pro`
from Alibaba's **1.42 / 2.83** to DeepSeek's own **~0.44 / 0.87** — ~3× cheaper AND
first-party, the rate the allow-list currently makes unreachable. **When any BYOK
key is added this table goes stale: re-derive the allow-list and re-price every
`openrouter/*` row.**

**The APIStatusError(200) loose end is RESOLVED as a side effect.** The prior
session recorded a live `gpt-5.5` turn failing with `APIStatusError(HTTP 200)` and
guessed it was *"probe-side misuse of the async stream_message, but not proven"*.
It is **not** probe-side: grok-4.5 and grok-4.3 passed cleanly through that exact
harness and dispatcher in the same run. `APIStatusError status=200` is the
signature of an **empty/zero-token provider response** (the glm-5.2 shape), i.e. a
model/provider-side fault surfacing through a working client — not a probe bug.

**Grok version ordering, settled** (the numbering misleads): the release timeline is
**grok-4.20 (Feb 2026) → grok-4.3 (Apr 2026) → grok-4.5 (newest)**. "4.20" reads as
the highest number but is the OLDEST of the three. Grant's ruling was "any compatible
Grok 4.2+"; **4.20 was deliberately skipped** — superseded by 4.3 at an identical
price, and its context is disputed (OpenRouter reports 2,000,000; xAI's own pricing
table says 1M). Both 4.5 and 4.3 carry vendor-documented `Function calling: Yes`.
The old note calling a passing Grok handle "broken" remains retired: Grok never
failed tool use.

**Removed:** `openrouter/deepseek/deepseek-r1` (caveat l — unroutable, 404s) and
`openai/gpt-5.1-chat-latest` (caveat j — OpenAI shutdown 2026-07-23).

**Kept, against a research claim:** `google_ai/gemini-3.1-flash-lite-preview` was
reported shut down 2026-05-25 and was nearly removed. **The claim is FALSE** — the
Steward's skepticism was correct. It is in the live Letta registry (ctx 1048576) and
a direct Gemini API call returns **HTTP 200**. The deprecations page was
over-read. It stays. *(Lesson: a documentation-derived shutdown claim is not a live
fact; call the endpoint.)*

**NOT adopted — GPT-5.6 (luna / terra / sol).** Grant approved all three and every
static signal said ready: enumerated natively at ctx 272000, specs already in
`ops/model_specs/overlay.json`, prices verified against OpenAI's own page
(**luna 1.00 / 6.00 · terra 2.50 / 15.00 · sol 5.00 / 30.00** — three DISTINCT price
points, not one family rate; the bare `gpt-5.6` alias routes to Sol). **A live
failure-rate test blocked adoption:** 12 identical calls per variant on this
account returned `insufficient permissions` intermittently —
**luna 4/12 failed, terra 2/12, sol 3/12** — while `gpt-5.5` and `gpt-4.1` were
0/6 and 0/6. **This is the glm-5.2 precedent applied a second time — probe before
adopting.** Prices above are recorded so adoption is a one-line change once the
retest is clean.

**The "org verification" theory is RETRACTED [2026-07-16 evening] — the fault is
OPENAI-SIDE, on the chat-completions path only, and no Steward action can fix
it.** Grant doubted the verification theory (a permissions wall would fail 100%,
not ~25%) and he was right. Diagnosed live with full header capture, then
corroborated publicly:
- The failure is **HTTP 401 `invalid_request_error` "You have insufficient
  permissions for this operation."**, no error code, returned FAST (~170–300 ms
  processing) **with normal rate-limit headers and correct org/project echo** —
  the request authenticates, passes the rate limiter, and dies at a backend
  authorization check.
- **`/v1/chat/completions`: 13/72 calls failed (~18%)** across luna/terra/sol on
  two Cloudflare colos (IAD + PIT). **`/v1/responses`: 36/36 CLEAN** — same
  models, same key, same minutes. The differential is the ENDPOINT, not the
  credential, org, region, or reasoning config.
- Public corroboration: OpenAI forum thread 1386183 (July 9–16) reports the same
  intermittent 401 on gpt-5.6-luna/terra at ~20%, key rotation ineffective, one
  user 16/16 clean after switching to `/v1/responses`; an April 2026 analog
  (thread 1378804) was fixed server-side by OpenAI with no root cause published.
  Some orgs report resolution around July 14; this account still failed ~18% on
  2026-07-16.
**Gate unchanged: roster only at 12/12 on `/v1/chat/completions`** — that is the
path Letta 0.16.8 actually uses (the clean Responses API is not available to it).
Retest daily with the diagnostic (12 calls per variant is ~$0.02); when OpenAI's
fix wave reaches this org, adoption is the banked one-line change.

**NEW FENCE — B4** in `scripts/test_orchestra_caps.py`: every `api_models` handle
must be priced, and no `ollama/*` handle may be. Proven red-then-green (removing
grok-4.5's price turns it red with the exact handle named). Caps suite 43 → 45.

## Re-derivation (2026-07-16 evening) — DeepSeek v4 Pro OUT; three Anthropic rows re-priced; Grok/Kimi verified unchanged

Triggered by the Steward's report that `deepseek-v4-pro` began failing with the
"guardrail restrictions and data policy" 404 after the DeepSeek BYOK key was
added. Full force-routing pass + the account-filtered `/models/user` catalog:

- **`openrouter/deepseek/deepseek-v4-pro` REMOVED** — unroutable (Alibaba dropped
  off the account's eligible providers; the BYOK key is a bystander). Caveat g
  has the diagnosis and both restore paths. Its price row leaves the table with
  it (house convention: the price file matches the selector).
- **The three `openrouter/anthropic/*` rows re-priced DOWN to Anthropic
  first-party** (2.00/10.00 · 5.00/25.00 · 10.00/50.00) — Google left the
  eligible set, so the worst ALLOWED provider is now Anthropic itself (caveat m).
  This collects the ~10% margin the morning table deliberately carried.
- **`kimi-k2.6` (0.95/4.00), `grok-4.5` (2.00/6.00), `grok-4.3` (1.25/2.50)
  verified unchanged** — the apparent 2× Grok "price rise" in the endpoint dump
  was xAI's new priority-tier endpoint rows, not a price change (caveat q).
- Table now **25** keys, matching the 25-handle `api_models` selector one-to-one;
  every `model_options.json` API handle resolves to a price (caps suite 45/45,
  B4 green, re-run after the change).

## Restore (2026-07-17) — DeepSeek v4 Pro back on the roster

The Steward re-added **Alibaba** to the allowed providers (his deliberate call —
the privacy-preserving route over first-party DeepSeek; caveat g has the full
reasoning) and the handle was restored ONLY after re-passing both gates: direct
**8/8 via Alibaba** and the Letta-path fitness probe **PASS** (fresh disposable,
tool round-trip, torn down 0/0). Table back to **26** keys = the 26-handle
selector; price unchanged at Alibaba's exact **1.42 / 2.83**. Google remains
off the eligible set **deliberately** (see the allow-list update note) — the
three Anthropic rows stay at first-party.

## Adoption (2026-10-08) — four API twins, Claude Sonnet 5.5 + Opus 5.5, DeepSeek V4 Pro 0813

Grant's picks (Phase 2, after the API roster check): API twins of the local
bodies through OpenRouter on no-train providers, GLM 5.3 on his Mistral key, the
two newer Claude rows, and the current DeepSeek V4 Pro snapshot. Each candidate
ran `probes/probe_openrouter_thinking_fitness.py` on its own fresh disposable
(chat, tool round-trip, post-tool follow-up, history still servable after a
tool, teardown); Letta was back to 0 agents / 0 blocks after every run.

| Handle | Gate | Served by (steps) | Tokens | Gate run cost |
|---|---|---|---:|---:|
| `openrouter/deepseek/deepseek-v4.1-flash` | PASS | Together (6) | 25,686 | $0.0017 |
| `openrouter/deepseek/deepseek-v4-flash-0731` | PASS | DeepInfra (6) | 26,255 | $0.0007 |
| `openrouter/qwen/qwen3.5-122b-a10b` | PASS | Alibaba (6) | 27,000 | $0.0075 |
| `openrouter/qwen/qwen3.5-397b-a17b` | PASS | Alibaba (6) | 28,064 | $0.0135 |
| `openrouter/deepseek/deepseek-v4-pro-0813` | PASS | Alibaba (6) | 26,327 | $0.0048 |
| `openrouter/anthropic/claude-sonnet-5.5` | PASS | Anthropic, BYOK (6) | 37,655 | ≈ $0.08, billed by Anthropic |
| `openrouter/anthropic/claude-opus-5.5` | PASS | Anthropic, BYOK (6) | 37,415 | ≈ $0.15, billed by Anthropic |
| `openrouter/qwen/qwen3.5-27b` | **FAIL** 3 of 3 — no reply after a tool return | Alibaba (4) | 26,797 | $0.0038 |
| `mistral/zai-glm-5-3` | **FAIL** — Mistral refuses Letta's `user` field (HTTP 422) | — | 0 | $0 |

**Added:** the seven PASS rows, each priced at its worst allowed server (the
routing-rule table). **Replaced:** `openrouter/deepseek/deepseek-v4-pro` (the
0423 snapshot) by `…-0813` (caveat g). **Not adopted, prices banked:** the
Qwen3.5-27B twin (caveat r) and GLM 5.3 on the Mistral key (caveat s). Table
now **32** keys = the 32-handle `api_models` selector one-to-one; caps suite
46/46 with B4 pointed at the new table before it was installed (B3 sees five
adaptive-only handles).

**Sanity check** — `estimate_cost` on `{prompt_tokens: 10000,
completion_tokens: 2000}` against the new table: Sonnet 5.5 $0.04 · Opus 5.5
$0.08 · V4.1 Flash $0.0054 · V4 Pro 0813 $0.02112 · V4 Flash 0731 $0.00704 ·
Qwen3.5-122B $0.00676 · Qwen3.5-397B $0.0125; the retired 0423 handle → $0
(and a day program cannot name it: it is off the menu).

**The gate itself was repaired on the way.** Its T3 check read the tool
return's text off the SSE stream, which HR-009 blanked on 2026-07-17, so every
model failed it; it now proves the read from the agent's stored history (keeping
every typed message — Letta splits one stored message into several that share
an id) and reports which provider served each step, from OpenRouter's own
generation record. `probes/probe_openrouter_fitness_units.py` pins both readers.

### Later the same day — GLM 5.3 through OpenRouter

Grant chose OpenRouter for GLM 5.3 once the Mistral-key route proved blocked
(caveat s). By then the gate had been made strict by three review rounds: T3's
evidence is T3's own `chamber_read` of `probe.txt` (bound to T3's run, the file
told by the decoded `filename` argument), a stored success whose text is exactly
the word.

| Handle | Gate | Served by (steps) | Tokens | Gate run cost |
|---|---|---|---:|---:|
| `openrouter/z-ai/glm-5.3` | PASS — stored T3 read of `probe.txt` exactly `ping` | Fireworks (6) | 24,154 | $0.0174 |

**Added** at 1.40 / 4.40 (the routing-rule table); not adaptive-only (it is not
an Anthropic handle), and no overlay line (the OpenRouter reply cap, caveat s).
Table now **33** keys = the 33-handle `api_models` selector one-to-one.
`estimate_cost` on the same sample turn: GLM 5.3 $0.0228.
