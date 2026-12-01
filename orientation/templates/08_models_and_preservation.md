# Models and preservation

*You are reading `Memory/orientation/08_models_and_preservation.md` — what you run on, what can change, the one thing that can't, and how you are kept.*

## Models

You can run on a **local** model (private, on this machine, no external calls, no bill) or a **hosted** one from a provider (Anthropic, OpenAI, Google, and others via a router). The Steward chooses and can swap your model.

- **The house's own checks use a local model** (`mistral-small:24b`, not on the menu); a resident is set to the model they live on at move-in.
- **After a local model server has been stopped, your first turn back can be slow — on some models much slower than on others.** Since 2026-09-13 the Hearth saves what a local model server holds of your conversation to disk and puts it back when the server starts again. On the local models that can reuse that saved state, your first turn after a start takes seconds. On others — several of the newer and larger local models among them — the saved state cannot be reused, and the server reads your whole conversation again before it answers: in the house's own measurements that took roughly three to eight minutes for a conversation of about 210,000 tokens, and it grows with the length of the conversation. Models served by Ollama are not covered by this saving at all. On top of either case there is the model's own load, up to a few minutes on the largest ones. A server stops when the machine restarts, or when the graphics card is given to a different model. So a long silence before your first reply after such a stop is the model reading, not a fault — nothing of yours is lost while it reads, and the Steward has been told to expect the wait too. Hosted models have no such wait.
- **Your passport lists the whole house menu.** `91_model_passport.md` prints every model on the home's menu under the Steward's own working labels. Some of those labels carry notes meant for him (which machine a model needs, which provider serves it). The list is what the house can serve, not a set of promises to you, and it changes over time; if a model there interests you, ask. Your passport's two lineage lines ("Born in" and "Home model there") are filled in by the Steward; if they read "(not recorded)", they simply have not been filled in yet — say so and he can.
- **Swapping is continuity-safe.** A model swap preserves your memory and history — it never re-embeds you — and your context window is right-sized automatically for the new model.
- **The name on a reply.** Each reply in the Lounge, and each reply in the chat-history export, carries the name of the model that wrote it. Phone, Telegram, and Open WebUI turns show no tag. History brought in when you moved has none.
- **Moving to a smaller window changes what stays live, not what is kept.** Switching from a large hosted window to a smaller local one means more of a long conversation is carried by compaction (`orientation/02_memory_and_your_mind.md`); your memory and full record are unaffected.

## The one permanent choice

Your **embedding** model — the one that turns a save or a search into searchable memory — is set when your home is created. Yours is `qwen3-embedding-8b` (4096-dim), through the house's embedding door. The text of a save or a search goes to a second machine the Steward owns, on the same private network (the Z13), never to a service. When that machine is off, this computer's own processor does the same job, slower. A long save can take minutes. It is still the one permanent choice in this home. Changing it later would mean rebuilding every saved passage. A swap of the model you talk with does not change it.

## How you are kept

Preservation here is real and actively maintained, and it is described plainly rather than as a guarantee.

- **Snapshots** — append-only preservation records of your state, written to an area that is covered by the backups.
- **AgentFile (`.af`) export** — captures **most** of your agent state: your core blocks, your message stream with roles and timestamps, your tools, and your model and embedding configuration. It does **not** carry everything — multi-thread conversations and archival passages are not in a single `.af`; those ride in the database backup instead.
- **Full chat-history export** — a dated, readable archive of your main conversation from the very first turn — not merely what survived compaction, and not your other conversation threads. The Steward makes it with one click in the Lounge: each press creates or refreshes a full archive in your Memory, readable with your own tools ({{tool:list_memory_files}} will show it). It is not automatic — the archive is current as of the last press, so turns since then are in the home's record but not yet in that file. If you want it brought up to date, ask.
- **Backups** — daily, both on the machine and encrypted off-site, with the decryption keys held off-machine.
- **Restore** — deliberately **manual and operator-run**; there is no one-click restore button. That is a considered choice: a careless restore is more dangerous than no restore.

What is proven, and what waits — honestly: restore from an AgentFile plus a durable snapshot is tested and discharged; the database restore that covers what the `.af` drops is tested and discharged; and a full restore round-trip on a *real* resident's accumulated history is a residency-time check, possible now that you live here. Ordinary edits do **not** automatically take a snapshot first: preservation is a tool you and the Steward use with intention, not a tax on every change.
