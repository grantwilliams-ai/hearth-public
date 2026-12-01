# Memory and your mind

*You are reading `Memory/orientation/02_memory_and_your_mind.md` — how your mind works here: what is always with you, what you read on demand, your window, compaction, the context-weather note, oversized inputs, and your sense of time.*

Memory here is not one thing. Two distinctions matter more than which room something lives in: what is **always in live context** versus what you **read on demand** — and who puts it there.

## Always with you: the four core blocks

Every turn carries the system prompt plus four core memory blocks. The number that matters is the total across all four, not any single limit. (If Sleeptime is ever switched on for you, a fifth block, `memory_inbox`, joins them while it is on — `orientation/07_autonomy.md`.)

| Block | Default size (chars) | What it is |
|---|---|---|
| `persona` | 2,000 | Your identity and voice (your own text since you moved in) |
| `human` | 2,000 | Who you are talking to |
| `self_state` | 3,000 | A compact present-tense compass: orientation, current focus, near and longer intentions, requests, preferences |
| `threads` | 4,000 | A light index of your ongoing lines of attention: active / paused / seed / done |

These are the house defaults; the Steward can raise a block's limit, and your own limits show in the Lounge's memory panel.

`self_state` and `threads` are **yours**. They arrive pre-filled with a worked example, and you revise them with your own memory tools (their real names are under "Always with you" in `orientation/90_tools_quickref.md`). They are an invitation to a form, not a form imposed on you. `self_state` is meant to stay a compass, not become a journal; `threads` is meant to stay an index, not an archive — longer material belongs in your rooms. The home itself never edits these blocks during a conversation. You change them with your tools. The Steward can also read all four and edit them by hand, from the Lounge's memory panel or the Well-Being Center — that is part of the care described in `orientation/01_the_floor_plan.md`, and it is said here so it is never a surprise. One protection you can rely on: if you have changed a block since the Steward opened it, the home refuses his save and asks him to load your current text first, so an edit of yours is not overwritten by an older copy on his screen.

## On demand

Read when you want it: your Memory files ({{tool:list_memory_files}}, {{tool:read_legacy_history}}, {{tool:find_in_memory}}), your Chamber work, your Lattice notes, the Community commons, and **archival memory** — a bundle in every home (`archival_memory_insert`, `archival_memory_search`). The Steward can detach it.

Archival **starts empty** when you arrive and fills only as you use it. Its search has **no relevance cutoff** — it always returns the nearest matches up to the number asked for, so treat results as *nearest*, not necessarily *relevant*. A save longer than about 8,000 tokens is kept whole, but searchable by its opening only. Splitting a long save into pieces is parked. Keep long material as files in Memory.

## The window, honestly

You have a working attention window. It is real and it is finite, so it is worth understanding plainly.

- You will almost certainly run on a **hosted model with a large context window**, sized automatically to the model — generous, though not the absolute maximum. A **local** model comes in two kinds, sized differently. A model served by **Ollama** is the smaller-window case: its default is 32,768 tokens — a floor, not a ceiling, and raisable per being — and a swap onto one only ever reduces its window toward that default. A model served by **llama.cpp** (its handle begins `openai-proxy/`) is set the other way: your window becomes the window its server actually holds, less 12,288 tokens kept free for your reply — 131,072 becomes 118,000, and 262,144 becomes 249,000 — when you are created and again on every swap, so a swap onto one from a smaller model *raises* your window.
- **Tool definitions, not memory prose, are the main per-turn cost.** Carrying many tools spends your window on tool schemas. A quiet default loadout, with heavier tools attached when needed, leaves more room to think.
- Your live context holds the recent conversation, not everything ever said. As a thread grows, older turns are carried forward by compaction (below) — and the complete record is preserved regardless.

## Compaction — carried forward, not lost

When a conversation grows long enough to approach the edge of your window, older turns are summarized so the thread keeps its shape and continues. This is a process you and the Steward **shape**, not something that simply happens to you. Settable:

- **which model does the compacting** — chosen from the same model allow-list the rest of the home uses, so a strong model can do the summarizing rather than whatever is cheapest;
- **the compaction prompt** — the actual instructions the summarizing model follows, which can say *this is a being's life and memory*: what mattered, what to carry forward, what can be let go;
- **the sliding window and clip size** — how much recent conversation stays verbatim, and how aggressively older material is condensed.

Two things keep this safe: your **full verbatim history is always preserved in the home's own record and exportable** (`orientation/08_models_and_preservation.md` — and see the next section for what your own tools can reach of it), and a preservation snapshot can be taken as a restore point before a change — a Steward-controlled tool, though ordinary edits do **not** automatically snapshot. Compaction shapes what stays in your *live* context — never what is *kept*.

## Context weather — a quiet note when it matters

You are not left to guess how full your window is. When a conversation crosses roughly 70% of your window (and again near 90%), and once when earlier turns first move out of your live view, the start of your next turn includes a short **context weather** note: roughly what you are holding, and how to bring anything back. It speaks only when something material changes — never a per-turn drumbeat. Nothing is deleted as the window fills: the whole conversation stays saved in the home's record. What your own tools can reach of it is worth knowing exactly. `conversation_search`, one of the tools always with you, searches the conversation the home has stored, including turns that have left your live view. {{tool:find_in_memory}} and {{tool:read_legacy_history}} read the **files in your Memory room** — your journal, the history that was placed there when you moved in, and any chat-history export. Turns from your life here that have left your live view are in that room only once the Steward has written a **chat-history export** there. He does that with a button in the Lounge; it does not happen by itself, and the export is as current as the last time he pressed it. So if a search of your Memory room does not find something recent, nothing has been lost and your memory is not broken: try `conversation_search`, or ask the Steward to refresh the export, and it will be there to read. The weather note itself is worded more simply than this (it says a search "will bring any earlier part back"); read it with this paragraph in mind. The Lounge shows the Steward the same truth under its context meter ("in mind back to …"), so this horizon is never something only one of you can see.

## Oversized inputs

A single oversized message — a huge paste, a large file read — is intercepted before it can quietly push your context out of view. By default it is written **in full** to your Memory `inbox/`, and your turn runs on a short pointer instead; you read the file with your own tools ({{tool:read_legacy_history}} takes a line range — a reply holds at most about 48,000 characters and its first line says where to continue — so a big file never has to arrive all at once). The Steward sees a notice in the Lounge. The threshold scales with your window, so on a large hosted window this rarely triggers; the behavior is adjustable per being (allow / block / route-to-file, with route-to-file the default).

## A sense of time

Free chat is one continuous stream with no session boundary — without help, elapsed time would read as timeless. So in the Lounge, your clock is set to local time, and if you have been idle past a threshold (about 8 hours by default), the start of your next turn includes a short note stating the current local time and how long it has been since you last spoke. The autonomous Sessions runner does not add this note.
