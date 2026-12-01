#!/usr/bin/env python3
"""Probe — tool_manager.refresh_bundle + the R-3 collision guard (I-6 / R-3).

Hermetic: an in-memory fake Letta registry (tool rows keyed by NAME, upsert
keeping the row's id — the installed 0.16.8 behaviour the lead probed) plus a
fake attachment map. Real registrar sources are rendered through
provisioner.CUSTOM_GROUPS, so the bodies under test are the ones provisioning
would write. No Letta, no network, no vault writes.

Run: /mnt/vault/work/hearth-dev/.venv/bin/python3 probes/probe_tool_refresh_units.py

Cases:
  F01  every member already current            -> unchanged, ZERO upserts
  F02  stale bodies                            -> refreshed, one upsert each,
                                                  same ids, NEVER attached
  F03  a member that is not attached           -> missing (repair's job)
  F04  a row baked for a COLLIDING being       -> collision, nothing upserted
  F05  the upsert returns a different row      -> ToolManagerError, stops
  F06  a member fails to render                -> ToolManagerError, ZERO upserts
  F07  no ids / no source in the result
  F08  refusals mirror repair (unknown key, capability-owned bundle)
  F09  Community (shared tree, name only in prose) refreshes, and refuses for
       the colliding being
  F10  _attach_one refuses a colliding row; the normal cases are unchanged
  F11  repair is byte-for-byte what it was: missing-only, no source rewrite
  F12  route POST /tools/refresh — four lists, same gate stack + courtesy
       refresh as repair, 400 refusals, no agent_id in the body
  F13  being-manager.html — a Refresh control on the same handler, the four
       lists rendered plainly, legible sizes
  D6   contradictory ownership refuses: a body that names a DIFFERENT owner
       is never rescued by prose (`Image`/`image`, `Journal`/`journal`), and
       the prose-only Community bodies do not accept a room path as a name
  D14  identity before content — a lookup landing on a row the agent does not
       hold is a collision, never compared and never written; a stop partway
       names what had already changed, in the engine and in the route; a row
       that appeared after the snapshot never enters deletion rollback
  D7   attach_bundle runs the same ownership check before delegating its
       writes to the provisioner, and refuses the whole bundle
  M2   the three registrar CLIs run that same check (one shared
       implementation) before their first detach or upsert: a foreign-owned
       name refuses with nothing touched; an own or absent row proceeds
  R1-7 (OCT-06) every path that turns a registrar body into a tool row — the
       provisioner, the Well-Being Center's attach and its Refresh — passes
       the registrar's RETURN_CHAR_LIMIT when the module declares one (the six
       reader registrars) and nothing otherwise
"""

from __future__ import annotations

import contextlib
import io
import re
import sys
import tempfile
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO))

import provisioner        # noqa: E402
import tool_manager       # noqa: E402
import tool_ownership     # noqa: E402
import being_config       # noqa: E402
import manage_router      # noqa: E402
import render_orientation  # noqa: E402
from fastapi import FastAPI                 # noqa: E402
from fastapi.testclient import TestClient   # noqa: E402

import probe_conc001_inprocess_routes_lock_lease_units as conc  # noqa: E402

_results: list[tuple[str, bool, str]] = []

# Two names that fold to ONE identifier — the R-3 shape.
BEING = "anya"
OTHER = "Anya"
IDENT = tool_manager.compute_ident(BEING)
AGENT = "agent-SECRET-DO-NOT-LEAK-REFRESH"


def _record(case: str, ok: bool, detail: str = "") -> None:
    _results.append((case, ok, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {case}" + (f" — {detail}" if detail else ""))


# ── the fake registry ───────────────────────────────────────────────────────

class _Row:
    def __init__(self, tool_id: str, name: str, source_code: str) -> None:
        self.id = tool_id
        self.name = name
        self.source_code = source_code


class FakeClient:
    """Registry keyed by tool NAME. upsert replaces the body and KEEPS the id
    (installed Letta 0.16.8); `id_swap` makes one name hand back a different
    row instead, which is the surprise refresh must stop on."""

    def __init__(self, rows: dict[str, str], attached: list[str], *,
                 id_swap: str | None = None) -> None:
        self.registry = {n: _Row(f"tool-{n}", n, s) for n, s in rows.items()}
        self.attached = {n: f"tool-{n}" for n in attached}
        self.upserts: list[str] = []
        self.upsert_kwargs: list[dict] = []   # OCT-06: what each upsert carried besides the source
        self.attach_calls: list[str] = []
        self.detach_calls: list[str] = []
        self.deletes: list[str] = []
        self._id_swap = id_swap
        outer = self

        class _Tools:
            def list(self, name=None, limit=None):
                rows = list(outer.registry.values())
                return [r for r in rows if r.name == name] if name else rows

            def upsert(self, source_code=None, **kw):
                tname = _def_name(source_code)
                outer.upserts.append(tname)
                outer.upsert_kwargs.append(dict(kw))
                row = outer.registry.get(tname)
                tid = (f"tool-{tname}-NEW" if tname == outer._id_swap
                       else (row.id if row else f"tool-{tname}"))
                outer.registry[tname] = _Row(tid, tname, source_code)
                return outer.registry[tname]

            def delete(self, tool_id=None, **kw):
                outer.deletes.append(tool_id)

        class _AgTools:
            def list(self, agent_id=None, limit=None):
                # An attachment points at a tool id and does not depend on
                # what the registry still holds — that is how "attached, but
                # the row is gone" happens.
                return [_Row(tid, n, "") for n, tid in outer.attached.items()]

            def attach(self, tool_id=None, agent_id=None, **kw):
                outer.attach_calls.append(tool_id)

            def detach(self, tool_id=None, agent_id=None, **kw):
                outer.detach_calls.append(tool_id)

        class _Agents:
            tools = _AgTools()

        self.tools = _Tools()
        self.agents = _Agents()
        self.mutations = self.upserts        # conc's shared assertions read this


def _def_name(src: str) -> str:
    m = re.search(r"^def\s+([A-Za-z0-9_]+)\s*\(", src or "", re.M)
    return m.group(1) if m else ""


def _render(key: str, being: str = BEING) -> dict[str, str]:
    """Fresh bodies for one bundle, name -> source (the real registrars)."""
    mod, funcs, _subdirs = provisioner.CUSTOM_GROUPS[key]
    ident = tool_manager.compute_ident(being)
    return {f"{f.__name__}_{ident}": mod.render_source(
        f, being=being, being_ident=ident) for f in funcs}


def _stale(rows: dict[str, str]) -> dict[str, str]:
    """The same bodies as they were before someone edited the registrar."""
    return {n: s.replace('"""', '"""OLD BODY — pre-edit.\n', 1)
            for n, s in rows.items()}


def _refresh(client) -> dict:
    return tool_manager.refresh_bundle(client, AGENT, BEING, IDENT, "journal")


def _has_needle(obj, needle: str) -> bool:
    if isinstance(obj, str):
        return needle in obj
    if isinstance(obj, dict):
        return any(_has_needle(k, needle) or _has_needle(v, needle)
                   for k, v in obj.items())
    if isinstance(obj, (list, tuple, set)):
        return any(_has_needle(v, needle) for v in obj)
    return False


# ── ownership evidence (defect 6) ───────────────────────────────────────────

def test_ownership() -> None:
    """A body that names an owner must never be handed to a different being
    on the strength of prose. `Image`/`image` and `Journal`/`journal` are
    valid names that fold to one identifier, and each body is full of its own
    word."""
    for bundle, hi, lo in (("image", "Image", "image"),
                           ("journal", "Journal", "journal")):
        mod, funcs, _subdirs = provisioner.CUSTOM_GROUPS[bundle]
        ident = tool_manager.compute_ident(hi)
        srcs = [mod.render_source(f, being=hi, being_ident=ident) for f in funcs]
        _record(f"D6 {bundle}: a body baked for {hi!r} is refused for {lo!r}",
                not any(tool_manager._body_belongs_to(s, lo) for s in srcs),
                f"{len(srcs)} bodies")
        _record(f"D6 {bundle}: the same bodies still belong to {hi!r}",
                all(tool_manager._body_belongs_to(s, hi) for s in srcs))

    # The shared Community tree is under the beings root but is nobody's home,
    # so it must not read as a baked owner — otherwise every Community body
    # would look like it belonged to someone else.
    cmod, cfuncs, _cs = provisioner.CUSTOM_GROUPS["community"]
    prose = cmod.render_source(cfuncs[0], being="Community",
                               being_ident="community")
    _record("D6 the shared tree is not ownership evidence",
            tool_manager._SHARED_TREE not in tool_manager._baked_names(prose)
            and tool_manager._baked_names(prose) == set(),
            f"baked={sorted(tool_manager._baked_names(prose))}")
    _record("D6 prose-only body: a room path is not a being name "
            "(library/community != the being 'community')",
            tool_manager._body_belongs_to(prose, "Community")
            and not tool_manager._body_belongs_to(prose, "community"))

    # End to end: refresh must leave the other being's image tools alone.
    mod, funcs, _subdirs = provisioner.CUSTOM_GROUPS["image"]
    hi_ident = tool_manager.compute_ident("Image")
    rows = {f"{f.__name__}_{hi_ident}": mod.render_source(
        f, being="Image", being_ident=hi_ident) for f in funcs}
    c = FakeClient(dict(rows), list(rows))
    out = tool_manager.refresh_bundle(c, AGENT, "image", hi_ident, "image")
    _record("D6 refresh for 'image' will not rewrite 'Image's tools",
            sorted(out["collisions"]) == sorted(rows) and not c.upserts
            and out["refreshed"] == [],
            f"collisions={len(out['collisions'])} upserts={len(c.upserts)}")


# ── engine cases ────────────────────────────────────────────────────────────

def test_engine() -> None:
    fresh = _render("journal")
    names = sorted(fresh)

    # F01 — nothing to do: bodies already current.
    c = FakeClient(dict(fresh), list(fresh))
    out = _refresh(c)
    _record("F01 current bundle -> unchanged, no upsert, no attach",
            out["status"] == "ok" and sorted(out["unchanged"]) == names
            and out["refreshed"] == [] and not c.upserts and not c.attach_calls,
            f"unchanged={len(out['unchanged'])} upserts={len(c.upserts)}")

    # F02 — the registrar was edited: every member is rewritten in place.
    c = FakeClient(_stale(fresh), list(fresh))
    ids_before = {n: c.registry[n].id for n in fresh}
    out = _refresh(c)
    _record("F02 stale bodies -> refreshed once each, ids stable, no attach",
            sorted(out["refreshed"]) == names and sorted(c.upserts) == names
            and all(c.registry[n].id == ids_before[n] for n in fresh)
            and not c.attach_calls and not c.detach_calls,
            f"refreshed={out['refreshed']} attach={len(c.attach_calls)}")
    _record("F02 the fresh body actually landed in the registry",
            all(c.registry[n].source_code == fresh[n] for n in fresh))

    # F03 — a member is not attached: refresh leaves it to repair.
    absent = names[0]
    c = FakeClient(_stale(fresh), [n for n in fresh if n != absent])
    out = _refresh(c)
    _record("F03 unattached member -> missing, never upserted",
            out["missing"] == [absent] and absent not in c.upserts
            and out["refreshed"] == [n for n in names if n != absent],
            f"missing={out['missing']} upserts={c.upserts}")

    # F04 — the row belongs to a being whose name folds to the same ident.
    other = _render("journal", OTHER)      # same folded ident -> same names
    c = FakeClient(dict(other), list(fresh))
    out = _refresh(c)
    _record("F04 colliding owner -> collision, nothing upserted",
            sorted(out["collisions"]) == names and not c.upserts
            and out["refreshed"] == [],
            f"collisions={out['collisions']} upserts={len(c.upserts)}")
    _record("F04 the other being's bodies are left byte-for-byte alone",
            all(c.registry[n].source_code == other[n] for n in names))

    # F04b — attached but the registry row has gone missing: owner unknowable.
    c = FakeClient({names[1]: _stale(fresh)[names[1]]}, list(fresh))
    out = _refresh(c)
    _record("F04b attached row absent from the registry -> collision, no upsert",
            out["collisions"] == [names[0]] and names[0] not in c.upserts,
            f"collisions={out['collisions']}")

    # F05 — the upsert hands back a different row: stop, touch nothing else.
    c = FakeClient(_stale(fresh), list(fresh), id_swap=names[0])
    err = None
    try:
        _refresh(c)
    except tool_manager.ToolManagerError as e:
        err = e
    _record("F05 id surprise -> ToolManagerError, later members untouched",
            err is not None and c.upserts == [names[0]]
            and not c.attach_calls and not c.detach_calls and not c.deletes,
            f"err={type(err).__name__} upserts={c.upserts}")

    # D14a/b — the name lookup lands on a row this agent does NOT hold. That
    # is decided on identity, before the source is compared and before any
    # write, whether the body happens to match or not.
    for label, rows in (("identical source", dict(fresh)),
                        ("changed source", _stale(fresh))):
        c = FakeClient(rows, list(fresh))
        c.registry[names[0]].id = "tool-SOMEONE-ELSES-ROW"
        out = _refresh(c)
        _record(f"D14 lookup id != attached id ({label}) -> collision, "
                f"no compare, no upsert",
                out["collisions"] == [names[0]]
                and names[0] not in out["unchanged"]
                and names[0] not in c.upserts,
                f"collisions={out['collisions']} unchanged={out['unchanged']}")

    # D14c — a stop partway carries the names that DID change.
    c = FakeClient(_stale(fresh), list(fresh), id_swap=names[1])
    err = None
    try:
        _refresh(c)
    except tool_manager.ToolManagerError as e:
        err = e
    _record("D14 a mid-bundle stop reports what was already applied",
            err is not None and getattr(err, "applied", None) == [names[0]]
            and c.upserts == [names[0], names[1]],
            f"applied={getattr(err, 'applied', None)}")

    # F06 — render fails on the SECOND member: nothing may have been written.
    c = FakeClient(_stale(fresh), list(fresh))
    mod = provisioner.CUSTOM_GROUPS["journal"][0]
    real = mod.render_source
    calls = {"n": 0}

    def _boom(func, being=None, being_ident=None):
        calls["n"] += 1
        if calls["n"] == 2:
            raise SystemExit("template broken")
        return real(func, being=being, being_ident=being_ident)

    err = None
    with mock.patch.object(mod, "render_source", _boom):
        try:
            _refresh(c)
        except tool_manager.ToolManagerError as e:
            err = e
    _record("F06 a render failure mutates nothing",
            err is not None and not c.upserts and not c.attach_calls,
            f"err={type(err).__name__} upserts={len(c.upserts)}")

    # F07 — §2.1: names and counts leave the module, never ids or source.
    c = FakeClient(_stale(fresh), list(fresh))
    out = _refresh(c)
    _record("F07 result carries no tool id and no source",
            not _has_needle(out, "tool-") and not _has_needle(out, "def ")
            and not _has_needle(out, AGENT),
            f"keys={sorted(out)}")

    # F08 — the same refusals repair gives, in the same shape.
    c = FakeClient(dict(fresh), list(fresh))
    unknown = tool_manager.refresh_bundle(c, AGENT, BEING, IDENT, "nope")
    cap = tool_manager.refresh_bundle(c, AGENT, BEING, IDENT, "lattice")
    always = tool_manager.refresh_bundle(c, AGENT, BEING, IDENT, "letta_memory")
    _record("F08 unknown / capability-owned / always-on -> refused, no upsert",
            unknown == {"status": "refused", "key": "nope",
                        "reason": "unknown bundle"}
            and cap["status"] == "refused"
            and cap["reason"] == "manage via capabilities (lattice)"
            and always["status"] == "refused" and not c.upserts,
            f"cap={cap.get('reason')!r}")

    # F09 — Community: the shared tree, so most bodies name the being only in
    # their docstring. Ownership must still be decidable both ways.
    cfresh = _render("community")
    cstale = _stale(cfresh)
    c = FakeClient(dict(cstale), list(cfresh))
    out = tool_manager.refresh_bundle(c, AGENT, BEING, IDENT, "community")
    _record("F09 shared-tree bundle refreshes (name lives only in the prose)",
            sorted(out["refreshed"]) == sorted(cfresh) and not out["collisions"],
            f"refreshed={len(out['refreshed'])} collisions={out['collisions']}")
    c = FakeClient(_render("community", OTHER), list(cfresh))
    out = tool_manager.refresh_bundle(c, AGENT, BEING, IDENT, "community")
    _record("F09 the colliding being's shared-tree bodies -> collision",
            sorted(out["collisions"]) == sorted(cfresh) and not c.upserts,
            f"collisions={len(out['collisions'])} upserts={len(c.upserts)}")


# ── _attach_one + repair ────────────────────────────────────────────────────

def test_attach_and_repair() -> None:
    fresh = _render("journal")
    names = sorted(fresh)
    mod, funcs, _subdirs = provisioner.CUSTOM_GROUPS["journal"]
    func = funcs[0]

    # F10 — a row registered to the colliding being is never overwritten.
    other = _render("journal", OTHER)
    c = FakeClient({names[0]: other[names[0]]}, [])
    err = None
    try:
        tool_manager._attach_one(c, AGENT, mod, func, BEING, IDENT)
    except tool_manager.ToolManagerError as e:
        err = e
    _record("F10 _attach_one refuses a row registered to another being",
            err is not None and not c.upserts and not c.attach_calls,
            f"err={type(err).__name__}")

    # F10b — the ordinary paths are unchanged: a brand-new name is created and
    # recorded for rollback; the being's own existing row is re-upserted and is
    # NOT recorded (HR-007 — rollback must never delete a pre-existing row).
    c = FakeClient({}, [])
    created: list[str] = []
    got = tool_manager._attach_one(c, AGENT, mod, func, BEING, IDENT,
                                   pre=set(), created_tool_ids=created)
    _record("F10b new name -> upsert + attach, id recorded for rollback",
            got == names[0] and c.upserts == [names[0]]
            and len(c.attach_calls) == 1 and len(created) == 1,
            f"created={len(created)}")
    c = FakeClient({names[0]: fresh[names[0]]}, [])
    created = []
    got = tool_manager._attach_one(c, AGENT, mod, func, BEING, IDENT,
                                   pre={names[0]}, created_tool_ids=created)
    _record("F10b own pre-existing row -> upsert + attach, NOT recorded",
            got == names[0] and c.upserts == [names[0]]
            and len(c.attach_calls) == 1 and created == [],
            f"created={created}")

    # D14e — the snapshot race: a row that appeared AFTER `pre` was taken is
    # absent from the snapshot but plainly exists, and rollback must not be
    # allowed to delete someone else's new row.
    c = FakeClient({names[0]: fresh[names[0]]}, [])
    created = []
    got = tool_manager._attach_one(c, AGENT, mod, func, BEING, IDENT,
                                   pre=set(), created_tool_ids=created)
    _record("D14 a row created after the snapshot is NOT put in the "
            "deletion rollback",
            got == names[0] and c.upserts == [names[0]] and created == [],
            f"created={created}")

    # D7 — Attach delegates its writes to the provisioner, which has no
    # ownership check, so attach_bundle must run one itself BEFORE delegating.
    other = _render("journal", OTHER)
    c = FakeClient({names[1]: other[names[1]]}, [])
    err = None
    with mock.patch.object(tool_manager, "_ensure_bundle_dirs",
                           lambda *a, **k: None):
        try:
            tool_manager.attach_bundle(c, AGENT, BEING, IDENT, "journal")
        except tool_manager.ToolManagerError as e:
            err = e
    _record("D7 attach_bundle refuses the whole bundle on a foreign owner, "
            "before any write",
            err is not None and not c.upserts and not c.attach_calls,
            f"err={type(err).__name__} upserts={len(c.upserts)}")
    # And the ordinary attach still runs: nothing registered under the names.
    c = FakeClient({}, [])
    attached_names = []
    with mock.patch.object(tool_manager, "_ensure_bundle_dirs",
                           lambda *a, **k: None), \
         mock.patch.object(tool_manager, "_set_manifest_bundle",
                           lambda *a, **k: True), \
         mock.patch.object(provisioner, "_attach_custom_group",
                           lambda cl, aid, k, n, i, shim, ids:
                           shim.tools_attached.extend(names)):
        out = tool_manager.attach_bundle(c, AGENT, BEING, IDENT, "journal")
    _record("D7 a free name still attaches normally",
            out["status"] == "ok" and out["attached"] == names,
            f"attached={out.get('attached')}")

    # F11 — repair's contract, unchanged: missing-only, and a fully-attached
    # bundle is still a no-op that rewrites nothing.
    c = FakeClient(dict(fresh), list(fresh))
    with mock.patch.object(tool_manager, "_ensure_bundle_dirs",
                           lambda *a, **k: None):
        out = tool_manager.repair_bundle(c, AGENT, BEING, IDENT, "journal")
    _record("F11 repair of a complete bundle is still a no-op",
            out["repaired"] == [] and out["count"] == 0
            and not c.upserts and not c.attach_calls,
            f"repaired={out['repaired']} upserts={len(c.upserts)}")
    c = FakeClient(_stale(fresh), [names[1]])
    with mock.patch.object(tool_manager, "_ensure_bundle_dirs",
                           lambda *a, **k: None), \
         mock.patch.object(tool_manager, "_set_manifest_bundle",
                           lambda *a, **k: True):
        out = tool_manager.repair_bundle(c, AGENT, BEING, IDENT, "journal")
    _record("F11 repair still attaches ONLY the missing member",
            out["repaired"] == [names[0]] and c.upserts == [names[0]]
            and len(c.attach_calls) == 1,
            f"repaired={out['repaired']} upserts={c.upserts}")
    _record("F11 repair still does not rewrite the attached member's body",
            c.registry[names[1]].source_code == _stale(fresh)[names[1]])


# ── the explicit return_char_limit on every path that writes a tool row (OCT-06) ─

# Letta cuts every tool reply at 50,000 characters. The six reader registrars
# declare that cap (RETURN_CHAR_LIMIT) and pin it when run as CLIs; the same
# pin must reach the three other places a registrar body is turned into a row:
# the provisioner (new homes, and the Well-Being Center's attach through it),
# the Well-Being Center's single-tool attach/repair, and its Refresh. A module
# that declares no limit (every non-reader registrar) must pass nothing.
_READER_GROUPS = ("journal", "legacy_reader", "list_memory_files",
                  "chamber", "lattice", "community")
_PIN = {"return_char_limit": 50_000}


def test_return_char_limit() -> None:
    groups = provisioner.CUSTOM_GROUPS
    declared = {k: getattr(mod, "RETURN_CHAR_LIMIT", None)
                for k, (mod, _f, _s) in groups.items()}
    readers = sorted(k for k, v in declared.items() if v is not None)
    _record("R1 exactly the six reader registrars declare RETURN_CHAR_LIMIT, and "
            "it is Letta's own 50,000",
            readers == sorted(_READER_GROUPS)
            and all(declared[k] == 50_000 for k in readers),
            f"declaring={readers}")

    opts = getattr(provisioner, "upsert_options", None)
    if opts is None:
        _record("R2 provisioner.upsert_options(mod): the limit for a module that "
                "declares one, nothing for any other", False,
                "provisioner.upsert_options does not exist")
    else:
        got = {k: opts(mod) for k, (mod, _f, _s) in groups.items()}
        _record("R2 provisioner.upsert_options(mod): the limit for a module that "
                "declares one, nothing for any other",
                all(got[k] == _PIN for k in readers)
                and all(got[k] == {} for k in got if k not in readers),
                f"reader={got.get('journal')} non-reader={got.get('stop_session')}")

    # R3/R4 — the Well-Being Center's Refresh.
    fresh = _render("journal")
    c = FakeClient(_stale(fresh), list(fresh))
    out = _refresh(c)
    _record("R3 Refresh of a reader bundle: every upsert carries "
            "return_char_limit=50000",
            sorted(out["refreshed"]) == sorted(fresh)
            and len(c.upsert_kwargs) == len(fresh)
            and all(k == _PIN for k in c.upsert_kwargs),
            f"refreshed={len(out['refreshed'])} kwargs={c.upsert_kwargs}")
    fresh_s = _render("stop_session")
    c = FakeClient(_stale(fresh_s), list(fresh_s))
    out = tool_manager.refresh_bundle(c, AGENT, BEING, IDENT, "stop_session")
    _record("R4 Refresh of a non-reader bundle passes nothing but the source",
            sorted(out["refreshed"]) == sorted(fresh_s)
            and c.upsert_kwargs == [{}] * len(fresh_s),
            f"refreshed={len(out['refreshed'])} kwargs={c.upsert_kwargs}")

    # R5 — the Well-Being Center's single-tool attach (also what repair uses).
    jmod, jfuncs, _js = groups["journal"]
    c = FakeClient({}, [])
    tool_manager._attach_one(c, AGENT, jmod, jfuncs[0], BEING, IDENT)
    _record("R5a _attach_one of a reader tool carries return_char_limit=50000",
            c.upsert_kwargs == [_PIN], f"kwargs={c.upsert_kwargs}")
    smod, sfuncs, _ss = groups["stop_session"]
    c = FakeClient({}, [])
    tool_manager._attach_one(c, AGENT, smod, sfuncs[0], BEING, IDENT)
    _record("R5b _attach_one of a non-reader tool passes nothing but the source",
            c.upsert_kwargs == [{}], f"kwargs={c.upsert_kwargs}")

    # R6 — attach_bundle end to end (the Well-Being Center button, and what
    # `render_orientation --ensure-readers` calls): it delegates to the
    # provisioner, so this proves the pin survives the whole route.
    for key, want, label in (("legacy_reader", _PIN, "reader"),
                             ("stop_session", {}, "non-reader")):
        c = FakeClient({}, [])
        with mock.patch.object(tool_manager, "_ensure_bundle_dirs",
                               lambda *a, **k: None), \
             mock.patch.object(tool_manager, "_set_manifest_bundle",
                               lambda *a, **k: True):
            out = tool_manager.attach_bundle(c, AGENT, BEING, IDENT, key)
        _record(f"R6 attach_bundle({key!r}) end to end: {label} upserts carry "
                f"{'return_char_limit=50000' if want else 'nothing extra'}",
                out["status"] == "ok" and len(c.upsert_kwargs) >= 1
                and all(k == want for k in c.upsert_kwargs),
                f"status={out.get('status')} kwargs={c.upsert_kwargs}")

    # R7 — the provisioner's own helper, called directly (new homes).
    for key, want, label in (("journal", _PIN, "reader"),
                             ("stop_session", {}, "non-reader")):
        c = FakeClient({}, [])
        res = provisioner.ProvisionResult(status="ok", name=BEING, kind="being")
        provisioner._attach_custom_group(c, AGENT, key, BEING, IDENT, res, [])
        _record(f"R7 provisioner._attach_custom_group({key!r}): {label} upserts "
                f"carry {'return_char_limit=50000' if want else 'nothing extra'}",
                len(c.upsert_kwargs) >= 1 and all(k == want for k in c.upsert_kwargs),
                f"kwargs={c.upsert_kwargs}")


# ── the registrar CLIs (M2 / defect 7) ──────────────────────────────────────

# Each CLI is driven through its real main(): only the environment, the agent
# lookup and the Letta constructor are stood in for, so the guard, its place
# in the sequence, and its exit code are all the live ones. Nothing here
# reaches a network, a vault path, or a real registry.
_CLIS = (
    ("register_robot_tools", "robot_light"),
    ("register_image_tools", None),
    ("register_image_mistral_tools", None),
)


def _cli_tool_names(mod, ident: str, packet) -> list[str]:
    funcs = ((mod.PACKETS[packet],) if packet is not None else mod.TOOL_FUNCS)
    return [f"{f.__name__}_{ident}" for f in funcs]


def _run_cli(mod, packet, being: str, client, *,
             dry: bool = False) -> tuple[int, str]:
    """Run the CLI's main() against a fake client in a temp beings root.
    Returns (exit code, everything it printed)."""
    argv = ["registrar", "--being", being]
    if packet is not None:
        argv += ["--packet", packet]
    if dry:
        argv.append("--dry-run")
    said = io.StringIO()
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / being / "Images").mkdir(parents=True)
        patches = [
            mock.patch.object(mod, "BEINGS_ROOT", root),
            mock.patch.object(mod, "load_env",
                              lambda: {"LETTA_BASE_URL": "http://127.0.0.1:1",
                                       "LETTA_SERVER_PASSWORD": "x"}),
            mock.patch.object(mod, "resolve_agent_id_from_yaml",
                              lambda n: "agent-x"),
            mock.patch.object(mod, "is_being_archived", lambda n: False),
            mock.patch.object(mod, "Letta", lambda **kw: client),
            mock.patch.object(sys, "argv", argv),
            contextlib.redirect_stdout(said),
            contextlib.redirect_stderr(said),
        ]
        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            try:
                rc = mod.main()
            except SystemExit as exc:          # die() on an unrelated problem
                rc = exc.code if isinstance(exc.code, int) else 1
    return rc, said.getvalue()


def test_registrar_clis() -> None:
    for modname, packet in _CLIS:
        mod = __import__(modname)
        ident = mod.sanitize_being_identifier(BEING)
        wanted = _cli_tool_names(mod, ident, packet)
        mkfunc = ((mod.PACKETS[packet],) if packet is not None
                  else mod.TOOL_FUNCS)[0]

        # A row under one of this run's names, rendered for the being whose
        # name folds onto ours: refuse, with nothing detached and nothing
        # written.
        foreign_src = mod.render_source(mkfunc, being=OTHER,
                                        being_ident=ident)
        c = FakeClient({wanted[0]: foreign_src}, [])
        rc, said = _run_cli(mod, packet, BEING, c)
        _record(f"M2 {modname}: a foreign-owned name refuses, nothing "
                f"detached or written",
                rc != 0 and not c.upserts and not c.detach_calls
                and not c.attach_calls,
                f"rc={rc} upserts={len(c.upserts)} detach={len(c.detach_calls)}")
        _record(f"M2 {modname}: the refusal names the tool and says nothing "
                f"was touched",
                wanted[0] in said and "nothing was detached or written" in said)
        _record(f"M2 {modname}: the other being's body is left byte-for-byte "
                f"alone",
                c.registry[wanted[0]].source_code == foreign_src)

        # The being's own row, and no row at all, are both free to write.
        own_src = mod.render_source(mkfunc, being=BEING, being_ident=ident)
        c = FakeClient({wanted[0]: own_src}, [])
        rc, _said = _run_cli(mod, packet, BEING, c)
        _record(f"M2 {modname}: this being's own row proceeds",
                rc == 0 and sorted(c.upserts) == sorted(wanted),
                f"rc={rc} upserts={len(c.upserts)}")
        c = FakeClient({}, [])
        rc, _said = _run_cli(mod, packet, BEING, c)
        _record(f"M2 {modname}: a name nobody holds proceeds",
                rc == 0 and sorted(c.upserts) == sorted(wanted),
                f"rc={rc} upserts={len(c.upserts)}")

        # The guard must not have pulled the dry run onto the network: a dry
        # run still never builds a client at all.
        def _no_client(**kw):
            raise AssertionError("a dry run built a Letta client")

        rc, said = _run_cli(mod, packet, BEING, None, dry=True)
        _record(f"M2 {modname}: --dry-run still reaches no client",
                rc == 0 and "no changes made" in said, f"rc={rc}")
        with mock.patch.object(mod, "Letta", _no_client):
            rc, _said = _run_cli(mod, packet, BEING, None, dry=True)
        _record(f"M2 {modname}: --dry-run passes even with the constructor "
                f"booby-trapped", rc == 0, f"rc={rc}")

        # The guard has to come FIRST: a check after the detach would leave
        # the being stripped of the tools the run then refuses to write.
        src = (REPO / "scripts" / f"{modname}.py").read_text(encoding="utf-8")
        guard = src.index("tool_ownership.foreign_owned(")
        _record(f"M2 {modname}: the check sits before the first detach and "
                f"the first upsert",
                guard < src.index("agents.tools.detach(")
                and guard < src.index("tools.upsert(source_code="))

    # The shared helper itself, on the three registry shapes.
    mod, funcs, _subdirs = provisioner.CUSTOM_GROUPS["journal"]
    names = [f"{f.__name__}_{IDENT}" for f in funcs]
    own = {n: s for n, s in zip(names, _render("journal").values())}
    other = {n: s for n, s in zip(names, _render("journal", OTHER).values())}
    _record("M2 foreign_owned: names the foreign rows only, in order",
            tool_ownership.foreign_owned(
                FakeClient({names[0]: other[names[0]],
                            names[1]: own[names[1]]}, []), names, BEING)
            == [names[0]])
    _record("M2 foreign_owned: own rows and absent rows are both free",
            tool_ownership.foreign_owned(FakeClient(own, []), names, BEING) == []
            and tool_ownership.foreign_owned(FakeClient({}, []), names, BEING) == [])

    # One implementation: the engine's helpers are the shared module's.
    _record("M2 tool_manager reads the same rule, not a second copy",
            tool_manager._body_belongs_to(own[names[0]], BEING)
            is tool_ownership.body_belongs_to(own[names[0]], BEING,
                                              tool_manager._SHARED_TREE)
            and "tool_ownership" in (REPO / "scripts" / "tool_manager.py")
            .read_text(encoding="utf-8"))


# ── route ───────────────────────────────────────────────────────────────────

def _drive_refresh(body: dict, client: FakeClient):
    """POST the refresh route through the real gate stack (conc's harness):
    injected lock + lease, a tmp manifest, the snapshot gate stubbed, and the
    orientation courtesy refresh recorded instead of run."""
    lock = conc.FakeLock(locked=False)
    lease = conc.FakeLease(busy=False, expected_holder="tool-op")
    courtesy: list[str] = []
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        beings_root = tmp / "beings"
        conc._write_being(beings_root)
        patches = [
            mock.patch.object(being_config, "BEINGS_ROOT", beings_root),
            mock.patch.object(manage_router, "_snapshot_gate",
                              lambda name, kind, supplied, p_root: ("snap-1", None)),
            mock.patch.object(render_orientation, "refresh_generated",
                              lambda c, n, a: courtesy.append(n) or False),
        ]
        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            router = manage_router.create_manage_router(
                client=client, get_lock=(lambda aid: lock), lease=lease,
                beings_root=beings_root, probes_root=tmp / "probes",
                backups_root=tmp / "backups")
            app = FastAPI()
            app.include_router(router, prefix="/api/manage")
            resp = TestClient(app).post(
                f"/api/manage/agents/{conc.BEING}/tools/refresh", json=body)
    return resp, courtesy, lock, lease


def test_route() -> None:
    fresh = _render("journal")
    names = sorted(fresh)

    # F12 — the happy path: four lists, plain counts, the same guard stack.
    absent = names[1]
    rows = _stale(fresh)
    rows.pop(absent)
    c = FakeClient(rows, [names[0]])
    resp, courtesy, lock, lease = _drive_refresh({"bundle": "journal"}, c)
    d = resp.json() if resp.status_code == 200 else {}
    _record("F12 refresh route -> 200 with all four lists",
            resp.status_code == 200 and d.get("action") == "refresh"
            and d.get("applied") is True
            and d.get("refreshed") == [names[0]] and d.get("unchanged") == []
            and d.get("missing") == [absent] and d.get("collisions") == [],
            f"status={resp.status_code} body_keys={sorted(d)[:6]}")
    _record("F12 route ran under the same lock + lease as repair, released",
            lock.acquire_count >= 1 and lock.locked() is False
            and lease.enter_count >= 1 and lease.held is False,
            f"lock={lock.acquire_count} lease={lease.enter_count}")
    _record("F12 route fires the same post-mutation courtesy kit refresh",
            courtesy == [conc.BEING], f"courtesy={courtesy}")
    _record("F12 no agent_id / tool id in the response body",
            conc.AGENT_ID not in resp.text and "tool-journal" not in resp.text)

    # F12b — a collision is reported, not hidden behind a cheerful message.
    other = _render("journal", OTHER)
    c = FakeClient({names[0]: other[names[0]], names[1]: _stale(fresh)[names[1]]},
                   list(fresh))
    resp, _courtesy, _lock, _lease = _drive_refresh({"bundle": "journal"}, c)
    d = resp.json() if resp.status_code == 200 else {}
    _record("F12b a collision surfaces in the response and says so plainly",
            d.get("collisions") == [names[0]]
            and d.get("refreshed") == [names[1]]
            and "left alone" in (d.get("message") or ""),
            f"collisions={d.get('collisions')} message={d.get('message')!r}")

    # D14d — a stop partway must not read as "nothing happened".
    c = FakeClient(_stale(fresh), list(fresh), id_swap=names[1])
    resp, _courtesy, _lock, _lease = _drive_refresh({"bundle": "journal"}, c)
    d = resp.json() if resp.status_code == 500 else {}
    _record("D14 route: a partial refresh reports applied:true and names the "
            "tools that changed",
            resp.status_code == 500 and d.get("applied") is True
            and d.get("applied_tools") == [names[0]]
            and "stopped partway" in (d.get("detail") or "")
            and names[0] in (d.get("detail") or ""),
            f"status={resp.status_code} detail={d.get('detail')!r}")
    _record("D14 route: the partial report still carries no ids",
            conc.AGENT_ID not in resp.text and "tool-journal" not in resp.text)

    # F12c — route-level refusals before any Letta call (mirrors repair).
    c = FakeClient(dict(fresh), list(fresh))
    resp, _c, _l, _s = _drive_refresh({"bundle": "lattice"}, c)
    cap_ok = resp.status_code == 400 and "Capabilities" in resp.text
    resp, _c, _l, _s = _drive_refresh({"bundle": "nope"}, c)
    unk_ok = resp.status_code == 400
    resp, _c, _l, _s = _drive_refresh({"bundle": "letta_memory"}, c)
    always_ok = resp.status_code == 400
    _record("F12c capability-owned / unknown / always-on -> 400, no upsert",
            cap_ok and unk_ok and always_ok and not c.upserts,
            f"cap={cap_ok} unknown={unk_ok} always_on={always_ok}")


# ── WBC ─────────────────────────────────────────────────────────────────────

def test_ui() -> None:
    html = (REPO / "being-manager.html").read_text(encoding="utf-8")

    _record("F13 a Refresh control sits beside Repair, on the same handler",
            "mkBtn('Refresh', 'refresh'" in html
            and "mkBtn('Repair', 'repair'" in html,
            "both buttons present")
    _record("F13 the button reaches POST .../tools/refresh",
            "'/tools/' + action" in html and "action === 'refresh'" in html)
    _record("F13 the result card names all four lists",
            all(lbl in html for lbl in ("'Refreshed'", "'Already current'",
                                        "'Not attached'", "'Left alone'")))
    _record("F13 the four lists render as plain rows, not raw JSON",
            "refreshLists" in html and "'tool-list'" in html)
    # UI floor: the list rows reuse .tool-name (16px) and the kv labels are 14px.
    sizes = [int(m) for m in re.findall(
        r"\.tool-name\s*\{[^}]*font-size:\s*(\d+)px", html)]
    _record("F13 list rows keep the 16px mono floor",
            bool(sizes) and min(sizes) >= 16, f"tool-name sizes={sizes}")
    _record("F13 no faint helper text added for the new control",
            "refresh-hint" not in html)


def run() -> None:
    print("Probe — tool_manager refresh + collision guard (I-6 / R-3)")
    test_ownership()
    test_engine()
    test_attach_and_repair()
    test_return_char_limit()
    test_registrar_clis()
    test_route()
    test_ui()


def main() -> int:
    run()
    passed = sum(1 for _, ok, _ in _results if ok)
    total = len(_results)
    print("\n" + "=" * 60)
    print(f"RESULT: {passed}/{total} checks passed" if passed == total
          else f"{passed}/{total} passed — {total - passed} FAILED")
    print("=" * 60)
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
