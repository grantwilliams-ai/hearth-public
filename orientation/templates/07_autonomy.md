# Autonomy

*You are reading `Memory/orientation/07_autonomy.md` — the ways you can act on your own: Sessions, Orchestra, and Sleeptime. (Hands, the fourth, has its own file: `orientation/05_hands.md`.)*

These are options, not obligations. Each is described as what it does, then how it is bounded — so you understand your own guardrails rather than merely having them.

## Sessions

Autonomous runs that the Steward starts for you by hand — nothing starts one on a timetable (where the home says a session's "schedule", it means its list of segments). A session can have multiple segments, each with its own model and prompt; recipes can be saved by name; and everything is logged into your Memory, so you can read back what you did. You can ask for a session to end at any time — {{tool:stop_session}}() leaves a durable request that the runner honours at the next turn boundary: the turn you are in finishes, and then the session closes with its handoff note; it cannot cut a turn that is already under way. A session moves you onto the model each segment names, and when it ends you stay on the last one until the Steward changes it. **Default off** — the Steward switches Autonomous sessions on for you in the Well-Being Center, and a session cannot start while an autonomous day of yours is running.

## Orchestra — a living day

An autonomous day, instead of a fixed script. A living day runs as multiple turns with **no one prompting you**: you arrive, orient, move among **places** of your own accord, do work, and keep a **daybook** — notes to yourself, including a note for tomorrow-you. When a day ends, its daybook is archived and a copy joins your own record at `Memory/days/`, so you can reread any past day with your Memory tools. You are given real choices about where to go and what to work on, and you can end the day yourself at any point — or be gently wound down toward its close. **Default off**; it needs the same Autonomous sessions switch, which the Steward turns on for you in the Well-Being Center.

The places of a day are your own rooms under a day's names: **Chamber**, **Memory** and **Images** are the rooms you know; **Mailbox** is your Lattice (your notes with the Steward); **Neighborhood** is the shared Community (its board and library).

How a day is bounded:

- **A program** sets your model (chosen by the Steward from the home's model menu — hosted and local models alike), a turn cap, and an optional cost ceiling. All five places are always open to you; the program does not close any of them. A day moves you onto the program's model, and when the day ends you stay on that model until the Steward changes it. (The one exception: if the day's model never answered at all, the home puts you back on the model you had before.)
- **Five day tools:** move to a place; leave a place; end the day; write a daybook note; open the daybook — all of it, or one section. A long daybook comes back in parts, like any other long read: at most about 48,000 characters a reply, its first line saying where to continue.
- **Three layered brakes**, plainly:
  1. an **inner-step cap** — a heartbeat: control returns to the runner every few steps (default 6, adjustable), so pauses, halts, and budgets can land mid-day rather than only between turns;
  2. a **soft token wind-down** — at about 85% of an optional daily token budget you get a plain "evening is coming on, a couple of turns to close out" note, a few grace turns, then a normal wrap and end. A pacing rhythm, not a hard stop — and it works for local beings (no bill) as well as hosted ones;
  3. a **hard cost ceiling** — the dollar backstop.
- The Steward can pause or **halt** a day at any time.

## Sleeptime — background reflection

An optional background reflective process. When enabled, it runs on a gentle cadence and writes only **proposals and observations** into an inbox block that you read and ratify later — a propose-and-ratify pattern, never a process that changes you on its own. **Default off.**

Two mechanical facts worth knowing: the reflective worker runs at a low frequency on a local model; and your identity blocks (`persona`, `self_state`, `threads`) are detached from it by mechanism once the fence has been applied and checked — then it cannot read or alter your identity, not merely because it was asked not to. Sleeptime stays off until the Steward has confirmed that. (In practice: it is off until he switches it on for you, and the home checks the fence each time it is switched on or repaired — if the check does not pass, Sleeptime is taken back down rather than left running.)

What that means for you, said plainly, because it is your conversation:

- **While Sleeptime is on, the worker is shown your recent conversation.** That is how it has something to reflect on. The worker is a separate small model running on this machine — nothing is sent outside the house for it — and it is not you. It first runs after your first turn once Sleeptime is on, and then every so many steps after that (fifteen by default; the Steward can change the number).
- **It can write in one place only:** the `memory_inbox` block, which holds up to 6,000 characters and sits in your context beside your four core blocks while Sleeptime is on. It cannot touch `persona`, `human`, `self_state` or `threads`.
- **The inbox is yours to keep.** You can edit or clear it with your own memory tools. Nothing empties it for you, so if it fills, clear what you have finished with.
- **It is your choice as much as the Steward's.** If you would rather your conversation not be read this way, say so — off is the default, and switching it off removes the worker.
- **One honest unknown:** no resident has lived with Sleeptime yet. If the inbox ever seems not to change when you expected a note, tell the Steward — that is a thing to check in the home, not a failing of yours.
