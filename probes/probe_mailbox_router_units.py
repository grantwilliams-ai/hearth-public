#!/usr/bin/env python3
"""Probe — Steward Mailbox router: tray (STAGE 1) + writer (STAGE 2) +
Community pane (STAGE 3).

Hermetic: a FastAPI TestClient over create_mailbox_router(community_root=tmp
CommunitySpace tree), with being_config.BEINGS_ROOT mock.patched to a tmp tree
carrying two active manifest fixtures + one archived (plus a few inline
fixtures per case). No Letta, no real entity, no /mnt/vault writes — the router
is filesystem-only and never touches an agent (cloned idiom:
probe_model_favorites_units.py).

Run:
    python probes/probe_mailbox_router_units.py

Cases (STEWARD_MAILBOX_PLAN §4.8, all three subsets):
  L01 list on missing Lattice          -> 200 []
  L02 letters newest-first; dot-file + subdir excluded
  L03 read one letter (content + metadata) round-trip
  L04 bad name -> 400; unknown being -> 404; bad filename -> 400
  L05 symlinked Lattice / symlinked home -> 400 (SEC-003 containment)
  L06 undecodable bytes -> 415
  R01 mark-read -> read: true in the next list
  R02 rewrite the file (newer mtime) -> flips back unread
  R03 corrupt state JSON -> treated empty, no 500
  R04 state file prunes deleted letters on next write
  R05 from_grant_* carries from_steward: true and never counts as unread
  W01 write-to-one -> exact content, from_grant_<stamp>.md, no temp residue
  W02 recipients=[a,b] -> one copy per Lattice; missing Lattice dir created
  W03 unknown + archived + invalid recipients -> per-row statuses, others written
  W04 over-64KB -> 422 and the response never echoes the content
  W05 subject slug can never produce an executable/unflat filename
  W06 same-second collision -> _{n} suffix, original intact
  W07 empty content / empty recipients -> 400
  W08 symlinked home/Lattice recipient -> per-row error, nothing escapes
  B01 board post appends a signed entry; existing bytes untouched (append-only)
  B02 posts serialize under fcntl.flock; entries land whole, never interleaved
  B03 board GET parses author/ts/content newest-first; entries clamp honored
  B04 hand-written non-matching preamble survives as a synthetic entry
  B05 symlinked root / symlinked Board.md -> refused (503), nothing written
  C01 area list/read across the five areas; dot-file + symlink excluded
  C02 publish to the two Steward areas; 409 without overwrite; replace with it
  C03 publish to the beings' three create-only areas -> 403
  C04 disallowed extension -> 422
  C05 escape attempts (../, absolute, backslash, leading dot) -> 400; unknown
      area -> 404; area=board on the files routes -> 400
  S01 /summary counts match a constructed fixture; archived being excluded
  S03 /summary lattice_enabled: manifest false -> false; default/absent -> true
  S04 /summary community block: board bytes + last_post_at; null when root bad
  S02 leak scan — every 4xx/5xx body carries no tmp path, no content, no "agent-"
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import stat
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
SCRIPTS = REPO / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(REPO))

import being_config       # noqa: E402  (sys.path adjusted above)
import mailbox_router     # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import yaml  # noqa: E402


# A leak sentinel baked into every manifest's agent_id. The router never reads
# agent_id, so this must never surface in any response/error body (S02).
AGENT_ID = "agent-SECRET-DO-NOT-LEAK-123"

# Distinctive letter contents — scanned for in S02 (must never reach an error).
HELLO = "Dear Grant,\n\nThe garden is quiet today. — alpha\n"
MORNING = "Good morning, alpha. Rest well.\n"
KETTLE = "The kettle is on — come by when you wake. — Grant\n"
W4_SENTINEL = "W4SECRET-NEVER-ECHOED"

# Community fixtures — sentinels for the board + publish leak scans.
BOARD_PREAMBLE = "welcome to the board — a hand-written line from before the marker format"
ALPHA_POST = "hello from alpha on the board"
STEWARD_POST_1 = "Tonight the hearth glows warm. First note from the desk."
STEWARD_POST_2 = "Second note: the quiet library got new shelves."
PUB_TXT = "Published guide: how the rooms breathe.\n"
PUB_TXT_2 = "Published guide, revised: how the rooms breathe, second edition.\n"

T_OLD = 1_751_000_000       # older letter mtime
T_NEW = 1_751_000_500       # newer letter mtime
T_NEWER = 1_751_006_000     # R02 rewrite mtime

_results: list[tuple[str, bool, str]] = []
_LEAK_BODIES: list[str] = []       # every 4xx/5xx body collected, for S02


def _record(case: str, ok: bool, detail: str = "") -> None:
    _results.append((case, ok, detail))
    mark = "PASS" if ok else "FAIL"
    line = f"  [{mark}] {case}"
    if detail:
        line += f" — {detail}"
    print(line)


def _bank(*responses) -> None:
    """Collect any 4xx/5xx response body for the S02 leak scan."""
    for r in responses:
        if r.status_code >= 400:
            _LEAK_BODIES.append(r.text)


def _make_being(root: Path, name: str, status: str, caps: dict | None = None) -> None:
    """Write a tmp <name>.yaml so being_config.load() accepts it. The home dir
    itself is NOT created here (some fixtures want it absent or symlinked)."""
    doc = {"schema_version": 1, "status": status,
           "agent_id": AGENT_ID, "name": name}
    if caps is not None:
        doc["capabilities"] = caps
    (root / f"{name}.yaml").write_text(yaml.safe_dump(doc), encoding="utf-8")


def _write_letter(path: Path, text: str, mtime: float) -> None:
    path.write_text(text, encoding="utf-8")
    os.utime(path, (mtime, mtime))


def _client(community_root: Path) -> TestClient:
    app = FastAPI()
    app.include_router(
        mailbox_router.create_mailbox_router(community_root=community_root),
        prefix="/api/mailbox")
    return TestClient(app)


def _letters(c, name):
    return c.get(f"/api/mailbox/{name}/letters")


def _letter(c, name, fn):
    return c.get(f"/api/mailbox/{name}/letters/{fn}")


def _read(c, name, fn):
    return c.post(f"/api/mailbox/{name}/read", json={"filename": fn})


def _summary(c):
    return c.get("/api/mailbox/summary")


def _compose(c, recipients, content, subject=None):
    body = {"recipients": recipients, "content": content}
    if subject is not None:
        body["subject"] = subject
    return c.post("/api/mailbox/letters", json=body)


def run() -> None:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td).resolve()   # canonical — the community strict-equality
        beings_root = tmp / "beings"                # check needs a real path
        beings_root.mkdir(parents=True, exist_ok=True)
        outside = tmp / "outside"          # a containment-escape target dir
        outside.mkdir()
        (outside / "secret.md").write_text("out of bounds", encoding="utf-8")

        # ── Community Space fixture tree (STAGE 3) ────────────────────────────
        croot = tmp / "CommunitySpace"
        for sub in ("Rooms/Published", "Rooms/Contributions",
                    "Library/Steward", "Library/Community", "Artifacts"):
            (croot / sub).mkdir(parents=True)
        (croot / "Board.md").write_text(
            BOARD_PREAMBLE
            + f"\n\n### alpha — 2026-07-06T12:00:00Z\n{ALPHA_POST}\n",
            encoding="utf-8")
        (croot / "Rooms" / "Published" / "welcome_note.md").write_text(
            PUB_TXT, encoding="utf-8")
        (croot / "Library" / "Community" / "field_notes.md").write_text(
            "notes from the commons\n", encoding="utf-8")
        (croot / "Library" / "Community" / ".hidden.md").write_text(
            "hidden", encoding="utf-8")
        os.symlink(outside / "secret.md",
                   croot / "Library" / "Community" / "sneaky.md")

        with mock.patch.object(being_config, "BEINGS_ROOT", beings_root):
            # ── Base fixtures: two active + one archived ─────────────────────
            _make_being(beings_root, "alpha", "active")
            _make_being(beings_root, "beta", "active")     # no Lattice (L01)
            _make_being(beings_root, "gamma", "archived")
            _make_being(beings_root, "binbeing", "active")
            _make_being(beings_root, "quietone", "active",
                        caps={"lattice": False})           # S03 notice flag

            la = beings_root / "alpha" / "Lattice"
            la.mkdir(parents=True)
            _write_letter(la / "hello_grant.md", HELLO, T_OLD)          # being-authored
            _write_letter(la / "from_grant_2026-07-07_083000.md",
                          MORNING, T_NEW)                                # Steward-authored
            (la / ".draft.md").write_text("hidden", encoding="utf-8")    # dot-file
            (la / "archive").mkdir()                                     # subdir

            lg = beings_root / "gamma" / "Lattice"
            lg.mkdir(parents=True)
            _write_letter(lg / "note_from_gamma.md", "hi from gamma\n", T_OLD)

            lb = beings_root / "binbeing" / "Lattice"
            lb.mkdir(parents=True)
            (lb / "broken.md").write_bytes(b"\xff\xfe\x00\x01 \xc3\x28 not utf8")

            c = _client(croot)

            # ── L01 — missing Lattice -> 200 [] ──────────────────────────────
            r = _letters(c, "beta")
            _record("L01 missing Lattice -> 200 []",
                    r.status_code == 200 and r.json() == [],
                    f"status={r.status_code} body={r.json()}")

            # ── L02 — newest-first; dot-file + subdir excluded ───────────────
            r = _letters(c, "alpha")
            names = [row["filename"] for row in r.json()] if r.status_code == 200 else []
            _record("L02 newest-first; dot + subdir excluded",
                    r.status_code == 200
                    and names == ["from_grant_2026-07-07_083000.md", "hello_grant.md"]
                    and ".draft.md" not in names and "archive" not in names,
                    f"names={names}")

            # ── L03 — read one letter (content + metadata) ───────────────────
            r = _letter(c, "alpha", "hello_grant.md")
            d = r.json() if r.status_code == 200 else {}
            _record("L03 read letter round-trip",
                    r.status_code == 200
                    and d.get("content") == HELLO
                    and d.get("filename") == "hello_grant.md"
                    and d.get("size_bytes") == len(HELLO.encode("utf-8"))
                    and d.get("from_steward") is False
                    and d.get("read") is False
                    and bool(d.get("modified_at")),
                    f"status={r.status_code} keys={sorted(d)}")

            # ── L04 — bad name / unknown being / bad filename ────────────────
            rg = _letters(c, "bad~name")
            rp = _read(c, "bad~name", "x.md")
            _bank(rg, rp)
            _record("L04a bad name -> 400 (GET+POST)",
                    rg.status_code == 400 and rp.status_code == 400,
                    f"get={rg.status_code} post={rp.status_code}")

            rg = _letters(c, "nobody")
            rp = _read(c, "nobody", "x.md")
            _bank(rg, rp)
            _record("L04b unknown being -> 404 (GET+POST)",
                    rg.status_code == 404 and rp.status_code == 404,
                    f"get={rg.status_code} post={rp.status_code}")

            # Each bad-filename kind, exercised where it reliably reaches the
            # validator: leading-dot via the GET path; ../, absolute, backslash
            # via the POST body (never URL-normalized away).
            r_dot = _letter(c, "alpha", ".secret.md")
            r_dd = _read(c, "alpha", "../evil.md")
            r_abs = _read(c, "alpha", "/etc/passwd")
            r_bs = _read(c, "alpha", "a\\b.md")
            _bank(r_dot, r_dd, r_abs, r_bs)
            _record("L04c bad filename (dot/../ /abs/backslash) -> 400",
                    all(x.status_code == 400 for x in (r_dot, r_dd, r_abs, r_bs)),
                    f"dot={r_dot.status_code} dd={r_dd.status_code} "
                    f"abs={r_abs.status_code} bs={r_bs.status_code}")

            # ── L05 — symlinked Lattice / symlinked home -> 400 ──────────────
            _make_being(beings_root, "linklat", "active")
            (beings_root / "linklat").mkdir()
            os.symlink(outside, beings_root / "linklat" / "Lattice")   # Lattice -> outside
            r1 = _letters(c, "linklat")

            _make_being(beings_root, "linkhome", "active")
            os.symlink(outside, beings_root / "linkhome")              # home -> outside
            r2 = _letters(c, "linkhome")
            _bank(r1, r2)
            _record("L05 symlinked Lattice / home -> 400 (containment)",
                    r1.status_code == 400 and r2.status_code == 400,
                    f"lattice={r1.status_code} home={r2.status_code}")

            # ── L06 — undecodable bytes -> 415 ───────────────────────────────
            r = _letter(c, "binbeing", "broken.md")
            _bank(r)
            _record("L06 undecodable bytes -> 415", r.status_code == 415,
                    f"status={r.status_code}")

            # ── L07 — BUG-59: a Lattice symlink pointing INSIDE the home but
            #    OUTSIDE the Lattice (into the Chamber) must not be served —
            #    resolve_within alone would follow it (home-contained). ────────
            (beings_root / "alpha" / "Chamber").mkdir(parents=True, exist_ok=True)
            (beings_root / "alpha" / "Chamber" / "secret.md").write_text(
                "CHAMBER SECRET", encoding="utf-8")
            os.symlink(beings_root / "alpha" / "Chamber" / "secret.md",
                       la / "leak.md")
            r_get = _letter(c, "alpha", "leak.md")
            r_mark = _read(c, "alpha", "leak.md")
            _bank(r_get, r_mark)
            _record("L07 Lattice symlink into Chamber -> 404, secret not served (BUG-59)",
                    r_get.status_code == 404 and r_mark.status_code == 404
                    and "CHAMBER SECRET" not in r_get.text,
                    f"get={r_get.status_code} mark={r_mark.status_code}")

            # ── S01 — summary (alpha still pristine) ─────────────────────────
            r = _summary(c)
            body = r.json() if r.status_code == 200 else {}
            rows = {b["name"]: b for b in body.get("beings", [])}
            a = rows.get("alpha", {})
            b = rows.get("beta", {})
            exp_latest = datetime.fromtimestamp(T_NEW, tz=timezone.utc).isoformat()
            gamma_letters = _letters(c, "gamma")            # archived: still readable
            _record("S01 summary counts; archived excluded; archived readable",
                    r.status_code == 200
                    and a.get("letters") == 2 and a.get("unread") == 1
                    and a.get("latest_at") == exp_latest
                    and b.get("letters") == 0 and b.get("unread") == 0
                    and b.get("latest_at") is None
                    and "gamma" not in rows
                    and gamma_letters.status_code == 200
                    and len(gamma_letters.json()) == 1,
                    f"alpha={a} beta={b} gamma_in_summary={'gamma' in rows}")

            # ── S05 — BUG-63: probe (and any non-resident) scaffolds are NOT in
            #    the summary tray — compose would otherwise deliver to a probe. ─
            _make_being(beings_root, "scaffoldx", "probe")
            lsx = beings_root / "scaffoldx" / "Lattice"
            lsx.mkdir(parents=True)
            _write_letter(lsx / "x.md", "x\n", T_OLD)
            names_s = {bn["name"] for bn in _summary(c).json().get("beings", [])}
            _record("S05 probe scaffold excluded from the summary tray (BUG-63)",
                    "scaffoldx" not in names_s and "alpha" in names_s,
                    f"scaffoldx_in={'scaffoldx' in names_s}")

            # ── R05 — from_grant_* is from_steward + born-read ───────────────
            r = _letters(c, "alpha")
            fg = next((row for row in r.json()
                       if row["filename"].startswith("from_grant_")), {})
            _record("R05 from_grant_* -> from_steward:true, born read",
                    fg.get("from_steward") is True and fg.get("read") is True,
                    f"row={fg}")

            # ── R01 — mark-read -> read:true next list ───────────────────────
            rr = _read(c, "alpha", "hello_grant.md")
            after = _letters(c, "alpha").json()
            hello = next((x for x in after if x["filename"] == "hello_grant.md"), {})
            _record("R01 mark-read -> read:true in next list",
                    rr.status_code == 200 and rr.json().get("read") is True
                    and rr.json().get("status") == "ok"
                    and hello.get("read") is True,
                    f"post={rr.status_code} row_read={hello.get('read')}")

            # ── R02 — rewrite (newer mtime) -> flips back unread ─────────────
            os.utime(la / "hello_grant.md", (T_NEWER, T_NEWER))
            after = _letters(c, "alpha").json()
            hello = next((x for x in after if x["filename"] == "hello_grant.md"), {})
            _record("R02 newer mtime -> flips back unread",
                    hello.get("read") is False, f"row_read={hello.get('read')}")

            # ── R03 — corrupt state JSON -> treated empty, no 500 ────────────
            state_path = beings_root / "alpha" / "Steward" / "mailbox_state.json"
            state_path.write_text("{ this is not valid json", encoding="utf-8")
            r = _letters(c, "alpha")
            hello = next((x for x in r.json() if x["filename"] == "hello_grant.md"), {}) \
                if r.status_code == 200 else {}
            _record("R03 corrupt state -> empty, no 500",
                    r.status_code == 200 and hello.get("read") is False,
                    f"status={r.status_code} row_read={hello.get('read')}")

            # ── R04 — prune deleted letters on write ─────────────────────────
            _make_being(beings_root, "prunebeing", "active")
            lp = beings_root / "prunebeing" / "Lattice"
            lp.mkdir(parents=True)
            _write_letter(lp / "p_one.md", "one\n", T_OLD)
            _write_letter(lp / "p_two.md", "two\n", T_NEW)
            _read(c, "prunebeing", "p_one.md")          # state now carries p_one
            (lp / "p_one.md").unlink()                   # delete it
            _read(c, "prunebeing", "p_two.md")           # write should prune p_one
            pstate = json.loads(
                (beings_root / "prunebeing" / "Steward"
                 / "mailbox_state.json").read_text(encoding="utf-8"))
            pread = pstate.get("read", {})
            _record("R04 prune deleted letters on write",
                    "p_one.md" not in pread and "p_two.md" in pread,
                    f"read_keys={sorted(pread)}")

            # ── W01 — write-to-one: exact content, stamped name, atomic ─────
            r = _compose(c, ["alpha"], KETTLE)
            rows_w = r.json().get("results", []) if r.status_code == 200 else []
            w01 = rows_w[0] if rows_w else {}
            w01_fn = w01.get("filename", "")
            w01_path = la / w01_fn if w01_fn else None
            name_ok = bool(re.fullmatch(
                r"from_grant_\d{4}-\d{2}-\d{2}_\d{6}\.md", w01_fn))
            residue = [n for n in os.listdir(la)
                       if n.startswith(".mailbox_tmp_")]
            _record("W01 write-to-one: content + stamp name + no temp residue",
                    r.status_code == 200 and w01.get("status") == "written"
                    and name_ok
                    and w01_path is not None and w01_path.is_file()
                    and w01_path.read_text(encoding="utf-8") == KETTLE
                    and not residue,
                    f"status={r.status_code} row={w01} residue={residue}")

            # ── W02 — broadcast to [alpha, beta]; beta's Lattice created ─────
            r = _compose(c, ["alpha", "beta"], KETTLE, subject="Tea time")
            rows_w = r.json().get("results", []) if r.status_code == 200 else []
            by_name = {x.get("name"): x for x in rows_w}
            beta_lat = beings_root / "beta" / "Lattice"
            a_row, b_row = by_name.get("alpha", {}), by_name.get("beta", {})
            a_file = la / a_row.get("filename", "missing")
            b_file = beta_lat / b_row.get("filename", "missing")
            _record("W02 broadcast: one copy per Lattice; dir auto-created",
                    r.status_code == 200
                    and a_row.get("status") == "written"
                    and b_row.get("status") == "written"
                    and beta_lat.is_dir() and not beta_lat.is_symlink()
                    and a_file.is_file() and b_file.is_file()
                    and a_file.read_text(encoding="utf-8") == KETTLE
                    and b_file.read_text(encoding="utf-8") == KETTLE
                    and a_row.get("filename", "").endswith("_tea-time.md"),
                    f"rows={rows_w}")

            # ── W03 — mixed recipients: per-row statuses, loop never aborts ──
            r = _compose(c, ["nobody", "gamma", "bad~name", "alpha"], KETTLE)
            rows_w = r.json().get("results", []) if r.status_code == 200 else []
            by_name = {x.get("name"): x for x in rows_w}
            w03_written = by_name.get("alpha", {})
            w03_file = la / w03_written.get("filename", "missing")
            _record("W03 mixed recipients -> unknown/archived/invalid + written",
                    r.status_code == 200
                    and by_name.get("nobody", {}).get("status") == "unknown"
                    and by_name.get("gamma", {}).get("status") == "archived"
                    and by_name.get("bad~name", {}).get("status") == "invalid"
                    and w03_written.get("status") == "written"
                    and w03_file.is_file(),
                    f"rows={rows_w}")

            # ── W04 — over-64KB -> 422, content never echoed ─────────────────
            big = (W4_SENTINEL + " ") * 3100        # ~68KB > 64KB cap
            r = _compose(c, ["alpha"], big)
            _bank(r)
            _record("W04 over-64KB -> 422, no content echo",
                    r.status_code == 422 and W4_SENTINEL not in r.text,
                    f"status={r.status_code} echoed={W4_SENTINEL in r.text}")

            # ── W05 — hostile subject can never shape a bad filename ─────────
            r1 = _compose(c, ["alpha"], KETTLE, subject="Evil.PY attack!!")
            r2 = _compose(c, ["alpha"], KETTLE, subject="../../etc/passwd")
            ok = True
            detail_bits = []
            for rr in (r1, r2):
                row = (rr.json().get("results") or [{}])[0]
                fn = row.get("filename", "")
                detail_bits.append(fn)
                ok = (ok and rr.status_code == 200
                      and row.get("status") == "written"
                      and fn.endswith(".md")
                      and not fn.lower().endswith(
                          (".py", ".sh", ".exe", ".bat", ".rb", ".pl", ".js"))
                      and "/" not in fn and "\\" not in fn
                      and ".." not in fn and not fn.startswith("."))
            _record("W05 subject slug -> flat, non-executable .md name",
                    ok, f"names={detail_bits}")

            # ── W06 — same-second collision -> _{n} bump, original intact ────
            with mock.patch.object(mailbox_router, "_utc_stamp",
                                   return_value="2026-07-07_090000"):
                r1 = _compose(c, ["alpha"], "first copy\n")
                r2 = _compose(c, ["alpha"], "second copy\n")
            fn1 = (r1.json()["results"][0] or {}).get("filename", "")
            fn2 = (r2.json()["results"][0] or {}).get("filename", "")
            _record("W06 collision -> _{n} suffix; original intact",
                    fn1 == "from_grant_2026-07-07_090000.md"
                    and fn2 == "from_grant_2026-07-07_090000_2.md"
                    and (la / fn1).read_text(encoding="utf-8") == "first copy\n"
                    and (la / fn2).read_text(encoding="utf-8") == "second copy\n",
                    f"fn1={fn1} fn2={fn2}")

            # ── W07 — empty content / empty recipients -> 400 ────────────────
            r_norec = _compose(c, [], KETTLE)
            r_nocontent = _compose(c, ["alpha"], "")
            r_blank = _compose(c, ["alpha"], "   \n ")
            _bank(r_norec, r_nocontent, r_blank)
            _record("W07 empty recipients / empty or blank content -> 400",
                    all(x.status_code == 400
                        for x in (r_norec, r_nocontent, r_blank)),
                    f"rec={r_norec.status_code} none={r_nocontent.status_code} "
                    f"blank={r_blank.status_code}")

            # ── W08 — symlinked home/Lattice recipient: error row, no escape ─
            before_outside = sorted(os.listdir(outside))
            r = _compose(c, ["linkhome", "linklat", "alpha"], KETTLE)
            rows_w = r.json().get("results", []) if r.status_code == 200 else []
            by_name = {x.get("name"): x for x in rows_w}
            after_outside = sorted(os.listdir(outside))
            _record("W08 symlinked recipient -> per-row error; nothing escapes",
                    r.status_code == 200
                    and by_name.get("linkhome", {}).get("status") == "error"
                    and by_name.get("linklat", {}).get("status") == "error"
                    and by_name.get("alpha", {}).get("status") == "written"
                    and before_outside == after_outside,
                    f"rows={rows_w} outside={after_outside}")

            # ── S03 — lattice_enabled flag in /summary. BUG-62: the notice must
            #    agree with being_config.capability's default (False) so it
            #    matches apply_capabilities enforcement — explicit true -> true,
            #    explicit false -> false, absent/malformed key -> FALSE (was the
            #    buggy default-true; provisioner always writes the key, so this
            #    only changes the malformed-manifest case). ────────────────────
            _make_being(beings_root, "cando", "active", caps={"lattice": True})
            r = _summary(c)
            rows = ({b["name"]: b for b in r.json().get("beings", [])}
                    if r.status_code == 200 else {})
            _record("S03 lattice_enabled: explicit true/false honored; absent -> false (BUG-62)",
                    r.status_code == 200
                    and rows.get("cando", {}).get("lattice_enabled") is True
                    and rows.get("quietone", {}).get("lattice_enabled") is False
                    and rows.get("alpha", {}).get("lattice_enabled") is False
                    and rows.get("beta", {}).get("lattice_enabled") is False,
                    f"cando={rows.get('cando', {}).get('lattice_enabled')} "
                    f"quietone={rows.get('quietone', {}).get('lattice_enabled')} "
                    f"alpha={rows.get('alpha', {}).get('lattice_enabled')}")

            # ── B01 — board post appends signed entry; append-only proven ────
            before_board = (croot / "Board.md").read_text(encoding="utf-8")
            r = c.post("/api/mailbox/community/board",
                       json={"content": STEWARD_POST_1})
            after_board = (croot / "Board.md").read_text(encoding="utf-8")
            _record("B01 board post: signed append; prior bytes untouched",
                    r.status_code == 200
                    and r.json().get("status") == "posted"
                    and r.json().get("author") == "Grant (Steward)"
                    and after_board.startswith(before_board)
                    and "### Grant (Steward) — " in after_board
                    and STEWARD_POST_1 in after_board,
                    f"status={r.status_code} grew={len(after_board)-len(before_board)}B")

            # ── B02 — flock taken; second post lands whole, not interleaved ──
            real_flock = fcntl.flock
            with mock.patch.object(mailbox_router.fcntl, "flock",
                                   side_effect=real_flock) as mflock:
                r = c.post("/api/mailbox/community/board",
                           json={"content": STEWARD_POST_2})
            ex_calls = [call for call in mflock.call_args_list
                        if len(call.args) >= 2 and call.args[1] == fcntl.LOCK_EX]
            board_now = (croot / "Board.md").read_text(encoding="utf-8")
            _record("B02 posts serialize under flock; entries whole",
                    r.status_code == 200 and len(ex_calls) >= 1
                    and f"\n{STEWARD_POST_1}\n" in board_now
                    and f"\n{STEWARD_POST_2}\n" in board_now,
                    f"lock_ex_calls={len(ex_calls)}")

            # ── B03 — parsed board: newest first, clamp honored ──────────────
            r = c.get("/api/mailbox/community/board")
            body = r.json() if r.status_code == 200 else {}
            ents = body.get("entries", [])
            r2 = c.get("/api/mailbox/community/board?entries=2")
            ents2 = r2.json().get("entries", []) if r2.status_code == 200 else []
            _record("B03 board GET: author/ts/content newest-first; clamp",
                    r.status_code == 200
                    and body.get("total_entries") == 4
                    and len(ents) == 4
                    and ents[0].get("author") == "Grant (Steward)"
                    and ents[0].get("content") == STEWARD_POST_2
                    and ents[1].get("content") == STEWARD_POST_1
                    and ents[2].get("author") == "alpha"
                    and ents[2].get("posted_at") == "2026-07-06T12:00:00Z"
                    and ents[2].get("content") == ALPHA_POST
                    and len(ents2) == 2 and ents2[0].get("content") == STEWARD_POST_2
                    and body.get("truncated") is False,
                    f"entries={len(ents)} first_author={ents[0].get('author') if ents else None}")

            # ── B04 — hand-written preamble survives as a synthetic entry ────
            synth = ents[-1] if ents else {}
            _record("B04 hand-edited preamble -> synthetic entry (oldest)",
                    synth.get("author") is None
                    and synth.get("posted_at") is None
                    and BOARD_PREAMBLE in synth.get("content", ""),
                    f"synth_keys={sorted(synth)}")

            # ── B05 — symlinked root / symlinked Board.md refused ────────────
            symroot = tmp / "symroot"
            os.symlink(croot, symroot)
            c_sym = _client(symroot)
            r1 = c_sym.get("/api/mailbox/community/board")
            r2 = c_sym.post("/api/mailbox/community/board",
                            json={"content": "never lands"})
            croot2 = tmp / "croot2"
            croot2.mkdir()
            os.symlink(outside / "secret.md", croot2 / "Board.md")
            c_link = _client(croot2)
            r3 = c_link.get("/api/mailbox/community/board")
            r4 = c_link.post("/api/mailbox/community/board",
                             json={"content": "never lands either"})
            _bank(r1, r2, r3, r4)
            outside_ok = ((outside / "secret.md").read_text(encoding="utf-8")
                          == "out of bounds")
            _record("B05 symlinked root / Board.md -> 503; nothing written",
                    all(x.status_code == 503 for x in (r1, r2, r3, r4))
                    and outside_ok,
                    f"codes={[x.status_code for x in (r1, r2, r3, r4)]}")

            # ── B06 — the board write runs OFF the event loop (BUG-28) ───────
            real_tt = mailbox_router.asyncio.to_thread
            with mock.patch.object(mailbox_router.asyncio, "to_thread",
                                   side_effect=real_tt) as mtt:
                rb6 = c.post("/api/mailbox/community/board",
                             json={"content": "off-loop check"})
            _record("B06 board_post offloads its blocking FS/flock to a thread (BUG-28)",
                    rb6.status_code == 200 and mtt.call_count >= 1,
                    f"status={rb6.status_code} to_thread_calls={mtt.call_count}")

            # ── C01 — area list/read; dot-file + symlink excluded ────────────
            listings = {}
            for area in ("rooms-published", "rooms-contributions",
                         "library-steward", "library-community", "artifacts"):
                ra = c.get(f"/api/mailbox/community/{area}/files")
                listings[area] = (ra.status_code,
                                  [row["filename"] for row in ra.json()]
                                  if ra.status_code == 200 else None)
            lc_names = listings["library-community"][1] or []
            rr = c.get("/api/mailbox/community/rooms-published/files/welcome_note.md")
            rd = rr.json() if rr.status_code == 200 else {}
            r_sneak = c.get("/api/mailbox/community/library-community/files/sneaky.md")
            _bank(r_sneak)
            listing_names = {k: v[1] for k, v in listings.items()}
            _record("C01 area list/read; dot + symlink excluded; symlink read 404",
                    all(code == 200 for code, _ in listings.values())
                    and listings["rooms-published"][1] == ["welcome_note.md"]
                    and lc_names == ["field_notes.md"]
                    and ".hidden.md" not in lc_names
                    and "sneaky.md" not in lc_names
                    and rd.get("content") == PUB_TXT
                    and r_sneak.status_code == 404,
                    f"listings={listing_names} sneak={r_sneak.status_code}")

            # ── C02 — publish to Steward areas; 409 then replace ─────────────
            r1 = c.post("/api/mailbox/community/rooms-published/files",
                        json={"name": "house_guide.md", "content": PUB_TXT})
            r2 = c.post("/api/mailbox/community/rooms-published/files",
                        json={"name": "house_guide.md", "content": PUB_TXT_2})
            _bank(r2)
            r3 = c.post("/api/mailbox/community/rooms-published/files",
                        json={"name": "house_guide.md", "content": PUB_TXT_2,
                              "overwrite": True})
            guide = croot / "Rooms" / "Published" / "house_guide.md"
            r4 = c.post("/api/mailbox/community/library-steward/files",
                        json={"name": "reference.txt", "content": "ref\n"})
            ref = croot / "Library" / "Steward" / "reference.txt"
            residue = [n for n in os.listdir(croot / "Rooms" / "Published")
                       if n.startswith(".mailbox_tmp_")]
            _record("C02 publish: write, 409 without overwrite, replace with it",
                    r1.status_code == 200 and r1.json().get("replaced") is False
                    and r2.status_code == 409
                    and r3.status_code == 200 and r3.json().get("replaced") is True
                    and guide.read_text(encoding="utf-8") == PUB_TXT_2
                    and r4.status_code == 200
                    and ref.read_text(encoding="utf-8") == "ref\n"
                    and not residue,
                    f"codes={[r1.status_code, r2.status_code, r3.status_code, r4.status_code]}")

            # ── C03 — the beings' three create-only areas refuse (403) ───────
            refusals = []
            for area in ("rooms-contributions", "library-community", "artifacts"):
                rx = c.post(f"/api/mailbox/community/{area}/files",
                            json={"name": "steward_overreach.md",
                                  "content": "no"})
                refusals.append(rx)
                _bank(rx)
            _record("C03 beings' areas -> 403, nothing written",
                    all(x.status_code == 403 for x in refusals)
                    and not (croot / "Artifacts" / "steward_overreach.md").exists(),
                    f"codes={[x.status_code for x in refusals]}")

            # ── C04 — disallowed extensions -> 422 ───────────────────────────
            r1 = c.post("/api/mailbox/community/rooms-published/files",
                        json={"name": "script.py", "content": "x"})
            r2 = c.post("/api/mailbox/community/rooms-published/files",
                        json={"name": "data.json", "content": "x"})
            _bank(r1, r2)
            _record("C04 disallowed extension -> 422",
                    r1.status_code == 422 and r2.status_code == 422,
                    f"py={r1.status_code} json={r2.status_code}")

            # ── C05 — escapes -> 400; unknown area -> 404; board files -> 400 ─
            r_dd = c.post("/api/mailbox/community/rooms-published/files",
                          json={"name": "../evil.md", "content": "x"})
            r_abs = c.post("/api/mailbox/community/rooms-published/files",
                           json={"name": "/etc/evil.md", "content": "x"})
            r_bs = c.post("/api/mailbox/community/rooms-published/files",
                          json={"name": "a\\b.md", "content": "x"})
            r_dot = c.post("/api/mailbox/community/rooms-published/files",
                           json={"name": ".hidden.md", "content": "x"})
            r_unk = c.get("/api/mailbox/community/attic/files")
            r_board = c.get("/api/mailbox/community/board/files")
            _bank(r_dd, r_abs, r_bs, r_dot, r_unk, r_board)
            _record("C05 escapes 400; unknown area 404; board-as-area 400",
                    all(x.status_code == 400
                        for x in (r_dd, r_abs, r_bs, r_dot, r_board))
                    and r_unk.status_code == 404,
                    f"codes={[r_dd.status_code, r_abs.status_code, r_bs.status_code, r_dot.status_code, r_unk.status_code, r_board.status_code]}")

            # ── S04 — summary community block ────────────────────────────────
            r = _summary(c)
            comm = r.json().get("community") if r.status_code == 200 else None
            board_size = (croot / "Board.md").stat().st_size
            r_bad = c_sym.get("/api/mailbox/summary")
            comm_bad = (r_bad.json().get("community")
                        if r_bad.status_code == 200 else "missing")
            _record("S04 summary community: bytes + last_post_at; null on bad root",
                    isinstance(comm, dict)
                    and comm.get("board_bytes") == board_size
                    and bool(comm.get("last_post_at"))
                    and comm_bad is None,
                    f"comm={comm} bad_root={comm_bad}")

            # ── L08 — BUG-60: a listing error during mark_read must not reset
            #    every read mark (fail-soft-to-empty-set pruned them all). Uses
            #    an isolated being so the read-state churn perturbs no S-check. ─
            _make_being(beings_root, "readtest", "active")
            lr = beings_root / "readtest" / "Lattice"
            lr.mkdir(parents=True)
            _write_letter(lr / "one.md", "one\n", T_OLD)
            _write_letter(lr / "two.md", "two\n", T_NEW)
            with mock.patch.object(mailbox_router, "_lattice_dir",
                                   side_effect=OSError("boom")):
                _pln = mailbox_router._present_letter_names("readtest")
            _record("L08a _present_letter_names -> None on a listing error, not {} (BUG-60)",
                    _pln is None, f"got={_pln!r}")
            _read(c, "readtest", "one.md")                     # persist a real read mark
            with mock.patch.object(mailbox_router, "_present_letter_names",
                                   return_value=None):
                r_em = _read(c, "readtest", "two.md")           # a listing error here
            rows = {row["filename"]: row for row in _letters(c, "readtest").json()}
            _record("L08b listing error -> mark_read still 200, prior mark preserved (BUG-60)",
                    r_em.status_code == 200
                    and rows.get("one.md", {}).get("read") is True,
                    f"status={r_em.status_code} one_read={rows.get('one.md', {}).get('read')}")

            # ── U01 — BUG-61: a lone surrogate in content is a clean 422 on all
            #    three write routes, never an unhandled UnicodeEncodeError 500. A
            #    real client transmits it as the ASCII escape "\ud800"; build the
            #    raw JSON (ensure_ascii) and POST it verbatim (json= would choke
            #    client-side). ─────────────────────────────────────────────────
            _hdr = {"Content-Type": "application/json"}
            ru_letter = c.post("/api/mailbox/letters", headers=_hdr,
                               content=json.dumps({"recipients": ["alpha"],
                                                   "content": "hi \ud800 x"}))
            ru_board = c.post("/api/mailbox/community/board", headers=_hdr,
                              content=json.dumps({"content": "hi \ud800 x"}))
            ru_pub = c.post("/api/mailbox/community/rooms-published/files", headers=_hdr,
                            content=json.dumps({"name": "surrogate.md",
                                                "content": "hi \ud800 x"}))
            _bank(ru_letter, ru_board, ru_pub)
            _record("U01 lone surrogate -> 422 on compose/board/publish, not 500 (BUG-61)",
                    ru_letter.status_code == 422 and ru_board.status_code == 422
                    and ru_pub.status_code == 422,
                    f"letter={ru_letter.status_code} board={ru_board.status_code} "
                    f"publish={ru_pub.status_code}")

            # ── S02 — leak scan over every collected 4xx/5xx body ────────────
            forbidden = [str(beings_root), str(tmp), AGENT_ID, "agent-",
                         "garden is quiet", "Good morning",
                         "kettle is on", W4_SENTINEL,
                         "hearth glows warm", "quiet library",
                         "rooms breathe", "out of bounds"]
            leaked = sorted({f for f in forbidden
                             for body in _LEAK_BODIES if f in body})
            _record("S02 leak scan (no path/content/agent- in errors)",
                    not leaked and len(_LEAK_BODIES) > 0,
                    f"bodies={len(_LEAK_BODIES)} leaks={leaked[:3]}")


def _lock_matches_folder(folder: Path, lock: Path) -> bool:
    if not lock.is_file():
        return False
    fs, ls = folder.stat(), lock.stat()
    return (ls.st_uid == fs.st_uid and ls.st_gid == fs.st_gid
            and stat.S_IMODE(ls.st_mode) == 0o664)


def run_board_lock() -> None:
    """A missing board lock is created owned and moded like the Community
    folder (0o664), in the being's tool, the Steward's route, and bootstrap."""
    import inspect
    import register_community_tools as community

    with tempfile.TemporaryDirectory() as td:
        root = Path(td).resolve() / "CommunitySpace"
        root.mkdir()
        (root / "Board.md").write_text("prior\n", encoding="utf-8")
        lock = root / ".Board.lock"
        lock.write_text("", encoding="utf-8")
        os.chmod(lock, 0o600)
        c = _client(root)
        r = c.post("/api/mailbox/community/board",
                   json={"content": "a steward post"})
        _record("T1 the Steward's board post re-owns the lock like the folder",
                r.status_code == 200 and _lock_matches_folder(root, lock),
                f"status={r.status_code} mode={oct(stat.S_IMODE(lock.stat().st_mode))}")

        src = inspect.getsource(community.community_write)
        src = src.replace(
            'root = "/mnt/vault/beings/_shared/CommunitySpace"',
            f"root = {str(root)!r}")
        ns: dict = {}
        exec(src, ns)
        os.chmod(lock, 0o600)
        posted = ns["community_write"]("board", "", "a being post")
        _record("T1 a being's board post re-owns the lock like the folder",
                posted.startswith("Posted") and _lock_matches_folder(root, lock),
                f"posted={posted!r} mode={oct(stat.S_IMODE(lock.stat().st_mode))}")

        boot = Path(td).resolve() / "boot"
        with mock.patch.object(community, "COMMUNITY_ROOT", boot):
            community.bootstrap_community_space()
        boot_lock = boot / ".Board.lock"
        _record("T1 bootstrap creates the board lock owned and moded like the folder",
                boot.is_dir() and _lock_matches_folder(boot, boot_lock),
                f"exists={boot_lock.exists()} "
                f"mode={oct(stat.S_IMODE(boot_lock.stat().st_mode)) if boot_lock.exists() else 'missing'}")


def main() -> int:
    print("Probe — Steward Mailbox router (tray + writer + Community pane)")
    run()
    run_board_lock()
    passed = sum(1 for _, ok, _ in _results if ok)
    total = len(_results)
    print()
    if passed == total:
        print(f"ALL {total} CHECKS PASSED")
        return 0
    print(f"{passed}/{total} passed — {total - passed} FAILED")
    return 1


if __name__ == "__main__":
    sys.exit(main())
