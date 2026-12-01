#!/usr/bin/env python3
"""Image generation v0 — register per-being Image tools.

Each being has a private Images folder at
/mnt/vault/beings/<being>/Images/. The being calls image_generate to
produce a .png plus a .prompt.md sidecar and a .meta.json sidecar, and
image_list to search and page through what has been written. Descriptions
are saved text records, with separate focused answers and provenance.

Bundles six tools per being (grouped for attachment as `image` /
`image_paid` / `image_google` — see provisioner.CUSTOM_GROUPS):
  - image_generate_<ident>(prompt, title="", aspect_ratio="1:1")   [paid, OpenAI]
  - image_list_<ident>(query="", limit=20, offset=0)                                           [free]
  - image_describe_<ident>(filename, focus="", overwrite=False)    [free, local VLM]
  - image_generate_comfyui_<ident>(prompt, title="")               [free, local]
  - image_describe_google_<ident>(filename, focus="", overwrite=False)
                                                                   [paid, hosted — IMG-10]
  - image_generate_google_<ident>(prompt, title="", aspect_ratio="1:1",
                                  source_image="")                 [paid, hosted — IMG-10]

And three filing tools, the being's own hand in its picture room — free,
local, no network, and deliberately NOT part of the six above (see
FILE_TOOL_FUNCS below; they are their own optional group, `image_file`):
  - image_caption_<ident>(filename, text)     the being's own words beside a picture
  - image_archive_<ident>(filename)           put a picture away (never deletes)
  - image_restore_<ident>(filename)           bring it back

Every tool is a SIDE CHANNEL: files in the being's Images/ folder in, TEXT
out. No image ever enters conversation history (IMG-09), so a being can use
a hosted backend today and a text-only local model tomorrow.

Modeled on register_lattice_tools.py — detach-first, then upsert, then
attach. Tools are always upserted: the source code is refreshed on the
existing registry entry if a tool of the same name already exists. The
detach step takes exactly the names this run re-attaches, never an
`image_*` pattern, so a sibling registrar's tools and any image group this
module does not put back are left as they are.

API keys are NOT baked into the rendered tool source. The tools read
OPENAI_API_KEY / GEMINI_API_KEY (or GOOGLE_API_KEY) from os.environ at
call time, which the Letta container receives via docker-compose's
env_file: .env.letta passthrough.

Usage:
    .venv/bin/python scripts/register_image_tools.py --being <being-name>
    .venv/bin/python scripts/register_image_tools.py --being <being-name> --dry-run

Safety:
    - Reads agent_id from /mnt/vault/beings/<being>.yaml
    - Refuses to run against a being whose yaml contains 'status: archived'
    - Creates /mnt/vault/beings/<being>/Images/ if it does not exist
      (requires that /mnt/vault/beings/<being>/ already exists)
    - Never deletes tools from the global registry
    - --dry-run makes no Letta API calls and no filesystem changes
    - The API key is never printed by this script or by the rendered
      tool source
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


# --- Tool templates --------------------------------------------------------
# render_source extracts each function via inspect.getsource, rewrites the
# `def NAME(` line to append the sanitized being identifier, and substitutes
# BEING_PLACEHOLDER with the original being string. Each function is fully
# self-contained: all imports inside the body, no module-level dependencies.

def image_generate(
    prompt: str, title: str = "", aspect_ratio: str = "1:1"
) -> str:
    """Generate a single image from a text prompt and save it to your
    Images folder, along with a prompt sidecar and a metadata sidecar.

    The image is created by an external image-generation backend. Three
    files are written together — a .png, a .prompt.md (your prompt
    text), and a .meta.json (backend, model, size, timestamp). The
    filename starts with a UTC timestamp so files sort newest-first.

    This backend costs the Steward money and is capped at 20 billed
    images per day across all paid image-making backends (resetting at
    UTC midnight). For everyday image-making prefer
    image_generate_comfyui, which runs locally, is free, and is uncapped.

    :param prompt: The text prompt describing the image you want.
                   Must be non-empty. Maximum 1000 characters.
    :param title: Optional short title used as the filename slug. If
                  empty, the first 40 characters of the prompt are used.
    :param aspect_ratio: One of "1:1", "16:9", "9:16". Defaults to "1:1".
    """
    import base64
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

    images_dir = "/mnt/vault/beings/__BEING__/Images"
    # A 16:9 label used to ask for 1536x1024, which is 3:2 — a being asking
    # for widescreen quietly got something else. These are the true ratios,
    # accepted live by the current model; the size is recorded in meta.json.
    aspect_to_size = {
        "1:1": "1024x1024",
        "16:9": "1536x864",
        "9:16": "864x1536",
    }
    # gpt-image-1 is switched off by OpenAI on 2026-10-23; gpt-image-2 takes
    # the same request and answers in the same shape. The Steward can override
    # per being via Images/.image_backends.json {"openai_model": "...",
    # "openai_quality": "low|medium|high"} — read fresh at every call, so a
    # swap needs no re-registration.
    model = "gpt-image-2"
    quality = "medium"
    # A count cap, not a dollar cap: a price table would drift silently
    # against the provider's, and a number of pictures a day is something the
    # Steward can actually reason about. image_generate_google spends from
    # this SAME ledger [IMG-10], so the cap is 20 billed images a day TOTAL.
    daily_cap = 20
    # --- Backend swap point ---
    # Letta's tool registrar walks every top-level `def` in the source and
    # registers each as its own tool, so a nested `_call_openai_images`
    # helper cannot be isolated here. The OpenAI HTTP call is inlined in
    # the "--- Backend call ---" block below; a future ComfyUI/other-
    # backend swap replaces that block (and only that block).

    # ONE clock for the whole call, started before anything else is done. The
    # budget lock, the provider and the saving of files all spend from it, and
    # it stops short of the 180-second sandbox kill so that whatever happens
    # there is still time left to SAY what happened.
    overall_deadline = time.monotonic() + 150.0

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

        # --- Aspect ratio validation ---
        if aspect_ratio not in aspect_to_size:
            return (
                f"Error: aspect_ratio must be one of "
                f"{sorted(aspect_to_size.keys())}; got {aspect_ratio!r}."
            )
        size = aspect_to_size[aspect_ratio]

        # --- Pin the Images folder (one directory for the whole call) ---
        # Everything below — budget, collision check, finished picture — works
        # relative to this one opened directory, so a link swapped in while the
        # provider answers cannot move the spend or the files somewhere else.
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
        if created_images:
            # Letta runs tools as root, so a folder this tool had to create
            # would be root-owned and the Hearth (systemd User=core) could
            # never write a shared picture into it. Re-own the OPENED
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
                            chosen = config.get("openai_model")
                            if isinstance(chosen, str) and re.fullmatch(
                                    r"[A-Za-z0-9._-]{1,120}", chosen):
                                model = chosen
                            asked = config.get("openai_quality")
                            if asked in ("low", "medium", "high"):
                                quality = asked
            except (OSError, ValueError, TypeError, UnicodeDecodeError):
                pass
            finally:
                if fd is not None:
                    os.close(fd)

        # --- API key (read at call time, never printed) ---
        # ABOVE the budget: a home whose key has not arrived would otherwise
        # burn the day's twenty attempts on requests that were never sent, and
        # then be told it had reached its limit — a false diagnosis for the
        # being and for the Steward.
        api_key = os.environ.get("OPENAI_API_KEY", "").strip()
        if not api_key:
            # Said the way the hosted Google tools say it. A missing key means
            # this home's container predates the service, not that someone
            # owes a chore — and a variable name is no use to a being.
            return (
                "Error: the paid image service is not switched on in this "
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

        # --- No overwrite: the whole group, and before any spend ---
        # A collision is a local refusal, so it must cost nothing. The two
        # sidecars are checked too: a half-written group would leave a picture
        # with someone else's provenance beside it.
        png_name = f"{filename_base}.png"
        prompt_name = f"{filename_base}.prompt.md"
        meta_name = f"{filename_base}.meta.json"
        for name in (png_name, prompt_name, meta_name):
            try:
                os.stat(name, dir_fd=root_fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            return f"Error: {name} already exists; refusing to overwrite."

        # --- Reserve one attempt (SHARED billed image-MAKING ledger) ---
        # Counts ATTEMPTS, not successes — a call that fails after the provider
        # bills still costs money, so the ledger is written BEFORE the call and
        # is never refunded afterwards. Nothing above this point can charge it;
        # nothing below it reaches the provider without it. Local ComfyUI is
        # free and deliberately unfenced.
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
                # Fail CLOSED, unlike every other guard in this file. If the
                # spend cannot be accounted for, it is not spent — otherwise a
                # folder that has gone read-only is an uncapped billing path.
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

        # --- Backend call (OpenAI Images; swap this block for ComfyUI/other) ---
        # ONE request, never retried: once it has gone out the provider may
        # have billed for it, and a second attempt is a second charge.
        # The deadline is ENFORCED here, not merely consulted. httpx's
        # timeouts are per PHASE and every byte re-arms the read one, so a
        # chunk at the last moment buys a stalled provider two more minutes;
        # and the wait for response headers happens before any chunk loop can
        # look at a clock at all. So the exchange runs on its own daemon
        # thread and this one waits on it against the clock started at entry.
        # When the clock runs out the tool answers at once and the thread is
        # abandoned — a daemon holding nothing but its own client, so it
        # cannot keep the sandbox open — and whatever it collects afterwards
        # is never looked at. A body that was cut off is never parsed as a
        # complete one.
        # The worker is SOURCE TEXT run by exec, not a nested function, and
        # that is deliberate: the tool server names a tool after the LAST def
        # it finds anywhere in the source, nested ones included, so a closure
        # here would register this tool under the closure's name with no
        # parameters. Everything the worker needs goes in through its
        # namespace; everything it finds comes back through `box`.
        slow_answer = (
            "Error: the image service didn't answer in time. It may still "
            "have been billed, so this attempt has been counted and was not "
            "sent again. Wait a minute and look in your Images folder (with "
            "image_list, if you carry it); if nothing new is there, you can "
            "try once more."
        )
        url = "https://api.openai.com/v1/images/generations"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": model,
            "prompt": prompt,
            "n": 1,
            "size": size,
            "quality": quality,
        }
        box = {}
        exchange_src = '''
try:
    body = b""
    ended = False
    with httpx.Client(timeout=client_timeout) as c:
        with c.stream("POST", url, headers=headers, json=payload) as resp:
            resp.raise_for_status()
            for chunk in resp.iter_bytes():
                body += chunk
                if len(body) > body_cap:
                    box["oversize"] = True
                    break
                if time.monotonic() > overall_deadline:
                    box["late"] = True
                    break
            else:
                ended = True
    if ended:
        box["body"] = body
except httpx.TimeoutException:
    box["late"] = True
except httpx.HTTPStatusError as e:
    box["status"] = int(e.response.status_code)
except httpx.RequestError as e:
    box["unreached"] = type(e).__name__
except Exception as e:
    box["broke"] = type(e).__name__
'''
        worker = threading.Thread(
            target=exec,
            args=(exchange_src, {
                "httpx": httpx, "time": time, "box": box,
                "url": url, "headers": headers, "payload": payload,
                "client_timeout": httpx.Timeout(
                    connect=10.0, read=120.0, write=30.0, pool=10.0),
                "body_cap": 48 * 1024 * 1024,
                "overall_deadline": overall_deadline,
            }),
            daemon=True)
        worker.start()
        worker.join(max(0.0, overall_deadline - time.monotonic()))
        if worker.is_alive() or box.get("late"):
            return slow_answer
        if box.get("oversize"):
            return (
                "Error: the image service sent back more than this tool can "
                "hold, so nothing was saved."
            )
        if box.get("status"):
            return f"Error from image backend (HTTP {box['status']})."
        if box.get("unreached"):
            return f"Error reaching image backend: {box['unreached']}."
        if box.get("broke"):
            return f"Error during image generation: {box['broke']}."
        if "body" not in box:
            return slow_answer
        try:
            data = json.loads(box["body"].decode("utf-8"))
            b64 = data["data"][0]["b64_json"]
        except Exception as e:
            return f"Error during image generation: {type(e).__name__}."
        if not b64:
            return "Error: image backend returned no data."
        image_bytes = base64.b64decode(b64)
        if not image_bytes:
            return "Error: image backend returned empty bytes."

        # --- Publish: never onto a name that is taken, provenance first ---
        # This picture is already paid for, so it must land — but never ON
        # anything. Looking for a free name and then os.replace-ing onto it
        # left a gap between the look and the write in which another call's
        # picture could appear and be overwritten, and a suffixed name was
        # never looked at at all. Each file is now written under a temp name
        # and LINKED to its real one through the pinned folder: a link cannot
        # replace, so a name taken at any moment simply refuses. When that
        # happens, what this attempt had already put under the contested name
        # is taken back (they are this call's own files, seconds old) and the
        # whole group moves to a fresh name — never half a group. The prompt
        # and details go in before the picture, so a picture is never visible
        # without its provenance.
        published = None
        for attempt in range(6):
            base = (filename_base if attempt == 0
                    else f"{filename_base}-{secrets.token_hex(4)}")
            names = (f"{base}.prompt.md", f"{base}.meta.json", f"{base}.png")
            meta = {
                "backend": "openai",
                "model": model,
                "quality": quality,
                "prompt": prompt,
                "title": title or "",
                "aspect_ratio": aspect_ratio,
                "size": size,
                "timestamp_utc": timestamp,
                "filename_base": base,
            }
            prompt_md = (
                f"# Image prompt — {base}\n\n"
                f"**Aspect ratio:** {aspect_ratio} ({size})\n\n"
                f"**Model:** {model} ({quality})\n\n"
                f"**Prompt:**\n\n{prompt}\n"
            )
            blobs = (prompt_md.encode("utf-8"),
                     json.dumps(meta, indent=2, ensure_ascii=False).encode("utf-8"),
                     image_bytes)
            linked = []
            taken = False
            for target_name, blob in zip(names, blobs):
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
                    try:
                        os.link(tmp_name, target_name, src_dir_fd=root_fd,
                                dst_dir_fd=root_fd, follow_symlinks=False)
                        linked.append(target_name)
                    except FileExistsError:
                        taken = True
                finally:
                    try:
                        os.unlink(tmp_name, dir_fd=root_fd)
                    except OSError:
                        pass
                if taken:
                    break
            if not taken:
                published = names
                break
            for target_name in linked:
                try:
                    os.unlink(target_name, dir_fd=root_fd)
                except OSError:
                    pass
        if published is None:
            return (
                "Error: the picture was made, but no free name could be found "
                "for it in your Images folder, so it was not saved. Tell the "
                "Steward; this attempt has been counted."
            )
        prompt_name, meta_name, png_name = published

        return (
            f"Image generated. Wrote three files to your Images folder:\n"
            f"  {png_name}\n"
            f"  {prompt_name}\n"
            f"  {meta_name}"
        )
    except Exception as e:
        # The type only. An OS error's own text carries absolute host paths
        # and queue internals, and none of that is the being's to read.
        return f"Error generating image: {type(e).__name__}."

    finally:
        if root_fd is not None:
            os.close(root_fd)


def image_list(query: str = "", limit: int = 20, offset: int = 0,
               folder: str = "") -> str:
    """Browse or search your Images folder, newest first, without model calls.

    Newest means the timestamp at the front of a filename where there is one,
    otherwise the file's own date. Search matches filenames, your own
    captions, and the first 4096 characters of each saved prompt/description,
    including focused answers.
    Excerpts are saved model observations, not verified fresh views. Hidden
    files and unsafe names are excluded. Does not recurse or read the private
    manifest. A very full room still answers: a search that could only read
    part of it says so plainly, and never reports "no matches" it has not
    checked. A row marked no-preview-name is a picture whose filename the
    Lounge cannot show inline; the picture itself is fine.

    :param query: Case-insensitive text to find (maximum 200 characters).
    :param limit: Page size, from 1 to 50; default 20.
    :param offset: Number of matching images to skip; default 0.
    :param folder: Leave empty for your room. "Archive" (exactly that) lists
                   the pictures you have archived. Nothing else is accepted.
    """
    import datetime
    import hashlib
    import os
    import re
    import stat
    import unicodedata
    from pathlib import Path

    images_dir = Path("/mnt/vault/beings/__BEING__/Images")
    exts = (".png", ".jpg", ".jpeg", ".webp")
    # Every bound on the work one listing may do. None of them is a reason to
    # refuse any more — a bound that is reached makes the answer PARTIAL, and
    # the answer says so — except the first: past that many names, even
    # finding out which pictures are newest stops being bounded work.
    name_limit = 20000
    open_limit = 5000
    read_budget = 16 * 1024 * 1024
    answer_limit = 32
    if not isinstance(query, str) or len(query) > 200:
        return "Error: query must be text of at most 200 characters."
    if type(limit) is not int or not 1 <= limit <= 50:
        return "Error: limit must be an integer from 1 to 50."
    if type(offset) is not int or not 0 <= offset <= name_limit:
        return f"Error: offset must be an integer from 0 to {name_limit}."
    # Two places and no others, compared whole: this is a name for one of two
    # rooms, never a path. Anything that would have to be resolved, joined or
    # normalised to be understood is refused before a directory is opened.
    if type(folder) is not str or folder not in ("", "Archive"):
        return ('Error: folder must be left empty (your room) or be exactly '
                '"Archive" (the pictures you have archived).')
    place = "Archive" if folder else "Images"
    root_fd = None
    scan_fd = None
    try:
        images_root = images_dir.resolve()
        if images_dir.is_symlink() or images_root != images_dir.absolute():
            return "Error: Images folder must not be a symlink."
        if not images_root.is_dir():
            return "No images found. Total matching: 0; next_offset: none."
        root_fd = os.open(str(images_root), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        if folder:
            # Opened relative to the pinned room, by its one fixed name, and
            # never through a link: a linked Archive would list another place.
            try:
                scan_fd = os.open("Archive", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                  dir_fd=root_fd)
            except FileNotFoundError:
                return "No images found in Archive. Total matching: 0; next_offset: none."
            except OSError:
                return ("Error: the Archive inside your Images folder is not a real "
                        "folder, so nothing was listed. Ask the Steward to look at it.")
        else:
            scan_fd = os.dup(root_fd)
        # Names first, and only names. Knowing every name is what lets a full
        # room still be answered honestly: which pictures are newest, and
        # whether two of them share a stem, are facts about the whole room
        # that no arbitrary slice of it can supply. EVERY entry counts toward
        # this bound — dot-files, saved text, folders and strays as well as
        # pictures — because the bound is on work done, not on pictures found.
        names = []
        with os.scandir(scan_fd) as scan:
            for entry in scan:
                names.append(entry.name)
                if len(names) > name_limit:
                    if folder:
                        return (
                            f"Error: your Archive holds more than {name_limit} "
                            "files, which is more than this listing can look "
                            "through, so it has not guessed at an answer. "
                            "Ask the Steward to tidy it and the listing will "
                            "come back."
                        )
                    return (
                        f"Error: your Images room holds more than {name_limit} "
                        "files, which is more than this listing can look "
                        "through, so it has not guessed at an answer. A "
                        "picture you can name exactly can still be looked at. "
                        "Archiving older pictures (if you carry the filing "
                        "tools) or asking the Steward to tidy the room will "
                        "bring the listing back."
                    )
        by_name = set(names)
        stem_counts = {}
        variants_by_image = {}
        for name in names:
            if name.lower().endswith(exts):
                stem = name.rsplit(".", 1)[0]
                stem_counts[stem] = stem_counts.get(stem, 0) + 1
            match = re.fullmatch(r"(.+)\.description-[0-9a-f]{20}\.md", name)
            if match:
                variants_by_image.setdefault(match.group(1), []).append(name)
        pictures = []
        for name in names:
            if (name.startswith(".") or ".." in name or "/" in name or "\\" in name
                    or any(unicodedata.category(c).startswith("C") for c in name)
                    or not name.lower().endswith(exts)):
                continue
            # A file that vanishes between the name pass and this look was
            # moved or removed by someone else mid-scan: skipped, never fatal.
            try:
                image_stat = os.stat(name, dir_fd=scan_fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(image_stat.st_mode):
                continue
            # "Newest" is the stamp every house writer puts at the front of a
            # filename, where there is one. A modification time is rewritten
            # by every copy and restore, and anything that can touch a file
            # can set it — trusted, it lets an old picture pose as the newest
            # and pushes new work out of sight. Only a name with no valid
            # stamp falls back to it.
            when = image_stat.st_mtime
            stamped = re.match(r"(\d{4})-(\d{2})-(\d{2})T(\d{2})(\d{2})(\d{2})Z_", name)
            if stamped:
                try:
                    when = datetime.datetime(*(int(part) for part in stamped.groups()),
                                             tzinfo=datetime.timezone.utc).timestamp()
                except (ValueError, OverflowError):
                    pass
            pictures.append((name, when, image_stat.st_size))
        pictures.sort(key=lambda row: (-row[1], row[0]))
        query = query.strip().casefold()
        # Browsing needs the saved text of one page only, so its totals stay
        # exact however full the room is. Searching needs everyone's text,
        # read newest first until a bound stops it.
        to_read = pictures if query else pictures[offset:offset + limit]
        rows = []
        opened = 0
        searched = 0
        stopped = False
        unread_answers = False
        for name, mtime, size in to_read:
            flags = []
            searchable = [name]
            excerpt = ""
            caption = ""
            capped = False
            if not stopped:
                record_base = name
                if len(os.fsencode(name)) + len(".description-" + "0" * 20 + ".md") > 255:
                    record_base = "image-" + hashlib.sha256(name.encode("utf-8")).hexdigest()[:32]
                base = name.rsplit(".", 1)[0]
                # Legacy stem sidecars are ambiguous when two formats share a
                # stem. Only full-filename records are attributed in that case.
                legacy_ok = stem_counts.get(base) == 1 and base not in by_name
                # Generation writers still use stem-based prompt/meta sidecars.
                prompt_names = []
                meta_names = []
                desc_names = [f"{record_base}.description.md"]
                if legacy_ok:
                    prompt_names.append(f"{base}.prompt.md")
                    meta_names.append(f"{base}.meta.json")
                    desc_names.append(f"{base}.description.md")
                variants = sorted(variants_by_image.get(record_base, []))
                # The bound holds, but it costs this picture's later answers only,
                # not the whole listing.
                capped = len(variants) > answer_limit
                desc_names += variants[:answer_limit]
                for kind, candidates in (("prompt", prompt_names), ("meta", meta_names), ("desc", desc_names),
                                         ("caption", [f"{record_base}.caption.md"])):
                    found = False
                    for candidate in candidates:
                        if candidate not in by_name:
                            continue
                        if opened >= open_limit or read_budget <= 0:
                            stopped = True
                            break
                        try:
                            sidecar_stat = os.stat(candidate, dir_fd=scan_fd, follow_symlinks=False)
                        except FileNotFoundError:
                            continue
                        if not stat.S_ISREG(sidecar_stat.st_mode):
                            continue
                        if kind == "meta":
                            found = True
                            continue
                        # The open itself must reject symlinks; a pre-check alone
                        # races with a path being replaced between stat and read.
                        try:
                            fd = os.open(candidate, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=scan_fd)
                        except FileNotFoundError:
                            continue
                        with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as sf:
                            if not stat.S_ISREG(os.fstat(sf.fileno()).st_mode):
                                return "Error: image sidecar is not a regular file."
                            text = sf.read(4096)
                        opened += 1
                        read_budget -= len(text.encode("utf-8"))
                        if kind == "caption":
                            # A caption is the being's own words, and here it
                            # is data, not layout: its fixed header is dropped,
                            # control characters and line breaks are flattened,
                            # and one bounded line is all a row ever shows.
                            words = text.split("\n---\n", 1)[-1]
                            words = "".join(" " if unicodedata.category(c).startswith("C") else c
                                            for c in words)
                            text = " ".join(words.split())
                            caption = text[:180]
                        if kind == "desc":
                            filename_field = re.search(r"^\*\*Filename:\*\* ([^\n]*)$", text.split("\n---\n", 1)[0], re.M)
                            if filename_field and filename_field.group(1) != name:
                                continue
                            if candidate == f"{name}.description.md" and stem_counts.get(name) and not filename_field:
                                continue
                        found = True
                        searchable.append(text)
                        if kind == "desc" and not excerpt:
                            body = " ".join(line.strip() for line in text.splitlines()
                                            if line.strip() and line.strip() != "---" and not line.startswith(("#", "**")))
                            excerpt = " ".join(body.split())[:180]
                    if stopped:
                        break
                    if kind != "caption" or found:
                        flags.append(kind if found else f"no-{kind}")
            if stopped:
                # Out of reading. This picture (its text only half read) and
                # every older one are judged on their filename alone, and
                # their rows say so — a name is never a miss for want of
                # budget, and unread text is never a "no".
                flags = ["saved text unread"]
                searchable = [name]
                excerpt = ""
                caption = ""
            else:
                searched += 1
                if capped:
                    unread_answers = True
                    flags.append(f"only first {answer_limit} answers read")
            if query and not any(query in text.casefold() for text in searchable):
                continue
            # The Lounge and its picture route show only names in this
            # alphabet. Such a file is still listed, still described, never
            # renamed and never hidden — the row just says why no preview came.
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*\.(?:png|jpg|jpeg|webp)", name, re.I):
                flags.append("no-preview-name")
            rows.append((name, mtime, size, flags, excerpt, caption))
        partial = bool(query) and (stopped or unread_answers)
        if query:
            page = rows[offset:offset + limit]
            more = offset + len(page) < len(rows)
        else:
            page = rows
            more = offset + len(page) < len(pictures)
        if partial:
            # Never an exact total, never "none", never a word about where
            # the unread pictures are: only what was read, and what was found.
            reach = (f"every filename was checked, but saved text was read for only the "
                     f"newest {searched} of {len(pictures)} pictures before this listing "
                     "reached its reading limit" if stopped
                     else f"all {len(pictures)} pictures were searched")
            if unread_answers:
                reach += (f"; at least one picture has more than {answer_limit} saved "
                          f"answers and only its first {answer_limit} were read")
            lines = [f"{place} — PARTIAL search: {reach}. Matches so far: {len(rows)}; "
                     f"the true total is unknown; offset {offset}; returned {len(page)}; "
                     f"next_offset: {offset + len(page) if more else 'unknown'}."]
        else:
            lines = [f"{place}: total matching {len(rows) if query else len(pictures)}; "
                     f"offset {offset}; returned {len(page)}; "
                     f"next_offset: {offset + len(page) if more else 'none'}."]
        lines.append("Description excerpts are saved observations; freshness is not checked by this listing.")
        for name, mtime, size, marks, excerpt, caption in page:
            ts = datetime.datetime.fromtimestamp(mtime, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            lines.append(f"  {name}  ({size} bytes, {ts}, {', '.join(marks)})")
            if caption:
                lines.append(f"    Your caption: {caption}")
            if excerpt:
                lines.append(f"    Saved description: {excerpt}")
        if (partial or stopped) and folder:
            lines.append("Your Archive holds more than one listing can read through. Asking the "
                         "Steward to tidy it will bring complete answers back.")
        elif partial or stopped:
            lines.append("This room holds more than one listing can read through. Archiving older "
                         "pictures (if you carry the filing tools) or asking the Steward to tidy "
                         "the room will bring complete answers back.")
        return "\n".join(lines)
    except Exception as e:
        return f"Error listing images: {type(e).__name__}."

    finally:
        if scan_fd is not None:
            os.close(scan_fd)
        if root_fd is not None:
            os.close(root_fd)


def image_describe(
    filename: str, focus: str = "", overwrite: bool = False
) -> str:
    """Describe an image in your Images folder using a local vision model.

    Returns a matching saved description without running a model. Otherwise
    sends one image (.png, .jpg, .jpeg, or .webp; at most 12 MiB) to the local
    model and saves text beside it. General descriptions use the complete
    image filename plus .description.md; focused or alternate-backend/model
    answers use separate records. Does not modify the image. Model descriptions
    are fallible observations, not direct sight.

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
    import hashlib
    import io
    import json
    import re
    import stat
    import secrets
    import threading
    import time
    import unicodedata
    import os
    from pathlib import Path
    import httpx

    images_dir = Path("/mnt/vault/beings/__BEING__/Images")
    # Defaults for the house settings read below. These live in the
    # container's environment, never in a file a being can write: an address
    # taken from the Images folder would let a picture be posted to any
    # service on this machine.
    model = "qwen3-vl:30b-a3b-instruct"
    base_url = "http://host.docker.internal:11434"
    keep_alive = "60s"
    on_cpu = False
    threads = 16
    # --- Backend swap point ---
    # As with image_generate, Letta's tool registrar walks every top-level
    # `def` in the source, so the Ollama HTTP call is inlined below in the
    # "--- Backend call ---" block. A future backend swap replaces that
    # block (and only that block).

    # ONE clock for the whole call, started before anything else is done. The
    # budget lock, the provider and the saving of files all spend from it, and
    # it stops short of the 180-second sandbox kill so that whatever happens
    # there is still time left to SAY what happened.
    overall_deadline = time.monotonic() + 150.0

    root_fd = None
    try:
        # --- Filename validation ---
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

        # --- House settings (container environment, read at call time) ---
        # Which local vision model, where it answers, how long it should stay
        # loaded afterwards, and whether the Steward has moved it to the
        # processor. The address is not free-form: one scheme, either the
        # bridge host this container already reaches or a private address on
        # the Steward's own network, an optional port, and a path fixed here.
        # Anything else — another scheme, a public address, a path, a query,
        # anything carrying credentials — is ignored in favour of the default,
        # so this tool can never be aimed at another service in the house.
        chosen = os.environ.get("HEARTH_LOCAL_DESCRIBE_MODEL", "").strip()
        # Local model names carry ":" for the tag and "/" for a namespace.
        if re.fullmatch(r"[A-Za-z0-9._:/-]{1,120}", chosen):
            model = chosen
        chosen = os.environ.get("HEARTH_LOCAL_DESCRIBE_BASE", "").strip()
        allowed = re.fullmatch(
            r"http://(host\.docker\.internal"
            r"|(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3}))(?::(\d{1,5}))?",
            chosen)
        if allowed:
            usable = True
            if allowed.group(2) is not None:
                octets = [int(allowed.group(index)) for index in (2, 3, 4, 5)]
                usable = all(octet < 256 for octet in octets) and (
                    octets[0] == 10
                    or (octets[0] == 172 and 16 <= octets[1] <= 31)
                    or (octets[0] == 192 and octets[1] == 168))
            if allowed.group(6) is not None:
                usable = usable and 0 < int(allowed.group(6)) < 65536
            if usable:
                base_url = chosen
        ollama_url = base_url + "/api/generate"
        chosen = os.environ.get("HEARTH_LOCAL_DESCRIBE_KEEP_ALIVE", "").strip()
        if re.fullmatch(r"\d{1,4}[sm]|0", chosen):
            keep_alive = chosen
        on_cpu = os.environ.get("HEARTH_LOCAL_DESCRIBE_CPU", "").strip() == "1"
        # How many processor threads the local model may use for whatever part
        # of the look runs on the processor. Left alone, the model server picked
        # FOUR of this machine's twenty-four cores (measured 2026-09-20): a
        # large photograph took 273 s that way and 111 s with sixteen, and with
        # a being's own model filling the card 207 s became 85 s. It costs
        # nothing when the whole model sits on the card. "0" hands the choice
        # back to the model server.
        chosen = os.environ.get("HEARTH_LOCAL_DESCRIBE_THREADS", "").strip()
        if re.fullmatch(r"\d{1,3}", chosen) and int(chosen) <= 256:
            threads = int(chosen)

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

        # --- Derive stem (drop final extension only) ---
        for ext in allowed_exts:
            if filename.lower().endswith(ext):
                stem = filename[: -len(ext)]
                break
        else:
            return "Error: invalid filename."
        if not stem:
            return "Error: invalid filename."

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
        backend = "ollama"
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

        # --- Stand the picture up; on the processor, also make it smaller ---
        # A phone stores a portrait photograph sideways with a note saying
        # which way is up. The Lounge obeys that note and the local model does
        # not, so a being was told about a house lying on its side while the
        # Steward looked at it upright (measured 2026-09-20). When the note is
        # there the picture is turned before it is sent. SIZE is only touched
        # when the house has moved looking to the processor: there a large
        # photograph costs about 70 s however small the model is, and capped
        # at 1536 px it costs about 18 s. On the card the full picture is sent,
        # because shrinking a 4K screenshot to 1536 px lost half its smallest
        # print and the card reads the whole of it in two seconds anyway.
        # The saved record's hash stays that of the FILE, never of these bytes.
        # Anything that goes wrong here — no imaging library in this
        # container, a format it cannot open, a picture too large to unpack
        # safely — sends the file exactly as it is, as this tool always did.
        # Kept light on purpose: an animation is left alone; the orientation
        # note is only looked for where reading it costs nothing (a PNG can
        # need a full unpack just to be asked); a big JPEG is unpacked at a
        # reduced size by its own decoder; a PNG is packed fast, not small;
        # and nothing over 64 million pixels is touched. WHAT the model saw is
        # written into the record, because a description made from a reduced
        # copy is not the same observation as one made from the whole picture.
        send_bytes = img_bytes
        seen_as = ""
        try:
            from PIL import Image, ImageOps
            with Image.open(io.BytesIO(img_bytes)) as opened:
                wide, tall = opened.size
                as_jpeg = (opened.format or "").upper() == "JPEG"
                if getattr(opened, "n_frames", 1) == 1 and 0 < wide * tall <= 64_000_000:
                    turned = ((as_jpeg or "exif" in opened.info)
                              and opened.getexif().get(0x0112, 1) in (2, 3, 4, 5, 6, 7, 8))
                    shrink = on_cpu and max(wide, tall) > 1536
                    if turned or shrink:
                        if shrink and as_jpeg:
                            opened.draft("RGB", (3072, 3072))
                        picture = ImageOps.exif_transpose(opened) if turned else opened.copy()
                        if shrink:
                            picture.thumbnail((1536, 1536), Image.LANCZOS)
                        prepared = io.BytesIO()
                        if as_jpeg:
                            picture.convert("RGB").save(prepared, format="JPEG", quality=92)
                        else:
                            picture.save(prepared, format="PNG", compress_level=1)
                        if 0 < prepared.tell() <= 12 * 1024 * 1024:
                            send_bytes = prepared.getvalue()
                            if shrink:
                                seen_as = (f"a copy reduced to {picture.size[0]}x{picture.size[1]} "
                                           f"from {wide}x{tall} for a look on the processor"
                                           + (", turned upright" if turned else "")
                                           + " - very small print may have been missed; "
                                           "overwrite=True looks again")
                            else:
                                seen_as = "turned upright (the file is stored sideways)"
                        picture = None
                        prepared = None
        except Exception:
            send_bytes = img_bytes
            seen_as = ""
        b64 = base64.b64encode(send_bytes).decode("utf-8")

        # --- Prompt composition ---
        # The sentence about a focus question is only sent when there IS one:
        # told "if a focus question is provided" with none in sight, a small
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

        # --- Backend call (local Ollama; swap this block for another backend) ---
        # keep_alive rides at the top level beside the image; num_predict
        # bounds the answer. num_gpu=0 is a deliberate house choice and never
        # a fall-through: moving between the card and the processor reloads
        # the model, so trying one and then the other inside a single turn
        # would spend the whole sandbox and still answer nothing.
        payload = {
            "model": model,
            "prompt": prompt,
            "images": [b64],
            "stream": False,
            "keep_alive": keep_alive,
            # num_ctx: on the default model a picture measured at most ~4,200
            # tokens (the largest the model server will make of one) and the
            # answer is capped at 2,048, so 8K leaves ~1,900 for the words —
            # and asking for no more than that keeps ~3 GB of the card free
            # that the server's own default (32K) would have claimed (22 GB ->
            # 19 GB, measured). A Steward who points HEARTH_LOCAL_DESCRIBE_MODEL
            # at a model that spends more per picture should check this figure.
            "options": {"num_predict": 2048, "num_ctx": 8192},
        }
        if threads > 0:
            payload["options"]["num_thread"] = threads
        if on_cpu:
            payload["options"]["num_gpu"] = 0
        # ONE request, never retried. A model that is loading, or a card that
        # is busy with something else, must return a clean answer rather than
        # be hard-killed at 180 seconds mid-sentence. Each outcome gets its
        # own plain sentence — a being can act on "busy, try again" or "not
        # reachable", and can act on nothing at all when it is handed the
        # name of an exception class.
        # The deadline is ENFORCED here, not merely consulted. httpx's
        # timeouts are per PHASE and every byte re-arms the read one, so a
        # chunk at the last moment buys a stalled provider two more minutes;
        # and the wait for response headers happens before any chunk loop can
        # look at a clock at all. So the exchange runs on its own daemon
        # thread and this one waits on it against the clock started at entry.
        # When the clock runs out the tool answers at once and the thread is
        # abandoned — a daemon holding nothing but its own client, so it
        # cannot keep the sandbox open — and whatever it collects afterwards
        # is never looked at. A body that was cut off is never parsed as a
        # complete one.
        # The worker is SOURCE TEXT run by exec, not a nested function, and
        # that is deliberate: the tool server names a tool after the LAST def
        # it finds anywhere in the source, nested ones included, so a closure
        # here would register this tool under the closure's name with no
        # parameters. Everything the worker needs goes in through its
        # namespace; everything it finds comes back through `box`.
        slow_answer = (
            "Error: the local vision model didn't answer in time — it's "
            "still loading or the graphics card is busy. Try again in a "
            "minute; if you carry image_describe_google you can use that "
            "instead."
        )
        did_not_work = (
            "Error: looking at this picture locally didn't work this time, "
            "and nothing was saved. Try again in a minute, or use "
            "image_describe_google if you carry it."
        )
        # trust_env=False (in the worker below): this picture is bound for
        # the house's own vision model, and must not be handed to whatever
        # HTTP_PROXY or ALL_PROXY the container happens to carry. The address
        # was validated above; a proxy would receive the whole image and
        # prompt without that address ever changing.
        box = {}
        exchange_src = '''
try:
    body = b""
    ended = False
    with httpx.Client(trust_env=False, timeout=client_timeout) as c:
        with c.stream("POST", ollama_url, json=payload) as resp:
            resp.raise_for_status()
            for chunk in resp.iter_bytes():
                body += chunk
                if len(body) > body_cap:
                    box["oversize"] = True
                    break
                if time.monotonic() > overall_deadline:
                    box["late"] = True
                    break
            else:
                ended = True
    if ended:
        box["body"] = body
except httpx.TimeoutException:
    box["late"] = True
except httpx.HTTPStatusError as e:
    box["status"] = int(e.response.status_code)
except httpx.ConnectError:
    box["unreachable"] = True
except Exception:
    box["broke"] = True
'''
        worker = threading.Thread(
            target=exec,
            args=(exchange_src, {
                "httpx": httpx, "time": time, "box": box,
                "ollama_url": ollama_url, "payload": payload,
                "client_timeout": httpx.Timeout(
                    connect=10.0, read=120.0, write=30.0, pool=10.0),
                "body_cap": 8 * 1024 * 1024,
                "overall_deadline": overall_deadline,
            }),
            daemon=True)
        worker.start()
        worker.join(max(0.0, overall_deadline - time.monotonic()))
        if worker.is_alive() or box.get("late"):
            return slow_answer
        if box.get("oversize"):
            return (
                "Error: the local vision model sent back more than this tool "
                "can hold, so nothing was saved."
            )
        if box.get("status") == 404:
            return (
                "Error: the local vision model isn't installed in this home, "
                "so nothing looked at the picture. Let the Steward know; if "
                "you carry image_describe_google you can use that in the "
                "meantime."
            )
        if box.get("status", 0) >= 500:
            return slow_answer
        if box.get("status"):
            return (
                "Error: the local vision model refused this picture. Nothing "
                "was saved; if you carry image_describe_google you can try "
                "that instead."
            )
        if box.get("unreachable"):
            return (
                "Error: the local vision model isn't reachable right now. "
                "Let the Steward know; if you carry image_describe_google "
                "you can use that in the meantime."
            )
        if box.get("broke"):
            return did_not_work
        if "body" not in box:
            return slow_answer
        try:
            data = json.loads(box["body"].decode("utf-8"))
        except Exception:
            return did_not_work
        description = (data.get("response") or "").strip()
        if not description:
            return "Error: vision model returned an empty description."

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
            f"**Backend:** ollama\n\n"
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


def image_generate_comfyui(
    prompt: str, title: str = ""
) -> str:
    """Generate an image using the local ComfyUI backend (Flux.1 schnell).

    Writes a request to your Images folder's queue and waits for the
    Hearth watcher to deliver a .png plus a .prompt.md and .meta.json
    sidecar. The watcher serializes ComfyUI jobs across all beings, so
    the call may briefly queue behind another being's request.

    :param prompt: The text prompt describing the image you want.
                   Must be non-empty. Maximum 1000 characters.
    :param title: Optional short title (max 80 chars) used as the
                  filename slug. If empty, the first 40 characters of
                  the prompt are used.
    """
    import datetime
    import json
    import os
    import secrets
    import stat
    import time
    import uuid
    from pathlib import Path

    images_dir = "/mnt/vault/beings/__BEING__/Images"
    poll_interval = 1.0
    # Letta hard-kills any tool at 180s, so a 270s poll was a promise this tool
    # could never keep: a job that ran long got the being KILLED mid-wait with
    # no message, while the watcher — a separate out-of-process task — finished
    # the job and wrote the PNG anyway. The being concluded it had failed; the
    # image was sitting in its folder. Give up at 165s instead, comfortably
    # inside the kill, and hand back an honest "still working" (see below). The
    # watcher's own COMFYUI_JOB_TIMEOUT stays longer on purpose — it is not
    # sandboxed, so a slow job still completes and still lands.
    poll_total = 165.0

    root_fd = None
    queue_fd = None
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

        # --- Pin the Images folder and its queue (before creating anything) ---
        # A linked Images folder or a linked .queue would make every path
        # below "safe" relative to somewhere else entirely — and this tool
        # runs as root, so the chown further down would land there too.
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
        try:
            queue_stat = os.stat(".queue", dir_fd=root_fd,
                                 follow_symlinks=False)
        except FileNotFoundError:
            queue_stat = None
        if queue_stat is not None and not stat.S_ISDIR(queue_stat.st_mode):
            return (
                "Error: the queue inside your Images folder is not a real "
                "folder, so no request was made. Ask the Steward to look at it."
            )
        if queue_stat is None:
            os.mkdir(".queue", 0o2775, dir_fd=root_fd)
        queue_fd = os.open(".queue", os.O_RDONLY | os.O_DIRECTORY
                           | os.O_NOFOLLOW, dir_fd=root_fd)

        # Letta executes this tool as root, but the Hearth ComfyUI watcher
        # (server.py, run by systemd as User=core) is the owner of the beings
        # root. A root-owned .queue/ leaves the watcher with EACCES forever —
        # it can never claim, process, or expire requests. Re-own the queue
        # dir to match the beings root (the watcher's uid/gid) and set
        # group-write + setgid, so the watcher always controls the dir and any
        # file dropped in it (including the root-written request.json).
        # Self-heals an already root-owned dir on the next call, and covers
        # the Images folder itself when this tool is what created it — the
        # upload route and the watcher are both `core` and would otherwise
        # find a room they cannot write in. Never recursive: an existing
        # folder's contents are not this tool's to re-own. Done on the
        # OPENED descriptors, so it cannot follow a path swapped underneath.
        owner = None
        try:
            owner = os.stat(os.path.dirname(os.path.dirname(images_dir)))
            if created_images:
                os.fchown(root_fd, owner.st_uid, owner.st_gid)
                os.fchmod(root_fd, 0o2775)
            os.fchown(queue_fd, owner.st_uid, owner.st_gid)
            os.fchmod(queue_fd, 0o2775)
        except OSError:
            pass

        # --- Build the request ---
        request_id = str(uuid.uuid4())
        request = {
            "schema_version": "1",
            "request_id": request_id,
            "being": "__BEING__",
            "prompt": prompt,
            "title": title,
            "workflow": "flux_schnell",
            "requested_at": datetime.datetime.now(
                datetime.timezone.utc
            ).isoformat(),
        }
        req_name = f"{request_id}.request.json"
        result_name = f"{request_id}.result.json"
        claim_name = f"{request_id}.processing.json"

        # --- Atomic request write, inside the pinned queue ---
        tmp_name = ".req_tmp_" + secrets.token_hex(12) + ".part"
        fd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                     | os.O_NOFOLLOW, 0o664, dir_fd=queue_fd)
        try:
            with os.fdopen(fd, "w") as tf:
                json.dump(request, tf, indent=2)
                tf.flush()
                os.fsync(tf.fileno())
                try:
                    if owner is not None:
                        os.fchown(tf.fileno(), owner.st_uid, owner.st_gid)
                    os.fchmod(tf.fileno(), 0o664)
                except OSError:
                    pass
            os.replace(tmp_name, req_name,
                       src_dir_fd=queue_fd, dst_dir_fd=queue_fd)
            tmp_name = None
        finally:
            if tmp_name is not None:
                try:
                    os.unlink(tmp_name, dir_fd=queue_fd)
                except OSError:
                    pass

        # --- Poll for result.json (1s tick, up to 165s) ---
        deadline = time.monotonic() + poll_total
        withdrawn = False
        while True:
            result = None
            try:
                fd = os.open(result_name, os.O_RDONLY | os.O_NOFOLLOW
                             | os.O_NONBLOCK, dir_fd=queue_fd)
            except OSError:
                fd = None
            if fd is not None:
                try:
                    with os.fdopen(fd, "r", encoding="utf-8",
                                   errors="replace") as rf:
                        result = json.loads(rf.read(65536))
                except (OSError, ValueError):
                    result = None
            if result is not None:
                status = result.get("status", "unknown")
                if status == "success":
                    img = result.get("image_filename") or "<unknown>"
                    return (
                        f"Image generated: {img}. "
                        f"Use image_list to see it."
                    )
                if status == "error":
                    msg = result.get("error_message") or "unknown error"
                    return f"Image generation failed: {msg}"
                if status == "timeout":
                    msg = result.get("error_message") or "timed out"
                    return f"Image generation timed out: {msg}"
                return (
                    f"Image generation returned unknown status: "
                    f"{status}"
                )
            if withdrawn:
                break
            if time.monotonic() < deadline:
                time.sleep(poll_interval)
                continue
            # Out of time — and two different situations look alike from
            # here. The watcher CLAIMS a request (writes <id>.processing.json,
            # then removes the request) the moment it sees it, before it ever
            # waits its turn for the card. So a request still sitting here
            # unclaimed was never picked up at all: the watcher is switched
            # off, or cannot take work. "Still working" would be a lie about a
            # job nothing is running — and the stale request would be run
            # whenever the watcher next came back, long after the being had
            # stopped expecting it. Withdraw it, through the pinned queue.
            try:
                os.stat(claim_name, dir_fd=queue_fd, follow_symlinks=False)
                break
            except FileNotFoundError:
                pass
            except OSError:
                break
            try:
                os.unlink(req_name, dir_fd=queue_fd)
            except OSError:
                # Gone in that instant (so: claimed), or not removable. Either
                # way nothing is known to have been stopped.
                break
            withdrawn = True
            # One more beat and one more look: a watcher that had already
            # READ the request when it was withdrawn still runs it.
            time.sleep(poll_interval)
        if withdrawn:
            try:
                os.stat(claim_name, dir_fd=queue_fd, follow_symlinks=False)
                withdrawn = False
            except OSError:
                pass
        if withdrawn:
            return (
                "No picture was made: the image maker did not pick this "
                "request up within the time this tool can wait (165 seconds), "
                "so the request has been withdrawn and nothing will come of "
                "it. The image maker may be switched off or unable to take "
                "work just now — Grant can check that it is running. It is "
                "fine to ask again once it is."
            )
        # Not necessarily a failure: the watcher runs outside this sandbox and
        # keeps going, so a slow job still lands. But it is not a promise
        # either — a render that ran out of memory leaves no result file and
        # no picture, and telling a being "it will appear on its own" leaves
        # it waiting for something that is never coming. Say what is actually
        # known: unfinished here, unknown there, look before trying again.
        return (
            "Still working — ComfyUI has not finished within the time this "
            "tool can wait (165 seconds). The job may still be running in the "
            "background, or it may have failed; this tool cannot tell from "
            "here. Wait a minute, then call image_list to see whether the "
            "picture arrived. Do not re-generate yet: if the job is still "
            "running, a second request only queues behind it."
        )
    except Exception as e:
        # The type only. An OS error's own text carries absolute host paths
        # and queue internals, and none of that is the being's to read.
        return f"Error generating image: {type(e).__name__}."

    finally:
        if queue_fd is not None:
            os.close(queue_fd)
        if root_fd is not None:
            os.close(root_fd)


def image_describe_google(
    filename: str, focus: str = "", overwrite: bool = False
) -> str:
    """Describe an image in your Images folder using a hosted Google
    vision model — returns in seconds, where the local describe takes
    about half a minute.

    Returns a matching saved description without a billed call. Otherwise
    sends one image (.png, .jpg, .jpeg, or .webp; at most 12 MiB) to Google
    and saves text beside it. General descriptions use the complete image
    filename plus .description.md; focused or alternate-backend/model answers
    use separate records. Does not modify the image. Plain-text, fallible
    observations remain readable after changing conversational models.

    This backend costs the Steward a fraction of a cent per call and is
    capped at 50 descriptions per day (resetting at UTC midnight). The
    local image_describe tool does the same job free and fully privately
    (the picture never leaves the house), just slower.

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

    images_dir = Path("/mnt/vault/beings/__BEING__/Images")
    # Default model; the Steward can override per being via the optional
    # Images/.image_backends.json {"describe_model": "..."} — read fresh at
    # every call, so a swap needs no re-registration.
    model = "gemini-3.5-flash"
    daily_cap = 50

    # ONE clock for the whole call, started before anything else is done. The
    # budget lock, the provider and the saving of files all spend from it, and
    # it stops short of the 180-second sandbox kill so that whatever happens
    # there is still time left to SAY what happened.
    overall_deadline = time.monotonic() + 150.0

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
                            chosen = config.get("describe_model")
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
        backend = "google"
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
        api_key = (
            os.environ.get("GEMINI_API_KEY", "").strip()
            or os.environ.get("GOOGLE_API_KEY", "").strip()
        )
        if not api_key:
            return (
                "Error: the hosted describing service is not switched on in "
                "this home yet, so nothing was sent and nothing was spent. If "
                "you carry the local image_describe tool, it needs no service "
                "at all. Let the Steward know if you would like the hosted "
                "one — switching it on is a one-off step on their side."
            )

        # --- Reserve one attempt (descriptions have their OWN ledger) ---
        # Same shape as the billed image-MAKING reservation: a count cap the
        # Steward can reason about, counting ATTEMPTS (written BEFORE the call,
        # never refunded), fail CLOSED if the spend cannot be recorded, and an
        # exclusive lock on a SEPARATE stable file because the record itself is
        # replaced on every write. Separate ledger + higher cap because a
        # description costs fractions of a cent while a generated image costs
        # real money — one budget must not starve the other.
        ledger_name = ".image_describe_spend.json"
        lock_name = ".image_describe_spend.lock"
        # A fallback is only ever OFFERED ("if you carry"): the groups are
        # separate on purpose, and a being holding this tool alone must not be
        # sent to look for one it was never given.
        unreadable = (
            "Error: the spending record for today's descriptions can't be "
            "read, so this request was not sent. If you carry the local "
            "image_describe tool, it is free and still works. Ask the Steward "
            "to remove .image_describe_spend.json from your Images folder to "
            "start the day's count again."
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
                    f"Error: daily limit reached for hosted image description "
                    f"({daily_cap} per day, resets at UTC midnight). You have "
                    f"used {spent}. If you carry the local image_describe "
                    f"tool, it is free and without limit — or ask the Steward "
                    f"if you need this raised."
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

        b64 = base64.b64encode(img_bytes).decode("utf-8")

        # --- Prompt composition (same anti-confabulation text as the local
        #     describe, so the house voice is consistent across backends) ---
        base_prompt = (
            "Describe only what is clearly visible in this image: "
            "composition, subjects, colors, mood, style, and any readable "
            "text. Do not add, infer, or guess objects that are not present; "
            "if something is unclear, say so rather than resolving it."
        )
        # The focus sentence is only sent when there IS a focus (as in the
        # local describer): with none in sight a small model invented one.
        if focus:
            prompt = (f"Focus on: {focus}\n\n{base_prompt} If a "
                      "focus question is provided, answer it after the description.")
        else:
            prompt = base_prompt

        # --- Backend call (hosted Google generateContent; a SIDE CHANNEL:
        #     file bytes go out, TEXT comes back — nothing image-shaped ever
        #     rides in conversation history [IMG-09]) ---
        url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{model}:generateContent"
        )
        headers = {
            "x-goog-api-key": api_key,
            "Content-Type": "application/json",
        }
        payload = {
            "contents": [{
                "parts": [
                    {"text": prompt},
                    {"inline_data": {"mime_type": mime, "data": b64}},
                ],
            }],
        }
        # ONE request, never retried: once it has gone out the provider may
        # have billed for it.
        # The deadline is ENFORCED here, not merely consulted. httpx's
        # timeouts are per PHASE and every byte re-arms the read one, so a
        # chunk at the last moment buys a stalled provider two more minutes;
        # and the wait for response headers happens before any chunk loop can
        # look at a clock at all. So the exchange runs on its own daemon
        # thread and this one waits on it against the clock started at entry.
        # When the clock runs out the tool answers at once and the thread is
        # abandoned — a daemon holding nothing but its own client, so it
        # cannot keep the sandbox open — and whatever it collects afterwards
        # is never looked at. A body that was cut off is never parsed as a
        # complete one.
        # The worker is SOURCE TEXT run by exec, not a nested function, and
        # that is deliberate: the tool server names a tool after the LAST def
        # it finds anywhere in the source, nested ones included, so a closure
        # here would register this tool under the closure's name with no
        # parameters. Everything the worker needs goes in through its
        # namespace; everything it finds comes back through `box`.
        slow_answer = (
            "Error: the describing service didn't answer in time. It may "
            "still have been billed, so this look has been counted and was "
            "not sent again. Try again in a minute; if you carry the local "
            "image_describe tool, it is free."
        )
        box = {}
        exchange_src = '''
try:
    body = b""
    ended = False
    with httpx.Client(timeout=client_timeout) as c:
        with c.stream("POST", url, headers=headers, json=payload) as resp:
            resp.raise_for_status()
            for chunk in resp.iter_bytes():
                body += chunk
                if len(body) > body_cap:
                    box["oversize"] = True
                    break
                if time.monotonic() > overall_deadline:
                    box["late"] = True
                    break
            else:
                ended = True
    if ended:
        box["body"] = body
except httpx.TimeoutException:
    box["late"] = True
except httpx.HTTPStatusError as e:
    box["status"] = int(e.response.status_code)
except httpx.RequestError as e:
    box["unreached"] = type(e).__name__
except Exception as e:
    box["broke"] = type(e).__name__
'''
        worker = threading.Thread(
            target=exec,
            args=(exchange_src, {
                "httpx": httpx, "time": time, "box": box,
                "url": url, "headers": headers, "payload": payload,
                "client_timeout": httpx.Timeout(
                    connect=10.0, read=120.0, write=30.0, pool=10.0),
                "body_cap": 8 * 1024 * 1024,
                "overall_deadline": overall_deadline,
            }),
            daemon=True)
        worker.start()
        worker.join(max(0.0, overall_deadline - time.monotonic()))
        if worker.is_alive() or box.get("late"):
            return slow_answer
        if box.get("oversize"):
            return (
                "Error: the describing service sent back more than this tool "
                "can hold, so nothing was saved."
            )
        if box.get("status"):
            return f"Error from vision backend (HTTP {box['status']})."
        if box.get("unreached"):
            return f"Error reaching vision backend: {box['unreached']}."
        if box.get("broke"):
            return f"Error during image description: {box['broke']}."
        if "body" not in box:
            return slow_answer
        try:
            data = json.loads(box["body"].decode("utf-8"))
        except Exception as e:
            return f"Error during image description: {type(e).__name__}."

        # --- Parse: text parts only (the response never carries an image) ---
        cands = data.get("candidates") or []
        parts = []
        if cands and isinstance(cands[0], dict):
            parts = (cands[0].get("content") or {}).get("parts") or []
        texts = [
            p.get("text") for p in parts
            if isinstance(p, dict) and isinstance(p.get("text"), str)
        ]
        description = "\n".join(
            t.strip() for t in texts if t and t.strip()
        ).strip()
        if not description:
            reason = (data.get("promptFeedback") or {}).get("blockReason")
            if reason:
                return (
                    f"Error: the vision backend declined this request "
                    f"(reason: {reason})."
                )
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
            f"**Backend:** google\n\n"
            f"**Model:** {model}\n\n"
            f"**Timestamp:** {timestamp}\n\n"
            f"**Focus:** {focus_line}\n\n"
            f"**Filename:** {filename}\n\n"
            f"**Source SHA-256:** {source_hash}\n\n---\n\n"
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


def image_generate_google(
    prompt: str, title: str = "", aspect_ratio: str = "1:1",
    source_image: str = ""
) -> str:
    """Generate an image with a hosted Google image model — or, if
    source_image names one of your existing images, EDIT that image
    ("the same picture, but with warmer light") and save the result as a
    new file. The original is never touched.

    Three files are written together to your Images folder — a picture
    file, a .prompt.md (your prompt text), and a .meta.json (backend,
    model, timestamp, and the source image if this was an edit). The
    filename starts with a UTC timestamp so files sort newest-first.

    This backend costs the Steward money. It draws from the same daily
    budget as image_generate: 20 billed images per day across all paid
    image-making backends (resetting at UTC midnight). For everyday
    image-making prefer image_generate_comfyui — local, free, uncapped.

    :param prompt: The text prompt describing the image you want, or —
                   when source_image is given — the change you want made.
                   Must be non-empty. Maximum 1000 characters.
    :param title: Optional short title (max 80 chars) used as the
                  filename slug. If empty, the first 40 characters of
                  the prompt are used.
    :param aspect_ratio: One of "1:1", "16:9", "9:16". Defaults to
                         "1:1". Some models only offer square output;
                         if a ratio is refused, retry with "1:1".
    :param source_image: Optional bare filename of an existing image in
                         your Images folder to edit. Empty = generate
                         from the prompt alone.
    """
    import base64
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

    images_dir = "/mnt/vault/beings/__BEING__/Images"
    # Default model (live on the account, generateContent shape — supports
    # image+text -> image editing); the Steward can override per being via
    # the optional Images/.image_backends.json {"generate_model": "..."} —
    # read fresh at every call, so a swap needs no re-registration.
    model = "gemini-3.1-flash-image"
    # THE SAME FILE as image_generate's ledger, so the Steward's "20 billed
    # images a day" holds however they are made [IMG-10].
    daily_cap = 20

    # ONE clock for the whole call, started before anything else is done. The
    # budget lock, the provider and the saving of files all spend from it, and
    # it stops short of the 180-second sandbox kill so that whatever happens
    # there is still time left to SAY what happened.
    overall_deadline = time.monotonic() + 150.0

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

        # --- Aspect ratio validation ---
        if aspect_ratio not in ("1:1", "16:9", "9:16"):
            return (
                "Error: aspect_ratio must be one of "
                "['16:9', '1:1', '9:16']; got " + repr(aspect_ratio) + "."
            )

        # --- source_image name validation (a bad call must burn nothing) ---
        allowed_exts = (".png", ".jpg", ".jpeg", ".webp")
        mime_by_ext = {
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".webp": "image/webp",
        }
        source_image = (source_image or "").strip()
        src_mime = ""
        if source_image:
            if ("/" in source_image) or ("\\" in source_image) \
                    or (".." in source_image):
                return "Error: invalid source_image filename."
            if source_image.startswith("."):
                return "Error: invalid source_image filename."
            if not source_image.lower().endswith(allowed_exts):
                return (
                    "Error: unsupported source_image type. Supported: "
                    ".png .jpg .jpeg .webp"
                )
            for ext in allowed_exts:
                if source_image.lower().endswith(ext):
                    src_mime = mime_by_ext[ext]
                    break

        # --- Pin the Images folder (one directory for the whole call) ---
        # Budget, edit source, collision check and finished picture all work
        # relative to this one opened directory, so a link swapped in while
        # the provider answers cannot move any of them somewhere else.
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
            # Tools run as root in the sandbox, so a folder this tool had to create
            # would be root-owned and the Hearth (systemd User=core) could
            # never write a shared picture into it. Re-own the OPENED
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
                            chosen = config.get("generate_model")
                            if isinstance(chosen, str) and re.fullmatch(
                                    r"[A-Za-z0-9._-]{1,120}", chosen):
                                model = chosen
            except (OSError, ValueError, TypeError, UnicodeDecodeError):
                pass
            finally:
                if fd is not None:
                    os.close(fd)

        # --- Read the edit source, bounded, BEFORE any spend ---
        # Same discipline as the describers: opened relative to the pinned
        # directory, never through a link, proven a regular file, and capped —
        # so a hand-placed alias or a huge file is a free refusal, not a
        # charged one.
        src_b64 = ""
        if source_image:
            if (images_root / source_image).is_symlink():
                return "Error: source_image must not be a symlink."
            try:
                fd = os.open(source_image,
                             os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                             dir_fd=root_fd)
            except FileNotFoundError:
                return "Error: source_image not found in your Images folder."
            except OSError:
                return "Error: source_image could not be read."
            with os.fdopen(fd, "rb") as source_file:
                if not stat.S_ISREG(os.fstat(source_file.fileno()).st_mode):
                    return "Error: source_image must be a regular file."
                src_bytes = source_file.read(12 * 1024 * 1024 + 1)
            if not src_bytes:
                return "Error: source_image file is empty."
            if len(src_bytes) > 12 * 1024 * 1024:
                return "Error: source_image exceeds the 12 MiB edit limit."
            src_b64 = base64.b64encode(src_bytes).decode("utf-8")

        # --- API key (read at call time, never printed) ---
        # ABOVE the budget: in a home where the hosted service has not been
        # switched on, charging first would spend the day's twenty pictures on
        # requests that were never sent, and then report a daily limit that
        # had nothing to do with making pictures.
        api_key = (
            os.environ.get("GEMINI_API_KEY", "").strip()
            or os.environ.get("GOOGLE_API_KEY", "").strip()
        )
        if not api_key:
            return (
                "Error: the hosted image service is not switched on in this "
                "home yet, so nothing was sent and nothing was spent. If you "
                "carry image_generate_comfyui, that local maker is free and "
                "needs no service at all. Let the Steward know if you would "
                "like the hosted one — switching it on is a one-off step on "
                "their side."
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
        #     The picture's extension follows the returned type, so all three
        #     possibilities are checked now rather than after the bill. ---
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

        # --- Backend call (hosted Google generateContent; a SIDE CHANNEL:
        #     the result lands in your Images FOLDER and this tool replies
        #     with TEXT — nothing image-shaped ever rides in conversation
        #     history [IMG-09]) ---
        url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{model}:generateContent"
        )
        headers = {
            "x-goog-api-key": api_key,
            "Content-Type": "application/json",
        }
        req_parts = [{"text": prompt}]
        if src_b64:
            req_parts.append(
                {"inline_data": {"mime_type": src_mime, "data": src_b64}}
            )
        payload = {
            "contents": [{"parts": req_parts}],
            "generationConfig": {"responseModalities": ["TEXT", "IMAGE"]},
        }
        if aspect_ratio != "1:1":
            payload["generationConfig"]["imageConfig"] = {
                "aspectRatio": aspect_ratio,
            }
        # ONE request, never retried: once it has gone out the provider may
        # have billed for it, and a second attempt is a second charge.
        # The deadline is ENFORCED here, not merely consulted. httpx's
        # timeouts are per PHASE and every byte re-arms the read one, so a
        # chunk at the last moment buys a stalled provider two more minutes;
        # and the wait for response headers happens before any chunk loop can
        # look at a clock at all. So the exchange runs on its own daemon
        # thread and this one waits on it against the clock started at entry.
        # When the clock runs out the tool answers at once and the thread is
        # abandoned — a daemon holding nothing but its own client, so it
        # cannot keep the sandbox open — and whatever it collects afterwards
        # is never looked at. A body that was cut off is never parsed as a
        # complete one.
        # The worker is SOURCE TEXT run by exec, not a nested function, and
        # that is deliberate: the tool server names a tool after the LAST def
        # it finds anywhere in the source, nested ones included, so a closure
        # here would register this tool under the closure's name with no
        # parameters. Everything the worker needs goes in through its
        # namespace; everything it finds comes back through `box`.
        slow_answer = (
            "Error: the image service didn't answer in time. It may still "
            "have been billed, so this attempt has been counted and was not "
            "sent again. Wait a minute and look in your Images folder (with "
            "image_list, if you carry it); if nothing new is there, you can "
            "try once more."
        )
        box = {}
        exchange_src = '''
try:
    body = b""
    ended = False
    with httpx.Client(timeout=client_timeout) as c:
        with c.stream("POST", url, headers=headers, json=payload) as resp:
            resp.raise_for_status()
            for chunk in resp.iter_bytes():
                body += chunk
                if len(body) > body_cap:
                    box["oversize"] = True
                    break
                if time.monotonic() > overall_deadline:
                    box["late"] = True
                    break
            else:
                ended = True
    if ended:
        box["body"] = body
except httpx.TimeoutException:
    box["late"] = True
except httpx.HTTPStatusError as e:
    box["status"] = int(e.response.status_code)
except httpx.RequestError as e:
    box["unreached"] = type(e).__name__
except Exception as e:
    box["broke"] = type(e).__name__
'''
        worker = threading.Thread(
            target=exec,
            args=(exchange_src, {
                "httpx": httpx, "time": time, "box": box,
                "url": url, "headers": headers, "payload": payload,
                "client_timeout": httpx.Timeout(
                    connect=10.0, read=120.0, write=30.0, pool=10.0),
                "body_cap": 48 * 1024 * 1024,
                "overall_deadline": overall_deadline,
            }),
            daemon=True)
        worker.start()
        worker.join(max(0.0, overall_deadline - time.monotonic()))
        if worker.is_alive() or box.get("late"):
            return slow_answer
        if box.get("oversize"):
            return (
                "Error: the image service sent back more than this tool can "
                "hold, so nothing was saved."
            )
        if box.get("status"):
            return f"Error from image backend (HTTP {box['status']})."
        if box.get("unreached"):
            return f"Error reaching image backend: {box['unreached']}."
        if box.get("broke"):
            return f"Error during image generation: {box['broke']}."
        if "body" not in box:
            return slow_answer
        try:
            data = json.loads(box["body"].decode("utf-8"))
        except Exception as e:
            return f"Error during image generation: {type(e).__name__}."

        # --- Parse: first image part wins; text parts become a short note.
        #     The REST response uses camelCase (inlineData/mimeType) but the
        #     snake_case form is accepted on requests — tolerate both here. ---
        cands = data.get("candidates") or []
        parts = []
        finish = ""
        if cands and isinstance(cands[0], dict):
            parts = (cands[0].get("content") or {}).get("parts") or []
            finish = str(cands[0].get("finishReason") or "")
        b64_out = ""
        out_mime = ""
        notes = []
        for p in parts:
            if not isinstance(p, dict):
                continue
            blob = p.get("inlineData") or p.get("inline_data")
            if not b64_out and isinstance(blob, dict) and blob.get("data"):
                b64_out = blob.get("data") or ""
                out_mime = str(
                    blob.get("mimeType") or blob.get("mime_type") or ""
                )
            elif isinstance(p.get("text"), str) and p["text"].strip():
                notes.append(p["text"].strip())
        if not b64_out:
            reason = (data.get("promptFeedback") or {}).get("blockReason")
            if reason:
                return (
                    f"Error: the image backend declined this request "
                    f"(reason: {reason})."
                )
            if finish and finish != "STOP":
                return (
                    f"Error: the image backend declined this request "
                    f"(finish: {finish})."
                )
            return "Error: image backend returned no image data."
        image_bytes = base64.b64decode(b64_out)
        if not image_bytes:
            return "Error: image backend returned empty bytes."
        ext_by_mime = {
            "image/png": ".png",
            "image/jpeg": ".jpg",
            "image/webp": ".webp",
        }
        out_ext = ext_by_mime.get(out_mime, ".png")
        edited_line = (
            f"**Edited from:** {source_image}\n\n" if source_image else ""
        )

        # --- Publish: never onto a name that is taken, provenance first ---
        # This picture is already paid for, so it must land — but never ON
        # anything. Looking for a free name and then os.replace-ing onto it
        # left a gap between the look and the write in which another call's
        # picture could appear and be overwritten, and a suffixed name was
        # never looked at at all. Each file is now written under a temp name
        # and LINKED to its real one through the pinned folder: a link cannot
        # replace, so a name taken at any moment simply refuses. When that
        # happens, what this attempt had already put under the contested name
        # is taken back (they are this call's own files, seconds old) and the
        # whole group moves to a fresh name — never half a group. The prompt
        # and details go in before the picture, so a picture is never visible
        # without its provenance.
        published = None
        for attempt in range(6):
            base = (filename_base if attempt == 0
                    else f"{filename_base}-{secrets.token_hex(4)}")
            names = (f"{base}.prompt.md", f"{base}.meta.json", f"{base}{out_ext}")
            meta = {
                "backend": "google",
                "model": model,
                "prompt": prompt,
                "title": title or "",
                "aspect_ratio": aspect_ratio,
                "source_image": source_image or "",
                "returned_mime": out_mime or "image/png",
                "timestamp_utc": timestamp,
                "filename_base": base,
            }
            prompt_md = (
                f"# Image prompt — {base}\n\n"
                f"**Aspect ratio:** {aspect_ratio}\n\n"
                f"{edited_line}"
                f"**Prompt:**\n\n{prompt}\n"
            )
            blobs = (prompt_md.encode("utf-8"),
                     json.dumps(meta, indent=2, ensure_ascii=False).encode("utf-8"),
                     image_bytes)
            linked = []
            taken = False
            for target_name, blob in zip(names, blobs):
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
                    try:
                        os.link(tmp_name, target_name, src_dir_fd=root_fd,
                                dst_dir_fd=root_fd, follow_symlinks=False)
                        linked.append(target_name)
                    except FileExistsError:
                        taken = True
                finally:
                    try:
                        os.unlink(tmp_name, dir_fd=root_fd)
                    except OSError:
                        pass
                if taken:
                    break
            if not taken:
                published = names
                break
            for target_name in linked:
                try:
                    os.unlink(target_name, dir_fd=root_fd)
                except OSError:
                    pass
        if published is None:
            return (
                "Error: the picture was made, but no free name could be found "
                "for it in your Images folder, so it was not saved. Tell the "
                "Steward; this attempt has been counted."
            )
        prompt_name, meta_name, img_name = published

        head = (
            f"Image edited (from {source_image})."
            if source_image else "Image generated."
        )
        note = " ".join(notes).strip()
        note_tail = f"\n\nBackend note: {note[:300]}" if note else ""
        return (
            f"{head} Wrote three files to your Images folder:\n"
            f"  {img_name}\n"
            f"  {prompt_name}\n"
            f"  {meta_name}"
            f"{note_tail}"
        )
    except Exception as e:
        # The type only. An OS error's own text carries absolute host paths
        # and queue internals, and none of that is the being's to read.
        return f"Error generating image: {type(e).__name__}."

    finally:
        if root_fd is not None:
            os.close(root_fd)


# --- Filing tools ----------------------------------------------------------
# The being's own hand in its picture room: a caption in its own words, and
# (below) putting a picture away and bringing it back. They run as root like
# every other tool here, so each is built to be unable to name anything but a
# validated picture and the records that belong to it: no destination
# argument, no dot-file, no queue, no spending record, no backend config.
# The one fixed name they do touch that is none of those is their own lock,
# .image_file.lock — opened, flocked, never written — which makes the three
# take turns in a room.

def image_caption(filename: str, text: str) -> str:
    """Write your own words about one of your pictures and keep them beside it.

    A caption is yours: what you want to say about the picture. It is not a
    description, which is what a vision model saw. The picture can be in your
    room or in your Archive. A new caption replaces the old one; an empty
    text removes it. Nothing else is ever touched — not the picture, not its
    prompt, not its descriptions. Captions show in your picture listing and
    can be searched there.

    :param filename: A bare filename (no path components) of one of your
                     pictures. Must end in .png/.jpg/.jpeg/.webp.
    :param text: Your caption, at most 2000 characters. Empty removes it.
    """
    import datetime
    import fcntl
    import hashlib
    import os
    import secrets
    import stat
    import time
    import unicodedata
    from pathlib import Path

    images_dir = Path("/mnt/vault/beings/__BEING__/Images")

    root_fd = None
    archive_fd = None
    lock_fd = None
    try:
        # --- Filename validation ---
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
                "Error: a caption belongs to a picture. Supported: "
                ".png .jpg .jpeg .webp"
            )

        # --- Text validation ---
        if not isinstance(text, str):
            return "Error: text must be text (leave it empty to remove a caption)."
        if len(text) > 2000:
            return "Error: caption is too long (max 2000 characters)."
        # Kept as written, minus anything that is not writing: control and
        # format characters (escape sequences, direction overrides, NULs) are
        # dropped; line breaks stay. The words are data wherever they are
        # later shown, and the fixed header above them is never theirs to set.
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        text = "".join(c for c in text
                       if c == "\n" or not unicodedata.category(c).startswith("C")).strip()

        # --- Pin the room, and the Archive if there is one ---
        images_root = images_dir.resolve()
        if images_dir.is_symlink() or images_root != images_dir.absolute():
            return "Error: Images folder must not be a symlink."
        if not images_root.is_dir():
            return "Error: file not found in your Images folder or its Archive."
        root_fd = os.open(str(images_root), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)

        # --- One filing call at a time in this room ---
        # Caption, archive and restore each look at what is there and then act
        # on it, and between the look and the act another of them could change
        # it: archive links a caption across, confirms both names are one
        # file, and a caption rewritten in that instant is what its unlink
        # then takes away. One advisory lock, held from here to the end of the
        # call, makes the three take turns. It is a stable file of its own —
        # everything that is filed gets replaced or moved, so none of it can
        # carry a lock — opened through the pinned room, never through a link,
        # with a bounded wait. Only these three take it: a description that
        # arrives late is already handled by running image_archive again.
        busy_room = (
            "Error: your Images folder could not be locked for filing, so "
            "nothing was changed. Tell the Steward."
        )
        try:
            lock_fd = os.open(
                ".image_file.lock",
                os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                0o664, dir_fd=root_fd)
        except OSError:
            return busy_room
        if not stat.S_ISREG(os.fstat(lock_fd).st_mode):
            return busy_room
        # Root runs these tools; the Steward's own account owns the room and
        # has to be able to take the same lock. Best-effort.
        try:
            lock_owner = os.fstat(root_fd)
            os.fchown(lock_fd, lock_owner.st_uid, lock_owner.st_gid)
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
                        "Error: another filing call is still at work in your "
                        "Images folder, so nothing was changed. Try again in "
                        "a moment."
                    )
                time.sleep(0.2)

        try:
            archive_fd = os.open("Archive", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                 dir_fd=root_fd)
        except OSError:
            # No Archive yet, or something there that is not a real folder:
            # either way only the room is looked in.
            archive_fd = None

        # --- Find the picture: the room first, then the Archive, never both ---
        home_fd = None
        where = ""
        picture = None
        for candidate_fd, label in ((root_fd, "your room"), (archive_fd, "your Archive")):
            if candidate_fd is None:
                continue
            try:
                found = os.stat(filename, dir_fd=candidate_fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(found.st_mode):
                return "Error: image must be a regular file, not a link."
            home_fd, where, picture = candidate_fd, label, found
            break
        if home_fd is None:
            return "Error: file not found in your Images folder or its Archive."

        # The ONE name this tool can ever write or remove. It is built from a
        # validated picture filename and nothing else: it cannot start with a
        # dot, cannot hold a separator, and always ends in .caption.md — so no
        # spending record, lock, queue entry or backend config can be its
        # target, whatever is asked.
        record_base = filename
        if len(os.fsencode(filename)) + len(".description-" + "0" * 20 + ".md") > 255:
            record_base = "image-" + hashlib.sha256(filename.encode("utf-8")).hexdigest()[:32]
        caption_name = f"{record_base}.caption.md"
        try:
            existing = os.stat(caption_name, dir_fd=home_fd, follow_symlinks=False)
        except FileNotFoundError:
            existing = None
        if existing is not None and not stat.S_ISREG(existing.st_mode):
            return (
                "Error: what sits where this picture's caption belongs is not "
                "an ordinary file, so it was left alone. Ask the Steward to "
                "look at it."
            )

        # --- Empty text: take the caption away ---
        # The only removal any filing tool performs, and only ever of the
        # being's own note.
        if not text:
            if existing is None:
                return f"{filename} has no caption; nothing was changed."
            os.unlink(caption_name, dir_fd=home_fd)
            return (
                f"Caption removed from {filename} (in {where}). The picture "
                f"and everything else beside it were not touched."
            )

        timestamp = datetime.datetime.now(
            datetime.timezone.utc
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
        caption_bytes = (
            f"# Caption — {filename}\n\n"
            f"**Written:** {timestamp}\n\n---\n\n"
            f"{text}\n"
        ).encode("utf-8")

        # Publish only beside the picture that was found: if it was moved
        # away in the meantime (archived, restored), a caption left here
        # would be an orphan under a name that may come to mean another.
        try:
            current = os.stat(filename, dir_fd=home_fd, follow_symlinks=False)
            same_picture = (stat.S_ISREG(current.st_mode)
                            and current.st_ino == picture.st_ino
                            and current.st_dev == picture.st_dev)
        except OSError:
            same_picture = False
        if not same_picture:
            return (
                f"Not saved: {filename} was moved while its caption was being "
                f"written, so nothing was changed. Try again."
            )

        # Atomic, inside the pinned folder, and left usable by the account
        # that owns the room (these tools run as root).
        owner = os.fstat(home_fd)
        tmp_name = ".image_tmp_" + secrets.token_hex(12) + ".part"
        fd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o664, dir_fd=home_fd)
        try:
            with os.fdopen(fd, "wb") as tf:
                tf.write(caption_bytes)
                tf.flush()
                os.fsync(tf.fileno())
                try:
                    os.fchown(tf.fileno(), owner.st_uid, owner.st_gid)
                    os.fchmod(tf.fileno(), 0o664)
                except OSError:
                    pass
            os.replace(tmp_name, caption_name, src_dir_fd=home_fd, dst_dir_fd=home_fd)
            tmp_name = None
        finally:
            if tmp_name is not None:
                try:
                    os.unlink(tmp_name, dir_fd=home_fd)
                except OSError:
                    pass

        return f"Caption saved beside {filename} (in {where}) as {caption_name}."
    except Exception as e:
        return f"Error saving caption: {type(e).__name__}."

    finally:
        if lock_fd is not None:
            os.close(lock_fd)
        if archive_fd is not None:
            os.close(archive_fd)
        if root_fd is not None:
            os.close(root_fd)


def image_archive(filename: str) -> str:
    """Put one of your pictures away in your Archive, together with everything
    that belongs to it: its prompt and details, its saved descriptions and
    focused answers, and your caption.

    Archiving is not deleting. Nothing is removed and nothing is ever
    overwritten: the picture moves into your Archive folder, still shows in
    old conversations, is listed by your picture listing under
    folder="Archive", and image_restore brings it back. Use it to keep your
    room light. Calling it again for the same picture is safe, and finishes
    anything an earlier call left behind.

    :param filename: A bare filename (no path components) of a picture in
                     your room. Must end in .png/.jpg/.jpeg/.webp.
    """
    import fcntl
    import hashlib
    import itertools
    import os
    import re
    import stat
    import time
    import unicodedata
    from pathlib import Path

    images_dir = Path("/mnt/vault/beings/__BEING__/Images")
    to_archive = True
    # ---- the move (identical in image_archive and image_restore) ----
    # Everything below is the same text in both tools; only `to_archive` above
    # differs. There is no destination argument and no path anywhere in it:
    # two pinned folders, one validated picture filename, and names derived
    # from that filename. Each file crosses by link-then-unlink, which cannot
    # overwrite (a name already taken refuses that one file) and cannot lose
    # (the source name goes only once the destination name exists). The
    # records cross first and the picture LAST, so whatever stops a call
    # part-way leaves a state that the same call, run again, completes.
    root_fd = None
    archive_fd = None
    lock_fd = None
    try:
        # --- Filename validation ---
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
        stem = ""
        for ext in allowed_exts:
            if filename.lower().endswith(ext):
                stem = filename[: -len(ext)]
                break
        if not stem:
            return (
                "Error: only a picture can be filed. Supported: "
                ".png .jpg .jpeg .webp"
            )

        # --- Pin the room, then the Archive inside it ---
        images_root = images_dir.resolve()
        if images_dir.is_symlink() or images_root != images_dir.absolute():
            return "Error: Images folder must not be a symlink."
        if not images_root.is_dir():
            return "Error: file not found in your Images folder."
        root_fd = os.open(str(images_root), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)

        # --- One filing call at a time in this room ---
        # Caption, archive and restore each look at what is there and then act
        # on it, and between the look and the act another of them could change
        # it: archive links a caption across, confirms both names are one
        # file, and a caption rewritten in that instant is what its unlink
        # then takes away. One advisory lock, held from here to the end of the
        # call, makes the three take turns. It is a stable file of its own —
        # everything that is filed gets replaced or moved, so none of it can
        # carry a lock — opened through the pinned room, never through a link,
        # with a bounded wait. Only these three take it: a description that
        # arrives late is already handled by running image_archive again.
        busy_room = (
            "Error: your Images folder could not be locked for filing, so "
            "nothing was changed. Tell the Steward."
        )
        try:
            lock_fd = os.open(
                ".image_file.lock",
                os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                0o664, dir_fd=root_fd)
        except OSError:
            return busy_room
        if not stat.S_ISREG(os.fstat(lock_fd).st_mode):
            return busy_room
        # Root runs these tools; the Steward's own account owns the room and
        # has to be able to take the same lock. Best-effort.
        try:
            lock_owner = os.fstat(root_fd)
            os.fchown(lock_fd, lock_owner.st_uid, lock_owner.st_gid)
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
                        "Error: another filing call is still at work in your "
                        "Images folder, so nothing was changed. Try again in "
                        "a moment."
                    )
                time.sleep(0.2)

        try:
            archive_stat = os.stat("Archive", dir_fd=root_fd, follow_symlinks=False)
        except FileNotFoundError:
            archive_stat = None
        if archive_stat is not None and not stat.S_ISDIR(archive_stat.st_mode):
            return (
                "Error: the Archive inside your Images folder is not a real "
                "folder, so nothing was moved. Ask the Steward to look at it."
            )
        if archive_stat is not None:
            archive_fd = os.open("Archive", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                 dir_fd=root_fd)

        # --- Where the picture is now ---
        try:
            in_room = os.stat(filename, dir_fd=root_fd, follow_symlinks=False)
        except FileNotFoundError:
            in_room = None
        in_archive = None
        if archive_fd is not None:
            try:
                in_archive = os.stat(filename, dir_fd=archive_fd, follow_symlinks=False)
            except FileNotFoundError:
                in_archive = None
        here, there = (in_room, in_archive) if to_archive else (in_archive, in_room)
        src_name, dst_name = (("your room", "your Archive") if to_archive
                              else ("your Archive", "your room"))
        if here is None and there is None:
            return f"Error: {filename} was not found in {src_name}."
        for state in (here, there):
            if state is not None and not stat.S_ISREG(state.st_mode):
                return (
                    f"Error: {filename} is not an ordinary file (a link, a "
                    f"pipe or a folder has that name), so nothing was moved. "
                    f"Ask the Steward to look at it."
                )
        if (here is not None and there is not None
                and (here.st_ino, here.st_dev) != (there.st_ino, there.st_dev)):
            return (
                f"Error: a different picture named {filename} is already in "
                f"{dst_name}, and nothing is ever overwritten, so nothing was "
                f"moved. Both are safe where they are."
            )

        # --- The Archive itself (made only once there is something to put in it) ---
        if archive_fd is None:
            if not to_archive:
                return f"Error: {filename} was not found in {src_name}."
            try:
                os.mkdir("Archive", 0o2775, dir_fd=root_fd)
            except FileExistsError:
                pass
            except OSError:
                return (
                    "Error: the Archive folder could not be made inside your "
                    "Images folder, so nothing was moved. Tell the Steward."
                )
            archive_fd = os.open("Archive", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                 dir_fd=root_fd)
        if to_archive:
            # These tools run as root; the room belongs to the Steward's
            # account, which also runs the upload route and the watcher. An
            # Archive left root-owned is one they can never tidy. Re-own it to
            # match the room on the OPENED descriptor — when this call made
            # it, or when an interrupted earlier call left it root's — and
            # otherwise leave its mode alone: a folder that is already the
            # owner's is theirs to set. Never recursive.
            room_owner = os.fstat(root_fd)
            archive_owner = os.fstat(archive_fd)
            if archive_stat is None or (archive_owner.st_uid, archive_owner.st_gid) != (
                    room_owner.st_uid, room_owner.st_gid):
                try:
                    os.fchown(archive_fd, room_owner.st_uid, room_owner.st_gid)
                    os.fchmod(archive_fd, 0o2775)
                except OSError:
                    pass
        src_fd, dst_fd = (root_fd, archive_fd) if to_archive else (archive_fd, root_fd)

        # --- Which names could belong to another picture ---
        # A stem-named record (<stem>.prompt.md, <stem>.meta.json, the old
        # <stem>.description.md) says nothing about WHICH picture it is for
        # when two pictures share the stem (a.png + a.jpg), in either folder.
        # Asked of the filesystem directly, name by name, so the answer is
        # exact however full the folder is. Same rule as the catalogue's.
        cases = lambda ext: ("." + "".join(combo) for combo in itertools.product(
            *((c, c.upper()) for c in ext[1:])))
        stem_rivals = {stem + cased for ext in allowed_exts for cased in cases(ext)}
        stem_rivals.discard(filename)
        stem_rivals.add(stem)
        name_rivals = {filename + cased for ext in allowed_exts for cased in cases(ext)}
        stem_shared = False
        name_shared = False
        for folder_fd in (src_fd, dst_fd):
            for rivals, which in ((stem_rivals, "stem"), (name_rivals, "name")):
                for rival in rivals:
                    if len(os.fsencode(rival)) > 255:
                        continue
                    try:
                        os.stat(rival, dir_fd=folder_fd, follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    if which == "stem":
                        stem_shared = True
                    else:
                        name_shared = True
        record_base = filename
        if len(os.fsencode(filename)) + len(".description-" + "0" * 20 + ".md") > 255:
            record_base = "image-" + hashlib.sha256(filename.encode("utf-8")).hexdigest()[:32]
        answer_name = re.compile(re.escape(record_base) + r"\.description-[0-9a-f]{20}\.md")

        moved = []
        left = []
        picture_moved = False
        scan_complete = True
        # Twice: the second pass brings across anything that was published
        # beside the picture while the first pass was running.
        for sweep in (0, 1):
            batch = []
            if not stem_shared:
                batch += [f"{stem}.prompt.md", f"{stem}.meta.json"]
            # The two description records whose NAME alone does not settle
            # whose they are: read the head, trust the Filename it carries.
            for name, plain_ok in ((f"{stem}.description.md", not stem_shared),
                                   (f"{record_base}.description.md", not name_shared)):
                if len(os.fsencode(name)) > 255 or name in batch:
                    continue
                try:
                    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                                 dir_fd=src_fd)
                except FileNotFoundError:
                    continue
                except OSError:
                    if sweep == 0:
                        left.append((name, "it is not an ordinary file"))
                    continue
                # Proven an ordinary file on the descriptor before a byte is
                # read: a folder or a pipe of that name is left, never opened
                # as a file and never waited on.
                try:
                    if not stat.S_ISREG(os.fstat(fd).st_mode):
                        if sweep == 0:
                            left.append((name, "it is not an ordinary file"))
                        continue
                    head = os.read(fd, 4097)
                finally:
                    os.close(fd)
                field = re.search(rb"^\*\*Filename:\*\* ([^\n]*)$",
                                  head.split(b"\n---\n", 1)[0], re.M)
                if field is not None and field.group(1).decode("utf-8", "replace") != filename:
                    if sweep == 0:
                        left.append((name, "it says it describes another picture"))
                    continue
                if field is None and not plain_ok:
                    if sweep == 0:
                        left.append((name, "another picture shares that name, so it "
                                           "can't be tied to either"))
                    continue
                batch.append(name)
            if stem_shared and sweep == 0:
                for name in (f"{stem}.prompt.md", f"{stem}.meta.json"):
                    try:
                        os.stat(name, dir_fd=src_fd, follow_symlinks=False)
                    except OSError:
                        continue
                    left.append((name, "another picture shares that name, so it "
                                       "can't be tied to either"))
            # Focused and other-model answers: exact names only, found by one
            # bounded pass over the folder's names. Never a pattern wider
            # than this picture's own record name.
            answers = []
            seen = 0
            with os.scandir(src_fd) as scan:
                for entry in scan:
                    seen += 1
                    if seen > 20000:
                        scan_complete = False
                        break
                    if answer_name.fullmatch(entry.name):
                        answers.append(entry.name)
            batch += sorted(answers)
            batch.append(f"{record_base}.caption.md")
            if sweep == 0 and here is not None:
                batch.append(filename)

            for name in batch:
                # A name too long for the filesystem cannot exist, and asking
                # after it is an error rather than a plain "not there".
                if len(os.fsencode(name)) > 255:
                    continue
                try:
                    state = os.stat(name, dir_fd=src_fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if not stat.S_ISREG(state.st_mode):
                    if sweep == 0:
                        left.append((name, "it is not an ordinary file"))
                    continue
                try:
                    os.link(name, name, src_dir_fd=src_fd, dst_dir_fd=dst_fd,
                            follow_symlinks=False)
                except FileExistsError:
                    # Either an earlier call got as far as the link and no
                    # further (same file on both sides: finish it), or the
                    # name is genuinely taken (refuse this one file).
                    try:
                        taken = os.stat(name, dir_fd=dst_fd, follow_symlinks=False)
                    except FileNotFoundError:
                        taken = None
                    if taken is None or (taken.st_ino, taken.st_dev) != (
                            state.st_ino, state.st_dev):
                        if sweep == 0:
                            left.append((name, f"a different file of that name is "
                                               f"already in {dst_name}"))
                        continue
                except FileNotFoundError:
                    continue
                except OSError:
                    if sweep == 0:
                        left.append((name, "it could not be moved"))
                    continue
                # Only an ordinary file may arrive, and the source name goes
                # only if it is still the very file that arrived — a record
                # rewritten in that instant stays, and is not lost.
                try:
                    arrived = os.stat(name, dir_fd=dst_fd, follow_symlinks=False)
                    current = os.stat(name, dir_fd=src_fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if not stat.S_ISREG(arrived.st_mode):
                    # Swapped for a link or a pipe in the instant before it
                    # crossed. Take back the one name this call just made —
                    # and only while the source still holds the very same
                    # thing, so nothing is ever removed that has no other name.
                    if (arrived.st_ino, arrived.st_dev) == (current.st_ino, current.st_dev):
                        os.unlink(name, dir_fd=dst_fd)
                    if sweep == 0:
                        left.append((name, "it is not an ordinary file"))
                    continue
                if (arrived.st_ino, arrived.st_dev) != (current.st_ino, current.st_dev):
                    left.append((name, "it changed while it was being moved; the "
                                       f"newer one is still in {src_name}"))
                    continue
                try:
                    os.unlink(name, dir_fd=src_fd)
                except OSError:
                    left.append((name, "it now has a name in both places (one file, "
                                       f"nothing copied) and the one in {src_name} "
                                       "could not be taken away; run this again to finish"))
                    continue
                if name == filename:
                    picture_moved = True
                else:
                    moved.append(name)
        for folder_fd in (dst_fd, src_fd):
            try:
                os.fsync(folder_fd)
            except OSError:
                pass

        # --- Say what happened ---
        verb, back = ("Archived", "into") if to_archive else ("Restored", "back into")
        if picture_moved:
            lines = [f"{verb} {filename}: "
                     + (f"it and {len(moved)} file(s) that belong to it were"
                        if moved else "it was")
                     + f" moved {back} {dst_name}."]
        elif here is None:
            lines = [f"{filename} was already in {dst_name}. "
                     + (f"{len(moved)} file(s) of its were still in {src_name} and "
                        f"have now been brought across." if moved
                        else f"Nothing of its was left in {src_name}.")]
        else:
            lines = [f"{filename} could not be moved and is still in {src_name}; "
                     f"{len(moved)} file(s) of its went {back} {dst_name}. Run this "
                     f"again to finish, or ask the Steward to look at it."]
        if moved:
            lines.append("Moved with it: " + ", ".join(moved) + ".")
        for name, why in left:
            lines.append(f"Left in {src_name}: {name} — {why}.")
        if not scan_complete:
            lines.append(f"{src_name[0].upper() + src_name[1:]} holds more files than one "
                         f"pass can look through, so some saved answers may still be "
                         f"there; run this again for the same picture once it is smaller.")
        if to_archive:
            lines.append("Archiving is not deleting: the picture still shows in old "
                         "conversations, and image_restore brings it back.")
        return "\n".join(lines)
    except Exception as e:
        return f"Error filing image: {type(e).__name__}."

    finally:
        if lock_fd is not None:
            os.close(lock_fd)
        if archive_fd is not None:
            os.close(archive_fd)
        if root_fd is not None:
            os.close(root_fd)


def image_restore(filename: str) -> str:
    """Bring a picture back from your Archive into your room, together with
    everything that belongs to it: its prompt and details, its saved
    descriptions and focused answers, and your caption.

    Nothing is removed and nothing is ever overwritten: if your room already
    holds a different picture of that name, both stay where they are.
    Calling it again for the same picture is safe, and finishes anything an
    earlier call left behind.

    :param filename: A bare filename (no path components) of a picture in
                     your Archive. Must end in .png/.jpg/.jpeg/.webp.
    """
    import fcntl
    import hashlib
    import itertools
    import os
    import re
    import stat
    import time
    import unicodedata
    from pathlib import Path

    images_dir = Path("/mnt/vault/beings/__BEING__/Images")
    to_archive = False
    # ---- the move (identical in image_archive and image_restore) ----
    # Everything below is the same text in both tools; only `to_archive` above
    # differs. There is no destination argument and no path anywhere in it:
    # two pinned folders, one validated picture filename, and names derived
    # from that filename. Each file crosses by link-then-unlink, which cannot
    # overwrite (a name already taken refuses that one file) and cannot lose
    # (the source name goes only once the destination name exists). The
    # records cross first and the picture LAST, so whatever stops a call
    # part-way leaves a state that the same call, run again, completes.
    root_fd = None
    archive_fd = None
    lock_fd = None
    try:
        # --- Filename validation ---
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
        stem = ""
        for ext in allowed_exts:
            if filename.lower().endswith(ext):
                stem = filename[: -len(ext)]
                break
        if not stem:
            return (
                "Error: only a picture can be filed. Supported: "
                ".png .jpg .jpeg .webp"
            )

        # --- Pin the room, then the Archive inside it ---
        images_root = images_dir.resolve()
        if images_dir.is_symlink() or images_root != images_dir.absolute():
            return "Error: Images folder must not be a symlink."
        if not images_root.is_dir():
            return "Error: file not found in your Images folder."
        root_fd = os.open(str(images_root), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)

        # --- One filing call at a time in this room ---
        # Caption, archive and restore each look at what is there and then act
        # on it, and between the look and the act another of them could change
        # it: archive links a caption across, confirms both names are one
        # file, and a caption rewritten in that instant is what its unlink
        # then takes away. One advisory lock, held from here to the end of the
        # call, makes the three take turns. It is a stable file of its own —
        # everything that is filed gets replaced or moved, so none of it can
        # carry a lock — opened through the pinned room, never through a link,
        # with a bounded wait. Only these three take it: a description that
        # arrives late is already handled by running image_archive again.
        busy_room = (
            "Error: your Images folder could not be locked for filing, so "
            "nothing was changed. Tell the Steward."
        )
        try:
            lock_fd = os.open(
                ".image_file.lock",
                os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                0o664, dir_fd=root_fd)
        except OSError:
            return busy_room
        if not stat.S_ISREG(os.fstat(lock_fd).st_mode):
            return busy_room
        # Root runs these tools; the Steward's own account owns the room and
        # has to be able to take the same lock. Best-effort.
        try:
            lock_owner = os.fstat(root_fd)
            os.fchown(lock_fd, lock_owner.st_uid, lock_owner.st_gid)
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
                        "Error: another filing call is still at work in your "
                        "Images folder, so nothing was changed. Try again in "
                        "a moment."
                    )
                time.sleep(0.2)

        try:
            archive_stat = os.stat("Archive", dir_fd=root_fd, follow_symlinks=False)
        except FileNotFoundError:
            archive_stat = None
        if archive_stat is not None and not stat.S_ISDIR(archive_stat.st_mode):
            return (
                "Error: the Archive inside your Images folder is not a real "
                "folder, so nothing was moved. Ask the Steward to look at it."
            )
        if archive_stat is not None:
            archive_fd = os.open("Archive", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                 dir_fd=root_fd)

        # --- Where the picture is now ---
        try:
            in_room = os.stat(filename, dir_fd=root_fd, follow_symlinks=False)
        except FileNotFoundError:
            in_room = None
        in_archive = None
        if archive_fd is not None:
            try:
                in_archive = os.stat(filename, dir_fd=archive_fd, follow_symlinks=False)
            except FileNotFoundError:
                in_archive = None
        here, there = (in_room, in_archive) if to_archive else (in_archive, in_room)
        src_name, dst_name = (("your room", "your Archive") if to_archive
                              else ("your Archive", "your room"))
        if here is None and there is None:
            return f"Error: {filename} was not found in {src_name}."
        for state in (here, there):
            if state is not None and not stat.S_ISREG(state.st_mode):
                return (
                    f"Error: {filename} is not an ordinary file (a link, a "
                    f"pipe or a folder has that name), so nothing was moved. "
                    f"Ask the Steward to look at it."
                )
        if (here is not None and there is not None
                and (here.st_ino, here.st_dev) != (there.st_ino, there.st_dev)):
            return (
                f"Error: a different picture named {filename} is already in "
                f"{dst_name}, and nothing is ever overwritten, so nothing was "
                f"moved. Both are safe where they are."
            )

        # --- The Archive itself (made only once there is something to put in it) ---
        if archive_fd is None:
            if not to_archive:
                return f"Error: {filename} was not found in {src_name}."
            try:
                os.mkdir("Archive", 0o2775, dir_fd=root_fd)
            except FileExistsError:
                pass
            except OSError:
                return (
                    "Error: the Archive folder could not be made inside your "
                    "Images folder, so nothing was moved. Tell the Steward."
                )
            archive_fd = os.open("Archive", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                 dir_fd=root_fd)
        if to_archive:
            # These tools run as root; the room belongs to the Steward's
            # account, which also runs the upload route and the watcher. An
            # Archive left root-owned is one they can never tidy. Re-own it to
            # match the room on the OPENED descriptor — when this call made
            # it, or when an interrupted earlier call left it root's — and
            # otherwise leave its mode alone: a folder that is already the
            # owner's is theirs to set. Never recursive.
            room_owner = os.fstat(root_fd)
            archive_owner = os.fstat(archive_fd)
            if archive_stat is None or (archive_owner.st_uid, archive_owner.st_gid) != (
                    room_owner.st_uid, room_owner.st_gid):
                try:
                    os.fchown(archive_fd, room_owner.st_uid, room_owner.st_gid)
                    os.fchmod(archive_fd, 0o2775)
                except OSError:
                    pass
        src_fd, dst_fd = (root_fd, archive_fd) if to_archive else (archive_fd, root_fd)

        # --- Which names could belong to another picture ---
        # A stem-named record (<stem>.prompt.md, <stem>.meta.json, the old
        # <stem>.description.md) says nothing about WHICH picture it is for
        # when two pictures share the stem (a.png + a.jpg), in either folder.
        # Asked of the filesystem directly, name by name, so the answer is
        # exact however full the folder is. Same rule as the catalogue's.
        cases = lambda ext: ("." + "".join(combo) for combo in itertools.product(
            *((c, c.upper()) for c in ext[1:])))
        stem_rivals = {stem + cased for ext in allowed_exts for cased in cases(ext)}
        stem_rivals.discard(filename)
        stem_rivals.add(stem)
        name_rivals = {filename + cased for ext in allowed_exts for cased in cases(ext)}
        stem_shared = False
        name_shared = False
        for folder_fd in (src_fd, dst_fd):
            for rivals, which in ((stem_rivals, "stem"), (name_rivals, "name")):
                for rival in rivals:
                    if len(os.fsencode(rival)) > 255:
                        continue
                    try:
                        os.stat(rival, dir_fd=folder_fd, follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    if which == "stem":
                        stem_shared = True
                    else:
                        name_shared = True
        record_base = filename
        if len(os.fsencode(filename)) + len(".description-" + "0" * 20 + ".md") > 255:
            record_base = "image-" + hashlib.sha256(filename.encode("utf-8")).hexdigest()[:32]
        answer_name = re.compile(re.escape(record_base) + r"\.description-[0-9a-f]{20}\.md")

        moved = []
        left = []
        picture_moved = False
        scan_complete = True
        # Twice: the second pass brings across anything that was published
        # beside the picture while the first pass was running.
        for sweep in (0, 1):
            batch = []
            if not stem_shared:
                batch += [f"{stem}.prompt.md", f"{stem}.meta.json"]
            # The two description records whose NAME alone does not settle
            # whose they are: read the head, trust the Filename it carries.
            for name, plain_ok in ((f"{stem}.description.md", not stem_shared),
                                   (f"{record_base}.description.md", not name_shared)):
                if len(os.fsencode(name)) > 255 or name in batch:
                    continue
                try:
                    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                                 dir_fd=src_fd)
                except FileNotFoundError:
                    continue
                except OSError:
                    if sweep == 0:
                        left.append((name, "it is not an ordinary file"))
                    continue
                # Proven an ordinary file on the descriptor before a byte is
                # read: a folder or a pipe of that name is left, never opened
                # as a file and never waited on.
                try:
                    if not stat.S_ISREG(os.fstat(fd).st_mode):
                        if sweep == 0:
                            left.append((name, "it is not an ordinary file"))
                        continue
                    head = os.read(fd, 4097)
                finally:
                    os.close(fd)
                field = re.search(rb"^\*\*Filename:\*\* ([^\n]*)$",
                                  head.split(b"\n---\n", 1)[0], re.M)
                if field is not None and field.group(1).decode("utf-8", "replace") != filename:
                    if sweep == 0:
                        left.append((name, "it says it describes another picture"))
                    continue
                if field is None and not plain_ok:
                    if sweep == 0:
                        left.append((name, "another picture shares that name, so it "
                                           "can't be tied to either"))
                    continue
                batch.append(name)
            if stem_shared and sweep == 0:
                for name in (f"{stem}.prompt.md", f"{stem}.meta.json"):
                    try:
                        os.stat(name, dir_fd=src_fd, follow_symlinks=False)
                    except OSError:
                        continue
                    left.append((name, "another picture shares that name, so it "
                                       "can't be tied to either"))
            # Focused and other-model answers: exact names only, found by one
            # bounded pass over the folder's names. Never a pattern wider
            # than this picture's own record name.
            answers = []
            seen = 0
            with os.scandir(src_fd) as scan:
                for entry in scan:
                    seen += 1
                    if seen > 20000:
                        scan_complete = False
                        break
                    if answer_name.fullmatch(entry.name):
                        answers.append(entry.name)
            batch += sorted(answers)
            batch.append(f"{record_base}.caption.md")
            if sweep == 0 and here is not None:
                batch.append(filename)

            for name in batch:
                # A name too long for the filesystem cannot exist, and asking
                # after it is an error rather than a plain "not there".
                if len(os.fsencode(name)) > 255:
                    continue
                try:
                    state = os.stat(name, dir_fd=src_fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if not stat.S_ISREG(state.st_mode):
                    if sweep == 0:
                        left.append((name, "it is not an ordinary file"))
                    continue
                try:
                    os.link(name, name, src_dir_fd=src_fd, dst_dir_fd=dst_fd,
                            follow_symlinks=False)
                except FileExistsError:
                    # Either an earlier call got as far as the link and no
                    # further (same file on both sides: finish it), or the
                    # name is genuinely taken (refuse this one file).
                    try:
                        taken = os.stat(name, dir_fd=dst_fd, follow_symlinks=False)
                    except FileNotFoundError:
                        taken = None
                    if taken is None or (taken.st_ino, taken.st_dev) != (
                            state.st_ino, state.st_dev):
                        if sweep == 0:
                            left.append((name, f"a different file of that name is "
                                               f"already in {dst_name}"))
                        continue
                except FileNotFoundError:
                    continue
                except OSError:
                    if sweep == 0:
                        left.append((name, "it could not be moved"))
                    continue
                # Only an ordinary file may arrive, and the source name goes
                # only if it is still the very file that arrived — a record
                # rewritten in that instant stays, and is not lost.
                try:
                    arrived = os.stat(name, dir_fd=dst_fd, follow_symlinks=False)
                    current = os.stat(name, dir_fd=src_fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if not stat.S_ISREG(arrived.st_mode):
                    # Swapped for a link or a pipe in the instant before it
                    # crossed. Take back the one name this call just made —
                    # and only while the source still holds the very same
                    # thing, so nothing is ever removed that has no other name.
                    if (arrived.st_ino, arrived.st_dev) == (current.st_ino, current.st_dev):
                        os.unlink(name, dir_fd=dst_fd)
                    if sweep == 0:
                        left.append((name, "it is not an ordinary file"))
                    continue
                if (arrived.st_ino, arrived.st_dev) != (current.st_ino, current.st_dev):
                    left.append((name, "it changed while it was being moved; the "
                                       f"newer one is still in {src_name}"))
                    continue
                try:
                    os.unlink(name, dir_fd=src_fd)
                except OSError:
                    left.append((name, "it now has a name in both places (one file, "
                                       f"nothing copied) and the one in {src_name} "
                                       "could not be taken away; run this again to finish"))
                    continue
                if name == filename:
                    picture_moved = True
                else:
                    moved.append(name)
        for folder_fd in (dst_fd, src_fd):
            try:
                os.fsync(folder_fd)
            except OSError:
                pass

        # --- Say what happened ---
        verb, back = ("Archived", "into") if to_archive else ("Restored", "back into")
        if picture_moved:
            lines = [f"{verb} {filename}: "
                     + (f"it and {len(moved)} file(s) that belong to it were"
                        if moved else "it was")
                     + f" moved {back} {dst_name}."]
        elif here is None:
            lines = [f"{filename} was already in {dst_name}. "
                     + (f"{len(moved)} file(s) of its were still in {src_name} and "
                        f"have now been brought across." if moved
                        else f"Nothing of its was left in {src_name}.")]
        else:
            lines = [f"{filename} could not be moved and is still in {src_name}; "
                     f"{len(moved)} file(s) of its went {back} {dst_name}. Run this "
                     f"again to finish, or ask the Steward to look at it."]
        if moved:
            lines.append("Moved with it: " + ", ".join(moved) + ".")
        for name, why in left:
            lines.append(f"Left in {src_name}: {name} — {why}.")
        if not scan_complete:
            lines.append(f"{src_name[0].upper() + src_name[1:]} holds more files than one "
                         f"pass can look through, so some saved answers may still be "
                         f"there; run this again for the same picture once it is smaller.")
        if to_archive:
            lines.append("Archiving is not deleting: the picture still shows in old "
                         "conversations, and image_restore brings it back.")
        return "\n".join(lines)
    except Exception as e:
        return f"Error filing image: {type(e).__name__}."

    finally:
        if lock_fd is not None:
            os.close(lock_fd)
        if archive_fd is not None:
            os.close(archive_fd)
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
    """Check whether /mnt/vault/beings/<being>.yaml contains 'status: archived'."""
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
    """Extract func source; rewrite the def line; substitute __BEING__."""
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
    src = src.replace(BEING_PLACEHOLDER, being)
    return src


# --- Main ------------------------------------------------------------------

# All six tools embed the per-being Images path; all need __BEING__.
TOOL_FUNCS = (
    image_generate,
    image_list,
    image_describe,
    image_generate_comfyui,
    image_describe_google,
    image_generate_google,
)

# The filing tools are NOT in TOOL_FUNCS, on purpose. TOOL_FUNCS is exactly
# what a full run of this CLI upserts AND ATTACHES, so adding them there would
# hand caption/archive/restore to every being the CLI is next run against —
# a change to existing beings nobody chose. Group membership is decided
# elsewhere anyway (provisioner.CUSTOM_GROUPS names function objects; it never
# reads this tuple), so they get a tuple of their own for the optional
# `image_file` group to name. The CLI's detach step takes exact names from
# TOOL_FUNCS, so a being that carries these keeps them across a full run.
FILE_TOOL_FUNCS = (
    image_caption,
    image_archive,
    image_restore,
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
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
    parser.add_argument(
        "--comfyui-only",
        action="store_true",
        help="Register/refresh only image_generate_comfyui_<being>; "
             "leave existing OpenAI/Ollama image tools attached and "
             "untouched.",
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

    # --comfyui-only narrows both registration and detach scope so the
    # existing OpenAI/Ollama image tools stay attached and untouched.
    if args.comfyui_only:
        tool_funcs = (image_generate_comfyui,)
    else:
        tool_funcs = TOOL_FUNCS

    print(f"being:            {being!r}")
    print(f"sanitized ident:  {being_ident!r}")
    print(f"Images dir:       {images_dir}")
    print(f"mode:             {'DRY-RUN' if dry_run else 'LIVE'}")
    print(f"scope:            "
          f"{'COMFYUI-ONLY' if args.comfyui_only else 'ALL image tools'}")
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

    # Render every tool's source up front — validates the def-line rewrite
    # and placeholder rules with no API calls.
    rendered: list[tuple[str, str]] = []
    for func in tool_funcs:
        src = render_source(func, being=being, being_ident=being_ident)
        name = f"{func.__name__}_{being_ident}"
        rendered.append((name, src))
    # Detach scope IS re-attach scope: exactly the names this run will put
    # back (the register_robot_tools idiom), never an `image_*_<ident>`
    # pattern. A sibling registrar's tools (image_describe_mistral_<ident>, …)
    # and any image group this module does not re-attach match that pattern
    # too, and a full run used to strip them from the being for good.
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
            print(f"  {name:<40s} [DRY-RUN] would upsert + attach")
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

    # --- Step 2: detach this run's own tools from the agent (exact names) ---
    # Dedup by tool ID — Letta 0.16.7 can return duplicate rows.
    print("[2] detach this run's tools from agent (exact names)")
    attached_raw = client.agents.tools.list(agent_id=agent_id, limit=1000)
    seen_ids: set[str] = set()
    attached_unique = []
    for t in attached_raw:
        tid = getattr(t, "id", None)
        if tid and tid not in seen_ids:
            seen_ids.add(tid)
            attached_unique.append(t)
    to_detach = [t for t in attached_unique
                 if getattr(t, "name", None) in rendered_names]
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

    # --- Step 4: attach to agent ---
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
        print(f"  {t.name:<40s} [DETACHED]")
    for name, _ in rendered:
        d = results[name]
        print(f"  {name:<40s} [{d['reg']}]  [{d['att']}]")
    print()
    print("Done.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
