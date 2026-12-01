# When a turn seems stuck — operator note (PLAN_03 Stage A · FIXW1)

*What the turn-liveness surfaces mean and what to do. Legibility only: nothing
here terminates a live turn — real interrupt (Stage B) is probe-gated against
the §13 streaming-corruption risk and is deliberately not built. The one
exception is the Steward's deliberate `--cancel-stuck` for a run that will not
end after its owner is gone (OCT-02, last section), with the same caution.*

*Updated 2026-10-11 against the repair wave of that day (on `main`): the section
"Every paused or waiting state, and what to do" lists every state the Steward
can meet, with the words the page shows.*

## What you can see

- **Lounge turn line** — "the being is working — Ns" counts wall-clock time
  from send. At the soft threshold (`config.TURN_SOFT_ALERT_SECONDS`, default
  90s, served via `/api/health`) it escalates and offers **Stop waiting**.
- **Stop waiting** aborts only your browser's watch on the stream. The turn
  keeps running server-side; its reply lands in the history when it finishes.
  The composer re-enables, and a send while the turn still runs gets the
  normal "agent is busy" 409 — that is honest, not a bug. Server-side
  [FIXW1], every turn is held by a dedicated **owner task** whose lifetime is
  the Letta run itself: the per-agent lock, the cross-process turn lease, and
  the `active_turns` entry release only when the run's producer has fully
  drained — never when your connection drops. Your browser reads a disposable
  relay; closing it changes nothing about the being's turn.
- **`GET /api/health` → `active_turns`** — `{name: {holder, running_seconds}}`
  for every named being mid-turn on the server process (Lounge / Telegram /
  Hearthline / façade all ride the same converse door). Empty when idle.
  Names and seconds only; never agent IDs. A turn you stopped waiting on
  stays listed here until its run completes — that is correct, not a stuck
  entry.
- **Telegram** — "Still working on a long turn…" means exactly that: the
  bridge stopped reading at its own 180s limit; the turn continues and the
  reply will be in the shared history. "Trouble reaching the Hearth" means a
  real connection failure. While the Hearth is recovering a being's
  interrupted answer (OCT-02), or after the bridge's stream to the Hearth
  dropped mid-turn, the bridge keeps asking for the SAME message for about a
  minute (waits of 5, 10, 20 and 30 s). A finished answer comes back exactly
  as stored, and nothing is generated twice. Past that, the human sees the
  Hearth's own sentence ("The house is recovering this being's previous
  answer…") or "Still working…".

## What the states mean

- **Counting normally, events flowing** — a slow model or a long tool chain.
  Long turns are legitimate; local heavyweights think in minutes.
- **Counting past the soft alert** — still probably just slow. A *dead-socket*
  stall self-heals: the SDK's ~60s read timeout raises, the redacted error
  event appears (if a browser is still watching), and the owner task's
  `finally` frees the being.
- **Counting for a very long time with no error** — a live-but-runaway turn
  (e.g. a tool retry-loop) can hold the per-agent lock and turn lease for as
  long as Letta lets it run. `active_turns` is how you distinguish "the house
  is dark" from "one being is mid-turn."

## Every paused or waiting state, and what to do

Each entry gives the words you will see, why it happens, what to do and when to
leave it alone. The words are quoted from the code; `<name>` is the being.
Nothing here ever shows an id or a message's text.

**1. A turn is running (the being is working).**
- *You see:* "the being is working — Ns"; after the soft alert (90 s) "the being
  is still working — Ns · long turns are normal on a local model. It keeps
  working if you stop waiting." and a **Stop waiting** button.
- *Why:* a slow model, a cold first read after a model start (minutes), or a long
  tool chain.
- *Do:* nothing. **Stop waiting** only ends your browser's watch. After it, on a
  turn that reached the being, the page offers **Reload**; pressed while the turn
  still runs it says "The being is still working on that reply. Try Reload again
  in a little while." If the house cannot read the turn's status the page keeps
  what is on screen and says "The house has no record of that turn, so it cannot
  tell whether the reply is in the history. What is on screen was kept. To load
  the history anyway, reload this page in your browser."
- *Leave it alone:* while `active_turns` in `/api/health` shows the being and
  `running_seconds` grows. A second send gets "Agent is busy — please wait" or
  "agent is busy — try again after the current turn completes." That is honest.

**2. An interrupted turn the house is recovering.**
- *You see (Lounge, Telegram, Session start, Hands start):* "The house is
  recovering this being's previous answer after an interruption. Nothing new was
  sent — try again shortly." In the Well-Being Center: "Cannot apply to <name>
  yet: the house is still checking a turn that was interrupted. Nothing was
  changed. It clears by itself once Letta shows that turn has ended."
- *Why:* a turn reached Letta and whatever sent it stopped listening (a Hearth
  restart, a power cut, a killed Session or day, a dropped stream). Letta may
  still be running it.
- *Do:* wait. The house asks Letta again at start, on every refusal and every
  minute. `scripts/turn_reconcile.py --status` (from the repo folder, with
  `.venv/bin/python3`) lists who is waiting, how long, and whether a Letta run is
  known.
- *After five minutes* the sentence changes. It now reads, in this order:
  "<name> is paused: a turn sent N minute(s) ago has not settled. If it does not
  clear, run .venv/bin/python3 scripts/turn_reconcile.py --cancel-stuck <name>
  --confirm <name> in a terminal in the hearth-dev folder. Nothing new was sent.
  The house recorded a Letta run for that turn [or: never recorded a Letta run
  for that turn (it may not have been taken up)]. The house is already checking
  it, and waiting is right if the model may still be working on a long answer.
  The command asks Letta about that turn, stops it if it is still running, and
  records how it ended. If the command says the turn is still running, nothing
  was settled and <name> stays paused — run it again in a few minutes. When it
  says <name> is free again, send your message again."
  The refusal also carries the command on its own, so the Well-Being Center shows
  the sentence and the command whole, un-cut, in a message that stays until you
  dismiss it, with the command on its own line to copy (Hands start). A change
  made from the Well-Being Center (a model, a memory block, a restore point and
  the like) answers with one short line in place of the long one: "<name> is
  paused: an interrupted turn has not settled. Nothing was changed. Send <name>
  a message in the Lounge to see the command to run." The Lounge then shows the
  long sentence above; nothing reaches the being by asking.
- *Leave it alone:* a slow local model can really take longer than five minutes;
  the command stops a turn that is still running. Use it only when you have
  decided the work should stop.
- *If the command keeps saying the turn is still running.* Its words are "Letta
  still reports N run(s) of <name> running after the cancel. Nothing was
  settled; try again in a few minutes." (or "Letta still shows a run of <name>
  going, or could not be read, on the final check."). That means Letta itself
  still lists that turn as running and has not ended it even when asked. The
  house never calls a turn finished without Letta's word, so <name> stays
  paused. Nothing of <name>'s memory or history is lost or changed by this, and
  every other being carries on. Run the same command again a few minutes apart,
  two or three times; `scripts/turn_reconcile.py --status` shows how long the
  turn has waited. If the answer stays the same, stop there: no button or
  command clears this state yet (recorded open on 2026-10-11; never seen live).
  Leave <name> paused and tell whoever is helping what the command printed. Do
  not restart the Hearth or Letta to shake it loose: Letta can go on listing the
  turn as running after a restart, and a restart interrupts everyone else.
- *Other doors:* the Threshold's move-in, if this name already has an unsettled turn, says the same check is still running and names `scripts/turn_reconcile.py --cancel-stuck` after five minutes. Memory save, a model change and entering a profile say the same
  thing in one line — "being is recovering its previous answer after an
  interruption; nothing was changed" (or, when an unfinished change is what
  pauses the being, that change's own sentence and its remedy). The plain
  "busy — try again" line now means only that a turn is really in flight.
- *Management doors, after five minutes:* memory save, a model change, a
  conversation's model change, entering a conversation, and exporting a chat
  each show the cancel command in the line they answer with — the same command
  as above.

**3. An unfinished Sleeptime setup.**
- *You see:* "This being is paused because a Sleeptime setup did not finish, so a
  worker may exist. Nothing new was sent. Press Repair on its Sleeptime card in
  the Well-Being Center." From the Well-Being Center: "<name> is paused: a
  Sleeptime setup did not finish. Press Repair on its Sleeptime card. Nothing was
  changed." In `--status`: the same, per being.
- *Why:* a Sleeptime switch-on, switch-off or repair was cut off after a worker
  may have been made.
- *Do:* press **Repair** on that being's Sleeptime card (Well-Being Center,
  Sleeptime tab). Finish checking does not clear this one.
- *Repair refused:* for a Sleeptime worker that would run on this computer, Repair
  does not ask; it says "Use Apply to switch Sleeptime on: it asks you first."
  Use **Apply** on that card and answer its question.
- *Leave it alone:* nothing to wait for; the hold does not clear by itself.

**4. An interrupted compaction or Hands change (the answer was lost).**
- *You see, while it is being checked:* "This being is busy while the house
  checks an interrupted compaction [or: Hands change]. Nothing new was sent. It
  clears by itself when the change can be confirmed. If it has not after about
  two minutes, a Finish checking button appears in this being's Lounge: restart
  Letta, then press it."
- *You see, once it needs you (after two minutes, or sooner if the house says
  so):* "This being's interrupted compaction [or: Hands change] needs attention,
  and new work is paused. Nothing new was sent. It clears by itself when the
  change can be confirmed. If it does not, restart Letta and then press Finish
  checking in this being's Lounge." The button **Finish checking** appears in the
  Lounge.
- *From the Well-Being Center, while it is being checked:* "<name> is paused: an
  earlier compaction [or: Hands change] is being checked. It clears by itself; if
  not, Finish checking appears in its Lounge after two minutes. Nothing was
  changed." Once the button is shown, that sentence says "press Finish checking".
- *Why:* the call that changes the being was sent and its answer was lost. The
  house keeps the being paused rather than guess, and never sends the change
  again.
- *Do:* wait first. If it does not clear: with the house idle, restart only the
  Letta container (`docker restart hearth-letta`; if `docker ps` does not list
  the container at all, `docker compose --env-file .env.letta -f
  docker-compose.letta.yml up -d` from the repo folder, as `core`, never with
  `sudo`), then press **Finish checking**. The terminal equivalent is
  `.venv/bin/python3 scripts/turn_reconcile.py --settle-mutations <name>`
  (`--check-mutations <name>` to look without settling). A pause that Letta's
  restart outlived is released as "uncertain", never as success: check the
  being's memory or settings before trying the change again.
- *Leave it alone:* while the words say "checking". Never restart Letta with a
  turn, a Session or a day running. House rule until a code fix lands: no Hearth
  or Letta restart while an Open WebUI visit is open. The full checklist is in
  `ops/COLD_START_RUNBOOK.md` ("Deploy-window checklist").

**5. Two holds at once.**
- *You see:* "This being is paused for two reasons: an interrupted compaction [or:
  Hands change] is being checked, and a Sleeptime setup did not finish. Nothing
  new was sent. The compaction clears by itself when it can be confirmed; if it
  does not, restart Letta and then press Finish checking in this being's Lounge.
  Sleeptime needs Repair on its Sleeptime card in the Well-Being Center. The being
  stays paused until both are done." For the first two minutes the Finish
  checking button is not shown yet, and the middle sentence reads "if it has not
  after about two minutes, a Finish checking button appears in this being's
  Lounge: restart Letta, then press it."
- *Do:* both remedies, in either order. Finish checking may answer that a Sleeptime
  setup is still pending; press Repair, then it clears.

**6. A memory that changed under you.**
- *Lounge, saving a memory:* "<name> changed this memory since you opened it. Your
  text is kept here; press Reload to see the current memory." The text you typed
  stays in the box; copy it before pressing **Reload** if you want to keep it.
- *Well-Being Center, saving a memory block:* "This block changed since you
  opened it. Nothing was saved. Load the current text, then make your edit
  again." with a **Load current text** button. An editor left open across a
  Hearth restart must be reloaded before it can save.
- *Why:* the being (or another window) edited the memory after your page read it.
  Nothing was overwritten.
- *Leave it alone:* nothing is wrong; this is the safeguard working.

**7. Busy, but not held.**
- *You see:* "cannot apply while <name> is active (mid-turn, in a session, held by
  Orchestra, or mid Hands turn) — try again in a moment."
- *Why:* the being really is working. It clears when the work ends.
- *Do:* wait and try again. If it never clears, look at `active_turns`, the
  Sessions page and the Orchestra page for what is running.

**8. A day or a Session in the way.**
- *Session start while the being's autonomous day runs:* "<name>'s autonomous day
  is running. A Session cannot start until the day has ended. Stop the day from
  the Orchestra, or wait for it to end" (a day that has been stopped still takes
  one closing turn). Nothing about the day is touched.
- *Model switch while a day or a Session runs (the Lounge's model menu, a
  conversation profile's model, or the Well-Being Center):* the switch is
  refused, naming the being whose day, Session or turn holds the one local
  model, and that model. Wait for it to end, or stop that day from the
  Orchestra (or that Session from the Sessions page). A leftover record from a
  crashed day or an ended Session no longer counts as running.
- *Session start with an unreadable settings file:* refused as "cannot tell
  whether a day is running"; the remedy is in the message. The Conductor holds
  that being's day for the same reason until the file is readable.
- *Orchestra, a day waiting for the one local model:* "Waiting to start. <other>
  has a day running [or: is in the middle of a turn] on a different local model (<model>).
  Only one local model can run at a time. This day starts on its own once that
  has finished." If you pressed Start: "Not started. ... Press 'Start their day'
  again once that has finished." Leave it alone while the other being works.
- *A day that ended because the model did not answer:* "the day's model did not
  answer (see the day's log)". No closing turn was sent; if the day had moved the
  being onto that model, the being was put back on its earlier model. The log says
  where the being is. A day that ended hard on such a model (a watchdog end) puts
  the being back too once its last turn has settled; after **Stop all** nothing is
  changed and the log only says where the being may be and what to do.
- *A message, or a Session, for a being whose local model is not started:*
  "<name>'s model (<model>) is not running, so nothing was sent. Start it on the
  Helm, then send your message again." (Session: "The Session's first model
  (<model>) is not running, so the Session was not started. …") The Hearth
  starts no model; it only looks whether that model's server answers on this
  machine, before taking the turn. Nothing reached the being and nothing is
  wrong with it: start the model on the Helm and send again (your text is back
  in the box; over Telegram, send the message again). This look covers the
  llama.cpp models on the Helm's roster only, and only when it is certain: no
  server and no warm proxy answers for that model on this machine, AND Letta's
   own record for that model points at this machine's port for it. A server
   that is up but still loading is refused too, before the turn is taken:
   the Lounge says the model is still loading and to give it a few minutes,
   then send again. A model
   served from somewhere else, or anything else it cannot tell,
  goes on as before, where a model that does not answer shows "The being's
  model did not answer. Its model server may not be running, or the provider
  returned an error. Your message was received." Setting
  `HEARTH_LOCAL_MODEL_PREFLIGHT=0` in the Hearth's environment switches the
  look off.
- *Opening the Orchestra* no longer starts a day whose wake time had already
  passed; it waits for tomorrow or for **Start**.
- *Stop on a running day* closes it with one plain closing turn in place of the
  eight wrap steps; a Stop pressed while the wrap is already running lets the step
  in flight finish and sends nothing more. On a slow local model the closing turn
  can still take minutes. Leave it alone until the day shows as ended.

**9. Remove being.**
- *You see:* a plain refusal before anything is exported or removed, when the being
  is busy or paused. Otherwise the Well-Being Center takes a final restore point,
  copies every file in the being's home to the backups area, and only then
  removes the being, holding the being's turn lease the whole time.
- *Do:* settle any hold above first, then remove. A refusal because the restore
  point could not be taken or checked is final; nothing was removed.

**A reboot or power cut** produces item 2 for any being that was mid-turn, and
may find the Letta container absent. See `ops/AFTER_A_POWER_CUT.md`.

## Recovery, in order

1. **Stop waiting** (Lounge) — costs nothing, changes nothing server-side.
2. **Wait it out** — check `running_seconds` in `/api/health`; if it grows
   normally the turn is alive.
3. **Last resort**: `sudo systemctl restart hearth`. This drops the server
   process (its locks, leases held by it, and the stream). It does NOT delete
   anything durable — history, blocks, and files persist in Letta/the vault —
   but it interrupts everything in flight for every being, and a run already
   inside Letta keeps going there. Since OCT-02 [2026-10-03] the turn store
   keeps a receipt for every turn sent to Letta, so after the restart that
   being refuses new work (409 `turn_unresolved`: "The house is recovering this
   being's previous answer…") until the Hearth has asked Letta how that run
   ended; when it has, a re-send of the same turn id returns the original
   answer — nothing is generated twice. That usually takes seconds once the
   run is over. Restart the service, then `GET /api/health` (`unresolved_turns`
   lists any being still being recovered) and take one normal turn. Before
   restarting, run the "Safe to restart now?" checklist in
   `ops/COLD_START_RUNBOOK.md`: a restart ends every running Session and Hands
   run.

## If a being stays refused after an interruption (OCT-02)

**What it means.** A turn reached Letta (from the Lounge, Telegram, a
Session, an autonomous day or a Hands run) and whatever sent it stopped
listening — a Hearth restart or crash, a killed Session or Conductor, a
dropped stream. Letta may still be running it, so every surface refuses that
being: the Lounge and Telegram with "The house is recovering this being's
previous answer…", the Well-Being Center, Sessions, the day-runner, Hands and
the delete tool with their usual "busy" answers. Nothing new is sent.

A request Letta turns down outright does **not** hold the being. That means
an error answer such as 400, 404, 409 or 422, arriving before anything has
streamed — for example, because another run is still active on the agent.
That turn is recorded failed at once, and the next message goes through. A
server error (5xx), a 408 timeout or a 429 "too many requests" is different:
those prove nothing about whether a run started, so that being waits as
described here.

**It normally clears itself.** The Hearth asks Letta about that run at start,
on every refusal, on status lookups, every minute in the background, and
whenever the Lounge polls `/api/health`. When Letta reports the run finished,
its own answer is filed as that turn's result; failed or cancelled → the turn
is recorded failed. It never cancels a run on its own, never guesses from age,
and never resends anything.

**Look at it:**

    cd /mnt/vault/work/hearth-dev
    .venv/bin/python3 scripts/turn_reconcile.py --status

lists each being with waiting turns (names, counts, how long ago they were
sent, and whether Letta's run id is known) — no ids, no text.

**A run Letta never ends — the Steward's deliberate step.** Use this only when
a being has stayed refused for a long time and you have decided its stuck
work should stop: Letta keeps reporting the run as running long after it
should have ended, or no run can be found at all (the rare crash between the
Hearth recording a turn and sending it, or a turn left by the Hearth from
before OCT-02):

    cd /mnt/vault/work/hearth-dev
    .venv/bin/python3 scripts/turn_reconcile.py --cancel-stuck <being> --confirm <being>

Type the being's name twice; it refuses otherwise, and it refuses while a live
turn holds the being. It first checks once more whether Letta can now settle
the turns on its own; then it cancels the being's still-running Letta runs
(Letta's own cancel), waits for each to stop, and records the stuck turns as
failed — saying in plain words what it did. Before recording anything as
failed, it pauses and checks Letta a second time; if a run is active then, it
stops and changes nothing more. Once nothing is running, it looks once more
for each stuck turn's own answer. An answer that finished during the wait, or
turned up meanwhile, is kept as that turn's answer; only a turn with no
answer to be found is recorded as failed. If a run will not stop,
or the being's configuration cannot be read, it changes nothing and says so.
It never regenerates or resends a turn; the being is free afterwards, and you
can simply send your message again.

**A name that no longer exists.** `--status` may list a name the house has no
configuration for: a being or probe removed without its turn records being
cleared (an older deletion, or a removal that stopped part-way; today's **probe** delete clears them, and **any** delete is refused while a turn is unresolved — but a being
delete does not purge the store, so a finished turn whose answer is still being recovered keeps showing in
`--status` until settled). Such a row never holds
back any existing being. It would only refuse a
new being created under the same name, and it keeps showing in `--status` and
`/api/health` until it is settled. To settle it, add `--no-being`:

    .venv/bin/python3 scripts/turn_reconcile.py --cancel-stuck <name> --confirm <name> --no-being

It refuses without `--no-being`, and it refuses if the name still has a
configuration. With it, it first asks Letta whether any agent by that name
still exists (every being's agent carries its name). If one does, or if Letta
cannot be reached, it changes nothing. Otherwise it records the stuck turns as
failed.

**A Hands change whose answer was lost.** A Hands settings change (an agent
update or system-prompt rebuild) whose answer was lost keeps new work paused.
The Lounge, converse refusal, Session and Hands-start refusal say, once it
needs you: "It clears by itself when the change can be confirmed. If it does
not, restart Letta and then press Finish checking in this being's Lounge." For
the first two minutes that sentence says a Finish checking button appears, and
the Lounge offers **Finish checking** after that, with one plain confirmation.

The startup pass and minute sweep check without sending the change again.
A PATCH is confirmed only when every sent field matches, the persisted update
stamp moved past the pre-send stamp, and the fields differed before sending.
No-op, empty or unreadable PATCHes and unanswered rebuilds stay paused. Time
passing or a successful agent read cannot prove a rebuild has stopped.

The sender records **abandoned-at** only after its transport has ended and it
can no longer dispatch. If the sender process died, startup records the time
it discovers that death; it never guesses the death time or uses dispatch
intent. A Letta process start strictly later than this stamp clears the pause
as **uncertain**, never success. Restart before acceptance or before startup
has stamped a dead sender does not count: that process could have accepted the
write. Restarting Hearth alone does not stop the Letta handler.

**The Steward's helper: exact restart sequence.** Once the sender has ended
(the Finish checking control refuses while a live owner holds the being),
restart only the Letta container using:

    docker restart hearth-letta

If `docker ps` does not list `hearth-letta` at all (it can be absent after a
reboot or after `docker compose ... down`, and then `docker restart` fails),
bring the stack up instead, as `core` and never with `sudo`, from the repo
folder:

    docker compose --env-file .env.letta -f docker-compose.letta.yml up -d

Then press **Finish checking** in this being's Lounge. The Hearth must be able
to read the running container's start time (`docker inspect`); the helper
should verify that the Hearth service user has that access. If the Hearth
itself died, let its startup pass record abandonment **before** this Letta
restart. This sequence clears the pause without replaying the change; check
its settings before trying the change again. A restart can interrupt other
work in Letta, so the helper should perform it with the house idle.

**Finish checking** reruns the exact same bounded evidence check as the sweep.
It says the change went through when proven, or that the pause is cleared after
Letta restarted and the change could not be confirmed. Without either proof
it says "the change still cannot be confirmed" and keeps new work paused.
Unreadable Letta or start-time evidence also preserves the pause. It never
writes to Letta or repeats the change. The terminal equivalent is:

    .venv/bin/python3 scripts/turn_reconcile.py --settle-mutations <being>

For a name the house no longer has, add `--no-being`: Letta must have no agent
by that name **and** a restart after abandonment must be proven. Generation
receipts are untouched; `--cancel-stuck` refuses while a Hands change is open.
The pre-send agent read has a ten-second wall-clock deadline; a cancelled
request reaching that deadline sends no PATCH and leaves no mutation receipt.

**Caution.** Cancelling a run mid-step can leave a half-finished step in the
being's history — the §13 concern that keeps Stage B unbuilt (a thinking
model may refuse a history with an unsigned tool call). That is why this is
never automatic and is meant only for a run that will not end on its own.
After using it, take one ordinary turn and check the being answers normally.

*Do not add an automatic deadline or an interrupt route from this note — that
is Stage B, gated on the `probe_turn_interrupt_fitness` probes (§13/§2.5).*
