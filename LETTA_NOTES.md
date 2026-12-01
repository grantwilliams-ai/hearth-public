# Notes on Letta, from running the Hearth

The Hearth runs Letta server **0.16.8**, pinned by image digest
(`letta/letta@sha256:aa66c3ee…a8c102`, see `docker-compose.letta.yml`), with `letta-client==1.10.3`.
These are things the Hearth found on that exact version and how it works around them. Later Letta
releases may behave differently; these notes are not claims about current Letta.

## What the Hearth relies on, and why

- **Streaming for every real turn.** On 0.16.8 the non-streaming message path can corrupt
  function-call history in a way that does not heal by switching back to streaming. Every turn the
  Hearth sends (`letta_dispatcher.py`, `scripts/day_runtime.py`, `letta_proxy.py`) uses
  `POST /v1/agents/{id}/messages` with `streaming: true, stream_tokens: true`.
- **One request per agent at a time.** `agents.messages.create` is not safe to call twice at once
  for the same agent. The Hearth holds a per-agent turn lease (`scripts/turn_lease.py`) across turns
  and across anything that changes the agent.
- **A change only reaches the model after a recompile.** Attaching or detaching a block, changing
  the system prompt, or importing an agent does not rebuild the system message the model reads on
  0.16.8, and neither does a normal turn. Code that makes such a change calls
  `client.agents.recompile(agent_id=…)` once, after its last change and inside the same lease
  (`scripts/provisioner.py`, `scripts/manage_router.py`, `scripts/run_session.py`,
  `scripts/sleeptime_manager.py`). To check it worked, read the stored message back; the call's own
  return value is the text from before the rebuild.
- **The embedding is fixed at creation.** A home's embedding configuration is set when the agent is
  made and never changed (`scripts/provisioner.py`). The Hearth routes embeddings through its own
  small door (`scripts/embed_router.py`) so the model behind it can move without the agent noticing,
  but the model weights never change.
- **Restore points (`.af`) do not carry everything.** The Hearth measured what an AgentFile export
  and import keeps and drops (`docs/design/AF_ROUNDTRIP_CARRY_MATRIX.md`): core memory blocks,
  the main message history, tools and model settings survived the round trip; archival passages and
  extra conversation threads did not, and message `otid`s were regenerated. So the Hearth keeps `.af` restore points and a
  nightly database dump as separate layers (`docs/design/SNAPSHOT_V1_SPEC.md`).
- **Compaction is lossy, so huge messages never reach it.** A single message near the context window
  would force a compaction. The Hearth parks such a message in the resident's library as a file and
  sends a short pointer instead (`route_to_file` in `config.py` and `server.py`).

## Two small patches inside the Letta container

Both live in `ops/letta_patches/` and are loaded by a `.pth` file. The pinned image itself is not
changed.

- **`hearth_llm_timeout.py`** raises the HTTP read timeout Letta uses for OpenAI-compatible model
  calls. On 0.16.8 that client is built without a timeout, so the OpenAI SDK default (600 seconds, two
  retries) applies, and the timeout settings Letta exposes do not reach that path. A slow local model
  re-reading a long window after compaction could not finish inside 600 seconds.
- **`hearth_openrouter_pin.py`** locks chosen OpenRouter models to one upstream provider, because
  0.16.8 passes no provider preference. It is off unless configured.

## Context window facts

`ops/model_specs/` holds the context-window table Letta reads, with an overlay for models it did not
know. `scripts/context_weather.py` measures how full the window is; the Hearth tells a resident at
about 70% and 90% (`docs/design/LOUNGE_THRESHOLDS_V1.md`).

## If you work on Letta

The Hearth is an independent project and not affiliated with Letta. If any of the above is useful
upstream, or wrong, an issue on this repository or a note to hello@grantwilliams.ai is welcome.
