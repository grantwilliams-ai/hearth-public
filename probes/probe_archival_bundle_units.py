#!/usr/bin/env python3
"""Hermetic units for archival memory in every home (2026-10-22).

Letta 0.16.8 leaves archival_memory_insert / archival_memory_search off a
letta_v1_agent, so the Hearth attaches the pair itself as the built-in
"archival" bundle, and creates each new home with an explicit embedding_config
pointing at the embedding door (scripts/embed_router.py).

  A01 wiring — BUILTIN_BUNDLES names the pair; BEING_BUNDLE carries "archival";
      the catalog row is builtin, manageable, never manifest-persisted; the
      "Letta advanced" row no longer claims the pair
  A02 embedding config — openai type at the bridge door, the router's port,
      4096 wide; provision_being and provision_probe both create with it; the
      provision's built-in step attaches the pair or fails the provision
  A03 attach / repair / detach on the builtin scope — names only, no ids;
      repair attaches only the missing member; detach never deletes a row
  A04 a member missing from Letta's registry — a "failed" status naming it,
      nothing attached, no exception (a move-in's equip is not aborted)
  A05 ensure_standard — attaches the pair on a fresh home; records "failed"
      (never "attached") when the registry lacks a member; the move-in verdict
      does not count "failed" as healthy

HERMETIC: a fake Letta client and a tmp BEINGS_ROOT; no Letta, no network.

Run:  .venv/bin/python probes/probe_archival_bundle_units.py
"""
from __future__ import annotations

import contextlib
import io
import json
import re
import shutil
import sys
import tempfile
import types
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO))

import being_config  # noqa: E402
import embed_router  # noqa: E402
import model_swap  # noqa: E402
import provisioner as prov  # noqa: E402
import tool_manager as tm  # noqa: E402

_fails = 0
PAIR = ("archival_memory_insert", "archival_memory_search")
BEING = "unit-home-01"
IDENT = "unit_home_01"
AGENT = "unit-agent-never-echo"


def check(label: str, cond: bool, detail: str = "") -> None:
    global _fails
    if not cond:
        _fails += 1
    print(f"  {'PASS' if cond else 'FAIL'}  {label}" + (f"  — {detail}" if detail and not cond else ""))


class FakeLetta:
    """Global registry + per-agent attachments. `seed` pre-registers Letta's
    own built-in rows (as the real server does at start)."""

    def __init__(self, seed=PAIR):
        self.registry: dict[str, SimpleNamespace] = {}
        self.attached: dict[str, list[str]] = {}
        self.deleted: list[str] = []
        self._n = 0
        for name in seed:
            self._add(name, "")
        self.tools = SimpleNamespace(upsert=self._upsert, list=self._list,
                                     delete=self._delete)
        self.agents = SimpleNamespace(tools=SimpleNamespace(
            list=self._alist, attach=self._attach, detach=self._detach))

    def _add(self, name, src):
        self._n += 1
        t = SimpleNamespace(id=f"tool-fake-{self._n:04d}", name=name, source_code=src)
        self.registry[name] = t
        return t

    def _upsert(self, source_code: str, **_kw):
        name = re.search(r"^def (\w+)\(", source_code, re.M).group(1)
        t = self.registry.get(name)
        if t is None:
            return self._add(name, source_code)
        t.source_code = source_code
        return t

    def _list(self, **_kw):
        return list(self.registry.values())

    def _delete(self, tool_id):
        self.deleted.append(tool_id)

    def _alist(self, agent_id, limit=None, **_kw):
        by_id = {t.id: t for t in self.registry.values()}
        return [by_id[i] for i in self.attached.get(agent_id, [])]

    def _attach(self, tool_id, agent_id):
        lst = self.attached.setdefault(agent_id, [])
        if tool_id not in lst:
            lst.append(tool_id)

    def _detach(self, tool_id, agent_id):
        lst = self.attached.setdefault(agent_id, [])
        if tool_id in lst:
            lst.remove(tool_id)

    def names(self, agent_id) -> set[str]:
        return {t.name for t in self._alist(agent_id)}


class CreateRecorder:
    """agents.create records its kwargs, then the first block create returns
    no id so provisioning stops (and rolls back) right after the agent exists."""

    def __init__(self):
        self.creates: list[dict] = []
        llm = SimpleNamespace(handle="openai/gpt-4o", model="openai/gpt-4o",
                              context_window=128_000, max_tokens=4096,
                              model_dump=lambda: {"handle": "openai/gpt-4o",
                                                  "context_window": 128_000,
                                                  "max_tokens": 4096})
        self.agents = SimpleNamespace(
            create=self._create,
            retrieve=lambda agent_id=None: SimpleNamespace(llm_config=llm),
            update=lambda **k: None,
            delete=lambda agent_id=None, **k: None,
            list=lambda name=None, **k: [],
            blocks=SimpleNamespace(attach=lambda *a, **k: None, list=lambda **k: []),
            tools=SimpleNamespace(list=lambda **k: [], attach=lambda *a, **k: None),
        )
        self.blocks = SimpleNamespace(create=lambda **k: SimpleNamespace(id=None),
                                      delete=lambda *a, **k: None)
        self.models = SimpleNamespace(list=lambda: [])
        self.tools = SimpleNamespace(list=lambda **k: [])

    def _create(self, **kw):
        self.creates.append(kw)
        return SimpleNamespace(id="agent-x")


def run_a01() -> None:
    print("A01 — wiring")
    check("A01a BUILTIN_BUNDLES['archival'] is exactly Letta's pair",
          tuple(prov.BUILTIN_BUNDLES.get("archival", ())) == PAIR)
    check("A01b BEING_BUNDLE carries 'archival'", "archival" in prov.BEING_BUNDLE)
    meta = tm.TOOL_CATALOG.get("archival") or {}
    check("A01c catalog row: builtin, manageable, not manifest-persisted, the pair",
          meta.get("scope") == "builtin" and meta.get("manageable") is True
          and meta.get("persist_manifest") is False
          and tuple(meta.get("tool_names", ())) == PAIR, f"meta={meta}")
    check("A01d no other catalog row claims an archival tool",
          not any(set(PAIR) & set(m.get("tool_names", ()))
                  for k, m in tm.TOOL_CATALOG.items() if k != "archival"))
    check("A01e the guard lets the builtin bundle be managed",
          tm._guard_manageable("archival", meta) is None)
    check("A01f the move-in verdict treats 'failed' as NOT healthy",
          "failed" not in _equip_ok_statuses())


def _equip_ok_statuses() -> frozenset:
    src = (REPO / "transporter" / "transporter_router.py").read_text(encoding="utf-8")
    m = re.search(r"EQUIP_OK_STATUSES = frozenset\(\s*\{([^}]*)\}", src)
    return frozenset(re.findall(r'"([^"]+)"', m.group(1))) if m else frozenset()


def run_a02(tmp: Path) -> None:
    print("A02 — embedding config")
    cfg = prov.EMBEDDING_CONFIG
    check("A02a openai-type, 4096 wide, the router's model name",
          cfg.get("embedding_endpoint_type") == "openai"
          and cfg.get("embedding_dim") == embed_router.EXPECTED_DIM == 4096
          and cfg.get("embedding_model") == "qwen3-embedding-8b", f"cfg={cfg}")
    check("A02b endpoint is the bridge door on the router's default port",
          cfg.get("embedding_endpoint") == "http://172.17.0.1:8731/v1")
    root = tmp / "prov-beings"
    root.mkdir(parents=True, exist_ok=True)
    c = CreateRecorder()
    with mock.patch.object(prov, "BEINGS_ROOT", root), \
            mock.patch.object(model_swap, "clamp_window",
                              lambda *a, **k: 110_000), \
            mock.patch.object(model_swap, "is_api_model", lambda h: True), \
            contextlib.redirect_stdout(io.StringIO()), \
            contextlib.redirect_stderr(io.StringIO()):
        prov.provision_being(c, {"name": "archival-prov", "model": "openai/gpt-4o"})
    check("A02c provision_being creates the agent with EMBEDDING_CONFIG",
          len(c.creates) == 1 and c.creates[0].get("embedding_config") == cfg,
          f"creates={[sorted(k) for k in c.creates]}")
    check("A02d ... and never with the old bare embedding handle",
          all("embedding" not in k for k in c.creates))
    fake = FakeLetta()
    res = SimpleNamespace(tools_attached=[])
    prov._attach_builtin_bundle(fake, AGENT, "archival", prov._registry_ids(fake), res)
    check("A02f provision's built-in step attaches the pair",
          res.tools_attached == list(PAIR) and fake.names(AGENT) == set(PAIR))
    fake = FakeLetta(seed=(PAIR[0],))
    res = SimpleNamespace(tools_attached=[])
    try:
        prov._attach_builtin_bundle(fake, AGENT, "archival", prov._registry_ids(fake), res)
        raised = None
    except prov.ProvisionError as e:
        raised = str(e)
    check("A02g ... a member missing from the registry fails the provision, nothing attached",
          raised is not None and PAIR[1] in raised and fake.names(AGENT) == set()
          and res.tools_attached == [], f"raised={raised}")
    src = (REPO / "scripts" / "provisioner.py").read_text(encoding="utf-8")
    check("A02h the provision loop uses that step for built-in bundles",
          "_attach_builtin_bundle(client, agent_id, t, registry, result)" in src)
    calls = [part[:400] for part in src.split(".agents.create(")[1:]]
    check("A02e every agents.create in provisioner (probe + being) passes "
          "embedding_config=EMBEDDING_CONFIG",
          len(calls) >= 2 and all("embedding_config=EMBEDDING_CONFIG" in s for s in calls),
          f"calls={len(calls)}")


def run_a03(root: Path) -> None:
    print("A03 — attach / repair / detach")
    c = FakeLetta()
    r1 = tm.attach_bundle(c, AGENT, BEING, IDENT, "archival")
    check("A03a attach: ok, both names, count 2",
          r1.get("status") == "ok" and r1.get("attached") == list(PAIR)
          and r1.get("count") == 2, f"r1={r1}")
    check("A03b the pair is on the agent", c.names(AGENT) == set(PAIR))
    rr = tm.repair_bundle(c, AGENT, BEING, IDENT, "archival")
    check("A03c repair of a whole bundle is a no-op",
          rr.get("status") == "ok" and rr.get("repaired") == [], f"rr={rr}")
    c.agents.tools.detach(c.registry[PAIR[1]].id, agent_id=AGENT)
    rr2 = tm.repair_bundle(c, AGENT, BEING, IDENT, "archival")
    check("A03d repair attaches only the missing member",
          rr2.get("repaired") == [PAIR[1]] and c.names(AGENT) == set(PAIR), f"rr2={rr2}")
    r3 = tm.detach_bundle(c, AGENT, BEING, IDENT, "archival")
    check("A03e detach removes both", r3.get("detached") == list(PAIR)
          and not (c.names(AGENT) & set(PAIR)), f"r3={r3}")
    check("A03f detach never deletes a registry row",
          c.deleted == [] and set(PAIR) <= set(c.registry))
    check("A03g no result carries a tool id or the agent id",
          not any("tool-fake-" in json.dumps(r) or AGENT in json.dumps(r)
                  for r in (r1, rr, rr2, r3)))
    check("A03h no manifest written for a builtin bundle",
          not (being_config.load(BEING).get("tool_bundles") or {}).get("archival"))


def run_a04() -> None:
    print("A04 — a member missing from Letta's registry")
    c = FakeLetta(seed=(PAIR[0],))
    try:
        r = tm.attach_bundle(c, AGENT, BEING, IDENT, "archival")
        raised = False
    except Exception:
        r, raised = {}, True
    check("A04a attach does not raise", not raised)
    check("A04b status 'failed', reason names the missing tool, count 0",
          r.get("status") == "failed" and PAIR[1] in (r.get("reason") or "")
          and r.get("count") == 0, f"r={r}")
    check("A04c nothing half-attached", c.names(AGENT) == set())
    r2 = tm.repair_bundle(c, AGENT, BEING, IDENT, "archival")
    check("A04d repair reports the same failure", r2.get("status") == "failed")


def run_a05() -> None:
    print("A05 — ensure_standard (the move-in equip)")
    c = FakeLetta()
    out = tm.ensure_standard(c, "agent-two", BEING, IDENT)
    rows = {r["key"]: r for r in out.get("results", [])}
    check("A05a a fresh home gets the pair, row 'attached'",
          rows.get("archival", {}).get("status") == "attached"
          and set(PAIR) <= c.names("agent-two"), f"row={rows.get('archival')}")
    out2 = tm.ensure_standard(c, "agent-two", BEING, IDENT)
    rows2 = {r["key"]: r for r in out2.get("results", [])}
    check("A05b a second run reads 'already_attached'",
          rows2.get("archival", {}).get("status") == "already_attached")
    c3 = FakeLetta(seed=())
    try:
        out3 = tm.ensure_standard(c3, "agent-three", BEING, IDENT)
        raised = False
    except Exception:
        out3, raised = {}, True
    row3 = {r["key"]: r for r in out3.get("results", [])}.get("archival", {})
    check("A05c registry without the pair: equip finishes, archival row 'failed'",
          not raised and row3.get("status") == "failed", f"row={row3}")
    check("A05d ... and the other standard bundles still attached",
          any(r.get("status") == "attached" for r in out3.get("results", [])
              if r.get("key") != "archival"))


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="hearth-archival-units-"))
    try:
        root = tmp / "beings"
        root.mkdir()
        (root / f"{BEING}.yaml").write_text(
            f'schema_version: 1\nagent_id: "{AGENT}"\n', encoding="utf-8")
        (root / BEING).mkdir()
        run_a01()
        run_a02(tmp)
        with mock.patch.object(being_config, "BEINGS_ROOT", root), \
                mock.patch.object(tm, "BEINGS_ROOT", root), \
                mock.patch.object(tm.logger, "disabled", True):
            run_a03(root)
            run_a04()
            run_a05()
        check("A99 positive control: equip folders landed in the TMP root",
              (root / BEING / "Memory").is_dir())
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print()
    if _fails:
        print(f"FAIL — {_fails} archival check(s) failed")
        return 1
    print("PASS — all archival checks green")
    return 0


if __name__ == "__main__":
    sys.exit(main())
