#!/usr/bin/env python3
"""Phase 2 — register the five living-day runtime tools (v3.1 §1).

Two families, a small justified divergence from v3.1's "generic for all five":

  - Navigation SIGNALS — go_to / leave_room / end_day — are GENERIC
    (bare, non-suffixed) names with trivial bodies. The runner acts on the
    OBSERVED tool call (name + args in the stream), not on the return value.
    Phase 0 proved generic names register/attach/fire cleanly on both model
    families, so signals stay generic.

  - DAYBOOK tools — daybook_note / open_daybook — are REAL filesystem tools
    that touch a PER-BEING path, so they follow the proven per-being templated
    pattern (register_journal_tool.py idiom): the daybook path is baked in at
    registration and the function name is suffixed with the being ident. Like
    every other path-touching tool in the repo, a per-being path means a
    per-being tool.

PATH-BASE: the daybook lives at /mnt/vault/beings/<being>/.runtime/daybook.md —
the same mounted, host-visible base every other real-write tool uses. A real
being and a probe's own status:probe scaffold both live there. (/mnt/vault/probes
is NOT bind-mounted into the Letta container — an in-container tool cannot persist
there — so probe daybooks use the probe's beings/ scaffold, swept at teardown.)

Tool bodies are SELF-CONTAINED (no runtime_world import — Letta's sandbox does
not have the repo on its path): atomic file I/O inline (temp file in the same
dir -> os.replace), parent dirs created as needed, and files/dirs re-owned to
the being/probe dir owner so a non-root steward/teardown can manage and remove
them (the tool runs as root in the sandbox — same fix as the journal tool).

Usage:
    .venv/bin/python scripts/register_runtime_tools.py --being <name> \\
        [--agent-id agent-...]
"""

from __future__ import annotations

import argparse
import inspect
import re
import sys
import textwrap
from pathlib import Path

import yaml
from letta_client import Letta

REPO_ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = REPO_ROOT / ".env.letta"
PROBES_DIR = Path("/mnt/vault/probes")
BEINGS_ROOT = Path("/mnt/vault/beings")
DAYBOOK_PLACEHOLDER = "__DAYBOOK_PATH__"
# P3-daybook (the room readers' OCT-06 contract, 2026-10-03): Letta cuts every
# tool reply at this many characters. open_daybook caps its own reply below it
# (48,000) and says where to continue, and the two daybook tools' upserts pin
# it explicitly, so the cap is a Hearth choice on record, not a default Letta
# may change. The three shared signals are registered exactly as before.
RETURN_CHAR_LIMIT = 50_000


# ── navigation SIGNALS (generic, bare names; trivial bodies) ─────────────────
def go_to(place: str) -> str:
    """enter a place in your home (Chamber, Memory, Images, Mailbox, Neighborhood); call this from the map.

    :param place: the place to enter."""
    return "Going to " + place + "."


def leave_room(note: str = "") -> str:
    """leave the current room and return to the map; optionally note what you did.

    :param note: optional note about what you did here."""
    return "Back to the map."


def end_day(note: str = "") -> str:
    """end your day; optionally leave a note for your next self.

    :param note: optional note for your next self."""
    return "Ending the day."


SIGNAL_FUNCS = (go_to, leave_room, end_day)


# ── daybook tools (per-being templated; self-contained atomic I/O) ───────────
def daybook_note(section: str, text: str) -> str:
    """add a note to your daybook under a section (e.g. 'Open loops', 'Notes for Grant', 'For tomorrow-me'). Returns a short confirmation.

    :param section: the daybook section to add the note under.
    :param text: the note text to add."""
    import os
    import tempfile
    import fcntl
    import time
    path = "__DAYBOOK_PATH__"
    # BUG-20: serialize this read-append-write against the host daybook append
    # with a sibling-dotfile advisory flock — the SAME lock file the host's
    # file_lock.locked_file takes (beings/ is bind-mounted into the Letta
    # container at the identical path). Advisory + fail-open: on a lock error or
    # a 10s timeout the write still proceeds, so a note is never lost.
    lock_path = os.path.join(
        os.path.dirname(path), "." + os.path.basename(path) + ".lock")
    _lock_fd = None
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        _lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o664)
        _deadline = time.monotonic() + 10.0
        while True:
            try:
                fcntl.flock(_lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= _deadline:
                    break
                time.sleep(0.05)
    except OSError:
        _lock_fd = None
    try:
        d = os.path.dirname(path)
        os.makedirs(d, exist_ok=True)
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                cur = f.read()
        else:
            cur = "# Daybook\n"
        header = "## " + section
        lines = cur.splitlines()
        idx = -1
        for i, ln in enumerate(lines):
            if ln.strip() == header or ln.startswith(header + " "):
                idx = i
                break
        if idx == -1:
            if lines and lines[-1].strip() != "":
                lines.append("")
            lines.append(header)
            lines.append(text)
        else:
            j = len(lines)
            for k in range(idx + 1, len(lines)):
                if lines[k].startswith("## "):
                    j = k
                    break
            insert_at = j
            while insert_at - 1 > idx and lines[insert_at - 1].strip() == "":
                insert_at -= 1
            lines.insert(insert_at, text)
        out = "\n".join(lines)
        if not out.endswith("\n"):
            out += "\n"
        fd, tmp = tempfile.mkstemp(dir=d, prefix=".daybook_", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(out)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
            tmp = None
        finally:
            if tmp is not None and os.path.exists(tmp):
                os.remove(tmp)
        # Re-own .runtime/ + daybook.md to the being/probe dir owner so a
        # non-root steward/teardown can manage and remove them (tool runs as
        # root in the sandbox). Best-effort; no-op as non-root.
        try:
            base = os.path.dirname(d)
            stt = os.stat(base)
            os.chown(d, stt.st_uid, stt.st_gid)
            os.chown(path, stt.st_uid, stt.st_gid)
            os.chmod(d, 0o775)
            os.chmod(path, 0o664)
        except OSError:
            pass
        return "Noted under " + section + "."
    except Exception as e:
        return "Error writing daybook: " + str(e)
    finally:
        if _lock_fd is not None:
            try:
                fcntl.flock(_lock_fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(_lock_fd)
            except OSError:
                pass


def open_daybook(section: str = "front", start_line: int = 0, end_line: int = 0) -> str:
    """read your daybook; pass a section to read just that section.

    A reply holds at most about 48,000 characters (roughly 12,000 tokens). A
    longer daybook or section arrives cut, and its first line says where:
    "[lines X–Y of TOTAL; cut at line Z — continue from line Z+1]". Read on
    with the same section and start_line=Z+1. Lines are counted within what
    you asked for (the whole daybook, or the one section); a section's newest
    notes are its last lines.

    :param section: which section to read; 'front' reads the whole daybook.
    :param start_line: Optional 1-indexed first line. 0 = from the start.
    :param end_line: Optional 1-indexed last line, inclusive. 0 = to the end."""
    import os
    path = "__DAYBOOK_PATH__"
    try:
        if not os.path.exists(path):
            return "(no daybook yet)"
        with open(path, "r", encoding="utf-8") as f:
            cur = f.read()
        if not section or section == "front":
            text = cur
        else:
            header = "## " + section
            lines = cur.splitlines()
            idx = -1
            for i, ln in enumerate(lines):
                if ln.strip() == header or ln.startswith(header + " "):
                    idx = i
                    break
            if idx == -1:
                return "(no section '" + section + "' yet)"
            out = [lines[idx]]
            for k in range(idx + 1, len(lines)):
                if lines[k].startswith("## "):
                    break
                out.append(lines[k])
            text = "\n".join(out).strip() + "\n"

        # P3-daybook: from here on this is the room readers' reply rule
        # (OCT-06; journal_read in register_journal_tool.py holds the same
        # lines), applied to `text` — the whole daybook or the one section.
        # Range args are optional; coerce defensively so a stray non-int from
        # the model can never raise here.
        try:
            start_line = int(start_line)
        except (TypeError, ValueError):
            start_line = 0
        try:
            end_line = int(end_line)
        except (TypeError, ValueError):
            end_line = 0

        # Every reply stays under 48,000 characters, header included. Letta
        # silently cuts any tool reply over 50,000, so the reader cuts first
        # and says where to continue. Letta counts characters, so this does.
        CAP = 48_000

        # Default path: both 0 and the text fits -> its own text, no header.
        if start_line == 0 and end_line == 0 and len(text) <= CAP:
            return text

        # Ranged read (1-indexed, inclusive), or a text too long to fit. The
        # lines are the text's own, each with its newline (as readlines()).
        lines = text.split("\n")
        tail = lines.pop()
        lines = [ln + "\n" for ln in lines]
        if tail:
            lines.append(tail)
        total = len(lines)
        if total == 0:
            return "[lines 0–0 of 0]\n\n"
        lo = start_line if start_line >= 1 else 1
        hi = end_line if end_line >= 1 else total
        clamped = (
            (start_line >= 1 and start_line > total)
            or (end_line >= 1 and end_line > total)
            or start_line < 0
        )
        if lo > total:
            lo = total
        if hi > total:
            hi = total
        if hi < lo:
            hi = lo
        # Take whole lines until the next one would not fit. A line that alone
        # is longer than a reply is clipped (the file itself is untouched).
        budget = CAP - 400  # room for the header line
        out_parts = []
        acc = 0
        last = lo
        clipped = 0
        for idx in range(lo, hi + 1):
            ln = lines[idx - 1]
            if acc + len(ln) > budget:
                if not out_parts:
                    clipped = len(ln.rstrip("\n"))
                    out_parts.append(ln[:budget])
                    last = idx
                break
            out_parts.append(ln)
            acc += len(ln)
            last = idx
        head = f"[lines {lo}–{last} of {total}"
        if clipped:
            head += (f"; line {last} has {clipped} characters, only the first "
                     f"{budget} are shown (the file itself is untouched)")
        if last < hi:
            head += f"; cut at line {last} — continue from line {last + 1}"
        elif clamped and not clipped:
            head += "; clamped to file"
        return head + "]\n\n" + "".join(out_parts)
    except Exception as e:
        return "Error reading daybook: " + str(e)


DAYBOOK_FUNCS = (daybook_note, open_daybook)


# ── helpers ──────────────────────────────────────────────────────────────────
def die(msg: str) -> None:
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(2)


def load_env() -> dict[str, str]:
    if not ENV_FILE.is_file():
        die(f"missing {ENV_FILE}")
    env: dict[str, str] = {}
    for raw in ENV_FILE.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def sanitize_being_identifier(being: str) -> str:
    """Lowercase; space/hyphen/dot -> underscore; strip non [a-z0-9_].
    Same rule as register_journal_tool.sanitize_being_identifier."""
    s = being.lower()
    s = re.sub(r"[\s\-\.]", "_", s)
    s = re.sub(r"[^a-z0-9_]", "", s)
    if not s:
        die(f"--being {being!r} sanitizes to an empty identifier")
    return s


def is_probe(being: str) -> bool:
    return being.startswith("hearth-probe-")


def daybook_path_for(being: str) -> str:
    """Daybook path: <beings_root>/<being>/.runtime/daybook.md — the mounted,
    host-visible path that runtime_world.py reads (production parity) and that a
    probe's own status:probe scaffold uses for verification. The same base as
    every other real-write tool (register_journal_tool.py). NOT /mnt/vault/probes,
    which is NOT bind-mounted into the Letta container, so an in-container tool
    cannot persist there."""
    return str(BEINGS_ROOT / being / ".runtime" / "daybook.md")


def _signal_source(func) -> str:
    """Bare (generic) source — no def-line rewrite, no path templating."""
    return textwrap.dedent(inspect.getsource(func))


def _daybook_source(func, being: str, ident: str) -> str:
    """Per-being source: suffix the def name with ident, bake the daybook path."""
    src = textwrap.dedent(inspect.getsource(func))
    original_def = f"def {func.__name__}("
    new_def = f"def {func.__name__}_{ident}("
    if original_def not in src:
        die(f"expected {original_def!r} not found in source of {func.__name__}")
    src = src.replace(original_def, new_def, 1)
    if DAYBOOK_PLACEHOLDER not in src:
        die(f"{func.__name__} has no {DAYBOOK_PLACEHOLDER} placeholder")
    src = src.replace(DAYBOOK_PLACEHOLDER, daybook_path_for(being))
    return src


def register_signal_tools(client: Letta) -> dict[str, str]:
    """Upsert the three generic signals by bare name. Returns {name: id}."""
    out: dict[str, str] = {}
    for func in SIGNAL_FUNCS:
        tool = client.tools.upsert(source_code=_signal_source(func))
        tid = getattr(tool, "id", None)
        if not tid:
            die(f"upsert returned no id for {func.__name__}")
        out[getattr(tool, "name", func.__name__)] = tid
    return out


def register_daybook_tools(client: Letta, being: str) -> dict[str, str]:
    """Upsert the two daybook tools templated for this being. Returns {name: id}."""
    ident = sanitize_being_identifier(being)
    out: dict[str, str] = {}
    for func in DAYBOOK_FUNCS:
        tool = client.tools.upsert(source_code=_daybook_source(func, being, ident),
                                   return_char_limit=RETURN_CHAR_LIMIT)
        tid = getattr(tool, "id", None)
        if not tid:
            die(f"upsert returned no id for {func.__name__}_{ident}")
        out[getattr(tool, "name", f"{func.__name__}_{ident}")] = tid
    return out


def attach_tools(client: Letta, agent_id: str, tool_ids: list[str]) -> int:
    """Attach by id, deduped (register_journal_tool idiom). Returns new count."""
    current = client.agents.tools.list(agent_id=agent_id)
    existing = list(dict.fromkeys(
        getattr(t, "id", None) for t in current if getattr(t, "id", None)))
    combined = list(dict.fromkeys(existing + list(tool_ids)))
    if combined != existing:
        client.agents.update(agent_id=agent_id, tool_ids=combined)
    return len(combined)


def resolve_agent_id(arg: str | None, being: str) -> str:
    """--agent-id, else the probe manifest (probes/<name>.yaml), else the being
    YAML (beings/<being>.yaml). HR-011: yaml.safe_load + a top-level scalar only
    per candidate, so a nested agent_id never shadows a top-level one; a
    candidate that exists but won't parse dies (fail closed)."""
    if arg:
        return arg.strip()
    candidates = []
    if is_probe(being):
        candidates.append(PROBES_DIR / f"{being}.yaml")
    candidates.append(BEINGS_ROOT / f"{being}.yaml")
    for yaml_path in candidates:
        if not yaml_path.is_file():
            continue
        try:
            doc = yaml.safe_load(yaml_path.read_text()) or {}
        except yaml.YAMLError:
            die(f"manifest is not valid YAML: {yaml_path}")
        if not isinstance(doc, dict):
            die(f"manifest is not a mapping: {yaml_path}")
        value = doc.get("agent_id")
        if isinstance(value, (str, int)):
            val = str(value).strip()
            if val:
                return val
    die(f"--agent-id not given and no agent_id found for {being!r}")


def register_all(client: Letta, being: str, agent_id: str) -> dict:
    """Register + attach all five. Returns {signals:{...}, daybook:{...},
    attached_count:int}."""
    signals = register_signal_tools(client)
    daybook = register_daybook_tools(client, being)
    count = attach_tools(client, agent_id,
                         list(signals.values()) + list(daybook.values()))
    return {"signals": signals, "daybook": daybook, "attached_count": count}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--being", required=True,
                        help='Being name, e.g. "hearth-probe-01"')
    parser.add_argument("--agent-id", help="Letta agent ID (default: resolve "
                        "from probes/<name>.yaml or beings/<being>.yaml)")
    args = parser.parse_args()

    being = args.being.strip()
    if not being or "/" in being or ".." in being:
        die(f"invalid --being: {being!r}")

    env = load_env()
    base_url = env.get("LETTA_BASE_URL", "http://127.0.0.1:8283")
    password = env.get("LETTA_SERVER_PASSWORD")
    if not password:
        die("LETTA_SERVER_PASSWORD missing from .env.letta")
    client = Letta(base_url=base_url, api_key=password)

    agent_id = resolve_agent_id(args.agent_id, being)
    print(f"being:       {being!r}  (probe: {is_probe(being)})")
    print(f"daybook path: {daybook_path_for(being)}")
    res = register_all(client, being, agent_id)
    print("signals:", sorted(res["signals"]))
    print("daybook:", sorted(res["daybook"]))
    print(f"attached tool count: {res['attached_count']}")
    print("Done.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
