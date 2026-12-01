#!/usr/bin/env python3
"""Probe — P2-S3: the Hands proxy's PATCH /v1/agents/{agent_id} field policy
(hermetic unit checks; no live Letta, no network, no vault writes).

A caged Hands run holds a valid per-run Bearer for its OWN agent, so the proxy's
PATCH route is where a being could rewrite its own agent outside the Steward's
gated-mutation pattern (HEARTH_STATE §18). Before P2-S3 the route refused only
`system`; `tool_ids` was observe-only and every other field was forwarded with
the upstream password. This file pins the policy letta_proxy now enforces:

  REFUSED (403, fixed text + ref, nothing of the PATCH applied) — the being's
    identity, the files it holds in view and how much of them (fix round 3),
    history, model configuration, tool rules and the server-side tool
    environment, and the fields the house uses to find the agent;
  ENFORCED — tool_ids is forwarded only when it names exactly the tools the
    being has now (read under the lock + lease); a change, a malformed list or
    an unreadable current set is refused;
  FORWARDED with ONE bounded warning naming the field, never its value —
    every other field;
  a body that is not a JSON object -> 400 (fixed text + ref).

Cases:
  P01 every refused field -> 403 naming the field; nothing forwarded; no lock or
      lease taken (refused before them)
  P02 a refused field beside a benign one -> 403; NOTHING forwarded (never a
      partial apply)
  P03 tool_ids naming the current set (any order, duplicates) -> forwarded
  P04 tool_ids that would add or drop a tool -> 403, not forwarded
  P05 tool_ids malformed, or the current set unreadable -> 403 (fail closed);
      fix round 1: a 200 whose rows are not all {id: non-empty str} (mixed,
      null, missing-id, wrong-type) is no proof either -> 403; a genuinely
      empty [] stays valid
  P06 the tool_ids read happens UNDER the lock + lease (no WBC change can slip
      between the read and the write)
  P13 (integration review I5, 2026-10-09) every exit DECIDED under the lock +
      lease — a tool_ids refusal, an unreadable tool set, a forward — lets go
      of the lease and the shared lock exactly once
  P07 a benign field (description) -> forwarded byte for byte, with ONE warning
      naming the field and never the value; an empty body still forwards
  P08 a body that is not a JSON object -> 400, fixed text + ref, nothing forwarded
  P09 the policy binds every caller — the Steward override's PATCH of a refused
      field is refused too
  P10 no raw agent id, no field value, and no unknown key's NAME in any log
      line (fix round 1: private words, short alphabetic and credential-shaped
      keys — only a known Letta field is ever named; others are counted)
  P12 (fix round 1) unknown top-level keys are still forwarded, with one
      warning, and a known field in the same body is still named
  P11 the policy is written down: every refused field and the enforced one are
      named in letta_proxy's module docstring; fix round 3: every refused
      field sits in the table's REFUSED rows and none in its FORWARDED examples
  P16 (N7, 2026-10-09) SET ASIDE — Letta Code's start-up settings refresh. A
      being on a model in Letta Code's own catalogue is PATCHed at every
      headless start with {model: <its own model>, model_settings, max_tokens};
      the client does not guard that call, so the 403 ended the run before its
      first turn (probes/probe_hands_startup_harness.py H07 runs the real
      client). For a RUN-SCOPED caller that exact request is answered 200 with
      the agent's current row — scrubbed as its GET is — and NOTHING is
      forwarded or applied; no lock or lease is taken; one bounded warning
      names the fields and never a value
  P17 everything beside that exact request stays refused (403, nothing
      forwarded): another model's handle (a real model switch), a field
      outside the refresh, model_settings or max_tokens without the model, the
      Steward override sending the same body, an agent row that cannot be
      read, and a row that is not this agent's
  P18 the SET ASIDE row is written in the policy table, outside its FORWARDED
      examples

Run:  .venv/bin/python probes/probe_proxy_patch_policy_units.py
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import sys
import types
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off
from wire_answer import send_plain  # noqa: E402

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "scripts"))

import letta_proxy  # noqa: E402 — self-contained; no live Letta
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

AGENT = "agent-s3policy-aaaa-1111-2222-333333333333"
STEWARD_PW = "steward-real-pw-DO-NOT-LEAK"
TOKEN = "tok-s3-run"
CURRENT_TOOLS = ["tool-s3-one", "tool-s3-two", "tool-s3-three"]
VALUE_SENTINEL = "SENTINEL-S3-field-value-never-logged"
# N7: the agent's own model (as its row gives it) and the row's private parts.
CURRENT_MODEL = "openai/synthetic-current-model"
OTHER_MODEL = "openai/synthetic-other-model"
OTHER_AGENT = "agent-s3policy-bbbb-1111-2222-333333333333"
ROW_SECRET = "SENTINEL-S3-row-secret-never-relayed"
# Private sentinels carried IN KEYS (fix round 1, Codex M2): a private word, two
# short alphabetic keys, a credential-shaped key, a key holding a nested dict.
KEY_SENTINELS = ["PRIVATE_MEMORY_SENTINEL", "qzx", "Wyk",
                 "sk_live_S3KEYSENTINEL9", "Diary_Entry_Sentinel"]

# The fields the policy refuses (P2-S3). The brief's named list first, then the
# fields that write the same things by another name.
REFUSED = [
    "block_ids", "system", "llm_config", "embedding_config", "memory", "name",
    "tags", "tool_rules", "message_ids",
    "identity_ids", "enable_sleeptime", "message_buffer_autoclear",
    "compaction_settings", "model", "model_settings", "max_tokens",
    "context_window_limit", "reasoning", "parallel_tool_calls",
    "response_format", "embedding", "secrets", "tool_exec_environment_variables",
    "hidden",
    # fix round 3 (Grok M3): the file half of block_ids (detach what the being
    # holds in view) and the two limits the SDK says can break the agent
    "folder_ids", "source_ids", "max_files_open", "per_file_view_window_char_limit",
]

_results: list[tuple[str, bool, str]] = []
_log_lines: list[str] = []


def _record(case: str, ok: bool, detail: str = "") -> None:
    _results.append((case, ok, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {case}" + (f" — {detail}" if detail and not ok else ""))


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.lines: list[tuple[int, str]] = []

    def emit(self, record: logging.LogRecord) -> None:
        msg = record.getMessage()
        self.lines.append((record.levelno, msg))
        _log_lines.append(msg)


class _World:
    """One router: real per-agent asyncio locks, a counting lease, a fake
    upstream that serves the agent's current tools and records every PATCH it
    receives (and whether the lock was held when the tools were read)."""

    def __init__(self, *, tools_status: int = 200, tools_rows=None,
                 row_status: int | None = None, row_id: str = AGENT,
                 static: bool = False) -> None:
        self.locks: dict = {}
        self.patches: list[bytes] = []
        self.tools_reads: list[dict] = []
        self.tools_status = tools_status
        self.tools_rows = tools_rows        # None = the being's real current tools
        # N7: the agent row a by-id read answers (its own model, and the
        # private parts the scrub removes); None = the tools read's status.
        self.row_status = row_status
        self.row_id = row_id
        self.row_reads = 0
        self.enters = self.exits = 0
        outer = self

        class _Lease:
            class LeaseBusy(Exception):
                pass

            def resolve_being(self, aid):
                return "s3-being" if aid == AGENT else None

            def set_floor(self, name):
                pass

            def lease_busy(self, name):
                return False

            def turn_lease(self, name, holder, *, blocking=True):
                class _CM:
                    def __enter__(_s):
                        outer.enters += 1
                        return _s

                    def __exit__(_s, *a):
                        outer.exits += 1
                        return False
                return _CM()

        class _AC:
            def __init__(self, *a, **k):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def get(self, url, headers=None, **kw):
                path = urlsplit(url).path
                if path.endswith("/tools"):
                    outer.tools_reads.append({
                        "locked": outer.locks.get(AGENT) is not None
                        and outer.locks[AGENT].locked(),
                        "lease_held": outer.enters > outer.exits})
                    rows = ([{"id": t, "name": t} for t in CURRENT_TOOLS + CURRENT_TOOLS[:1]]
                            if outer.tools_rows is None else outer.tools_rows)
                    return _Resp(outer.tools_status, rows)
                # A by-id read of the agent row: the pre-P2-S3 observe read
                # (.tools), and N7's read of the agent's own model.
                outer.row_reads += 1
                outer.tools_reads.append({"locked": outer.locks.get(AGENT) is not None
                                          and outer.locks[AGENT].locked(),
                                          "lease_held": outer.enters > outer.exits})
                status = (outer.tools_status if outer.row_status is None
                          else outer.row_status)
                return _Resp(status, {
                    "id": outer.row_id, "name": "s3-being",
                    "model": CURRENT_MODEL,
                    "llm_config": {"model": "synthetic-current-model",
                                   "model_endpoint_type": "openai",
                                   "max_tokens": 4096},
                    "model_settings": {"provider_type": "openai",
                                       "max_output_tokens": 4096,
                                       "parallel_tool_calls": False},
                    "tools": [{"id": t} for t in CURRENT_TOOLS],
                    "secrets": [{"key": "K", "value": ROW_SECRET}],
                    "identities": [{"id": "identity-s3", "name": "n",
                                    "agent_ids": [AGENT, OTHER_AGENT]}]})

            async def request(self, method, url, content=None, headers=None, **kw):
                if method == "PATCH":
                    outer.patches.append(content)
                return _Resp(200, {"id": AGENT})

            def build_request(self, method, url, content=None, headers=None):
                return types.SimpleNamespace(
                    method=method, url=url, content=content, headers=headers)

            async def send(self, req, stream=False):
                return await send_plain(self, req)

        self.ac = _AC

        def get_lock(aid):
            return self.locks.setdefault(aid, asyncio.Lock())

        router = letta_proxy.create_letta_proxy_router(
            get_lock=get_lock, strip_reminders=lambda s: s,
            upstream_base_url="http://127.0.0.1:9", upstream_password=STEWARD_PW,
            allowed_agent_ids={AGENT} if static else None,
            agent_for_token=lambda t: None if static else {TOKEN: AGENT}.get(t),
            lease=_Lease())
        app = FastAPI()
        app.include_router(router)
        self.client = TestClient(app)

    def patch(self, body, *, bearer: str = STEWARD_PW):
        raw = body if isinstance(body, (bytes, bytearray)) else json.dumps(body).encode()
        cap = _Capture()
        lg = logging.getLogger("hearth.letta_proxy")
        old = lg.level
        lg.addHandler(cap)
        lg.setLevel(logging.DEBUG)
        try:
            with mock.patch.object(letta_proxy.httpx, "AsyncClient", self.ac):
                # The real client reads its agent before its settings refresh.
                if bearer == TOKEN:
                    self.client.get(f"/v1/agents/{AGENT}",
                                    headers={"Authorization": f"Bearer {bearer}"})
                r = self.client.patch(f"/v1/agents/{AGENT}", content=raw,
                                      headers={"Authorization": f"Bearer {bearer}",
                                               "Content-Type": "application/json"})
        finally:
            lg.removeHandler(cap)
            lg.setLevel(old)
        return r, cap.lines


class _Resp:
    def __init__(self, status, payload):
        self.status_code = status
        self._payload = payload
        self.content = json.dumps(payload).encode()
        self.headers = {"content-type": "application/json"}

    def json(self):
        return self._payload


def _detail(r) -> str:
    try:
        body = r.json()
    except ValueError:
        return ""
    return str(body.get("detail", "")) if isinstance(body, dict) else ""


def _warnings(lines) -> list[str]:
    return [m for lvl, m in lines if lvl >= logging.WARNING]


def run() -> None:
    # P01 — each refused field alone.
    bad = []
    for field in REFUSED:
        w = _World()
        r, _lines = w.patch({field: VALUE_SENTINEL})
        d = _detail(r)
        if not (r.status_code == 403 and field in d and "(ref: " in d
                and d.startswith("letta_proxy:") and VALUE_SENTINEL not in d
                and not w.patches and w.enters == 0):
            bad.append(f"{field}:{r.status_code}/{len(w.patches)}")
    _record("P01 every refused field -> 403 naming the field (fixed text + ref); "
            "nothing forwarded; no lock or lease taken", not bad, f"wrong={bad}")

    # P02 — never a partial apply.
    w = _World()
    r, _ = w.patch({"description": "fine", "block_ids": ["block-x"]})
    _record("P02 a refused field beside a benign one -> 403 and NOTHING forwarded",
            r.status_code == 403 and not w.patches,
            f"status={r.status_code} forwarded={len(w.patches)}")

    # P03 — an unchanged tool set (another order, a duplicate) is a no-op re-send.
    w = _World()
    same = list(reversed(CURRENT_TOOLS)) + CURRENT_TOOLS[:1]
    r, _ = w.patch({"tool_ids": same})
    _record("P03 tool_ids naming exactly the current tools -> forwarded (200)",
            r.status_code == 200 and len(w.patches) == 1,
            f"status={r.status_code} forwarded={len(w.patches)}")

    # P04 — a change either way is refused.
    changes = {"adds a tool": CURRENT_TOOLS + ["tool-s3-web-search"],
               "drops a tool": CURRENT_TOOLS[:2]}
    bad = []
    for what, ids in changes.items():
        w = _World()
        r, _ = w.patch({"tool_ids": ids})
        if not (r.status_code == 403 and "tool_ids" in _detail(r) and not w.patches):
            bad.append(f"{what}:{r.status_code}/{len(w.patches)}")
    _record("P04 tool_ids that would add or drop a tool -> 403, not forwarded",
            not bad, f"wrong={bad}")

    # P05 — fail closed.
    bad = []
    for what, body, status in (
            ("not a list", {"tool_ids": "tool-s3-one"}, 200),
            ("a non-string id", {"tool_ids": CURRENT_TOOLS[:2] + [7]}, 200),
            ("current set unreadable", {"tool_ids": CURRENT_TOOLS}, 500)):
        w = _World(tools_status=status)
        r, _ = w.patch(body)
        if not (r.status_code == 403 and not w.patches):
            bad.append(f"{what}:{r.status_code}/{len(w.patches)}")
    # Fix round 1 (Codex L3): a 200 whose rows are not all real tool rows is no
    # proof of the current set — mixed, null, missing-id and wrong-type rows.
    one = CURRENT_TOOLS[0]
    for what, rows, submitted in (
            ("an empty row", [{}], []),
            ("a null row", [None], []),
            ("a row with a null id", [{"id": None}], []),
            ("a row with an empty id", [{"id": ""}], []),
            ("a row with a number id", [{"id": 7}], []),
            ("a row that is a bare string", [one], [one]),
            ("a valid row beside an id-less one", [{"id": one}, {"name": "x"}],
             [one])):
        w = _World(tools_rows=rows)
        r, _ = w.patch({"tool_ids": submitted})
        if not (r.status_code == 403 and not w.patches):
            bad.append(f"{what}:{r.status_code}/{len(w.patches)}")
    # ...while a genuinely empty tool set still proves an empty re-send a no-op.
    w = _World(tools_rows=[])
    r, _ = w.patch({"tool_ids": []})
    if not (r.status_code == 200 and len(w.patches) == 1):
        bad.append(f"a genuinely empty set:{r.status_code}/{len(w.patches)}")
    _record("P05 tool_ids malformed, the current set unreadable, or a current "
            "read with malformed rows -> 403 (fail closed); a genuinely empty "
            "set stays valid", not bad, f"wrong={bad}")

    # P06 — the read is under the lock + lease.
    w = _World()
    w.patch({"tool_ids": CURRENT_TOOLS})
    _record("P06 the tool_ids read happens under the lock AND the lease",
            w.tools_reads and all(x["locked"] and x["lease_held"] for x in w.tools_reads),
            f"reads={w.tools_reads}")

    # P13 (integration review I5) — the PATCH's guarded work runs in the
    # route's owner task; whatever it decides there, ONE release path lets go
    # of the lease and of the shared lock, exactly once.
    bad = []
    for what, body, tools_status, status in (
            ("tool_ids unchanged (forwarded)", {"tool_ids": CURRENT_TOOLS}, 200, 200),
            ("tool_ids changed (refused)", {"tool_ids": CURRENT_TOOLS[:2]}, 200, 403),
            ("current tools unreadable (refused)", {"tool_ids": CURRENT_TOOLS},
             500, 403),
            ("a benign field (forwarded)", {"description": "fine"}, 200, 200)):
        w = _World(tools_status=tools_status)
        r, _ = w.patch(body)
        lock = w.locks.get(AGENT)
        if not (r.status_code == status and (w.enters, w.exits) == (1, 1)
                and lock is not None and not lock.locked()):
            bad.append(f"{what}:{r.status_code} lease={w.enters}/{w.exits} "
                       f"locked={lock.locked() if lock is not None else None}")
    _record("P13 every exit decided under the lock + lease (a tool_ids refusal, "
            "an unreadable tool set, a forward) lets go of the lease and the "
            "shared lock exactly once", not bad, f"wrong={bad}")

    # P07 — a benign field is forwarded, warned about by name only.
    w = _World()
    body = json.dumps({"description": VALUE_SENTINEL}).encode()
    r, lines = w.patch(body)
    warned = [m for m in _warnings(lines) if "description" in m]
    w2 = _World()
    r_empty, empty_lines = w2.patch(b"")
    _record("P07 the Steward's benign field -> forwarded byte for byte with ONE warning naming "
            "it (never its value); an empty body still forwards, unwarned",
            r.status_code == 200 and w.patches == [body] and len(warned) == 1
            and not any(VALUE_SENTINEL in m for _, m in lines)
            and r_empty.status_code == 200 and w2.patches == [b""]
            and not _warnings(empty_lines),
            f"status={r.status_code} forwarded={w.patches!r} warned={warned} "
            f"empty={r_empty.status_code}/{w2.patches!r}")

    # P08 — not an object.
    bad = []
    for what, raw in (("not JSON", b"system=" + VALUE_SENTINEL.encode()),
                      ("a JSON array", b'["system"]')):
        w = _World()
        r, _ = w.patch(raw)
        d = _detail(r)
        if not (r.status_code == 400 and d.startswith("letta_proxy:")
                and "(ref: " in d and not w.patches):
            bad.append(f"{what}:{r.status_code}/{len(w.patches)}")
    _record("P08 a body that is not a JSON object -> 400 (fixed text + ref), "
            "nothing forwarded", not bad, f"wrong={bad}")

    # P09 — the Steward override is bound by the policy too.
    w = _World()
    r, _ = w.patch({"block_ids": ["block-x"]}, bearer=STEWARD_PW)
    _record("P09 the Steward override's PATCH of a refused field is refused (403)",
            r.status_code == 403 and not w.patches, f"status={r.status_code}")

    # P12 (fix round 1, Codex M2) — an unknown top-level KEY is caller data: it
    # is still forwarded (the policy forwards unknown fields), but its name never
    # reaches the log; only a known Letta field's name is ever written.
    key_bodies = [
        {KEY_SENTINELS[0]: None},                               # a private word
        {KEY_SENTINELS[1]: 1, KEY_SENTINELS[2]: 2,              # short alphabetic
         "description": "fine"},
        {KEY_SENTINELS[3]: "v"},                                # credential-shaped
        {KEY_SENTINELS[4]: {"nested": "dict at the top level"}},
    ]
    bad = []
    for body in key_bodies:
        w = _World()
        raw = json.dumps(body).encode()
        r, lines = w.patch(raw)
        warned = _warnings(lines)
        if not (r.status_code == 200 and w.patches == [raw] and len(warned) == 1):
            bad.append(f"{sorted(body)[0][:4]}…:{r.status_code}/{len(w.patches)}"
                       f"/{len(warned)}")
        if "description" in body and not any("description" in m for m in warned):
            bad.append("the known field 'description' was not named")
    _record("P12 the Steward's unknown top-level keys are still forwarded with one warning, and "
            "a known field is still named", not bad, f"wrong={bad}")

    # P16 (N7) — SET ASIDE: Letta Code's start-up settings refresh for the
    # agent's OWN model, from a run-scoped caller, is answered and never applied.
    refresh = {"model": CURRENT_MODEL,
               "model_settings": {"provider_type": "openai",
                                  "parallel_tool_calls": True,
                                  "max_output_tokens": 128000,
                                  "note": VALUE_SENTINEL},
               "max_tokens": 128000}
    w = _World()
    r, lines = w.patch(refresh, bearer=TOKEN)
    try:
        answered = r.json()
    except ValueError:
        answered = None
    set_aside = [m for m in _warnings(lines) if "SET ASIDE" in m]
    named = bool(set_aside) and all(f in set_aside[0] for f in refresh)
    leaked = [m for _lvl, m in lines
              if VALUE_SENTINEL in m or ROW_SECRET in m or CURRENT_MODEL in m
              or "128000" in m or AGENT in m]
    scrubbed = (isinstance(answered, dict) and answered.get("id") == AGENT
                and "secrets" not in answered and "identities" not in answered
                and ROW_SECRET not in r.text and OTHER_AGENT not in r.text)
    _record("P16 a run's start-up settings refresh for its own model is SET "
            "ASIDE: 200 with its current row (scrubbed), nothing forwarded, no "
            "lock or lease, one warning naming the fields and no value",
            r.status_code == 200 and scrubbed and not w.patches
            and w.enters == 0 and len(set_aside) == 1 and named and not leaked
            and isinstance(answered, dict)
            and answered.get("llm_config", {}).get("max_tokens") == 4096,
            f"status={r.status_code} scrubbed={scrubbed} "
            f"forwarded={len(w.patches)} lease_enters={w.enters} "
            f"set_aside_lines={len(set_aside)} named={named} "
            f"leaked={len(leaked)} detail={_detail(r)[:90]!r}")

    # P17 — nothing beside that exact request is set aside.
    bad = []
    for what, body, kwargs, bearer in (
            ("another model's handle",
             {**refresh, "model": OTHER_MODEL}, {}, TOKEN),
            ("a field outside the refresh",
             {"model": CURRENT_MODEL, "context_window_limit": 1000}, {}, TOKEN),
            ("a benign field beside it",
             {**refresh, "description": "fine"}, {}, TOKEN),
            ("model_settings without the model",
             {"model_settings": refresh["model_settings"]}, {}, TOKEN),
            ("max_tokens without the model", {"max_tokens": 128000}, {}, TOKEN),
            ("a model that is not a string",
             {"model": {"handle": CURRENT_MODEL}, "max_tokens": 1}, {}, TOKEN),
            ("the Steward override sending the same body",
             refresh, {}, STEWARD_PW),
            ("a static allow-set caller without a live run",
             refresh, {"static": True}, "tok-static-synthetic"),
            ("the agent row cannot be read", refresh, {"row_status": 500}, TOKEN),
            ("the row is another agent's",
             refresh, {"row_id": OTHER_AGENT}, TOKEN)):
        w = _World(**kwargs)
        r, lines = w.patch(body, bearer=bearer)
        if not (r.status_code == 403 and not w.patches and w.enters == 0
                and "(ref: " in _detail(r)
                and not any("SET ASIDE" in m for _lvl, m in lines)
                and ROW_SECRET not in r.text):
            bad.append(f"{what}:{r.status_code}/{len(w.patches)}")
    _record("P17 beside that exact request everything stays refused (403, "
            "nothing forwarded): another model, another field, no model, the "
            "Steward override, an unreadable or foreign row",
            not bad, f"wrong={bad}")

    # P18 — the SET ASIDE row is in the written policy, outside FORWARDED.
    doc = letta_proxy.__doc__ or ""
    _, found, rest = doc.partition("SET ASIDE")
    row = rest.partition("FORWARDED for the Steward with one bounded WARNING")[0] if found else ""
    _record("P18 the SET ASIDE row is written in the policy table (model, "
            "model_settings, max_tokens; run-scoped; nothing applied), before "
            "its FORWARDED rows",
            bool(row) and all(re.search(rf"\b{f}\b", row)
                              for f in ("model", "model_settings", "max_tokens"))
            and "run-scoped" in row.lower() and "nothing" in row.lower(),
            f"found={bool(found)} row_chars={len(row)}")

    # P10 — logs carry no raw id, no value, and no unknown key's NAME.
    leaks = [ln for ln in _log_lines
             if AGENT in ln or VALUE_SENTINEL in ln
             or any(t in ln for t in CURRENT_TOOLS)
             or any(k in ln for k in KEY_SENTINELS)]
    _record("P10 no raw agent id, tool id, field value or unknown key name "
            "(private words, short keys, credential-shaped keys) in any log line",
            not leaks, f"leaks={[ln[:80] for ln in leaks[:3]]}")

    # P11 — the policy is written down where the code lives.
    doc = letta_proxy.__doc__ or ""
    missing = [f for f in REFUSED + ["tool_ids"] if f not in doc]
    # Fix round 3: the table files each refused field under REFUSED and none
    # under the FORWARDED examples (a field the policy moves must move in the
    # table too). A missing section marker reads as an empty section.
    def _section(start: str, end: str) -> str:
        _, found, rest = doc.partition(start)
        return rest.partition(end)[0] if found else ""
    refused_rows = _section("REFUSED —", "ENFORCED:")
    forwarded_rows = _section("FORWARDED for the Steward with one bounded WARNING",
                              "A body that is not a JSON object")
    misfiled = [f for f in REFUSED
                if not re.search(rf"\b{f}\b", refused_rows)
                or re.search(rf"\b{f}\b", forwarded_rows)]
    if not forwarded_rows:
        misfiled.append("<no FORWARDED section>")
    _record("P11 every refused field and tool_ids are named in letta_proxy's "
            "module docstring (the policy table); every refused field sits in "
            "its REFUSED rows, none in its FORWARDED examples",
            not missing and not misfiled,
            f"missing={missing} misfiled={misfiled}")


def main() -> int:
    print("Probe — P2-S3 Hands proxy PATCH field policy (hermetic units)")
    run()
    passed = sum(1 for _, ok, _ in _results if ok)
    total = len(_results)
    print()
    if passed == total:
        print(f"ALL {total} CHECKS PASSED")
        return 0
    print(f"{passed}/{total} passed — {total - passed} FAILED")
    return 1


if __name__ == "__main__":
    sys.exit(main())
