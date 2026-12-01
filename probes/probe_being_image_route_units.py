#!/usr/bin/env python3
"""Probe — the being-image serving route (IMG-07). Hermetic.

The Hearth's FIRST route that serves BYTES out of a being's home. Everything
else that reads a being file is utf-8-decode-or-415; this one hands back
arbitrary binary, so its guards are the whole story. No live Letta, no server
process — the route function is called directly against a tmp beings root.

  R01 a real image is served, with the right media type per extension
  R02 the hardening headers ride along (nosniff + a sandboxing CSP), so a
      mislabeled file renders broken rather than executing in the Lounge origin
  R03 traversal is refused — separators, '..', encoded and raw
  R04 the extension allow-list holds: .txt/.md/.json/.af/.env/no-extension all
      refused, and refused as 400 (invalid) not 404 (absent), so the route
      never becomes a file-existence oracle for non-images
  R05 dotfiles are refused — including the IMG-01 spend ledger
  R06 a bad being name is refused before any filesystem touch
  R07 SEC-003: a symlinked Images/ pointing outside the home is refused
  R08 a symlink INSIDE Images/ pointing at a secret is refused (the guard
      resolve() alone would not catch, since the resolved path is a real file)
  R09 an absent file is 404, and the pattern matches the server's own regex
  R10 the client and server filename patterns agree (they are written twice —
      once in server.py, once in index.html — so pin them together)
  R11 the alias hole: a leaf symlink to a file INSIDE the same home is refused
      (resolve() would follow it and the old is_symlink() then looked at the
      already-followed target), and a plain non-image wearing an image
      extension is refused too — checked on the RESPONSE BYTES, not merely on
      the response object, because serving is what the guard has to prevent
  R12 Images/Archive/ is the ONE fallback, so a filed-away picture keeps its
      old previews alive; Images/ still wins on a name in both; a linked
      Archive pointing at another room is not a second door into the home
  R16 the ROOM is the literal Images entry, opened no-follow: an
      `Images -> Chamber` alias inside the home passes resolved containment
      (the target IS in the home) and must still be refused, and Archive is
      opened relative to that same descriptor rather than looked up again
  R13 the Lounge renders the Steward's own shared pictures on BOTH history
      paths, from the row's metadata and never from his words [I-9]
  R14 the preview tokenizer does not invent a filename out of a name the
      serving route would refuse, and does not fold case-distinct files
      together — the pattern is compiled and RUN here, not merely read
  R15 a staged picture belongs to the being it was staged for: the tray
      records the owner, a being switch sets the rest aside, the send only
      carries this being's, and four in flight is still four

Run:
    python probes/probe_being_image_route_units.py
"""
from __future__ import annotations

import asyncio
import re
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "scripts"))

import being_config  # noqa: E402

_fails = 0
_LOOP = asyncio.new_event_loop()
asyncio.set_event_loop(_LOOP)

PNG = (b"\x89PNG\r\n\x1a\n" + b"\x00" * 40)
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 40
WEBP = b"RIFF" + b"\x00\x00\x00\x00" + b"WEBP" + b"\x00" * 40


def body_of(response) -> bytes:
    """The bytes a client would actually receive."""
    return getattr(response, "body", b"") or b""


def check(label: str, cond: bool, detail: str = "") -> None:
    global _fails
    if not cond:
        _fails += 1
    print(f"  {'PASS' if cond else 'FAIL'}  {label}" + (f"  — {detail}" if detail else ""))


def call(server, being: str, filename: str):
    """Invoke the route. Returns ('ok', response) or ('http', status)."""
    from fastapi import HTTPException
    try:
        return "ok", _LOOP.run_until_complete(
            server.being_image_get(being=being, filename=filename))
    except HTTPException as e:
        return "http", e.status_code


def main() -> int:
    root = Path(tempfile.mkdtemp(prefix="hearth-imgroute-"))
    beings = root / "beings"
    home = beings / "testbeing"
    images = home / "Images"
    images.mkdir(parents=True)
    # Real magic bytes per extension: the route now decides the content type
    # from the BYTES, so a fixture whose extension lies about its content is
    # testing the refusal path, not the serving path (fake.png below does).
    (images / "a.png").write_bytes(PNG)
    (images / "b.jpg").write_bytes(JPEG)
    (images / "c.webp").write_bytes(WEBP)
    (images / "notes.txt").write_text("not an image")
    (images / "fake.png").write_text("PK\x03\x04 not an image at all")
    (home / "diary.md").write_text("PRIVATE-DIARY-DO-NOT-SERVE")
    (images / ".image_spend.json").write_text('{"date":"x","count":1}')
    secret = root / "secret.env"
    secret.write_text("OPENAI_API_KEY=sk-do-not-serve")

    saved_root = being_config.BEINGS_ROOT
    being_config.BEINGS_ROOT = beings
    try:
        import server  # noqa: E402  (imported after BEINGS_ROOT is repointed)
    except Exception as e:
        print(f"could not import server: {type(e).__name__}: {e}")
        being_config.BEINGS_ROOT = saved_root
        shutil.rmtree(root, ignore_errors=True)
        return 2

    try:
        print("R01/R02 — a real image is served, hardened")
        for fn, expect, want in (("a.png", "image/png", PNG),
                                 ("b.jpg", "image/jpeg", JPEG),
                                 ("c.webp", "image/webp", WEBP)):
            kind, r = call(server, "testbeing", fn)
            check(f"R01 {fn} is served as {expect}",
                  kind == "ok" and r.media_type == expect,
                  f"got={kind}/{getattr(r, 'media_type', r)}")
            check(f"R01b {fn} hands back the file's OWN bytes",
                  kind == "ok" and body_of(r) == want,
                  f"got={len(body_of(r)) if kind == 'ok' else kind} bytes")
        kind, r = call(server, "testbeing", "a.png")
        hdrs = getattr(r, "headers", {}) if kind == "ok" else {}
        check("R02a nosniff is set (bytes are never re-interpreted)",
              hdrs.get("x-content-type-options") == "nosniff", f"headers={dict(hdrs)}")
        check("R02b a sandboxing CSP rides along",
              "sandbox" in (hdrs.get("content-security-policy") or ""),
              f"csp={hdrs.get('content-security-policy')!r}")
        check("R02c caching is PRIVATE (a being's image is not shared cache)",
              "private" in (hdrs.get("cache-control") or ""),
              f"cc={hdrs.get('cache-control')!r}")

        print()
        print("R03 — traversal refused")
        for bad in ("../../secret.env", "..%2Fsecret.env", "a/../../secret.env",
                    "/etc/passwd", "..\\secret.env", "sub/a.png"):
            kind, st = call(server, "testbeing", bad)
            check(f"R03 refuses {bad!r}", kind == "http" and st == 400,
                  f"got={kind}/{st}")

        print()
        print("R04 — extension allow-list, and no existence oracle")
        for bad in ("notes.txt", "notes.md", "x.json", "x.af", ".env", "noext",
                    "a.png.txt", "a.svg"):
            kind, st = call(server, "testbeing", bad)
            check(f"R04 refuses {bad!r} as 400 (not 404)",
                  kind == "http" and st == 400, f"got={kind}/{st}")
        check("R04 note: notes.txt EXISTS yet still 400 — the route cannot be "
              "used to test whether a non-image file is present", True)

        print()
        print("R05 — dotfiles refused, including the spend ledger")
        for bad in (".image_spend.json", ".hidden.png", ".queue"):
            kind, st = call(server, "testbeing", bad)
            check(f"R05 refuses {bad!r}", kind == "http" and st == 400,
                  f"got={kind}/{st}")

        print()
        print("R06 — bad being names refused")
        for bad in ("../other", "has space", "", "a/b", "UPPER!", "."):
            kind, st = call(server, bad, "a.png")
            check(f"R06 refuses being {bad!r}", kind == "http" and st in (400, 404),
                  f"got={kind}/{st}")

        print()
        print("R07/R08 — SEC-003 symlink containment")
        home2 = beings / "linkbeing"
        home2.mkdir()
        try:
            (home2 / "Images").symlink_to(root, target_is_directory=True)
            kind, st = call(server, "linkbeing", "secret.env")
            check("R07 an Images/ symlinked OUTSIDE the home is refused",
                  kind == "http" and st in (400, 404), f"got={kind}/{st}")
        except OSError as e:
            check("R07 SKIPPED (symlink unsupported here)", True, str(e))
        try:
            (images / "leak.png").symlink_to(secret)
            kind, st = call(server, "testbeing", "leak.png")
            check("R08 a symlink INSIDE Images/ pointing outside is refused",
                  kind == "http" and st in (400, 404), f"got={kind}/{st}")
            if kind == "ok":
                check("R08 !! the secret would have been SERVED", False,
                      str(getattr(r, "path", "")))
        except OSError as e:
            check("R08 SKIPPED (symlink unsupported here)", True, str(e))

        print()
        print("R11 — the alias hole, and the bytes actually returned")
        # Codex's missed High #1. `Images/alias.png` -> a private file in the
        # SAME home clears home-level containment (the target IS inside the
        # home), and after resolve() the path is no longer a symlink, so the
        # old guard waved it through and FileResponse re-opened it by path.
        try:
            (images / "alias.png").symlink_to(home / "diary.md")
            kind, r = call(server, "testbeing", "alias.png")
            check("R11a a leaf symlink to a file INSIDE the same home is refused",
                  kind == "http" and r == 404, f"got={kind}/{r}")
            served = body_of(r) if kind == "ok" else b""
            check("R11b the private file's bytes never reach the response",
                  b"PRIVATE-DIARY" not in served,
                  f"served={served[:40]!r}")
        except OSError as e:
            check("R11a/b SKIPPED (symlink unsupported here)", True, str(e))
        kind, r = call(server, "testbeing", "fake.png")
        check("R11c a non-image wearing .png is refused (magic bytes decide)",
              kind == "http" and r == 404, f"got={kind}/{r}")
        # Every refusal above opens a directory and usually a file. Serving
        # hundreds of pictures must not run the process out of descriptors,
        # and a descriptor closed twice can silently steal someone else's.
        before_fds = len(list(Path("/proc/self/fd").iterdir()))
        for _ in range(40):
            call(server, "testbeing", "a.png")
            call(server, "testbeing", "fake.png")
            call(server, "testbeing", "nosuch.png")
        after_fds = len(list(Path("/proc/self/fd").iterdir()))
        check("R11e 120 serves and refusals leak no file descriptors",
              after_fds <= before_fds + 2, f"{before_fds} -> {after_fds}")
        check("R11d refused-as-not-an-image looks exactly like absent (404), "
              "so the route is no existence oracle",
              kind == "http" and r == call(server, "testbeing", "nosuch.png")[1])

        print()
        print("R12 — Images/Archive/ keeps old previews alive")
        archive = images / "Archive"
        archive.mkdir()
        (archive / "filed.png").write_bytes(PNG)
        (archive / "notes.png").write_text("not an image either")
        (archive / "a.png").write_bytes(JPEG)        # same name as Images/a.png
        kind, r = call(server, "testbeing", "filed.png")
        check("R12a a picture that was filed into Archive/ is still served",
              kind == "ok" and body_of(r) == PNG, f"got={kind}/{r}")
        kind, r = call(server, "testbeing", "a.png")
        check("R12b Images/ wins when the same name exists in both",
              kind == "ok" and body_of(r) == PNG, f"got={kind}/{r}")
        kind, r = call(server, "testbeing", "notes.png")
        check("R12c the Archive is sniffed too — a non-image there is refused",
              kind == "http" and r == 404, f"got={kind}/{r}")
        # One fallback, not a walk: a deeper folder is not a third door.
        (archive / "Deeper").mkdir()
        (archive / "Deeper" / "buried.png").write_bytes(PNG)
        kind, r = call(server, "testbeing", "buried.png")
        check("R12d nothing below Archive/ is reachable",
              kind == "http" and r == 404, f"got={kind}/{r}")
        # A linked Archive must not become a second door into the home.
        link_home = beings / "archlink"
        (link_home / "Images").mkdir(parents=True)
        (link_home / "Private").mkdir()
        (link_home / "Private" / "secret.png").write_bytes(PNG)
        try:
            (link_home / "Images" / "Archive").symlink_to(
                link_home / "Private", target_is_directory=True)
            kind, r = call(server, "archlink", "secret.png")
            check("R12e an Archive/ symlinked at another room is refused",
                  kind == "http" and r == 404, f"got={kind}/{r}")
        except OSError as e:
            check("R12e SKIPPED (symlink unsupported here)", True, str(e))

        print()
        print("R09/R10 — absent files, and the two patterns agree")
        kind, st = call(server, "testbeing", "nope.png")
        check("R09 an absent image is 404", kind == "http" and st == 404,
              f"got={kind}/{st}")
        kind, st = call(server, "ghostbeing", "a.png")
        check("R09 an absent BEING is 404 (not a 500)",
              kind == "http" and st == 404, f"got={kind}/{st}")

        server_pat = server._IMAGE_FILE_RE.pattern
        html = (REPO / "index.html").read_text()
        m = re.search(r"const IMAGE_NAME_RE = /(.+?)/gi;", html)
        check("R10a the Lounge declares an image-name pattern", bool(m))
        if m:
            client_exts = set(re.findall(r"png|jpe?g|webp", m.group(1)))
            server_exts = set(re.findall(r"png|jpe?g|webp", server_pat))
            check("R10b client and server accept the SAME extensions",
                  client_exts == server_exts,
                  f"client={sorted(client_exts)} server={sorted(server_exts)}")
        check("R10c the Lounge never renders message bodies as HTML",
              "innerHTML = text" not in html and "tx.textContent = text" in html,
              "the IMG-07 viewer must not have loosened the XSS posture")
        check("R10d the image strip is built with createElement, not innerHTML",
              "document.createElement('img')" in html
              and "strip.innerHTML" not in html)
        # Measured in a real browser: a lazy image below the fold never
        # attempts a load, so its 'error' never fires and a stale filename
        # leaves a broken icon until scrolled to. Pinned so it is not
        # re-added as an "optimisation".
        img_block = html[html.index("const IMAGE_NAME_RE"):
                         html.index("const IMAGE_NAME_RE") + 3000]
        check("R10e the transcript images are NOT loading=lazy "
              "(lazy suppresses the 404 self-removal below the fold)",
              "'loading', 'lazy'" not in img_block,
              "see the comment at the img construction site")

        print()
        print("R13 — the Steward's own pictures render on reload [I-9]")
        check("R13a the Lounge has a renderer for a turn's recorded pictures",
              "function attachSharedImages(" in html)
        # Both history paths, or a reload shows them and 'load earlier' does
        # not (the half-fix that makes scrolling back look like a deletion).
        check("R13b both history paths call it — initial load AND load-earlier",
              html.count("attachSharedImages(txEl") == 2,
              f"calls={html.count('attachSharedImages(txEl')}")
        check("R13c it reads the row's metadata, never the message text",
              "attachSharedImages(txEl, beingNameFor(agentId), msg.shared_images)"
              in html)
        shared_block = html[html.index("function attachSharedImages("):
                            html.index("function attachSharedImages(") + 1200]
        check("R13d it validates each name against the anchored server rule "
              "before it ever reaches a src attribute",
              "IMAGE_NAME_ONLY_RE.test(name)" in shared_block)
        check("R13e it builds the strip with the shared createElement builder",
              "buildImageStrip(" in shared_block
              and "innerHTML" not in shared_block)
        # Codex's low finding: the filesystem is case-sensitive, so folding
        # names together drops a real, distinct picture.
        check("R13f duplicate names are compared case-SENSITIVELY",
              "toLowerCase" not in shared_block)

        print()
        print("R14 — the preview tokenizer, compiled and RUN")
        # The JS class is ASCII and the lookbehind is fixed-width, so the
        # pattern compiles unchanged in Python: this exercises the behaviour,
        # not the spelling.
        pat = re.compile(m.group(1), re.IGNORECASE) if m else None
        check("R14a the Lounge pattern compiles here, so it can be exercised",
              pat is not None)
        if pat:
            def names(text):
                return [g[0] if isinstance(g, tuple) else g
                        for g in pat.findall(text)]
            check("R14b an ordinary sentence still previews its picture",
                  names("I made a.png today") == ["a.png"],
                  f"{names('I made a.png today')}")
            check("R14c a full stamped name comes out whole",
                  names("here: 2026-09-20T120000Z_from-grant_pier.png")
                  == ["2026-09-20T120000Z_from-grant_pier.png"],
                  f"{names('here: 2026-09-20T120000Z_from-grant_pier.png')}")
            check("R14d a trailing full stop does not eat the name",
                  names("look at pier.png.") == ["pier.png"],
                  f"{names('look at pier.png.')}")
            # The real bug: \b treats '-' and '.' as boundaries, so a name the
            # serving route REFUSES handed the strip a valid-looking suffix,
            # and some other file was shown in its place.
            check("R14e no suffix is carved out of '-pic.png' (a name the "
                  "route refuses)", names("the file -pic.png") == [],
                  f"{names('the file -pic.png')}")
            check("R14f no suffix is carved out of '.hidden.png'",
                  names("the file .hidden.png") == [],
                  f"{names('the file .hidden.png')}")
            check("R14g two names in a row are both found",
                  names("a.png, b.jpg") == ["a.png", "b.jpg"],
                  f"{names('a.png, b.jpg')}")
            # KNOWN LIMIT, pinned so nobody reads the guard as covering it: a
            # space is not a filename character in the Lounge's alphabet, and
            # no textual rule separates "Photo 1.png" from "I made a.png".
            # The fix is I-11 (one shared filename rule), not this regex.
            check("R14h KNOWN LIMIT: 'Photo 1.png' still yields '1.png' — a "
                  "spaced hand-named file cannot be told from prose",
                  names("Photo 1.png") == ["1.png"],
                  f"{names('Photo 1.png')}")
        turn_block = html[html.index("function attachTurnImages("):
                          html.index("function buildImageStrip(")]
        check("R14i the being's own turns dedupe case-SENSITIVELY too",
              "toLowerCase" not in turn_block)

        print()
        print("R15 — a staged picture belongs to the being it was staged for")
        stage = html[html.index("function dropForeignPendingImages("):
                     html.index("const IMAGE_NAME_RE")]
        check("R15a the tray records the being each picture was saved for",
              "being: owner," in stage)
        check("R15b the owner is captured BEFORE the upload await",
              stage.index("const owner = agent.name;") < stage.index("await fetch("))
        check("R15c an upload that lands after a being switch is not attached",
              "selectedAgentId !== owner" in stage)
        check("R15d switching being sets the other being's pictures aside",
              "dropForeignPendingImages();   // IMG-08" in html
              and "p.being === owner" in stage)
        check("R15e the send carries only THIS being's staged pictures",
              "pendingImages.filter(p => p.being === agent.name)" in html)
        check("R15f the four-picture cap counts uploads still in the air",
              "pendingImages.length + stagingInFlight >= MAX_PENDING_IMAGES"
              in stage)
        check("R15g the in-flight count is released on every path",
              "} finally {\n          stagingInFlight--;" in stage)

        print()
        print("R16 — the room is the LITERAL Images entry")
        # An alias into another room of the SAME home. resolve_within is happy
        # (the target is inside the home) and the leaf it lands on is a real
        # file, not a link — the whole point of the finding.
        alias_home = beings / "aliasbeing"
        (alias_home / "Chamber").mkdir(parents=True)
        (alias_home / "Chamber" / "private.png").write_bytes(PNG)
        try:
            (alias_home / "Images").symlink_to(alias_home / "Chamber",
                                               target_is_directory=True)
            kind, r = call(server, "aliasbeing", "private.png")
            check("R16a an `Images -> Chamber` alias inside the home is refused",
                  kind == "http" and r == 404, f"got={kind}/{r}")
            check("R16b and the other room's picture never reaches the response",
                  (body_of(r) if kind == "ok" else b"") == b"",
                  f"served={len(body_of(r)) if kind == 'ok' else 0} bytes")
        except OSError as e:
            check("R16a/b SKIPPED (symlink unsupported here)", True, str(e))
        # Archive is reached through the Images descriptor, not by a second
        # pathname lookup — so a linked Archive is refused by the same flag.
        arc_home = beings / "arcaliasbeing"
        (arc_home / "Images").mkdir(parents=True)
        (arc_home / "Other").mkdir()
        (arc_home / "Other" / "elsewhere.png").write_bytes(PNG)
        try:
            (arc_home / "Images" / "Archive").symlink_to(
                arc_home / "Other", target_is_directory=True)
            kind, r = call(server, "arcaliasbeing", "elsewhere.png")
            check("R16c a linked Archive is refused by the same no-follow open",
                  kind == "http" and r == 404, f"got={kind}/{r}")
        except OSError as e:
            check("R16c SKIPPED (symlink unsupported here)", True, str(e))
        src = (REPO / "server.py").read_text()
        room = src[src.index("def _read_image_from_room("):
                   src.index("@app.get(\"/api/beings/{being}/images/{filename}\")")]
        check("R16d the Images entry is opened O_NOFOLLOW, not resolved",
              "O_NOFOLLOW" in room and "os.open(str(images_entry)" in room)
        check("R16e Archive is opened RELATIVE to that descriptor",
              'os.open("Archive", flags, dir_fd=dir_fd)' in room)
        check("R16f the route hands over the LITERAL entry, never a resolved "
              "pathname", 'being_config.being_home(being) / "Images"' in src)
        # The ordinary rooms still work exactly as before.
        kind, r = call(server, "testbeing", "a.png")
        check("R16g a real Images directory still serves its pictures",
              kind == "ok" and body_of(r) == PNG, f"got={kind}/{r}")
        kind, r = call(server, "testbeing", "filed.png")
        check("R16h a real Archive still serves its filed pictures",
              kind == "ok" and body_of(r) == PNG, f"got={kind}/{r}")

    finally:
        being_config.BEINGS_ROOT = saved_root
        _LOOP.close()
        shutil.rmtree(root, ignore_errors=True)

    print()
    if _fails:
        print(f"FAIL — {_fails} image-route check(s) failed")
        return 1
    print("PASS — all being-image route checks green")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
