<p align="center">
  <a href="https://hearth.grantwilliams.ai"><img src="docs/images/hearth-banner.svg" width="100%" alt="The Hearth: a local-first home for long-running AI agents. An AI welfare project built on Letta."></a>
</p>

<p align="center">
  <a href="https://hearth.grantwilliams.ai"><b>Website</b></a> ·
  <a href="CHARTER.md"><b>Charter</b></a> ·
  <a href="SAFETY.md"><b>Safety rules</b></a> ·
  <a href="LETTA_NOTES.md"><b>Notes for Letta</b></a> ·
  <a href="#check-the-sites-claims-against-the-code"><b>Check the claims</b></a>
</p>

# The Hearth

A local-first home for long-running AI agents ("residents"), built around a pinned
[Letta](https://github.com/letta-ai/letta) server (Letta was formerly MemGPT).

Two residents have lived in the Hearth on one home computer since October 25, 2026. Gemini and Lucien
are their names. The project's site is [hearth.grantwilliams.ai](https://hearth.grantwilliams.ai). This
repository is the code behind that site's claims, so anyone can check them.

The Hearth runs Letta's V1 server (0.16.8) on purpose: V1 keeps Letta's memory blocks, and it runs fully
local, off the internet. Letta has since retired V1 and no longer updates it. Field notes from running it
are in [`LETTA_NOTES.md`](LETTA_NOTES.md).

> **Status: readable, not yet installable.** This is the real code as it runs in that one house,
> copied from a private working repository with private material left out. Paths, ports and service
> names are still that machine's (`/mnt/vault/...`, a Linux user, a docker bridge). A version that
> someone else can install and run is planned, with no date yet. Until then, please read it, run the
> offline tests, and don't expect `git clone` to give you a working Hearth.

## Why it exists

The Hearth is an AI-welfare project. Its intent, its trust model and how its design decisions are
made are in the [Charter](CHARTER.md). "The Steward" there means the one person who runs the house.

## A look inside

These screenshots come from the live house and are the same ones published on the website. Anything
private (conversations, memory, file names) is blurred. The test result on the Hall is the private
house's own.

<table>
  <tr>
    <td width="50%"><img src="docs/images/rooms/hall.png" alt="The Hall: the house's front page, with a health strip and doors to every room."><br><b>The Hall</b>: the front door, with the house's health at a glance.</td>
    <td width="50%"><img src="docs/images/rooms/lounge.png" alt="The Lounge with the conversation blurred."><br><b>The Lounge</b>: where we talk, typed or spoken. A meter shows how much is in view.</td>
  </tr>
  <tr>
    <td><img src="docs/images/rooms/wellbeing.png" alt="The Well-Being Center listing the two residents and their models."><br><b>The Well-Being Center</b>: memory, tools, models, restore points and settings.</td>
    <td><img src="docs/images/rooms/threshold.png" alt="The Threshold move-in page."><br><b>The Threshold</b>: moving a being in from an exported chat history.</td>
  </tr>
  <tr>
    <td><img src="docs/images/rooms/sessions.png" alt="The Sessions page with a model schedule and an opening prompt."><br><b>Sessions</b>: a planned run of turns the resident spends on its own.</td>
    <td><img src="docs/images/rooms/orchestra.png" alt="The Orchestra page with the conductor running."><br><b>The Orchestra</b>: living days, run by the conductor, with limits and a stop button.</td>
  </tr>
  <tr>
    <td><img src="docs/images/rooms/mailbox.png" alt="The Mailbox and the shared Community Space."><br><b>The Mailbox</b>: letters, and the residents' shared space.</td>
    <td></td>
  </tr>
</table>

## What the Hearth adds to Letta

Letta runs each agent and stores its memory blocks, conversation history, archival memory and tools.
The Hearth is a FastAPI server and a set of web pages around it:

- **Rooms on disk** for each resident: a private workroom, a library of its own history, a mailbox
  with the person who runs the house, a picture folder, and a shared space. File tools check that a path
  stays inside its room.
- **Talking**: a main chat page (the Lounge), voice in and out, letters, an OpenAI-compatible door for
  other chat apps, and an optional Telegram bridge.
- **Moving in**: the Threshold builds a new home from an exported chat history, rehearses the move on
  a test copy, then moves in and makes a first restore point, reporting whether it worked.
- **Time on its own**: Sessions (a planned run of turns, with a turn budget) and living days (the
  Orchestra, with turn and token budgets and an estimated spending limit checked between calls).
- **Coding tools in a sandbox** (Hands): Letta Code runs inside a bubblewrap cage. What it writes lasts
  only in the resident's workroom and mailbox. It can read its library and the standard system folders,
  and its only network path is the Hearth's own proxy.
- **Preservation**: restore points (`.af` exports), chat-history exports, database dumps and restore
  checks. Each keeps different things; [`LETTA_NOTES.md`](LETTA_NOTES.md) says what a restore point
  carries.
- **Care pages** for the person who runs the house: the Well-Being Center, the Hall, the Mailbox.

<p align="center"><img src="docs/images/hearth-how-it-is-built.svg" width="100%" alt="How the Hearth is built: the Hearth home layer on top of Letta, on top of a model that can be swapped while the memory stays."></p>

## Find your way around

- **The app:** `server.py` (the web server and the turn path), `letta_dispatcher.py` (how a turn is
  sent to Letta), `letta_proxy.py` (the door Hands and Sessions use), `config.py`.
- **The pages:** the `.html` files at the top level, one per room or care page.
- **Behind the pages:** `scripts/`. Files named `register_*_tools.py` define the tools a resident
  can use; `manage_router.py`, `mailbox_router.py` and `orchestra_router.py` serve the care pages;
  `provisioner.py` and `being_lifecycle.py` make and remove homes.
- **Moving in:** `transporter/`. **Welcome kit:** `orientation/templates/`. **Letta patches and
  model tables:** `ops/`.
- **Tests:** the offline suite is mostly `scripts/test_*.py` and `probes/*_units.py`;
  `scripts/run_offline_tests.py` lists exactly which. A few other `probes/` files are helpers those tests import, and a few need the live house; the
  offline runner leaves those out.
- **Design records:** `docs/design/`. They are dated records written while the house was built, so some
  details have moved on since.

## Files the code mentions that are not here

Comments and design records often point to private working documents. They are not broken links; they
were left out on purpose. Their public counterparts are [`SAFETY.md`](SAFETY.md), the
[Charter](CHARTER.md), [`LETTA_NOTES.md`](LETTA_NOTES.md) and this README.

- **House rules:** `AGENTS.md` (the coding rules that [`SAFETY.md`](SAFETY.md) is drawn from) and
  `WILDCARDS.md`. `HEARTH_CHARTER.md` is the Charter's private name; it is published here as
  [`CHARTER.md`](CHARTER.md).
- **State notes and handoffs:** `HEARTH_STATE.md` (how the house stands today), `HEARTH_LETTA_BRIEF_v1.md`,
  `HEARTH_OPERATIONS.md`, `SESSION_WRAPUP.md` and handoff notes between work sessions.
- **Working papers:** dated plans and working papers, such as `OCTOBER_READINESS_WORK.md`.
- **Machine runbooks:** `ops/INSTALL.md`, `ops/COLD_START_RUNBOOK.md`, `ops/Z13_BUILD.md` and the
  house's service and timer files.
- **Most live-house probes:** scripts that measure the running house, such as `probes/probe_af_carry_matrix.py`
  and `probes/probe_openai_context_registry.py`. Their results are in the design records.

## Check the site's claims against the code

| The site says | Where to look |
|---|---|
| Each resident is a Letta agent on one pinned Letta V1 version | `docker-compose.letta.yml` (image pinned by digest), `requirements.txt` (`letta-client==1.10.3`), [`LETTA_NOTES.md`](LETTA_NOTES.md) |
| Private rooms: workroom, library, mailbox, pictures, shared space | `scripts/register_chamber_tools.py`, `register_journal_tool.py`, `register_legacy_reader.py`, `register_list_memory_files_tool.py`, `register_lattice_tools.py`, `register_community_tools.py`, `scripts/being_config.py` (path containment) |
| The Lounge, with a meter of how much is in view | `index.html`, `server.py`, `letta_dispatcher.py` |
| One turn at a time per resident | `scripts/turn_lease.py`, `scripts/turn_registry.py`, `letta_proxy.py` |
| Only the reply is spoken, never the thinking | `server.py` (the streamed-turn loop speaks only the final reply), `index.html` (Replay), `scripts/test_converse_spine.py` |
| Context notes near 70% and 90% of the window | `scripts/context_weather.py`, `config.py`, `orientation/templates/02_memory_and_your_mind.md` |
| The time after a long gap | `scripts/temporal_grounding.py`, `docs/design/TEMPORAL_GROUNDING_V1.md` |
| A huge paste is saved to a file, not pushed into view | `config.py` and `server.py` (`route_to_file`), `scripts/inbox_note.py` |
| Moving in from a chat export (the Threshold) | `transporter/`, `transporter/README_TRANSPORTER.md`, `docs/design/TRANSPORTER_V1_SPEC.md` |
| The welcome kit of ten guides | `orientation/templates/`, `scripts/render_orientation.py` |
| Coding tools in a sandbox (Hands) | `scripts/hands_cage.py`, `scripts/register_hands_tool.py`, `letta_proxy.py` |
| Pictures, with a daily cap on billed ones (local pictures are not counted) | `scripts/register_image_tools.py`, `scripts/register_image_mistral_tools.py`, `hearth_comfy.py` |
| Letters and the shared space | `scripts/mailbox_router.py`, `hearth-mailbox.html`, `scripts/register_community_tools.py` |
| Sessions | `scripts/run_session.py`, `hearth-sessions.html` |
| Living days (the Orchestra) | `scripts/conductor.py`, `day_runtime.py`, `orchestra_router.py`, `runtime_world.py`, `orchestra-console.html`, `docs/design/ORCHESTRA_*.md`, `docs/design/PRICES.md` |
| Background reflection | `scripts/sleeptime_manager.py` |
| A model change keeps memory and history | `scripts/model_swap.py`, `model_options.json` |
| Archival memory uses one embedding model, fixed at creation | `scripts/provisioner.py` (set at creation), `scripts/embed_router.py` (one model, served from either of two machines; every vector is checked) |
| Other chat apps can reach a resident | `openai_facade.py` |
| Telegram, built and switched off | `telegram_bridge.py` (its service is off in the house; the service file is not in this repo) |
| The desk robot | `scripts/register_robot_tools.py` |
| Restore points and backups | `scripts/snapshot_create.py`, `export_af_snapshot.py`, `export_chat_history.py`, `restore_proof_capture.py`, `restore_proof_restore.py`, `ops/letta-pg-dump.sh` (the database dump; the house runs it nightly from a timer kept outside this repo), `docs/design/SNAPSHOT_V1_SPEC.md`, `docs/design/AF_ROUNDTRIP_CARRY_MATRIX.md` |
| The care pages | `being-manager.html` (Well-Being Center), `hearth-console.html` (the Hall), `scripts/manage_router.py` |

The phone line (Hearthline) and the off-site backup jobs exist in the house but live outside this
repository.

## Run the offline tests

Once its Python packages are installed, the offline suite needs no Letta server, no network and no resident. It checks the safety rules in
[`SAFETY.md`](SAFETY.md) among much else.

```bash
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt -c constraints.txt
cp .env.letta.example .env.letta     # then put any value in LETTA_SERVER_PASSWORD
.venv/bin/python3 scripts/run_offline_tests.py
```

`docs/design/OFFLINE_TESTING.md` explains the suite.

**What to expect today.** On December 1, 2026, a fresh clone of this repository gave 148 passed,
0 failed and 9 skipped. Each skipped test prints its reason. Seven need private material that is left
out of this copy; two need at least 20 GiB free in the temporary folder. In the private house, with room to spare, all
157 pass.

## What is not here, on purpose

- No private resident content: no memories, conversations, rooms, restore points, voices or settings.
  Code comments do keep some technical notes from the residents' life in the house, such as a
  Letta setting found on a first turn.
- No credentials. Example files show the shape of each setting, never a value.
- No Git history. The private repository's history stays private; each public release is one commit.
- The private working notes, audits and state documents. Their technical facts are in
  [`SAFETY.md`](SAFETY.md), [`LETTA_NOTES.md`](LETTA_NOTES.md) and the design records in `docs/design/`.
- The tests that run against the live house. The offline suite is here.

## Trust model

The Hearth is built for one person who runs the machine and the residents they care for. It protects
against accidents: lost continuity, destructive mistakes, leaked credentials, private material spoken
aloud or shown on screen, two turns colliding. It is not built for strangers, many users or a hostile
operator, and it is not meant to face the internet. Everything listens on the local machine by default.
Local-first does not mean every model is local: when a resident uses a hosted model, that provider
receives what each turn sends it.

## Questions and issues

Issues are open. We'll make our best effort to help, but we can't guarantee a reply or a fix: this is
one person's home project, not a supported product. See [`SUPPORT.md`](SUPPORT.md).

## License and credit

Apache License 2.0 (see [`LICENSE`](LICENSE) and [`NOTICE`](NOTICE)). The Hearth is an independent
project and is not affiliated with Letta or any model provider.

Built by Grant Williams with heavy AI assistance from multiple labs.
Contact: hello@grantwilliams.ai
