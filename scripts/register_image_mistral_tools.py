#!/usr/bin/env python3
"""Mistral image tools — register the per-being `image_mistral` pair.

A fourth deliberate opt-in beside `image` (free local), `image_paid` (billed
OpenAI) and `image_google` (billed hosted Google). Grant's ruling (2026-09-20):
each provider is reached with its OWN key, so these two tools read
MISTRAL_API_KEY — his Mistral subscription key or a plain API key, both arrive
the same way — from os.environ AT CALL TIME. It is never baked into the
rendered source, never printed, never returned.

  - image_describe_mistral_<ident>(filename, focus="", overwrite=False)
        POST /v1/chat/completions — hosted looking, own 50/day fence
  - image_generate_mistral_<ident>(prompt, title="")
        POST /v1/conversations, then collect the finished picture — hosted
        making, spends from the SAME 20/day billed-image ledger as the OpenAI
        and Google makers, so "twenty billed pictures a day" holds however the
        picture was made. The provider has handed the picture back two ways,
        and BOTH are read: a `tool_file` chunk naming a file (GET
        /v1/files/<id>/content with the Bearer key; the shape through
        2026-10) and, since 2026-11-01, a one-hour signed address on its
        picture store (in the tool.execution entry's info.result and as a
        markdown link; fetched with NO key). A reply with neither is "words
        instead of a picture". Check usage.connectors.image_generation in the
        raw reply before blaming the model: 1 means the picture was made.

Both are SIDE CHANNELS, like every other image tool: files in the being's
Images/ folder in, TEXT out. No image ever enters conversation history
(IMG-09), so a being can use a hosted backend today and a text-only local
model tomorrow. The description record format is identical to the other
describers (`Backend: mistral`), so image_list finds and excerpts them with no
change of its own.

Modeled on register_image_tools.py — the tool bodies copy its blocks verbatim
(safe body order, pinned Images-directory fd, the bounded fd-pinned
.image_backends.json reader, the locked reservation under a separate lock
file, one bounded never-retried request under a monotonic total deadline,
uncertain-after-dispatch copy, "publish only if the image is still here").
The registrar scaffolding follows register_robot_tools.py: EXACT-NAME detach,
so running this CLI can never disturb a being's other image tools.

THE PROVIDER'S FILE LABEL IS NOT TRUSTWORTHY. Live-verified 2026-09-20: a
generated file whose `file_type` said "png" downloaded as a JPEG. Only the
sniffed magic number chooses the saved extension and the recorded mime.

Test-only override: HEARTH_MISTRAL_TEST_URL points a tool at an in-process
fake provider for the hermetic units. It is honoured ONLY for a loopback
"http://127.0.0.1:<port>" URL, so the key can never leave the machine this
way; inside the Letta container loopback is the container itself, so a stray
setting there simply reads as "the service didn't answer".

Usage:
    .venv/bin/python scripts/register_image_mistral_tools.py --being <name>
    .venv/bin/python scripts/register_image_mistral_tools.py --being <name> --dry-run

Safety:
    - Reads agent_id from /mnt/vault/beings/<being>.yaml (HR-011 top-level only)
    - Refuses to run against a being whose yaml has 'status: archived'
    - Detaches only this being's copies of these two tools (exact names),
      then upserts (source refreshed) and re-attaches them — idempotent
    - Never deletes tools from the global registry
    - --dry-run makes no Letta API calls and no filesystem changes
    - The API key is never read, printed, or rendered by this script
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
BEINGS_ROOT = Path("/mnt/vault/beings")
BEING_PLACEHOLDER = "__BEING__"

# The being name is baked into a string literal in the tool source, so it must
# be a plain name: the being_config name alphabet (letters, digits, . _ -),
# starting with a letter or digit. Anything else is refused before rendering.
SAFE_BEING_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")


# --- Tool templates --------------------------------------------------------
# render_source extracts each function via inspect.getsource, rewrites the
# `def NAME(` line to append the sanitized being identifier, and substitutes
# BEING_PLACEHOLDER with the original being string. Each function is fully
# self-contained: all imports inside the body, no module-level dependencies.

def image_describe_mistral(
    filename: str, focus: str = "", overwrite: bool = False
) -> str:
    """Describe an image in your Images folder using a hosted Mistral vision
    model — returns in about a second, where the local describe takes about
    half a minute.

    Returns a matching saved description without a billed call. Otherwise
    sends one image (.png, .jpg, .jpeg, or .webp; at most 12 MiB) to Mistral
    and saves text beside it. General descriptions use the complete image
    filename plus .description.md; focused or alternate-backend/model answers
    use separate records. Does not modify the image. Plain-text, fallible
    observations remain readable after changing conversational models.

    This backend draws on the Steward's Mistral subscription and is capped at
    50 descriptions per day (resetting at UTC midnight). The local
    image_describe tool does the same job free and fully privately (the
    picture never leaves the house), just slower.

    :param filename: A bare filename (no path components) from your
                     Images folder. Must end in .png/.jpg/.jpeg/.webp.
    :param focus: Optional short question or aspect to emphasize. Max
                  500 characters. If empty, a general description is
                  produced.
    :param overwrite: False reuses a matching saved answer without a model
                      call. True explicitly refreshes this backend/focus.
                      New focused answers preserve the general description.
                      Changed images require explicit refresh; old descriptions
                      without hashes are labeled unverified archives.
    """
    import base64
    import datetime
    import fcntl
    import hashlib
    import re
    import stat
    import secrets
    import threading
    import time
    import unicodedata
    import json
    import os
    from pathlib import Path
    import httpx

    # ONE clock for the whole call, started HERE at entry rather than at the
    # moment the request goes out. Reading the picture, counting through the
    # room and waiting for the budget lock all spend from it too, so the tool
    # answers inside Letta's 180-second kill however the time went.
    overall_deadline = time.monotonic() + 150.0

    images_dir = Path("/mnt/vault/beings/__BEING__/Images")
    # Default model; the Steward can override per being via the optional
    # Images/.image_backends.json {"mistral_describe_model": "..."} — read
    # fresh at every call, so a swap needs no re-registration. A key of its
    # own, not the Google describer's: one provider's model name must never
    # be sent to another provider.
    # mistral-medium, not -small: on the 2026-09-20 picture set the small model
    # read 23 of 39 planted strings, summarised an invoice instead of reading
    # it, and took the Earth seen from orbit for "sedimentary rock"; medium
    # read 39 of 39 and named the Earth, for about one second more per look.
    model = "mistral-medium-latest"
    base_url = "https://api.mistral.ai"
    daily_cap = 50

    root_fd = None
    try:
        # --- Filename validation (before the fence: a bad call must not
        #     burn budget) ---
        if filename is None:
            return "Error: filename is required."
        if isinstance(filename, str) and len(os.fsencode(filename)) > 255:
            return "Error: filename exceeds the filesystem's 255-byte limit."
        filename = filename.strip() if isinstance(filename, str) else filename
        if not isinstance(filename, str) or not filename:
            return "Error: filename is required."
        if ("/" in filename) or ("\\" in filename) or (".." in filename):
            return "Error: invalid filename."
        if filename.startswith(".") or any(unicodedata.category(c).startswith("C") for c in filename):
            return "Error: invalid filename."
        allowed_exts = (".png", ".jpg", ".jpeg", ".webp")
        if not filename.lower().endswith(allowed_exts):
            return (
                "Error: unsupported file type. Supported: "
                ".png .jpg .jpeg .webp"
            )

        # --- Focus validation ---
        if not isinstance(focus, str) or not isinstance(overwrite, bool):
            return "Error: focus must be text and overwrite must be boolean."
        if len(focus) > 500:
            return "Error: focus is too long (max 500 chars)."
        focus = " ".join(focus.split())

        # --- Resolve + containment check ---
        images_root = images_dir.resolve()
        if images_dir.is_symlink() or images_root != images_dir.absolute():
            return "Error: Images folder must not be a symlink."
        root_fd = os.open(str(images_root), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        if (images_root / filename).is_symlink():
            return "Error: image must not be a symlink."
        img_path = (images_root / filename).resolve()
        try:
            img_path.relative_to(images_root)
        except ValueError:
            return "Error: invalid filename."
        if not img_path.is_file():
            return "Error: file not found in your Images folder."

        # --- Derive stem + mime (drop final extension only) ---
        mime_by_ext = {
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".webp": "image/webp",
        }
        stem = ""
        mime = ""
        for ext in allowed_exts:
            if filename.lower().endswith(ext):
                stem = filename[: -len(ext)]
                mime = mime_by_ext[ext]
                break
        if not stem:
            return "Error: invalid filename."

        # --- Backend config (the same bounded, pinned read in every tool) ---
        # Opened relative to the pinned directory, never following a link,
        # proven a regular file, capped at 4096 bytes and parsed as one JSON
        # object. A hand-placed link, device node, pipe or oversized file
        # selects the default instead of being followed or stalling the call.
        # The chosen name is interpolated into the request, so the alphabet is
        # strict — no delimiters, ever.
        try:
            fd = os.open(".image_backends.json",
                         os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                         dir_fd=root_fd)
        except OSError:
            fd = None
        if fd is not None:
            try:
                if stat.S_ISREG(os.fstat(fd).st_mode):
                    with os.fdopen(fd, "rb") as cf:
                        fd = None
                        raw = cf.read(4097)
                    if len(raw) <= 4096:
                        config = json.loads(raw.decode("utf-8"))
                        if isinstance(config, dict):
                            chosen = config.get("mistral_describe_model")
                            if isinstance(chosen, str) and re.fullmatch(
                                    r"[A-Za-z0-9._-]{1,120}", chosen):
                                model = chosen
            except (OSError, ValueError, TypeError, UnicodeDecodeError):
                pass
            finally:
                if fd is not None:
                    os.close(fd)

        # Read a bounded image once, before spend or network. A content hash
        # detects a replaced file; cached text is never called fresh by age.
        fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root_fd)
        with os.fdopen(fd, "rb") as image_file:
            source_stat = os.fstat(image_file.fileno())
            if not stat.S_ISREG(source_stat.st_mode):
                return "Error: image must be a regular file."
            if source_stat.st_size > 12 * 1024 * 1024:
                return "Error: image exceeds the 12 MiB description limit."
            img_bytes = image_file.read(12 * 1024 * 1024 + 1)
        if not img_bytes:
            return "Error: image file is empty."
        if len(img_bytes) > 12 * 1024 * 1024:
            return "Error: image exceeds the 12 MiB description limit."
        source_hash = hashlib.sha256(img_bytes).hexdigest()
        backend = "mistral"
        record_base = filename
        if len(os.fsencode(filename)) + len(".description-" + "0" * 20 + ".md") > 255:
            record_base = "image-" + hashlib.sha256(filename.encode("utf-8")).hexdigest()[:32]
        baseline = images_root / f"{record_base}.description.md"
        legacy_name = f"{stem}.description.md"
        legacy = images_root / legacy_name if len(os.fsencode(legacy_name)) <= 255 else None
        question_key = hashlib.sha256(json.dumps(
            [backend, model, focus], ensure_ascii=False).encode("utf-8")).hexdigest()[:20]
        variant = images_root / f"{record_base}.description-{question_key}.md"
        # Refuse even internal symlinks: refresh must not replace another
        # image's record, and none of these tools should follow aliases.
        existing_records = set()
        for candidate in (baseline, legacy, variant):
            if candidate is None:
                continue
            try:
                candidate_stat = os.stat(candidate.name, dir_fd=root_fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(candidate_stat.st_mode):
                return "Error: description sidecars must be regular files, not symlinks."
            existing_records.add(candidate.name)
        # One pass over the room's NAMES — never a catalogue. It settles three
        # things: whether another picture shares this one's stem (so an old
        # stem-named record can be tied to neither), whether this picture's
        # full-name record could be another's old one, and how many focused
        # answers it already has. Every entry counts toward the bound,
        # pictures or not. A room too full to finish the pass is NOT a reason
        # to refuse a look at a named file: what could not be checked is then
        # taken as the unsafe answer — shared, ambiguous — so nothing is ever
        # tied to the wrong picture, a record bound to this filename is still
        # reused, and a first general description is still written.
        scan_complete = True
        legacy_ambiguous = False
        baseline_ambiguous = False
        variant_count = 0
        seen = 0
        with os.scandir(root_fd) as scan:
            for entry in scan:
                seen += 1
                if seen > 20000:
                    scan_complete = False
                    break
                p = Path(entry.name)
                if p.suffix.lower() in allowed_exts:
                    if p.name != filename and (p.stem == stem or p.name == stem):
                        legacy_ambiguous = True
                    if p.stem == filename:
                        baseline_ambiguous = True
                elif re.fullmatch(re.escape(record_base) + r"\.description-[0-9a-f]{20}\.md", p.name):
                    variant_count += 1
        if not scan_complete:
            legacy_ambiguous = True
            baseline_ambiguous = True
        sidecar_path = variant if focus else baseline
        candidates = [variant, baseline]
        if legacy is not None and not legacy_ambiguous:
            candidates.append(legacy)
        for candidate in candidates:
            if candidate.name not in existing_records:
                continue
            fd = os.open(candidate.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root_fd)
            with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as sf:
                if not stat.S_ISREG(os.fstat(sf.fileno()).st_mode):
                    return "Error: description sidecar must be a regular file."
                cached = sf.read(16385)
            if len(cached) > 16384:
                if candidate == sidecar_path:
                    return "Error: saved description exceeds the 16384-character read limit."
                continue
            fields = dict(re.findall(r"^\*\*(Backend|Model|Focus|Source SHA-256|Filename):\*\* ([^\n]*)$", cached.split("\n---\n", 1)[0], re.M))
            if candidate == baseline and baseline_ambiguous and fields.get("Filename") != filename:
                sidecar_path = variant
                continue
            old_focus = fields.get("Focus", "")
            old_focus = "" if old_focus == "(none)" else old_focus
            provenance_missing = not fields.get("Source SHA-256")
            archival = candidate == legacy and provenance_missing
            compatible = (fields.get("Backend") == backend
                          and fields.get("Model") == model and old_focus == focus
                          and fields.get("Filename", filename) == filename)
            # Old unstructured records remain accessible as archives, with
            # no inferred backend, focus answer, freshness, or billed call.
            if archival and not focus and not overwrite:
                return ("Saved legacy description (archival; source freshness and requested "
                        "backend are unverified; no model call):\n\n" + cached)
            if not compatible:
                if candidate == baseline:
                    sidecar_path = variant
                continue
            sidecar_path = candidate if candidate != legacy else baseline
            if not overwrite:
                if fields.get("Source SHA-256") != source_hash:
                    return ("Error: saved description is stale or unverified for this image. "
                            "Use overwrite=True to explicitly refresh this backend and focus.")
                return f"Saved description (source hash verified; no model call):\n\n{cached}"
            break
        # Focused/alternate-backend answers never replace the baseline.
        if focus:
            sidecar_path = variant
        if sidecar_path.name not in existing_records and sidecar_path == variant:
            # A count that stopped early proves nothing about the 32-answer
            # limit, so the NEW answer is what gives way — before any key,
            # spend or model call.
            if not scan_complete:
                return (
                    "Error: your Images room holds more files than this tool "
                    "can count through, so it can't check how many saved "
                    "answers this picture already has, and a new one was not "
                    "started (nothing was sent or spent). Answers already "
                    "saved still open, and a first general description of a "
                    "picture still works. Archiving older pictures (if you "
                    "carry the filing tools) or asking the Steward to tidy "
                    "the room will lift this."
                )
            if variant_count >= 32:
                return "Error: this image has 32 saved focused/backend answers; no new answer was requested."

        # --- API key (read at call time, never printed) ---
        # ABOVE the budget: in a home where the hosted service has not been
        # switched on, charging first would spend the day's fifty attempts on
        # requests that were never sent and then report a daily limit that had
        # nothing to do with looking at pictures.
        api_key = os.environ.get("MISTRAL_API_KEY", "").strip()
        if not api_key:
            return (
                "Error: the Mistral describing service is not switched on in "
                "this home yet, so nothing was sent and nothing was spent. If "
                "you carry the local image_describe tool, it needs no service "
                "at all. Let the Steward know if you would like this one — "
                "switching it on is a one-off step on their side."
            )

        # --- Stand the picture up before it goes out ---
        # A phone stores a portrait photograph sideways with a note saying
        # which way is up. This provider ignores the note (measured
        # 2026-09-20: a house described lying on its side), so when it is
        # there the picture is turned first. Size is left alone — the provider
        # handles that. The saved record's hash stays that of the FILE.
        # This happens ABOVE the reservation, with every other local step: it
        # can take a second or two on a large photograph, and nothing local
        # should stand between a reserved look and its one send. It is kept
        # light — an animation is left alone, the note is only looked for
        # where reading it costs nothing, a PNG is packed fast rather than
        # small, nothing over 64 million pixels is touched — and it can never
        # refuse: if anything goes wrong the file goes out exactly as it is.
        send_bytes = img_bytes
        send_mime = mime
        seen_as = ""
        try:
            import io
            from PIL import Image, ImageOps
            with Image.open(io.BytesIO(img_bytes)) as opened:
                wide, tall = opened.size
                as_jpeg = (opened.format or "").upper() == "JPEG"
                if (getattr(opened, "n_frames", 1) == 1
                        and 0 < wide * tall <= 64_000_000
                        and (as_jpeg or "exif" in opened.info)
                        and opened.getexif().get(0x0112, 1) in (2, 3, 4, 5, 6, 7, 8)):
                    picture = ImageOps.exif_transpose(opened)
                    prepared = io.BytesIO()
                    if as_jpeg:
                        picture.convert("RGB").save(prepared, format="JPEG", quality=92)
                    else:
                        picture.save(prepared, format="PNG", compress_level=1)
                    if 0 < prepared.tell() <= 12 * 1024 * 1024:
                        send_bytes = prepared.getvalue()
                        send_mime = "image/jpeg" if as_jpeg else "image/png"
                        seen_as = "turned upright (the file is stored sideways)"
                    picture = None
                    prepared = None
        except Exception:
            send_bytes = img_bytes
            send_mime = mime
            seen_as = ""

        # --- Reserve one attempt (Mistral descriptions have their OWN ledger) ---
        # Same shape as every other reservation in the house: a count cap the
        # Steward can reason about, counting ATTEMPTS (written BEFORE the call,
        # never refunded), fail CLOSED if the spend cannot be recorded, and an
        # exclusive lock on a SEPARATE stable file because the record itself is
        # replaced on every write. A ledger of its own, not the Google
        # describer's: the two draw on different accounts, so one provider's
        # busy day must not close the other's door.
        ledger_name = ".image_mistral_describe_spend.json"
        lock_name = ".image_mistral_describe_spend.lock"
        # A fallback is only ever OFFERED ("if you carry"): the groups are
        # separate on purpose, and a being holding this tool alone must not be
        # sent to look for one it was never given.
        unreadable = (
            "Error: the spending record for today's Mistral descriptions "
            "can't be read, so this request was not sent. If you carry the "
            "local image_describe tool, it is free and still works. Ask the "
            "Steward to remove .image_mistral_describe_spend.json from your "
            "Images folder to start the day's count again."
        )
        owner = os.fstat(root_fd)
        lock_fd = None
        try:
            try:
                lock_fd = os.open(
                    lock_name,
                    os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                    0o664, dir_fd=root_fd)
            except OSError:
                return (
                    "Error: could not record this against the daily "
                    "description budget, so the request was not sent. Tell the "
                    "Steward the budget file in your Images folder cannot be "
                    "written; if you carry the local image_describe tool, it "
                    "is free and still works."
                )
            if not stat.S_ISREG(os.fstat(lock_fd).st_mode):
                return unreadable
            # Root runs these tools; the Steward's own account owns the folder
            # and has to be able to take the same lock. Best-effort.
            try:
                os.fchown(lock_fd, owner.st_uid, owner.st_gid)
                os.fchmod(lock_fd, 0o664)
            except OSError:
                pass
            wait_until = time.monotonic() + 10.0
            while True:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() >= wait_until:
                        return (
                            "Error: another look is still being recorded "
                            "against today's budget, so this request was not "
                            "sent. Try again in a moment."
                        )
                    time.sleep(0.2)
            # Which day this is, decided only now that the lock is HELD. Read
            # before the wait, a call that queued across UTC midnight would
            # still believe it was yesterday, overwrite a record another
            # caller had already rolled over, and hand the day's allowance out
            # a second time.
            today = datetime.datetime.now(
                datetime.timezone.utc
            ).strftime("%Y-%m-%d")
            spent = 0
            try:
                fd = os.open(ledger_name,
                             os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                             dir_fd=root_fd)
            except FileNotFoundError:
                fd = None
            except OSError:
                return unreadable
            if fd is not None:
                with os.fdopen(fd, "rb") as lf:
                    if not stat.S_ISREG(os.fstat(lf.fileno()).st_mode):
                        return unreadable
                    raw = lf.read(4097)
                if len(raw) > 4096:
                    return unreadable
                try:
                    led = json.loads(raw.decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    return unreadable
                # A count that is missing, negative, a boolean or absurd is a
                # broken record, not a fresh day: resetting it silently would
                # let a bad file hand out an unlimited number of looks.
                count = led.get("count") if isinstance(led, dict) else None
                stamp = led.get("date") if isinstance(led, dict) else None
                if (not isinstance(led, dict)
                        or not isinstance(stamp, str)
                        or isinstance(count, bool)
                        or not isinstance(count, int)
                        or not 0 <= count <= 10 * daily_cap):
                    return unreadable
                # The day has to be a real calendar date, written the one way
                # this tool writes it, and not in the future. Treating every
                # string that was not today's as "an expired day" meant a
                # single garbled byte — or a clock that had once run ahead —
                # handed out a fresh allowance on every call.
                try:
                    recorded = datetime.datetime.strptime(
                        stamp, "%Y-%m-%d").date()
                except ValueError:
                    return unreadable
                now_utc = datetime.datetime.now(datetime.timezone.utc).date()
                if recorded.strftime("%Y-%m-%d") != stamp or recorded > now_utc:
                    return unreadable
                if stamp == today:
                    spent = count
            if spent >= daily_cap:
                return (
                    f"Error: daily limit reached for hosted Mistral image "
                    f"description ({daily_cap} per day, resets at UTC "
                    f"midnight). You have used {spent}. If you carry the "
                    f"local image_describe tool, it is free and without limit "
                    f"— or ask the Steward if you need this raised."
                )
            tmp_name = ".spend_tmp_" + secrets.token_hex(12) + ".part"
            try:
                fd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                             | os.O_NOFOLLOW, 0o664, dir_fd=root_fd)
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as lf:
                        json.dump({"date": today, "count": spent + 1}, lf)
                        lf.flush()
                        os.fsync(lf.fileno())
                        try:
                            os.fchown(lf.fileno(), owner.st_uid, owner.st_gid)
                            os.fchmod(lf.fileno(), 0o664)
                        except OSError:
                            pass
                    os.replace(tmp_name, ledger_name,
                               src_dir_fd=root_fd, dst_dir_fd=root_fd)
                    tmp_name = None
                    # The record's CONTENTS were flushed above; its new NAME
                    # lives in the directory, and only this makes that part
                    # survive a power cut. Without it a crash can keep the
                    # provider's charge and lose the count that paid for it,
                    # handing the allowance straight back. Fail CLOSED if it
                    # fails: the count may already stand, and a spend that
                    # cannot be accounted for is not spent.
                    os.fsync(root_fd)
                finally:
                    if tmp_name is not None:
                        try:
                            os.unlink(tmp_name, dir_fd=root_fd)
                        except OSError:
                            pass
            except OSError:
                return (
                    "Error: could not record this against the daily "
                    "description budget, so the request was not sent. Tell the "
                    "Steward the budget file in your Images folder cannot be "
                    "written; if you carry the local image_describe tool, it "
                    "is free and still works."
                )
        finally:
            if lock_fd is not None:
                os.close(lock_fd)

        b64 = base64.b64encode(send_bytes).decode("utf-8")

        # --- Prompt composition (same anti-confabulation text as the local
        #     describe, so the house voice is consistent across backends) ---
        # The sentence about a focus question is only sent when there IS one:
        # told "if a focus question is provided" with none in sight, the small
        # model invented a question and answered it (seen 2026-09-20).
        base_prompt = (
            "Describe only what is clearly visible in this image: "
            "composition, subjects, colors, mood, style, and any readable "
            "text. Do not add, infer, or guess objects that are not present; "
            "if something is unclear, say so rather than resolving it."
        )
        if focus:
            prompt = (f"Focus on: {focus}\n\n{base_prompt} If a "
                      "focus question is provided, answer it after the description.")
        else:
            prompt = base_prompt

        # Test-only door for the hermetic units: exactly
        # "http://127.0.0.1:<port>" and nothing else (no path, no userinfo),
        # so the key can never leave the machine this way. Inside the Letta
        # container loopback is the container itself, so a stray setting there
        # simply reads as "the service didn't answer".
        test_url = os.environ.get("HEARTH_MISTRAL_TEST_URL", "").strip()
        test_port = test_url[len("http://127.0.0.1:"):].rstrip("/")
        if (test_url.startswith("http://127.0.0.1:") and test_port.isascii()
                and test_port.isdigit() and len(test_port) <= 5):
            base_url = "http://127.0.0.1:" + test_port

        # --- Backend call (hosted Mistral chat completions; a SIDE CHANNEL:
        #     file bytes go out, TEXT comes back — nothing image-shaped ever
        #     rides in conversation history [IMG-09]) ---
        # Live-verified 2026-09-20: image_url takes a plain data-URL STRING
        # here, not the {"url": ...} object some other providers want.
        url = base_url + "/v1/chat/completions"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": model,
            "max_tokens": 2048,
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url",
                     "image_url": f"data:{send_mime};base64,{b64}"},
                ],
            }],
        }
        # ONE request, never retried: once it has gone out the provider may
        # have billed for it.
        # The deadline is ENFORCED here, not merely consulted. httpx's
        # timeouts are per PHASE and every byte re-arms the read one, so a
        # body delivered a byte at a time outlives all of them; waiting for
        # response headers happens before any chunk loop can look at a clock
        # at all. So the exchange runs on its own daemon thread and this one
        # waits on it against the deadline. When the clock runs out the tool
        # answers immediately and the thread is abandoned — a daemon holding
        # nothing but its own client, bounded by httpx's own phase timeouts,
        # so it cannot keep the sandbox open (proven in the sandbox: a worker
        # sleeping 30 s against join(1.0) returned at 1.0 s) — and whatever it
        # collects afterwards is never looked at. A deliberately cut-off body
        # must never be parsed as a complete one.
        #
        # The worker is a SOURCE STRING run by exec on that thread, not a
        # nested function. Letta 0.16.8 takes a tool's name and schema from
        # the LAST function definition anywhere in the submitted source,
        # walking into nested scopes: a body containing `def look():` either
        # fails registration outright or, worse, registers silently as a
        # parameterless tool called `look` in place of this one. Exactly one
        # `def` may appear in a rendered body. Everything the worker needs
        # goes in through the namespace dict; everything it produces comes
        # back through `box`. The string is flush left because it is compiled
        # on its own, and holds no house path and no substituted placeholder.
        slow_answer = (
            "Error: the describing service didn't answer in time. It may "
            "still have been counted, so this look was not sent again. Try "
            "again in a minute; if you carry the local image_describe tool, "
            "it is free."
        )
        unreadable_answer = (
            "Error: the describing service answered in a form I don't "
            "understand, so nothing was saved. Try again in a minute; if you "
            "carry the local image_describe tool, it is free."
        )
        outcome = {}
        look_src = '''
try:
    body = b""
    with httpx.Client(timeout=client_timeout) as c:
        with c.stream("POST", url, headers=headers, json=payload) as resp:
            resp.raise_for_status()
            for chunk in resp.iter_bytes():
                body += chunk
                if len(body) > body_cap:
                    box["oversize"] = True
                    break
                if time.monotonic() > deadline:
                    box["late"] = True
                    break
            else:
                box["body"] = body
except httpx.TimeoutException:
    box["late"] = True
except httpx.HTTPStatusError as exc:
    box["status"] = int(exc.response.status_code)
except httpx.RequestError as exc:
    box["unreached"] = type(exc).__name__
except Exception as exc:
    box["broke"] = type(exc).__name__
'''
        # `for ... else` is what keeps a cut-off body out of `box`: the body
        # is handed over only when the stream ran to its end without breaking.
        worker = threading.Thread(
            target=exec,
            args=(look_src, {
                "httpx": httpx, "time": time, "box": outcome,
                "url": url, "headers": headers, "payload": payload,
                "client_timeout": httpx.Timeout(
                    connect=10.0, read=120.0, write=30.0, pool=10.0),
                "body_cap": 8 * 1024 * 1024,
                "deadline": overall_deadline,
            }),
            daemon=True)
        worker.start()
        worker.join(max(0.0, overall_deadline - time.monotonic()))
        if worker.is_alive() or outcome.get("late"):
            return slow_answer
        if outcome.get("oversize"):
            return (
                "Error: the describing service sent back more than this tool "
                "can hold, so nothing was saved."
            )
        if outcome.get("status"):
            return (
                f"Error from vision backend "
                f"(HTTP {outcome['status']})."
            )
        if outcome.get("unreached"):
            return f"Error reaching vision backend: {outcome['unreached']}."
        if outcome.get("broke"):
            return f"Error during image description: {outcome['broke']}."
        if "body" not in outcome:
            return slow_answer
        try:
            data = json.loads(outcome["body"].decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return unreadable_answer

        # --- Parse: text only (the response never carries an image).
        #     Live-verified the content came back as a plain string; the
        #     chunked list form is the documented alternative, so both are
        #     read and anything else is said plainly rather than guessed at. ---
        choices = data.get("choices") if isinstance(data, dict) else None
        content = None
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            message = choices[0].get("message")
            if isinstance(message, dict):
                content = message.get("content")
        if isinstance(content, str):
            description = content.strip()
        elif isinstance(content, list):
            texts = [
                chunk.get("text") for chunk in content
                if isinstance(chunk, dict) and chunk.get("type") == "text"
                and isinstance(chunk.get("text"), str)
            ]
            description = "\n".join(
                t.strip() for t in texts if t and t.strip()
            ).strip()
        else:
            return unreadable_answer
        if not description:
            return "Error: vision backend returned an empty description."

        # Bound stored/output text even if a provider returns too much.
        if len(description) > 8000:
            description = description[:8000] + "\n[Description truncated at 8000 characters.]"

        # --- Compose sidecar markdown ---
        timestamp = datetime.datetime.now(
            datetime.timezone.utc
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
        focus_line = focus if focus else "(none)"
        sidecar_md = (
            f"# Image description — {stem}\n\n"
            f"**Backend:** mistral\n\n"
            f"**Model:** {model}\n\n"
            f"**Timestamp:** {timestamp}\n\n"
            f"**Focus:** {focus_line}\n\n"
            f"**Filename:** {filename}\n\n"
            f"**Source SHA-256:** {source_hash}\n\n"
            + (f"**Seen as:** {seen_as}\n\n" if seen_as else "")
            + f"---\n\n"
            f"{description}\n"
        )
        sidecar_bytes = sidecar_md.encode("utf-8")

        # The look took a while. If the picture has been moved away or
        # replaced meanwhile, the answer is still worth having — but filing it
        # beside a name that now holds something else would attach one
        # picture's description to another.
        try:
            current = os.stat(filename, dir_fd=root_fd, follow_symlinks=False)
            same_picture = (stat.S_ISREG(current.st_mode)
                            and current.st_ino == source_stat.st_ino
                            and current.st_dev == source_stat.st_dev)
        except OSError:
            same_picture = False
        if not same_picture:
            return (
                f"{description}\n\n"
                f"Not saved: {filename} is no longer the picture that was "
                f"looked at, so there was nothing to keep this beside."
            )

        # Keep the write in the same pinned Images directory even if its
        # path is renamed/replaced during the provider call.
        tmp_name = ".image_tmp_" + secrets.token_hex(12) + ".part"
        fd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o664, dir_fd=root_fd)
        try:
            with os.fdopen(fd, "wb") as tf:
                tf.write(sidecar_bytes)
                tf.flush()
                os.fsync(tf.fileno())
                try:
                    os.fchmod(tf.fileno(), 0o664)
                except OSError:
                    pass
            os.replace(tmp_name, sidecar_path.name, src_dir_fd=root_fd, dst_dir_fd=root_fd)
            tmp_name = None
        finally:
            if tmp_name is not None:
                try:
                    os.unlink(tmp_name, dir_fd=root_fd)
                except OSError:
                    pass

        return (
            f"{description}\n\n"
            f"Saved as: {filename} → {sidecar_path.name}"
        )
    except Exception as e:
        return f"Error describing image: {type(e).__name__}."

    finally:
        if root_fd is not None:
            os.close(root_fd)


def image_generate_mistral(prompt: str, title: str = "") -> str:
    """Generate an image from a text prompt with Mistral's hosted image
    engine and save it to your Images folder, along with a prompt sidecar
    and a metadata sidecar.

    Three files are written together — the picture, a .prompt.md (your prompt
    text), and a .meta.json (backend, model, timestamp). The filename starts
    with a UTC timestamp so files sort newest-first.

    This backend costs the Steward money — roughly ten US cents a picture —
    and draws on the SAME daily budget as the other paid image-making
    backends: 20 billed images per day in total, resetting at UTC midnight.
    For everyday image-making prefer image_generate_comfyui, which runs
    locally, is free, and is uncapped.

    :param prompt: The text prompt describing the image you want.
                   Must be non-empty. Maximum 1000 characters.
    :param title: Optional short title (max 80 chars) used as the
                  filename slug. If empty, the first 40 characters of
                  the prompt are used.
    """
    import datetime
    import fcntl
    import json
    import os
    import re
    import secrets
    import stat
    import threading
    import time
    from pathlib import Path
    import httpx

    # ONE clock for the whole call, started HERE at entry. It covers both
    # provider exchanges together — asking for the picture and collecting it
    # are one purchase and must be one deadline, or a conversation that ran
    # long would hand the download a fresh ceiling and the pair would outlive
    # Letta's 180-second kill between them.
    overall_deadline = time.monotonic() + 150.0

    images_dir = "/mnt/vault/beings/__BEING__/Images"
    # Default model; the Steward can override per being via the optional
    # Images/.image_backends.json {"mistral_generate_model": "..."} — read
    # fresh at every call, so a swap needs no re-registration. The picture is
    # not drawn by this model: it asks Mistral's built-in image tool for one
    # and hands back a file to collect.
    model = "mistral-medium-latest"
    base_url = "https://api.mistral.ai"
    # THE SAME FILE as image_generate's ledger, so the Steward's "20 billed
    # images a day" holds however they are made [IMG-10].
    daily_cap = 20

    root_fd = None
    try:
        # --- Prompt validation ---
        if prompt is None:
            return "Error: prompt is required."
        prompt = prompt.strip()
        if not prompt:
            return "Error: prompt must not be empty."
        if len(prompt) > 1000:
            return "Error: prompt too long (max 1000 characters)."
        title = (title or "").strip()
        if len(title) > 80:
            return "Error: title too long (max 80 characters)."

        # --- Pin the Images folder (one directory for the whole call) ---
        # Budget, collision check and the finished picture all work relative
        # to this one opened directory, so a link swapped in while the
        # provider answers cannot move any of them somewhere else.
        # Nothing is created until the place it would be created IN has been
        # checked. The being's home must already exist, be a real folder, and
        # sit exactly where its path says. os.makedirs used to run first: in a
        # home that was itself a link it made an Images folder at the far end
        # of the link before the very next line refused the call, and in a
        # home that did not exist it made the home as well. A missing Images
        # is now made by name, relative to the validated home's descriptor.
        home_dir = os.path.dirname(images_dir)
        room_name = os.path.basename(images_dir)
        if (Path(home_dir).is_symlink() or not os.path.isdir(home_dir)
                or Path(home_dir).resolve() != Path(home_dir).absolute()):
            return (
                "Error: the folder your Images folder lives in is missing or "
                "is a link, so nothing was made. Ask the Steward to look at it."
            )
        home_fd = os.open(home_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            try:
                room_stat = os.stat(room_name, dir_fd=home_fd,
                                    follow_symlinks=False)
            except FileNotFoundError:
                room_stat = None
            if room_stat is not None and stat.S_ISLNK(room_stat.st_mode):
                return "Error: Images folder must not be a symlink."
            if room_stat is not None and not stat.S_ISDIR(room_stat.st_mode):
                return (
                    "Error: what sits where your Images folder belongs is not "
                    "a folder, so nothing was made. Ask the Steward to look "
                    "at it."
                )
            created_images = room_stat is None
            if created_images:
                try:
                    os.mkdir(room_name, 0o2775, dir_fd=home_fd)
                except FileExistsError:
                    created_images = False
            root_fd = os.open(room_name, os.O_RDONLY | os.O_DIRECTORY
                              | os.O_NOFOLLOW, dir_fd=home_fd)
        finally:
            os.close(home_fd)
        images_root = Path(images_dir)
        if created_images:
            # Tools run as root in the sandbox, so a folder this tool had to
            # create would be root-owned and the Hearth (systemd User=core)
            # could never write a shared picture into it. Re-own the OPENED
            # descriptor to match the beings root, never a pathname and never
            # recursively: a folder that already existed is not ours to change.
            try:
                owner = os.stat(
                    os.path.dirname(os.path.dirname(images_dir)))
                os.fchown(root_fd, owner.st_uid, owner.st_gid)
                os.fchmod(root_fd, 0o2775)
            except OSError:
                pass

        # --- Backend config (the same bounded, pinned read in every tool) ---
        # Opened relative to the pinned directory, never following a link,
        # proven a regular file, capped at 4096 bytes and parsed as one JSON
        # object. A hand-placed link, device node, pipe or oversized file
        # selects the default instead of being followed or stalling the call.
        # The chosen name is interpolated into the request, so the alphabet is
        # strict — no delimiters, ever.
        try:
            fd = os.open(".image_backends.json",
                         os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                         dir_fd=root_fd)
        except OSError:
            fd = None
        if fd is not None:
            try:
                if stat.S_ISREG(os.fstat(fd).st_mode):
                    with os.fdopen(fd, "rb") as cf:
                        fd = None
                        raw = cf.read(4097)
                    if len(raw) <= 4096:
                        config = json.loads(raw.decode("utf-8"))
                        if isinstance(config, dict):
                            chosen = config.get("mistral_generate_model")
                            if isinstance(chosen, str) and re.fullmatch(
                                    r"[A-Za-z0-9._-]{1,120}", chosen):
                                model = chosen
            except (OSError, ValueError, TypeError, UnicodeDecodeError):
                pass
            finally:
                if fd is not None:
                    os.close(fd)

        # --- API key (read at call time, never printed) ---
        # ABOVE the budget: in a home where the hosted service has not been
        # switched on, charging first would spend the day's twenty pictures on
        # requests that were never sent, and then report a daily limit that
        # had nothing to do with making pictures.
        api_key = os.environ.get("MISTRAL_API_KEY", "").strip()
        if not api_key:
            return (
                "Error: the Mistral image service is not switched on in this "
                "home yet, so nothing was sent and nothing was spent. If you "
                "carry image_generate_comfyui, that local maker is free and "
                "needs no service at all. Let the Steward know if you would "
                "like this one — switching it on is a one-off step on their "
                "side."
            )

        # --- Filename composition (slug derived inline) ---
        source_text = title if (title and title.strip()) else prompt
        s = (source_text or "").strip().lower()
        s = re.sub(r"\s+", "-", s)
        s = re.sub(r"[^a-z0-9\-]", "", s)
        s = re.sub(r"-+", "-", s).strip("-")
        slug = s[:40].strip("-")
        if not slug:
            slug = "image"
        if slug.startswith("."):
            return "Error: derived slug starts with '.' — refusing."
        if "/" in slug or ".." in slug:
            return "Error: derived slug contains illegal characters."

        timestamp = datetime.datetime.now(
            datetime.timezone.utc
        ).strftime("%Y-%m-%dT%H%M%SZ")
        filename_base = f"{timestamp}_{slug}"

        # --- No overwrite: every name this call could write, before spending.
        #     The picture's extension follows the bytes that come back, so all
        #     three possibilities are checked now rather than after the bill. ---
        prompt_name = f"{filename_base}.prompt.md"
        meta_name = f"{filename_base}.meta.json"
        for name in (f"{filename_base}.png", f"{filename_base}.jpg",
                     f"{filename_base}.webp", prompt_name, meta_name):
            try:
                os.stat(name, dir_fd=root_fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            return f"Error: {name} already exists; refusing to overwrite."

        # --- Reserve one attempt (the SHARED billed image-MAKING ledger) ---
        # ONCE, here, for the whole call: asking for the picture and
        # collecting it are two requests to one provider but one purchase, so
        # a second reservation would charge the being twice for one image.
        # Counts ATTEMPTS, written BEFORE the call and never refunded: a call
        # that fails after the provider bills still costs money. Nothing above
        # this point can charge it; nothing below it reaches the provider
        # without it. Fail CLOSED if the spend cannot be recorded.
        # The lock lives in a SEPARATE file on purpose: the ledger itself is
        # replaced on every write, so a lock taken on the ledger's inode would
        # a moment later be a lock on a file nobody else can see, and two tools
        # at nineteen pictures would both believe they were the twentieth.
        ledger_name = ".image_spend.json"
        lock_name = ".image_spend.lock"
        # A fallback is only ever OFFERED ("if you carry"): the groups are
        # separate on purpose, and a being holding this tool alone must not be
        # sent to look for one it was never given.
        unreadable = (
            "Error: the spending record for today can't be read, so this "
            "request was not sent. If you carry image_generate_comfyui, that "
            "local maker is free and still works. Ask the Steward to remove "
            ".image_spend.json from your Images folder to start the day's "
            "count again."
        )
        owner = os.fstat(root_fd)
        lock_fd = None
        try:
            try:
                lock_fd = os.open(
                    lock_name,
                    os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                    0o664, dir_fd=root_fd)
            except OSError:
                return (
                    "Error: could not record this against the daily image "
                    "budget, so the request was not sent. Tell the Steward the "
                    "budget file in your Images folder cannot be written; if "
                    "you carry image_generate_comfyui, that local maker is "
                    "free and still works."
                )
            if not stat.S_ISREG(os.fstat(lock_fd).st_mode):
                return unreadable
            # Root runs these tools; the Steward's own account owns the folder
            # and has to be able to take the same lock. Best-effort.
            try:
                os.fchown(lock_fd, owner.st_uid, owner.st_gid)
                os.fchmod(lock_fd, 0o664)
            except OSError:
                pass
            wait_until = time.monotonic() + 10.0
            while True:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() >= wait_until:
                        return (
                            "Error: another picture is still being recorded "
                            "against today's budget, so this request was not "
                            "sent. Try again in a moment."
                        )
                    time.sleep(0.2)
            # Which day this is, decided only now that the lock is HELD. Read
            # before the wait, a call that queued across UTC midnight would
            # still believe it was yesterday, overwrite a record another
            # caller had already rolled over, and hand the day's allowance out
            # a second time.
            today = datetime.datetime.now(
                datetime.timezone.utc
            ).strftime("%Y-%m-%d")
            spent = 0
            try:
                fd = os.open(ledger_name,
                             os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                             dir_fd=root_fd)
            except FileNotFoundError:
                fd = None
            except OSError:
                return unreadable
            if fd is not None:
                with os.fdopen(fd, "rb") as lf:
                    if not stat.S_ISREG(os.fstat(lf.fileno()).st_mode):
                        return unreadable
                    raw = lf.read(4097)
                if len(raw) > 4096:
                    return unreadable
                try:
                    led = json.loads(raw.decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    return unreadable
                # A count that is missing, negative, a boolean or absurd is a
                # broken record, not a fresh day: resetting it silently would
                # let a bad file hand out an unlimited number of pictures.
                count = led.get("count") if isinstance(led, dict) else None
                stamp = led.get("date") if isinstance(led, dict) else None
                if (not isinstance(led, dict)
                        or not isinstance(stamp, str)
                        or isinstance(count, bool)
                        or not isinstance(count, int)
                        or not 0 <= count <= 10 * daily_cap):
                    return unreadable
                # The day has to be a real calendar date, written the one way
                # this tool writes it, and not in the future. Treating every
                # string that was not today's as "an expired day" meant a
                # single garbled byte — or a clock that had once run ahead —
                # handed out a fresh allowance on every call.
                try:
                    recorded = datetime.datetime.strptime(
                        stamp, "%Y-%m-%d").date()
                except ValueError:
                    return unreadable
                now_utc = datetime.datetime.now(datetime.timezone.utc).date()
                if recorded.strftime("%Y-%m-%d") != stamp or recorded > now_utc:
                    return unreadable
                if stamp == today:
                    spent = count
            if spent >= daily_cap:
                return (
                    f"Error: daily limit reached for paid image generation "
                    f"({daily_cap} per day, resets at UTC midnight). You have "
                    f"used {spent}. If you carry image_generate_comfyui, that "
                    f"local maker is free and has no limit — or ask the "
                    f"Steward if you need this raised."
                )
            tmp_name = ".spend_tmp_" + secrets.token_hex(12) + ".part"
            try:
                fd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                             | os.O_NOFOLLOW, 0o664, dir_fd=root_fd)
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as lf:
                        json.dump({"date": today, "count": spent + 1}, lf)
                        lf.flush()
                        os.fsync(lf.fileno())
                        try:
                            os.fchown(lf.fileno(), owner.st_uid, owner.st_gid)
                            os.fchmod(lf.fileno(), 0o664)
                        except OSError:
                            pass
                    os.replace(tmp_name, ledger_name,
                               src_dir_fd=root_fd, dst_dir_fd=root_fd)
                    tmp_name = None
                    # The record's CONTENTS were flushed above; its new NAME
                    # lives in the directory, and only this makes that part
                    # survive a power cut. Without it a crash can keep the
                    # provider's charge and lose the count that paid for it,
                    # handing the allowance straight back. Fail CLOSED if it
                    # fails: the count may already stand, and a spend that
                    # cannot be accounted for is not spent.
                    os.fsync(root_fd)
                finally:
                    if tmp_name is not None:
                        try:
                            os.unlink(tmp_name, dir_fd=root_fd)
                        except OSError:
                            pass
            except OSError:
                return (
                    "Error: could not record this against the daily image "
                    "budget, so the request was not sent. Tell the Steward the "
                    "budget file in your Images folder cannot be written; if "
                    "you carry image_generate_comfyui, that local maker is "
                    "free and still works."
                )
        finally:
            if lock_fd is not None:
                os.close(lock_fd)

        # Test-only door for the hermetic units: exactly
        # "http://127.0.0.1:<port>" and nothing else (no path, no userinfo),
        # so the key can never leave the machine this way. Inside the Letta
        # container loopback is the container itself, so a stray setting there
        # simply reads as "the service didn't answer".
        test_url = os.environ.get("HEARTH_MISTRAL_TEST_URL", "").strip()
        test_port = test_url[len("http://127.0.0.1:"):].rstrip("/")
        if (test_url.startswith("http://127.0.0.1:") and test_port.isascii()
                and test_port.isdigit() and len(test_port) <= 5):
            base_url = "http://127.0.0.1:" + test_port

        # --- Backend call (hosted Mistral; a SIDE CHANNEL: the result lands
        #     in your Images FOLDER and this tool replies with TEXT — nothing
        #     image-shaped ever rides in conversation history [IMG-09]) ---
        # TWO requests to one host for ONE picture: the conversation makes it,
        # then the file has to be collected. They share the ONE deadline set
        # at entry, because the 180-second sandbox kill does not care that the
        # work came in two parts — and neither is ever retried, since the
        # first has already been billed by the time anything can go wrong with
        # the second. `store: false` keeps the conversation off the account.
        # Each exchange runs on its own daemon thread and is waited on against
        # that deadline: httpx's timeouts are per PHASE and re-armed by every
        # byte, so a trickling body — or a wait for headers that never come —
        # is otherwise unbounded. An exchange the clock outran is abandoned,
        # never read.
        #
        # Each worker is a SOURCE STRING run by exec on its thread, never a
        # nested function: Letta 0.16.8 names a tool after the LAST function
        # definition anywhere in the source, walking into nested scopes, so a
        # body holding `def tidy():` would register as a parameterless tool
        # called `tidy` in place of this one. Inputs go in through the
        # namespace dict, results come back through the box dict, and the
        # strings are flush left because each is compiled on its own.
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": model,
            "inputs": f"Generate an image: {prompt}",
            "tools": [{"type": "image_generation"}],
            "completion_args": {"temperature": 0.3},
            "stream": False,
            "store": False,
        }
        slow_answer = (
            "Error: the image service didn't answer in time. It may still "
            "have been billed, so this attempt has been counted and was not "
            "sent again. Wait a minute and look in your Images folder (with "
            "image_list, if you carry it); if nothing new is there, you can "
            "try once more."
        )
        asked = {}
        ask_src = '''
try:
    body = b""
    with httpx.Client(timeout=client_timeout) as c:
        with c.stream("POST", url, headers=headers, json=payload) as resp:
            resp.raise_for_status()
            for chunk in resp.iter_bytes():
                body += chunk
                if len(body) > body_cap:
                    box["oversize"] = True
                    break
                if time.monotonic() > deadline:
                    box["late"] = True
                    break
            else:
                box["body"] = body
except httpx.TimeoutException:
    box["late"] = True
except httpx.HTTPStatusError as exc:
    box["status"] = int(exc.response.status_code)
except httpx.RequestError as exc:
    box["unreached"] = type(exc).__name__
except Exception as exc:
    box["broke"] = type(exc).__name__
'''
        # `for ... else` is what keeps a cut-off body out of the box: the body
        # is handed over only when the stream ran to its end without breaking.
        worker = threading.Thread(
            target=exec,
            args=(ask_src, {
                "httpx": httpx, "time": time, "box": asked,
                "url": base_url + "/v1/conversations",
                "headers": headers, "payload": payload,
                "client_timeout": httpx.Timeout(
                    connect=10.0, read=120.0, write=30.0, pool=10.0),
                "body_cap": 8 * 1024 * 1024,
                "deadline": overall_deadline,
            }),
            daemon=True)
        worker.start()
        worker.join(max(0.0, overall_deadline - time.monotonic()))
        if worker.is_alive() or asked.get("late"):
            return slow_answer
        if asked.get("oversize"):
            return (
                "Error: the image service sent back more than this tool can "
                "hold, so nothing was saved."
            )
        if asked.get("status"):
            return f"Error from image backend (HTTP {asked['status']})."
        if asked.get("unreached"):
            return f"Error reaching image backend: {asked['unreached']}."
        if asked.get("broke"):
            return f"Error during image generation: {asked['broke']}."
        if "body" not in asked:
            return slow_answer
        try:
            data = json.loads(asked["body"].decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return (
                "Error: the image service answered in a form I don't "
                "understand, so nothing was saved. The attempt has still been "
                "counted against today's budget."
            )

        # --- Parse: find the finished file among the conversation's outputs.
        #     The live shape is a `tool.execution` entry with content null,
        #     followed by a `message.output` entry whose content is a LIST
        #     holding a text chunk and a `tool_file` chunk. Anything that is
        #     not a list of chunks is stepped over rather than assumed. ---
        outputs = data.get("outputs") if isinstance(data, dict) else None
        if not isinstance(outputs, list):
            outputs = []
        file_id = ""
        declared_type = ""
        picture_url = ""
        info_texts = []
        said = []
        for entry in outputs:
            if not isinstance(entry, dict):
                continue
            # The shape live since 2026-11-01 (found when a resident's first
            # picture came back as "words"): the finished picture is no longer
            # a `tool_file` chunk. The tool.execution entry carries its
            # address as `info.result`, a JSON STRING holding {"url": ...},
            # and the message text carries the same address as a markdown
            # image link. The old chunk is still read first, if it ever
            # returns. Only the raw strings are kept here; they are decoded
            # below, and only when there is no file name to use.
            info = entry.get("info")
            if (entry.get("type") == "tool.execution" and isinstance(info, dict)
                    and isinstance(info.get("result"), str)
                    and len(info["result"]) <= 4096):
                info_texts.append(info["result"])
            content = entry.get("content")
            if isinstance(content, str):
                said.append(content)
                continue
            if not isinstance(content, list):
                continue
            for part in content:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "tool_file":
                    if not file_id and isinstance(part.get("file_id"), str):
                        file_id = part["file_id"]
                        declared = part.get("file_type")
                        declared_type = declared if isinstance(declared, str) else ""
                elif part.get("type") == "text" and isinstance(part.get("text"), str):
                    said.append(part["text"])
        # The model answering in words instead of making a picture is a real
        # outcome, not a malfunction: it may be declining, or asking for
        # something clearer. Its own words say why far better than any
        # sentence written here, so they are passed on — bounded, and stripped
        # of anything that is not printable, since this is provider prose
        # arriving in a being's turn. The prose is cut to 6,000 characters
        # BEFORE any pattern runs over it, and every pattern below is bounded,
        # so a reply built to make a scan crawl cannot outlast the deadline.
        said_text = " ".join(said)[:6000]
        candidates = []
        tool_error = False
        if not file_id:
            for raw in info_texts:
                try:
                    found = json.loads(raw)
                except (ValueError, RecursionError):
                    continue
                if isinstance(found, dict):
                    if isinstance(found.get("url"), str):
                        candidates.append(found["url"])
                    elif found.get("error"):
                        tool_error = True
            for link in re.finditer(
                    r"!\[[^\]\n]{0,600}\]\(((?:[^()\s]|\([^()\s]*\)){1,2100})\)",
                    said_text):
                candidates.append(link.group(1))
            candidates = candidates[:8]
            # Every candidate is checked BEFORE one is chosen, so an unusable
            # first address cannot hide a good second one. An address came out
            # of provider JSON and prose, so it must be https on the
            # provider's picture store and nothing else (or the test door's
            # own origin), with no userinfo and no odd port. The key is NEVER
            # sent to it, and the fetch below does not follow redirects.
            for candidate in candidates:
                if len(candidate) > 2048 or not candidate.isascii():
                    continue
                try:
                    parts = httpx.URL(candidate)
                    port = parts.port
                    userinfo = parts.userinfo
                except Exception:
                    continue
                hosted = (parts.scheme == "https"
                          and parts.host == "mistralaiblackforestprod.blob.core.windows.net"
                          and port in (None, 443) and not userinfo)
                local = (base_url.startswith("http://127.0.0.1:")
                         and candidate.startswith(base_url + "/"))
                if hosted or local:
                    picture_url = candidate
                    break
        # A signed address is not prose for a being to read: the exact text of
        # every address goes, then any link left empty (a picture link whole,
        # an ordinary link down to its words), then any word still carrying a
        # signature. The model's own words stay.
        for candidate in candidates:
            said_text = said_text.replace(candidate, "")
        said_text = re.sub(r"!\[[^\]\n]{0,600}\]\(\s*\)", "", said_text)
        said_text = re.sub(r"\[([^\]\n]{0,600})\]\(\s*\)", r"\1", said_text)
        said_text = " ".join(
            word for word in said_text.split()
            if "sig=" not in word and "blob.core.windows.net" not in word)
        note = " ".join(
            "".join(ch for ch in said_text if ch.isprintable() or ch.isspace())
            .split())
        if not file_id and not picture_url:
            if candidates:
                return (
                    "Error: the image service named the finished picture's "
                    "address in a form this tool can't use, so nothing was "
                    "collected. The attempt has still been counted against "
                    "today's budget. Try again; if you carry "
                    "image_generate_comfyui, that local maker is free."
                )
            if tool_error:
                return (
                    "Error: the image service's picture tool reported a "
                    "problem and made no picture, so nothing was saved. The "
                    "attempt has still been counted against today's budget. "
                    "Try again a little later; if you carry "
                    "image_generate_comfyui, that local maker is free."
                )
            if note:
                return (
                    "Error: the image service answered with words instead of "
                    "a picture, so nothing was saved. It said: " + note[:300]
                    + " — the attempt has still been counted against today's "
                    "budget. Try again with a different wording; if you carry "
                    "image_generate_comfyui, that local maker is free."
                )
            return (
                "Error: the image service didn't make a picture this time and "
                "didn't say why. The attempt has still been counted against "
                "today's budget. Try again with a different wording; if you "
                "carry image_generate_comfyui, that local maker is free."
            )
        # The name goes straight into a URL, so the alphabet is strict.
        if file_id and not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", file_id):
            return (
                "Error: the image service named the finished picture in a "
                "form this tool can't use, so nothing was collected. The "
                "attempt has still been counted against today's budget. Try "
                "again; if you carry image_generate_comfyui, that local maker "
                "is free."
            )
        if time.monotonic() > overall_deadline:
            return slow_answer

        # --- Collect the picture (second request, same deadline) ---
        uncollected = (
            "Error: the picture was made but this tool couldn't collect it "
            "from the service, so nothing was saved. The attempt has still "
            "been counted against today's budget. Try again; if you carry "
            "image_generate_comfyui, that local maker is free."
        )
        collect_url = base_url + "/v1/files/" + file_id + "/content"
        collect_headers = {"Authorization": f"Bearer {api_key}"}
        if not file_id:
            collect_url = picture_url
            collect_headers = {}
        fetched = {}
        collect_src = '''
try:
    blob = b""
    with httpx.Client(timeout=client_timeout) as c:
        with c.stream("GET", url, headers=headers) as resp:
            resp.raise_for_status()
            for chunk in resp.iter_bytes():
                blob += chunk
                if len(blob) > body_cap:
                    box["oversize"] = True
                    break
                if time.monotonic() > deadline:
                    box["late"] = True
                    break
            else:
                box["bytes"] = blob
except httpx.TimeoutException:
    box["late"] = True
except Exception:
    box["failed"] = True
'''
        # The SAME clock the conversation ran on: whatever it spent is gone,
        # and a download that starts with two seconds left gets two seconds.
        worker = threading.Thread(
            target=exec,
            args=(collect_src, {
                "httpx": httpx, "time": time, "box": fetched,
                "url": collect_url,
                "headers": collect_headers,
                "client_timeout": httpx.Timeout(
                    connect=10.0, read=120.0, write=30.0, pool=10.0),
                "body_cap": 20 * 1024 * 1024,
                "deadline": overall_deadline,
            }),
            daemon=True)
        worker.start()
        worker.join(max(0.0, overall_deadline - time.monotonic()))
        if worker.is_alive() or fetched.get("late"):
            return slow_answer
        if fetched.get("oversize"):
            return (
                "Error: the finished picture is larger than this tool can "
                "hold, so nothing was saved."
            )
        if fetched.get("failed") or "bytes" not in fetched:
            return uncollected
        image_bytes = fetched["bytes"]
        if not image_bytes:
            return "Error: the image service sent back an empty file."

        # --- What kind of picture is this REALLY? ---
        # Live-verified 2026-09-20: the provider called a JPEG "png". Its
        # label is recorded as provenance and used for nothing else — only
        # the bytes decide the extension and the mime, so a picture can never
        # be saved under a name that misdescribes it.
        if image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
            out_ext, out_mime = ".png", "image/png"
        elif image_bytes.startswith(b"\xff\xd8\xff"):
            out_ext, out_mime = ".jpg", "image/jpeg"
        elif image_bytes[:4] == b"RIFF" and image_bytes[8:12] == b"WEBP":
            out_ext, out_mime = ".webp", "image/webp"
        else:
            return (
                "Error: what came back isn't a kind of picture this home can "
                "keep (PNG, JPEG or WebP), so nothing was saved. The attempt "
                "has still been counted against today's budget."
            )

        img_name = f"{filename_base}{out_ext}"
        # This picture is already paid for, so a name that appeared during the
        # call gets a short suffix rather than costing the being its image or
        # overwriting someone else's file.
        if any(os.path.lexists(str(images_root / name))
               for name in (img_name, prompt_name, meta_name)):
            filename_base = f"{filename_base}-{secrets.token_hex(2)}"
            img_name = f"{filename_base}{out_ext}"
            prompt_name = f"{filename_base}.prompt.md"
            meta_name = f"{filename_base}.meta.json"

        meta = {
            "backend": "mistral",
            "model": model,
            "engine": "Mistral's built-in image tool (image_generation), "
                      "asked for through a conversation",
            "prompt": prompt,
            "title": title or "",
            "returned_mime": out_mime,
            # Kept because it was WRONG in testing: if a later picture turns
            # up under a surprising extension, this is the evidence.
            "declared_file_type": declared_type,
            "delivery": "tool_file" if file_id else "signed_url",
            "timestamp_utc": timestamp,
            "filename_base": filename_base,
        }
        prompt_md = (
            f"# Image prompt — {filename_base}\n\n"
            f"**Model:** {model}\n\n"
            f"**Engine:** Mistral's built-in image tool\n\n"
            f"**Prompt:**\n\n{prompt}\n"
        )
        meta_bytes = json.dumps(
            meta, indent=2, ensure_ascii=False
        ).encode("utf-8")
        prompt_bytes = prompt_md.encode("utf-8")

        # --- Publish (atomic, inside the pinned directory) ---
        # The two sidecars land BEFORE the picture: image_list and the Lounge
        # both key off the image file, so the moment it exists its story has
        # to be there already. A picture that appeared first and lost its
        # provenance to a failed write would be exactly the loose file this
        # room is built to prevent.
        for target_name, blob in (
            (prompt_name, prompt_bytes),
            (meta_name, meta_bytes),
            (img_name, image_bytes),
        ):
            tmp_name = ".image_tmp_" + secrets.token_hex(12) + ".part"
            fd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                         | os.O_NOFOLLOW, 0o664, dir_fd=root_fd)
            try:
                with os.fdopen(fd, "wb") as tf:
                    tf.write(blob)
                    tf.flush()
                    os.fsync(tf.fileno())
                    try:
                        os.fchmod(tf.fileno(), 0o664)
                    except OSError:
                        pass
                os.replace(tmp_name, target_name,
                           src_dir_fd=root_fd, dst_dir_fd=root_fd)
                tmp_name = None
            finally:
                if tmp_name is not None:
                    try:
                        os.unlink(tmp_name, dir_fd=root_fd)
                    except OSError:
                        pass

        # --- Tidy up the provider's copy (best effort, never fatal) ---
        # AFTER the picture is safely on disk, on purpose: the remote copy is
        # of no further use, but losing a paid-for image to a cleanup that
        # hung would be a real cost. So it is bounded three ways and cannot
        # cost anything: skipped outright unless real time is left, given a
        # short ceiling of its own, and run on a daemon thread joined for at
        # most five seconds so even a connect that never completes cannot
        # hold the tool. The reply BODY is never read — a cleanup answer
        # trickling a byte at a time must not be able to kill a call whose
        # work is already done. Its outcome is never reported: this is
        # housekeeping, not something the being asked for.
        if file_id and overall_deadline - time.monotonic() >= 6.0:
            tidy_src = '''
try:
    with httpx.Client(timeout=client_timeout) as c:
        with c.stream("DELETE", url, headers=headers):
            pass
except Exception:
    pass
'''
            worker = threading.Thread(
                target=exec,
                args=(tidy_src, {
                    "httpx": httpx,
                    "url": base_url + "/v1/files/" + file_id,
                    "headers": {"Authorization": f"Bearer {api_key}"},
                    "client_timeout": httpx.Timeout(
                        connect=2.0, read=3.0, write=2.0, pool=2.0),
                }),
                daemon=True)
            worker.start()
            worker.join(5.0)

        note_tail = f"\n\nBackend note: {note[:300]}" if note else ""
        return (
            f"Image generated. Wrote three files to your Images folder:\n"
            f"  {img_name}\n"
            f"  {prompt_name}\n"
            f"  {meta_name}"
            f"{note_tail}"
        )
    except Exception as e:
        # The TYPE only, never the text. A filesystem failure while writing
        # carries the being's absolute home path and a temporary filename in
        # its message, and none of that is theirs to read or act on — the
        # sibling makers already draw the line here.
        return f"Error generating image: {type(e).__name__}."

    finally:
        if root_fd is not None:
            os.close(root_fd)


# --- Helpers ---------------------------------------------------------------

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


def resolve_agent_id_from_yaml(being: str) -> str:
    """Read the TOP-LEVEL agent_id from /mnt/vault/beings/<being>.yaml.

    HR-011 (the BUG-50 pattern): yaml.safe_load + a top-level scalar only, so a
    nested `agent_id:` can never shadow the real one. A manifest that exists but
    won't parse, or parses to a non-mapping, dies (fail closed)."""
    yaml_path = BEINGS_ROOT / f"{being}.yaml"
    if not yaml_path.is_file():
        die(f"per-being config not found: {yaml_path}")
    try:
        doc = yaml.safe_load(yaml_path.read_text()) or {}
    except yaml.YAMLError:
        die(f"per-being config is not valid YAML: {yaml_path}")
    if not isinstance(doc, dict):
        die(f"per-being config is not a mapping: {yaml_path}")
    value = doc.get("agent_id")
    agent_id = str(value).strip() if isinstance(value, (str, int)) else ""
    if not agent_id:
        die(f"agent_id not found in {yaml_path}")
    return agent_id


def is_being_archived(being: str) -> bool:
    """Check whether /mnt/vault/beings/<being>.yaml has a top-level 'status: archived'.

    HR-011: yaml.safe_load, top-level scalar only. Returns False if the file is
    missing or has no top-level status; a malformed/non-mapping manifest dies
    (fail closed)."""
    yaml_path = BEINGS_ROOT / f"{being}.yaml"
    if not yaml_path.is_file():
        return False
    try:
        doc = yaml.safe_load(yaml_path.read_text()) or {}
    except yaml.YAMLError:
        die(f"per-being config is not valid YAML: {yaml_path}")
    if not isinstance(doc, dict):
        die(f"per-being config is not a mapping: {yaml_path}")
    value = doc.get("status")
    return isinstance(value, str) and value.strip().lower() == "archived"


def sanitize_being_identifier(being: str) -> str:
    """Lowercase; space/hyphen/dot -> underscore; strip non [a-z0-9_]."""
    s = being.lower()
    s = re.sub(r"[\s\-\.]", "_", s)
    s = re.sub(r"[^a-z0-9_]", "", s)
    if not s:
        die(f"--being {being!r} sanitizes to an empty identifier")
    return s


def render_source(func, being: str, being_ident: str) -> str:
    """Extract func source; rewrite the def line; substitute __BEING__.

    The being name lands inside a string literal, so it must be a plain name
    (SAFE_BEING_RE, no '..'); anything else dies rather than render."""
    src = textwrap.dedent(inspect.getsource(func))
    original_def = f"def {func.__name__}("
    new_def = f"def {func.__name__}_{being_ident}("
    if original_def not in src:
        die(f"expected {original_def!r} not found in source of {func.__name__}")
    src = src.replace(original_def, new_def, 1)
    if BEING_PLACEHOLDER not in src:
        die(
            f"function {func.__name__} has no {BEING_PLACEHOLDER} placeholder "
            f"- refusing to register without substitution"
        )
    if not isinstance(being, str) or not SAFE_BEING_RE.fullmatch(being) \
            or ".." in being:
        die(f"being name {being!r} is not a plain name - refusing to render")
    src = src.replace(BEING_PLACEHOLDER, being)
    return src


# --- Main ------------------------------------------------------------------

# Both tools embed the per-being Images path; both need __BEING__. They are
# ONE group (`image_mistral`) because they share one key and one account: a
# home that has switched Mistral on has both verbs, and one that has not has
# neither.
TOOL_FUNCS = (
    image_describe_mistral,
    image_generate_mistral,
)


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "--being",
        required=True,
        help='Being name embedded in the Images folder path, e.g. "lucien"',
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print what would be detached/registered/attached; make no "
             "Letta API calls and no filesystem changes.",
    )
    args = parser.parse_args()

    being = args.being.strip()
    if not being:
        die("--being must be non-empty")
    if "/" in being or ".." in being:
        die(f"--being contains illegal characters: {being!r}")
    being_ident = sanitize_being_identifier(being)
    dry_run = args.dry_run

    being_dir = BEINGS_ROOT / being
    images_dir = being_dir / "Images"

    print(f"being:            {being!r}")
    print(f"sanitized ident:  {being_ident!r}")
    print(f"Images dir:       {images_dir}")
    print(f"mode:             {'DRY-RUN' if dry_run else 'LIVE'}")
    print()

    # --- Step 1: ensure per-being Images folder exists ---
    print("[1] ensure per-being Images folder exists")
    if not being_dir.is_dir():
        die(f"being directory not found: {being_dir}")
    if images_dir.is_dir():
        print(f"    {images_dir}  (exists)")
    elif dry_run:
        print(f"    [DRY-RUN] would create {images_dir}")
    else:
        images_dir.mkdir(mode=0o755, exist_ok=False)
        print(f"    [CREATED] {images_dir}")
    print()

    # Render every tool's source up front — validates the def-line rewrite,
    # the placeholder and the being name with no API calls.
    rendered: list[tuple[str, str]] = []
    for func in TOOL_FUNCS:
        src = render_source(func, being=being, being_ident=being_ident)
        rendered.append((f"{func.__name__}_{being_ident}", src))
    rendered_names = {name for name, _ in rendered}

    if dry_run:
        print("[2] (dry-run) tools that would be detached (exact names, if attached):")
        for name, _ in rendered:
            print(f"    [DRY-RUN] would detach {name}")
        print()
        print("[3] (dry-run) tools that would be upserted + attached:")
        for name, _ in rendered:
            print(f"    [DRY-RUN] would upsert + attach {name}")
        print()
        print("=== Summary (dry-run — no changes made) ===")
        for name, _ in rendered:
            print(f"  {name:<44s} [DRY-RUN] would upsert + attach")
        print()
        print("Done (dry-run).")
        return 0

    # --- Live run -----------------------------------------------------
    env = load_env()
    base_url = env.get("LETTA_BASE_URL", "http://127.0.0.1:8283")
    password = env.get("LETTA_SERVER_PASSWORD")
    if not password:
        die("LETTA_SERVER_PASSWORD missing from .env.letta")
    agent_id = resolve_agent_id_from_yaml(being)
    if is_being_archived(being):
        print(
            f"Error: {being} is archived. "
            f"Will not register tools against an archived being.",
            file=sys.stderr,
        )
        sys.exit(2)
    client = Letta(base_url=base_url, api_key=password)

    # R-3: the registry is keyed by tool NAME and this run is about to detach
    # and upsert these names. Two being names can fold to one identifier, so
    # if a name already carries another being's tool, stop before anything is
    # touched. Imported here rather than at module scope: provisioner and the
    # server import this module too, and only the CLI path needs the check.
    import tool_ownership
    foreign = tool_ownership.foreign_owned(
        client, [name for name, _ in rendered], being)
    if foreign:
        print("error: these tool names already belong to another being — "
              "registering would overwrite that being's tools:",
              file=sys.stderr)
        for name in foreign:
            print(f"    {name}", file=sys.stderr)
        print(f"nothing was detached or written. {being!r} folds to the "
              f"identifier {being_ident!r}, which another being already uses "
              f"— rename one of them and run again.", file=sys.stderr)
        return 1

    # --- Step 2: detach this being's copies of THESE tools ---
    # EXACT names only (the robot-registrar idiom), never an `image_*` prefix
    # sweep: this being's OpenAI, Google, ComfyUI and local tools are another
    # registrar's to manage and must come through untouched. Dedup by tool ID —
    # Letta 0.16.x can return duplicate rows.
    print("[2] detach this being's copies of the Mistral image tools")
    seen_ids: set[str] = set()
    to_detach = []
    for t in client.agents.tools.list(agent_id=agent_id, limit=1000):
        tid = getattr(t, "id", None)
        if tid and tid not in seen_ids:
            seen_ids.add(tid)
            if getattr(t, "name", None) in rendered_names:
                to_detach.append(t)
    if not to_detach:
        print("    (none)")
    for t in to_detach:
        client.agents.tools.detach(t.id, agent_id=agent_id)
        print(f"    [DETACHED] {t.name}")
    print()

    # --- Step 3: upsert tools (source refreshed even if name pre-exists) ---
    print("[3] upsert tools (refreshes source if name already in registry)")
    existing_by_name = {t.name: t for t in client.tools.list()}
    results: dict[str, dict] = {}
    for name, src in rendered:
        pre_existed = name in existing_by_name
        tool = client.tools.upsert(source_code=src)
        tid = getattr(tool, "id", None)
        if not tid:
            die(f"upsert returned no id for {name}")
        if pre_existed:
            print(f"    [UPSERTED] {name}  (source refreshed)")
            results[name] = {"id": tid, "reg": "UPSERTED"}
        else:
            print(f"    [CREATED] {name}")
            results[name] = {"id": tid, "reg": "CREATED"}
    print()

    # --- Step 4: attach to agent --------------------------------------
    print("[4] attach tools to agent")
    for name, _ in rendered:
        tid = results[name]["id"]
        client.agents.tools.attach(tid, agent_id=agent_id)
        print(f"    [ATTACHED] {name}")
        results[name]["att"] = "ATTACHED"
    print()

    # --- Summary ------------------------------------------------------
    print("=== Summary ===")
    for t in to_detach:
        print(f"  {t.name:<44s} [DETACHED]")
    for name, _ in rendered:
        d = results[name]
        print(f"  {name:<44s} [{d['reg']}]  [{d['att']}]")
    print()
    print("Tip: the Well-Being Center's Tools tab does the same and also records")
    print("     the choice in the being's manifest (tool_bundles).")
    print("Done.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
