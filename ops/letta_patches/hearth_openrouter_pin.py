"""Lock selected OpenRouter models to the server Grant chose, without changing the image.

WHY THIS EXISTS. On 2026-10-12 Grant chose Mistral's copy of GLM 5.3 full.
Letta 0.16.8 supplies no provider preference for z-ai/glm-5.3. OpenRouter's
key settings say to restrict providers with a guardrail or provider.only;
the key setting alone does not stop other servers answering. The PM's wire
checks returned 404 for an invented provider and 200 from Mistral, is_byok
true, with the four-key lock below, including Letta-shaped tools and streaming.

HOW. A .pth imports this before clients are built. One wrapper around
BaseClient._build_request covers sync/async, chat/responses, streams and SDK
retries. It reads the completed HTTP request, AFTER the SDK's extra_body merge,
so that merge cannot overwrite the lock. Only pinned OpenRouter requests are
rebuilt; other requests retain their original bytes and object. No httpx hook.
The real SDK boundary must pass ops/check_openrouter_pin.sh before deployment.

KNOB. HEARTH_OPENROUTER_PINS is comma-separated model=provider pairs, e.g.
z-ai/glm-5.3=mistral. Empty/unset installs nothing. Conflicting duplicates are
dropped and that model is refused; other valid entries still work. Bad entries
are named on stderr and status reports bad-config.

HOW TO UNDO. Delete the pair (or the whole environment line) and recreate the
Letta container. The row then goes back to any allowed server. A recreate,
not a restart, deploys an environment or mount change.

WHAT IT COSTS. With Grant's OpenRouter setting "never use OpenRouter's Mistral
capacity", every pinned turn is paid by his own Mistral key. If that key is
out of quota or Mistral is down, the turn FAILS: no fallback by design.

FAIL-OPEN AT LOAD. As with the timeout patch, any installation error leaves
Letta running unpatched and says so, without exception text or request data.
FAIL-CLOSED PER PINNED REQUEST. Once installed, an unreadable/unlockable pinned
request raises OpenRouterPinError instead of leaving unlocked. Internal errors
on other requests fall through untouched. No body, key or exception is logged.
"""

import json
import os
import re
import sys

HOOK = "openai._base_client.BaseClient._build_request"
_state = {"installed": False, "pins": {}, "problems": [], "hook": HOOK,
          "openai": "unavailable"}


class OpenRouterPinError(RuntimeError):
    """A promised provider lock could not be applied; do not send this turn."""


def parse_pins(value):
    """Return valid pins, refused conflicting models, and public config problems."""
    pins, refused, problems = {}, set(), []
    if not value or not value.strip():
        return pins, refused, problems
    for entry in value.split(","):
        pair = entry.strip().lower().split("=")
        if (len(pair) != 2 or not pair[0].strip()
                or re.search(r"\s", pair[0].strip())
                or not re.fullmatch(r"[a-z0-9][a-z0-9/-]*", pair[1].strip())):
            problems.append(f"bad-config: malformed entry {entry!r}")
            continue
        model, slug = (part.strip() for part in pair)
        if model in refused or (model in pins and pins[model] != slug):
            pins.pop(model, None)
            refused.add(model)
            problems.append(f"bad-config: conflicting entry {entry!r}; both dropped; model REFUSED")
        else:
            pins[model] = slug
    return pins, refused, problems


def _openrouter(host):
    return isinstance(host, str) and (host.lower() == "openrouter.ai"
                                    or host.lower().endswith(".openrouter.ai"))


def _model(body):
    value = dict.get(body, "model") if isinstance(body, dict) else None
    return value.strip().lower() if isinstance(value, str) else None


def lock_body(host, body, pins, refused=frozenset()):
    """Pure rule: copy only the pinned body/provider; never alter caller state."""
    if not _openrouter(host):
        return body
    model = _model(body)
    if model in refused:
        raise OpenRouterPinError("OpenRouter provider lock: conflicting pin; request refused")
    if model not in pins:
        return body
    provider = body.get("provider")
    if provider is not None and not isinstance(provider, dict):
        raise OpenRouterPinError("OpenRouter provider lock: provider is not an object")
    return {**body, "provider": {**(provider or {}), "only": [pins[model]],
            "order": [pins[model]], "allow_fallbacks": False, "data_collection": "deny"}}


def status():
    return {**_state, "pins": dict(_state["pins"]), "problems": list(_state["problems"])}


def _hinted_pin(options, targets):
    # Used ONLY when the final body cannot identify its model. These are SDK
    # options, not logs; extra_json may contain an overriding extra_body model.
    for field in ("json_data", "extra_json"):
        try:
            if _model(getattr(options, field, None)) in targets:
                return True
        except Exception:
            pass
    return False


def _apply():
    global _state
    pins, refused, problems = parse_pins(os.environ.get("HEARTH_OPENROUTER_PINS", ""))
    _state.update(pins=pins, problems=problems)
    if not pins and not refused:
        return
    import httpx
    import openai
    import openai._base_client as base
    _state["openai"] = openai.__version__
    original = base.BaseClient._build_request
    prior = getattr(original, "_hearth_openrouter_pin_state", None)
    if prior is not None:
        _state = prior
        return
    if not callable(original):
        raise TypeError
    targets = pins.keys() | refused

    def build_request(self, options, *args, **kwargs):
        request = original(self, options, *args, **kwargs)
        if not _openrouter(request.url.host):
            return request
        targeted = _hinted_pin(options, targets)
        try:
            body = json.loads(request.content)
            model = _model(body)
            if model is not None:
                targeted = model in targets
            elif targeted:
                raise OpenRouterPinError("OpenRouter provider lock: unreadable model")
            locked = lock_body(request.url.host, body, pins, refused)
            if locked is body:
                return request
            content = json.dumps(locked, ensure_ascii=False, separators=(",", ":"),
                                 allow_nan=False).encode("utf-8")
            headers = request.headers.copy()
            headers.pop("transfer-encoding", None)
            headers["content-length"] = str(len(content))
            return httpx.Request(request.method, request.url, headers=headers,
                                 content=content, extensions=request.extensions)
        except Exception:
            if targeted:
                raise OpenRouterPinError("OpenRouter provider lock: request refused; lock unavailable") from None
            return request

    build_request._hearth_openrouter_pin_state = _state
    build_request._hearth_openrouter_pin_original = original
    base.BaseClient._build_request = build_request
    _state["installed"] = True


try:
    _apply()
except Exception:                         # .pth must never stop interpreter startup
    _state["problems"].append("load-error: hook unavailable")

try:                                      # the load line too: a closed stderr must not stop startup
    _description = ", ".join(f"{model} -> {slug}" for model, slug in _state["pins"].items())
    if not _state["installed"]:
        _description = "NOT installed (" + (_description or "no pins") + ")"
    if _state["problems"]:
        _description += "; " + "; ".join(_state["problems"])
    print(f"[hearth] OpenRouter provider lock: {_description}", file=sys.stderr)
except Exception:
    pass
