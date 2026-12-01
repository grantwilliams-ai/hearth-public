#!/usr/bin/env python3
"""Hermetic units for admitting a model while someone lives in the Hearth.

Until 2026-10-11 every admission step assumed an empty house: the registrar would
re-point or refresh any provider, the gate unloaded the card and deleted/re-created
its key's provider, the swap-guard probe swept every unattached block and only called
the house clean at zero agents. Models are now added after beings move in
(docs/MODEL_ADMISSION_WITH_RESIDENTS.md), so each of those reads who lives here first.

NO Letta, NO model server, NO vault: a fake client, a temp beings folder, fake busy
readers; the gate's functions are taken from its source (the live probe is never
imported, as in probe_admission_signals_units.py).

Pins:
  R  the registrar — occupancy() (manifests + Letta's agent list; probes are not
     residents; a profile's model counts; anything unreadable is "could not tell",
     never "empty"); a refresh or a re-point of a handle a resident is set to is
     REFUSED and sends nothing; a create is not; --apply with no keys is refused;
     the empty house behaves exactly as before; --residents exits 0 / 1 / 2
  G  the gate — refused before anything is touched when a resident is set to the
     key's handle, when anyone is mid-turn or mid-day, when it cannot tell, or when
     the key has no registrar row; an allowed occupied run leaves H1 out, names what
     it unloaded, and still tears down; main() exits 3 with no helm/provider call
  S  the swap-guard probe — with someone home the house-wide block sweep is not run
     and "clean" means the counts it started with; nobody home: zero, as always

Run:  .venv/bin/python probes/probe_admission_occupied_units.py
"""
from __future__ import annotations

import argparse
import ast
import contextlib
import importlib.util
import io
import json
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


reg = _load("reg_occ", REPO / "ops" / "register_llamacpp_providers.py")
GATE_SRC = HERE / "probe_llamacpp_gate.py"

FLASH = "openai-proxy/qwen38-flash-next"          # key flashnext
GLM = "openai-proxy/glm-5.3-flash"                # key glm53
AGENT_ID = "agent-11111111-2222-3333-4444-555555555555"

results: list[tuple[str, bool]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, bool(ok)))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f" — {detail}" if detail and not ok else ""))


class FakeLetta:
    """Records every call; answers only what the code under test asks."""

    def __init__(self, agents=None, providers=None, handles=(), agents_status=200):
        self.agents = [] if agents is None else agents
        self._providers = providers or []
        self._handles = list(handles)
        self.agents_status = agents_status
        self.calls: list[tuple[str, str]] = []

    def call(self, method, path, body=None, timeout=120):
        self.calls.append((method, path))
        if path.startswith("/v1/agents/"):
            return self.agents_status, (self.agents if self.agents_status == 200 else {"detail": "x"})
        if path == "/v1/models/":
            return 200, [{"handle": h, "max_context_window": 262144} for h in self._handles]
        if path == "/v1/providers/":
            return 200, self._providers
        return 200, {"id": "provider-zzzzzzzzzzzz"}

    def providers(self):
        return self._providers

    def handles(self):
        return set(self._handles)

    def writes(self):
        return [c for c in self.calls if c[0] != "GET"]


def agent(name, handle):
    return {"id": AGENT_ID, "name": name, "llm_config": {"handle": handle} if handle else {}}


def beings(td: Path, manifests: dict) -> Path:
    root = td / "beings"
    root.mkdir(exist_ok=True)
    for name, text in manifests.items():
        (root / f"{name}.yaml").write_text(text)
    return root


def run_main(letta, root, argv):
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.object(reg, "Letta", lambda env: letta), \
            mock.patch.object(reg, "load_env", lambda: {}), \
            mock.patch.object(reg, "BEINGS_ROOT", root), \
            mock.patch.object(reg.time, "sleep", lambda s: None), \
            mock.patch.object(sys, "argv", ["reg", *argv]), \
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = reg.main()
    return rc, out.getvalue() + err.getvalue()


def registrar_checks(td: Path) -> None:
    print("R. the registrar reads who lives here before it changes a provider")
    empty = beings(td / "e", {}) if (td / "e").mkdir() is None else None
    occ = reg.occupancy(FakeLetta(), empty)
    check("R1 no manifest, no agent -> nobody home, nothing refused",
          not reg.is_occupied(occ)
          and reg.occupied_refusals(occ, "refresh", [{"key": "flashnext", "handle": FLASH}]) == {})

    (td / "o").mkdir()
    root = beings(td / "o", {
        "wren": f"agent_id: {AGENT_ID}\nmodel: openrouter/x/y\nprofiles:\n  - label: deep\n    model: {GLM}\n",
        "hearth-probe-old": f"model: {FLASH}\n"})
    live = FakeLetta(agents=[agent("wren", FLASH), agent("hearth-probe-lg-x-fit", FLASH),
                             agent("wren-sleeptime", "openrouter/x/y")])
    occ = reg.occupancy(live, root)
    check("R2 a manifest and a live agent are residents; the live model, the manifest's and a "
          "profile's all count as in use",
          occ["residents"] == ["wren", "wren-sleeptime"] and occ["manifests"] == ["wren"]
          and occ["in_use"].get(FLASH) == ["wren"] and occ["in_use"].get(GLM) == ["wren"]
          and sorted(occ["in_use"].get("openrouter/x/y", [])) == ["wren", "wren-sleeptime"]
          and not occ["unknown"], str(occ))
    check("R3 probes are not residents (agent or manifest), and reading sent no write",
          "hearth-probe-lg-x-fit" not in occ["residents"] and "hearth-probe-old" not in occ["residents"]
          and live.writes() == [])

    occ_down = reg.occupancy(FakeLetta(agents_status=500), empty)
    check("R4 an unreadable agent list is 'could not tell', and that is treated as occupied",
          reg.is_occupied(occ_down) and not occ_down["residents"] and len(occ_down["unknown"]) == 1)
    occ_nohandle = reg.occupancy(FakeLetta(agents=[agent("wren", None)]), empty)
    check("R5 a resident whose model cannot be read is 'could not tell'",
          occ_nohandle["residents"] == ["wren"] and len(occ_nohandle["unknown"]) == 1)
    (td / "b").mkdir()
    occ_bad = reg.occupancy(FakeLetta(), beings(td / "b", {"wren": "a: [unclosed\n"}))
    check("R6 an unparseable manifest is a resident AND 'could not tell'",
          occ_bad["residents"] == ["wren"] and len(occ_bad["unknown"]) == 1)
    full = FakeLetta(agents=[agent(f"hearth-probe-{i}", FLASH) for i in range(reg.AGENT_LIST_LIMIT)])
    check("R7 a listing that fills the limit may be cut short -> 'could not tell'",
          len(reg.occupancy(full, empty)["unknown"]) == 1)

    rows = [{"key": "flashnext", "handle": FLASH, "action": "repoint"},
            {"key": "glm53", "handle": GLM, "action": "create"},
            {"key": "qwen38", "handle": "openai-proxy/qwen3.8-27b", "action": "repoint"},
            {"key": "gemma26", "handle": "openai-proxy/gemma4-26b-a4b", "action": "ok"}]
    ref = reg.occupied_refusals(occ, "refresh", rows)
    check("R8 refresh: refused for each handle a resident is set to (named), allowed for the rest",
          set(ref) == {"flashnext", "glm53"} and "wren" in ref["flashnext"] and "delete" in ref["flashnext"],
          str(ref))
    ref = reg.occupied_refusals(occ, "apply", rows)
    check("R9 apply: an in-use RE-POINT is refused; a create, an 'ok' row and an unused re-point are not",
          set(ref) == {"flashnext"} and "wren" in ref["flashnext"], str(ref))
    ref = reg.occupied_refusals(occ_down, "apply", rows)
    check("R10 could-not-tell: every re-point is refused, a create still is not",
          set(ref) == {"flashnext", "qwen38"}, str(ref))
    check("R11 no refusal text carries an agent id",
          not any(AGENT_ID in v for v in reg.occupied_refusals(occ, "refresh", rows).values()))

    prov = [{"name": "llamacpp-flashnext", "id": "provider-abcdef123456",
             "base_url": "http://host.docker.internal:8128/v1"}]     # direct port: plan says repoint
    lt = FakeLetta(agents=[agent("wren", FLASH)], providers=prov, handles=[FLASH])
    rc, text = run_main(lt, root, ["--refresh", "flashnext"])
    check("R12 main --refresh on a resident's handle: exit 1, REFUSED, nothing sent to Letta",
          rc == 1 and "REFUSED" in text and "wren" in text and lt.writes() == [], text)
    lt = FakeLetta(agents=[agent("wren", FLASH)], providers=prov, handles=[FLASH])
    rc, text = run_main(lt, root, ["--apply", "flashnext"])
    check("R13 main --apply re-point on a resident's handle: exit 1, REFUSED, nothing sent",
          rc == 1 and "REFUSED" in text and lt.writes() == [], text)
    lt = FakeLetta(agents=[agent("wren", "openrouter/x/y")], providers=prov, handles=[FLASH])
    rc, text = run_main(lt, empty, ["--apply"])
    check("R14 main --apply with no keys while someone lives here: refused, nothing sent",
          rc == 1 and "Name the key" in text and lt.writes() == [], text)
    lt = FakeLetta(agents=[agent("wren", "openrouter/x/y")], providers=prov, handles=[FLASH])
    rc, text = run_main(lt, empty, ["--apply", "flashnext"])
    check("R15 main --apply on a handle nobody is set to, someone home: the re-point goes through",
          rc == 0 and lt.writes() == [("PATCH", "/v1/providers/provider-abcdef123456")], text)
    lt = FakeLetta(providers=prov, handles=[FLASH])
    rc, text = run_main(lt, empty, ["--apply", "flashnext"])
    lt_all = FakeLetta(providers=prov, handles=[reg.handle_for(k) for k in reg.ROSTER])
    rc_all, _ = run_main(lt_all, empty, ["--apply"])
    check("R16 EMPTY house unchanged: a named re-point goes through, and so does --apply with no keys",
          rc == 0 and lt.writes() == [("PATCH", "/v1/providers/provider-abcdef123456")]
          and "REFUSED" not in text and rc_all == 0 and len(lt_all.writes()) == len(reg.ROSTER), text)
    lt = FakeLetta(agents=[agent("wren", FLASH)], providers=prov, handles=[FLASH])
    rc, text = run_main(lt, root, ["--check"])
    rc2, _ = run_main(lt, root, ["--windows", "flashnext"])
    check("R17 --check and --windows stay read-only and unrefused with someone home",
          rc == 0 and "REFUSED" not in text and rc2 in (0, 1) and lt.writes() == [])

    def boom(b):
        raise OSError("no")
    busy, unk = reg.busy_now(["wren", "ash"], [("has a turn in progress", lambda b: b == "wren"),
                                               ("has a day running", lambda b: False)])
    busy2, unk2 = reg.busy_now(["wren"], [("has a day running", boom)])
    check("R18 busy_now: names who is busy; a reader that fails is 'could not tell', not 'at rest'",
          busy == ["wren has a turn in progress"] and unk == [] and busy2 == [] and len(unk2) == 1)

    def report(letta, r, checks):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            return reg.residents_report(letta, r, checks), out.getvalue()
    quiet = [("has a turn in progress", lambda b: False)]
    rc0, t0 = report(FakeLetta(), empty, quiet)
    rc_rest, t_rest = report(FakeLetta(agents=[agent("wren", FLASH)]), root, quiet)
    rc_busy, t_busy = report(FakeLetta(agents=[agent("wren", FLASH)]), root,
                             [("has a turn in progress", lambda b: True)])
    rc_unk, _ = report(FakeLetta(agents_status=500), root, quiet)
    check("R19 --residents: 0 empty, 0 at rest, 1 busy, 2 could-not-tell; names and handles, never an id",
          (rc0, rc_rest, rc_busy, rc_unk) == (0, 0, 1, 2) and "empty" in t0 and "at rest" in t_rest
          and "needs the card" in t_rest and "BUSY: wren" in t_busy and AGENT_ID not in t_rest + t_busy,
          f"{(rc0, rc_rest, rc_busy, rc_unk)}")


# ------------------------------------------------------------------ gate ----
def gate_scope(names) -> dict:
    """The named top-level functions of the gate, compiled from source into a scope the
    test fills — the live probe (and its Letta/provisioner imports) is never imported."""
    tree = ast.parse(GATE_SRC.read_text())
    body = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
    assert {n.name for n in body} == set(names), names
    scope: dict = {"EXIT_REFUSED": 3}
    exec(compile(ast.Module(body=body, type_ignores=[]), str(GATE_SRC), "exec"), scope)
    return scope


def gate_checks(td: Path) -> None:
    print("\nG. the gate refuses before it touches the card or a provider")
    g = gate_scope(["occupied_gate", "residents_on_local", "check_occupied"])
    occ_empty = {"residents": [], "manifests": [], "in_use": {}, "unknown": []}
    occ_on = {"residents": ["wren"], "manifests": ["wren"], "in_use": {FLASH: ["wren"]}, "unknown": []}
    occ_api = {"residents": ["wren"], "manifests": ["wren"], "in_use": {"openrouter/x/y": ["wren"]}, "unknown": []}
    occ_unk = {"residents": [], "manifests": [], "in_use": {}, "unknown": ["agent list unreadable"]}

    check("G1 nobody home -> not occupied, no refusal (even for a key with no registrar row)",
          g["occupied_gate"](reg, occ_empty, "flashnext", [], []) == (False, [])
          and g["occupied_gate"](reg, occ_empty, "mistral-medium", [], []) == (False, []))
    occupied, why = g["occupied_gate"](reg, occ_on, "flashnext", [], [])
    check("G2 a resident is set to the key's handle -> refused, and it says who and what",
          occupied and len(why) == 1 and "wren" in why[0] and FLASH in why[0], str(why))
    check("G3 the same resident, a DIFFERENT key (a new handle) -> allowed",
          g["occupied_gate"](reg, occ_on, "glm53", [], []) == (True, []))
    occupied, why = g["occupied_gate"](reg, occ_api, "glm53", ["wren has a day running"], [])
    check("G4 someone is mid-turn or mid-day -> refused",
          occupied and len(why) == 1 and "wren has a day running" in why[0], str(why))
    _, why = g["occupied_gate"](reg, occ_api, "glm53", [], ["could not tell whether wren has a day running (OSError)"])
    check("G5 a busy reader that failed -> refused", len(why) == 1)
    occupied, why = g["occupied_gate"](reg, occ_unk, "glm53", [], [])
    check("G6 could not tell who lives here -> occupied and refused", occupied and len(why) == 1)
    _, why = g["occupied_gate"](reg, occ_api, "mistral-medium", [], [])
    check("G7 someone home and the key has no registrar row -> refused (its handle is unknowable "
          "before the card is touched)", len(why) == 1 and "registrar" in why[0], str(why))
    check("G8 residents_on_local names only residents on a model that needs the card",
          g["residents_on_local"](reg, occ_on) == [f"wren ({FLASH})"] and g["residents_on_local"](reg, occ_api) == [])

    def fake_reg(occ, busy=(), busy_unknown=()):
        return NS(ROSTER=reg.ROSTER, handle_for=reg.handle_for, is_occupied=reg.is_occupied,
                  LOCAL_PREFIXES=reg.LOCAL_PREFIXES, Letta=lambda env: object(),
                  occupancy=lambda letta: occ, busy_now=lambda names: (list(busy), list(busy_unknown)))
    g["_registrar"] = lambda: fake_reg(occ_empty)
    check("G9 check_occupied, nobody home -> (False, [], [])", g["check_occupied"]({}, "glm53") == (False, [], []))
    g["_registrar"] = lambda: fake_reg(occ_on)
    occupied, why, notes = g["check_occupied"]({}, "glm53")
    check("G10 check_occupied, a resident on another local model -> allowed, with the 'cannot take a "
          "turn while this runs' note",
          occupied and why == [] and len(notes) == 2 and "hearth-probe-" in notes[0] and "wren" in notes[1],
          str(notes))
    g["_registrar"] = lambda: fake_reg(occ_on, busy=["wren has a turn in progress"])
    occupied, why, notes = g["check_occupied"]({}, "glm53")
    check("G11 check_occupied, someone busy -> refused, no notes", occupied and len(why) == 1 and notes == [])

    def broken():
        raise RuntimeError("x")
    g["_registrar"] = broken
    occupied, why, _ = g["check_occupied"]({}, "glm53")
    check("G12 check_occupied cannot look at all -> refused, never 'empty'",
          occupied and len(why) == 1 and "nothing was touched" in why[0])

    # main(): the refusal comes before any helm, provider or agent call
    def run_gate(verdict, argv, key_active=False, others=("qwen235",), start_rc=1, stored=None):
        trace: list = []
        m = gate_scope(["main"])
        client = NS(agents=NS(list=lambda **k: []))
        m.update(argparse=argparse, json=json, sys=sys, Path=Path, datetime=datetime, timezone=timezone,
                 ENDPOINTS={"glm53": ("glm53-flash", 8118)}, HELM="helm3", JOURNAL_UNIT=None,
                 load_env=lambda: {"LETTA_BASE_URL": "x", "LETTA_SERVER_PASSWORD": "y"},
                 Letta=lambda **k: client, log=lambda msg: trace.append(("log", msg)),
                 check_occupied=lambda env, key: verdict,
                 active_keys=lambda: list(others) + (["glm53"] if key_active else []),
                 unit_active=lambda unit: key_active, vram_used_mib=lambda: 0,
                 helm=lambda cmd, key: (trace.append(("helm", cmd, key)), start_rc)[1],
                 subprocess=NS(run=lambda cmd, **k: trace.append(("run", tuple(cmd)))),
                 time=NS(sleep=lambda s: None, time=lambda: 0.0),
                 wait_health=lambda port, t: (1.0 if stored else None),
                 server_facts=lambda port: {"alias": "glm-5.3-flash", "n_ctx": 131072, "slots": 1},
                 expected_alias=lambda key: "glm-5.3-flash",
                 registry_lookup=lambda c, h: {"present": True, "max_context_window": stored, "n_models": 1},
                 _registrar=lambda: NS(overlay_windows=lambda: ({"glm-5.3-flash": 131072}, None)),
                 provider_find=lambda *a: None,
                 provider_delete=lambda *a: trace.append(("provider_delete",)),
                 provider_create=lambda *a: (trace.append(("provider_create",)), (200, "provider-x", None))[1],
                 probe_delete=lambda nm: trace.append(("probe_delete", nm)),
                 provisioner=NS(BEINGS_ROOT=td / "homes"), _roster_keys=lambda: {"glm53"})
        with mock.patch.object(sys, "argv", ["gate", *argv]):
            rc = m["main"]()
        return rc, trace

    out = td / "refused.json"
    rc, trace = run_gate((True, ["wren is set to openai-proxy/glm-5.3-flash. …"], []),
                         ["--key", "glm53", "--out", str(out)])
    acted = [t for t in trace if t[0] != "log"]
    rec = json.loads(out.read_text())
    check("G13 main, refused: exit 3, verdict REFUSED on record, and NO helm / unload / provider / "
          "probe call was made",
          rc == 3 and acted == [] and rec["verdict"] == "REFUSED" and rec["refused"]
          and any("nothing was started" in t[1] for t in trace), f"rc={rc} acted={acted}")

    out = td / "occupied.json"
    rc, trace = run_gate((True, [], ["someone lives here (wren): …"]), ["--key", "glm53", "--out", str(out)])
    rec = json.loads(out.read_text())
    logs = " | ".join(t[1] for t in trace if t[0] == "log")
    check("G14 main, occupied and allowed: H1 is left out and recorded as skipped",
          rec["occupied"] is True and "skipped" in rec.get("H1", {}) and "H1" in logs, str(rec.get("H1")))
    check("G15 …it names what it unloaded, records it, and says how to put it back",
          rec["X"].get("was_running_before") == ["qwen235"] and "helm3 start qwen235" in logs
          and ("run", ("helm3", "unload")) in trace, str(rec["X"]))
    check("G16 …no provider is deleted when the start is refused, and the roster provider is kept",
          ("provider_delete",) not in trace and rec["X"].get("provider_kept") is True and rc == 1)

    out = td / "empty.json"
    rc, trace = run_gate((False, [], []), ["--key", "glm53", "--out", str(out)])
    rec = json.loads(out.read_text())
    check("G17 main, EMPTY house unchanged: H1 stays in the plan, nothing is noted as unloaded",
          rec["occupied"] is False and "H1" not in rec and "was_running_before" not in rec["X"]
          and ("run", ("helm3", "unload")) in trace, str(rec))

    # the frozen window: a new body gated before Letta's container read the rebuilt spec table
    def window_run(verdict, stored, name):
        o = td / name
        rc_, tr = run_gate(verdict, ["--key", "glm53", "--legs", "none", "--out", str(o)],
                           key_active=True, stored=stored)
        return rc_, json.loads(o.read_text()), " | ".join(t[1] for t in tr if t[0] == "log")
    rc, rec, logs = window_run((True, [], []), 30000, "w1.json")
    check("G19 someone home, Letta stored a window the overlay does not say: FAIL at P, said plainly, "
          "nothing further run",
          rc == 1 and rec["verdict"] == "FAIL" and any(f.startswith("P window") for f in rec["fails"])
          and "WINDOW MISMATCH" in logs and rec["P"]["overlay_window"] == 131072, str(rec.get("fails")))
    rc, rec, logs = window_run((True, [], []), 131072, "w2.json")
    check("G20 someone home, the stored window matches the overlay: P passes",
          rc == 0 and rec["verdict"] == "PASS" and "WINDOW MISMATCH" not in logs, str(rec.get("fails")))
    rc, rec, logs = window_run((False, [], []), 30000, "w3.json")
    check("G21 EMPTY house unchanged: the mismatch is printed, and the run goes on as it always did",
          rc == 0 and rec["verdict"] == "PASS" and "WINDOW MISMATCH" in logs, str(rec.get("fails")))

    src = (HERE / "probe_warm_wake_live.py").read_text()
    check("G18 the warm-wake proof asks the same question before its first helm call",
          0 < src.find("G.check_occupied(env, key") < src.find('G.HELM, "unload"'))
    # GLUE2 ADM 5: like the gate, it notes what its unload takes off the card
    # (before the unload) and ends by saying how to put it back.
    check("G22 the warm-wake proof records what was on the card before it unloads, and "
          "its last step prints the command that puts it back",
          0 < src.find("was_active = [k for k in G.active_keys() if k != key]")
          < src.find('G.HELM, "unload"')
          < src.find('X["was_running_before"] = was_active')
          and 'f"helm3 start {k}" for k in was_active' in src)


# ------------------------------------------------------------ swap guard ----
def swap_guard_checks() -> None:
    print("\nS. the swap-guard probe in a house someone lives in")
    mod = _load("_swap_guard_occ", HERE / "probe_swap_guard.py")
    check("S1 residents(): probe agents are not residents",
          mod.residents([NS(name="wren"), NS(name="hearth-probe-sg-01"), NS(name=None)]) == ["wren"])
    check("S2 final_clean, nobody home: zero agents and zero blocks, as always",
          mod.final_clean(0, 0, 0, 0, False) and not mod.final_clean(0, 0, 1, 0, False)
          and not mod.final_clean(3, 9, 3, 9, False))
    check("S3 final_clean, someone home: the counts it started with (a leftover probe or block fails)",
          mod.final_clean(3, 9, 3, 9, True) and not mod.final_clean(3, 9, 4, 9, True)
          and not mod.final_clean(3, 9, 3, 11, True) and not mod.final_clean(3, 9, 0, 0, True))

    def swept(blocks):
        cmds: list = []
        out = io.StringIO()
        with mock.patch.object(mod.subprocess, "run",
                               lambda cmd, **k: (cmds.append([str(c) for c in cmd]), NS(returncode=0))[1]), \
                contextlib.redirect_stdout(out):
            mod._sweep({}, blocks=blocks) if blocks is not None else mod._sweep({})
        return ["sweep_orphan_blocks" in " ".join(c) for c in cmds], out.getvalue()
    hit, _ = swept(None)
    hit_occ, said = swept(False)
    check("S4 nobody home: the house-wide block sweep runs, as before",
          hit == [False, False, True])
    check("S5 someone home: sweep_orphan_blocks is NOT run (it would delete a block a resident "
          "detached and kept), and the probe says so",
          hit_occ == [False, False] and "NOT run" in said)
    _manifest_home_checks("S", mod, HERE / "probe_swap_guard.py")


def _manifest_home_checks(tag: str, mod, path: Path) -> None:
    """GLUE2 ADM 4: 'someone lives here' was decided from Letta's agents
    alone. A home with a manifest and no agent (a half-removed being) read as
    nobody home, and the house-wide sweep would have deleted its blocks —
    all that is left of it."""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / "beings"
        root.mkdir()
        for name in ("wren.yaml", "hearth-probe-old.yaml", ".wren.yaml.tmp",
                     ".hidden.yaml", "notes.txt"):
            (root / name).write_text("", encoding="utf-8")
        (root / "wren").mkdir()
        not_a_folder = Path(td) / "file"
        not_a_folder.write_text("", encoding="utf-8")
        check(f"{tag}6 manifest_homes(): a being's manifest is a home; a probe's, a "
              "dotfile and a folder are not; no beings folder is nobody",
              mod.manifest_homes(root) == ["wren"]
              and mod.manifest_homes(Path(td) / "absent") == [])
        check(f"{tag}7 a beings folder that cannot be listed is 'could not tell' — "
              "counted as someone home",
              bool(mod.manifest_homes(not_a_folder)))
    src = path.read_text(encoding="utf-8")
    check(f"{tag}8 the run counts manifests as well as agents before it decides "
          "whether the house-wide block sweep may run",
          "home = sorted(set(residents(agents0)) | set(manifest_homes()))\n"
          "    occupied = bool(home)" in src
          and "_sweep(env, blocks=not occupied)" in src)


def thinking_fitness_checks() -> None:
    """The OpenRouter thinking-fitness probe ran the same house-wide block
    sweep and the same zero-count ending as the swap guard did (ADM's
    leftover). Same guard, same checks, plus the wiring in its main()."""
    print("\nT. the thinking-fitness probe in a house someone lives in")
    path = HERE / "probe_openrouter_thinking_fitness.py"
    try:
        mod = _load("_thinking_fitness_occ", path)
        mod.residents, mod.final_clean
    except Exception as e:      # noqa: BLE001 — pre-fix: no guard to load
        check("T1-T6 the thinking-fitness probe has the occupied-house guard",
              False, f"{type(e).__name__}: {e}")
        return
    check("T1 residents(): probe agents are not residents",
          mod.residents([NS(name="wren"), NS(name="hearth-probe-or-01"), NS(name=None)]) == ["wren"])
    check("T2 final_clean: nobody home is zero/zero; someone home is the counts it started with",
          mod.final_clean(0, 0, 0, 0, False) and not mod.final_clean(3, 9, 3, 9, False)
          and mod.final_clean(3, 9, 3, 9, True) and not mod.final_clean(3, 9, 3, 11, True)
          and not mod.final_clean(3, 9, 0, 0, True))

    def swept(blocks):
        cmds: list = []
        out = io.StringIO()
        with mock.patch.object(mod.subprocess, "run",
                               lambda cmd, **k: (cmds.append([str(c) for c in cmd]), NS(returncode=0))[1]), \
                contextlib.redirect_stdout(out):
            mod._sweep({}, blocks=blocks) if blocks is not None else mod._sweep({})
        return ["sweep_orphan_blocks" in " ".join(c) for c in cmds], out.getvalue()
    hit, _ = swept(None)
    hit_occ, said = swept(False)
    check("T3 nobody home: the house-wide block sweep runs, as before",
          hit == [False, False, True])
    check("T4 someone home: sweep_orphan_blocks is NOT run (it would delete a block a resident "
          "detached and kept), and the probe says so",
          hit_occ == [False, False] and "NOT run" in said)
    src = path.read_text(encoding="utf-8")
    check("T5 its main() decides from the agents it found at the start, and passes that to the sweep",
          "occupied = bool(home)" in src and "_sweep(env, blocks=not occupied)" in src
          and src.count("    _sweep(env") == 1)
    check("T6 its last line is 'the counts it started with' when someone is home, not zero",
          "clean = final_clean(a0, b0, a1, b1, occupied)" in src
          and "clean = (a1 == 0 and b1 == 0)" not in src)
    _manifest_home_checks("T", mod, path)


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        td = Path(tmp)
        registrar_checks(td)
        gate_checks(td)
        swap_guard_checks()
        thinking_fitness_checks()
    passed = sum(1 for _, ok in results if ok)
    print("\n" + "=" * 60)
    print(f"RESULT: {passed}/{len(results)} checks passed")
    print("=" * 60)
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
