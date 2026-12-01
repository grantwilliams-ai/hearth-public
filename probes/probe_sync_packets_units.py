#!/usr/bin/env python3
"""Units for scripts/sync_packets.py — the one-command share-packet sync
(SESSION_WRAPUP.md "Sync (incremental)" steps 1-4).

The tool replaces hand work that went wrong in quiet ways: a packet drifting from
HEAD, a never-copied file slipping in, the GPT packet creeping over its hard
40-file ceiling, two files fighting for one flat basename. These units build a
THROWAWAY git repo (synthetic files only) with fake packets and indexes, run the
tool against it, and pin:

  A. the pure helpers — the snapshot-HEAD parse (the `**Snapshot HEAD:**` line,
     not the prose around it) and the never-copied list, both sides: every class
     is excluded, every in-scope look-alike (`*.example.json`, a voice TEST file,
     the lowercase UI html) is not; plus the softer "declined" class (ALL-CAPS
     report pages, backup debris), which is a separate list
  B. a DRY RUN is the default and writes nothing — not a file, not a directory,
     not an mtime — yet prints the whole plan, including the GPT curation calls
     (and only the genuinely new ones: a rename of a file gpt never held, or a
     file that merely changed, is listed as left out)
  C. --apply: changed files are refreshed from the COMMITTED bytes, new in-scope
     files are added to the claude packet only, deleted / archived / newly
     excluded files are removed, a same-basename move is followed (and a moved +
     edited file refreshed), unchanged files are not even touched, a packet file
     with no source-map row is adopted by its unique basename, the index is
     regenerated (snapshot HEAD, honest file count, sorted source map, no old
     "Partial refresh" lines, the old hand-kept index preserved outside the
     packet), a second run touches nothing at all, a rename that CHANGES the
     basename is a removal + an add for claude but only a curation call for gpt,
     and a same-named file git did not pair as a rename is NOT assumed to be the
     same file (gpt never silently gains a different file under an old name)
  D. UNCOMMITTED work never leaks: an unstaged edit, a staged-but-uncommitted
     edit and an untracked file are all invisible to a packet
  E. the never-copied list holds end to end (archive, the housekeeping paper,
     .env*, *.af, real voice config, transporter stations, a database, website/,
     a generated HTML report, logs/caches, a symlink, the packets tree) and a
     packet member that is, or has become, one of them is removed WITHOUT being
     opened — judged by its NAME, so a hand-placed one with no source row goes too
  F. the GPT hard cap: a result over 40 files is refused (and nothing, in either
     packet, is written); exactly 40 is allowed with a warning above the 38
     target; an approved --add that tips it over is refused; a --drop swap fixes
     it; --packet claude still syncs while gpt is blocked
  G. a basename collision stops the whole run and names both files
  H. refusals and edges: a missing index, an older --head (allowed, flagged),
     the default `Shared July` folder, the unlanded-HEAD warning, bad flags
     (--add reads dotfile paths intact; it cannot override the never-copied list
     but can override a judgement-call decline), the CLI wiring, hand-edit drift
     (warned, never overwritten), an already-current file (not rewritten), a
     --drop veto of a planned add

Test-the-test record: the checks were mutation-tested (58 single-line breakages
of the tool, each required to turn this probe red). That pass found a real bug —
`--add gpt:.env.local` was read as `env.local` — and it is pinned by H7/H7a.

HERMETIC + SAFE: temp git repos with synthetic content, local git only (init /
add / commit), no network, no Letta, no live Hearth, no GPU. Registered in
SAFE_OFFLINE_TESTS.

Runner: .venv/bin/python probes/probe_sync_packets_units.py
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))

import sync_packets as sp  # noqa: E402

_results: list[tuple[str, bool, str]] = []


def check(name, ok, detail=""):
    _results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


# ── tiny harness ─────────────────────────────────────────────────────────────

_GIT_ENV = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
_GIT_ENV.update({
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "Probe", "GIT_AUTHOR_EMAIL": "probe@example.invalid",
    "GIT_COMMITTER_NAME": "Probe", "GIT_COMMITTER_EMAIL": "probe@example.invalid",
})


def git(cwd: Path, *args: str) -> str:
    r = subprocess.run(["git", *args], cwd=cwd, env=_GIT_ENV, capture_output=True,
                       text=True, check=False)
    if r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {r.stderr.strip()}")
    return r.stdout.strip()


def git_show(repo: Path, rev: str, rel: str) -> bytes:
    return subprocess.run(["git", "show", f"{rev}:{rel}"], cwd=repo, env=_GIT_ENV,
                          capture_output=True, check=True).stdout


def put(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def read(p: Path) -> str:
    """The file's text, or a visible placeholder if it is missing — so a check about a file the
    tool failed to write FAILS instead of crashing the whole run."""
    try:
        return p.read_text(encoding="utf-8")
    except FileNotFoundError:
        return f"<missing: {p.name}>"


def run_cli(*argv: str, cwd: Path | None = None) -> tuple[int, str]:
    """Call the tool's main() in-process; return (exit code, everything printed). An unexpected
    exception is a failing result (rc 99, traceback in the output), not a crashed probe."""
    buf = io.StringIO()
    old = os.getcwd()
    try:
        if cwd is not None:
            os.chdir(cwd)
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            try:
                rc = sp.main(list(argv))
            except SystemExit as exc:  # argparse usage errors
                rc = exc.code if isinstance(exc.code, int) else 1
            except Exception:  # noqa: BLE001
                import traceback
                traceback.print_exc()
                rc = 99
    finally:
        os.chdir(old)
    return rc, buf.getvalue()


def tree_state(root: Path) -> dict:
    """Everything under root: files (bytes hash + mtime + mode) and directories.
    git's own bookkeeping (.git) is not the tool's and is pruned."""
    out: dict = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d != ".git"]
        base = Path(dirpath)
        for d in dirnames:
            out[str((base / d).relative_to(root)) + "/"] = ("dir",)
        for f in filenames:
            p = base / f
            st = os.lstat(p)
            out[str(p.relative_to(root))] = (
                hashlib.sha256(p.read_bytes()).hexdigest(), st.st_mtime_ns, st.st_mode)
    return out


def files_in(folder: Path) -> list[str]:
    return sorted(p.name for p in folder.iterdir() if p.is_file())


# ── the throwaway repo + packets ─────────────────────────────────────────────

PLANNER_V1 = "".join(f"planner line {i}\n" for i in range(1, 11))
PLANNER_V2 = PLANNER_V1.replace("planner line 10\n", "planner line 10 EDITED\n")

OLD_INDEX_NOTE = ("**Partial refresh 2026-09-26:** `HEARTH_STATE.md` refreshed to `6f9a84d` — "
                  "and `HEARTH_STATE.md` again to `ea94a4f`.")


def old_index(packet: str, snap: str, rows: dict[str, str], count_line: str) -> str:
    """An index in the hand-kept style the tool has to replace."""
    table = "\n".join(f"| `{b}` | `{s}` |" for b, s in rows.items())
    return (
        f"# PACKET_INDEX — {packet} (2026-09-21)\n\n"
        f"**Snapshot HEAD:** `{snap}`\n"
        "**Source commit:** `48764d5e5bd3556ef2717c6eafe599455e9a5669`\n"
        "**Date:** 2026-09-26\n"
        f"**File count:** {count_line}\n\n"
        "Flat, curated source snapshot. The canonical repository is the source of truth.\n"
        f"{OLD_INDEX_NOTE}\n"
        "Private being data, credentials and archive/ are excluded.\n\n"
        "## Source map\n\n"
        "| Packet file | Canonical repository path |\n|---|---|\n"
        f"{table}\n")


class Scn:
    """One throwaway repo at C2, with claude/gpt packets synced as of C1."""

    def __init__(self, base: Path, name: str, c2_extra=None):
        self.root = base / name
        self.repo = self.root / "repo"
        self.repo.mkdir(parents=True)
        r = self.repo
        git(r, "init", "-q", "-b", "main")
        c1 = {
            ".gitignore": "Shared */\n",
            "README.md": "readme v1\n",
            "server.py": "server v1\n",
            "scripts/tool.py": "tool v1\n",
            "scripts/old_name.py": "old v1\n",
            "scripts/extra_adopted.py": "adopted v1\n",
            "docs/guide.md": "guide v1\n",
            "docs/planner.md": PLANNER_V1,
            "docs/legacy.md": "legacy v1\n",
            "docs/stay.md": "stay v1\n",
            "docs/notes.bak": "keep me: a debris-named file a human put in the packet on purpose\n",
            "docs/ideas_WORK.md": "ideas v1\n",       # a NON-root *_WORK.md: a legitimate packet member
            "docs/omitted.md": "omitted v1\n",
            "voice_profiles.example.json": "{}\n",
            "config/app.env": "SYNTHETIC_PLACEHOLDER=1\n",
        }
        for rel, text in c1.items():
            put(r, rel, text)
        git(r, "add", "-A")
        git(r, "commit", "-q", "-m", "c1")
        self.c1 = git(r, "rev-parse", "--short", "HEAD")

        # packets as an earlier (hand) sync left them: flat, contents = the C1 blobs
        self.packets = r / "Shared July"
        claude_rows = {
            ".gitignore": ".gitignore", "README.md": "README.md", "server.py": "server.py",
            "tool.py": "scripts/tool.py", "old_name.py": "scripts/old_name.py",
            "guide.md": "docs/guide.md", "planner.md": "docs/planner.md",
            "legacy.md": "docs/legacy.md", "stay.md": "docs/stay.md",
            "notes.bak": "docs/notes.bak", "ideas_WORK.md": "docs/ideas_WORK.md",
            "voice_profiles.example.json": "voice_profiles.example.json",
            "app.env": "config/app.env",
        }
        claude_files = dict(claude_rows)
        claude_files["extra_adopted.py"] = "scripts/extra_adopted.py"   # NO row in the index
        self.claude = self.packets / "claude"
        self.claude.mkdir(parents=True)
        for member, src in claude_files.items():
            (self.claude / member).write_bytes(git_show(r, self.c1, src))
        put(self.claude, sp.INDEX_NAME, old_index(
            "claude", self.c1, claude_rows, f"{len(claude_files) + 1} (including this index)"))

        gpt_rows = {"README.md": "README.md", "server.py": "server.py", "tool.py": "scripts/tool.py",
                    "guide.md": "docs/guide.md", "legacy.md": "docs/legacy.md",
                    "stay.md": "docs/stay.md"}
        self.gpt = self.packets / "gpt"
        self.gpt.mkdir(parents=True)
        for member, src in gpt_rows.items():
            (self.gpt / member).write_bytes(git_show(r, self.c1, src))
        put(self.gpt, sp.INDEX_NAME, old_index(
            "gpt", self.c1, gpt_rows, f"{len(gpt_rows) + 1} / 40 (including this index; target ≤38)"))

        # ---- C2: the change set the tool has to make sense of ----
        put(r, "server.py", "server v2\n")
        put(r, "scripts/tool.py", "tool v2\n")
        put(r, "scripts/extra_adopted.py", "adopted v2\n")
        (r / "scripts/old_name.py").unlink()
        (r / "docs/design").mkdir(parents=True, exist_ok=True)
        os.replace(r / "docs/guide.md", r / "docs/design/guide.md")        # a pure move
        (r / "docs/planner.md").unlink()
        put(r, "docs/design/planner.md", PLANNER_V2)                          # a move + an edit
        (r / "archive").mkdir()
        os.replace(r / "docs/legacy.md", r / "archive/legacy.md")            # into archive/
        put(r, "docs/omitted.md", "omitted v2\n")                             # changed, never in a packet
        # new, in scope
        put(r, "docs/new_doc.md", "new doc\n")
        put(r, "scripts/another.py", "another\n")
        put(r, "docs/naïve — note.md", "unicode name\n")
        # new, never copied
        put(r, "archive/old2.md", "archived\n")
        put(r, ".env.local", "SYNTHETIC_PLACEHOLDER=2\n")
        put(r, "creds/app.af", "synthetic agent file\n")
        put(r, "voice_profiles.json", "{\"synthetic\": true}\n")
        put(r, "transporter/stations/s1/x.json", "{}\n")
        put(r, "data/app.db", "synthetic db\n")
        put(r, "website/index.html", "<html>site</html>\n")
        put(r, "REPORT_2026-10-03.html", "<html>generated report</html>\n")
        put(r, "scripts/helper.py.bak-20260920-fix", "a stale backup copy\n")
        put(r, "OCTOBER_READINESS_WORK.md", "housekeeping paper\n")
        put(r, "NOVEMBER_PLAN_WORK.md", "the next arc's working paper: nobody edited the tool for it\n")
        put(r, "logs/run.log", "log\n")
        put(r, "__pycache__/x.pyc", "pyc\n")
        os.symlink("README.md", r / "link_to_readme")
        if c2_extra:
            c2_extra(r)
        git(r, "add", "-A")
        put(r, "Shared July/forced.md", "force-added into the repo by mistake\n")
        git(r, "add", "-f", "Shared July/forced.md")
        git(r, "commit", "-q", "-m", "c2")
        self.c2 = git(r, "rev-parse", "--short", "HEAD")

    def args(self, *extra: str, packets: Path | None = None) -> list[str]:
        return ["--repo", str(self.repo), "--packets-dir", str(packets or self.packets),
                "--date", "2026-10-03", *extra]


def parse_summary(out: str, packet: str):
    m = re.search(rf"^\s*{packet}\s+refreshed (\d+)\s+added (\d+)\s+removed (\d+)\s+kept (\d+)",
                  out, re.M)
    return tuple(int(x) for x in m.groups()) if m else None


def index_rows(index_text: str) -> list[tuple[str, str]]:
    return [(m.group(1), m.group(2)) for m in
            re.finditer(r"^\|\s*`([^`]+)`\s*\|\s*`([^`]+)`\s*\|\s*$", index_text, re.M)]


def make_gpt_folder(folder: Path, snap: str, total: int) -> None:
    """A gpt packet holding `total` files in all (index included): server.py (traced)
    plus untraced filler. Models a Steward who hand-added overlays."""
    folder.mkdir(parents=True)
    put(folder, "server.py", "server v1\n")
    for i in range(total - 2):
        put(folder, f"filler_{i:02d}.md", f"filler {i}\n")
    put(folder, sp.INDEX_NAME, old_index("gpt", snap, {"server.py": "server.py"}, f"{total} / 40"))


def make_claude_min(folder: Path, snap: str) -> None:
    put(folder, "server.py", "server v1\n")
    put(folder, sp.INDEX_NAME, old_index("claude", snap, {"server.py": "server.py"}, "2"))


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="sync-packets-units-") as tmp:
        base = Path(tmp)

        # ── A. pure helpers ──────────────────────────────────────────────────
        real_style = (
            "# PACKET_INDEX — gpt (2026-09-21)\n\n"
            "**Snapshot HEAD:** `ef754d8`\n**Source commit:** `48764d5e5bd3556ef2717c6eafe599455e9a5669`\n"
            "**Date:** 2026-09-26\n**File count:** 38 / 40 (including this index; target ≤38)\n\n"
            "**Partial refresh 2026-09-29:** refreshed to `dc0cac3` — Snapshot HEAD stays `ef754d8`.\n\n"
            "| Packet file | Canonical repository path |\n|---|---|\n"
            "| `AGENTS.md` | `AGENTS.md` |\n| `MOVE_IN_RUNBOOK.md` | `transporter/MOVE_IN_RUNBOOK.md` |\n")
        info = sp.parse_index(real_style)
        check("A1 snapshot HEAD comes from the `**Snapshot HEAD:**` line only (not the Source "
              "commit line, not the prose that mentions other hashes)",
              info.snapshot == "ef754d8", f"{info.snapshot!r}")
        check("A2 the source map parses basename -> repo path; header/separator rows ignored",
              info.rows == {"AGENTS.md": "AGENTS.md",
                            "MOVE_IN_RUNBOOK.md": "transporter/MOVE_IN_RUNBOOK.md"},
              f"{info.rows}")
        check("A3 an index with no Snapshot HEAD line parses to snapshot None",
              sp.parse_index("# PACKET_INDEX\n\nno hash here\n").snapshot is None)

        never = {
            "archive/x.md": "archive", "docs/archive/y.md": "archive",
            "OCTOBER_READINESS_WORK.md": "housekeeping", "NOVEMBER_PLAN_WORK.md": "housekeeping",
            ".env": ".env", ".env.letta": ".env", ".env.example": ".env", "sub/.env.local": ".env",
            "config/prod.env": ".env", "keys/server.pem": "secret", "id_rsa": "secret",
            "etc/sudoers.d/hearth": "sudoers", "sudoers_backup": "sudoers",
            "openai_facade_tokens.json": "credential", "secrets.yaml": "credential",
            "agent.af": ".af", "a/b/c.af": ".af",
            "voice_profiles.json": "voice", "pronunciations.json": "voice",
            "cfg/voice_settings.yaml": "voice",
            "transporter/stations/s1/x.json": "station", "transporter/exports/c.json": "export",
            "test_import.json": "export", "conversations.json": "export",
            "data/app.db": "database", "x.sqlite3": "database", "y.db-wal": "database",
            "logs/run.log": "log", "a/b.log": "log", "logs/events.jsonl": "log",
            "docs/logs/trace.txt": "log", "__pycache__/x.pyc": "cache",
            "x.pyc": "cache", ".venv/lib/x.py": ".venv", ".git/config": ".git",
            "node_modules/x/y.js": "cache",
            "Shared July/claude/x.md": "packets", "Shared August/x.md": "packets",
            "website/index.html": "website",
            "PACKET_INDEX.md": "index",
        }
        bad = []
        for path, word in never.items():
            why = sp.excluded_reason(path)
            if not why or word not in why.lower():
                bad.append((path, why))
        check("A4 every never-copied class is excluded, each with its reason",
              not bad, f"{bad}")
        declined = {
            "HEARTH_READINESS_AUDIT_2026-09-20.html": "html report",
            "docs/reviews/MODEL_GEAR_SHIFTER_X_2026-09-21.html": "html report",
            "WAVE_T_REPORT.htm": "html report",
            "probes/probe_llamacpp_gate.py.bak-20260920-timeout-fix": "backup",
            "x.bak": "backup", "scripts/y.orig": "backup", "z.rej": "backup", "notes.txt~": "backup",
        }
        bad = [(p, sp.declined_reason(p)) for p, w in declined.items()
               if not sp.declined_reason(p) or w not in sp.declined_reason(p).lower()]
        calm = [p for p in ("index.html", "being-manager.html", "hearth-console.html",
                            "transporter/transporter-console.html", "docs/backup_policy.md",
                            "scripts/bakery.py", "docs/orientation.md", "x.baker.md")
                if sp.declined_reason(p)]
        check("A4d the housekeeping working paper is a RULE, not a filename: any root-level `*_WORK.md` — a "
              "future arc's paper, with no edit to the tool — is never copied; `MODEL_GEAR_SHIFTER_WORKING.md`, "
              "a `_WORK.md` below the root, and look-alike names are not caught",
              all("housekeeping" in (sp.excluded_reason(n) or "")
                  for n in ("DECEMBER_WORK.md", "A_B_C_WORK.md", "OCTOBER_READINESS_WORK.md"))
              and not any(sp.excluded_reason(n) for n in (
                  "MODEL_GEAR_SHIFTER_WORKING.md", "docs/DECEMBER_WORK.md", "HOMEWORK.md", "WORK.md",
                  "NETWORK.md", "DECEMBER_WORK.md.txt")),
              f"{[(n, sp.excluded_reason(n)) for n in ('DECEMBER_WORK.md', 'docs/DECEMBER_WORK.md')]}")
        check("A4c the judgement-call 'declined' class (ALL-CAPS report html, backup debris) catches its "
              "targets and spares the lowercase UI pages and look-alike names — and is NOT on the hard list",
              not bad and not calm and not sp.excluded_reason("HEARTH_READINESS_AUDIT_2026-09-20.html")
              and not sp.excluded_reason("x.bak"), f"missed={bad} wrongly={calm}")
        check("A4b the packets folder is excluded wherever --packets-dir points inside the repo",
              bool(sp.excluded_reason("Packets 2027/gpt/x.md", packets_rel="Packets 2027")),
              f"{sp.excluded_reason('Packets 2027/gpt/x.md', packets_rel='Packets 2027')!r}")

        in_scope = [
            "server.py", "scripts/run_offline_tests.py", "index.html", "being-manager.html",
            "transporter/transporter-console.html", "voice_profiles.example.json",
            "pronunciations.example.json", "openai_facade_tokens.example.json",
            "probes/probe_voice_error_redaction_units.py",
            "orientation/templates/06_voice_and_presence.md",
            "scripts/export_probe_transcript.py", ".gitignore", ".gitattributes",
            "docs/design/WARM_PROXY.md", "probes/fixtures/qwen235-q3.jinja",
            "ops/letta_patches/hearth_llm_timeout.pth", "HEARTH_STATE.md",
            "transporter/MOVE_IN_RUNBOOK.md", "docs/exports.md", "docs/archiving.md",
            "docs/design/PRICES.md", "model_options.json", "requirements.txt",
            "constraints.txt", "docs/reviews/MODEL_GEAR_SHIFTER_FEASIBILITY_2026-09-21.json",
            # working-paper look-alikes: only a ROOT-level `*_WORK.md` is the housekeeping paper
            "MODEL_GEAR_SHIFTER_WORKING.md", "docs/design/PLAN_WORK.md", "docs/ideas_WORK.md",
            "HOMEWORK.md", "NETWORK.md", "WORK.md", "ops/NOTES_WORK.md",
        ]
        wrongly = [(p, sp.excluded_reason(p)) for p in in_scope if sp.excluded_reason(p)]
        check("A5 in-scope look-alikes pass (examples, a voice TEST file, lowercase UI html, "
              "file names that merely resemble a directory rule)",
              not wrongly, f"{wrongly}")

        # ── B. dry run ───────────────────────────────────────────────────────
        s = Scn(base, "main")
        before = tree_state(s.root)
        rc, out = run_cli(*s.args())
        after = tree_state(s.root)
        check("B1 the default run is a DRY RUN: exit 0, and it says so",
              rc == 0 and "DRY RUN" in out, f"rc={rc}")
        check("B2 a dry run writes nothing — no file, no directory, no mtime, no history folder",
              before == after,
              f"changed: {sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))[:6]}")
        check("B3 the plan names what it would refresh, add and remove",
              "tool.py" in out and "new_doc.md" in out and "old_name.py" in out, "")
        check("B4 the GPT packet's new files are CURATION CALLS in the plan, not adds",
              "curation" in out.lower() and "naïve — note.md" in out
              and (parse_summary(out, "gpt") or (0, 1))[1] == 0,
              f"gpt summary={parse_summary(out, 'gpt')}")
        check("B5 the summary prints per-packet counts and the GPT N/40",
              parse_summary(out, "claude") is not None and re.search(r"GPT count: \d+/40", out) is not None,
              f"claude={parse_summary(out, 'claude')}")
        gpt_part = out[out.index("── gpt ──"):]
        curation_lines = [ln for ln in gpt_part.splitlines() if ln.strip().startswith("? ")]
        check("B6 the plan only offers what is genuinely new: a rename of a file gpt never held, and a "
              "file that merely changed, are NOT curation calls — they are listed as left out",
              not any("docs/design/planner.md" in ln or "docs/omitted.md" in ln for ln in curation_lines)
              and re.search(r"never in this packet.*\n(?:.*\n)*?.*docs/omitted\.md", gpt_part) is not None
              and re.search(r"docs/design/planner\.md\s+\[renamed from docs/planner\.md", gpt_part) is not None
              and not any((s.gpt / n).exists() for n in ("omitted.md", "planner.md")),
              f"{curation_lines}")
        check("B7 declined files (backup debris, a report page) show up under 'not copied' with the "
              "reason, and are not offered as adds or curation calls",
              "scripts/helper.py.bak-20260920-fix" in out and "declined: backup" in out
              and "declined: generated HTML report" in out
              and not any("helper.py.bak" in ln or "REPORT_2026" in ln
                          for ln in out.splitlines() if ln.strip().startswith(("+ ", "? "))))

        check("B8 a clean working tree carries no uncommitted-work warning",
              "uncommitted" not in out and "WARNING" not in out, "")

        # ── C. apply ─────────────────────────────────────────────────────────
        kept_mtime = (s.claude / "stay.md").stat().st_mtime_ns
        kept_mtime_gpt = (s.gpt / "stay.md").stat().st_mtime_ns
        rc, out = run_cli(*s.args("--apply"))
        check("C0 --apply exits 0", rc == 0, f"rc={rc}\n{out[-600:] if rc else ''}")
        check("C1 changed files are refreshed from the committed version in BOTH packets",
              read(s.claude / "server.py") == "server v2\n" and read(s.gpt / "server.py") == "server v2\n"
              and read(s.claude / "tool.py") == "tool v2\n" and read(s.gpt / "tool.py") == "tool v2\n")
        check("C2 a packet file with no source-map row is adopted by its unique basename and, being a genuine "
              "stale copy of that file (the snapshot's own bytes), refreshed",
              read(s.claude / "extra_adopted.py") == "adopted v2\n")
        check("C3 new in-scope files are ADDED to the claude packet (non-ASCII basename included)",
              read(s.claude / "new_doc.md") == "new doc\n" and read(s.claude / "another.py") == "another\n"
              and read(s.claude / "naïve — note.md") == "unicode name\n")
        check("C4 ...and NOT to the gpt packet",
              not any((s.gpt / n).exists() for n in ("new_doc.md", "another.py", "naïve — note.md")),
              f"{files_in(s.gpt)}")
        check("C5 deleted, moved-to-archive and newly-excluded files are removed",
              not (s.claude / "old_name.py").exists() and not (s.claude / "legacy.md").exists()
              and not (s.gpt / "legacy.md").exists() and not (s.claude / "app.env").exists(),
              f"{files_in(s.claude)}")
        check("C6 a same-basename move is followed, and a moved + edited file is refreshed",
              read(s.claude / "planner.md") == PLANNER_V2 and read(s.claude / "guide.md") == "guide v1\n"
              and read(s.gpt / "guide.md") == "guide v1\n")
        check("C7 an unchanged file is not even touched (mtime unchanged)",
              (s.claude / "stay.md").stat().st_mtime_ns == kept_mtime
              and (s.gpt / "stay.md").stat().st_mtime_ns == kept_mtime_gpt)
        check("C8 the summary counts are exactly right (claude 4/3/3/7, gpt 2/0/1/3)",
              parse_summary(out, "claude") == (4, 3, 3, 7) and parse_summary(out, "gpt") == (2, 0, 1, 3),
              f"claude={parse_summary(out, 'claude')} gpt={parse_summary(out, 'gpt')}")
        check("C8c a `_WORK.md` file that is a packet member because its source is BELOW the repo root is "
              "kept: it is judged by its source path, not mistaken for the housekeeping paper by its bare name",
              read(s.claude / "ideas_WORK.md") == "ideas v1\n", f"{files_in(s.claude)}")
        check("C8b a debris-named file already in a packet is NOT purged (the 'declined' class only "
              "stops automatic adds), and a declined new file was not added",
              read(s.claude / "notes.bak").startswith("keep me")
              and not (s.claude / "helper.py.bak-20260920-fix").exists(), f"{files_in(s.claude)}")

        idx_c = read(s.claude / sp.INDEX_NAME)
        idx_g = read(s.gpt / sp.INDEX_NAME)
        check("C9 the regenerated index records the new snapshot HEAD (once) and today's date",
              len(re.findall(r"\*\*Snapshot HEAD:\*\*", idx_c)) == 1
              and f"**Snapshot HEAD:** `{s.c2}`" in idx_c and "2026-10-03" in idx_c
              and f"**Snapshot HEAD:** `{s.c2}`" in idx_g)
        check("C10 the old hand-kept 'Partial refresh' lines are gone, with a one-line note saying so",
              not re.search(r"^\*\*Partial refresh", idx_c + idx_g, re.M)
              and "6f9a84d" not in idx_c + idx_g
              and "sync_packets.py" in "\n".join(idx_c.splitlines()[:4])
              and "sync_packets.py" in "\n".join(idx_g.splitlines()[:4]))
        count_c = int(re.search(r"\*\*File count:\*\*\s*(\d+)", idx_c).group(1))
        count_g = re.search(r"\*\*File count:\*\*\s*(\d+) / 40", idx_g)
        check("C11 the index file count is the REAL number of files in the folder (index included); "
              "gpt reads N / 40",
              count_c == len(files_in(s.claude)) and count_g is not None
              and int(count_g.group(1)) == len(files_in(s.gpt)),
              f"claude index {count_c} vs {len(files_in(s.claude))}; "
              f"gpt {count_g and count_g.group(1)} vs {len(files_in(s.gpt))}")
        rows_c = index_rows(idx_c)
        names_c = [b for b, _ in rows_c]
        check("C12 the source map lists exactly the folder's files (not the index), sorted, "
              "with each file's repo path",
              sorted(names_c) == sorted(n for n in files_in(s.claude) if n != sp.INDEX_NAME)
              and names_c == sorted(names_c, key=lambda n: (n.lower(), n))
              and dict(rows_c)["guide.md"] == "docs/design/guide.md"
              and dict(rows_c)["planner.md"] == "docs/design/planner.md"
              and dict(rows_c)["extra_adopted.py"] == "scripts/extra_adopted.py"
              and dict(rows_c)["tool.py"] == "scripts/tool.py",
              f"{rows_c[:3]}")
        hist_dir = s.packets / sp.HISTORY_DIRNAME
        hist = sorted(hist_dir.glob("*")) if hist_dir.is_dir() else []
        check("C13 the OLD hand-kept index is preserved outside the packet folders before it is "
              "replaced (history is not lost; the 40-file count is not touched)",
              len(hist) == 2 and all("Partial refresh" in read(h) for h in hist)
              and sp.HISTORY_DIRNAME not in {p.name for p in s.claude.iterdir()},
              f"{[h.name for h in hist]}")

        state_a = tree_state(s.packets)
        rc, out = run_cli(*s.args("--apply"))
        state_b = tree_state(s.packets)
        changed = sorted(k for k in set(state_a) | set(state_b) if state_a.get(k) != state_b.get(k))
        check("C14 a second --apply is a no-op that touches NOTHING (not a packet file, not even the "
              "index — it is identical), the plan is empty, and no history copy of a TOOL-written "
              "index is made",
              rc == 0 and not changed
              and parse_summary(out, "claude") == (0, 0, 0, 14)
              and parse_summary(out, "gpt") == (0, 0, 0, 5),
              f"rc={rc} changed={changed[:5]} claude={parse_summary(out, 'claude')} "
              f"gpt={parse_summary(out, 'gpt')}")

        def rename_stay(r: Path) -> None:
            os.replace(r / "docs/stay.md", r / "docs/stay_renamed.md")
        rn = Scn(base, "rename", c2_extra=rename_stay)
        rc, out = run_cli(*rn.args("--apply"))
        check("C15 a rename that CHANGES the basename: claude removes the old name and adds the new; "
              "gpt removes the old name and only offers the new one as a curation call "
              "(a new file is never added to gpt automatically)",
              rc == 0 and not (rn.claude / "stay.md").exists() and read(rn.claude / "stay_renamed.md") == "stay v1\n"
              and not (rn.gpt / "stay.md").exists() and not (rn.gpt / "stay_renamed.md").exists()
              and "stay_renamed.md" in out and "renamed from docs/stay.md" in out,
              f"rc={rc} gpt={files_in(rn.gpt)}")

        def big_move(r: Path) -> None:
            (r / "docs/stay.md").unlink()
            put(r, "elsewhere/stay.md", "".join(f"nothing like the original, line {i}\n" for i in range(40)))
        bm = Scn(base, "bigmove", c2_extra=big_move)
        rc, out = run_cli(*bm.args("--apply"))
        check("C16 a deleted file and a same-named NEW file that git did not pair as a rename are not "
              "assumed to be one file: claude removes + adds, gpt removes and only offers the new one "
              "(annotated), so gpt never silently gains a different file under an old name",
              rc == 0 and read(bm.claude / "stay.md").startswith("nothing like the original")
              and not (bm.gpt / "stay.md").exists()
              and "same file name as the `stay.md` being removed" in out,
              f"rc={rc} gpt={files_in(bm.gpt)}")

        # ── D. uncommitted work never leaks ──────────────────────────────────
        d = Scn(base, "dirty")
        put(d.repo, "server.py", "server v2\nDIRTY unstaged edit\n")
        put(d.repo, "scripts/tool.py", "tool v3 staged\n")
        git(d.repo, "add", "scripts/tool.py")
        put(d.repo, "scripts/tool.py", "tool v3 staged + dirty\n")
        put(d.repo, "docs/untracked_note.md", "never committed\n")
        put(d.repo, "scripts/brand_new_uncommitted.py", "never committed\n")
        rc, out = run_cli(*d.args("--apply"))
        check("D1 an unstaged edit to a changed file is not copied (the committed bytes are)",
              rc == 0 and read(d.claude / "server.py") == "server v2\n" and read(d.gpt / "server.py") == "server v2\n",
              f"{read(d.claude / 'server.py')!r}")
        check("D2 a staged-but-uncommitted edit is not copied either",
              read(d.claude / "tool.py") == "tool v2\n", f"{read(d.claude / 'tool.py')!r}")
        check("D3 untracked files never reach a packet, and are not offered as adds or curation calls",
              not (d.claude / "untracked_note.md").exists()
              and not (d.claude / "brand_new_uncommitted.py").exists()
              and not any("untracked_note" in ln or "brand_new_uncommitted" in ln
                          for ln in out.splitlines() if ln.strip().startswith(("+ ", "? "))))
        warn_line = next((ln for ln in out.splitlines() if "uncommitted work is NOT in the packets" in ln), "")
        check("D4 ...but the run WARNS that uncommitted work exists and is not in the packets "
              "(naming the modified and the untracked files), so a 'stale' packet is explained",
              "server.py" in warn_line and "tool.py" in warn_line
              and "untracked_note.md" in warn_line and "Commit first" in warn_line, f"{warn_line[:200]}")

        # ── E. the never-copied list, end to end ─────────────────────────────
        never_names = ["old2.md", ".env.local", "app.af", "voice_profiles.json", "x.json", "app.db",
                       "index.html", "REPORT_2026-10-03.html", "OCTOBER_READINESS_WORK.md",
                       "NOVEMBER_PLAN_WORK.md", "run.log", "x.pyc", "link_to_readme", "forced.md",
                       "legacy.md", "helper.py.bak-20260920-fix"]
        leaked = [n for n in never_names for pk in (s.claude, s.gpt) if (pk / n).exists()]
        check("E1 none of the never-copied files reached either packet",
              not leaked, f"{leaked}")
        rc, dry_out = run_cli(*Scn(base, "main2").args())
        skipped_ok = all(tok in dry_out for tok in (
            "archive/old2.md", ".env.local", "creds/app.af", "voice_profiles.json",
            "transporter/stations/s1/x.json", "data/app.db", "website/index.html",
            "REPORT_2026-10-03.html", "OCTOBER_READINESS_WORK.md", "NOVEMBER_PLAN_WORK.md", "logs/run.log",
            "link_to_readme", "Shared July/forced.md"))
        check("E2 the plan lists each excluded NEW file with its reason (so the PM can see what was skipped) — "
              "including a future arc's working paper, listed as SKIPPED rather than added",
              skipped_ok and re.search(r"x NOVEMBER_PLAN_WORK\.md +\[the housekeeping working paper", dry_out)
              is not None, "")

        e = Scn(base, "unreadable")
        # four never-copied-class members: one with a source row (config/app.env), and three a human
        # hand-placed with NO source row and no tracked counterpart (the name alone must condemn them —
        # including a stray working paper: nothing else could tell it from a legitimate overlay)
        put(e.claude, "voice_profiles.json", "{\"synthetic\": \"hand-copied real config\"}\n")
        put(e.claude, ".env.hand", "SYNTHETIC_PLACEHOLDER=3\n")
        put(e.claude, "STRAY_WORK.md", "a working paper somebody copied in by hand\n")
        doomed = [e.claude / "app.env", e.claude / "voice_profiles.json", e.claude / ".env.hand",
                  e.claude / "STRAY_WORK.md"]
        for p in doomed:
            p.chmod(0o000)
        try:
            rc, out = run_cli(*e.args("--apply"))
            gone = [p.name for p in doomed if not p.exists()]
            if os.geteuid() == 0:
                check("E3 never-copied-class packet members are removed (running as root: chmod 000 "
                      "cannot also prove they are not opened)",
                      rc == 0 and len(gone) == 4, f"rc={rc} gone={gone}")
            else:
                check("E3 never-copied-class packet members — with a source row or without — are removed "
                      "WITHOUT being opened (chmod 000 would make any read crash the run), judged by name",
                      rc == 0 and len(gone) == 4, f"rc={rc} gone={gone} {out[-300:] if rc else ''}")
        finally:
            for p in doomed:
                if p.exists():
                    p.chmod(0o644)

        # ── F. the GPT hard cap ──────────────────────────────────────────────
        f = Scn(base, "cap")
        aug = f.root / "Shared Aug"
        make_gpt_folder(aug / "gpt", f.c1, 41)
        make_claude_min(aug / "claude", f.c1)
        snap_aug = tree_state(aug)
        rc, out = run_cli(*f.args(packets=aug))
        check("F1 a gpt result over 40 files is flagged in the DRY RUN and exits 1",
              rc == 1 and "41" in out and "40" in out and "refus" in out.lower(), f"rc={rc}")
        rc, out = run_cli(*f.args("--apply", packets=aug))
        check("F2 --apply REFUSES a gpt result over 40 and writes nothing — to either packet",
              rc == 1 and tree_state(aug) == snap_aug, f"rc={rc}")
        rc, out = run_cli(*f.args("--apply", "--packet", "claude", packets=aug))
        gpt_before = {k[len("gpt/"):]: v for k, v in snap_aug.items()
                      if k.startswith("gpt/") and k != "gpt/"}
        check("F3 --packet claude still syncs while the gpt packet is blocked",
              rc == 0 and read(aug / "claude" / "server.py") == "server v2\n"
              and tree_state(aug / "gpt") == gpt_before, f"rc={rc}")

        shutil.rmtree(aug)
        make_gpt_folder(aug / "gpt", f.c1, 40)
        make_claude_min(aug / "claude", f.c1)
        rc, out = run_cli(*f.args("--apply", packets=aug))
        check("F4 exactly 40 files is allowed (the ceiling is >40), with a warning above the 38 target",
              rc == 0 and len(list((aug / "gpt").iterdir())) == 40
              and re.search(r"above the target of 38", out) is not None, f"rc={rc}")
        snap_aug = tree_state(aug)
        rc, out = run_cli(*f.args("--apply", "--add", "gpt:docs/new_doc.md", packets=aug))
        check("F5 an approved --add that would make it 41 is refused (nothing written)",
              rc == 1 and tree_state(aug) == snap_aug and not (aug / "gpt" / "new_doc.md").exists(),
              f"rc={rc}")
        rc, out = run_cli(*f.args("--apply", "--add", "gpt:docs/new_doc.md", "--drop", "gpt:filler_00.md",
                                  packets=aug))
        check("F6 an approved --add with a --drop swap lands (still 40) and the index lists it",
              rc == 0 and read(aug / "gpt" / "new_doc.md") == "new doc\n"
              and not (aug / "gpt" / "filler_00.md").exists()
              and len(list((aug / "gpt").iterdir())) == 40
              and ("new_doc.md", "docs/new_doc.md") in index_rows(read(aug / "gpt" / sp.INDEX_NAME)),
              f"rc={rc} {out[-400:] if rc else ''}")

        # ── G. basename collisions ───────────────────────────────────────────
        def dup_files(r: Path) -> None:
            put(r, "a/dup.md", "dup a\n")
            put(r, "b/dup.md", "dup b\n")
        g = Scn(base, "collide", c2_extra=dup_files)
        snap_g = tree_state(g.packets)
        rc, out = run_cli(*g.args("--apply"))
        check("G1 two new files sharing a basename STOP the run, and the message names both",
              rc == 1 and "a/dup.md" in out and "b/dup.md" in out and "collision" in out.lower(),
              f"rc={rc}")
        check("G2 ...and nothing was written (neither packet, no history, no temp files)",
              tree_state(g.packets) == snap_g)

        def clash_with_member(r: Path) -> None:
            put(r, "docs/README.md", "a second README\n")
        h = Scn(base, "collide2", c2_extra=clash_with_member)
        snap_h = tree_state(h.packets)
        rc, out = run_cli(*h.args("--apply"))
        check("G3 a new file that collides with an EXISTING packet file stops the run and names both",
              rc == 1 and "docs/README.md" in out and "README.md" in out and tree_state(h.packets) == snap_h,
              f"rc={rc}")

        # ── H. refusals and edges ────────────────────────────────────────────
        i = Scn(base, "noindex")
        (i.gpt / sp.INDEX_NAME).unlink()
        snap_i = tree_state(i.packets)
        rc, out = run_cli(*i.args("--apply"))
        check("H1 a packet with no readable index (no snapshot HEAD) is refused with an explanation, "
              "writing nothing",
              rc == 1 and "PACKET_INDEX" in out and tree_state(i.packets) == snap_i, f"rc={rc}")

        j = Scn(base, "older")
        put(j.repo, "server.py", "server v3 (newer than the --head asked for)\n")
        git(j.repo, "add", "-A")
        git(j.repo, "commit", "-q", "-m", "c3")
        rc, out = run_cli(*j.args("--apply", "--head", j.c2))
        check("H2 --head can name another revision: the packet is synced to THAT commit's content "
              "(C2), not the repo's tip (C3)",
              rc == 0 and read(j.claude / "server.py") == "server v2\n"
              and f"**Snapshot HEAD:** `{j.c2}`" in read(j.claude / sp.INDEX_NAME), f"rc={rc}")

        rc, out = run_cli(*j.args("--head", j.c1))
        check("H2b a target OLDER than the packet's snapshot is allowed but flagged (it rolls the packet back)",
              rc == 0 and "OLDER" in out, f"rc={rc}")

        k = Scn(base, "default")
        rc2, out2 = run_cli("--repo", str(k.repo), "--date", "2026-10-03")
        check("H3 --packets-dir defaults to `Shared July` under the repo root",
              rc2 == 0 and "Shared July" in out2 and parse_summary(out2, "claude") is not None,
              f"rc={rc2}")

        fb = Scn(base, "fallback")
        os.rename(fb.packets, fb.repo / "Shared Aug")
        rc, out = run_cli("--repo", str(fb.repo), "--date", "2026-10-03")
        check("H3b the month folder was renamed: with the default gone and exactly ONE other `Shared *` "
              "folder, that one is used — and the run says so",
              rc == 0 and "Shared Aug" in out and "does not exist" in out
              and parse_summary(out, "claude") is not None, f"rc={rc}")
        two = Scn(base, "twofolders")
        shutil.copytree(two.packets, two.repo / "Shared Aug")
        rc, out = run_cli("--repo", str(two.repo), "--date", "2026-10-03")
        check("H3c with the default AND another `Shared *` folder, the default is used and the other is "
              "named in a note (never a silent guess)",
              rc == 0 and "other packet folders exist (Shared Aug)" in out, f"rc={rc}")
        nofolder = Scn(base, "nofolder")
        shutil.rmtree(nofolder.packets)
        rc, out = run_cli("--repo", str(nofolder.repo), "--date", "2026-10-03")
        check("H3d no packets folder anywhere is a clear refusal", rc == 1 and "packets folder not found" in out,
              f"rc={rc}")

        m = Scn(base, "unlanded")
        git(m.repo, "checkout", "-q", "-b", "feature")
        put(m.repo, "docs/feature_only.md", "unlanded\n")
        git(m.repo, "add", "-A")
        git(m.repo, "commit", "-q", "-m", "feature work")
        rc, out = run_cli(*m.args())
        check("H4 a HEAD that is not on main earns a warning (unlanded work in a packet), not a refusal",
              rc == 0 and "main" in out and "not" in out.lower() and "feature_only.md" in out, f"rc={rc}")

        n = Scn(base, "badflags")
        rc, out = run_cli(*n.args("--packet", "nobody"))
        check("H5 an unknown --packet is a usage error (exit 2)", rc == 2, f"rc={rc}")
        rc, out = run_cli(*n.args("--apply", "--drop", "gpt:no_such_file.md"))
        check("H6 --drop of a file that is not in the plan is refused, not ignored",
              rc == 1 and "no_such_file.md" in out, f"rc={rc}")
        rc, out = run_cli(*n.args("--apply", "--add", "gpt:.env.local"))
        check("H7 --add cannot override the never-copied list (refused FOR THAT REASON — the dotted "
              "path is read intact, not mangled into a 'not tracked' error)",
              rc == 1 and not (n.gpt / ".env.local").exists()
              and "--add .env.local: never copied" in out, f"rc={rc}")
        rc, out = run_cli(*n.args("--add", "claude:.gitignore", "--add", "claude:./README.md"))
        check("H7a --add reads dotfile paths and a leading ./ correctly (a dotfile already in the "
              "packet is a note, not an error)",
              rc == 0 and "--add .gitignore: already in the packet" in out
              and "--add README.md: already in the packet" in out, f"rc={rc}")
        rc, out = run_cli(*n.args("--apply", "--add", "claude:REPORT_2026-10-03.html"))
        check("H7b ...but --add CAN override a judgement-call decline (a report page a human wants in)",
              rc == 0 and read(n.claude / "REPORT_2026-10-03.html").startswith("<html>generated report"),
              f"rc={rc}")

        proc = subprocess.run([sys.executable, str(REPO / "scripts" / "sync_packets.py"), "--help"],
                              capture_output=True, text=True,
                              env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        check("H8 the script runs as a CLI (python scripts/sync_packets.py --help)",
              proc.returncode == 0 and "--apply" in proc.stdout and "--packets-dir" in proc.stdout
              and "--head" in proc.stdout, f"rc={proc.returncode}")

        q = Scn(base, "drift")
        (q.claude / "stay.md").write_text("stay HAND EDITED\n", encoding="utf-8")          # unchanged in git
        (q.gpt / "server.py").write_text("server v2\n", encoding="utf-8")                   # a partial refresh got here first
        os.utime(q.gpt / "server.py", ns=(1_000_000_000_000_000_000, 1_000_000_000_000_000_000))
        rc, out = run_cli(*q.args("--apply"))
        check("H9 a packet file that differs from HEAD although git shows no change is WARNED about "
              "and never overwritten (it may be a deliberate hand edit)",
              rc == 0 and read(q.claude / "stay.md") == "stay HAND EDITED\n"
              and re.search(r"! stay\.md .*which git shows unchanged since", out) is not None,
              f"rc={rc}")
        check("H10 a changed file whose packet copy is ALREADY current (an earlier partial refresh) is "
              "not rewritten and not counted as refreshed",
              (q.gpt / "server.py").stat().st_mtime_ns == 1_000_000_000_000_000_000
              and parse_summary(out, "gpt") == (1, 0, 1, 4), f"gpt={parse_summary(out, 'gpt')}")

        v = Scn(base, "veto")
        rc, out = run_cli(*v.args("--apply", "--drop", "claude:another.py"))
        check("H11 --drop vetoes a planned automatic add (the rest of the plan still lands)",
              rc == 0 and not (v.claude / "another.py").exists() and (v.claude / "new_doc.md").exists()
              and "another.py" not in read(v.claude / sp.INDEX_NAME), f"rc={rc}")

        # ── I. the tool's own interrupted-write debris (`.<name>.sync-tmp`) ───
        # A hard kill (SIGKILL, power loss) between the temp write and the rename leaves one behind.
        # It must be transient: never a member, never indexed, never counted, and cleaned up.
        def plant_debris(sc: Scn) -> None:
            for pk in (sc.claude, sc.gpt):
                put(pk, ".stay.md.sync-tmp", "half-written junk\n")       # its target is only kept
                put(pk, ".server.py.sync-tmp", "half-written junk\n")     # its target is refreshed in this run
                put(pk, ".other.py.sync-tmp", "half-written junk\n")      # its target does not exist at all
        db = Scn(base, "debris")
        plant_debris(db)
        before = tree_state(db.packets)
        rc, out = run_cli(*db.args())
        check("I1 a DRY RUN ignores the leftovers — not planned, not counted (same counts as without them), "
              "named in a note — and deletes nothing",
              rc == 0 and tree_state(db.packets) == before and "leftover temp file" in out
              and parse_summary(out, "claude") == (4, 3, 3, 7) and parse_summary(out, "gpt") == (2, 0, 1, 3)
              and "GPT count: 6/40" in out,
              f"rc={rc} claude={parse_summary(out, 'claude')} gpt={parse_summary(out, 'gpt')}")
        rc, out = run_cli(*db.args("--apply"))
        left = [n for n in files_in(db.claude) + files_in(db.gpt) if n.endswith(".sync-tmp")]
        check("I2 --apply deletes the leftovers (saying so), recovers cleanly — no false 'folder differs from "
              "the plan' alarm for the one whose target is refreshed — and the real refresh still lands",
              rc == 0 and not left and "deleted leftover temp file" in out
              and read(db.claude / "server.py") == "server v2\n" and read(db.gpt / "server.py") == "server v2\n",
              f"rc={rc} left={left} {out[-300:] if rc else ''}")
        idx_both = read(db.claude / sp.INDEX_NAME) + read(db.gpt / sp.INDEX_NAME)
        cnt_c = int(re.search(r"\*\*File count:\*\*\s*(\d+)", read(db.claude / sp.INDEX_NAME)).group(1))
        cnt_g = int(re.search(r"\*\*File count:\*\*\s*(\d+) / 40", read(db.gpt / sp.INDEX_NAME)).group(1))
        check("I3 the leftovers are never indexed and never counted (both counts equal the real folders'; "
              "no source-map row for any of them)",
              "sync-tmp" not in idx_both and cnt_c == len(files_in(db.claude)) == 15     # 14 members + index
              and cnt_g == len(files_in(db.gpt)) == 6, f"claude {cnt_c}, gpt {cnt_g}")  # 5 members + index

        cap2 = Scn(base, "capdebris")
        aug2 = cap2.root / "Shared Aug"
        make_gpt_folder(aug2 / "gpt", cap2.c1, 40)
        make_claude_min(aug2 / "claude", cap2.c1)
        put(aug2 / "gpt", ".filler_00.md.sync-tmp", "half-written junk\n")
        put(aug2 / "claude", ".server.py.sync-tmp", "half-written junk\n")
        rc, out = run_cli(*cap2.args("--apply", packets=aug2))
        check("I4 a leftover does not count toward the GPT cap: a folder of exactly 40 real files plus one "
              "leftover still syncs, and ends at 40 with the leftover gone",
              rc == 0 and len(list((aug2 / "gpt").iterdir())) == 40
              and not (aug2 / "gpt" / ".filler_00.md.sync-tmp").exists()
              and not (aug2 / "claude" / ".server.py.sync-tmp").exists(), f"rc={rc} {out[-300:] if rc else ''}")

        # ── J. a hand edit is never silently overwritten — even when its source changed in git ────────
        # A refresh may replace a packet file only if that file IS some committed version of its source
        # (a stale copy). Bytes that never existed in git for that path are a hand edit: DRIFT.
        ja = Scn(base, "driftA")
        (ja.gpt / "server.py").write_text("server HAND EDIT by the Steward\n", encoding="utf-8")
        rc, out = run_cli(*ja.args("--apply"))
        drift_lines = [ln for ln in out.splitlines() if ln.strip().startswith("! ")]
        check("J1 a MAPPED packet file the Steward hand-edited is NOT overwritten although its source "
              "changed in git: it is reported as DRIFT (named) while the clean claude copy still refreshes",
              rc == 0 and read(ja.gpt / "server.py") == "server HAND EDIT by the Steward\n"
              and read(ja.claude / "server.py") == "server v2\n"
              and any("server.py" in ln for ln in drift_lines)
              and parse_summary(out, "gpt") == (1, 0, 1, 4),
              f"rc={rc} gpt server.py={read(ja.gpt / 'server.py')!r} drift={drift_lines} gpt={parse_summary(out, 'gpt')}")
        idx_ja = read(ja.gpt / sp.INDEX_NAME)
        check("J2 the index says so: a 'Not byte-identical to the committed copy' section names the file "
              "(the claude index, which has no drift, has no such section)",
              "Not byte-identical to the committed copy" in idx_ja and "- `server.py`" in idx_ja
              and "Not byte-identical" not in read(ja.claude / sp.INDEX_NAME))
        rc, out = run_cli(*ja.args("--apply", "--add", "gpt:server.py"))
        check("J3 an explicit --add of that source takes the repo's copy over the edit; the DRIFT warning "
              "and the index section go away",
              rc == 0 and read(ja.gpt / "server.py") == "server v2\n" and "DRIFT" not in out
              and "Not byte-identical" not in read(ja.gpt / sp.INDEX_NAME), f"rc={rc}")

        jb = Scn(base, "driftB")
        overlay = "# my own overlay notes: NOT a copy of any repo file\n"
        put(jb.gpt, "extra_adopted.py", overlay)       # no index row; the name matches ONE tracked file, which changed
        rc, out = run_cli(*jb.args("--apply"))
        check("J4 a hand-added overlay with NO index row, whose basename uniquely matches a repo file that "
              "changed, is NOT overwritten (DRIFT) — while the claude packet's own genuine stale copy of "
              "that file still refreshes",
              rc == 0 and read(jb.gpt / "extra_adopted.py") == overlay
              and read(jb.claude / "extra_adopted.py") == "adopted v2\n"
              and any("extra_adopted.py" in ln for ln in out.splitlines() if ln.strip().startswith("! "))
              and parse_summary(out, "gpt") == (2, 0, 1, 4),
              f"rc={rc} gpt={parse_summary(out, 'gpt')}")

        jc = Scn(base, "partialrefresh")
        for pk in (jc.claude, jc.gpt):
            (pk / "server.py").write_text("server v2\n", encoding="utf-8")      # what a partial refresh at C2 left
        put(jc.repo, "server.py", "server v3\n")
        git(jc.repo, "add", "-A")
        git(jc.repo, "commit", "-q", "-m", "c3")
        rc, out = run_cli(*jc.args("--apply"))
        check("J5 a packet file that is an INTERMEDIATE committed version (an earlier partial refresh: "
              "neither the snapshot's nor HEAD's) is a stale copy, not a hand edit — it refreshes, no DRIFT",
              rc == 0 and read(jc.claude / "server.py") == "server v3\n"
              and read(jc.gpt / "server.py") == "server v3\n" and "DRIFT" not in out, f"rc={rc}")

        jd = Scn(base, "driftunreadable")
        (jd.gpt / "server.py").chmod(0o000)
        try:
            rc, out = run_cli(*jd.args("--apply"))
        finally:
            (jd.gpt / "server.py").chmod(0o644)
        if os.geteuid() == 0:
            check("J6 (skipped: running as root, chmod 000 cannot make a file unreadable)", True)
        else:
            check("J6 a packet file that cannot be read cannot be judged: it is DRIFT ('could not be read'), "
                  "not overwritten",
                  rc == 0 and read(jd.gpt / "server.py") == "server v1\n" and "could not be read" in out,
                  f"rc={rc} gpt server.py={read(jd.gpt / 'server.py')!r}")

    passed = sum(1 for _, ok, _ in _results if ok)
    print("\n" + "=" * 60)
    print(f"RESULT: {passed}/{len(_results)} checks passed")
    print("=" * 60)
    return 0 if passed == len(_results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
