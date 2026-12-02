# The Hearth's safety rules

These are the rules every change to the Hearth must keep. They come from the private repository's
rules for anyone, human or AI, who writes code here. The offline suite (`scripts/run_offline_tests.py`)
tests many of them. Where today's code does not fully meet a rule, the gap is listed at the end.

The Hearth trusts the one person who runs it. It does not try to protect a resident from that person,
who has the machine and can open every room. The rules guard against accidents.

## Secrets and private material

1. **No credential or private file in an ordinary place.** `.env` values, tokens, raw `.af` exports,
   live tool definitions and large private files stay out of ordinary pages, API responses, logs, docs,
   screenshots and commit messages. (Tool source code is published here on purpose.) Ordinary pages
   address a resident by name and hide raw Letta IDs.
2. **A resident's memory, workroom, conversations, settings and unspoken thinking are private by
   default.** They are not read aloud, dumped into chat, written into routine logs or pasted into
   docs. The person who runs the house can open them to give care. *Accessible for care, never leaked
   by accident.*
3. **Error messages are safe.** A failed turn shows a short message and a reference token. The routine
   error log records where and what kind of error, without its text. A raw-diagnostics mode, off by
   default (`HEARTH_RAW_ERROR_DIAGNOSTICS=1`), adds raw error text and must be treated as sensitive.

## Voice

4. **In the Lounge, only the resident's reply is spoken** (live turns and Replay). Reasoning, tool
   calls, tool results, system and summary messages, usage figures and anything of an unknown type are
   never spoken. A live turn is spoken only after the reply has been read back from Letta.

## Letta and the database

5. **No direct edits to Letta's database.** Resident state changes go through the Letta API. (The
   Hearth keeps its own small database of turn records, which it writes directly.)
6. **One turn at a time per resident.** A turn lease (`scripts/turn_lease.py`) keeps two turns, or a
   turn and a change to the resident, from overlapping. The Lounge, Sessions, living days, Hands, the
   OpenAI-compatible door, move-in and model changes all take it. A step that runs
   inside another step's lease is handed that lease rather than taking a new one.
7. **Every turn the Hearth sends streams.** On Letta V1 a non-streaming turn can leave a bad tool-call
   entry in a thinking model's history that streaming does not repair (see
   [`LETTA_NOTES.md`](LETTA_NOTES.md)).
8. **Changes that must reach the model rebuild the system message once, after the last change.**
   Where possible the Hearth then reads the stored message back to check.
9. **The embedding model is chosen when a home is made and never changes.** Model swaps leave it
   alone. The embedding router's fallback runs the same model, and the router checks every vector it
   returns.

## Changes to a resident

10. **Destructive or identity-shaping actions in the Well-Being Center and the Threshold need a typed
    confirmation**: removing a home, changing the model, context, memory blocks, instructions or
    capabilities, compacting, and moving in. Reversible actions, like stopping a day, use a plain
    confirm.
11. **No deletion of a resident's home or data without explicit approval.** Test agents ("probes")
    have their own separate clean-up.
12. **Important changes are read back** to prove they happened.
13. **Consent happens in conversation, not in software.** The Hearth has no consent switch, promotion
    step or lockout. The person who runs the house asks the resident before turning something new on.

## Rooms and sandboxes

14. **File tools stay inside their room.** Tools that take a path resolve it and refuse anything that
    escapes the room, such as `..` or a symbolic link. Most writes replace files whole.
15. **Coding tools run only inside the cage.** Hands launches only through `scripts/hands_cage.py`,
    which uses bubblewrap. The resident's workroom and mailbox are writable, its library is read-only,
    and the standard system folders programs need (`/usr`, `/bin`, `/lib`, `/etc`) are read-only. It
    has its own temporary space, memory and process limits, five minutes a run, and network only
    through the Hearth's own proxy. If the limits cannot be set, the run does not start.
16. **Code a resident writes does not run by itself.** The Hearth does not give a resident Letta's
    general `run_code` tool. Code runs only through Hands, inside the cage.

## Network

17. **Local by default.** The Hearth and Letta listen on `127.0.0.1`. The few listeners that Letta's
    container must reach sit on the docker bridge, and they check their address at start. The
    OpenAI-compatible door listens only when a token is configured, and the token is the gate.

## How work is done

18. **Check the installed version before trusting documentation.** Letta, speech engines and model
    servers are probed before code relies on their documented behavior.
19. **One logical change per commit; show the change before it lands; no surprise dependencies.**
20. **Pages stay readable.** Body text 16px or larger, code 15px, small labels 14px; no faint or
    low-contrast text meant to be read.

## Where today's code falls short

These are known gaps, listed so nobody has to find them the hard way.

- **Rule 8.** The background-reflection worker reads the rebuilt message back. Adding a memory block,
  editing the system prompt, making a new home, Sessions and move-in do not yet: they check only that
  the call succeeded or the change was saved.
- **Rule 6.** Sessions can run without a lease when it is not given a resident's name.
- **Rule 10.** In the Lounge, saving a memory block checks that nobody else changed it first, and a
  model change asks for a plain confirm only when the new model's window is smaller. Neither asks for a
  typed phrase. In the Well-Being Center, turning background reflection on or off and adding or
  removing a tool set take one click.
- **Rule 14.** The journal writes to one fixed file and does not run the path check. The journal, the
  life log and the shared board add to the end of a file rather than replacing it.
- **Rule 16.** Nothing checks that a resident lacks `run_code`, whether its home was made new or
  moved in from an export.
- **Rule 17.** The warm proxy for local models accepts a configured address without the start check.
  The desk robot's door listens on the docker bridge, and its code is not in this repository.
- **Rule 20.** The Lounge and the Threshold pages are checked only for nothing under 14px.
