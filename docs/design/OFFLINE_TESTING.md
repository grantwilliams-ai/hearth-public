# Offline Testing And Python Reproducibility

Last validated: 2026-06-22 — TEST-001 recovery complete (room-reader correction + PRIV-003).

## Environment

As verified 2026-06-22, the runtime environment is consistent and the live
service is restart-safe. The host `/usr/bin/python3` is Python **3.12.3**; the
source `.venv/bin/python3` resolves to it; the installed packages under
`.venv/lib/python3.12/site-packages` match; and the `hearth.service` ExecStart
interpreter (`.venv/bin/python3`) imports all core runtime dependencies
(`fastapi`, `uvicorn`, `letta_client`, `pydantic_core`, `yaml`, `pysbd`) cleanly.

> Historical note: an earlier diagnosis described the source `.venv` as
> internally inconsistent — `pyvenv.cfg` saying Python 3.12.3 while
> `.venv/bin/python3` resolved through `/usr/bin/python3` to Python 3.13.14,
> leaving the installed `python3.12` packages where the runner looked for
> `python3.13`. That mismatch does **not** reproduce on the host — but the
> same class has now manifested THREE times in environments whose
> `/usr/bin/python3` targets 3.13 (Brief 01, the GPT R2 review sandbox, and
> the 2026-07-17 opencode review container, whose HR-001 "restart-unsafe"
> HIGH was exactly this artifact). The venv is only as stable as the
> unversioned symlink it was created through.

The restart-safety claim is therefore **conditional**: the service is
restart-safe while the venv's interpreter resolves to Python 3.12 — re-verify
after any distro upgrade that could repoint `/usr/bin/python3`. As of
2026-07-17 the venv's `bin/python3` symlink is pinned directly to
`/usr/bin/python3.12` (matching `pyvenv.cfg`'s `executable`), so an OS
repoint of the unversioned `python3` no longer retargets it; the post-restart
smoke also carries a read-only venv-interpreter consistency check [HR-001].

The safe suite passes under the constraints file on the host interpreter
(Python 3.12.3 today; Python 3.13.14 was also validated in Brief 01). A clean
rebuild via the command below remains the **recommended** shape — do it if the
environment ever drifts again. Create the venv through the **versioned**
interpreter: an unversioned `python3 -m venv` bakes an unversioned
`bin/python3 -> /usr/bin/python3` symlink into the venv, which silently
retargets whenever the OS repoints `python3` — defeating this section's own
goal of consistency independent of the active system Python:

```sh
# On a host that ships python3.12 (this box today):
/usr/bin/python3.12 -m venv .venv
.venv/bin/python -m pip install --no-compile -r requirements.txt -c constraints.txt
```

On a host with no `python3.12` — Ubuntu 26.04 ships 3.14, and 3.12 is in
neither the archive nor deadsnakes — install a 3.12 with `uv` and then build the
venv with the **standard-library** `venv` module through that interpreter:

```sh
uv python install 3.12
rm -rf .venv
"$(uv python find --managed-python 3.12)" -m venv .venv
.venv/bin/python -m pip install --no-compile -r requirements.txt -c constraints.txt
```

`rm -rf .venv` first is load-bearing, not tidiness. `uv python find` answers
with whatever `.venv` is in scope, and `--managed-python` does **not** exclude
it — that flag only narrows the search to uv-installed interpreters, and a
`.venv` whose base is a uv-managed interpreter still wins (verified on uv
0.12.1: with such a `.venv` present, `uv python find --managed-python 3.12`
prints `.venv/bin/python3`; `--no-project` does not change it). On the box this
repo runs on today that never bites, because the `.venv` here is based on
`/usr/bin/python3.12` and `--managed-python` filters a system-based venv out —
but on a host where the `.venv` was itself built from the uv-managed 3.12,
every rebuild from the second onward would build the venv from itself, and the
`pyvenv.cfg` gate below would still pass. Removing the old `.venv` closes it:
with none in scope the lookup returns the interpreter `uv python install` just
placed. `--managed-python` stays so the lookup cannot drift onto an unrelated
system 3.12.

Never `uv venv`. It writes neither `version` nor `executable` into
`pyvenv.cfg` (it writes `version_info` instead). `classify_venv_interpreter` in
`ops/post_restart_smoke.py` now reads uv's `version_info` as a fallback, so a
`uv venv` build does still get a verdict — but only the weaker half of one:
with no `executable` recorded, HR-001 can compare the resolved interpreter's
*basename* against the recorded 3.12 and nothing more. A stdlib `venv` build
writes both keys, so the check matches the exact interpreter the venv was built
from — that recipe remains the one that keeps the full verdict. Gate:

```sh
grep -E '^(version|executable) ' .venv/pyvenv.cfg
```

must print **both** lines.

Stay on 3.12. `constraints.txt` pins exact versions of packages that ship
per-ABI wheels (pydantic_core, uvloop, httptools, websockets, pyyaml,
watchfiles); at those pins a cp314 wheel is not guaranteed to exist and the
sdist fallbacks need Rust and Cython. Only 3.12.3 and 3.13.14 are validated
in-house.

`requirements.txt` remains the direct dependency declaration. `constraints.txt`
pins known-good direct, transitive, and Phase-13-observed support-package
versions for reproducible installs.

## Safe Offline Suite

Run the safe suite through the wrapper:

```sh
.venv/bin/python scripts/run_offline_tests.py --tmp-root /tmp/hearth-offline-tests
```

Before running anything the wrapper preflights `.env.letta`: if the file is
absent or carries no non-empty `LETTA_SERVER_PASSWORD` value it prints why and
exits **2** without running a test and without touching the marker — 19 registry
files `import server`, which raises at module scope without it, and those 19
failures would otherwise be stamped as a durable, false product regression
[ACCEPTANCE-02]. The empty case is the likely one: `.env.letta.example` ships
`LETTA_SERVER_PASSWORD=` blank, so a copy of the example is not yet a usable env
file. The preflight parses exactly as `server.py`'s `_load_env` does, so it
refuses what server would refuse and accepts what server would accept; it reads
the file only to decide that, and no value reaches the reason it prints.

The wrapper sets `PYTHONDONTWRITEBYTECODE=1` and sends temp/cache/log output
under the selected `/tmp` root. It runs only the safe offline scripts identified
in Phase 13; it does not contact Hearth, Letta, Ollama, Docker, systemd, voice
services, Telegram, GitHub, or any live probe path.

Two deliberate, disclosed exceptions to strict hermeticity — each a READ of
one named file, never a write, and each declared to the hermetic guard (below)
by the test that needs it:

- [HR-013] `test_orchestra_caps.py` B4 reads the deployed price table at
  `/mnt/vault/orchestra/prices.json` — the Orchestra money fence must audit
  what the running system reads, and an unpriced handle would disarm the daily
  cost ceiling. On a checkout without the deployed table, a B4 failure means
  "deployment parity absent on this machine", not a source regression.
- `probe_standing_note_units.py` reads the Steward's live standing-notes file
  at `/mnt/vault/hearth_settings/standing_notes.json` when it exists — its
  shape and counts only, never printing or comparing the text; skipped when
  the file is absent.

### One file by itself — the hermetic guard

Every file in `SAFE_OFFLINE_TESTS`, and every `probes/probe_*_units.py`, starts
with the same two lines, after its standard-library imports and before
anything else of the Hearth:

```python
sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off
```

That import (`probes/fixtures/hermetic_guard.py`) is what makes
`.venv/bin/python scripts/test_day_runtime.py` as safe as the wrapper's run of
the same file. Before 2026-10-09 a file run by itself fell back to the live
turn store and the live warnings folder, and standalone runs left synthetic
rows and counters there. The guard does two things:

1. **Private defaults.** `HEARTH_TURN_STORE`, `HEARTH_WARNINGS_DIR` and
   `TMPDIR` — each only if it is not already set — point into one fresh folder
   under the system temp folder, removed when the process ends
   (`HEARTH_HERMETIC_KEEP=1` keeps it and prints where it is). The wrapper's
   values are left as they are. `HEARTH_WARM_STATE_DIR` (the warm-proxy files a
   teardown sweeps; the wrapper sets none) gets a private path too. A variable
   that is already set to a path inside the live house is refused before the
   file runs (exit 96). The import has to come first because `server` and
   `probe_lifecycle` resolve the turn store when they are imported.
2. **A fence around the live house.** Most live paths have no variable — the
   turn leases, the Orchestra control folder, the beings' homes are constants
   in the modules that own them. So for the life of the process, under
   `/mnt/vault` (except `/mnt/vault/work`, the checkout itself and the Python
   installation), nothing can be created, changed, removed, opened for
   writing, opened as a database, read or listed. An attempt is refused,
   printed at once, and makes the file exit 97 even when fail-soft code
   swallowed the refusal. A file that ends with one of the variables unset
   fails the same way: "set it for one case, then pop it" leaves the rest of
   the file pointing at the live folder — restore the value the file started
   with instead.

What the fence does not cover: a check for existence (`exists`, `is_file`)
passes — the "nothing landed under the real beings folder" asserts rely on
that; a child process is a new interpreter without the fence (it inherits the
variables); and the network is not watched.

A test that must read a live file on purpose names that one file —
`hermetic_guard.allow_live_read(path)` — as the two above do. A test that hits
the fence by accident should point the module root it forgot at a temp folder;
the failure names the path.

One more case: a harness that re-runs itself inside its own mount namespace,
with a folder it made mounted where a house folder would be. The fence goes by
the path's name, so the harness has to prove the folder is its own: it plants
a marker file in the folder before mounting it, and from inside calls
`hermetic_guard.accept_synthetic_tree(path, marker)`. The claim is accepted
only when that marker is a regular file directly in the folder — which a
fenced process could never have put into the real one — and opens that one
tree. A claim without its marker fails the file like any other reach.

`probes/probe_hermetic_guard_units.py` is the standing check: its section A
fails the suite when a registered file or a unit probe lacks the import, or
has anything of the Hearth before it, and prints the two lines to add. **A new
hermetic file needs those two lines** — nothing else.

Expected status: **FAIL=0, BLOCKED=0**, and a PASS count equal to the length of
`SAFE_OFFLINE_TESTS` (UNSAFE = the entries the wrapper classifies out, listed in
`UNSAFE_TESTS` in the same file). The counts are not hand-maintained here — the
registry moves with every added test, so read them from the wrapper's own
`Summary:` line, or from the last recorded verdict in
`ops/.last_offline_suite.json`, which the House Vitals strip projects.
`SAFE_OFFLINE_TESTS` in `scripts/run_offline_tests.py` is the authoritative
registry.

**SKIP.** A file that needs something this copy or machine does not have skips
only the checks that need it, prints `SKIP: <what it needed>` for each, runs the
rest, and exits **77** when nothing else failed
(`probes/fixtures/offline_skip.py`). The wrapper reports it as `SKIP` with those
lines as the reason, lists every skipped file above the `Summary:` line, and
adds `SKIP=` to it. A skip is not a failure: FAIL=0 is still green, and the
marker records the count as an additive `skip` field next to `pass` and `fail`.
What can be skipped: files the public copy leaves out (runbooks, state notes,
the live probes), Git history, and a machine condition a harness names (no
bubblewrap or Letta Code; less free storage under the temp folder than the
Hands cage or the warm proxy insists on). A missing file counts only when this
checkout's Git does not track it, so in the private house a deleted runbook is
still a failure. In the house expect SKIP=0; a SKIP there names what the machine
lacks.

*As of 2026-10-11:* `main` at `12334df` (the repair wave of that day) registers 144 files; last recorded
verdict PASS=144 FAIL=0 BLOCKED=0 UNSAFE=4 (07:15). The six files that wave added:
`probe_life_log_containment_units.py`, `probe_tool_file_handback_units.py`,
`probe_check_af_import_units.py`, `probe_lounge_being_switch_units.py`,
`probe_lounge_summary_error_units.py` and `probe_admission_occupied_units.py`.
The final pass of the same afternoon (merge `294469b`) registers **146** files; last recorded verdict
PASS=146 FAIL=0 BLOCKED=0 UNSAFE=4 (14:44). The two it added: `probe_ui_legibility_floor_units.py` (the
legibility floor, read from every Steward page and the website) and `probe_local_body_units.py` (the "is this
being's local model running?" look). Later count: 157 files, 157/0 on 2026-10-26 (`HEARTH_STATE.md` §20).

**Never launch the suite under `nohup`** (or in anything that starts the shell
with hang-up signals ignored). One file,
`probes/probe_letta_pg_dump_publish_units.py`, check E4 ("SIGHUP to the
process group"), then fails: a shell that starts with hang-up ignored cannot
install a handler for it, so the dump script's own handler is dead and the
check sees four wrong results. The wrapper then writes a failing verdict to
`ops/.last_offline_suite.json`, and the House Vitals strip shows red for a
good tree until the next clean run overwrites it (seen 2026-10-11: 137 pass,
1 fail under `nohup`; 138 pass, 0 fail in a plain background job, 308 s).
Run it in the foreground, or as a plain background job, with `TMPDIR` under
`/tmp`. Nothing in the dump script is wrong — under systemd the signal is not
ignored.

The two room-reader unit probes (`probes/probe_filereader_units.py`,
`probes/probe_room_readers_units.py`) that previously failed on stale assertions
have been corrected: they now assert the current reader behavior — Memory and
Chamber readers allow nested relative paths and reject escapes by resolved
realpath containment, and the journal reader warns for oversized whole-file
reads. Production reader behavior was not changed. *(Since 2026-10-03 the readers cap their own
replies at 48,000 characters and say where to continue; `probes/reader_cap_checks.py` is the shared standard.)* The suite also now includes
`probes/probe_dispatcher_unknown_event_units.py` (PRIV-003), which proves the
dispatcher redacts unknown Letta events (yields `content=None`, never
`str(event)`).

## Unsafe Here

Do not run these under ordinary offline verification:

- `scripts/test_teardown_leak.py`: creates/deletes live probe or being state.
- `transporter/test_router_smoke.py`: used to write transporter station state
  under the source tree. Since 2026-10-11 (branch `fw-integration`) it points
  both station roots at a temporary folder and puts them back, so it no longer
  touches `transporter/stations/`; the wrapper still lists it as UNSAFE and
  does not run it. Run it by hand if you want it, with `TMPDIR` under `/tmp`.
- Most non-unit `probes/probe_*.py`: live Letta/Hearth probes or vault artifact
  creation/deletion.
- Voice, Docker, systemd, backup, GitHub, and runtime reachability checks:
  contact live services.
