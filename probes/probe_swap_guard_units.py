#!/usr/bin/env python3
"""probe_swap_guard_units — what the LIVE swap-guard probe would exercise, and
how it judges a case, hermetically.

probes/probe_swap_guard.py is a LIVE probe (never in the offline suite): it
provisions a disposable on a local baseline, swaps it ONTO a target handle
through model_swap.two_step_model_swap, reads the settings back and takes one
short turn. Until 2026-10-09 its targets were a list written in July — three
adaptive-only handles, two native ones, an OpenRouter handle that has since
left the menu, and one local — so a rehearsal with it skipped every row
admitted since, and it took a turn only on the adaptive ones: a swap onto any
other paid row arms an explicit reasoning budget the fresh-provision gate
never sends, and nothing checked that the provider accepts it.

What is pinned here, with no Letta, no network and no vault:
  S  the selection: by default every api_models row of model_options.json, in
     menu order, each classed by model_swap's own rule ("adaptive": the swap
     keeps the reasoning budget at 0; "budget": the swap arms one); --handles
     picks rows by name (a local menu row is a "local" control); a handle that
     is not on the menu, or an unreadable menu, is refused before anything is
     contacted;
  L  --list prints the plan and contacts nothing;
  V  the verdict of one case: run_case over the probe's own streamed_turn and
     the REAL dispatcher, fed a scripted SDK stream. A paid row takes its turn
     AFTER the swap, and only a turn that really answered passes — a reply
     and the run's own completed stop. A raised HTTP refusal, an in-band
     error_message (which the SDK yields rather than raises), an empty or
     truncated stream, a failed stop or no reply each fail the case under a
     fixed technical label (the review of 2026-10-09, finding 1). A local row
     is never given a turn; the negative control runs on its own handle only.

Run:  .venv/bin/python probes/probe_swap_guard_units.py
"""
from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import io
import json
import re
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))

import model_swap  # noqa: E402 — the rule the probe's classes come from

results: list[tuple[str, bool, str]] = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


def _load_probe():
    spec = importlib.util.spec_from_file_location(
        "_swap_guard", HERE / "probe_swap_guard.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _menu(td: Path, api, local, name="model_options.json") -> Path:
    path = td / name
    path.write_text(json.dumps({
        "api_models": [{"value": v, "label": "synthetic"} for v in api],
        "local_models": [{"value": v, "label": "synthetic"} for v in local]}),
        encoding="utf-8")
    return path


def _must_not_run(*a, **k):
    raise AssertionError("a live collaborator was called")


def _run_main(mod, argv) -> tuple:
    """(exit code, stdout, stderr) of mod.main(argv) with every live
    collaborator replaced by one that fails the test if it is touched."""
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.object(mod, "load_env", _must_not_run), \
            mock.patch.object(mod, "Letta", _must_not_run), \
            mock.patch.object(mod, "stream_message", _must_not_run), \
            mock.patch.object(mod.provisioner, "provision_probe", _must_not_run), \
            mock.patch.object(mod.model_swap, "two_step_model_swap", _must_not_run), \
            mock.patch.object(mod.subprocess, "run", _must_not_run), \
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = mod.main(argv)
        except SystemExit as e:                  # argparse's own exit
            rc = e.code
        except AssertionError as e:
            rc = f"touched: {e}"
    return rc, out.getvalue(), err.getvalue()


# ---- V harness: run_case() over the REAL streamed_turn and the REAL dispatcher
# The Letta client is a fake whose agents.messages.create(...) returns one
# scripted SDK stream per turn — events shaped as the installed SDK yields them
# (message_type, id, content / stop_reason). The probe's streamed_turn and
# letta_dispatcher.stream_message are NOT replaced: the verdict sees exactly
# what the dispatcher hands over. That matters because Letta reports a failed
# run two ways — the SDK RAISES for an HTTP refusal, but it YIELDS Letta's
# in-band `error_message` as an ordinary event, which the dispatcher redacts to
# an "unknown" event and reports only through its content-free on_error_event
# hook. A verdict that looks only for a raised error passes the second kind.
AGENT = "agent-unit-sentinel"
RUN_ID = "run-unit-sentinel"
ERR_TEXT = "synthetic-provider-refusal-sentinel"     # must never be printed


def _ping():
    return NS(message_type="ping", run_id=RUN_ID)


def _say(text="ok", mid="message-a"):
    return NS(message_type="assistant_message", id=mid, content=text, run_id=RUN_ID)


def _stop(reason="end_turn"):
    return NS(message_type="stop_reason", id=None, stop_reason=reason)


def _usage():
    return NS(message_type="usage_statistics", id=None, prompt_tokens=5,
              completion_tokens=1, total_tokens=6)


def _inband_error():
    """Letta's error_message — yielded by the SDK, never raised."""
    return NS(message_type="error_message", id=None, run_id=RUN_ID,
              error_type="llm_error", message=ERR_TEXT, detail=ERR_TEXT)


class _Refused(Exception):
    """What the SDK RAISES for an HTTP refusal: a status error with its code."""
    status_code = 400


def _clean():
    """A turn that worked: the reply, the run's own stop, then usage."""
    return [_ping(), _say("ok"), _stop("end_turn"), _usage()]


class _SdkStream:
    """client.agents.messages.create(...): a context manager over the events;
    an exception in the script is raised from the stream at that point."""

    def __init__(self, items):
        self._items = list(items)

    def __enter__(self):
        return self._iter()

    def __exit__(self, *a):
        return False

    def _iter(self):
        for item in self._items:
            if isinstance(item, BaseException):
                raise item
            yield item


def _run_case(mod, klass: str, target: str, after_mrt, turns=None,
              after_temp=1.0) -> dict:
    """Drive mod.run_case once. `turns` is one SDK script per turn the case is
    expected to take (default: one clean turn); a turn beyond them fails
    loudly. The swap, the config reads and the teardown are fakes that record
    what was asked of them; the turn itself is the probe's own."""
    scripts = [_clean()] if turns is None else [list(t) for t in turns]
    calls = {"swap": [], "created": [], "forced": []}
    cfgs = [{"handle": mod.BASELINE, "mrt": 1024, "temp": 1.0, "enable_reasoner": False},
            {"handle": target, "mrt": after_mrt, "temp": after_temp, "enable_reasoner": True},
            {"handle": target, "mrt": 1024, "temp": after_temp, "enable_reasoner": True}]

    def fake_read_cfg(client, agent_id):
        return dict(cfgs.pop(0))

    def fake_swap(client, agent_id, tgt):
        calls["swap"].append(tgt)
        return {"before": mod.BASELINE, "after": tgt, "mrt_preserved": True}

    def create(**kw):
        calls["created"].append(kw)
        if not scripts:
            raise AssertionError("a turn was taken that this case must not take")
        return _SdkStream(scripts.pop(0))

    client = NS(agents=NS(list=lambda **k: [NS(id=AGENT)],
                          messages=NS(create=create)),
                blocks=NS(list=lambda **k: []))
    out = io.StringIO()
    with mock.patch.object(mod, "provision", lambda c, name: None), \
            mock.patch.object(mod, "read_cfg", fake_read_cfg), \
            mock.patch.object(mod.model_swap, "two_step_model_swap", fake_swap), \
            mock.patch.object(mod, "force_mrt",
                              lambda c, a, v: calls["forced"].append(v)), \
            mock.patch.object(mod, "_cancel_active_runs", lambda env, aid: 0), \
            mock.patch.object(mod, "teardown", lambda c, e, n: {
                "delete_rc": 0, "forced": False, "agent_gone": True, "tools_gone": True}), \
            contextlib.redirect_stdout(out):
        S = asyncio.run(mod.run_case(client, {}, target, "01", klass, 0))
    return {"pass": S["pass"], "fails": S["fails"], "turns": len(calls["created"]),
            "swap": calls["swap"], "forced": calls["forced"], "neg": S.get("neg"),
            "turn": S.get("turn") or {}, "printed": out.getvalue()}


def main() -> int:
    mod = _load_probe()
    menu = json.loads((REPO / "model_options.json").read_text(encoding="utf-8"))
    api = [e["value"] for e in menu["api_models"]]
    local = [e["value"] for e in menu["local_models"]]

    # ---- the finding itself --------------------------------------------------
    select = getattr(mod, "select_cases", None)
    if select is None:
        fixed = [c[0] for c in getattr(mod, "CASES", [])]
        stale = [h for h in fixed if h not in api and h not in local]
        never = [h for h in api if h not in fixed]
        check("S0 the probe takes its targets from the menu (select_cases), not a "
              "list written into it", False,
              f"a fixed list of {len(fixed)} handles; not on the menu any more: {stale}; "
              f"paid rows on the menu it never exercises: {len(never)} of {len(api)} "
              f"(e.g. {never[:4]})")
        print(f"\nRESULT: 0/{len(results)} checks passed")
        return 1
    check("S0 the probe takes its targets from the menu (select_cases), not a list "
          "written into it", not hasattr(mod, "CASES"),
          "a fixed CASES list is still in the module" if hasattr(mod, "CASES") else "")

    # ---- S. the selection ----------------------------------------------------
    cases = select()
    handles = [c[0] for c in cases]
    check("S1 by default: every paid (api_models) row of the real menu, once, in "
          "menu order — and nothing else",
          handles == api and len(set(handles)) == len(handles) and len(api) >= 1,
          f"{len(handles)} selected, {len(api)} on the menu; "
          f"missing={[h for h in api if h not in handles][:3]} "
          f"extra={[h for h in handles if h not in api][:3]}")
    classes = {c[0]: c[2] for c in cases}
    adaptive_on_menu = sorted(h for h in api if model_swap.is_adaptive_only(h))
    check("S2 each row is classed by model_swap's own rule: 'adaptive' exactly for "
          "the adaptive-only handles on the menu, 'budget' for every other paid row",
          sorted(h for h, k in classes.items() if k == "adaptive") == adaptive_on_menu
          and all(k == "budget" for h, k in classes.items() if h not in adaptive_on_menu)
          and len(adaptive_on_menu) >= 1,
          f"adaptive={sorted(h for h, k in classes.items() if k == 'adaptive')} "
          f"others={sorted(set(classes.values()))}")
    names = [f"hearth-probe-sg-{c[1]}" for c in cases]
    name_re = mod.provisioner.PROBE_NAME_RE
    check("S3 each case gets its own bland disposable name (hearth-probe-sg-<nn>), "
          "legal for the provisioner",
          len(set(names)) == len(names) and all(name_re.match(n) for n in names)
          and all(re.fullmatch(r"[0-9]{2,}", c[1]) for c in cases),
          f"{names[:3]} …")
    check("S4 every OpenRouter row on the menu is among them (the rows whose "
          "reasoning budget travels as an explicit number)",
          all(h in handles for h in api if h.startswith("openrouter/"))
          and any(h.startswith("openrouter/") for h in api),
          f"{sum(1 for h in handles if h.startswith('openrouter/'))} openrouter rows selected")

    adaptive = sorted(model_swap.ADAPTIVE_ONLY_HANDLES)[0]
    with tempfile.TemporaryDirectory() as td:
        tdp = Path(td)
        synthetic = _menu(tdp, api=[adaptive, "openrouter/unit/alpha", "openai/unit-beta"],
                          local=["ollama/unit-gamma", "openai-proxy/unit-delta"])
        got = select(path=synthetic)
        check("S5 a synthetic menu: its three paid rows, in order, classed adaptive / "
              "budget / budget; its local rows are not selected by default",
              got == [(adaptive, "01", "adaptive"),
                      ("openrouter/unit/alpha", "02", "budget"),
                      ("openai/unit-beta", "03", "budget")], f"{got}")
        got = select(["ollama/unit-gamma", "openai/unit-beta", adaptive,
                      "openai/unit-beta"], path=synthetic)
        check("S6 --handles: exactly the named rows, in the order given, a repeat "
              "taken once; a local menu row is a 'local' control",
              got == [("ollama/unit-gamma", "01", "local"),
                      ("openai/unit-beta", "02", "budget"),
                      (adaptive, "03", "adaptive")], f"{got}")
        refused = {}
        for label, hs in (("off the menu", ["openai/unit-beta", "openrouter/unit/not-there"]),
                          ("nothing named", []), ("only blanks", ["", "  "])):
            try:
                refused[label] = f"selected {select(hs, path=synthetic)}"
            except mod.SelectionError as e:
                refused[label] = f"refused: {e}"
        check("S7 --handles naming a row that is not on the menu, or naming nothing, "
              "is refused — and the refusal names the unknown handle",
              all(v.startswith("refused") for v in refused.values())
              and "openrouter/unit/not-there" in refused["off the menu"]
              and "openai/unit-beta" not in refused["off the menu"],
              f"{refused}")
        broken = {}
        (tdp / "not-json.json").write_text("{not json", encoding="utf-8")
        (tdp / "list.json").write_text("[]", encoding="utf-8")
        for label, p in (("missing", tdp / "absent.json"), ("not JSON", tdp / "not-json.json"),
                         ("not a mapping", tdp / "list.json"),
                         ("no paid rows", _menu(tdp, [], ["ollama/unit-gamma"], "empty.json"))):
            try:
                broken[label] = f"selected {select(path=p)}"
            except mod.SelectionError as e:
                broken[label] = f"refused: {e}"
        check("S8 a menu that cannot be read, or names no paid row, is refused — "
              "never a run of zero cases that would 'pass'",
              all(v.startswith("refused") for v in broken.values()), f"{broken}")
        malformed = tdp / "malformed.json"
        malformed.write_text(json.dumps({
            "api_models": [{"value": "openai/unit-beta"}, {"label": "no value"}, "text",
                           {"value": 7}, {"value": "openai/unit-beta"}, {"value": ""}],
            "local_models": "not a list"}), encoding="utf-8")
        got = select(path=malformed)
        check("S9 rows without a usable handle are skipped and a repeated row is "
              "taken once",
              got == [("openai/unit-beta", "01", "budget")], f"{got}")

    # ---- L. --list and the refusals, through main() ----------------------------
    def _listed(text: str) -> list:
        """(disposable name, class, handle) per case line of a --list."""
        rows = []
        for ln in text.splitlines():
            parts = ln.split()
            if len(parts) >= 3 and parts[0].startswith("hearth-probe-sg-"):
                rows.append((parts[0], parts[1], parts[-1]))
        return rows

    rc, out, err = _run_main(mod, ["--list"])
    check("L1 --list: exit 0, one line per case — its disposable, its class and "
          "its handle — and no live collaborator is touched",
          rc == 0 and _listed(out) == [(f"hearth-probe-sg-{s}", k, h)
                                       for h, s, k in cases],
          f"rc={rc} lines={len(_listed(out))}/{len(cases)} err={err[:120]!r}")
    neg = mod.NEG_CONTROL_HANDLE
    pick = [h for h in api if h != neg][:2]
    rc_with, out_with, _ = _run_main(mod, ["--list", "--handles", ",".join([neg] + pick[:1])])
    rc_without, out_without, _ = _run_main(mod, ["--list", "--handles", ",".join(pick)])
    check("L2 --list --handles: only the named rows, in the order given; the "
          "negative control is announced only when its own handle is among them",
          rc_with == 0 and rc_without == 0 and neg in api
          and [r[2] for r in _listed(out_with)] == [neg] + pick[:1]
          and [r[2] for r in _listed(out_without)] == pick
          and "negative control" in out_with.lower()
          and "negative control" not in out_without.lower(),
          f"rc={rc_with}/{rc_without} with={_listed(out_with)} "
          f"without={_listed(out_without)}")
    rc, out, err = _run_main(mod, ["--handles", "openrouter/unit/not-there"])
    check("L3 a real run asked for a handle that is not on the menu stops with exit "
          "2 before Letta, the env file or a subprocess is touched",
          rc == 2 and "openrouter/unit/not-there" in (out + err),
          f"rc={rc} said={(out + err)[:160]!r}")

    # ---- V. the verdict of one case -----------------------------------------
    budget_row = next(h for h in api if not model_swap.is_adaptive_only(h))
    other_adaptive = (adaptive if adaptive != neg
                      else sorted(model_swap.ADAPTIVE_ONLY_HANDLES)[1])
    printed: list[str] = []

    def case(klass, target, after_mrt, turns=None):
        v = _run_case(mod, klass, target, after_mrt, turns=turns)
        printed.append(v["printed"] + " ".join(v["fails"]))
        return v

    def only_the_turn(v) -> bool:
        """A FAIL whose ONLY reason is the turn after the swap."""
        return (v["pass"] is False and len(v["fails"]) == 1
                and "turn not clean" in v["fails"][0])

    v = case("budget", budget_row, 1024)
    check("V1 a paid 'budget' row: the swap arms a reasoning budget AND the turn "
          "after it is taken — a reply and the run's own completed stop pass",
          v["pass"] is True and v["turns"] == 1 and v["swap"] == [budget_row]
          and v["turn"].get("completed") is True,
          f"pass={v['pass']} fails={v['fails']} turns={v['turns']} "
          f"completed={v['turn'].get('completed')}")
    v = case("budget", budget_row, 1024, turns=[[_ping(), _Refused("refused")]])
    check("V2 … and a turn the provider refuses with an HTTP error (the SDK raises "
          "it) FAILS the case, naming the error's type and status only",
          only_the_turn(v) and v["turns"] == 1 and "_Refused/400" in v["fails"][0],
          f"pass={v['pass']} fails={v['fails']} turns={v['turns']}")
    v = case("budget", budget_row, 0)
    check("V3 … and a budget left at 0 on a non-adaptive row still fails (the guard "
          "over-fired)",
          v["pass"] is False and any("over-fired" in f.lower() for f in v["fails"]),
          f"pass={v['pass']} fails={v['fails']}")
    v_ok = case("adaptive", other_adaptive, 0)
    v_bad = case("adaptive", other_adaptive, 1024)
    check("V4 an adaptive-only row: budget 0 and a clean turn pass; an armed budget "
          "fails",
          v_ok["pass"] is True and v_ok["turns"] == 1 and v_bad["pass"] is False,
          f"ok={v_ok['pass']}/{v_ok['fails']} bad={v_bad['pass']}/{v_bad['fails']}")
    v = case("local", local[0], 1024, turns=[])
    check("V5 a local control row is never given a turn (no model is loaded); its "
          "budget is still checked",
          v["pass"] is True and v["turns"] == 0,
          f"pass={v['pass']} fails={v['fails']} turns={v['turns']}")
    v_neg = case("adaptive", neg, 0, turns=[_clean(), [_ping(), _Refused("refused")]])
    v_other = case("adaptive", other_adaptive, 0)
    check("V6 the negative control (a forced budget, then a turn) runs on its own "
          "handle only, and a refusal there is the hazard confirmed — never a "
          "failure of the case",
          v_neg["pass"] is True and v_neg["forced"] == [1024] and v_neg["turns"] == 2
          and (v_neg["neg"] or {}).get("confirmed") is True
          and v_other["forced"] == [] and v_other["turns"] == 1 and v_other["neg"] is None,
          f"neg: pass={v_neg['pass']} forced={v_neg['forced']} turns={v_neg['turns']} "
          f"neg={v_neg['neg']}; other: forced={v_other['forced']} turns={v_other['turns']}")

    # The independent review of 2026-10-09 (finding 1): Letta also reports a
    # failed run IN BAND — an `error_message` event the SDK yields and the
    # dispatcher redacts — and a stream can simply end. Neither raises, so a
    # verdict that asked only "was an error raised?" passed them, with no
    # reply at all. Each shape below is one real SDK stream through the real
    # dispatcher and the probe's own streamed_turn, judged by run_case.
    shapes = {
        "an in-band error and nothing else": [_ping(), _inband_error()],
        "a partial reply, then an in-band error": [_ping(), _say("o"), _inband_error()],
        "an in-band error, then a failed stop": [_ping(), _inband_error(), _stop("error")],
        "a reply, an in-band error, then end_turn": [_say("ok"), _inband_error(),
                                                     _stop("end_turn")],
        "an empty stream": [],
        "pings only": [_ping(), _ping()],
        "a reply but no stop (the stream just ends)": [_ping(), _say("ok")],
        "a reply, then a stop that is not a completed run": [_say("ok"), _stop("llm_api_error")],
        "a cancelled run": [_say("ok"), _stop("cancelled")],
        "a stop value this code does not know": [_say("ok"), _stop("something_new")],
        "a stop whose value is free text": [_say("ok"), _stop("Free text " + ERR_TEXT)],
        "a failed stop, then a later end_turn": [_say("ok"), _stop("error"), _stop("end_turn")],
        "a completed stop but no reply": [_ping(), _stop("end_turn"), _usage()],
        "a completed stop and a reply of only whitespace": [_say("  \n"), _stop("end_turn")],
    }
    said_nothing = {"a completed stop but no reply",
                    "a completed stop and a reply of only whitespace"}
    wrong = {}
    for label, script in shapes.items():
        # The two "said nothing" shapes are streams that themselves completed;
        # every other one must also read "not completed".
        stream_completed = label in said_nothing
        for klass, target, mrt in (("budget", budget_row, 1024),
                                   ("adaptive", other_adaptive, 0)):
            v = case(klass, target, mrt, turns=[script])
            if not (only_the_turn(v) and v["turns"] == 1
                    and (v["turn"].get("completed") is True) == stream_completed):
                wrong[f"{label} [{klass}]"] = (v["pass"], v["fails"])
    check("V7 a turn that did not really answer FAILS the case, on a 'budget' row "
          "and an 'adaptive' one alike — an in-band error (alone, after a partial "
          "reply, before a failed stop, or before end_turn), an empty or ping-only "
          "stream, a reply with no stop, a stop that is not a completed run (failed, "
          "cancelled, unknown, free text, or failed-then-end_turn), a completed stop "
          "with no reply or only whitespace",
          not wrong, f"{len(wrong)} of {2 * len(shapes)} wrongly judged: {wrong}")
    labels = {}
    for label, key in (("in-band", "an in-band error and nothing else"),
                       ("in-band then end_turn", "a reply, an in-band error, then end_turn"),
                       ("empty", "an empty stream"),
                       ("truncated", "a reply but no stop (the stream just ends)"),
                       ("failed stop", "a reply, then a stop that is not a completed run"),
                       ("latched", "a failed stop, then a later end_turn"),
                       ("free text", "a stop whose value is free text"),
                       ("no reply", "a completed stop but no reply"),
                       ("whitespace", "a completed stop and a reply of only whitespace")):
        v = case("budget", budget_row, 1024, turns=[shapes[key]])
        labels[label] = (v["fails"][0].split(": ", 1)[1].split(" (", 1)[0]
                         if v["fails"] else "PASS")
    check("V8 each says why, in one fixed technical label — never the provider's "
          "words",
          labels == {"in-band": "StreamErrorEvent",
                     "in-band then end_turn": "StreamErrorEvent",
                     "empty": "NoStopEvent", "truncated": "NoStopEvent",
                     "failed stop": "StopNotCompleted:llm_api_error",
                     "latched": "StopNotCompleted:error,end_turn",
                     "free text": "StopNotCompleted:other",
                     "no reply": "EmptyReply", "whitespace": "EmptyReply"},
          f"{labels}")
    v = case("budget", budget_row, 1024, turns=[
        [_ping(), NS(message_type="a_brand_new_event", id=None, payload=ERR_TEXT),
         _say("ok"), _stop("end_turn"), _usage()]])
    check("V9 an event type this code does not know is not an error by itself (only "
          "Letta's error_message is): the reply and its completed stop still pass",
          v["pass"] is True and v["turn"].get("completed") is True,
          f"pass={v['pass']} fails={v['fails']}")
    v_inband = case("adaptive", neg, 0, turns=[_clean(), [_ping(), _inband_error()]])
    v_calm = case("adaptive", neg, 0, turns=[_clean(), _clean()])
    v_vague = case("adaptive", neg, 0, turns=[_clean(), [_ping(), _say("ok")]])
    refusal = getattr(mod, "is_refusal", lambda p: None)
    kinds = {p: refusal(p) for p in (
        "_Refused/400", "StreamErrorEvent", "StopNotCompleted:llm_api_error",
        "NoStopEvent", "EmptyReply", "TurnBudgetExceeded/None", None)}
    check("V10 the negative control reads an IN-BAND refusal as the hazard confirmed "
          "too; a clean forced turn as not reproduced; a stream that just ends (or "
          "a turn that ran out of time, or said nothing) as inconclusive — and none "
          "of them fails the case",
          v_inband["pass"] and v_calm["pass"] and v_vague["pass"]
          and (v_inband["neg"] or {}).get("confirmed") is True
          and (v_calm["neg"] or {}).get("confirmed") is False
          and (v_calm["neg"] or {}).get("problem") is None
          and (v_vague["neg"] or {}).get("confirmed") is False
          and (v_vague["neg"] or {}).get("problem") == "NoStopEvent"
          and kinds == {"_Refused/400": True, "StreamErrorEvent": True,
                        "StopNotCompleted:llm_api_error": True, "NoStopEvent": False,
                        "EmptyReply": False, "TurnBudgetExceeded/None": False,
                        None: False},
          f"in-band={v_inband['neg']} calm={v_calm['neg']} vague={v_vague['neg']} "
          f"kinds={kinds}")
    leaked = [s for s in (ERR_TEXT, RUN_ID, AGENT) if any(s in p for p in printed)]
    check("V11 nothing printed or reported carries the provider's error text, a run "
          "id or the agent id",
          not leaked and len(printed) >= 30, f"leaked={leaked} runs={len(printed)}")

    passed = sum(1 for _, ok, _ in results if ok)
    print("\n" + "=" * 60)
    print(f"RESULT: {passed}/{len(results)} checks passed")
    print("=" * 60)
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
