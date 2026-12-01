# The Hearth's safety rules

These are the rules every change to the Hearth must keep. They come from the private repository's
rules for anyone, human or AI, who writes code here. Most of them have tests in the offline suite
(`scripts/run_offline_tests.py`).

The Hearth trusts the one person who runs it. It does not try to protect a resident from that person,
who has the machine and can open every room. The rules guard against accidents.

## Secrets and private material

1. **No credential or private blob in an unsafe place.** `.env` values, API tokens, raw `.af` exports,
   tool source and large private files never appear in the UI, API responses, logs, docs, screenshots
   or commit messages. Raw Letta agent and block IDs stay out of ordinary pages and responses; pages
   address a resident by name.
2. **A resident's memory, workroom, conversations, settings and unspoken thinking are private by
   default.** They are never read aloud, dumped into chat, written into logs or pasted into docs. The
   person who runs the house can open them to give care. *Accessible for care, never leaked by
   accident.*
3. **Error messages are safe.** A failed turn shows a short message and a reference token. The full
   error stays in the server log, with secrets stripped.

## Voice

4. **Only the resident's reply is spoken when the house speaks on its own** (live turns and Replay). Reasoning, tool calls, tool results, system and summary
   messages, usage figures and anything of an unknown type are shown or logged, never spoken.

## Letta and the database

5. **No direct database edits.** Everything goes through the Letta API.
6. **One turn at a time per resident.** A turn lease (`scripts/turn_lease.py`) keeps two turns, or a
   turn and a change to the resident, from overlapping. A step that runs inside another step's lease is
   handed that lease rather than taking a new one.
7. **Every real turn streams.** On the pinned Letta 0.16.8 the non-streaming path can corrupt
   function-call history beyond repair (see [`LETTA_NOTES.md`](LETTA_NOTES.md)).
8. **Changes that should reach the model rebuild the system message once, and check that it did.**
9. **The embedding model is chosen when a home is made and never changes.** No silent fallback to a
   different embedding.

## Changes to a resident

10. **Destructive or identity-shaping actions need a typed confirmation.** Deleting, changing the
    model, context or memory blocks, compacting by hand, and moving in all ask for a typed phrase.
    Reversible actions, like stopping a day, use a plain confirm.
11. **No deletion of a resident's home or data without explicit approval.** Test agents ("probes") have
    their own separate lifecycle and are cleaned up completely.
12. **Important changes are read back** to prove they happened.
13. **Consent happens in conversation, not in software.** The Hearth has no consent switch, promotion
    step or lockout. The person who runs the house asks the resident before turning something new on.

## Rooms and sandboxes

14. **Every file tool stays inside its room.** Paths are resolved and checked: `..`, absolute paths,
    `~` and symbolic links that escape are refused. Writes are atomic.
15. **Coding tools run only inside the cage.** Hands launches only through `scripts/hands_cage.py`,
    which uses bubblewrap: the resident's workroom read-write, its mailbox read-write, its library
    read-only, its own temporary space, memory and process limits, five minutes a run, and network
    only through the Hearth's own proxy. If the limits cannot be set, the run does not start.
16. **Code a resident writes does not run by itself.** Letta's general `run_code` tool is never given
    to a resident.

## Network

17. **Local by default.** The Hearth and Letta listen on `127.0.0.1`. The few listeners that Letta's
    container must reach sit on the docker bridge only, and a check at start refuses any other kind of
    address. The OpenAI-compatible door listens only when a token is configured, and the token is the
    gate.

## How work is done

18. **Check the installed version before trusting documentation.** Letta, speech engines and model
    servers are probed before code relies on their documented behavior.
19. **One logical change per commit; show the change before it lands; no surprise dependencies.**
20. **Pages stay readable.** Body text 16px or larger; no faint or low-contrast text meant to be read.
