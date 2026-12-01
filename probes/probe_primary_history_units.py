#!/usr/bin/env python3
"""Synthetic Primary Conversation and complete-history contract checks."""

from __future__ import annotations

import hashlib
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

import yaml

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))

import being_config  # noqa: E402
import conversation_history  # noqa: E402

failures: list[str] = []


def check(name: str, condition: bool) -> None:
    print(f"  [{'PASS' if condition else 'FAIL'}] {name}")
    if not condition:
        failures.append(name)


class FakeMessages:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    def list(self, **kwargs):
        self.calls.append(kwargs)
        return list(self.rows[kwargs["conversation_id"]])


def row(index: int, prefix: str) -> NS:
    text = f"{prefix}-{index:03d}"
    return NS(id=f"{prefix}-id-{index:03d}",
              message_type="user_message" if index % 2 == 0 else "assistant_message",
              content=text,
              date=datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=index))


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        manifests = {
            "implicit-fixture": {
                "schema_version": 1, "agent_id": "internal-a",
                "primary_conversation": {"mode": "implicit"},
            },
            "profile-fixture": {
                "schema_version": 1, "agent_id": "internal-b",
                "primary_conversation": {"mode": "profile", "profile_key": "room-main"},
                "conversation_profiles": [
                    {"key": "room-main", "label": "Main room",
                     "conversation_id": "internal-conv-main"},
                    {"key": "room-alt", "label": "Alternate room",
                     "conversation_id": "internal-conv-alt"},
                ],
            },
            "unconfigured-fixture": {"schema_version": 1, "agent_id": "internal-c"},
            "missing-fixture": {
                "schema_version": 1, "agent_id": "internal-d",
                "primary_conversation": {"mode": "profile", "profile_key": "gone"},
                "conversation_profiles": [],
            },
        }
        for name, data in manifests.items():
            (root / f"{name}.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")

        with mock.patch.object(being_config, "BEINGS_ROOT", root):
            implicit = being_config.primary_conversation("implicit-fixture")
            profile = being_config.primary_conversation("profile-fixture")
            check("explicit implicit primary resolves only implicit",
                  implicit["mode"] == "implicit" and implicit["conversation_key"] == "implicit")
            check("explicit profile primary resolves by immutable public key",
                  profile["mode"] == "profile" and profile["profile_key"] == "room-main"
                  and profile["label"] == "Main room")
            try:
                being_config.primary_conversation("unconfigured-fixture")
                unconfigured = False
            except being_config.PrimaryConversationUnconfigured:
                unconfigured = True
            check("missing primary declaration fails visibly", unconfigured)
            try:
                being_config.primary_conversation("missing-fixture")
                missing = False
            except being_config.PrimaryConversationMissing:
                missing = True
            check("missing configured profile fails without implicit fallback", missing)

            duplicate = dict(manifests["profile-fixture"])
            duplicate["conversation_profiles"] = [
                {"key": "room-main", "label": "Primary one",
                 "conversation_id": "internal-conv-one"},
                {"key": "room-main", "label": "Primary two",
                 "conversation_id": "internal-conv-two"},
            ]
            (root / "duplicate-key-fixture.yaml").write_text(
                yaml.safe_dump(duplicate), encoding="utf-8")
            try:
                being_config.primary_conversation("duplicate-key-fixture")
                duplicate_key_rejected = False
            except being_config.PrimaryConversationMissing:
                duplicate_key_rejected = True
            check("duplicate Primary profile keys fail closed without selecting either",
                  duplicate_key_rejected)

        implicit_rows = [row(i, "implicit") for i in range(250)]
        profile_a = [row(i, "profile-a") for i in range(17)]
        profile_b = [row(i, "profile-b") for i in range(23)]
        # A duplicate from Letta's profile trace must be removed client-side.
        profile_a.insert(8, profile_a[7])
        fake_messages = FakeMessages({
            "default": implicit_rows,
            "internal-profile-a": profile_a,
            "internal-profile-b": profile_b,
        })
        client = NS(conversations=NS(messages=fake_messages))
        got_implicit = conversation_history.list_visible_messages(
            client, "internal-agent", mode="implicit")
        got_a = conversation_history.list_visible_messages(
            client, "internal-agent", mode="profile",
            conversation_id="internal-profile-a")
        got_b = conversation_history.list_visible_messages(
            client, "internal-agent", mode="profile",
            conversation_id="internal-profile-b")
        check("250-row history is complete and oldest-first",
              len(got_implicit) == 250
              and got_implicit[0].content == "implicit-000"
              and got_implicit[125].content == "implicit-125"
              and got_implicit[-1].content == "implicit-249")
        ids = [r.id for r in got_implicit]
        check("250-row history has no duplicates and preserves complete hash set",
              len(ids) == len(set(ids)) == 250
              and {hashlib.sha256(r.content.encode()).hexdigest() for r in got_implicit}
              == {hashlib.sha256(r.content.encode()).hexdigest() for r in implicit_rows})
        check("implicit plus two profiles remain completely isolated",
              len(got_a) == 17 and len(got_b) == 23
              and all(r.content.startswith("implicit-") for r in got_implicit)
              and all(r.content.startswith("profile-a-") for r in got_a)
              and all(r.content.startswith("profile-b-") for r in got_b))
        check("all extraction calls use asc visible-only canonical semantics",
              all(c.get("order") == "asc"
                  and c.get("include_return_message_types")
                  == ["user_message", "assistant_message"]
                  for c in fake_messages.calls))
        export_hashes = [hashlib.sha256(r.content.encode()).hexdigest()
                         for r in got_implicit]
        proof_hashes = [hashlib.sha256(conversation_history.message_text(r).encode()).hexdigest()
                        for r in got_implicit]
        check("canonical visible-message hashing preserves complete ordered text",
              export_hashes == proof_hashes and len(export_hashes) == 250)

    print(f"\n{len(failures)} FAILED" if failures else "\nALL PASS")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
