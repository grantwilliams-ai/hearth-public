#!/usr/bin/env python3
"""Synthetic SyncArrayPage-style history pagination checks; no API or database."""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))

import conversation_history  # noqa: E402
import export_chat_history  # noqa: E402
import restore_proof_capture  # noqa: E402

failures: list[str] = []


def check(name: str, condition: bool) -> None:
    print(f"  [{'PASS' if condition else 'FAIL'}] {name}")
    if not condition:
        failures.append(name)


def row(index: int, prefix: str = "implicit", kind: str | None = None) -> NS:
    return NS(
        id=f"{prefix}-{index:04d}",
        message_type=kind or ("user_message" if index % 2 == 0 else "assistant_message"),
        content=f"{prefix}-text-{index:04d}",
        # Every pair shares a timestamp: stable message IDs must retain API order.
        date=datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=index // 2),
    )


class SyncArrayPageFixture:
    """Relevant installed SyncArrayPage behavior: follow each page's final ID."""

    def __init__(self, pages: list[list[NS]]):
        self.pages = pages
        self.after_values: list[str | None] = []

    def __iter__(self):
        after = None
        for page in self.pages:
            self.after_values.append(after)
            for item in page:
                yield item
            if not page:
                return
            after = page[-1].id


class FakeMessages:
    def __init__(self, conversations: dict[str, list[list[NS]]]):
        self.conversations = conversations
        self.calls: list[dict] = []
        self.pages: dict[str, SyncArrayPageFixture] = {}

    def list(self, conversation_id: str, **kwargs):
        self.calls.append({"conversation_id": conversation_id, **kwargs})
        page = SyncArrayPageFixture(self.conversations[conversation_id])
        self.pages[conversation_id] = page
        return page


class DescPageFixture:
    """One desc page as probed on the installed 0.16.8: `.items` is the newest
    `limit` RAW rows, already ascending. Iterating it is the trap — the SDK
    follows `after=<newest id>` and page two is always empty — so the fixture
    records any iteration for the check to catch."""

    def __init__(self, items: list[NS]):
        self.items = list(items)
        self.iterated = False

    def __iter__(self):
        self.iterated = True
        return iter(self.items)


class TailMessages:
    """`limit` applied to RAW rows, `include_return_message_types` after it."""

    def __init__(self, raw_rows: list[NS]):
        self.raw = list(raw_rows)
        self.calls: list[dict] = []
        self.page: DescPageFixture | None = None

    def list(self, conversation_id: str, **kwargs):
        self.calls.append({"conversation_id": conversation_id, **kwargs})
        limit = kwargs.get("limit")
        types = kwargs.get("include_return_message_types") or []
        window = self.raw[-limit:] if limit else list(self.raw)
        self.page = DescPageFixture([r for r in window
                                     if r.message_type in types])
        return self.page


def paged(rows: list[NS], size: int = 100, duplicate_boundary: bool = False) -> list[list[NS]]:
    pages = [rows[i:i + size] for i in range(0, len(rows), size)] or [[]]
    if duplicate_boundary:
        for i in range(1, len(pages)):
            pages[i] = [pages[i - 1][-1], *pages[i]]
    return pages


def _raises_value_error(fn) -> bool:
    try:
        fn()
    except ValueError:
        return True
    return False


def visible_hashes(rows: list[NS]) -> list[str]:
    return [hashlib.sha256(conversation_history.message_text(r).encode()).hexdigest()
            for r in rows]


def main() -> int:
    counts = (0, 1, 99, 100, 101, 199, 200, 201, 999, 1000, 1001)
    for count in counts:
        rows = [row(i) for i in range(count)]
        messages = FakeMessages({"default": paged(rows)})
        got = conversation_history.list_visible_messages(
            NS(conversations=NS(messages=messages)), "synthetic-agent", mode="implicit")
        check(f"{count}-row SyncArrayPage extraction is complete and chronological",
              [r.id for r in got] == [r.id for r in rows]
              and messages.pages["default"].after_values
              == [None, *[rows[i - 1].id for i in range(100, count, 100)]])

    all_rows = [row(i) for i in range(1001)]
    profiles_a = [row(i, "profile-a") for i in range(201)]
    profiles_b = [row(i, "profile-b") for i in range(101)]
    messages = FakeMessages({
        "default": paged(all_rows, duplicate_boundary=True),
        "profile-a": paged(profiles_a), "profile-b": paged(profiles_b),
    })
    client = NS(conversations=NS(messages=messages))
    implicit = conversation_history.list_visible_messages(client, "synthetic-agent", mode="implicit")
    profile_a = conversation_history.list_visible_messages(
        client, "synthetic-agent", mode="profile", conversation_id="profile-a")
    profile_b = conversation_history.list_visible_messages(
        client, "synthetic-agent", mode="profile", conversation_id="profile-b")
    expected = visible_hashes(all_rows)
    check("1001 rows retain each ID once, stable equal-timestamp order, and sentinels",
          [r.id for r in implicit] == [r.id for r in all_rows]
          and len({r.id for r in implicit}) == 1001
          and visible_hashes(implicit)[[0, 500, 1000][0]] == expected[0]
          and visible_hashes(implicit)[500] == expected[500]
          and visible_hashes(implicit)[-1] == expected[-1])
    check("implicit and two profile conversations remain isolated",
          len(profile_a) == 201 and len(profile_b) == 101
          and all(r.id.startswith("implicit-") for r in implicit)
          and all(r.id.startswith("profile-a-") for r in profile_a)
          and all(r.id.startswith("profile-b-") for r in profile_b))
    check("visible-only asc extraction and export/restore consumers share the helper",
          all(c["order"] == "asc" and c["include_return_message_types"]
              == ["user_message", "assistant_message"] for c in messages.calls)
          and export_chat_history.conversation_history.list_visible_messages is conversation_history.list_visible_messages
          and restore_proof_capture.conversation_history.list_visible_messages is conversation_history.list_visible_messages)
    missing = [r for r in all_rows if r.id != "implicit-0100"]
    missing_client = NS(conversations=NS(messages=FakeMessages({"default": paged(missing)})))
    missing_hashes = visible_hashes(conversation_history.list_visible_messages(
        missing_client, "synthetic-agent", mode="implicit"))
    check("a missing page-boundary row is observable rather than silently accepted",
          missing_hashes != expected and len(missing_hashes) == 1000)

    # Restore proof intentionally fingerprints all implicit message types separately.
    all_type_rows = [*all_rows, row(1002, kind="tool_call_message")]
    restore_messages = FakeMessages({"default": paged(all_rows), "profile-a": paged(profiles_a)})
    fake_client = NS(
        agents=NS(
            retrieve=lambda **_: NS(system="", llm_config=None, embedding_config=None),
            blocks=NS(list=lambda **_: []), tools=NS(list=lambda **_: []),
            passages=NS(list=lambda **_: []),
            messages=NS(list=lambda **_: SyncArrayPageFixture(paged(all_type_rows))),
        ), conversations=NS(messages=restore_messages),
    )
    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / "proof.json"
        with mock.patch.object(restore_proof_capture, "Letta", lambda **_: fake_client), \
             mock.patch.object(restore_proof_capture, "load_env", lambda: {"LETTA_SERVER_PASSWORD": "synthetic"}):
            code = restore_proof_capture.capture(
                "synthetic", out, None, "http://invalid", thread_cids={"A": "profile-a"},
                agent_id="synthetic-agent", letta_base_url="http://invalid", letta_api_key="synthetic")
        proof = json.loads(out.read_text(encoding="utf-8"))
    check("restore proof retains all-type implicit semantics and separate profile hashes",
          code == 0 and proof["history"]["persisted_count_from_list"] == 1002
          and proof["threads"]["A"]["count"] == 201)
    check("export-visible hash set is complete before any display limit could apply",
          set(visible_hashes(implicit)) == set(expected) and len(implicit[-30:]) == 30)

    # The bounded newest-end read the per-turn read-back uses: one request,
    # `.items` only, and a budget counted in RAW rows.
    hidden = [row(i, "implicit", kind="reasoning_message") for i in (900, 901, 902)]
    long_raw = [*[row(i) for i in range(500)], *hidden, row(999)]
    tail_messages = TailMessages(long_raw)
    tail_client = NS(conversations=NS(messages=tail_messages))
    tail = conversation_history.recent_visible_tail(
        tail_client, "synthetic-agent", mode="implicit", raw_limit=64)
    expected_tail = [r for r in long_raw[-64:]
                     if r.message_type in conversation_history.VISIBLE_TYPES]
    check("a bounded tail is ONE request, desc, with the raw-row limit sent",
          len(tail_messages.calls) == 1
          and tail_messages.calls[0]["order"] == "desc"
          and tail_messages.calls[0]["limit"] == 64
          and tail_messages.calls[0]["conversation_id"] == "default"
          and tail_messages.calls[0]["include_return_message_types"]
          == ["user_message", "assistant_message"])
    check("the tail is the newest rows oldest-first, and the page is never iterated",
          [r.id for r in tail] == [r.id for r in expected_tail]
          and tail[-1].id == "implicit-0999"
          and tail_messages.page is not None
          and tail_messages.page.iterated is False)
    check("the limit counts RAW rows, so a filtered tail comes back short",
          len(tail) == 64 - len(hidden))
    check("a bounded tail refuses an unresolved conversation target like the full read",
          _raises_value_error(lambda: conversation_history.recent_visible_tail(
              tail_client, "synthetic-agent", mode="profile", raw_limit=64)))

    # Hearth notes are user rows opening with the tag since 2026-09-29; like the
    # system rows they replaced, no visible-history view (history, export,
    # restore proof) shows them. A Steward row merely MENTIONING the tag stays.
    note = NS(id="note-1", message_type="user_message",
              content=[NS(text="[Hearth context] It is now Tuesday; about 9 hours has passed.")],
              date=datetime(2026, 1, 2, tzinfo=timezone.utc))
    steward = NS(id="steward-1", message_type="user_message",
                 content="Quoting it: [Hearth context] is the house's tag.",
                 date=datetime(2026, 1, 2, tzinfo=timezone.utc))
    check("a Hearth note row is never visible; a Steward row that mentions the tag is",
          [r.id for r in conversation_history._dedupe_visible([note, steward])] == ["steward-1"]
          and conversation_history.is_hearth_note(note)
          and not conversation_history.is_hearth_note(steward))

    print(f"\n{len(failures)} FAILED" if failures else "\nALL PASS")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
