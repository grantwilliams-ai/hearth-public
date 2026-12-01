#!/usr/bin/env python3
"""The desk robot — register the per-being robot tool packets [ROBOT-01].

Grant's desk robot (a Stack-chan) is driven by the Robot Line, a separate
host service. These tools let a being who lives in the Hearth use it: turn or
nod its head, set its light, change its face, show a picture, ask how it is.
Five packets, ONE tool each, so a being carries only the packets the Steward
attaches (tool schemas are the per-turn cost — HEARTH_STATE §6). All five are
OFF by default: none is in BEING_BUNDLE; each is its own opt-in bundle
(provisioner.CUSTOM_GROUPS + tool_manager.TOOL_CATALOG), attached per being in
the Well-Being Center — a packet missing from those two maps can be registered
by this CLI but not attached from the Center.

  - robot_move_<ident>(action)       POST /hearth/v1/move  {being, action}
  - robot_light_<ident>(color)       POST /hearth/v1/light {being, color}
  - robot_face_<ident>(expression)   POST /hearth/v1/face  {being, expression}
  - robot_picture_<ident>(filename, keep=False) POST /hearth/v1/picture
    {being, filename, data_b64, set_default}, or {being, clear, set_default}
  - robot_status_<ident>()           GET  /hearth/v1/status?being=<name>

The Robot Line answers every call with
    {"ok": bool, "said": "<one kind sentence>", "robot": <name|null>,
     "state": "idle|listening|thinking|speaking|offline|off|not_assigned|
               not_allowed|busy|rate_limited"}
and move/light/face hand `said` back to the being as plain text — never a raw JSON
dump, never a stack trace. A missing token, a sleeping robot, a timeout, or a
refused connection each come back as one kind sentence too. A picture reply
carries one extra field, `outcome`, from a fixed list (shown / shown_kept /
shown_not_kept / face / face_forgot / face_not_forgotten / refused_not_image /
refused_too_big / refused_convert / refused_pictures_off / not_confirmed); the
picture tool maps that code to a STATIC sentence and never reads `said`, so no
reflected image bytes or caller text can reach history. A Robot Line that
predates the field sends no `outcome` at all: its ok:true on a 2xx still reads
as success, since that is the only success signal it has. An outcome that is
PRESENT but unknown is a newer host saying something this tool cannot read, so
it falls through to `state` and then to honest uncertainty, never to "done".
A status reply adds `screen` — face | picture | resting_picture | unknown, the
host's LAST CONFIRMED knowledge and never whose picture it is. robot_status
maps state and screen to static sentences too, and mentions the screen only
while the robot is awake and assigned to this being.

WHO MAY MOVE THE ROBOT is the Robot Line's decision, not the tool's: a being
may move only the robot it is currently assigned to ("wearing"). The tool only
identifies itself — the being's Hearth name is BAKED INTO THE SOURCE at
registration via the __BEING__ placeholder, never taken from a model-supplied
argument.

Door + secret: the tool reaches the Robot Line at
http://host.docker.internal:8814 — from inside the Letta container that is the
docker bridge (the compose file maps host.docker.internal to host-gateway),
where the Robot Line's Hearth door listens on 172.17.0.1:8814 only. The Bearer
token is read from os.environ["ROBOT_LINE_TOKEN"] AT CALL TIME (the Letta
container receives it from .env.letta via the compose env_file — the same
call-time pattern the image tools use for GEMINI_API_KEY). It is never baked
into tool source, never printed, never returned. Proxy env vars are ignored
and no redirect is ever followed (urllib would copy the Authorization header
onto the redirect target): all five tools reach that one door directly.

Tool bodies are SELF-CONTAINED (Letta runs them in its sandbox, which does not
have this repo on its path): stdlib only (json, os, urllib), all imports inside
the body, no nested defs (Letta's registrar walks every def in the source).
The move/light/face bodies share IDENTICAL call logic below their "the call" marker; only
the constants above it differ (probes/probe_robot_tools_units.py pins that).

Test-only override: HEARTH_ROBOT_LINE_TEST_URL points a tool at an in-process
fake Robot Line for the hermetic units. It is honoured ONLY for a loopback
"http://127.0.0.1:<port>" URL, so it can never carry the token off the machine;
inside the Letta container loopback is the container itself, so a stray setting
there simply reads as "the robot didn't answer".

Prefer the Well-Being Center (Tools tab) to attach or detach a packet — it also
records the being's desired state in its manifest (`tool_bundles:`). This CLI is
the session / repair path, like every other registrar, and does not write the
manifest.

Usage:
    .venv/bin/python scripts/register_robot_tools.py --being <name> --packet robot_move
    .venv/bin/python scripts/register_robot_tools.py --being <name> \\
        --packet robot_light --packet robot_face --dry-run

Safety:
    - Reads agent_id from /mnt/vault/beings/<being>.yaml (HR-011 top-level only)
    - Refuses to run against a being whose yaml has 'status: archived'
    - Detaches only this being's copies of the selected packets (exact names),
      then upserts (source refreshed) and re-attaches them — idempotent
    - Never deletes tools from the global registry
    - Writes no files: pictures read existing Images files only (at most 8 MiB)
    - --dry-run makes no Letta API calls and no filesystem changes
    - The token is never read, printed, or rendered by this script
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
# BEING_PLACEHOLDER with the being's Hearth name. Each function is fully
# self-contained: all imports inside the body, no module-level dependencies.

def robot_move(action: str) -> str:
    """Move the desk robot's head; works while it's awake and assigned to you.

    Look somewhere, or make a small gesture. The robot wakes when Grant taps
    it; if it's asleep or assigned to someone else, you'll be told so.

    :param action: One of: look_at_grant, look_center, look_left,
        look_right, look_up, look_down, nod, shake, tilt, bow.
    """
    import json
    import os
    import urllib.error
    import urllib.request

    being = "__BEING__"
    endpoint = "/hearth/v1/move"
    field = "action"
    allowed = ("look_at_grant", "look_center", "look_left", "look_right",
               "look_up", "look_down", "nod", "shake", "tilt", "bow")
    invalid_lead = "The robot can't do"
    raw_value = action

    # ---- the call (identical in all three robot tools) ----
    base_url = "http://host.docker.internal:8814"
    # The host's slowest honest answer is a nod or a shake: one angle read
    # (up to 3 s) + four acknowledged steps at 3 s each + 1.06 s of animation
    # sleeps ~= 16 s. At 10 s this tool called a visibly moving head "asleep",
    # and the retry then met a busy robot. 20 s covers the gesture and still
    # sits far inside Letta's 180 s tool kill.
    timeout_s = 20.0
    asleep = ("The robot didn't answer — it may be asleep. "
              "Grant can tap it to wake it.")
    unsure = "The robot didn't answer in time; it may still be finishing."
    not_set_up = ("The robot isn't set up for tools yet — "
                  "Grant can switch this on.")
    unclear = "The robot answered, but its reply wasn't clear."
    fallback = "The robot couldn't do that just now."
    by_state = {
        "offline": asleep,
        "off": "The robot is switched off for now.",
        "not_assigned": "The robot isn't assigned to you right now.",
        "not_allowed": "The robot can't do that right now.",
        "busy": "The robot is busy just now — try again in a moment.",
        "rate_limited": ("The robot needs a short pause between requests — "
                         "try again in a moment."),
    }
    try:
        text = raw_value if isinstance(raw_value, str) else ""
        value = "_".join(text.replace("-", " ").lower().split())
        if value not in allowed:
            shown = "".join(ch for ch in text.strip()[:40] if ch.isprintable())
            lead = (invalid_lead + " '" + shown + "'. ") if shown else ""
            return lead + "Choose one of: " + ", ".join(allowed) + "."

        # Read at call time; never baked into this source, never returned.
        token = os.environ.get("ROBOT_LINE_TOKEN", "").strip()
        if not token:
            return not_set_up

        # Test-only door for the hermetic units: exactly "http://127.0.0.1:<port>"
        # and nothing else (no path, no userinfo), so the token can never
        # leave the machine this way.
        test_url = os.environ.get("HEARTH_ROBOT_LINE_TEST_URL", "").strip()
        test_port = test_url[len("http://127.0.0.1:"):].rstrip("/")
        if (test_url.startswith("http://127.0.0.1:") and test_port.isascii()
                and test_port.isdigit() and len(test_port) <= 5):
            base_url = "http://127.0.0.1:" + test_port

        body = json.dumps({"being": being, field: value}).encode("utf-8")
        req = urllib.request.Request(
            base_url + endpoint, data=body, method="POST",
            headers={"Authorization": "Bearer " + token,
                     "Content-Type": "application/json"})
        # Direct connection, and no redirects. An http_proxy in the
        # environment must never reroute (or see) this call, and urllib
        # copies the Authorization header onto a redirected request — so a
        # 30x must never be followed with the token in hand. The bridge door
        # never redirects; if one ever arrived it reads as a failed call.
        opener = urllib.request.OpenerDirector()
        for handler in (urllib.request.ProxyHandler({}), urllib.request.HTTPHandler(),
                        urllib.request.HTTPDefaultErrorHandler(), urllib.request.HTTPErrorProcessor()):
            opener.add_handler(handler)
        status = 0
        raw = b""
        try:
            with opener.open(req, timeout=timeout_s) as resp:
                status = int(getattr(resp, "status", 0) or 0)
                raw = resp.read(65536)
        except urllib.error.HTTPError as e:
            status = int(e.code or 0)
            try:
                raw = e.read(65536)
            except Exception:
                raw = b""
            finally:
                try:
                    e.close()
                except Exception:
                    pass
        except TimeoutError:
            # The request was already on the wire when the answer ran out of
            # time, so the robot may be mid-gesture. Say so, and never retry:
            # a second request could repeat a move that is already happening.
            return unsure
        except (urllib.error.URLError, OSError):
            # Nothing was reached at all — refused, unreachable, or a connect
            # that timed out (urllib wraps that one in URLError).
            return asleep

        try:
            data = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            data = None
        if isinstance(data, dict):
            said = data.get("said")
            if isinstance(said, str):
                said = " ".join(
                    "".join(ch for ch in said if ch.isprintable() or ch.isspace())
                    .split())
                if said:
                    return said[:300]
            state = data.get("state")
            if isinstance(state, str) and state in by_state:
                return by_state[state]
            if data.get("ok") is True:
                return "Done."
            if data.get("ok") is False:
                return fallback
        if status in (401, 403):
            return not_set_up
        if status == 429:
            return by_state["rate_limited"]
        if 200 <= status < 300:
            return unclear
        return fallback
    except Exception:
        return fallback


def robot_light(color: str) -> str:
    """Set the desk robot's light; works while it's awake and assigned to you.

    Strong colours only, or off. The robot wakes when Grant taps it; if it's
    asleep or assigned to someone else, you'll be told so.

    :param color: One of: red, orange, yellow, green, blue, white, off.
    """
    import json
    import os
    import urllib.error
    import urllib.request

    being = "__BEING__"
    endpoint = "/hearth/v1/light"
    field = "color"
    allowed = ("red", "orange", "yellow", "green", "blue", "white", "off")
    invalid_lead = "The light can't be"
    raw_value = color

    # ---- the call (identical in all three robot tools) ----
    base_url = "http://host.docker.internal:8814"
    # The host's slowest honest answer is a nod or a shake: one angle read
    # (up to 3 s) + four acknowledged steps at 3 s each + 1.06 s of animation
    # sleeps ~= 16 s. At 10 s this tool called a visibly moving head "asleep",
    # and the retry then met a busy robot. 20 s covers the gesture and still
    # sits far inside Letta's 180 s tool kill.
    timeout_s = 20.0
    asleep = ("The robot didn't answer — it may be asleep. "
              "Grant can tap it to wake it.")
    unsure = "The robot didn't answer in time; it may still be finishing."
    not_set_up = ("The robot isn't set up for tools yet — "
                  "Grant can switch this on.")
    unclear = "The robot answered, but its reply wasn't clear."
    fallback = "The robot couldn't do that just now."
    by_state = {
        "offline": asleep,
        "off": "The robot is switched off for now.",
        "not_assigned": "The robot isn't assigned to you right now.",
        "not_allowed": "The robot can't do that right now.",
        "busy": "The robot is busy just now — try again in a moment.",
        "rate_limited": ("The robot needs a short pause between requests — "
                         "try again in a moment."),
    }
    try:
        text = raw_value if isinstance(raw_value, str) else ""
        value = "_".join(text.replace("-", " ").lower().split())
        if value not in allowed:
            shown = "".join(ch for ch in text.strip()[:40] if ch.isprintable())
            lead = (invalid_lead + " '" + shown + "'. ") if shown else ""
            return lead + "Choose one of: " + ", ".join(allowed) + "."

        # Read at call time; never baked into this source, never returned.
        token = os.environ.get("ROBOT_LINE_TOKEN", "").strip()
        if not token:
            return not_set_up

        # Test-only door for the hermetic units: exactly "http://127.0.0.1:<port>"
        # and nothing else (no path, no userinfo), so the token can never
        # leave the machine this way.
        test_url = os.environ.get("HEARTH_ROBOT_LINE_TEST_URL", "").strip()
        test_port = test_url[len("http://127.0.0.1:"):].rstrip("/")
        if (test_url.startswith("http://127.0.0.1:") and test_port.isascii()
                and test_port.isdigit() and len(test_port) <= 5):
            base_url = "http://127.0.0.1:" + test_port

        body = json.dumps({"being": being, field: value}).encode("utf-8")
        req = urllib.request.Request(
            base_url + endpoint, data=body, method="POST",
            headers={"Authorization": "Bearer " + token,
                     "Content-Type": "application/json"})
        # Direct connection, and no redirects. An http_proxy in the
        # environment must never reroute (or see) this call, and urllib
        # copies the Authorization header onto a redirected request — so a
        # 30x must never be followed with the token in hand. The bridge door
        # never redirects; if one ever arrived it reads as a failed call.
        opener = urllib.request.OpenerDirector()
        for handler in (urllib.request.ProxyHandler({}), urllib.request.HTTPHandler(),
                        urllib.request.HTTPDefaultErrorHandler(), urllib.request.HTTPErrorProcessor()):
            opener.add_handler(handler)
        status = 0
        raw = b""
        try:
            with opener.open(req, timeout=timeout_s) as resp:
                status = int(getattr(resp, "status", 0) or 0)
                raw = resp.read(65536)
        except urllib.error.HTTPError as e:
            status = int(e.code or 0)
            try:
                raw = e.read(65536)
            except Exception:
                raw = b""
            finally:
                try:
                    e.close()
                except Exception:
                    pass
        except TimeoutError:
            # The request was already on the wire when the answer ran out of
            # time, so the robot may be mid-gesture. Say so, and never retry:
            # a second request could repeat a move that is already happening.
            return unsure
        except (urllib.error.URLError, OSError):
            # Nothing was reached at all — refused, unreachable, or a connect
            # that timed out (urllib wraps that one in URLError).
            return asleep

        try:
            data = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            data = None
        if isinstance(data, dict):
            said = data.get("said")
            if isinstance(said, str):
                said = " ".join(
                    "".join(ch for ch in said if ch.isprintable() or ch.isspace())
                    .split())
                if said:
                    return said[:300]
            state = data.get("state")
            if isinstance(state, str) and state in by_state:
                return by_state[state]
            if data.get("ok") is True:
                return "Done."
            if data.get("ok") is False:
                return fallback
        if status in (401, 403):
            return not_set_up
        if status == 429:
            return by_state["rate_limited"]
        if 200 <= status < 300:
            return unclear
        return fallback
    except Exception:
        return fallback


def robot_face(expression: str) -> str:
    """Change the desk robot's face; works while it's awake and assigned to you.

    "sleepy" also lowers its head, as if dozing. The robot wakes when Grant
    taps it; if it's asleep or assigned to someone else, you'll be told so.

    :param expression: One of: neutral, happy, sad, angry, sleepy, doubtful.
    """
    import json
    import os
    import urllib.error
    import urllib.request

    being = "__BEING__"
    endpoint = "/hearth/v1/face"
    field = "expression"
    allowed = ("neutral", "happy", "sad", "angry", "sleepy", "doubtful")
    invalid_lead = "The robot has no face called"
    raw_value = expression

    # ---- the call (identical in all three robot tools) ----
    base_url = "http://host.docker.internal:8814"
    # The host's slowest honest answer is a nod or a shake: one angle read
    # (up to 3 s) + four acknowledged steps at 3 s each + 1.06 s of animation
    # sleeps ~= 16 s. At 10 s this tool called a visibly moving head "asleep",
    # and the retry then met a busy robot. 20 s covers the gesture and still
    # sits far inside Letta's 180 s tool kill.
    timeout_s = 20.0
    asleep = ("The robot didn't answer — it may be asleep. "
              "Grant can tap it to wake it.")
    unsure = "The robot didn't answer in time; it may still be finishing."
    not_set_up = ("The robot isn't set up for tools yet — "
                  "Grant can switch this on.")
    unclear = "The robot answered, but its reply wasn't clear."
    fallback = "The robot couldn't do that just now."
    by_state = {
        "offline": asleep,
        "off": "The robot is switched off for now.",
        "not_assigned": "The robot isn't assigned to you right now.",
        "not_allowed": "The robot can't do that right now.",
        "busy": "The robot is busy just now — try again in a moment.",
        "rate_limited": ("The robot needs a short pause between requests — "
                         "try again in a moment."),
    }
    try:
        text = raw_value if isinstance(raw_value, str) else ""
        value = "_".join(text.replace("-", " ").lower().split())
        if value not in allowed:
            shown = "".join(ch for ch in text.strip()[:40] if ch.isprintable())
            lead = (invalid_lead + " '" + shown + "'. ") if shown else ""
            return lead + "Choose one of: " + ", ".join(allowed) + "."

        # Read at call time; never baked into this source, never returned.
        token = os.environ.get("ROBOT_LINE_TOKEN", "").strip()
        if not token:
            return not_set_up

        # Test-only door for the hermetic units: exactly "http://127.0.0.1:<port>"
        # and nothing else (no path, no userinfo), so the token can never
        # leave the machine this way.
        test_url = os.environ.get("HEARTH_ROBOT_LINE_TEST_URL", "").strip()
        test_port = test_url[len("http://127.0.0.1:"):].rstrip("/")
        if (test_url.startswith("http://127.0.0.1:") and test_port.isascii()
                and test_port.isdigit() and len(test_port) <= 5):
            base_url = "http://127.0.0.1:" + test_port

        body = json.dumps({"being": being, field: value}).encode("utf-8")
        req = urllib.request.Request(
            base_url + endpoint, data=body, method="POST",
            headers={"Authorization": "Bearer " + token,
                     "Content-Type": "application/json"})
        # Direct connection, and no redirects. An http_proxy in the
        # environment must never reroute (or see) this call, and urllib
        # copies the Authorization header onto a redirected request — so a
        # 30x must never be followed with the token in hand. The bridge door
        # never redirects; if one ever arrived it reads as a failed call.
        opener = urllib.request.OpenerDirector()
        for handler in (urllib.request.ProxyHandler({}), urllib.request.HTTPHandler(),
                        urllib.request.HTTPDefaultErrorHandler(), urllib.request.HTTPErrorProcessor()):
            opener.add_handler(handler)
        status = 0
        raw = b""
        try:
            with opener.open(req, timeout=timeout_s) as resp:
                status = int(getattr(resp, "status", 0) or 0)
                raw = resp.read(65536)
        except urllib.error.HTTPError as e:
            status = int(e.code or 0)
            try:
                raw = e.read(65536)
            except Exception:
                raw = b""
            finally:
                try:
                    e.close()
                except Exception:
                    pass
        except TimeoutError:
            # The request was already on the wire when the answer ran out of
            # time, so the robot may be mid-gesture. Say so, and never retry:
            # a second request could repeat a move that is already happening.
            return unsure
        except (urllib.error.URLError, OSError):
            # Nothing was reached at all — refused, unreachable, or a connect
            # that timed out (urllib wraps that one in URLError).
            return asleep

        try:
            data = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            data = None
        if isinstance(data, dict):
            said = data.get("said")
            if isinstance(said, str):
                said = " ".join(
                    "".join(ch for ch in said if ch.isprintable() or ch.isspace())
                    .split())
                if said:
                    return said[:300]
            state = data.get("state")
            if isinstance(state, str) and state in by_state:
                return by_state[state]
            if data.get("ok") is True:
                return "Done."
            if data.get("ok") is False:
                return fallback
        if status in (401, 403):
            return not_set_up
        if status == 429:
            return by_state["rate_limited"]
        if 200 <= status < 300:
            return unclear
        return fallback
    except Exception:
        return fallback


def robot_picture(filename: str, keep: bool = False) -> str:
    """Show a picture on the desk robot, while awake and assigned to you.

    :param filename: Original PNG/JPG/JPEG/WebP filename from your Images
        folder, or 'face' to return to the face. Maximum image size: 8 MiB.
    :param keep: Also keep this picture as this robot's resting picture.
        With 'face', forget its resting picture. Shared robots share this default.
    """
    import base64
    import json
    import os
    import re
    import stat
    import urllib.error
    import urllib.request

    being = "__BEING__"
    endpoint = "/hearth/v1/picture"
    base_url = "http://host.docker.internal:8814"
    timeout_s = 50.0  # host conversion (20s) + display acknowledgement (15s)
    max_bytes = 8 * 1024 * 1024
    home = "/mnt/vault/beings/__BEING__"
    name_pattern = r"[^./\\][^/\\]*\.(?:png|jpg|jpeg|webp)"
    # A being cannot see the robot's screen, so uncertainty never asks it to
    # look: it says what is unknown and leaves the looking to Grant.
    fallback = ("The robot didn't say what happened with the picture; part of it "
                "may have completed. Grant can look at its screen.")
    uncertain = ("The robot didn't confirm the picture request in time; it may "
                 "still have completed. Grant can look at its screen.")
    not_set_up = "The robot isn't set up for tools yet — Grant can switch this on."
    unreachable = ("The robot didn't answer — it may be asleep. "
                   "Grant can tap it to wake it.")
    # The host names the result with an `outcome` code from a fixed list; this
    # tool turns each one into a static sentence and never forwards host text.
    # Only refused_* may say nothing happened; only not_confirmed (and an
    # outcome this tool doesn't know) may leave the outcome open.
    by_outcome = {
        "shown": "The robot is showing your picture.",
        "shown_kept": ("The robot is showing your picture, and it is this "
                       "robot's resting picture now."),
        "shown_not_kept": ("The robot is showing your picture, but it couldn't "
                           "be saved as the resting picture."),
        "face": "The robot is showing its face again.",
        "face_forgot": ("The robot is showing its face again, and its resting "
                        "picture has been forgotten."),
        "face_not_forgotten": ("The robot is showing its face again, but its "
                               "resting picture couldn't be forgotten."),
        "refused_not_image": ("That file isn't a picture the robot can show — "
                              "nothing was sent to it."),
        "refused_too_big": ("That picture is too large for the robot — nothing "
                            "was sent to it."),
        "refused_convert": ("That picture couldn't be prepared for the robot's "
                            "screen — nothing was sent to it."),
        "refused_pictures_off": ("Pictures are switched off for the robot just "
                                 "now — nothing was sent to it."),
        "not_confirmed": uncertain,
    }
    by_state = {
        "offline": "The robot is asleep or offline; Grant can tap it to wake it.",
        "off": "The robot is switched off for now.",
        "not_assigned": "The robot isn't assigned to you right now.",
        "not_allowed": "The robot can't accept that picture request right now.",
        "busy": "The robot is busy just now — try again in a moment.",
        "rate_limited": "The robot needs a short pause between picture requests.",
    }
    try:
        if not isinstance(keep, bool):
            return "Please set keep to true or false."
        if not isinstance(filename, str) or (filename != "face" and (
                len(filename) > 200 or ".." in filename or not filename.isprintable()
                or not re.fullmatch(name_pattern, filename, re.I))):
            return ("Please use an original PNG, JPG, JPEG or WebP filename from "
                    "your Images folder, without a path, or 'face'.")
        token = os.environ.get("ROBOT_LINE_TOKEN", "").strip()
        if not token:
            return not_set_up
        payload = {"being": being, "set_default": keep}
        if filename == "face":
            payload["clear"] = True  # no image access for either face operation
        else:
            # Reject linked home/Images roots and linked files. Directory-relative
            # opens pin the checked folder; O_NOFOLLOW also closes the file race.
            if os.path.realpath(home) != home:
                return "Your Images folder isn't available safely right now."
            home_fd = images_fd = file_fd = None
            try:
                home_fd = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                images_fd = os.open("Images", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                    dir_fd=home_fd)
                try:
                    file_fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                                      dir_fd=images_fd)
                except FileNotFoundError:
                    recent = []
                    # A short, bounded hint using only regular, safe filenames.
                    with os.scandir(images_fd) as entries:
                        for index, entry in enumerate(entries):
                            if index >= 1000:
                                break
                            if (len(entry.name) <= 200 and ".." not in entry.name
                                    and entry.name.isprintable()
                                    and re.fullmatch(name_pattern, entry.name, re.I)):
                                try:
                                    info = entry.stat(follow_symlinks=False)
                                    if stat.S_ISREG(info.st_mode) and 0 < info.st_size <= max_bytes:
                                        recent.append((info.st_mtime, entry.name))
                                except OSError:
                                    pass
                    recent.sort(reverse=True)
                    hint = ", ".join(name for _, name in recent[:5])
                    return ("That file wasn't found in your Images folder."
                            + (" Recent image names: " + hint + "." if hint else ""))
                with os.fdopen(file_fd, "rb") as image_file:
                    file_fd = None  # the file object now owns the descriptor
                    info = os.fstat(image_file.fileno())
                    if not stat.S_ISREG(info.st_mode):
                        return "Please choose a regular image file in your Images folder."
                    if info.st_size > max_bytes:
                        return "That picture is too large for the robot; choose one at most 8 MiB."
                    raw_image = image_file.read(max_bytes + 1)
                if not raw_image:
                    return "That image file is empty; please choose another picture."
                if len(raw_image) > max_bytes:
                    return "That picture is too large for the robot; choose one at most 8 MiB."
            except OSError:
                return "That picture couldn't be read safely from your Images folder."
            finally:
                if file_fd is not None:
                    os.close(file_fd)
                if images_fd is not None:
                    os.close(images_fd)
                if home_fd is not None:
                    os.close(home_fd)
            payload.update(filename=filename, data_b64=base64.b64encode(raw_image).decode("ascii"))

        # Same loopback-only hermetic test door as the other robot tools.
        test_url = os.environ.get("HEARTH_ROBOT_LINE_TEST_URL", "").strip()
        test_port = test_url[len("http://127.0.0.1:"):].rstrip("/")
        if (test_url.startswith("http://127.0.0.1:") and test_port.isascii()
                and test_port.isdigit() and len(test_port) <= 5):
            base_url = "http://127.0.0.1:" + test_port
        req = urllib.request.Request(
            base_url + endpoint, data=json.dumps(payload).encode("utf-8"), method="POST",
            headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
        # Deliberately omit redirects: neither image bytes nor the Bearer token
        # may follow a host response to another address.
        opener = urllib.request.OpenerDirector()
        for handler in (urllib.request.ProxyHandler({}), urllib.request.HTTPHandler(),
                        urllib.request.HTTPDefaultErrorHandler(), urllib.request.HTTPErrorProcessor()):
            opener.add_handler(handler)
        status = 0
        raw = b""
        try:
            with opener.open(req, timeout=timeout_s) as resp:
                status = int(getattr(resp, "status", 0) or 0)
                raw = resp.read(65536)
        except urllib.error.HTTPError as exc:
            status = int(exc.code or 0)
            # Guarded like the other three tools: a body that won't read must
            # not throw away the status, which is what names the kind sentence.
            try:
                raw = exc.read(65536)
            except Exception:
                raw = b""
            finally:
                try:
                    exc.close()
                except Exception:
                    pass
        except TimeoutError:
            # The request was on the wire when the answer ran out of time, so
            # the picture may still go up. No automatic retry: the first
            # request may complete.
            return uncertain
        except urllib.error.URLError:
            # Nothing was reached at all — refused, unreachable, or a send that
            # never finished (urllib wraps those in URLError), so the host
            # cannot have acted on a whole request. Same sentence the move,
            # light and face tools use for a door that did not answer.
            return unreachable
        except OSError:
            return uncertain
        if status in (401, 403):
            return not_set_up
        if status == 413:
            return "That picture is too large for the robot; please choose a smaller image."
        if status == 429:
            return by_state["rate_limited"]
        try:
            data = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            data = None
        # Never forward arbitrary host text: `said` is not read at all here, so
        # even a malformed reply reflecting the request cannot put image bytes
        # or the token into conversation history. Only the two fixed
        # vocabularies below choose a sentence.
        if isinstance(data, dict):
            outcome = data.get("outcome")
            if isinstance(outcome, str):
                if outcome in by_outcome:
                    return by_outcome[outcome]
                # A newer host naming something this tool doesn't know: never
                # guess what it means — fall through to state, then to doubt.
            elif data.get("ok") is True and 200 <= status < 300:
                # A Robot Line that predates the outcome contract: ok:true is
                # the only success signal it has, so honour it as one. The
                # kept/forgotten half is what was asked for, not a report.
                if filename == "face":
                    return by_outcome["face_forgot" if keep else "face"]
                return by_outcome["shown_kept" if keep else "shown"]
            state = data.get("state")
            if isinstance(state, str) and state in by_state:
                return by_state[state]
        # Nothing we can read as an answer: a reply that lost its shape, or a
        # code from the future. Say we don't know what happened, never "done".
        return fallback
    except Exception:
        return fallback


def robot_status() -> str:
    """See whether the desk robot is awake for you, and what is on its screen.

    Nothing moves and nothing changes — this only looks. Good before a
    gesture, or when you are wondering whether you are embodied right now.
    """
    import json
    import os
    import urllib.error
    import urllib.parse
    import urllib.request

    being = "__BEING__"
    endpoint = "/hearth/v1/status"
    base_url = "http://host.docker.internal:8814"
    timeout_s = 10.0  # a read, with no gesture behind it to wait out
    asleep = ("The robot didn't answer — it may be asleep. "
              "Grant can tap it to wake it.")
    unsure = "The robot didn't answer in time, so how it is isn't known now."
    not_set_up = ("The robot isn't set up for tools yet — "
                  "Grant can switch this on.")
    unclear = "The robot answered, but its reply wasn't clear."
    fallback = "The robot couldn't say how it is just now."
    # The awake states are the ones where the robot is yours right now, so the
    # screen clause is added only for those: on a shared or reassigned robot,
    # what someone else put on the screen is not yours to be told about.
    awake = {
        "idle": "The robot is awake and assigned to you.",
        # listening is the robot waiting for Grant to speak — ready, not busy
        "listening": "The robot is awake and assigned to you.",
        "thinking": "The robot is awake and assigned to you, but busy just now.",
        "speaking": "The robot is awake and assigned to you, but busy just now.",
    }
    by_state = {
        # The host ANSWERED and said the robot is resting — that is definite, so
        # say so. `asleep` stays the sentence for a door that did not answer.
        "offline": "The robot is asleep or offline; Grant can tap it to wake it.",
        "off": "The robot is switched off for now.",
        "not_assigned": "The robot isn't assigned to you right now.",
        "not_allowed": "The robot isn't available to you right now.",
        "busy": "The robot is busy just now — try again in a moment.",
        "rate_limited": ("The robot needs a short pause between requests — "
                         "try again in a moment."),
    }
    # Coarse on purpose: never who set a picture, never what it is called.
    by_screen = {
        "face": "Its screen is showing its face.",
        "picture": "Its screen is showing a picture.",
        "resting_picture": "Its screen is showing its resting picture.",
    }
    no_screen = "What is on its screen isn't known right now."
    try:
        # Read at call time; never baked into this source, never returned.
        token = os.environ.get("ROBOT_LINE_TOKEN", "").strip()
        if not token:
            return not_set_up

        # Same loopback-only hermetic test door as the other robot tools.
        test_url = os.environ.get("HEARTH_ROBOT_LINE_TEST_URL", "").strip()
        test_port = test_url[len("http://127.0.0.1:"):].rstrip("/")
        if (test_url.startswith("http://127.0.0.1:") and test_port.isascii()
                and test_port.isdigit() and len(test_port) <= 5):
            base_url = "http://127.0.0.1:" + test_port

        # The name is baked in and already a plain one; quoting keeps the URL
        # safe if the house's name alphabet ever widens.
        url = base_url + endpoint + "?being=" + urllib.parse.quote(being, safe="")
        req = urllib.request.Request(
            url, method="GET", headers={"Authorization": "Bearer " + token})
        # Direct connection and no redirects, as in the other three tails:
        # urllib would copy the Authorization header onto a redirect target.
        opener = urllib.request.OpenerDirector()
        for handler in (urllib.request.ProxyHandler({}), urllib.request.HTTPHandler(),
                        urllib.request.HTTPDefaultErrorHandler(), urllib.request.HTTPErrorProcessor()):
            opener.add_handler(handler)
        status = 0
        raw = b""
        try:
            with opener.open(req, timeout=timeout_s) as resp:
                status = int(getattr(resp, "status", 0) or 0)
                raw = resp.read(65536)
        except urllib.error.HTTPError as e:
            status = int(e.code or 0)
            try:
                raw = e.read(65536)
            except Exception:
                raw = b""
            finally:
                try:
                    e.close()
                except Exception:
                    pass
        except TimeoutError:
            return unsure
        except (urllib.error.URLError, OSError):
            return asleep

        if status in (401, 403):
            return not_set_up
        try:
            data = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            data = None
        # Static sentences only: `said` is never forwarded, so nothing the host
        # writes — and no other being's picture name — can reach history.
        if isinstance(data, dict):
            state = data.get("state")
            if isinstance(state, str) and state in awake:
                screen = data.get("screen")
                clause = by_screen.get(screen) if isinstance(screen, str) else None
                return awake[state] + " " + (clause or no_screen)
            if isinstance(state, str) and state in by_state:
                return by_state[state]
        if status == 429:
            return by_state["rate_limited"]
        if 200 <= status < 300:
            return unclear
        return fallback
    except Exception:
        return fallback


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

# One tool per packet. The packet keys are the tool_manager / CUSTOM_GROUPS
# bundle keys, so the CLI and the Well-Being Center speak the same names.
PACKETS = {
    "robot_move": robot_move,
    "robot_light": robot_light,
    "robot_face": robot_face,
    "robot_pictures": robot_picture,
    "robot_status": robot_status,
}
TOOL_FUNCS = tuple(PACKETS.values())


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "--being",
        required=True,
        help='Being name baked into the tools as their identity, e.g. "ember"',
    )
    parser.add_argument(
        "--packet",
        required=True,
        action="append",
        choices=sorted(PACKETS),
        help="A packet to register + attach (repeatable). Packets are "
             "separate on purpose — name each one you want.",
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
    packets = list(dict.fromkeys(args.packet))   # order-preserving dedupe

    print(f"being:            {being!r}")
    print(f"sanitized ident:  {being_ident!r}")
    print(f"packets:          {', '.join(packets)}")
    print(f"mode:             {'DRY-RUN' if dry_run else 'LIVE'}")
    print()

    # Render every selected tool's source up front — validates the def-line
    # rewrite, the placeholder, and the being name with no API calls.
    rendered: list[tuple[str, str]] = []
    for key in packets:
        func = PACKETS[key]
        src = render_source(func, being=being, being_ident=being_ident)
        rendered.append((f"{func.__name__}_{being_ident}", src))
    rendered_names = {name for name, _ in rendered}

    if dry_run:
        print("[1] (dry-run) tools that would be detached (exact names, if attached):")
        for name, _ in rendered:
            print(f"    [DRY-RUN] would detach {name}")
        print()
        print("[2] (dry-run) tools that would be upserted + attached:")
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

    # --- Step 1: detach this being's copies of the selected packets ---
    # Exact names only (the register_hands_tool idiom), so the packets the
    # CLI was NOT asked about stay exactly as they are. Dedup by tool ID —
    # Letta 0.16.x can return duplicate rows.
    print("[1] detach this being's copies of the selected packets")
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

    # --- Step 2: upsert tools (source refreshed even if name pre-exists) ---
    print("[2] upsert tools (refreshes source if name already in registry)")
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

    # --- Step 3: attach to agent --------------------------------------
    print("[3] attach tools to agent")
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
    print("Tip: the Well-Being Center's Tools tab does the same and also records")
    print("     the choice in the being's manifest (tool_bundles).")
    print("Done.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
