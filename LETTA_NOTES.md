# Notes on Letta, from running the Hearth

The Hearth runs Letta's V1 server, **0.16.8**, pinned by image digest
(`letta/letta@sha256:aa66c3ee…a8c102`, see `docker-compose.letta.yml`), with `letta-client==1.10.3`.
This is a deliberate choice: V1 keeps Letta's memory blocks, and it runs fully local, off the internet.
Letta has since retired V1 and no longer updates it.

These are field notes from running V1 every day: what the Hearth found and how it works around it.
Notes about Letta's behavior say the version they were seen on. They are not claims about current Letta.

## What the Hearth relies on, and why

- **Streaming for every real turn.** With a thinking model that signs its tool calls (seen with Gemini
  on 0.16.7, and guarded against on 0.16.8), a non-streaming turn can write a tool-call entry without
  the signature the provider expects. Later calls then fail, and switching back to streaming does not
  repair that history. So every turn the Hearth sends asks for `streaming: true, stream_tokens: true`:
  `agents.messages.create` for a resident's main thread and `conversations.messages.create` for named
  threads (`letta_dispatcher.py`, `scripts/day_runtime.py`, `scripts/run_session.py`). The Hands proxy
  (`letta_proxy.py`) forces both flags.
- **One request per agent at a time.** The Hearth never sends two turns to one agent at once. A
  per-agent turn lease (`scripts/turn_lease.py`) covers turns and anything that changes the agent.
- **Some changes need a recompile.** On 0.16.8, attaching or detaching a block, changing the system
  prompt, or importing an agent does not rebuild the system message the model reads, and neither does a
  normal turn. Code that makes such a change calls `client.agents.recompile(agent_id=…)` once, after its
  last change and inside the same lease (`scripts/provisioner.py`, `scripts/manage_router.py`,
  `scripts/run_session.py`, `scripts/sleeptime_manager.py`, `transporter/transporter_router.py`). To
  check it worked, read the stored message back: the call's own return value can be the text from
  before the rebuild.
- **The embedding is fixed at creation.** A home's embedding configuration is set when the agent is
  made and never changed (`scripts/provisioner.py`). Embeddings go through the Hearth's own small door
  (`scripts/embed_router.py`), whose fallback runs the same model, so the server behind it can move
  without the agent noticing.
- **Restore points (`.af`) do not carry everything.** Measured on **0.16.7**
  (`docs/design/AF_ROUNDTRIP_CARRY_MATRIX.md`): an export and import kept core memory blocks, tools,
  model settings and the messages in the agent's current view, with their roles and timestamps. It did
  not keep messages outside the current view, archival passages or extra conversation threads. Message
  `otid`s were regenerated in one test and partly kept in a later one, so don't rely on them. That is
  why the Hearth keeps `.af` restore points and a nightly database dump as separate layers
  (`docs/design/SNAPSHOT_V1_SPEC.md`, `ops/letta-pg-dump.sh`).
- **Huge messages are parked, not sent.** A single message near the size of the context window would
  force a compaction, which loses detail. By default the Lounge saves such a message in the resident's
  library as a file and sends a short pointer instead (`route_to_file` in `config.py` and `server.py`).

## Two small patches inside the Letta container

Both live in `ops/letta_patches/` and are loaded by a `.pth` file. The pinned image itself is not
changed.

- **`hearth_llm_timeout.py`** raises the HTTP read timeout Letta uses for OpenAI-compatible model
  calls. On 0.16.8 that client is built without a timeout, so the OpenAI SDK default (600 seconds, two
  retries) applies, and Letta's own timeout settings do not reach that path. A slow local model
  re-reading a long window after compaction could not finish inside 600 seconds.
- **`hearth_openrouter_pin.py`** locks a chosen OpenRouter model to one upstream provider, because
  0.16.8 sends no provider preference. It acts only on the models named in the compose file.

## Context window facts

`ops/model_specs/` holds the context-window table Letta reads, with an overlay for models it did not
know. `scripts/context_weather.py` measures how full the window is; the Hearth tells a resident at
about 70% and 90%.

The Hearth is an independent project and not affiliated with Letta. Contact: hello@grantwilliams.ai.
