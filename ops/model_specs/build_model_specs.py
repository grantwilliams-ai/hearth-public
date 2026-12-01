#!/usr/bin/env python3
"""Build the corrected Letta model-spec file that docker-compose.letta.yml mounts.

Letta 0.16.8 ships /app/letta/model_specs/model_prices_and_context_window.json
(synced from litellm). Its GPT list stops at gpt-5.4, so gpt-5.5 / gpt-5.6 fall
through to a 30000 context default and a 16384 max_tokens fallback. See
overlay.json's _meta for the full rationale.

This script takes the PINNED IMAGE's copy of that file, applies overlay.json's
`models` block, and writes the merged artifact next to it. The artifact is
tracked in git ON PURPOSE: docker silently creates a DIRECTORY when a bind
mount's source is missing, and Letta's loader turns any read failure into an
empty spec dict without raising — so a missing artifact would degrade every
OpenAI model in the house without a single error message.

  Build:  .venv/bin/python ops/model_specs/build_model_specs.py
  Verify: .venv/bin/python ops/model_specs/build_model_specs.py --check

The base is read from the IMAGE, never from the running container: once the
mount is live, `docker exec hearth-letta cat <path>` returns THIS file, and
rebuilding from it would silently make the overlay a no-op fixpoint.

A build is not enough on its own. Letta caches the file for the process's life
(@alru_cache), so the container must be recreated for a change to take effect.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
COMPOSE = REPO / "docker-compose.letta.yml"
OVERLAY = HERE / "overlay.json"
ARTIFACT = HERE / "model_prices_and_context_window.json"

SPEC_PATH_IN_IMAGE = "/app/letta/model_specs/model_prices_and_context_window.json"

# The base file is large and every OpenAI model depends on it. A merged file
# that lost most of its entries would look plausible and behave catastrophically
# (every absent model silently falls back), so refuse to write one.
MIN_EXPECTED_ENTRIES = 2000

# Present in the litellm data ONLY — absent from letta/constants.py's map. If a
# merged file lost this key, `gpt-5.1-chat-latest` would quietly drop
# 128000 -> 30000. It is the canary for a truncated or wrong base.
CANARY_KEY = "gpt-5.1-chat-latest"
CANARY_MAX_INPUT = 128000


def letta_image_ref() -> str:
    """The digest-pinned letta image, read from the compose file so this script
    and the pin can never drift apart."""
    text = COMPOSE.read_text(encoding="utf-8")
    # the letta service's image line; postgres' image line is a plain tag
    m = re.search(r"^\s*image:\s*(letta/letta@sha256:[0-9a-f]{64})\s*$", text, re.M)
    if not m:
        sys.exit(
            f"FAIL: no digest-pinned letta image found in {COMPOSE}.\n"
            "      Expected a line like: image: letta/letta@sha256:<64 hex>\n"
            "      If the pin changed, this script must be re-run anyway (see overlay _meta tripwire)."
        )
    return m.group(1)


def read_base_from_image(image: str) -> dict:
    """cat the spec file out of the pinned image via a throwaway container.

    Read-only: --rm, no mounts, no network, entrypoint replaced with cat.
    """
    try:
        out = subprocess.run(
            ["docker", "run", "--rm", "--network", "none",
             "--entrypoint", "cat", image, SPEC_PATH_IN_IMAGE],
            capture_output=True, check=True,
        )
    except FileNotFoundError:
        sys.exit("FAIL: docker not found on PATH.")
    except subprocess.CalledProcessError as e:
        err = (e.stderr or b"").decode("utf-8", "replace").strip()
        sys.exit(
            f"FAIL: could not read {SPEC_PATH_IN_IMAGE} from {image}\n"
            f"      docker said: {err}\n"
            "      Is the pinned image present locally? (docker images --digests | grep letta)"
        )
    try:
        base = json.loads(out.stdout)
    except json.JSONDecodeError as e:
        sys.exit(f"FAIL: the image's spec file is not valid JSON: {e}")
    if not isinstance(base, dict):
        sys.exit("FAIL: the image's spec file is not a JSON object.")
    return base


def load_overlay() -> dict:
    try:
        doc = json.loads(OVERLAY.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        sys.exit(f"FAIL: {OVERLAY} is not valid JSON: {e}")
    models = doc.get("models")
    if not isinstance(models, dict) or not models:
        sys.exit(f"FAIL: {OVERLAY} has no non-empty 'models' object.")
    return models


def merge(base: dict, models: dict) -> dict:
    merged = dict(base)
    merged.update(models)   # overlay wins; _meta is never propagated
    return merged


def validate(merged: dict, models: dict) -> None:
    if len(merged) < MIN_EXPECTED_ENTRIES:
        sys.exit(
            f"FAIL: merged file has only {len(merged)} entries (expected >= {MIN_EXPECTED_ENTRIES}).\n"
            "      Refusing to write a file that would silently degrade every OpenAI model."
        )
    canary = merged.get(CANARY_KEY)
    if not isinstance(canary, dict) or canary.get("max_input_tokens") != CANARY_MAX_INPUT:
        sys.exit(
            f"FAIL: canary {CANARY_KEY} is missing or wrong (expected max_input_tokens={CANARY_MAX_INPUT}).\n"
            "      The base file is not what this script expects — stop and investigate."
        )
    for name, spec in models.items():
        got = merged.get(name)
        if got != spec:
            sys.exit(f"FAIL: overlay entry {name!r} did not survive the merge.")
        for field in ("max_input_tokens", "max_output_tokens", "max_tokens"):
            if not isinstance(spec.get(field), int) or spec[field] <= 0:
                sys.exit(f"FAIL: overlay entry {name!r} has a bad {field}.")


def render(merged: dict) -> str:
    # sort_keys so a rebuild is byte-stable and a diff shows real changes only
    return json.dumps(merged, indent=2, sort_keys=True) + "\n"


def main() -> int:
    check = "--check" in sys.argv[1:]

    image = letta_image_ref()
    models = load_overlay()
    base = read_base_from_image(image)
    merged = merge(base, models)
    validate(merged, models)
    text = render(merged)

    if check:
        if not ARTIFACT.exists():
            print(f"CHECK FAIL: {ARTIFACT.relative_to(REPO)} does not exist — run the build.")
            return 1
        current = ARTIFACT.read_text(encoding="utf-8")
        if current != text:
            print(f"CHECK FAIL: {ARTIFACT.relative_to(REPO)} is stale — re-run the build.")
            return 1
        print(f"CHECK OK: {ARTIFACT.relative_to(REPO)} matches image({image[:26]}…) + overlay")
        print(f"          {len(merged)} entries · {len(models)} corrected · canary {CANARY_KEY}={CANARY_MAX_INPUT}")
        return 0

    ARTIFACT.write_text(text, encoding="utf-8")
    print(f"built {ARTIFACT.relative_to(REPO)}")
    print(f"  base image : {image}")
    print(f"  entries    : {len(base)} base -> {len(merged)} merged")
    print(f"  corrected  : {', '.join(sorted(models))}")
    print(f"  canary     : {CANARY_KEY} max_input_tokens={merged[CANARY_KEY]['max_input_tokens']}")
    print()
    print("Letta caches this file for the container's life — recreate to deploy:")
    print("  docker compose --env-file .env.letta -f docker-compose.letta.yml up -d   # as core, NEVER sudo")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
