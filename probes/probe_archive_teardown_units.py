#!/usr/bin/env python3
"""Probe — a teardown removes the entity's archival archive; the residue report
counts an orphaned one; a one-shot sweep removes the old orphans (2026-10-22).

The gap: on Letta 0.16.8 deleting an agent does NOT delete its archive (the
store of its archival passages, linked to it through archives_agents). Every
probe and disposable-home teardown left one behind, linked to nothing, and
scripts/residue_report.py did not look at archives, so it still read CLEAN.

Hermetic: the REAL probe_lifecycle / being_lifecycle cmd_delete, the real
residue step and the real sweep CLI over a fake Letta substrate (agents,
archives and their links); the REST link check
(sweep_orphan_archives.archive_linked) is replaced by a reader of that same
substrate, and is itself pinned in section L against a fake urlopen. Every
root is a TemporaryDirectory. Raw ids are synthetic sentinels.

  L  the link reads: an agent's archives are found by LINK (a same-named
     archive of another agent is not taken); the REST link check reads the
     junction route and raises on anything unreadable
  B  being teardown: its archive (and its worker's) is deleted AFTER the agent;
     a shared archive is never deleted; a delete failure, an unreadable link
     check and an unreadable listing are reported (stderr + the marker line +
     a NOTE) and never stop the agent delete or the removal; the dry run
     counts and deletes nothing
  P  probe teardown: the same, through probe_lifecycle
  W  the delete routes add the plain note when the marker line is present
  R  the residue report counts an orphaned archive (a count, no name) and adds
     nothing without one; an unreadable read is UNVERIFIABLE
  S  the sweep: the dry run deletes nothing; --commit deletes only archives
     linked to no agent, refuses one linked by the re-check, and keeps one
     named for a registered home

Run:  .venv/bin/python3 probes/probe_archive_teardown_units.py
"""
from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import types
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(HERE))

import being_lifecycle as bl  # noqa: E402
import probe_lifecycle as pl  # noqa: E402
import residue_report as rr  # noqa: E402
import sleeptime_manager  # noqa: E402
import sweep_orphan_archives as soa  # noqa: E402

AGENT = "agent-SYNTHETIC-ARC-0001"
WORKER = "agent-SYNTHETIC-ARC-WORKER"
SIB = "agent-SYNTHETIC-ARC-SIB"
ARC = "archive-SYNTHETIC-OWN-0001"
ARC_W = "archive-SYNTHETIC-WORKER-0001"
ARC_DECOY = "archive-SYNTHETIC-DECOY-0001"
ARC_SHARED = "archive-SYNTHETIC-SHARED-0001"
SENTINELS = (AGENT, WORKER, SIB, ARC, ARC_W, ARC_DECOY, ARC_SHARED)

_results: list[tuple[str, bool, str]] = []
_OUTPUT: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    _results.append((name, bool(ok), detail))
    line = f"  [{'PASS' if ok else 'FAIL'}] {name}"
    if detail and not ok:
        line += f" — {detail}"
    print(line)


# ── fake Letta substrate ─────────────────────────────────────────────────────
class _State:
    def __init__(self):
        self.agents: dict[str, dict] = {}        # id -> {name, alive}
        self.groups: dict[str, dict] = {}
        self.archives: dict[str, str] = {}       # id -> name
        self.links: dict[str, set] = {}          # archive id -> agent ids
        self.fail_archive_list = False
        self.fail_archive_delete: set = set()
        self.fail_linked: set = set()
        self.events: list[tuple[str, str]] = []  # ("agent"|"archive", id)

    def linked(self, arc: str) -> bool:
        """What GET /v1/archives/{id}/agents answers: agents that still exist
        and link the archive (a deleted agent's junction row goes with it)."""
        if arc in self.fail_linked:
            raise RuntimeError("simulated archive-agents read failure")
        return any(self.agents.get(a, {}).get("alive")
                   for a in self.links.get(arc, ()))


class _NS(types.SimpleNamespace):
    pass


class _Agents:
    def __init__(self, s: _State):
        self._s = s
        self.blocks = _NS(list=lambda agent_id, **k: [])
        self.tools = _NS(list=lambda agent_id, limit=1000, **k: [])
        self.messages = _NS(list=lambda agent_id=None, order=None, **k: [])

    def list(self, name=None, limit=None, **k):
        return [_NS(id=a, name=m["name"]) for a, m in self._s.agents.items()
                if m["alive"] and (name is None or m["name"] == name)]

    def retrieve(self, agent_id):
        m = self._s.agents.get(agent_id)
        if not m or not m["alive"]:
            raise RuntimeError("agent not found")
        return _NS(id=agent_id, name=m["name"])

    def delete(self, agent_id):
        self._s.events.append(("agent", agent_id))
        if agent_id in self._s.agents:
            self._s.agents[agent_id]["alive"] = False


class _Archives:
    def __init__(self, s: _State):
        self._s = s

    def list(self, agent_id=None, limit=None, **k):
        if self._s.fail_archive_list:
            raise RuntimeError("simulated archives.list failure")
        if agent_id is not None:
            if not self._s.agents.get(agent_id, {}).get("alive"):
                raise RuntimeError("agent not found")
            return [_NS(id=i, name=n) for i, n in self._s.archives.items()
                    if agent_id in self._s.links.get(i, ())]
        return [_NS(id=i, name=n) for i, n in self._s.archives.items()]

    def delete(self, archive_id):
        if archive_id in self._s.fail_archive_delete:
            raise RuntimeError("simulated archive delete failure")
        self._s.events.append(("archive", archive_id))
        self._s.archives.pop(archive_id, None)
        self._s.links.pop(archive_id, None)


class _FakeClient:
    def __init__(self, s: _State):
        self.agents = _Agents(s)
        self.archives = _Archives(s)
        self.conversations = _NS(list=lambda agent_id, limit=500, **k: [],
                                 delete=lambda cid: None)
        self.tools = _NS(list=lambda *a, **k: [], delete=lambda *a, **k: None)
        self.blocks = _NS(list=lambda *a, **k: [], delete=lambda bid: None)


def _capture(fn, *a, **k):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rv = fn(*a, **k)
        except SystemExit as e:
            rv = ("SystemExit", e.code)
    _OUTPUT.extend([out.getvalue(), err.getvalue()])
    return rv, out.getvalue(), err.getvalue()


@contextlib.contextmanager
def _patched(s: _State, root: Path):
    beings = root / "beings"
    orch = root / "orchestra"
    probes_dir = root / "probes"
    for d in (beings, orch, probes_dir):
        d.mkdir(parents=True, exist_ok=True)

    def _groups_for(base_url, password, agent_id):
        return [g for g in s.groups.values() if agent_id in pl._group_agent_ids(g)]

    def _delete_group(base_url, password, group_id):
        return s.groups.pop(group_id, None) is not None

    patches = [
        mock.patch.object(bl, "BEINGS_ROOT", beings),
        mock.patch.object(pl, "BEINGS_ROOT", beings),
        mock.patch.object(pl, "ORCHESTRA_ROOT", orch),
        mock.patch.object(pl, "PROBES_DIR", probes_dir),
        mock.patch.object(pl, "COMMUNITY_ROOT", beings / "_shared" / "CommunitySpace"),
        mock.patch.object(pl, "TURN_STORE_PATH", root / "turn-store" / "turns.sqlite3"),
        mock.patch.object(bl, "LOG_FILE", beings / "_lifecycle.log"),
        mock.patch.object(pl, "LOG_FILE", beings / "_probe_lifecycle.log"),
        mock.patch.object(pl, "_letta_groups_for", _groups_for),
        mock.patch.object(pl, "_letta_delete_group", _delete_group),
        mock.patch.object(pl, "load_env", lambda: {
            "LETTA_BASE_URL": "http://127.0.0.1:8283",
            "LETTA_SERVER_PASSWORD": "pw"}),
        mock.patch.object(bl, "Letta", lambda *a, **k: _FakeClient(s)),
        mock.patch.object(pl, "Letta", lambda *a, **k: _FakeClient(s)),
        mock.patch.object(bl, "turn_lease", lambda *a, **k: contextlib.nullcontext()),
        mock.patch.object(sleeptime_manager, "disable_sleeptime",
                          lambda client, aid: None),
        mock.patch.object(soa, "archive_linked",
                          lambda base_url, password, arc: s.linked(arc)),
    ]
    with contextlib.ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        yield beings, probes_dir


def _being_state(*, worker=False, sibling=False) -> _State:
    s = _State()
    s.agents[AGENT] = {"name": "res", "alive": True}
    s.archives[ARC] = "res's Archive"
    s.links[ARC] = {AGENT}
    # A same-named archive linked to ANOTHER agent: found by name it would be
    # taken; found by link it never is.
    s.agents[SIB] = {"name": "sib", "alive": True}
    s.archives[ARC_DECOY] = "res's Archive"
    s.links[ARC_DECOY] = {SIB}
    if worker:
        s.agents[WORKER] = {"name": "res-sleeptime", "alive": True}
        s.groups["g"] = {"id": "g", "manager_agent_id": AGENT,
                         "manager_type": "sleeptime", "agent_ids": [AGENT, WORKER]}
        s.archives[ARC_W] = "res-sleeptime's Archive"
        s.links[ARC_W] = {WORKER}
    if sibling:
        s.archives[ARC_SHARED] = "shared"
        s.links[ARC_SHARED] = {AGENT, SIB}
    return s


def _drive_being(s: _State, root: Path, *, dry_run=False):
    with _patched(s, root) as (beings, _probes):
        (beings / "res.yaml").write_text(
            f"schema_version: 1\nstatus: prepared_home\nagent_id: {AGENT}\n",
            encoding="utf-8")
        (beings / "sib.yaml").write_text(
            f"schema_version: 1\nstatus: prepared_home\nagent_id: {SIB}\n",
            encoding="utf-8")
        args = types.SimpleNamespace(name="res", confirmed=not dry_run,
                                     dry_run=dry_run, external_ack=False)
        rv, out, err = _capture(bl.cmd_delete, args)
        log = ((beings / "_lifecycle.log").read_text(encoding="utf-8")
               if (beings / "_lifecycle.log").is_file() else "")
        gone = not (beings / "res.yaml").exists()
    return rv, out, err, log, gone


PROBE = "hearth-probe-arc"


def _probe_state(*, sibling=False) -> _State:
    s = _State()
    s.agents[AGENT] = {"name": PROBE, "alive": True}
    s.archives[ARC] = f"{PROBE}'s Archive"
    s.links[ARC] = {AGENT}
    s.agents[SIB] = {"name": "sib", "alive": True}
    s.archives[ARC_DECOY] = f"{PROBE}'s Archive"
    s.links[ARC_DECOY] = {SIB}
    if sibling:
        s.archives[ARC_SHARED] = "shared"
        s.links[ARC_SHARED] = {AGENT, SIB}
    return s


def _drive_probe(s: _State, root: Path, *, dry_run=False):
    with _patched(s, root) as (beings, probes_dir):
        mpath = probes_dir / f"{PROBE}.yaml"
        mpath.write_text(
            f"schema_version: 1\nstatus: active\nagent_id: {AGENT}\n"
            "category: payload\nmax_turns: 10\nturn_count: 0\n", encoding="utf-8")
        (beings / PROBE).mkdir(parents=True, exist_ok=True)
        (beings / f"{PROBE}.yaml").write_text(
            f"schema_version: 1\nstatus: probe\nagent_id: {AGENT}\n",
            encoding="utf-8")
        args = types.SimpleNamespace(name=PROBE, force=False, dry_run=dry_run)
        rv, out, err = _capture(pl.cmd_delete, args)
        log = ((beings / "_probe_lifecycle.log").read_text(encoding="utf-8")
               if (beings / "_probe_lifecycle.log").is_file() else "")
        gone = not mpath.exists()
    return rv, out, err, log, gone


def _order_ok(s: _State, arc: str, agent: str = AGENT) -> bool:
    ev = s.events
    return (("agent", agent) in ev and ("archive", arc) in ev
            and ev.index(("agent", agent)) < ev.index(("archive", arc)))


# ── L: link reads ────────────────────────────────────────────────────────────
class _Resp:
    def __init__(self, body: bytes):
        self._b = body

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def section_links() -> None:
    print("[SECTION L] archives are found by link, and the link check fails closed")
    s = _being_state(worker=True)
    c = _FakeClient(s)
    got = soa.agent_archive_ids(c, [AGENT, WORKER, AGENT])
    check("L01 agent_archive_ids finds the agent's and its worker's archives by "
          "link, deduplicated — never the same-named archive of another agent",
          got == [ARC, ARC_W], repr(got))

    seen: list = []

    def _urlopen(req, timeout=None):
        seen.append((req.full_url, req.get_header("Authorization"), timeout))
        return _Resp(seen_body[0])

    seen_body = [b"[]"]
    with mock.patch.object(soa.urllib.request, "urlopen", _urlopen):
        unlinked = soa.archive_linked("http://h:1/", "pw", "archive-x/y")
        seen_body[0] = json.dumps([{"id": "agent-z"}]).encode()
        linked = soa.archive_linked("http://h:1", "pw", "archive-x")
        seen_body[0] = b'{"detail": "odd"}'
        try:
            soa.archive_linked("http://h:1", "pw", "archive-x")
            odd = "no raise"
        except Exception as e:  # noqa: BLE001
            odd = type(e).__name__
    check("L02 archive_linked asks GET /v1/archives/{id}/agents?limit=1 with the "
          "bearer, the id quoted",
          seen[0][0] == "http://h:1/v1/archives/archive-x%2Fy/agents?limit=1"
          and seen[0][1] == "Bearer pw", repr(seen[:1]))
    check("L03 an empty list is 'linked to nothing'; one agent is 'linked'",
          unlinked is False and linked is True, f"{unlinked} {linked}")
    check("L04 an answer that is not a list raises (never read as unlinked)",
          odd == "RuntimeError", odd)

    for label, body in (("L06 empty body", b""), ("L07 malformed JSON", b"{broken")):
        s = _being_state()
        c = _FakeClient(s)
        with mock.patch.object(soa.urllib.request, "urlopen", return_value=_Resp(body)):
            result = soa.delete_unlinked_archives(c, "http://h:1", "pw", [ARC])
            incomplete, out, _err = _capture(soa.teardown_archives,
                                            c, "http://h:1", "pw", [ARC])
        check(label + " retains the archive, counts unchecked and reports incomplete",
              result["unchecked"] == 1 and result["removed"] == 0
              and result["errors"] == ["JSONDecodeError"]
              and ARC in s.archives and s.events == []
              and incomplete is True and soa.ARCHIVE_CLEANUP_INCOMPLETE in out)

    def _down(req, timeout=None):
        raise OSError("connection refused")

    with mock.patch.object(soa.urllib.request, "urlopen", _down):
        try:
            soa.archive_linked("http://h:1", "pw", "archive-x")
            down = "no raise"
        except Exception as e:  # noqa: BLE001
            down = type(e).__name__
    check("L05 an unreachable server raises", down == "OSError", down)


# ── B: being teardown ────────────────────────────────────────────────────────
def section_being(root: Path) -> None:
    print("[SECTION B] being teardown removes its archive after the agent")
    s = _being_state(worker=True)
    rv, out, err, log, gone = _drive_being(s, root / "b1")
    check("B01 the removal completes (rc 0)", rv == 0 and gone,
          f"rv={rv} err={err.strip()[-200:]}")
    check("B02 the being's own archive and its worker's are deleted, each after "
          "the agents", ARC not in s.archives and ARC_W not in s.archives
          and _order_ok(s, ARC) and _order_ok(s, ARC_W, WORKER), repr(s.events))
    check("B03 the same-named archive of another agent is untouched",
          ARC_DECOY in s.archives and ("archive", ARC_DECOY) not in s.events)
    check("B04 the report is a count", "  archives: removed 2/2" in out.splitlines()
          and soa.ARCHIVE_CLEANUP_INCOMPLETE not in out, out[-400:])

    s = _being_state(sibling=True)
    rv, out, err, _log, gone = _drive_being(s, root / "b2")
    check("B05 a shared archive (also linked to a live sibling) is NEVER deleted",
          rv == 0 and gone and ARC_SHARED in s.archives
          and ("archive", ARC_SHARED) not in s.events and ARC not in s.archives,
          f"rv={rv} events={s.events}")
    check("B06 …and the report says it was retained as shared, not a failure",
          any(ln.startswith("  archives: removed 1/2 (retained 1 still linked")
              for ln in out.splitlines())
          and soa.ARCHIVE_CLEANUP_INCOMPLETE not in out, out[-400:])

    s = _being_state()
    s.fail_archive_delete = {ARC}
    rv, out, err, log, gone = _drive_being(s, root / "b3")
    check("B07 an archive delete that fails does not stop the agent delete or "
          "the removal (rc 0, agent deleted, home gone)",
          rv == 0 and gone and ("agent", AGENT) in s.events
          and not s.agents[AGENT]["alive"], f"rv={rv} err={err.strip()[-200:]}")
    check("B08 the failure is reported: a stderr warning naming the type, the "
          "marker line, a NOTE, and the lifecycle log",
          "1 archive(s) could not be removed (RuntimeError)" in err
          and soa.ARCHIVE_CLEANUP_INCOMPLETE in out.splitlines()
          and "NOTE" in out and "archival memory" in out
          and "archive" in log.splitlines()[-1] if log else False,
          f"err={err.strip()[-200:]} out={out[-300:]} log={log[-200:]}")
    check("B09 the archive is still there (left in place, not lost track of)",
          ARC in s.archives)

    s = _being_state()
    s.fail_linked = {ARC}
    rv, out, err, _log, gone = _drive_being(s, root / "b4")
    check("B10 an unreadable link check keeps the archive and reports it, the "
          "removal completes",
          rv == 0 and gone and ARC in s.archives
          and "could not check whether another agent still uses them" in err
          and soa.ARCHIVE_CLEANUP_INCOMPLETE in out.splitlines(),
          f"rv={rv} err={err.strip()[-200:]}")

    s = _being_state()
    s.fail_archive_list = True
    rv, out, err, _log, gone = _drive_being(s, root / "b5")
    check("B11 an archive listing that fails before the delete: the agent is "
          "still deleted, the removal completes, and it is reported",
          rv == 0 and gone and ("agent", AGENT) in s.events
          and "archives could not be listed" in err
          and soa.ARCHIVE_CLEANUP_INCOMPLETE in out.splitlines(),
          f"rv={rv} err={err.strip()[-200:]}")

    s = _being_state(worker=True)
    rv, out, err, _log, gone = _drive_being(s, root / "b6", dry_run=True)
    check("B12 the dry run counts the archives and deletes nothing",
          rv == 0 and not gone and s.events == []
          and any(ln.startswith("  archives:") and ln.split()[-1] == "2"
                  for ln in out.splitlines()), out[-400:])


# ── P: probe teardown ────────────────────────────────────────────────────────
def section_probe(root: Path) -> None:
    print("[SECTION P] probe teardown removes its archive after the agent")
    s = _probe_state()
    rv, out, err, log, gone = _drive_probe(s, root / "p1")
    check("P01 the probe delete completes (rc 0, manifest gone)",
          rv == 0 and gone, f"rv={rv} err={err.strip()[-200:]}")
    check("P02 its archive is deleted after the agent; the same-named archive "
          "of another agent is untouched",
          ARC not in s.archives and _order_ok(s, ARC)
          and ARC_DECOY in s.archives, repr(s.events))
    check("P03 the report is a count", "  archives: removed 1/1" in out.splitlines(),
          out[-400:])

    s = _probe_state(sibling=True)
    rv, out, err, _log, gone = _drive_probe(s, root / "p2")
    check("P04 a shared archive is NEVER deleted",
          rv == 0 and gone and ARC_SHARED in s.archives
          and ("archive", ARC_SHARED) not in s.events, f"rv={rv} {s.events}")

    s = _probe_state()
    s.fail_archive_delete = {ARC}
    rv, out, err, log, gone = _drive_probe(s, root / "p3")
    check("P05 an archive delete failure does not stop the agent delete or the "
          "removal, and is reported (warning, marker, NOTE, log)",
          rv == 0 and gone and not s.agents[AGENT]["alive"]
          and "could not be removed (RuntimeError)" in err
          and soa.ARCHIVE_CLEANUP_INCOMPLETE in out.splitlines()
          and "NOTE" in out and "archive" in (log.splitlines() or [""])[-1],
          f"rv={rv} err={err.strip()[-200:]} out={out[-300:]} log={log[-200:]}")

    s = _probe_state()
    s.fail_archive_list = True
    rv, out, err, _log, gone = _drive_probe(s, root / "p4")
    check("P06 an archive listing that fails: the agent is still deleted and it "
          "is reported", rv == 0 and gone and not s.agents[AGENT]["alive"]
          and soa.ARCHIVE_CLEANUP_INCOMPLETE in out.splitlines(),
          f"rv={rv} err={err.strip()[-200:]}")

    s = _probe_state()
    rv, out, err, _log, gone = _drive_probe(s, root / "p5", dry_run=True)
    check("P07 the dry run counts the archive and deletes nothing",
          rv == 0 and not gone and s.events == []
          and "  Would remove 1 archive(s) (one another agent shares is kept)"
          in out.splitlines(), out[-400:])


# ── W: the delete routes carry the note ──────────────────────────────────────
def section_routes() -> None:
    print("[SECTION W] the delete routes add the plain note on the marker")
    import probe_conc001_being_delete_lock_lease_units as conc
    marked = ("removed prepared home: anya\n"
              f"{soa.ARCHIVE_CLEANUP_INCOMPLETE}\n"
              f"  warning: {ARC} RuntimeError\n")
    with contextlib.redirect_stdout(io.StringIO()):
        resp, *_ = conc.drive(rc=0, cli_out=marked)
        plain, *_ = conc.drive(rc=0)
    msg = (resp.json() or {}).get("message", "") if resp.status_code == 200 else ""
    msg0 = (plain.json() or {}).get("message", "") if plain.status_code == 200 else ""
    check("W01 Remove being: the marker adds the archive sentence, and nothing "
          "else from the command's output",
          soa.ARCHIVE_CLEANUP_NOTE in msg and ARC not in msg
          and soa.ARCHIVE_CLEANUP_INCOMPLETE not in msg
          and "RuntimeError" not in msg, f"{resp.status_code} {msg!r}")
    check("W02 Remove being: no marker, no sentence",
          plain.status_code == 200 and soa.ARCHIVE_CLEANUP_NOTE not in msg0, msg0)

    import manage_router
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    def _answers(cli_out: str):
        def _run(cmd, **kw):
            return types.SimpleNamespace(returncode=0, stdout=cli_out, stderr="")
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(manage_router.subprocess, "run", _run):
            app = FastAPI()
            app.include_router(manage_router.create_manage_router(
                client=None, beings_root=Path(td) / "b", probes_root=Path(td) / "p",
                backups_root=Path(td) / "k"), prefix="/api/manage")
            r = TestClient(app).delete(f"/api/manage/probes/{PROBE}")
        return r.status_code, (r.json() or {}).get("message", "")

    code, pm = _answers(f"deleted probe: {PROBE}  (full removal)\n"
                        f"{soa.ARCHIVE_CLEANUP_INCOMPLETE}\n")
    code0, pm0 = _answers(f"deleted probe: {PROBE}  (full removal)\n")
    check("W03 probe delete: the marker adds the archive sentence",
          code == 200 and pm.startswith("Probe deleted.")
          and soa.ARCHIVE_CLEANUP_NOTE in pm, f"{code} {pm!r}")
    check("W04 probe delete: no marker, the answer is unchanged",
          code0 == 200 and pm0 == "Probe deleted.", f"{code0} {pm0!r}")


# ── R: the residue report ────────────────────────────────────────────────────
def section_residue() -> None:
    print("[SECTION R] the residue report counts an orphaned archive")
    findings = getattr(rr, "archive_findings", None)
    check("R00 residue_report.archive_findings exists", callable(findings))
    if not callable(findings):
        return
    s = _State()
    s.agents[SIB] = {"name": "sib", "alive": True}
    s.archives[ARC_DECOY] = "sib's Archive"
    s.links[ARC_DECOY] = {SIB}
    with mock.patch.object(soa, "archive_linked",
                           lambda b, p, arc: s.linked(arc)):
        clean = findings(_FakeClient(s), "http://x", "pw")
        s.archives[ARC] = "teardown-check-09's Archive"
        s.links[ARC] = {AGENT}                 # its agent is long gone
        dirty = findings(_FakeClient(s), "http://x", "pw")
        s.fail_linked = {ARC}
        unknown = findings(_FakeClient(s), "http://x", "pw")
    check("R01 every archive linked to an agent: nothing to report",
          clean == ([], []), repr(clean))
    check("R02 an archive linked to no agent is ONE residue finding — a count, "
          "never its name or id",
          len(dirty[0]) == 1 and dirty[1] == [] and "ORPHAN ARCHIVES" in dirty[0][0]
          and "1" in dirty[0][0] and "teardown-check-09" not in dirty[0][0]
          and ARC not in dirty[0][0]
          and "sweep_orphan_archives.py" in dirty[0][0], repr(dirty))
    check("R03 a link check that cannot be read is UNVERIFIABLE, never clean",
          unknown[0] == [] and len(unknown[1]) == 1
          and "archives" in unknown[1][0], repr(unknown))
    src = (REPO / "scripts" / "residue_report.py").read_text(encoding="utf-8")
    check("R04 main() runs the archive step", "archive_findings(" in
          src.split("def main()", 1)[-1], "")


# ── S: the one-shot sweep ────────────────────────────────────────────────────
def _sweep_state() -> _State:
    s = _State()
    s.agents[SIB] = {"name": "sib", "alive": True}
    s.archives[ARC_DECOY] = "sib's Archive"            # linked: never touched
    s.links[ARC_DECOY] = {SIB}
    s.archives[ARC] = "hearth-probe-old's Archive"     # orphan
    s.archives[ARC_W] = "disposable-03's Archive"      # orphan
    s.archives[ARC_SHARED] = "res's Archive"           # orphan, named for a home
    return s


def _run_sweep(s: _State, argv, root: Path, *, relink=None):
    beings = root / "beings"
    beings.mkdir(parents=True, exist_ok=True)
    (beings / "res.yaml").write_text("status: prepared_home\n", encoding="utf-8")
    calls = {"n": 0}
    first_pass = len(s.archives)    # orphan_archives checks each archive once

    def _linked(b, p, arc):
        calls["n"] += 1
        # relink: an agent links this archive after the first listing (the
        # re-check immediately before the delete must see it).
        if relink and arc == relink and calls["n"] > first_pass:
            s.links[arc] = {SIB}
        return s.linked(arc)

    with mock.patch.object(soa, "Letta", lambda *a, **k: _FakeClient(s)), \
            mock.patch.object(soa, "load_env", lambda: {
                "LETTA_BASE_URL": "http://x", "LETTA_SERVER_PASSWORD": "pw"}), \
            mock.patch.object(soa, "archive_linked", _linked), \
            mock.patch.object(soa, "BEINGS_ROOT", beings):
        return _capture(soa.main, argv)


def section_sweep(root: Path) -> None:
    print("[SECTION S] the one-shot sweep")
    s = _sweep_state()
    rv, out, err = _run_sweep(s, [], root / "s1")
    check("S01 the dry run deletes nothing and says so",
          rv == 0 and s.events == [] and "DRY RUN" in out, f"rv={rv}")
    check("S02 the dry run prints the orphan count and names only (no ids); the "
          "linked archive is not listed",
          "orphan archives (linked to no agent): 3" in out
          and "hearth-probe-old's Archive" in out
          and "sib's Archive" not in out
          and not any(x in out + err for x in SENTINELS), out)
    check("S03 an orphan named for a registered home is flagged",
          "res's Archive   [named for a registered home — kept]" in out, out)

    s = _sweep_state()
    rv, out, err = _run_sweep(s, ["--commit"], root / "s2")
    check("S04 --commit deletes the orphans linked to no agent",
          rv == 0 and ARC not in s.archives and ARC_W not in s.archives,
          f"rv={rv} events={s.events}")
    check("S05 --commit never touches an archive linked to an agent",
          ARC_DECOY in s.archives and ("archive", ARC_DECOY) not in s.events)
    check("S06 --commit keeps the orphan named for a registered home",
          ARC_SHARED in s.archives and ("archive", ARC_SHARED) not in s.events)

    s = _sweep_state()
    rv, out, err = _run_sweep(s, ["--commit"], root / "s3", relink=ARC_W)
    check("S07 --commit refuses an archive the re-check finds linked",
          ARC_W in s.archives and ("archive", ARC_W) not in s.events
          and "refused: an archive is linked to an agent" in err
          and "refused (linked) 1" in out, f"events={s.events} out={out[-200:]}")

    s = _sweep_state()
    s.fail_linked = {ARC}
    rv, out, err = _run_sweep(s, ["--commit"], root / "s4")
    check("S08 an unreadable link read aborts before any delete",
          rv == ("SystemExit", 1) and s.events == [], f"rv={rv}")

    s = _sweep_state()
    with mock.patch.object(Path, "iterdir", side_effect=PermissionError("unit denied")):
        rv, out, err = _run_sweep(s, ["--commit"], root / "s5")
    check("S09 unreadable home registry aborts --commit with zero delete calls",
          rv == ("SystemExit", 1) and s.events == []
          and "could not read the home registry — aborting; no archive deleted" in err)

    s = _sweep_state()
    with mock.patch.object(Path, "iterdir", side_effect=PermissionError("unit denied")):
        rv, out, err = _run_sweep(s, [], root / "s6")
    check("S10 unreadable home registry makes a dry run UNVERIFIABLE",
          rv == 1 and s.events == [] and "UNVERIFIABLE" in out
          and "home-name protection cannot be checked" in out)


def main() -> int:
    print("probe_archive_teardown_units — archives go with their agent")
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        section_links()
        section_sweep(root)
        section_being(root)
        section_probe(root)
        section_routes()
        section_residue()

    leaked = [o for o in _OUTPUT if any(x in o for x in SENTINELS)]
    check("LEAK no agent or archive id in any teardown or sweep output",
          not leaked, f"{len(leaked)} leaky outputs: {leaked[:1]!r}"[:300])

    failed = [c for c, ok, _ in _results if not ok]
    print(f"\nSummary: {len(_results) - len(failed)}/{len(_results)} PASS"
          + (f" — FAILURES: {failed}" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
