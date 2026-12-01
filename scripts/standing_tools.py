#!/usr/bin/env python3
"""The Hearth's standing tools — the ONE definition of that set.

A standing tool is a Hearth-registered row in Letta's GLOBAL tool registry
that carries a bare name (no per-being suffix) and belongs to no being: the
three Orchestra day signals (`go_to`, `leave_room`, `end_day`) and the web
capability's page reader (`read_webpage`). Each can be attached to nobody for
long stretches and must still be there the next time it is wanted.

Two cleanups look at the registry by NAME, and both must leave these alone:

  - the orphan sweep (scripts/sweep_orphan_tools.py, and residue_report.py
    through it), which would otherwise call an unattached standing row an
    orphan and delete it;
  - per-being / per-probe teardown (scripts/probe_lifecycle.py
    `_get_probe_tools`, used by being_lifecycle.py too), which finds a being's
    tools by name SUFFIX. A being called `webpage` has the suffix `_webpage`,
    and `read_webpage` ends with it; `to`, `room` and `day` meet `go_to`,
    `leave_room` and `end_day` the same way. Those are valid being names, so
    the exemption lives here and not in a rule about names.

The names are derived from the registrars themselves, never copied, so this
set cannot drift from what is registered. A new global Hearth tool is added
HERE and both cleanups follow.
"""
from __future__ import annotations

from register_runtime_tools import SIGNAL_FUNCS
from register_web_tools import TOOL_NAME as WEB_READER_NAME

STANDING_TOOL_NAMES: frozenset[str] = (
    frozenset(f.__name__ for f in SIGNAL_FUNCS) | {WEB_READER_NAME})

# Letta's OWN shared rows (base, memory, sleeptime, voice, multi-agent,
# built-in and file tools), by name — `LETTA_TOOL_SET` in the installed
# 0.16.8's letta/constants.py, read 2026-10-12. They carry bare names too
# (`search` meets web_search and conversation_search, `message` meets
# send_message). Teardown normally knows them by their type; this list is for
# a registry row that arrives WITHOUT a type, so that a missing field can
# neither delete one of these nor leave a being's real tool behind. Letta
# re-seeds these rows itself; a name it adds later is still caught by type.
LETTA_SHARED_TOOL_NAMES: frozenset[str] = frozenset({
    "send_message", "conversation_search",
    "archival_memory_insert", "archival_memory_search",
    "core_memory_append", "core_memory_replace", "memory", "memory_apply_patch",
    "memory_replace", "memory_insert", "memory_rethink", "memory_finish_edits",
    "search_memory", "store_memories", "rethink_user_memory",
    "finish_rethinking_memory",
    "send_message_to_agent_and_wait_for_reply",
    "send_message_to_agents_matching_tags", "send_message_to_agent_async",
    "run_code", "run_code_with_tools", "web_search", "fetch_webpage",
    "open_files", "grep_files", "semantic_search_files",
})
