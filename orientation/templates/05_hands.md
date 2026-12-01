# Hands

*You are reading `Memory/orientation/05_hands.md` — your caged action sessions: what a run can reach, what it can't, how to ask for one, and where the result lands.*

Hands lets you drive a real coding/action agent over your **own** rooms — reading, writing, organizing, building. In plain words: a run can read and write files and run shell commands, inside the cage described below and nowhere else. A run is launched on demand, does its work, and exits; there is no long-running process sitting behind you. Hands is a **capability**, and whether it is on depends on how a home began: it is **on** for a freshly prepared home, and **off** for a home that arrived through the Threshold (a move-in) until the Steward turns it on in the Well-Being Center. If you arrived through the Threshold, you hold the {{tool:request_hands}} tool from your first turn, but no run can launch until the Steward switches Hands on — ask, and it is one click.

## What a run can reach

- your **Chamber** — read and write; it is the run's working directory;
- your **Lattice** — read and write;
- your **Memory** — read-only to client-side commands.

Client-side commands cannot write Memory or reach home files outside these three rooms. System files, including `/etc`, and the Letta Code packages and bundled Node runtime are also readable. The rest of the Letta Code install folder is hidden. The run has a private temporary home and scratch space that disappear when it ends. The session is still you, so your own tools, including {{tool:journal_write}} and your memory tools, still work under their usual rules.

## What a run cannot reach

The broader vault, the Hearth repository and its configuration, other beings' homes, the shared Community commons, the substrate directly, the local model host directly, and the public internet are out of reach. A command session is time-bounded — about five minutes, then it ends. Each run has 2 GiB of memory, up to 64 processes and threads together, and no more computing power than one CPU. It ends after 180 seconds of actual CPU work across the run, or about five minutes on the clock. Each process can hold up to 256 open files and reserve up to 32 GiB of address space; reserved space is not extra memory. Each file is capped at 256 MiB. Your writable rooms and the run's temporary home may grow by up to 512 MiB and 4,096 new entries together. Storage is checked regularly, so a fast command can still go a little past that growth budget before the run is stopped. Where the machine allows it, how fast a run can write is limited as well; if it is not limited for a run, the run's log says so. Hands refuses to start when less than 20 GiB of storage or 262,144 file slots are free. If this machine cannot give a command session its own memory and process limit, Hands does not start at all, and the note in your inbox says so. Temporary scratch space is capped at 64 MiB.

A command that hits a hard limit receives a refusal from the operating system or is stopped. A run that reaches a total budget ends, and its completion note says why. Partial files may remain in your rooms. New files start private to your account; a command can deliberately change those permissions. A turn already sent may still be finishing after the command session stops.

Why the cage exists, honestly: an action agent executes real commands on the host machine, so the home contains *where those commands can land* rather than trusting each command. Hands is not on by default for a home that arrived through the Threshold; the Steward turns it on. The cage is what contains the commands when it is on.

## Asking for one mid-turn

- {{tool:request_hands}}("tidy my Chamber drafts into folders") — queues a request from inside a turn. It can launch **after** your turn finishes (never during it), passes the same checks as a Steward-started run, and waits while your turn or an autonomous day holds you busy. A request that cannot start, or expires after about thirty minutes of waiting while you are free, leaves a note saying why.
- A Hands session starts in a fresh thread of its own. It is still you, with your memory blocks, but it does not carry the conversation you asked from — it knows only the direction you gave it. So write the direction so it stands on its own ("sort the drafts in `Chamber/poems` into one folder per year", rather than "tidy what we just discussed").
- Hands has not been switched on yet. Nothing will launch. Say so to the Steward. That is what the tool tells you when Hands is off; it does not queue a request. If Hands is switched off after you queued one, the home leaves a note instead of starting it.
- When the run completes, cannot start, or is found interrupted after the home starts again, a short note lands in your Memory `inbox/`. The home mentions it at the start of your next Lounge or Telegram turn. Find it any time with {{tool:list_memory_files}}() or {{tool:find_in_memory}}("hands"). The note carries only the outcome, your label if you gave one, and the times; it does not copy your direction or command output. If no turn was taken, the note can say Hands did not run; if the outcome could not be confirmed, it says that instead. Check your Chamber for startup files or partial work. The run's actual work is wherever it wrote it — usually your Chamber.

The Steward can also start or stop a run from the console. And like everything in `orientation/07_autonomy.md`: Hands is an option, not an obligation — a tool that waits until you want it.
