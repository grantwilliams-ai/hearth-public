"""No-network SDK capture check, fed to the container by check_openrouter_pin.sh.

The compose reader is also used by the restart smoke. It accepts the literal
one-line environment value this repo deploys; unsupported syntax fails loudly.
"""
import json
import re
import sys


def compose_pins(text):
    lines = re.findall(r"^\s+HEARTH_OPENROUTER_PINS:\s*([^\n]*)$", text, re.MULTILINE)
    if not lines:
        return ""
    if len(lines) != 1:
        raise ValueError("duplicate pin setting")
    value = lines[0].strip()
    if value.startswith('"'):
        value = json.loads(value)
    elif value.startswith("'") and value.endswith("'"):
        value = value[1:-1]
    else:
        value = value.split("#", 1)[0].strip()
    if not isinstance(value, str) or any(c in value for c in "${}\n\r"):
        raise ValueError("pin setting must be a literal string")
    return value


def run_check(expected):
    import asyncio
    import copy
    import httpx
    import openai
    import openai._base_client as base
    import hearth_openrouter_pin as pin

    pins, refused, problems = pin.parse_pins(expected)
    state = pin.status()
    assert pins and not refused and not problems
    assert state["installed"] and state["pins"] == pins and not state["problems"]
    wrapped = base.BaseClient._build_request
    original = wrapped._hearth_openrouter_pin_original
    print("PASS installed pins match compose")
    captured = []
    retry = False

    def reply(request):
        body = json.loads(request.content)
        captured.append((body, request.content))
        assert int(request.headers["content-length"]) == len(request.content)
        if retry and len(captured) == 1:
            return httpx.Response(500, json={"error": {"message": "retry fixture"}})
        if body.get("stream"):
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  content=b"data: [DONE]\n\n")
        if request.url.path.endswith("/responses"):
            return httpx.Response(200, json={"id": "resp_fixture", "object": "response",
                "created_at": 0, "status": "completed", "model": body["model"], "output": []})
        return httpx.Response(200, json={"id": "chatcmpl_fixture", "object": "chat.completion",
            "created": 0, "model": body["model"], "choices": [{"index": 0,
                "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]})

    extra = {"reasoning": {"enabled": True}, "provider": {"ignore": ["fixture/ignored"],
             "only": ["wrong"], "order": ["wrong"], "allow_fallbacks": True,
             "data_collection": "allow"}}

    def arguments(model, responses, stream, extras):
        args = {"model": model, "stream": stream}
        if responses:
            args["input"] = "fixture"
        else:
            args.update(messages=[{"role": "user", "content": "fixture"}],
                        user="fixture", parallel_tool_calls=False,
                        tools=[{"type": "function", "function": {"name": "fixture",
                            "parameters": {"type": "object", "properties": {}}}}],
                        tool_choice="auto")
            if stream:
                args["stream_options"] = {"include_usage": True}
        if extras:
            args["extra_body"] = copy.deepcopy(extra)
        return args

    def verify(stock, locked, should_pin, slug):
        assert len(stock) == len(locked) == (2 if retry else 1)
        for (before, before_bytes), (after, after_bytes) in zip(stock, locked):
            if not should_pin:
                assert before == after and before_bytes == after_bytes
                continue
            expected_body = copy.deepcopy(before)
            expected_body.setdefault("provider", {}).update(only=[slug], order=[slug],
                allow_fallbacks=False, data_collection="deny")
            assert after == expected_body

    async def exercise(asynchronous):
        nonlocal retry
        client_type = openai.AsyncOpenAI if asynchronous else openai.OpenAI
        for host in ("https://openrouter.ai/api/v1", "http://172.17.0.1:18116/v1"):
            transport = httpx.MockTransport(reply)
            http = (httpx.AsyncClient if asynchronous else httpx.Client)(transport=transport)
            client = client_type(base_url=host, api_key="dummy", http_client=http, max_retries=1)
            try:
                apis = [False, True] if hasattr(client, "responses") else [False]
                for responses in apis:
                    for stream in (False, True):
                        for extras in (False, True):
                            for model in [*pins, "anthropic/claude-sonnet-5.5"]:
                                for retry in (False, True):
                                    args = arguments(model, responses, stream, extras)
                                    saved = copy.deepcopy(args)
                                    runs = []
                                    for hook in (original, wrapped):
                                        base.BaseClient._build_request = hook
                                        captured.clear()
                                        api = client.responses if responses else client.chat.completions
                                        result = api.create(**args)
                                        if asynchronous:
                                            result = await result
                                        if stream:
                                            if asynchronous:
                                                async for _ in result:
                                                    pass
                                                await result.close()
                                            else:
                                                list(result)
                                                result.close()
                                        runs.append(list(captured))
                                        assert args == saved
                                    verify(*runs, host.startswith("https://openrouter.ai/")
                                           and model in pins, pins.get(model))
                print("PASS " + ("async" if asynchronous else "sync")
                      + " chat/responses streams extras retries and unchanged controls")
                if len(apis) == 1:
                    print("PASS responses absent; chat checked")
            finally:
                base.BaseClient._build_request = wrapped
                if asynchronous:
                    await client.close()
                else:
                    client.close()

    asyncio.run(exercise(False))
    asyncio.run(exercise(True))


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--compose-pins":
        from pathlib import Path
        try:
            print(compose_pins(Path(sys.argv[2]).read_text()))
        except Exception:
            print("FAIL compose pin setting", file=sys.stderr)
            raise SystemExit(1) from None
    else:
        try:
            run_check(sys.argv[1])
        except Exception:
            print("FAIL SDK provider lock assertions (no request data printed)")
            raise SystemExit(1) from None
