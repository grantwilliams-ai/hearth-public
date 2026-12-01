#!/usr/bin/env python3
"""Probe — sharing an image WITH a being (IMG-08). Hermetic.

The path that carries BYTES FROM OUTSIDE into a being's home — and, just as
importantly, the checks that keep those bytes OUT of the being's conversation
history. No live Letta, no server process, no network: the route functions and
the dispatcher's message builder are exercised directly against tmp dirs and a
fake client.

  U01 a real PNG/JPEG/WEBP is stored, named from the bytes not the claim
  U02 content sniffing beats the filename — a script called .png is REFUSED,
      and a real PNG called .txt is accepted and stored as .png
  U03 the size ceiling holds, and returns 413 rather than a generic error
  U04 the stored name is rebuilt, never accepted: timestamped, slugged,
      traversal-proof, and marked as coming from the Steward
  U05 the write is atomic — no .part temp survives, and a failed write leaves
      nothing half-visible to image_list or the viewer
  U06 bad being names and escaping homes are refused (SEC-003)
  U07 two pictures shared in the SAME second become two files [I-14]: the
      stamp is only second-granular, so the complete file is prepared under a
      hidden name and published with a primitive that REFUSES rather than
      replaces — an upload never lands on an image that is already there, and
      no zero-byte picture is ever visible under an image name
  H01 THE INVARIANT [IMG-09]: no image may EVER enter a being's history. The
      dispatcher's user content is always a plain string, the images parameter
      is removed rather than merely unused, and nothing image-shaped rides in
      the message. A shared picture lives in the being's Images/ FOLDER and the
      turn only NAMES it — so history stays portable to any model forever.
  H02 the sharing note rides as its own tagged element before the Steward's
      message (the Hearth's own voice, not words put in the Steward's mouth;
      role:"user" since 2026-09-29), says WHERE the file is, and points
      toward describing WITHOUT naming a tool [I-8]. It used to say "Use your
      image_describe tool" — but the three image groups are independent, so a
      being carrying only the Google pair, or none, was told by its own house
      to use something it does not have. The reason the note exists is
      unchanged: looking is a side channel that returns TEXT and therefore
      works on ANY model.
  H04 a picture the Steward shared survives a reload [I-9] — the Hearth's own
      record, matched back to the turn by text digest + time, WITHOUT putting
      a filename in Grant's stored words and without touching what Letta was
      sent. An ambiguous match shows nothing rather than the wrong picture.
  H03 THE INVARIANT EXTENDS TO THE HOSTED BACKENDS [IMG-10]: every image tool
      — the local four AND the Google pair (image_describe_google /
      image_generate_google) — is a pure SIDE CHANNEL with zero functional
      coupling to Letta, the agent, or messages. The hosted pair additionally
      pins: source clean of even the words, one network host only
      (generativelanguage.googleapis.com), and a plain-text return. The API
      model sees the image; the conversation never does — which is exactly
      why a being can use hosted eyes on Monday and a text-only local model
      on Tuesday.

Run:
    python probes/probe_being_image_ingress_units.py
"""
from __future__ import annotations

import asyncio
import base64
import inspect
import json
import io
import os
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

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64
WEBP = b"RIFF" + b"\x00\x00\x00\x00" + b"WEBP" + b"\x00" * 64


def check(label: str, cond: bool, detail: str = "") -> None:
    global _fails
    if not cond:
        _fails += 1
    print(f"  {'PASS' if cond else 'FAIL'}  {label}" + (f"  — {detail}" if detail else ""))


class FakeUpload:
    """Minimal stand-in for starlette's UploadFile (only .filename/.read used)."""

    def __init__(self, filename: str, data: bytes):
        self.filename = filename
        self._buf = io.BytesIO(data)

    async def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)


def upload(server, being: str, filename: str, data: bytes):
    from fastapi import HTTPException
    try:
        return "ok", _LOOP.run_until_complete(
            server.being_image_upload(being=being, file=FakeUpload(filename, data)))
    except HTTPException as e:
        return "http", e.status_code


def main() -> int:
    root = Path(tempfile.mkdtemp(prefix="hearth-ingress-"))
    beings = root / "beings"
    (beings / "testbeing" / "Images").mkdir(parents=True)
    images = beings / "testbeing" / "Images"

    saved_root = being_config.BEINGS_ROOT
    being_config.BEINGS_ROOT = beings
    try:
        import server  # noqa: E402
        import letta_dispatcher as ld  # noqa: E402
    except Exception as e:
        print(f"could not import: {type(e).__name__}: {e}")
        being_config.BEINGS_ROOT = saved_root
        shutil.rmtree(root, ignore_errors=True)
        return 2

    try:
        print("U01/U02 — stored by CONTENT, not by claimed name")
        for label, data, want_media, want_ext in (
                ("png", PNG, "image/png", ".png"),
                ("jpeg", JPEG, "image/jpeg", ".jpg"),
                ("webp", WEBP, "image/webp", ".webp")):
            kind, r = upload(server, "testbeing", f"holiday.{label}", data)
            ok = kind == "ok" and r["media_type"] == want_media \
                and r["filename"].endswith(want_ext)
            check(f"U01 a real {label} is stored as {want_media}", ok,
                  f"got={kind}/{r if kind=='http' else r['filename']}")

        kind, st = upload(server, "testbeing", "innocent.png", b"#!/bin/sh\nrm -rf /")
        check("U02a a SCRIPT named .png is refused (415, sniffed by content)",
              kind == "http" and st == 415, f"got={kind}/{st}")
        kind, r = upload(server, "testbeing", "actually-a-png.txt", PNG)
        check("U02b a real PNG named .txt is accepted AND stored as .png",
              kind == "ok" and r["filename"].endswith(".png"),
              f"got={kind}/{r if kind=='http' else r['filename']}")
        kind, st = upload(server, "testbeing", "empty.png", b"")
        check("U02c an empty upload is refused", kind == "http" and st == 400,
              f"got={kind}/{st}")

        print()
        print("U03 — the size ceiling")
        big = PNG + b"\x00" * (server._IMAGE_UPLOAD_MAX_BYTES + 10)
        kind, st = upload(server, "testbeing", "huge.png", big)
        check("U03 an oversize image is refused with 413 (not a generic 400/500)",
              kind == "http" and st == 413, f"got={kind}/{st}")

        print()
        print("U04 — the stored name is REBUILT, never accepted")
        kind, r = upload(server, "testbeing", "../../../etc/passwd.png", PNG)
        nm = r["filename"] if kind == "ok" else ""
        check("U04a a traversal-shaped name cannot escape", kind == "ok"
              and "/" not in nm and ".." not in nm, f"got={kind}/{nm!r}")
        check("U04b the stored name is timestamped (sorts with their own work)",
              bool(re.match(r"^\d{4}-\d{2}-\d{2}T\d{6}Z_", nm)), f"got={nm!r}")
        check("U04c it is marked as coming from the Steward",
              "from-grant" in nm, f"got={nm!r}")
        check("U04d it matches the SERVING route's allow-list, so what we "
              "store is always retrievable",
              bool(server._IMAGE_FILE_RE.match(nm)), f"got={nm!r}")
        kind, r = upload(server, "testbeing", "!!!.png", PNG)
        check("U04e a name with no usable characters still yields a valid one",
              kind == "ok" and server._IMAGE_FILE_RE.match(r["filename"]),
              f"got={kind}/{r if kind=='http' else r['filename']}")

        print()
        print("U05 — atomicity: no temp residue")
        leftovers = [p.name for p in images.iterdir()
                     if p.name.startswith(".upload_tmp_") or p.name.endswith(".part")]
        check("U05 no .part temp files survive any upload", leftovers == [],
              f"found={leftovers}")
        stored = sorted(p.name for p in images.iterdir() if not p.name.startswith("."))
        check("U05b every stored file is a complete, listable image",
              all(server._IMAGE_FILE_RE.match(n) for n in stored),
              f"stored={stored}")

        print()
        print("U06 — bad beings refused")
        for bad in ("../other", "has space", "", "a/b"):
            kind, st = upload(server, bad, "x.png", PNG)
            check(f"U06 refuses being {bad!r}", kind == "http" and st in (400, 404),
                  f"got={kind}/{st}")
        kind, st = upload(server, "ghostbeing", "x.png", PNG)
        check("U06 refuses an absent being (404, no folder conjured)",
              kind == "http" and st == 404, f"got={kind}/{st}")
        check("U06b no home was created for the absent being",
              not (beings / "ghostbeing").exists())

        print()
        print("U07 — the same second must not destroy a picture [I-14]")
        import datetime as _dtmod
        _saved_dt = server.datetime

        class _FrozenClock:
            """Both uploads land on one stamp — the collision, on purpose."""
            @staticmethod
            def now(tz=None):
                return _dtmod.datetime(2026, 9, 20, 12, 0, 0,
                                       tzinfo=_dtmod.timezone.utc)

        # Same name, same second, same sniffed extension — and DIFFERENT bytes,
        # so the probe can tell which file survived.
        PNG_B = b"\x89PNG\r\n\x1a\n" + b"\x11" * 64
        server.datetime = _FrozenClock
        try:
            k1, r1 = upload(server, "testbeing", "twin.png", PNG)
            k2, r2 = upload(server, "testbeing", "twin.png", PNG_B)
        finally:
            server.datetime = _saved_dt
        ok = k1 == "ok" and k2 == "ok"
        check("U07a both uploads succeed", ok, f"got={k1}/{k2}")
        if ok:
            check("U07b they land under DIFFERENT names",
                  r1["filename"] != r2["filename"],
                  f"{r1['filename']} vs {r2['filename']}")
            check("U07c the first keeps the plain stamped name",
                  r1["filename"] == "2026-09-20T120000Z_from-grant_twin.png",
                  r1["filename"])
            check("U07d the second carries a short random suffix, and is "
                  "still a name the serving route will accept",
                  bool(re.match(
                      r"^2026-09-20T120000Z_from-grant_twin-[0-9a-f]{4}\.png$",
                      r2["filename"]))
                  and bool(server._IMAGE_FILE_RE.match(r2["filename"])),
                  r2["filename"])
            first = (images / r1["filename"]).read_bytes()
            second = (images / r2["filename"]).read_bytes()
            check("U07e BOTH files are on disk with their own bytes — the "
                  "first picture was not destroyed",
                  first == PNG and second == PNG_B,
                  f"{len(first)}/{len(second)} bytes")
        check("U07f no reservation is left behind empty",
              not [p.name for p in images.iterdir() if p.stat().st_size == 0],
              f"empty={[p.name for p in images.iterdir() if p.stat().st_size == 0]}")
        # DEFECT 11: the published name must never exist before the bytes do.
        # Catch it where it would happen — from inside the write, looking at
        # the folder the way a filing tool or the viewer would.
        seen_partial: list[str] = []
        real_link, real_replace = os.link, os.replace

        def _look():
            for p in images.iterdir():
                if server._IMAGE_FILE_RE.match(p.name) and p.stat().st_size == 0:
                    seen_partial.append(p.name)

        # Both publication primitives are watched, so the check stays red if
        # anyone goes back to claiming the name first and filling it later.
        def _watching_link(src, dst, **kw):
            _look()
            return real_link(src, dst, **kw)

        def _watching_replace(src, dst, **kw):
            _look()
            return real_replace(src, dst, **kw)

        os.link, os.replace = _watching_link, _watching_replace
        try:
            kind, r3 = upload(server, "testbeing", "watched.png", PNG)
        finally:
            os.link, os.replace = real_link, real_replace
        check("U07g at the moment of publication no empty image name exists "
              "in the folder — the file is complete before it has a name",
              kind == "ok" and seen_partial == [], f"saw={seen_partial}")
        check("U07h publication REFUSES rather than replaces (os.link, whose "
              "failure on an existing name is what drives the retry)",
              "os.link(" in inspect.getsource(server.being_image_upload)
              and "os.replace(" not in inspect.getsource(server.being_image_upload))
        # A failure anywhere after the temp exists must leave nothing behind.
        def _always_exists(src, dst, **kw):
            raise FileExistsError("every name is taken")

        os.link = _always_exists
        try:
            kind, st = upload(server, "testbeing", "doomed.png", PNG)
        finally:
            os.link = real_link
        check("U07i an upload that can find no free name fails cleanly (500)",
              kind == "http" and st == 500, f"got={kind}/{st}")
        check("U07j and leaves no temp and no half-picture behind",
              not [p.name for p in images.iterdir()
                   if p.name.startswith(".upload_tmp_")
                   or p.name.endswith(".part") or p.stat().st_size == 0],
              f"left={[p.name for p in images.iterdir()]}")

        print()
        print("H01 — THE INVARIANT: no image may ever enter history [IMG-09]")
        # Letta CAN carry a real image part, and IMG-04 proved the image
        # PERSISTS. That persistence is precisely why we refuse to use it:
        # IMG-09 showed an image left in history makes every later turn FAIL on
        # a model that cannot see, and Grant's own Gemini fine-tune
        # (gemini-v1-gemma4-31b) is text-only. One nicer turn is not worth
        # mortgaging a being's future model choices. These checks exist to stop
        # a future session "restoring" the richer path without re-reading why.
        captured = {}

        class FakeMessages:
            def create(self, **kw):
                captured.update(kw)
                raise RuntimeError("stop-after-capture")

        class FakeAgents:
            def __init__(self): self.messages = FakeMessages()

        class FakeClient:
            def __init__(self): self.agents = FakeAgents()

        async def go():
            async for _ in ld.stream_message(
                    FakeClient(), "agent-x", "look at this",
                    pre_message="The Steward has shared an image with you."):
                pass
        try:
            _LOOP.run_until_complete(go())
        except Exception:
            pass
        msgs = captured.get("messages") or []
        user = [m for m in msgs if m.get("role") == "user"
                and not str(m.get("content", "")).startswith(ld.HEARTH_NOTE_TAG)]
        check("H01a the user content is a plain STRING, never a parts array",
              len(user) == 1 and isinstance(user[0]["content"], str),
              f"got={type(user[0]['content']).__name__ if user else None}")
        # Structural, not lexical: the WORD "image" is expected (the note says
        # so in plain English). What must never appear is a content PART — a
        # typed image element or a base64 source — anywhere in the payload.
        def _has_image_part(o) -> bool:
            if isinstance(o, dict):
                if o.get("type") in ("image", "image_url", "base64"):
                    return True
                if "source" in o or "media_type" in o or "data" in o:
                    return True
                return any(_has_image_part(v) for v in o.values())
            if isinstance(o, list):
                return any(_has_image_part(v) for v in o)
            return False
        check("H01b no image CONTENT PART rides in the message — only text",
              not _has_image_part(msgs), f"msgs={json.dumps(msgs)[:220]}")
        check("H01c the dispatcher exposes NO images parameter "
              "(removed, not merely unused)",
              "images" not in inspect.signature(ld.stream_message).parameters,
              f"params={list(inspect.signature(ld.stream_message).parameters)}")
        check("H01d the sharing note rides as its own tagged element BEFORE the "
              "Steward's message — the Hearth's own voice, not words put in "
              "the Steward's mouth",
              len(msgs) == 2 and msgs[0].get("role") == "user"
              and msgs[0].get("content") == ld.HEARTH_NOTE_TAG + " The Steward "
              "has shared an image with you."
              and msgs[1] == {"role": "user", "content": "look at this"},
              f"msgs={msgs}")
        check("H01g no role:system element is sent mid-conversation (Qwen3.5/"
              "3.6 and MiniMax templates drop it; Qwen3.8 and Mistral refuse "
              "the request)",
              not any(m.get("role") == "system" for m in msgs), f"msgs={msgs}")
        check("H01h the dispatcher's tag is the literal the history views filter on",
              server.conversation_history.HEARTH_NOTE_TAG == ld.HEARTH_NOTE_TAG,
              f"{server.conversation_history.HEARTH_NOTE_TAG!r} vs {ld.HEARTH_NOTE_TAG!r}")
        src = (REPO / "letta_dispatcher.py").read_text()
        check("H01e the dispatcher never builds an image content part",
              '"type": "image"' not in src and "'type': 'image'" not in src)
        srv = (REPO / "server.py").read_text()
        check("H01f converse never base64-encodes an image for the model",
              "base64.b64encode(raw)" not in srv)

        print()
        print("H02 — the sharing note itself")
        one = server._shared_image_note(["holiday.png"])
        two = server._shared_image_note(["holiday.png", "pier.jpg"])
        check("H02a converse builds the note and joins it into the pre-message",
              "_shared_images" in srv and "_shared_image_note(_shared_images)" in srv)
        check("H02b it names the file and says where it is",
              "holiday.png" in one and "Images folder" in one, one)
        # I-8: no tool name, in the note or in any tool-shaped identifier —
        # the being may carry the local group, the Google pair, or neither.
        check("H02c it names NO tool the being may not carry",
              not re.search(r"image_[a-z_]+", one), one)
        check("H02d it still points toward describing",
              "describ" in one.lower(), one)
        check("H02e it reads correctly for one image and for several",
              "an image" in one and "It is" in one
              and "2 images" in two and "They are" in two, f"{one!r} / {two!r}")
        # The Hearth's voice, never the Steward's: the note reaches Letta as its
        # own tagged element (H01d) and the stored user message is unchanged.
        assigns = [ln.strip() for ln in srv.splitlines()
                   if "dispatch_message =" in ln and "nonlocal" not in ln]
        check("H02f the note never enters the Steward's dispatched message",
              assigns and all("_shared_image_note" not in ln for ln in assigns),
              f"assignments={assigns}")

        print()
        print("H04 — the Steward's own pictures survive a reload [I-9]")
        from datetime import datetime as _dt, timedelta, timezone as _tz
        T0 = _dt(2026, 9, 20, 12, 0, 0, tzinfo=_tz.utc)
        HERE_CONV = "implicit"                 # the primary thread
        OTHER_CONV = "profile:workshop"        # another thread of the SAME being

        def row(role, content, when, mid="m1"):
            return {"id": mid, "role": role, "content": content,
                    "created_at": when}

        def write(text, images, conv, at):
            """One record, as converse prepares it, stamped at a chosen moment."""
            e = server._shared_images_entry(text, images, conv)
            e["at"] = at.isoformat(timespec="seconds")
            server._shared_images_commit("testbeing", e)

        def load():
            return server._shared_images_load("testbeing")

        shared_names = ["2026-09-20T120000Z_from-grant_holiday.png"]
        write("look at this", shared_names, HERE_CONV, T0)
        recs = load()
        check("H04a the record round-trips, carrying the conversation it was "
              "sent in", len(recs) == 1 and recs[0]["images"] == shared_names
              and recs[0]["conversation"] == HERE_CONV, f"recs={recs}")
        # The record file lives under Steward/, the server-private sidecar
        # room — never a room the being reads or a tool can name.
        sidecar = beings / "testbeing" / "Steward" / "shared_images.jsonl"
        check("H04b it is written under Steward/, not into Images/",
              sidecar.is_file()
              and not list((beings / "testbeing" / "Images").glob("*.jsonl")),
              f"sidecar={sidecar.is_file()}")
        check("H04c it stores a DIGEST of the message, never the message",
              "look at this" not in sidecar.read_text(encoding="utf-8"),
              sidecar.read_text(encoding="utf-8")[:120])

        rows = [row("user", "look at this", T0 + timedelta(seconds=1)),
                row("assistant", "look at this", T0 + timedelta(seconds=2), "m2")]
        server._attach_shared_images(rows, recs, HERE_CONV)
        check("H04d the matching user turn gets its pictures back",
              rows[0].get("shared_images") == shared_names, f"row={rows[0]}")
        check("H04e the being's own turn never gets them, even on equal text",
              "shared_images" not in rows[1], f"row={rows[1]}")
        check("H04f the stored user text is untouched — no filename in it",
              rows[0]["content"] == "look at this")

        other = [row("user", "a different message", T0 + timedelta(seconds=1))]
        server._attach_shared_images(other, recs, HERE_CONV)
        check("H04g a turn whose text does not match gets nothing",
              "shared_images" not in other[0], f"row={other[0]}")
        far = [row("user", "look at this",
                   T0 + timedelta(seconds=server._SHARED_IMAGES_WINDOW_S + 60))]
        server._attach_shared_images(far, recs, HERE_CONV)
        check("H04h a turn outside the tight window gets nothing",
              "shared_images" not in far[0], f"row={far[0]}")
        early = [row("user", "look at this", T0 - timedelta(seconds=60))]
        server._attach_shared_images(early, recs, HERE_CONV)
        check("H04i a turn BEFORE the record was stamped gets nothing",
              "shared_images" not in early[0], f"row={early[0]}")

        # DEFECT 12, the visible one: send the words with a picture, then send
        # the SAME words with none. Only the first turn may show it.
        twice = [row("user", "look at this", T0 + timedelta(seconds=1), "a"),
                 row("assistant", "mm", T0 + timedelta(seconds=3), "b"),
                 row("user", "look at this", T0 + timedelta(seconds=40), "c")]
        server._attach_shared_images(twice, load(), HERE_CONV)
        check("H04j the SAME words sent again without a picture stay empty",
              twice[0].get("shared_images") == shared_names
              and "shared_images" not in twice[2],
              f"first={twice[0].get('shared_images')} "
              f"second={twice[2].get('shared_images')}")

        # ... and the same words in ANOTHER thread of the same being.
        elsewhere = [row("user", "look at this", T0 + timedelta(seconds=1))]
        server._attach_shared_images(elsewhere, load(), OTHER_CONV)
        check("H04k the same words in another profile thread stay empty",
              "shared_images" not in elsewhere[0], f"row={elsewhere[0]}")
        check("H04l a reader with no conversation identity attaches nothing",
              (lambda r: (server._attach_shared_images(r, load(), None),
                          "shared_images" not in r[0])[1])(
                  [row("user", "look at this", T0 + timedelta(seconds=1))]))

        # Pagination: the owning turn is on an OLDER page. The record predates
        # everything here, so nothing on this page may inherit it.
        later_page = [row("user", "look at this",
                          T0 + timedelta(minutes=30), "p1"),
                      row("user", "look at this",
                          T0 + timedelta(minutes=30, seconds=20), "p2")]
        server._attach_shared_images(later_page, load(), HERE_CONV)
        check("H04m a page that starts after the record donates it to nobody",
              all("shared_images" not in r for r in later_page),
              f"rows={later_page}")
        # Reload / re-page: the same page shapes the same way every time.
        first = [row("user", "look at this", T0 + timedelta(seconds=1))]
        again = [row("user", "look at this", T0 + timedelta(seconds=1))]
        server._attach_shared_images(first, load(), HERE_CONV)
        server._attach_shared_images(again, load(), HERE_CONV)
        check("H04n shaping the same page twice gives the same answer",
              first[0].get("shared_images") == again[0].get("shared_images")
              == shared_names)

        # A failed send must leave nothing behind for a later turn to inherit,
        # so the line is written only once the turn's stream has drained.
        dispatch_at = srv.index("async for event_dict in stream_message(")
        commit_at = srv.index("_record_shared_images(being, _share_record)")
        prepare_at = srv.index("_share_record = _shared_images_entry(")
        check("H04o the record is PREPARED before dispatch (its moment is at "
              "or before the persisted row's)", prepare_at < dispatch_at)
        check("H04p and WRITTEN only after the turn's stream has drained — a "
              "send that never reached Letta records nothing",
              commit_at > dispatch_at)
        check("H04q preparing the record touches no disk",
              "open(" not in inspect.getsource(server._shared_images_entry))
        writer_body = inspect.getsource(server._record_shared_images).split('"""')[-1]
        check("H04r the write is never awaited on the turn's path",
              "await " not in writer_body and "create_task" in writer_body,
              writer_body.strip()[:120])

        # Anything the serving route would refuse never reaches an <img src>.
        write("bad names", ["../../etc/passwd.png", ".env", "ok.png"],
              HERE_CONV, T0 + timedelta(minutes=5))
        recs2 = [r for r in load() if r["digest"] != recs[0]["digest"]]
        check("H04s names the serving route would refuse are dropped on read",
              len(recs2) == 1 and recs2[0]["images"] == ["ok.png"],
              f"recs2={recs2}")
        # A record with no conversation cannot be placed in one.
        with open(sidecar, "a", encoding="utf-8") as f:
            f.write(json.dumps({"at": T0.isoformat(timespec="seconds"),
                                "digest": recs[0]["digest"],
                                "images": ["ok.png"]}) + "\n")
            f.write("{not json at all\n")
        loaded = load()
        check("H04t a record with no conversation identity is dropped",
              len(loaded) == 2, f"loaded={len(loaded)}")
        check("H04u a corrupt line is skipped, the rest still loads",
              len(loaded) == 2)
        check("H04v a being with no record at all loads empty (fail-open)",
              server._shared_images_load("ghostbeing") == [])

        print()
        print("H05 — the record file can never hold up or mislead the house")
        import threading
        # A FIFO where the record should be. An ordinary append blocks
        # forever waiting for a reader — in a worker thread, with the turn's
        # lease still held. Run it on a timer: the point is that it RETURNS.
        fifo_home = beings / "fifobeing" / "Steward"
        fifo_home.mkdir(parents=True)
        try:
            os.mkfifo(fifo_home / "shared_images.jsonl")
            done = threading.Event()

            def _try_write():
                server._shared_images_commit(
                    "fifobeing", server._shared_images_entry(
                        "x", ["ok.png"], "implicit"))
                done.set()

            t = threading.Thread(target=_try_write, daemon=True)
            t.start()
            check("H05a a FIFO in place of the record does not park the "
                  "writer (it refuses, promptly)", done.wait(timeout=5.0))
            done2 = threading.Event()
            res: list = []

            def _try_read():
                res.append(server._shared_images_load("fifobeing"))
                done2.set()

            t2 = threading.Thread(target=_try_read, daemon=True)
            t2.start()
            check("H05b and does not park the reader either",
                  done2.wait(timeout=5.0) and res == [[]], f"res={res}")
        except (AttributeError, OSError) as e:
            check("H05a/b SKIPPED (no FIFO support here)", True, str(e))
        # A link where the record should be must not become a write into
        # whatever it points at.
        link_home = beings / "linkrec"
        (link_home / "Steward").mkdir(parents=True)
        victim = link_home / "Memory"
        victim.mkdir()
        target = victim / "notes.md"
        target.write_text("the being's own words")
        try:
            (link_home / "Steward" / "shared_images.jsonl").symlink_to(target)
            server._shared_images_commit(
                "linkrec", server._shared_images_entry("x", ["ok.png"], "implicit"))
            check("H05c a symlinked record is refused, not followed",
                  target.read_text() == "the being's own words",
                  target.read_text()[:80])
            check("H05d and reading one returns nothing rather than that file",
                  server._shared_images_load("linkrec") == [])
        except OSError as e:
            check("H05c/d SKIPPED (symlink unsupported here)", True, str(e))
        # One absurd record is dropped on the way in and skipped on the way
        # out, so neither the file nor the parse can be grown by one bad line.
        huge = server._shared_images_entry("x", ["ok.png"], "implicit")
        huge["conversation"] = "implicit" + "z" * server._SHARED_IMAGES_MAX_RECORD
        before_len = len(load())
        server._shared_images_commit("testbeing", huge)
        check("H05e an over-sized record is never appended",
              len(load()) == before_len, f"{before_len} -> {len(load())}")
        with open(sidecar, "a", encoding="utf-8") as f:
            f.write("x" * (server._SHARED_IMAGES_MAX_RECORD + 10) + "\n")
        check("H05f an over-sized line already in the file is skipped",
              len(load()) == before_len)
        # The read is a real tail: a long-lived file is never loaded whole.
        bulk = beings / "bulkbeing" / "Steward"
        bulk.mkdir(parents=True)
        bulk_file = bulk / "shared_images.jsonl"
        with open(bulk_file, "w", encoding="utf-8") as f:
            for i in range(3000):
                e = server._shared_images_entry(
                    f"message {i}", [f"2026-09-20T12{i:04d}Z_from-grant_p.png"],
                    "implicit")
                f.write(json.dumps(e, ensure_ascii=False, sort_keys=True) + "\n")
        grown = bulk_file.stat().st_size
        bulk_recs = server._shared_images_load("bulkbeing")
        check("H05g the file grew past the tail bound (the case under test)",
              grown > server._SHARED_IMAGES_TAIL_BYTES, f"{grown} bytes")
        check("H05h the load reads a TAIL, not the file — fewer records come "
              "back than were written",
              0 < len(bulk_recs) < 3000, f"{len(bulk_recs)} of 3000")
        check("H05i what came back fits the BYTE budget, so the bound is "
              "bytes and not merely a line count",
              sum(len(json.dumps(r, default=str)) for r in bulk_recs)
              <= server._SHARED_IMAGES_TAIL_BYTES
              and len(bulk_recs) <= server._SHARED_IMAGES_MAX_LINES,
              f"{len(bulk_recs)} records out of {grown} bytes on disk")
        check("H05j it is the NEWEST end that survives",
              bulk_recs[-1]["images"] == ["2026-09-20T122999Z_from-grant_p.png"],
              f"last={bulk_recs[-1]['images']}")
        check("H05k the partial first line of the tail is discarded, so "
              "nothing half-read is ever parsed",
              all(r["conversation"] == "implicit" for r in bulk_recs))

        print()
        print("H03 — the invariant extends to the hosted backends [IMG-10]")
        # The load-bearing property that makes API-backed looking/making
        # history-safe BY CONSTRUCTION: every image tool is a side channel
        # (file in the Images/ folder in, TEXT out). If one of these ever
        # grows a Letta reference, it has stopped being a side channel and
        # IMG-09 is in danger — fail loudly here, not six months later.
        import register_image_tools as rit  # noqa: E402
        functional = ("import letta", "letta_client", "Letta(",
                      "messages.create", "agent_id")
        for func in rit.TOOL_FUNCS:
            src_t = rit.render_source(func, "testbeing", "testbeing")
            hits = [t for t in functional if t in src_t]
            check(f"H03a {func.__name__}: zero functional coupling "
                  f"(no client, no ids, no history writes)",
                  not hits, f"hits={hits}")
        strict = re.compile(r"\b(letta|agent|agents|message|messages)\b",
                            re.IGNORECASE)
        hosted = (rit.image_describe_google, rit.image_generate_google)
        for func in hosted:
            src_t = rit.render_source(func, "testbeing", "testbeing")
            words = strict.findall(src_t)
            check(f"H03b {func.__name__}: clean of even the words",
                  not words, f"words={words}")
            urls = re.findall(r"https?://[^\s\"']+", src_t)
            check(f"H03c {func.__name__}: one network host only "
                  f"(generativelanguage.googleapis.com)",
                  urls and all(u.startswith(
                      "https://generativelanguage.googleapis.com")
                      for u in urls), f"urls={urls}")
            check(f"H03d {func.__name__}: returns plain TEXT (-> str)",
                  f"def {func.__name__}_testbeing(" in src_t
                  and ") -> str:" in src_t)

    finally:
        being_config.BEINGS_ROOT = saved_root
        _LOOP.close()
        shutil.rmtree(root, ignore_errors=True)

    print()
    if _fails:
        print(f"FAIL — {_fails} ingress check(s) failed")
        return 1
    print("PASS — all image-ingress checks green")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
