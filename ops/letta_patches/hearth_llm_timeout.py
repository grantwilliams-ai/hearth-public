"""Raise the HTTP read timeout Letta uses for LLM calls, without touching the pinned image.

WHY THIS EXISTS. letta/llm_api/openai_client.py:_prepare_client_kwargs_async builds its
AsyncOpenAI client with api_key and base_url only — no `timeout`, no `max_retries` — so the
openai SDK's own default applies: **600 s read, 2 retries**. `settings.llm_request_timeout_seconds`
(60) and `llm_stream_timeout_seconds` (600) are read ONLY by google_vertex_client.py and never
reach this path, and the SDK takes `timeout` as a constructor argument, not an environment
variable, so there is nothing to configure.

That 600 s is what decides whether a local model can finish a compaction. Compaction evicts to
~70 % of the window and splices a summary at the HEAD, which invalidates the server's cached
prefix — so the next turn re-reads everything kept, cold. Measured deep-prefill rates on this
box (2026-09-15 sweep) against a 249,000-token window:

    gemma4-26b-a4b   3,799 t/s     0.8 min   fine
    glm-4.7-flash      819 t/s     2.7 min   fine
    ling-3.0-flash     206 t/s    14.1 min   over
    qwen38-flash-next  166 t/s    17.5 min   over
    inkling-small      115 t/s    25.2 min   over
    deepseek-v4-flash   73 t/s    40.0 min   over   (one box, UD-Q8_K_XL)
    deepseek 2-box       35 t/s    82.8 min   over

Without this, those bodies hit a wall at their first compaction: the request times out, is
retried twice, and the conversation cannot get past it. With it, the same moment becomes a long
wait that completes.

HOW. A .pth file in site-packages runs its `import` line at interpreter startup, before Letta
builds any client. openai._base_client binds DEFAULT_TIMEOUT by value at import
(`from ._constants import DEFAULT_TIMEOUT`), and resolves it per client in __init__, so
rebinding it there is enough and a NEW client picks it up — verified live in this container.
A .pth rather than sitecustomize.py deliberately: the image already ships
/usr/lib/python3.11/sitecustomize.py and only one of that name is ever imported.

KNOBS (compose environment):
    HEARTH_LLM_READ_TIMEOUT_S   default 3600   read/write/pool seconds
    HEARTH_LLM_CONNECT_TIMEOUT_S default 10    connect seconds (a dead port must still fail fast)

FAIL-OPEN, DELIBERATELY. Everything below is wrapped: a .pth that raises would stop the
interpreter starting and take the whole Hearth with it. If the patch cannot apply, Letta runs
with the stock 600 s and says so on stderr — degraded, never dead.
"""

def _apply() -> None:
    import os
    read_s = float(os.environ.get("HEARTH_LLM_READ_TIMEOUT_S", "3600"))
    connect_s = float(os.environ.get("HEARTH_LLM_CONNECT_TIMEOUT_S", "10"))
    if read_s <= 0:                       # an explicit 0 disables the patch
        return
    import httpx
    import openai._base_client as base
    before = getattr(base, "DEFAULT_TIMEOUT", None)
    base.DEFAULT_TIMEOUT = httpx.Timeout(timeout=read_s, connect=connect_s)
    try:
        import openai._constants as consts
        consts.DEFAULT_TIMEOUT = base.DEFAULT_TIMEOUT
    except Exception:                     # noqa: BLE001 — _base_client is the one that matters
        pass
    import sys
    print(f"[hearth] LLM read timeout {before} -> {base.DEFAULT_TIMEOUT}", file=sys.stderr)


try:
    _apply()
except Exception as _e:                   # noqa: BLE001
    import sys
    print(f"[hearth] LLM timeout patch NOT applied ({type(_e).__name__}: {_e}); "
          f"Letta keeps the stock 600 s", file=sys.stderr)
