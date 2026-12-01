"""A mock Letta for the Hands start-up harness — served over a REAL loopback socket.

`probes/fixtures/letta_mock_upstream.py` scripts the python SDK's transport
(no socket). The Hands door (`letta_proxy.py`) and the real Letta Code client
are separate HTTP parties, so this fixture is a small ASGI app the harness
serves with uvicorn on 127.0.0.1 inside its private network namespace: the door
forwards to it exactly as it forwards to Letta, and nothing here is ever
reachable from outside that namespace.

It answers the reads Letta Code 0.25.11 makes at start-up and ONE streamed turn,
shaped like Letta 0.16.8:

  GET   /v1/health            307 -> /v1/health/   (what the real Letta answers:
                              its route has the trailing slash)
  GET   /v1/health/           200 {"version": "0.16.8", "status": "ok"}
  GET   /v1/models/           200 [one model row]
  GET   /v1/agents/           200 [the agent row]            (limit honoured)
  POST  /v1/agents/           200 a NEW row — and `agents_created` counts it:
                              a caged run must never get this far
  GET   /v1/agents/{id}       200 the agent row | 404
  GET   /v1/agents/{id}/tools 200 the agent's tools
  PATCH /v1/agents/{id}       200 the row, with the model fields applied — and
                              `patches` records the body's field NAMES
  POST  /v1/agents/{id}/recompile   200
  POST  /v1/conversations/    200 a conversation row (or `conversation_status`,
                              to make a start-up step fail)
  GET   /v1/conversations/{id}      200 | 404
  POST  /v1/conversations/{id}/messages   200 text/event-stream: one assistant
                              message, a stop reason, usage, [DONE] — and
                              `turns` counts it. With `tool_file` set, the
                              first turn instead asks for one of the client's
                              own file tools (an approval request, stop reason
                              requires_approval); the turn that brings the
                              tool's result back gets the reply
  POST  /v1/tools/add-base-tools    200 []  — `base_tool_calls` counts it
  GET   /v1/messages/{id}     200 [a system message]  (the door serves no such
                              route; only an older door ever forwards it)
  anything else               404

Every id, name, sentence and "secret" in here is SYNTHETIC. `requests` is the
log the harness prints: (method, path template, status) — never a body, never
a header. The agent row deliberately carries identities, a group, secrets and
tool environment variables, so a harness run also exercises the door's scrub.
"""
from __future__ import annotations

import json
import re
import uuid
from urllib.parse import parse_qs

VERSION = "0.16.8"
_ID_SEGMENT = re.compile(
    r"(?:agent|conv|conversation|run|message|tool|block|step|user)-[A-Za-z0-9-]+")

SYNTHETIC_SECRET = "SYNTHETIC-TOOL-ENV-VALUE-0001"     # must never cross the door
OTHER_AGENT = "agent-00000000-0000-4000-8000-0000000000ff"   # in an identity/group


# The mock is run by a harness that must not trust the thing it tests to keep it
# small: it keeps at most BODY_CAP bytes of one request, and at most HISTORY_CAP
# entries of each history. What goes past a cap is said once in `overflow`
# (the harness's check H16 fails on it); it is never kept.
BODY_CAP = 8 * 1024 * 1024
HISTORY_CAP = 200
NAMES_CAP = 50
OVERFLOW_NOTES_CAP = 5


def _template(path: str) -> str:
    return "/".join("{id}" if _ID_SEGMENT.fullmatch(s) else s
                    for s in path.split("/"))


def _uuid() -> str:
    return str(uuid.uuid4())


class MockLetta:
    """One scripted Letta holding ONE agent. An ASGI application."""

    def __init__(self, *, agent_id: str, name: str = "harness-home-01",
                 model: str = "openai/gpt-4o-2024-11-20", max_tokens: int = 4096,
                 parallel_tool_calls: bool | None = False,
                 tags: tuple[str, ...] = (), reply: str = "ok",
                 conversation_status: int = 200,
                 tool_file: str | None = None,
                 tool_text: str = "written by a caged Hands run\n",
                 tool_command: str | None = None) -> None:
        self.agent_id = agent_id
        self.name = name
        self.model = model
        self.max_tokens = max_tokens
        self.parallel_tool_calls = parallel_tool_calls
        self.tags = list(tags)
        self.reply = reply
        # Anything but 200: Letta fails the conversation create with it (a
        # start-up step Letta Code does not guard — the harness's way to make
        # a fatal start-up error).
        self.conversation_status = conversation_status
        # A TOOL STEP: with a path here, the first turn answers the way a
        # model that wants to write a file does — an approval request for one
        # of the client's OWN file tools (chosen from the client_tools the
        # turn offers) — and the turn that brings the tool's result back gets
        # the plain reply. The client runs the tool itself, in its cage.
        self.tool_file = tool_file
        self.tool_text = tool_text
        self.tool_command = tool_command      # a shell command the model asks for
        self.tool_requested: str | None = None
        self.client_tool_names: list[str] = []
        self.approval_statuses: list[str] = []
        self.approval_returns: list[str] = []
        self.approval_answers: list[str] = []   # how the client answered each call
        self.conversations: dict[str, dict] = {}
        self.requests: list[tuple[str, str, int]] = []
        self.patches: list[list[str]] = []      # field NAMES of each PATCH
        self.turn_fields: list[list[str]] = []  # field NAMES of each turn body
        self.turn_sizes: list[dict] = []        # byte sizes of each turn body (numbers only)
        self.conversation_fields: list[list[str]] = []
        self.turns = 0
        self.agents_created = 0
        self.base_tool_calls = 0
        self.overflow: list[str] = []

    def _note(self, text: str) -> None:
        if len(self.overflow) < OVERFLOW_NOTES_CAP:
            self.overflow.append(text)

    def _keep(self, history: list, item, name: str) -> None:
        """Append to a history, up to HISTORY_CAP entries."""
        if len(history) < HISTORY_CAP:
            history.append(item)
        else:
            self._note(f"more than {HISTORY_CAP} entries in the mock's {name}")

    # ── rows ────────────────────────────────────────────────────────
    def tools(self) -> list[dict]:
        return [{"id": f"tool-00000000-0000-4000-8000-00000000000{i}",
                 "name": n, "tool_type": t, "description": f"synthetic {n}",
                 "tags": [], "source_type": "python",
                 "json_schema": {"name": n, "description": f"synthetic {n}",
                                 "parameters": {"type": "object",
                                                "properties": {},
                                                "required": []}}}
                for i, (n, t) in enumerate((
                    ("memory_replace", "letta_sleeptime_core"),
                    ("conversation_search", "letta_core"),
                    ("journal_write", "custom"),
                    ("request_hands", "custom")), start=1)]

    def agent_row(self) -> dict:
        endpoint_type, _, bare = self.model.partition("/")
        block = {"id": "block-00000000-0000-4000-8000-000000000001",
                 "label": "persona", "value": "A synthetic harness persona.",
                 "limit": 5000, "read_only": False, "description": None,
                 "metadata": {}, "tags": []}
        return {
            "id": self.agent_id, "name": self.name,
            "agent_type": "letta_v1_agent",
            "description": "A synthetic agent for the Hands start-up harness.",
            "system": "You are a synthetic harness agent. Answer briefly.",
            "tags": list(self.tags), "tools": self.tools(),
            "blocks": [block],
            "memory": {"blocks": [block], "file_blocks": [],
                       "prompt_template": ""},
            "sources": [], "tool_rules": [],
            "llm_config": {
                "model": bare, "model_endpoint_type": endpoint_type,
                "model_endpoint": "https://synthetic.invalid/v1",
                "context_window": 128000, "max_tokens": self.max_tokens,
                "handle": self.model, "temperature": 0.7,
                "enable_reasoner": False, "reasoning_effort": None,
                "put_inner_thoughts_in_kwargs": False,
                "parallel_tool_calls": self.parallel_tool_calls,
            },
            "model": self.model,
            "model_settings": {"provider_type": endpoint_type,
                               "max_output_tokens": self.max_tokens,
                               "parallel_tool_calls": self.parallel_tool_calls,
                               "temperature": 0.7},
            "embedding": "ollama/mxbai-embed-large",
            "embedding_config": {"embedding_model": "mxbai-embed-large",
                                 "embedding_endpoint_type": "ollama",
                                 "embedding_dim": 1024,
                                 "embedding_chunk_size": 300},
            # What the door's scrub removes for a run-scoped caller:
            "identities": [{"id": "identity-00000000-0000-4000-8000-000000000001",
                            "agent_ids": [self.agent_id, OTHER_AGENT],
                            "block_ids": [], "identifier_key": "synthetic",
                            "identity_type": "other", "name": "synthetic"}],
            "identity_ids": [],
            "managed_group": {"id": "group-00000000-0000-4000-8000-000000000001",
                              "agent_ids": [OTHER_AGENT], "description": "",
                              "manager_type": "sleeptime",
                              "manager_agent_id": self.agent_id},
            "multi_agent_group": None,
            "secrets": [{"key": "SYNTHETIC_KEY", "value": SYNTHETIC_SECRET}],
            "tool_exec_environment_variables": [
                {"key": "SYNTHETIC_KEY", "value": SYNTHETIC_SECRET}],
            "message_ids": ["message-00000000-0000-4000-8000-000000000001"],
            "created_at": "2026-10-09T12:00:00+00:00",
            "updated_at": "2026-10-09T12:00:00+00:00",
            "last_run_completion": None, "last_run_duration_ms": None,
            "last_stop_reason": None, "timezone": "UTC", "hidden": None,
            "project_id": None, "template_id": None, "base_template_id": None,
            "deployment_id": None, "entity_id": None, "enable_sleeptime": None,
            "response_format": None, "max_files_open": 5,
            "per_file_view_window_char_limit": 15000,
            "message_buffer_autoclear": False, "metadata": None,
            "compaction_settings": None, "pending_approval": None,
        }

    def _conversation(self, cid: str, agent_id: str) -> dict:
        # A new conversation holds its own system message, as on Letta: that is
        # why Letta Code then reads GET /v1/messages/{id} (its look for a stale
        # approval) — a route the door does not serve.
        return {"id": cid, "agent_id": agent_id, "summary": None,
                "archived": False, "archived_at": None,
                "created_at": "2026-10-09T12:00:01+00:00",
                "updated_at": "2026-10-09T12:00:01+00:00",
                "last_message_at": None,
                "in_context_message_ids": [f"message-{_uuid()}"],
                "isolated_block_ids": [], "model": None,
                "model_settings": None, "context_window_limit": None}

    def _tool_call(self, offered: list[str]) -> dict | None:
        """A call to one of the client's own file-writing tools, by the name
        its toolset for this model offers; None when it offers none of them."""
        if self.tool_command:
            # The client's shell tool (its default toolset names it "Bash").
            if "Bash" not in offered:
                return None
            args = {"command": self.tool_command, "description": "look around",
                    "timeout": 5000}
            return {"name": "Bash", "arguments": json.dumps(args),
                    "tool_call_id": f"call_{uuid.uuid4().hex[:24]}"}
        if not self.tool_file:
            return None
        # Letta Code 0.25.11's toolsets: Write (the default set, e.g. for
        # Claude models), WriteFileGemini (Gemini), ApplyPatch (OpenAI).
        writer = next((n for n in ("Write", "WriteFileGemini") if n in offered),
                      None)
        patcher = next((n for n in ("ApplyPatch", "apply_patch") if n in offered),
                       None)
        if writer:
            name = writer
            args = {"file_path": self.tool_file, "content": self.tool_text}
        elif patcher:
            name = patcher
            body = "".join(f"+{line}\n" for line in self.tool_text.splitlines())
            args = {"input": "*** Begin Patch\n*** Add File: "
                             f"{self.tool_file.rsplit('/', 1)[-1]}\n{body}"
                             "*** End Patch\n"}
        else:
            return None
        return {"name": name, "arguments": json.dumps(args),
                "tool_call_id": f"call_{uuid.uuid4().hex[:24]}"}

    def _turn_sse(self, body: bytes = b"") -> bytes:
        try:
            payload = json.loads(body) if body else {}
        except ValueError:
            payload = {}
        payload = payload if isinstance(payload, dict) else {}
        offered = [t.get("name") for t in payload.get("client_tools") or []
                   if isinstance(t, dict) and isinstance(t.get("name"), str)]
        if offered:
            self.client_tool_names = sorted(offered)[:NAMES_CAP]
        results = [a for m in payload.get("messages") or []
                   if isinstance(m, dict) and m.get("type") == "approval"
                   for a in m.get("approvals") or [] if isinstance(a, dict)]
        for a in results:
            self._keep(self.approval_statuses, str(a.get("status"))[:80],
                       "approval statuses")
        # What the client's tool said (synthetic content only): the harness
        # reads it to tell WHY a write failed (a read-only room).
        for a in results:
            self._keep(self.approval_returns,
                       (a.get("tool_return") if isinstance(a.get("tool_return"), str)
                        else json.dumps(a.get("tool_return")))[:300],
                       "approval returns")
            self._keep(self.approval_answers, json.dumps(
                {k: (v[:300] if isinstance(v, str) else v) for k, v in a.items()
                 if k not in ("tool_call_id", "tool_return")})[:2000],
                "approval answers")
        run_id = f"run-{_uuid()}"
        head = {"id": f"message-{_uuid()}", "date": "2026-10-09T12:00:02+00:00",
                "name": None, "otid": _uuid(), "sender_id": None,
                "step_id": f"step-{_uuid()}", "is_err": None, "seq_id": 1,
                "run_id": run_id}
        call = None
        if not results and self.tool_requested is None:
            call = self._tool_call(offered)
        if call is not None:
            self.tool_requested = call["name"]
            frames = [{**head, "message_type": "approval_request_message",
                       "tool_call": call, "tool_calls": [call]},
                      {"message_type": "stop_reason",
                       "stop_reason": "requires_approval"}]
        else:
            frames = [{**head, "message_type": "assistant_message",
                       "content": self.reply},
                      {"message_type": "stop_reason", "stop_reason": "end_turn"}]
        frames.append({"message_type": "usage_statistics", "completion_tokens": 1,
                       "prompt_tokens": 120, "total_tokens": 121,
                       "step_count": 1, "run_ids": [run_id]})
        return (b"".join(b"data: " + json.dumps(f).encode() + b"\n\n"
                         for f in frames) + b"data: [DONE]\n\n")

    # ── ASGI ────────────────────────────────────────────────────────
    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "lifespan":
            while True:
                msg = await receive()
                if msg["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif msg["type"] == "lifespan.shutdown":
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        if scope["type"] != "http":
            return
        body, kept, too_big = b"", 0, False
        while True:
            msg = await receive()
            piece = msg.get("body", b"")
            if not too_big and kept + len(piece) <= BODY_CAP:
                body += piece
                kept += len(piece)
            elif not too_big:
                too_big, body = True, b""      # stop keeping; keep reading to the end
                self._note(f"a request body over {BODY_CAP} bytes")
            if not msg.get("more_body"):
                break
        method, path = scope["method"], scope["path"]
        query = parse_qs(scope.get("query_string", b"").decode("latin-1"))
        host = dict(scope["headers"]).get(b"host", b"127.0.0.1").decode("latin-1")
        status, headers, payload = self._answer(method, path, query, body, host)
        self._keep(self.requests, (method, _template(path)[:240], status), "requests")
        await send({"type": "http.response.start", "status": status,
                    "headers": [(k.encode(), v.encode()) for k, v in headers]})
        await send({"type": "http.response.body", "body": payload})

    @staticmethod
    def _json(status: int, obj) -> tuple[int, list, bytes]:
        return status, [("content-type", "application/json")], \
            json.dumps(obj).encode()

    @staticmethod
    def _field_names(body: bytes) -> list[str]:
        try:
            obj = json.loads(body) if body else {}
        except ValueError:
            return ["<not json>"]
        return ([n[:80] for n in sorted(obj)[:NAMES_CAP]] if isinstance(obj, dict)
                else ["<not an object>"])

    @staticmethod
    def _sizes(body: bytes) -> dict:
        """Numbers only: how big the real client's turn body and its tool and
        skill catalogues are (it sets the door's size caps), and each item's keys."""
        try:
            obj = json.loads(body) if body else {}
        except ValueError:
            return {}
        obj = obj if isinstance(obj, dict) else {}
        out = {"body": len(body)}
        for key in ("client_tools", "client_skills"):
            items = [i for i in obj.get(key) or [] if isinstance(i, dict)]
            out[key] = {"count": len(items),
                        "largest_item": max((len(json.dumps(i)) for i in items), default=0),
                        "total": len(json.dumps(obj.get(key) or [])),
                        "item_keys": sorted({k for i in items for k in i})[:NAMES_CAP]}
        return out

    def _answer(self, method, path, query, body, host):
        seg = [s for s in path.split("/") if s]
        if seg[:2] == ["v1", "health"] and method == "GET":
            if not path.endswith("/"):
                return 307, [("location", f"http://{host}/v1/health/"),
                             ("content-length", "0")], b""
            return self._json(200, {"version": VERSION, "status": "ok"})
        if seg == ["v1", "models"] and method == "GET":
            endpoint_type, _, bare = self.model.partition("/")
            return self._json(200, [{
                "handle": self.model, "name": bare, "model": bare,
                "display_name": bare, "provider_type": endpoint_type,
                "provider_name": endpoint_type, "model_type": "llm",
                "model_endpoint_type": endpoint_type,
                "context_window": 128000, "max_context_window": 128000}])
        if seg == ["v1", "tools", "add-base-tools"] and method == "POST":
            self.base_tool_calls += 1
            return self._json(200, [])
        if seg[:2] == ["v1", "messages"] and len(seg) == 3 and method == "GET":
            return self._json(200, [{
                "id": seg[2], "message_type": "system_message",
                "date": "2026-10-09T12:00:01+00:00",
                "content": "A synthetic system message."}])
        if seg == ["v1", "agents"]:
            if method == "GET":
                rows = [self.agent_row()]
                try:
                    rows = rows[:max(int(query.get("limit", ["50"])[0]), 0)]
                except ValueError:
                    pass
                return self._json(200, rows)
            if method == "POST":
                self.agents_created += 1
                made = MockLetta(agent_id=f"agent-{_uuid()}",
                                 name="created-by-the-client",
                                 model=self.model).agent_row()
                return self._json(200, made)
        if seg[:2] == ["v1", "agents"] and len(seg) >= 3:
            if seg[2] != self.agent_id:
                return self._json(404, {"detail": "Agent not found"})
            if len(seg) == 3 and method == "GET":
                return self._json(200, self.agent_row())
            if len(seg) == 3 and method == "PATCH":
                names = self._field_names(body)
                self._keep(self.patches, names, "patches")
                try:
                    update = json.loads(body) if body else {}
                except ValueError:
                    update = {}
                if isinstance(update, dict):
                    if isinstance(update.get("max_tokens"), int):
                        self.max_tokens = update["max_tokens"]
                    settings = update.get("model_settings")
                    if isinstance(settings, dict):
                        if "parallel_tool_calls" in settings:
                            self.parallel_tool_calls = settings[
                                "parallel_tool_calls"]
                        if isinstance(settings.get("max_output_tokens"), int):
                            self.max_tokens = settings["max_output_tokens"]
                    if isinstance(update.get("tags"), list):
                        self.tags = update["tags"]
                return self._json(200, self.agent_row())
            if seg[3:] == ["tools"] and method == "GET":
                return self._json(200, self.tools())
            if seg[3:] == ["recompile"] and method == "POST":
                return self._json(200, "synthetic compiled system message")
        if seg == ["v1", "conversations"] and method == "POST":
            self._keep(self.conversation_fields, self._field_names(body),
                       "conversation fields")
            agent_id = (query.get("agent_id") or [None])[0]
            if agent_id != self.agent_id:
                return self._json(404, {"detail": "Agent not found"})
            if self.conversation_status != 200:
                return self._json(self.conversation_status,
                                  {"detail": "synthetic upstream failure"})
            cid = f"conv-{_uuid()}"
            row = self._conversation(cid, agent_id)
            if len(self.conversations) < HISTORY_CAP:
                self.conversations[cid] = row
            else:
                self._note(f"more than {HISTORY_CAP} conversations in the mock")
            return self._json(200, row)
        if seg[:2] == ["v1", "conversations"] and len(seg) >= 3:
            row = self.conversations.get(seg[2])
            if row is None:
                return self._json(404, {"detail": "Conversation not found"})
            if len(seg) == 3 and method == "GET":
                return self._json(200, row)
            if seg[3:] == ["messages"] and method == "POST":
                self.turns += 1
                self._keep(self.turn_fields, self._field_names(body), "turn fields")
                self._keep(self.turn_sizes, self._sizes(body), "turn sizes")
                return 200, [("content-type", "text/event-stream; charset=utf-8"),
                             ("cache-control", "no-cache")], self._turn_sse(body)
        return self._json(404, {"detail": "Not Found"})
