#!/usr/bin/env python3
"""Whose tool is this registry row? (R-3)

Letta's tool registry is keyed by NAME, and upsert-by-name REPLACES the row
for every agent holding it. Being names fold to an identifier by lowercasing
and turning spaces/hyphens/dots into underscores, so two valid names can fold
to one (`Dawn Star` / `dawn-star`, `Image` / `image`) and therefore to one
tool name. Everything that writes a tool row — the Well-Being Center's
attach / repair / refresh and the three registrar CLIs — has to ask the same
question before it writes, and get the same answer, so the question lives
here in one place.

Standard library only, and no Letta import: the CLIs call this before they
build a client, and tool_manager re-exports it. Nothing here logs, and
nothing here hands back tool source or a tool id — callers get names and
booleans.
"""

from __future__ import annotations

import re

# A rendered body states whose it is in one of two structured ways: the home
# path it reads and writes, or the author stamp it signs with. Every
# registrar's render_source refuses to register a body that never substituted
# its being placeholder, so one of these (or, on the shared tree, the
# docstring) always carries the name.
_BAKED_HOME_RE = re.compile(r"/mnt/vault/beings/([^/\n\"']+)/")
_BAKED_STAMP_RE = re.compile(
    r"""["']?(?:being|author|requested_by)["']?\s*[:=]\s*["']([^"'\n]+)["']""")

# The Community tree sits under the beings root but is nobody's home, so a
# path into it is never evidence of ownership. tool_manager passes the value
# it derives from the registrar; the CLIs, which never touch shared-tree
# tools, take this default.
SHARED_TREE = "_shared"


def baked_names(src: str, shared_tree: str = SHARED_TREE) -> set[str]:
    """Being names a rendered tool body STATES it belongs to: its home path
    and its author stamp. Structured evidence only, never prose."""
    homes = {h for h in _BAKED_HOME_RE.findall(src) if h != shared_tree}
    return homes | set(_BAKED_STAMP_RE.findall(src))


def body_belongs_to(src: str | None, being: str,
                    shared_tree: str = SHARED_TREE) -> bool:
    """True when this registry body was rendered for `being`.

    A body that states an owner is taken at its word, and a body that states a
    DIFFERENT one is refused outright: `Image` and `image` fold to one
    identifier, and the body rendered for `Image` carries the ordinary word
    "image" right through its prose, so reading prose after a contradiction
    would hand one being the other's tool.

    Prose is evidence only where the body states no owner at all — the
    Community bundle, which lives on the shared tree and names its being in
    its docstring alone. There the name must stand alone as a word: the
    boundary is what stops a room called `library/community` passing for a
    being called `community`, `shared` matching the `_shared` tree, or a
    folded identifier (`..._dawn_star`) matching a being name."""
    if not src:
        return False
    baked = baked_names(src, shared_tree)
    if baked:
        return being in baked
    return re.search(
        rf"(?<![A-Za-z0-9_\-/]){re.escape(being)}(?![A-Za-z0-9_\-/])",
        src) is not None


def registry_row(client, tool_name: str):
    """The global registry row for ONE tool name, or None if it is not there.

    Name-filtered so a large registry is never paged through; the name is
    re-checked on the way out so a server that ignored the filter still cannot
    hand back the wrong row."""
    try:
        rows = list(client.tools.list(name=tool_name))
    except TypeError:                 # a client without the name filter
        rows = list(client.tools.list())
    for t in rows:
        if getattr(t, "name", None) == tool_name:
            return t
    return None


def foreign_owned(client, tool_names, being: str,
                  shared_tree: str = SHARED_TREE) -> list[str]:
    """Which of these tool names are already registered to a DIFFERENT being.

    Order follows `tool_names`. A name with no row yet, and a name whose row
    is this being's own, are both free to write — so an empty list means the
    caller may go ahead."""
    foreign: list[str] = []
    for name in tool_names:
        row = registry_row(client, name)
        if row is not None and not body_belongs_to(
                getattr(row, "source_code", None), being, shared_tree):
            foreign.append(name)
    return foreign
