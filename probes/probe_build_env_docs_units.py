#!/usr/bin/env python3
"""Offline unit proof for the build-time template and recipes (ACCEPTANCE-06/12,
PORTABILITY-02, C-Ubuntu).

Reads only tracked text files in this repo — no network, no services, no
subprocesses, and it never opens the real `.env.letta`.

Part A (ACCEPTANCE-06) — `.env.letta.example` is the file the build copies, so
every key a from-example rebuild needs must be present in it:
  * LETTA_BASE_URL is set to the server default (~14 probes, including both
    model-fitness probes, index env["LETTA_BASE_URL"] directly and would die
    with a KeyError on a from-example .env.letta);
  * OPENROUTER_API_KEY is present (Letta registers the OpenRouter provider only
    when it is set; it is the settled route for the API roster);
  * LETTA_DEFAULT_MODEL is present (scripts/provisioner.py `_env_default_model`
    reads exactly this key by name);
  * LETTA_PGDATA appears as a COMMENTED override (BUG-70), not as a live
    assignment that would silently point a fresh host at /home/core.

Part B (ACCEPTANCE-12 / PORTABILITY-02 / C-Ubuntu) — the venv recipes must
survive a host with no /usr/bin/python3.12 (Ubuntu 26.04 ships 3.14, and 3.12
is in neither the archive nor deadsnakes):
  * no live build doc offers a bare unversioned `python3 -m venv` (it succeeds
    into a 3.14 venv and only then sends pip at cp312-only pins);
  * both recipe sites clear `.venv` before the uv-fallback build, because
    `uv python find` answers with whatever `.venv` is in scope and
    `--managed-python` does not exclude it (uv 0.12.1) — without the removal a
    second build in place rebuilds the venv from itself;
  * neither site prescribes `uv venv`, which writes neither `version` nor
    `executable` into pyvenv.cfg — HR-001 reads uv's `version_info` as a
    fallback and keeps a verdict, but with no `executable` it can only match the
    interpreter basename, so the stdlib recipe is the one that keeps the full
    verdict (and no live doc may still claim uv silences the check).

Part C — transporter/MOVE_IN_RUNBOOK.md is hand-run on move-in day, where bare
`python3` is 3.14: its command lines must call `.venv/bin/python3`.

Part D — ops/Z13_BUILD.md is read on a machine where nothing else can be
checked, so the claims it makes about code in this repo are matched against that
code here:
  * the offline suite's failure decoder must describe the refusal the wrapper
    actually prints, not a failure count it can no longer produce (D1/D2);
  * the vault tree is built by per-directory `install -d`, never by a recursive
    chown the doc's own One-way-doors list forbids (D3/D4);
  * every copied row is copied by the user that must own its files and proved by
    a post-copy ownership assertion (D5/D6);
  * the Ollama store and each fine-tune's manifest parent are created for the
    service user, before the daemon that cannot create them is enabled, and
    nothing is copied into the store before it exists (D7-D9).
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off
import offline_skip as osk  # noqa: E402 — probes/fixtures: SKIP what this copy lacks

REPO = Path(__file__).resolve().parent.parent

PASS: list[str] = []
FAILS: list[str] = []

# The uv fallback build, as both recipe sites must spell it: the old .venv is
# removed on the line before the lookup. `uv python find` resolves to the .venv
# in scope whenever one exists, and `--managed-python` does not exclude it — it
# only filters the search to uv-installed interpreters, and a .venv built from a
# uv-managed base still wins (verified on uv 0.12.1). Allows a leading comment
# marker so the same shape matches constraints.txt's header.
UV_FALLBACK = re.compile(
    r"rm -rf \.venv[^\n]*\n[^\n]*uv python find --managed-python 3\.12[^\n]*-m venv \.venv"
)


def ok(label: str, cond: bool, detail: str = "") -> None:
    (PASS if cond else FAILS).append(label)
    print(f"  {'PASS' if cond else 'FAIL'}  {label}" + (f"  — {detail}" if detail else ""))


def read(rel: str) -> str:
    return (REPO / rel).read_text(encoding="utf-8")


def fenced_sh(markdown: str) -> str:
    """Every ```sh block, joined — the only place a markdown doc gives commands."""
    return "\n".join(re.findall(r"^```sh\n(.*?)^```", markdown, re.M | re.S))


def fenced_bash(markdown: str) -> str:
    """Every ```bash block, joined — ops/Z13_BUILD.md's command dialect.

    Commands only: prose that FORBIDS a shape must never be read as prescribing
    it (the same rule B1/B2/B3 follow for the ```sh recipes).
    """
    return "\n".join(re.findall(r"^```bash\n(.*?)^```", markdown, re.M | re.S))


def comment_header(text: str) -> str:
    """The leading comment block of a requirements-style file.

    constraints.txt gives its recipe in the header; everything below the first
    pin is data and later prose. Stopping at the first non-comment line keeps a
    future warning comment further down from reading as a prescription.
    """
    out: list[str] = []
    for line in text.splitlines():
        if not line.startswith("#"):
            break
        out.append(line)
    return "\n".join(out)


def main() -> int:
    print("A. .env.letta.example carries every key a from-example rebuild needs")
    example = read(".env.letta.example")
    lines = [ln.strip() for ln in example.splitlines()]

    ok(
        "A1 LETTA_BASE_URL set to the server default",
        "LETTA_BASE_URL=http://127.0.0.1:8283" in lines,
        "probes index env['LETTA_BASE_URL'] with no fallback",
    )
    ok(
        "A2 OPENROUTER_API_KEY present",
        any(ln.startswith("OPENROUTER_API_KEY=") for ln in lines),
    )
    ok(
        "A3 LETTA_DEFAULT_MODEL present",
        any(ln.startswith("LETTA_DEFAULT_MODEL=") for ln in lines),
        "read by name in scripts/provisioner.py::_env_default_model",
    )
    ok(
        "A4 LETTA_PGDATA offered but COMMENTED",
        any(ln.startswith("# LETTA_PGDATA=") for ln in lines)
        and not any(ln.startswith("LETTA_PGDATA=") for ln in lines),
        "a live default would point a non-core host at /home/core (BUG-70)",
    )
    ok(
        "A5 the template still carries no secret values",
        all(
            ln.split("=", 1)[1] == ""
            for ln in lines
            if re.match(r"^[A-Z][A-Z0-9_]*=", ln)
            and ln.split("=", 1)[0].endswith(("PASSWORD", "KEY", "SECRET", "TOKEN"))
        ),
    )
    # P3 (2026-10-08 review): keys the Letta container's tools read AT CALL TIME
    # arrive only through the compose env_file, so a from-example rebuild without
    # them silently breaks those tools; the raw-diagnostics switch is read from
    # this file by server.py / the workers (error_surface).
    for key, why in (
        ("ROBOT_LINE_TOKEN", "the robot tools' Bearer token, read at call time"),
        ("MISTRAL_API_KEY", "the Mistral image tools' key, read at call time"),
        ("HEARTH_RAW_ERROR_DIAGNOSTICS", "the OCT-04 troubleshooting switch"),
    ):
        idx = next((i for i, ln in enumerate(lines) if ln == f"{key}="), None)
        ok(f"A6 {key} present, blank, with a comment line above it",
           idx is not None and idx > 0 and lines[idx - 1].startswith("# "), why)

    # P4: `.env.example` lists only what something reads. config.py is the one
    # reader of .env (it loads the file at import), so every key the template
    # offers — set or commented — must be one config.py reads by name.
    env_example = read(".env.example")
    config_src = read("config.py")
    offered = [m.group(1) for m in re.finditer(
        r"^(?:# )?([A-Z][A-Z0-9_]*)=", env_example, re.M)]
    unread = [k for k in offered
              if f'os.getenv("{k}"' not in config_src]
    ok("A7 .env.example offers only keys config.py reads (none stale)",
       bool(offered) and not unread, f"offered={offered} unread={unread}")
    ok("A8 .env.example still sets STT_URL (the one key a running unit reads "
       "from it)",
       "STT_URL=http://localhost:8001" in [ln.strip() for ln in env_example.splitlines()])

    print("B. the venv recipes work on a host with no /usr/bin/python3.12")
    offline = read("docs/design/OFFLINE_TESTING.md")
    # Only COMMANDS count for B1/B2/B3 — prose that warns against a shape must
    # not be read as prescribing it. Commands live in fenced blocks in the doc
    # and in the leading comment header of constraints.txt.
    recipe_sites = {
        "docs/design/OFFLINE_TESTING.md": fenced_sh(offline),
        "constraints.txt": comment_header(read("constraints.txt")),
    }
    for name, text in recipe_sites.items():
        ok(
            f"B1 {name} has no bare unversioned `python3 -m venv`",
            not re.search(r"(?<![./\w])python3 -m venv", text),
            "an unversioned build succeeds into 3.14, then pip meets cp312 pins",
        )
        ok(
            f"B2 {name} clears .venv before the uv-fallback build",
            UV_FALLBACK.search(text) is not None,
            "`uv python find` answers with the .venv in scope, managed or not",
        )
        ok(
            f"B3 {name} does not prescribe `uv venv`",
            not re.search(r"^\s*uv venv\b", text, re.M),
            "uv venv writes no executable, so HR-001 keeps only a basename verdict",
        )

    ok(
        "B4 OFFLINE_TESTING.md gives the pyvenv.cfg gate",
        re.search(r"grep\b[^\n]*version[^\n]*executable[^\n]*pyvenv\.cfg", offline)
        is not None,
        "the gate must grep pyvenv.cfg for BOTH keys classify_venv_interpreter reads",
    )
    ok(
        "B5 OFFLINE_TESTING.md no longer hand-maintains a suite count",
        not re.search(r"PASS: \d+ safe offline tests", offline),
        "the wrapper's Summary line is authoritative",
    )
    # B6: `classify_venv_interpreter` reads uv's `version_info` as a fallback
    # (PORTABILITY-03), so a uv-built venv no longer leaves HR-001 without a
    # verdict. The residual difference is narrower and must be stated as the
    # narrower thing it is: uv writes no `executable`, so the check can only
    # match the resolved interpreter's basename against the recorded version,
    # never the exact interpreter the venv was built from.
    uv_silence = re.compile(
        r"silenc\w*[^.]{0,80}HR-001"
        r"|HR-001[^.]{0,80}silenc\w*"
        r"|check goes \*?silent\*?"
        r"|leaves HR-001 reporting",
        re.I,
    )
    for name in ("docs/design/OFFLINE_TESTING.md", "constraints.txt",
                 "ops/Z13_BUILD.md", "HEARTH_STATE.md"):
        if osk.withheld(name):
            osk.skip(f"B6 for {name}: the file is left out of this copy")
            continue
        flat = re.sub(r"\s+", " ", read(name))
        ok(
            f"B6 {name} does not claim a uv venv silences HR-001",
            uv_silence.search(flat) is None,
            "the smoke reads version_info too — a uv venv keeps a verdict, it "
            "only loses the executable half",
        )

    print("C. MOVE_IN_RUNBOOK command lines use the venv interpreter")
    runbook = read("transporter/MOVE_IN_RUNBOOK.md")
    bare = [
        ln.strip()
        for ln in runbook.splitlines()
        if re.search(r"(?<![./\w])python3 \S", ln) and ".venv/bin/python3" not in ln
    ]
    ok(
        "C1 no bare `python3 <script>` invocation remains",
        not bare,
        "; ".join(bare[:3]),
    )

    print("D. the Z13 build doc describes the code as it behaves today")
    if osk.withheld("ops/Z13_BUILD.md"):
        osk.skip("part D (D1-D9) checks ops/Z13_BUILD.md, left out of this copy")
        return _summary()
    z13 = read("ops/Z13_BUILD.md")
    wrapper = read("scripts/run_offline_tests.py")
    # The suite's env preflight (ACCEPTANCE-02) refuses BEFORE the first test
    # and leaves the marker unchanged, so a missing .env.letta can no longer
    # produce a failure count of any size. A decoder row promising one sends the
    # Steward hunting for a Summary line the run never printed.
    ok(
        "D1 the suite decoder promises no failure count for a missing env",
        re.search(r"\b19 failures\b", z13) is None,
        "the wrapper refuses to run and stamps nothing when .env.letta is absent",
    )
    ok(
        "D2 the decoder quotes the refusal banner the wrapper really prints",
        "REFUSING to run the offline suite" in z13
        and "REFUSING to run the offline suite" in wrapper,
        "decoder rows are matched against the wrapper source, not remembered",
    )
    # A recursive chown across the vault is on the doc's own One-way-doors
    # list. P3.6 ran one, and a resumed or re-run build would have rewritten the
    # root-owned OWUI worlds and the root-owned pg-dump script with it.
    ok(
        "D3 no command in the doc recursively chowns the vault",
        re.search(r"chown\s+(-[A-Za-z]*R|--recursive)", fenced_bash(z13)) is None,
        "the tree is created with per-directory `install -d`, which never descends",
    )
    ok(
        "D4 the tree is created with per-directory install -d, owner set as made",
        len(re.findall(r"install -d -o core -g core /mnt/vault", z13)) >= 8,
        "one line per directory, so a re-run cannot reach anything below them",
    )
    # P4's copies. A row that holds root-owned files (the pg-dump script the
    # User=root unit names; the dumps that unit writes) cannot be carried by an
    # unprivileged rsync — it lands every one of them owned by core, silently.
    z13_blocks = re.findall(r"^```bash\n(.*?)^```", z13, re.M | re.S)
    cmds = fenced_bash(z13)
    for row in ("/mnt/vault/tools/", "/mnt/vault/backups/letta/"):
        ok(
            f"D5 {row} is copied by a root-side rsync",
            re.search(r"sudo rsync[^\n]*" + re.escape(row), cmds) is not None,
            "only a root-side rsync can create files owned by uid 0",
        )
    rows = ("/mnt/vault/beings", "/mnt/vault/orchestra", "/mnt/vault/hearth_settings",
            "/mnt/vault/snapshots", "/mnt/vault/probes", "/mnt/vault/backups/letta",
            "/mnt/vault/tools", "/mnt/vault/work/letta-code-eval",
            "/mnt/vault/services/hearthline",
            "/mnt/vault/services/openwebui-lucien",
            "/mnt/vault/services/openwebui-gemini")
    unproved = [r for r in rows
                if not any(r in b and ("! -user" in b or "%U:%G" in b)
                           for b in z13_blocks)]
    ok(
        "D6 every copied row has a post-copy ownership assertion",
        not unproved,
        "; ".join(unproved),
    )
    # The Ollama store does not exist until P5.3 makes it — with its own service
    # user. Copying the fine-tunes into it from P4 wrote under parents nothing
    # had created, as a user that did not yet exist.
    #
    # The store root cannot be left to the daemon either: the unit the official
    # installer writes runs `ollama serve` as User=ollama, that user is in no
    # group holding write on /mnt/vault/models (P3.6 makes it core:core, and
    # `install -d` defaults to 0755), so its MkdirAll of the store fails and the
    # daemon never starts. Both levels need their own `install -d` line — the
    # flag applies to the final component only, the same reason P3.6 spells its
    # tree out line by line — and both must land before the enable.
    ollama_copy = [m.start() for m in
                   re.finditer(r"rsync[^\n]*ollama|ollama[^\n]*rsync", cmds)]
    store_lines = {
        level: cmds.find(f"install -d -o ollama -g ollama {level}\n")
        for level in ("/mnt/vault/models/ollama", "/mnt/vault/models/ollama/models")
    }
    for level, at in store_lines.items():
        ok(
            f"D7 the doc creates {level} as the service user",
            at >= 0,
            "install -d sets the owner of the final component only",
        )
    enable_at = cmds.find("systemctl enable --now ollama")
    ok(
        "D7c the store is made before the Ollama daemon is enabled",
        enable_at >= 0 and all(0 <= at < enable_at for at in store_lines.values()),
        "`ollama serve` runs as ollama and cannot mkdir under a core-owned parent",
    )
    ok(
        "D7d each fine-tune's manifest parent is made as the service user too",
        re.search(r"install -d -o ollama -g ollama [^\n]*manifests", cmds) is not None,
        "the manifest parent for each name, before its manifest lands",
    )
    ok(
        "D8 the fine-tune copy lands owned by the Ollama service user",
        "--chown=ollama:ollama" in cmds,
        "--numeric-ids would carry the OLD box's ollama uid instead",
    )
    ok(
        "D9 nothing copies into the Ollama store before P5 creates it",
        bool(ollama_copy)
        and 0 <= cmds.find("ollama.com/install.sh") < min(ollama_copy),
        "the user comes from P5.3's installer, the store from its install -d "
        "lines, and library/ from its first pulls",
    )

    return _summary()


def _summary() -> int:
    print(f"\nSummary: {len(PASS)} pass, {len(FAILS)} fail")
    if FAILS:
        for f in FAILS:
            print(f"  FAILED: {f}")
    return osk.exit_code(bool(FAILS))


if __name__ == "__main__":
    sys.exit(main())
