#!/usr/bin/env python3
"""Probe — per-model context-window overrides (M2, 2026-10-08).

Hermetic (no Letta, no network, no /mnt/vault writes): manage_router built
over a stub client with an injected lock + lease and a temp beings root; the
CONTEXT routes run their REAL validation (_context_window_verdict) against the
stub's model registry; provisioning runs over a stub that halts right after
the window step.

The finding (RESIDENT_READINESS_REVIEW_2026-10-08 §5, M2): the manifest's
`context_window` override was honored by every swap surface but written by
none — a WBC CONTEXT change was live-only, and the next model swap silently
re-derived the window. And because the key held ONE int, an override chosen
for one model would cap every other model the being ever moved to (110,000
picked for GPT-4o would have held the same being's 256K llama.cpp body at
110,000). The key now also takes a per-model mapping {"<handle>": int}; the
legacy int keeps its every-model meaning byte-for-byte.

R-block — the WBC /model/apply resolves the override for the model it lands on:
  R01 API target with its own entry -> clamp_window is given that entry
  R02 API target with no entry -> clamp_window is given None (derived window)
  R03 local target with its own entry -> local_window_target is given it
  R04 legacy int -> the same int for every model (the pre-change reading)
P-block — provisioning resolves its cfg the same way:
  P01 _clamp_local_window with a mapping cfg -> the local model's entry
  P02 ... with no entry for that model -> the §6 32,768 default
  P03 provision_being on an API model with a mapping cfg -> clamp gets the
      entry for that model
C-block — the WBC CONTEXT apply REMEMBERS the window for the current model:
  C01 a manifest with no override -> context_window {<model>: N};
      window_recorded true
  C02 an existing per-model map keeps the other models' entries
  C03 a legacy all-models int is KEPT as the "*" fallback beside the edited
      model (fix round 1, Codex finding 5): a swap to another model still
      gets the old every-model window
  C04 the manifest write runs while the lock AND the lease are held
  C05 lease busy -> 409; the manifest is byte-unchanged
  C06 manifest write failure -> 200 (the live window stands),
      window_recorded false + a warning that a later swap will not remember it
  C07 the live write does not read back -> nothing is remembered
  C08 the M2 promise end to end: CONTEXT on model A, swap to B (B derives its
      own), swap back to A -> A's remembered window is re-applied
  C09 (fix round 1, Codex finding 1) the model changes between prep and the
      guard -> 409 asking for a fresh plan; no live write, no manifest change
  C10 ... or the reply allowance rises so the request falls under the floor
      -> revalidated under the guard, 409, nothing written
  C06a (fix round 2, Codex confirming pass #2) the identical retry while the
      record still fails -> a 422 refusal (applied false, "already live …
      failed … again"), no Letta write, manifest unchanged — never "now
      remembered"
  C06b (fix round 1, Codex finding 4) after a failed record, the identical
      retry repairs it: record_only, no second Letta write
  C06c (fix round 2) the WBC card's own adapter + renderer under node: the
      not-yet-remembered live change says so; the failed retry takes the
      failure path (preview kept); the repair reads "remembered"
  C11 restart with the live window already changed and the old manifest
      kept -> the identical request records it, no Letta write
  C12 a true no-op (live and remembered match — by entry, legacy int or
      "*") -> the byte-same 400, nothing written
  (fix round 3, Grok LOW 2 — the value remembered is the one a swap back
  re-applies)
  C13 CONTEXT 111,616 on GPT-4o: live 111,616, remembered 111,000 (+ a
      note); the identical request is then the no-op; away and back ->
      111,000, equal to the record
  C14 CONTEXT at the reply floor (18,432): remembered 18,000 (what the
      clamp re-applies); the note names the floor and 19,000
  C15 a llama.cpp body: 200,500 is remembered as 200,000
  C16 (fix round 4, Codex confirm 3 finding 1) the llama.cpp minimum: with a
      1,024 reply allowance CONTEXT takes 4,096, which comes back as 4,000
      but whose rounded 4,000 would mean "no change" — 4,096 is remembered,
      and away and back lands 4,000, never the raw 262,144
  C17 (fix round 4, Codex confirm 3 finding 3) GPT-4o with a TUNED 4,096
      reply allowance: CONTEXT 8,192 holds live, but a switch back restores
      the 16,384 allowance and lands 18,000 — remembered as 18,000, the note
      names the allowance, and away and back = the record
  C18 (fix round 6, Grok post-landing finding 1) an Ollama body whose
      registry default (40,960) is under its maximum (128,000): CONTEXT
      65,536 holds live, but a switch back starts at the default and only
      lowers it — remembered as 40,960, the note names both, the repeat is
      the no-op, away and back = 40,960
D-block — the CONTEXT dry-run tells the truth before the gate:
  D01 API model, window + reply allowance over the model max (GPT-4o at
      118,000) -> a warning naming the numbers
  D02 the same model at 110,000 -> no overrun warning
  D03 a local model -> no overrun warning
  D04 the swap note says the window is remembered for this model (the old
      "a model swap may reset" claim is gone)
  D05 (fix round 1) live already at the target but not remembered ->
      eligible + record_only + a note; remembered too -> the no-op blocks
  D06 (fix round 3, Grok LOW 2) GPT-4o at 111,616: the dry-run names the
      111,000 that will be remembered

Run:  .venv/bin/python probes/probe_window_override_units.py
"""

from __future__ import annotations

import contextlib
import io
import json
import shutil
import subprocess
import sys
import tempfile
import types
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO))

import being_config  # noqa: E402
import manage_router  # noqa: E402
import model_swap  # noqa: E402
import provisioner  # noqa: E402
import yaml  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

BEING = "window-check"
AGENT_ID = "agent-SECRET-DO-NOT-LEAK-WINDOWS"
GPT4O = "openai/gpt-4o-2024-11-20"
OTHER_API = "anthropic/claude-sonnet-4-6"
LOCAL = "ollama/mistral-small:24b"
LCPP = "openai-proxy/qwen3.5-27b"
# An Ollama body whose registry DEFAULT (the row's context_window — the window
# a switch onto it starts at) is under its maximum: model_swap's I9 row (fix
# round 6, Grok post-landing finding 1).
OLLAMA_Q = "ollama/qwen3:32b"
API = {GPT4O, OTHER_API}
REGISTRY = {GPT4O: 128_000, OTHER_API: 1_000_000, LOCAL: 32_768,
            LCPP: 262_144, OLLAMA_Q: 128_000}
DEFAULTS = {OLLAMA_Q: 40_960}       # a row's context_window when not its max


def _fixture_menu() -> Path:
    """A model_options.json naming exactly this fixture's handles, for
    model_swap's settlement step (it reads the menu file itself). The fixture
    keeps its own Ollama rows, so trimming the real menu (2026-10-24: every
    Ollama chat row left it) does not change what these cases test."""
    path = Path(tempfile.mkdtemp(prefix="hearth-cw-menu-")) / "model_options.json"
    path.write_text(json.dumps({
        "api_models": [{"value": h} for h in sorted(API)],
        "local_models": [{"value": h} for h in sorted(set(REGISTRY) - API)],
    }), encoding="utf-8")
    return path


FIXTURE_MENU = _fixture_menu()

_results: list[tuple[str, bool, str]] = []
_LEAK: list[str] = []


def _record(case: str, ok: bool, detail: str = "") -> None:
    _results.append((case, ok, detail))
    line = f"  [{'PASS' if ok else 'FAIL'}] {case}"
    if detail and not ok:
        line += f" — {detail}"
    print(line)


# ── the two real guards, observable ─────────────────────────────────────────
class FakeLock:
    def __init__(self):
        self._locked = False

    def locked(self) -> bool:
        return self._locked

    # Since integration review I1 the guard acquires the lock and hands it to
    # one owned job, which releases it when the job ends.
    async def acquire(self):
        self._locked = True
        return True

    def release(self) -> None:
        self._locked = False

    async def __aenter__(self):
        self._locked = True
        return self

    async def __aexit__(self, *exc):
        self._locked = False
        return False


class FakeLeaseBusy(Exception):
    pass


class FakeLease:
    def __init__(self, busy: bool = False):
        self.busy = busy
        self.held = False
        self.LeaseBusy = FakeLeaseBusy

    def lease_busy(self, name: str) -> bool:
        return self.busy

    @contextmanager
    def turn_lease(self, name, holder, *, blocking=False, **kw):
        self.held = True
        try:
            yield
        finally:
            self.held = False


# ── a stateful Letta stub: one agent, a model registry ─────────────────────
class _LLM:
    def __init__(self, handle: str, cw: int, max_tokens: int = 16_384):
        self.handle = handle
        self.model = handle
        self.context_window = cw
        self.max_tokens = max_tokens
        self.temperature = 0.7
        self.max_reasoning_tokens = 1024
        self.enable_reasoner = False
        self.reasoning_effort = None
        self.put_inner_thoughts_in_kwargs = False
        self.parallel_tool_calls = False

    def model_dump(self):
        return {k: getattr(self, k) for k in (
            "handle", "model", "context_window", "max_tokens", "temperature",
            "max_reasoning_tokens", "enable_reasoner", "reasoning_effort",
            "put_inner_thoughts_in_kwargs", "parallel_tool_calls")}


class _Emb:
    def model_dump(self, mode=None):
        return {"model": "emb-stub"}


class StubClient:
    def __init__(self, handle: str = GPT4O, cw: int = 96_000,
                 ignore_writes: bool = False):
        self.llm = _LLM(handle, cw)
        self.ignore_writes = ignore_writes
        self.writes: list[dict] = []
        outer = self

        class _Agents:
            def retrieve(self, agent_id=None):
                return types.SimpleNamespace(llm_config=outer.llm,
                                             embedding_config=_Emb())

            def update(self, agent_id=None, llm_config=None, model=None,
                       **kw):
                outer.writes.append({"model": model, "llm_config": llm_config})
                if outer.ignore_writes:
                    return None
                if model is not None:
                    outer.llm.handle = outer.llm.model = model
                if isinstance(llm_config, dict):
                    for k, v in llm_config.items():
                        setattr(outer.llm, k, v)
                return None

        class _Models:
            def list(self):
                return [types.SimpleNamespace(
                    handle=h, model=h, max_context_window=mx,
                    context_window=DEFAULTS.get(h, mx), max_tokens=16_384)
                    for h, mx in REGISTRY.items()]

        self.agents = _Agents()
        self.models = _Models()


def _write_manifest(beings_root: Path, context_window=None) -> Path:
    beings_root.mkdir(parents=True, exist_ok=True)
    data = {"schema_version": 1, "status": "active", "agent_id": AGENT_ID,
            "name": BEING, "primary_conversation": {"mode": "implicit"}}
    if context_window is not None:
        data["context_window"] = context_window
    p = beings_root / f"{BEING}.yaml"
    p.write_text(yaml.safe_dump(data), encoding="utf-8")
    return p


def _manifest(beings_root: Path) -> dict:
    return yaml.safe_load((beings_root / f"{BEING}.yaml")
                          .read_text(encoding="utf-8")) or {}


@contextmanager
def wbc(beings_root: Path, client: StubClient, *, lease_busy: bool = False,
        extra_patches=()):
    """One manage_router over `client`, with the real lock + lease shapes.
    Yields (TestClient, lock, lease)."""
    lock = FakeLock()
    lease = FakeLease(busy=lease_busy)
    with contextlib.ExitStack() as stack:
        for p in (
            mock.patch.object(being_config, "BEINGS_ROOT", beings_root),
            mock.patch.object(manage_router, "_snapshot_gate",
                              lambda name, kind, supplied, p_root:
                              ("snap-1", None)),
            mock.patch.object(manage_router, "_load_model_allowlist",
                              lambda: set(REGISTRY)),
            mock.patch.object(model_swap, "is_api_model",
                              lambda h: h in API),
            mock.patch.object(model_swap, "_MODEL_OPTIONS_PATH", FIXTURE_MENU),
            *extra_patches,
        ):
            stack.enter_context(p)
        router = manage_router.create_manage_router(
            client=client, get_lock=lambda aid: lock, lease=lease,
            beings_root=beings_root, probes_root=beings_root.parent / "probes",
            backups_root=beings_root.parent / "backups")
        app = FastAPI()
        app.include_router(router, prefix="/api/manage")
        yield TestClient(app), lock, lease


def _context(tc, target: int):
    r = tc.post(f"/api/manage/agents/{BEING}/context-window/apply",
                json={"confirm_name": BEING,
                      "confirm_phrase": f"CONTEXT {BEING}",
                      "context_window": target})
    _LEAK.append(r.text)
    return r


def _model(tc, model: str):
    r = tc.post(f"/api/manage/agents/{BEING}/model/apply",
                json={"confirm_name": BEING,
                      "confirm_phrase": f"MODEL {BEING}", "model": model})
    _LEAK.append(r.text)
    return r


# ── the WBC card's own JavaScript, driven under node (fix round 2) ──────────
WBC_PAGE = REPO / "being-manager.html"


def _js_block(src: str, marker: str) -> str:
    """One function's source from the page: `marker` to its closing brace
    (brace-balanced — these functions hold no string with a lone brace), plus
    a trailing ';' for an arrow-function const."""
    i = src.index(marker)
    j = src.index("{", i)
    depth = 0
    for k in range(j, len(src)):
        if src[k] == "{":
            depth += 1
        elif src[k] == "}":
            depth -= 1
            if depth == 0:
                end = k + 1 + (src[k + 1:k + 2] == ";")
                return src[i:end]
    raise ValueError(f"unbalanced function: {marker}")


_CW_UI_HARNESS = r"""
function mk(tag) {
  var n = { tag: tag, className: '', textContent: '', style: {}, children: [] };
  n.appendChild = function (c) { n.children.push(c); return c; };
  Object.defineProperty(n, 'innerHTML', {
    set: function () { n.children = []; }, get: function () { return ''; } });
  return n;
}
globalThis.document = { createElement: mk };
const HEARTH_API = '';
/*PAGE*/
function textOf(n) {
  return [n.textContent || ''].concat(n.children.map(textOf)).join(' | ');
}
async function render(resp) {
  globalThis.fetch = async function () {
    return { ok: resp.status >= 200 && resp.status < 300,
             json: async function () { return resp.body; } };
  };
  var res = await runCwApply('window-check', 'CONTEXT window-check', 110000);
  var out = { ok: res.ok, message: res.message || null, head: null, text: null };
  if (res.ok) {
    var host = mk('div');
    showCwApplySuccess(host, res.result);
    out.head = host.children[0].children[0].textContent;
    out.text = textOf(host);
  }
  return out;
}
(async function () {
  var cases = JSON.parse(require('fs').readFileSync(process.argv[2], 'utf8'));
  var out = {};
  for (var k of Object.keys(cases)) out[k] = await render(cases[k]);
  console.log(JSON.stringify(out));
})();
"""


def _render_cw_results(responses: dict):
    """Feed real route responses to the page's runCwApply (its response
    adapter) and, on success, showCwApplySuccess (its result card), under
    node. {case: {ok, message, head, text}}; None when node is absent
    (dev-only here, not a declared dependency — the backend checks still
    run); {"_error": …} when the harness itself fails. Also reports whether
    doCwApply's failure branch keeps the previewed value (the retry path)."""
    page = WBC_PAGE.read_text(encoding="utf-8")
    do_src = _js_block(page, "async function doCwApply(")
    fail_branch = do_src[do_src.rindex("} else {"):]
    keeps_preview = ("fail(res.message)" in fail_branch
                     and "cwReq = null" not in fail_branch)
    node = shutil.which("node")
    if not node:
        return None
    parts = [_js_block(page, m) for m in (
        "const el = (tag, cls, text) =>", "function kvPair(dl, label, value",
        "async function runCwApply(", "function showCwApplySuccess(")]
    work = Path(tempfile.mkdtemp(prefix="hearth-cw-ui-"))
    try:
        cases = {k: {"status": r.status_code, "body": r.json()}
                 for k, r in responses.items()}
        (work / "cases.json").write_text(json.dumps(cases), encoding="utf-8")
        script = work / "cw_ui.js"
        script.write_text(_CW_UI_HARNESS.replace("/*PAGE*/", "\n".join(parts)),
                          encoding="utf-8")
        proc = subprocess.run([node, str(script), str(work / "cases.json")],
                              capture_output=True, text=True, timeout=60)
        if proc.returncode != 0:
            return {"_error": proc.stderr.strip()[-400:]}
        out = json.loads(proc.stdout.strip().splitlines()[-1])
        out["_failure_keeps_preview"] = keeps_preview
        return out
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _fake_swap(client, agent_id, target, **kw):
    """Letta's naked swap: the handle moves, the window resets to the new
    model's registry default (the step a window decision then corrects)."""
    client.llm.handle = client.llm.model = target
    client.llm.context_window = DEFAULTS.get(target,
                                             REGISTRY.get(target, 32_768))
    return {"before": "x", "after": target, "mrt_preserved": True}


# ── R-block ──────────────────────────────────────────────────────────────────
def run_r_block(tmp: Path) -> None:
    clamp_calls: list = []
    local_calls: list = []

    def rec_clamp(client, handle, override=None, current_max_tokens=None):
        clamp_calls.append((handle, override))
        return 99_000

    def rec_local(client, handle, current, override=None):
        local_calls.append((handle, override))
        return None

    patches = (mock.patch.object(model_swap, "two_step_model_swap",
                                 _fake_swap),
               mock.patch.object(model_swap, "clamp_window", rec_clamp),
               mock.patch.object(model_swap, "local_window_target", rec_local),
               mock.patch.object(model_swap, "apply_llamacpp_profile",
                                 lambda c, a: None))

    def drive(manifest_cw, target: str, start: str = LCPP):
        root = tmp / f"r-{len(clamp_calls)}-{len(local_calls)}-{target[:6]}"
        _write_manifest(root, manifest_cw)
        cl = StubClient(handle=start, cw=249_000)
        with wbc(root, cl, extra_patches=patches) as (tc, _l, _le):
            return _model(tc, target)

    per = {GPT4O: 110_000, LOCAL: 24_000}
    r = drive(per, GPT4O)
    _record("R01 API target with its own entry -> clamp gets 110,000",
            r.status_code == 200 and clamp_calls[-1:] == [(GPT4O, 110_000)],
            f"{r.status_code} {r.text[:120]} calls={clamp_calls}")
    r = drive(per, OTHER_API)
    _record("R02 API target with no entry -> clamp gets None (derived)",
            r.status_code == 200 and clamp_calls[-1:] == [(OTHER_API, None)],
            f"{r.status_code} calls={clamp_calls}")
    r = drive(per, LOCAL)
    _record("R03 local target with its own entry -> local_window_target "
            "gets 24,000",
            r.status_code == 200 and local_calls[-1:] == [(LOCAL, 24_000)],
            f"{r.status_code} calls={local_calls}")
    r1 = drive(62_000, GPT4O)
    r2 = drive(62_000, LOCAL)
    _record("R04 legacy int -> the same 62,000 for every model (unchanged)",
            r1.status_code == 200 and r2.status_code == 200
            and clamp_calls[-1] == (GPT4O, 62_000)
            and local_calls[-1] == (LOCAL, 62_000),
            f"clamp={clamp_calls[-1:]} local={local_calls[-1:]}")


# ── P-block ──────────────────────────────────────────────────────────────────
class _ProvClient:
    """Records every context_window write; blocks.create returns no id, so
    provision_being stops (and rolls back) right AFTER the window step."""
    def __init__(self, handle: str, cw: int):
        self.updates: list[int] = []
        self.llm = _LLM(handle, cw, max_tokens=4096)
        outer = self
        self.agents = types.SimpleNamespace(
            create=lambda **k: types.SimpleNamespace(id="agent-x"),
            retrieve=lambda agent_id=None: types.SimpleNamespace(
                llm_config=outer.llm),
            update=self._update,
            delete=lambda agent_id=None, **k: None,
            list=lambda name=None, **k: [],
            blocks=types.SimpleNamespace(attach=lambda *a, **k: None,
                                         list=lambda **k: []),
        )
        self.blocks = types.SimpleNamespace(
            create=lambda **k: types.SimpleNamespace(id=None),
            delete=lambda *a, **k: None)
        self.models = types.SimpleNamespace(list=lambda: [])

    def _update(self, agent_id=None, llm_config=None, model=None, **k):
        if llm_config and "context_window" in llm_config:
            if llm_config["context_window"] != self.llm.context_window:
                self.updates.append(llm_config["context_window"])
            self.llm.context_window = llm_config["context_window"]


def run_p_block(tmp: Path) -> None:
    res = provisioner.ProvisionResult(status="ok", name="x", kind="being")
    c1 = _ProvClient(LOCAL, 128_000)
    provisioner._clamp_local_window(
        c1, "agent-x", {"model": LOCAL,
                        "context_window": {LOCAL: 24_000, GPT4O: 110_000}},
        res)
    _record("P01 _clamp_local_window: mapping cfg -> the local model's "
            "24,000", c1.updates == [24_000], f"updates={c1.updates}")
    c2 = _ProvClient(LOCAL, 128_000)
    provisioner._clamp_local_window(
        c2, "agent-x", {"model": LOCAL, "context_window": {GPT4O: 110_000}},
        res)
    _record("P02 ... no entry for that model -> the 32,768 default",
            c2.updates == [32_768], f"updates={c2.updates}")

    seen: list = []

    def rec_clamp(client, handle, override=None, current_max_tokens=None):
        seen.append((handle, override))
        return 110_000

    lock_root = tmp / "prov-beings"
    lock_root.mkdir(parents=True, exist_ok=True)
    c3 = _ProvClient(GPT4O, 128_000)
    with mock.patch.object(provisioner, "BEINGS_ROOT", lock_root), \
            mock.patch.object(model_swap, "clamp_window", rec_clamp), \
            mock.patch.object(model_swap, "is_api_model",
                              lambda h: h in API), \
            contextlib.redirect_stdout(io.StringIO()), \
            contextlib.redirect_stderr(io.StringIO()):
        provisioner.provision_being(
            c3, {"name": "window-prov", "model": GPT4O,
                 "context_window": {GPT4O: 110_000, LCPP: 200_000}})
    _record("P03 provision_being (API) with a mapping cfg -> clamp gets "
            "GPT-4o's 110,000",
            seen[:1] == [(GPT4O, 110_000)], f"seen={seen}")


# ── C-block ──────────────────────────────────────────────────────────────────
def run_c_block(tmp: Path) -> None:
    # C01 — no override yet -> {model: N}, recorded.
    root = tmp / "c01"
    _write_manifest(root)
    cl = StubClient(GPT4O, 96_000)
    with wbc(root, cl) as (tc, lock, lease):
        r = _context(tc, 110_000)
    j = r.json() if r.status_code == 200 else {}
    m = _manifest(root)
    _record("C01 no override -> context_window {gpt-4o: 110000}; "
            "window_recorded true",
            r.status_code == 200 and cl.llm.context_window == 110_000
            and m.get("context_window") == {GPT4O: 110_000}
            and j.get("window_recorded") is True,
            f"{r.status_code} body={r.text[:160]} manifest_cw="
            f"{m.get('context_window')!r}")

    # C02 — an existing map keeps the other models' entries.
    root = tmp / "c02"
    _write_manifest(root, {LCPP: 200_000})
    cl = StubClient(GPT4O, 96_000)
    with wbc(root, cl) as (tc, lock, lease):
        r = _context(tc, 110_000)
    m = _manifest(root)
    _record("C02 an existing per-model map keeps the other entries",
            r.status_code == 200
            and m.get("context_window") == {LCPP: 200_000, GPT4O: 110_000},
            f"manifest_cw={m.get('context_window')!r}")

    # C03 — a legacy all-models int is KEPT as the "*" fallback (fix round 1,
    # Codex finding 5): editing GPT-4o must not change any other model's
    # window. After the edit, a swap to another model still gets 62,000.
    root = tmp / "c03"
    _write_manifest(root, 62_000)
    cl = StubClient(GPT4O, 96_000)
    with wbc(root, cl, extra_patches=(
            mock.patch.object(model_swap, "two_step_model_swap", _fake_swap),
            mock.patch.object(model_swap, "apply_llamacpp_profile",
                              lambda c, a: None))) as (tc, lock, lease):
        r = _context(tc, 110_000)
        m = _manifest(root)
        r2 = _model(tc, LCPP)
        on_other = cl.llm.context_window
    j = r.json() if r.status_code == 200 else {}
    _record("C03 legacy all-models int kept as the '*' fallback beside the "
            "edited model; another model's window stays 62,000",
            r.status_code == 200
            and m.get("context_window") == {"*": 62_000, GPT4O: 110_000}
            and not j.get("warning")
            and r2.status_code == 200 and on_other == 62_000,
            f"manifest_cw={m.get('context_window')!r} "
            f"warning={j.get('warning')!r} other={r2.status_code}/{on_other}")

    # C04 — the manifest write runs under the lock AND the lease.
    root = tmp / "c04"
    _write_manifest(root)
    cl = StubClient(GPT4O, 96_000)
    seen: dict = {}
    real_mutate = being_config.mutate_manifest
    holder: dict = {}

    def watched(name, fn, *, root=None):
        seen["lock"] = holder["lock"].locked()
        seen["lease"] = holder["lease"].held
        return real_mutate(name, fn, root=root)

    with wbc(root, cl, extra_patches=(mock.patch.object(
            being_config, "mutate_manifest", watched),)) as (tc, lock, lease):
        holder.update(lock=lock, lease=lease)
        r = _context(tc, 110_000)
    _record("C04 the manifest write runs while the lock AND the lease are "
            "held",
            r.status_code == 200 and seen == {"lock": True, "lease": True},
            f"{r.status_code} seen={seen}")

    # C05 — lease busy -> 409, manifest byte-unchanged.
    root = tmp / "c05"
    p = _write_manifest(root, {LCPP: 200_000})
    before = p.read_bytes()
    cl = StubClient(GPT4O, 96_000)
    with wbc(root, cl, lease_busy=True) as (tc, lock, lease):
        r = _context(tc, 110_000)
    _record("C05 lease busy -> 409, manifest byte-unchanged, window "
            "unchanged",
            r.status_code == 409 and p.read_bytes() == before
            and cl.llm.context_window == 96_000,
            f"{r.status_code} cw={cl.llm.context_window}")

    # C06 — the manifest write fails: the live window stands, said plainly.
    # Then (fix round 1, Codex finding 4) the failure clears and the Steward
    # repeats the IDENTICAL request: it repairs the record — no second Letta
    # write — instead of refusing it as a no-op.
    root = tmp / "c06"
    _write_manifest(root)
    cl = StubClient(GPT4O, 96_000)
    real_mutate = being_config.mutate_manifest
    fail = {"on": True}

    def flaky(name, fn, *, root=None):
        if fail["on"]:
            raise OSError("read-only file system")
        return real_mutate(name, fn, root=root)

    with wbc(root, cl, extra_patches=(mock.patch.object(
            being_config, "mutate_manifest", flaky),)) as (tc, lock, lease):
        r = _context(tc, 110_000)
        writes_after_first = len(cl.writes)
        manifest_before_fail = (root / f"{BEING}.yaml").read_bytes()
        # Fix round 2 (Codex confirming pass #2): the identical retry while
        # the failure PERSISTS — the record is the whole operation, so it
        # must not announce success.
        r_fail = _context(tc, 110_000)
        writes_after_fail = len(cl.writes)
        manifest_after_fail = (root / f"{BEING}.yaml").read_bytes()
        fail["on"] = False
        r_retry = _context(tc, 110_000)
    j = r.json() if r.status_code == 200 else {}
    _record("C06 manifest write failure -> 200, live window stands, "
            "window_recorded false + a warning",
            r.status_code == 200 and cl.llm.context_window == 110_000
            and j.get("window_recorded") is False
            and "remember" in str(j.get("warning", "")),
            f"{r.status_code} body={r.text[:200]}")
    jf = r_fail.json()
    _record("C06a the identical retry while the failure persists -> a "
            "refusal, not a success: applied false, record_only, "
            "window_recorded false, says the window is live but remembering "
            "failed and to send the same value again; no Letta write, "
            "manifest unchanged",
            r_fail.status_code == 422 and jf.get("applied") is False
            and jf.get("record_only") is True
            and jf.get("window_recorded") is False
            and "already live" in str(jf.get("detail", ""))
            and "failed" in str(jf.get("detail", ""))
            and "again" in str(jf.get("detail", ""))
            and "now remembered" not in r_fail.text
            and writes_after_fail == writes_after_first
            and manifest_after_fail == manifest_before_fail,
            f"{r_fail.status_code} {r_fail.text[:240]} writes="
            f"{writes_after_first}->{writes_after_fail}")
    jr = r_retry.json() if r_retry.status_code == 200 else {}
    m = _manifest(root)
    _record("C06b the identical retry after the failure clears repairs the "
            "record: 200, record_only, no second Letta write",
            r_retry.status_code == 200 and jr.get("record_only") is True
            and jr.get("window_recorded") is True
            and "now remembered" in str(jr.get("message", ""))
            and len(cl.writes) == writes_after_first
            and m.get("context_window") == {GPT4O: 110_000},
            f"{r_retry.status_code} {r_retry.text[:200]} writes="
            f"{writes_after_first}->{len(cl.writes)} "
            f"cw={m.get('context_window')!r}")

    # C06c — what the WBC card renders for those three answers, through the
    # page's OWN response adapter and result renderer (runCwApply,
    # showCwApplySuccess, el, kvPair) under node.
    ui = _render_cw_results({"first": r, "failed_retry": r_fail,
                             "retry": r_retry})
    if ui is None:
        print("  SKIP  C06c the card's rendering — no `node` on PATH "
              "(dev-only; the backend checks above still ran)")
    elif "_error" in ui:
        _record("C06c the card's rendering harness ran", False, ui["_error"])
    else:
        u1, uf, ur = ui["first"], ui["failed_retry"], ui["retry"]
        _record("C06c the card: a live change not yet remembered says so in "
                "its heading; the failed record-only retry takes the failure "
                "path (no success card, the refusal's words, the previewed "
                "value kept for the identical retry); the successful retry "
                "reads 'remembered'",
                u1["ok"] is True and "not yet remembered" in (u1["head"] or "")
                and uf["ok"] is False and uf["head"] is None
                and "already live" in (uf["message"] or "")
                and ui["_failure_keeps_preview"] is True
                and ur["ok"] is True
                and "remembered for this model" in (ur["head"] or ""),
                f"first={u1} failed_retry={uf} retry={ur} keeps_preview="
                f"{ui['_failure_keeps_preview']}")

    # C11 — restart: the live window was already changed (the process died
    # before recording), the old manifest kept — absent, or an old value.
    rows = {}
    for label, old in (("absent", None), ("old-value", {GPT4O: 100_000})):
        root = tmp / f"c11-{label}"
        _write_manifest(root, old)
        cl = StubClient(GPT4O, 110_000)
        with wbc(root, cl) as (tc, lock, lease):
            r = _context(tc, 110_000)
        jj = r.json() if r.status_code == 200 else {}
        rows[label] = (r.status_code, jj.get("record_only"), len(cl.writes),
                       _manifest(root).get("context_window"))
    _record("C11 restart with the live window changed and the old manifest "
            "kept -> the identical request records it (no Letta write)",
            all(v == (200, True, 0, {GPT4O: 110_000}) for v in rows.values()),
            f"(status, record_only, letta_writes, cw)={rows}")

    # C12 — a TRUE no-op (live and remembered both match, by entry or by the
    # legacy every-model int) is still refused, byte-same.
    rows = {}
    for label, durable in (("entry", {GPT4O: 110_000}), ("legacy", 110_000),
                           ("star", {"*": 110_000})):
        root = tmp / f"c12-{label}"
        _write_manifest(root, durable)
        cl = StubClient(GPT4O, 110_000)
        with wbc(root, cl) as (tc, lock, lease):
            r = _context(tc, 110_000)
        rows[label] = (r.status_code, r.json().get("detail"), len(cl.writes))
    _record("C12 live and remembered already match -> the byte-same 400 "
            "no-op, nothing written",
            all(v == (400, "requested context_window equals the current "
                           "value (no-op)", 0) for v in rows.values()),
            f"{rows}")

    # C07 — the live write does not read back -> nothing remembered.
    root = tmp / "c07"
    p = _write_manifest(root)
    before = p.read_bytes()
    cl = StubClient(GPT4O, 96_000, ignore_writes=True)
    with wbc(root, cl) as (tc, lock, lease):
        r = _context(tc, 110_000)
    j = r.json() if r.status_code == 500 else {}
    # Since the 2026-10-11 audit wave a read-back miss is not a success: 500,
    # applied false (the model-apply rule), and still nothing remembered.
    _record("C07 the live write does not read back -> nothing remembered",
            r.status_code == 500 and j.get("applied") is False
            and p.read_bytes() == before,
            f"{r.status_code} body={r.text[:200]}")

    # C09 — fix round 1 (Codex finding 1): the plan validated one model; a
    # different model change lands between prep and the guard (here, as a
    # side effect of the snapshot gate — the last step of prep). The apply
    # must refuse: no live write, no manifest change.
    def racing_gate(change):
        def _gate(name, kind, supplied, p_root):
            change()
            return ("snap-1", None)
        return mock.patch.object(manage_router, "_snapshot_gate", _gate)

    root = tmp / "c09"
    p = _write_manifest(root, {LCPP: 200_000})
    before = p.read_bytes()
    cl = StubClient(OTHER_API, 200_000)

    def to_gpt4o():
        cl.llm.handle = cl.llm.model = GPT4O
        cl.llm.context_window = 96_000

    with wbc(root, cl, extra_patches=(racing_gate(to_gpt4o),)) \
            as (tc, lock, lease):
        r = _context(tc, 190_000)
    cw_writes = [w for w in cl.writes
                 if isinstance(w.get("llm_config"), dict)]
    _record("C09 the model changed between prep and the guard -> 409 asking "
            "for a fresh plan; no live write, manifest byte-unchanged",
            r.status_code == 409 and "plan" in r.text
            and GPT4O not in r.text and OTHER_API not in r.text
            and not cw_writes and cl.llm.context_window == 96_000
            and p.read_bytes() == before,
            f"{r.status_code} {r.text[:160]} writes={len(cw_writes)} "
            f"cw={cl.llm.context_window} manifest_changed="
            f"{p.read_bytes() != before}")

    # C10 — same model, but the reply allowance rose between prep and the
    # guard, so the request is now under the floor: revalidated, refused.
    root = tmp / "c10"
    p = _write_manifest(root)
    before = p.read_bytes()
    cl = StubClient(GPT4O, 96_000)

    def bigger_reply():
        cl.llm.max_tokens = 32_768        # floor becomes 34,816

    with wbc(root, cl, extra_patches=(racing_gate(bigger_reply),)) \
            as (tc, lock, lease):
        r = _context(tc, 20_000)          # valid at prep (floor 18,432)
    cw_writes = [w for w in cl.writes
                 if isinstance(w.get("llm_config"), dict)]
    _record("C10 the floor moved between prep and the guard -> revalidated, "
            "409; no live write, manifest byte-unchanged",
            r.status_code == 409 and not cw_writes
            and cl.llm.context_window == 96_000
            and p.read_bytes() == before,
            f"{r.status_code} {r.text[:160]} writes={len(cw_writes)}")

    # C08 — CONTEXT on A, swap to B, swap back to A: A's window returns.
    root = tmp / "c08"
    _write_manifest(root)
    cl = StubClient(GPT4O, 96_000)
    clamp_calls: list = []
    real_clamp = model_swap.clamp_window

    def rec_clamp(client, handle, override=None, current_max_tokens=None):
        clamp_calls.append((handle, override))
        return real_clamp(client, handle, override, current_max_tokens)

    with wbc(root, cl, extra_patches=(
            mock.patch.object(model_swap, "two_step_model_swap", _fake_swap),
            mock.patch.object(model_swap, "clamp_window", rec_clamp))) \
            as (tc, lock, lease):
        r1 = _context(tc, 110_000)
        r2 = _model(tc, OTHER_API)
        on_b = cl.llm.context_window
        r3 = _model(tc, GPT4O)
        back_on_a = cl.llm.context_window
    _record("C08 remembered across swaps: CONTEXT 110,000 on GPT-4o -> "
            "Sonnet derives 200,000 -> back on GPT-4o = 110,000",
            all(r.status_code == 200 for r in (r1, r2, r3))
            and on_b == 200_000 and back_on_a == 110_000
            and clamp_calls[-2:] == [(OTHER_API, None), (GPT4O, 110_000)],
            f"status={[r.status_code for r in (r1, r2, r3)]} on_b={on_b} "
            f"back={back_on_a} clamp={clamp_calls}")

    # C13 — fix round 3 (Grok LOW 2): a window that is not a whole thousand.
    # A later swap back re-applies it through clamp_window, which rounds DOWN
    # to whole thousands (111,616 -> 111,000) — so 111,000 is what is
    # remembered (the record equals what comes back, and a note says so),
    # and the identical request afterwards is the true no-op, never an
    # endless "not yet remembered" repair.
    root = tmp / "c13"
    _write_manifest(root)
    cl = StubClient(GPT4O, 96_000)
    with wbc(root, cl, extra_patches=(
            mock.patch.object(model_swap, "two_step_model_swap",
                              _fake_swap),)) as (tc, lock, lease):
        r1 = _context(tc, 111_616)
        rec1 = _manifest(root).get("context_window")
        live1 = cl.llm.context_window
        r_again = _context(tc, 111_616)
        r2 = _model(tc, OTHER_API)
        r3 = _model(tc, GPT4O)
        back = cl.llm.context_window
    j1 = r1.json() if r1.status_code == 200 else {}
    _record("C13 CONTEXT 111,616 on GPT-4o: live 111,616, remembered as the "
            "111,000 a swap back re-applies (a note says so); the same "
            "request again is the no-op; away and back -> 111,000, the record",
            r1.status_code == 200 and live1 == 111_616
            and rec1 == {GPT4O: 111_000}
            and "111,000" in str(j1.get("warning"))
            and r_again.status_code == 400
            and r2.status_code == 200 and r3.status_code == 200
            and back == 111_000,
            f"{r1.status_code} live={live1} record={rec1!r} "
            f"warning={j1.get('warning')!r} again={r_again.status_code} "
            f"swaps={r2.status_code}/{r3.status_code} back={back}")

    # C14 — the reply floor: GPT-4o's 16,384 reply allowance makes 18,432
    # the smallest window CONTEXT takes, and clamp_window rounds it DOWN to
    # 18,000 on a swap back — under the floor. The record says so (18,000),
    # and the note names the floor and the whole thousand that keeps it.
    root = tmp / "c14"
    _write_manifest(root)
    cl = StubClient(GPT4O, 96_000)
    with wbc(root, cl) as (tc, lock, lease):
        r = _context(tc, 18_432)
    j = r.json() if r.status_code == 200 else {}
    w = str(j.get("warning"))
    _record("C14 CONTEXT at the reply floor (18,432): remembered as the "
            "18,000 a swap back re-applies; the note names the 18,432 floor "
            "and 19,000",
            r.status_code == 200 and cl.llm.context_window == 18_432
            and _manifest(root).get("context_window") == {GPT4O: 18_000}
            and all(s in w for s in ("18,000", "18,432", "19,000")),
            f"{r.status_code} record={_manifest(root).get('context_window')!r}"
            f" warning={w!r}")

    # C15 — a llama.cpp body: its rule caps at the served window minus reply
    # headroom and rounds down, so 200,500 comes back (and is kept) as
    # 200,000.
    root = tmp / "c15"
    _write_manifest(root)
    cl = StubClient(LCPP, 249_000)
    with wbc(root, cl) as (tc, lock, lease):
        r = _context(tc, 200_500)
    _record("C15 CONTEXT 200,500 on a llama.cpp body: remembered as 200,000",
            r.status_code == 200 and cl.llm.context_window == 200_500
            and _manifest(root).get("context_window") == {LCPP: 200_000},
            f"{r.status_code} record={_manifest(root).get('context_window')!r}")

    # C16 — fix round 4 (Codex confirm 3, finding 1): the llama.cpp rule at
    # its minimum is not idempotent — 4,096 comes back as 4,000, but 4,000
    # fed back in means "no change". With a small reply allowance (the
    # runtime control's 1,024) CONTEXT accepts 4,096; what is remembered must
    # itself re-apply to the same window, so away and back lands 4,000 —
    # never the raw 262,144 the naked swap leaves.
    root = tmp / "c16"
    _write_manifest(root)
    cl = StubClient(LCPP, 249_000)
    cl.llm.max_tokens = 1_024
    with wbc(root, cl, extra_patches=(
            mock.patch.object(model_swap, "two_step_model_swap",
                              _fake_swap),)) as (tc, lock, lease):
        r1 = _context(tc, 4_096)
        rec = _manifest(root).get("context_window")
        live = cl.llm.context_window
        r2 = _model(tc, GPT4O)
        r3 = _model(tc, LCPP)
        back = cl.llm.context_window
    j1 = r1.json() if r1.status_code == 200 else {}
    _record("C16 CONTEXT 4,096 on a llama.cpp body (reply allowance 1,024): "
            "remembered as a value that re-applies itself; away and back "
            "lands 4,000 (never the raw 262,144), and the note says 4,000",
            r1.status_code == 200 and live == 4_096
            and rec == {LCPP: 4_096}
            and "4,000" in str(j1.get("warning"))
            and r2.status_code == 200 and r3.status_code == 200
            and back == 4_000,
            f"{r1.status_code} live={live} record={rec!r} "
            f"warning={j1.get('warning')!r} "
            f"swaps={r2.status_code}/{r3.status_code} back={back}")

    # C17 — fix round 4 (Codex confirm 3, finding 3): a TUNED reply
    # allowance. GPT-4o turned down to max_tokens 4,096 makes 8,192 a valid
    # CONTEXT window now, but a full swap back re-derives the model's own
    # 16,384 allowance (Letta, on the handle lookup), and the clamp then
    # lands 18,000. That is what a switch back re-applies, so it is what is
    # remembered, and the note names the allowance; away and back = the
    # record.
    def _swap_rederive(client, agent_id, target, **kw):
        out = _fake_swap(client, agent_id, target)
        client.llm.max_tokens = 16_384      # the registry row's allowance
        return out

    root = tmp / "c17"
    _write_manifest(root)
    cl = StubClient(GPT4O, 96_000)
    cl.llm.max_tokens = 4_096
    with wbc(root, cl, extra_patches=(
            mock.patch.object(model_swap, "two_step_model_swap",
                              _swap_rederive),)) as (tc, lock, lease):
        r1 = _context(tc, 8_192)
        rec = _manifest(root).get("context_window")
        live = cl.llm.context_window
        r2 = _model(tc, OTHER_API)
        r3 = _model(tc, GPT4O)
        back = cl.llm.context_window
    j1 = r1.json() if r1.status_code == 200 else {}
    w1 = str(j1.get("warning"))
    _record("C17 GPT-4o with a tuned 4,096 reply allowance: CONTEXT 8,192 "
            "holds live; a switch back restores the 16,384 allowance and "
            "lands 18,000 — that is what is remembered, the note names the "
            "allowance, and away and back = the record",
            r1.status_code == 200 and live == 8_192
            and rec == {GPT4O: 18_000}
            and all(s in w1 for s in ("18,000", "16,384", "8,192"))
            and r2.status_code == 200 and r3.status_code == 200
            and back == 18_000,
            f"{r1.status_code} live={live} record={rec!r} warning={w1!r} "
            f"swaps={r2.status_code}/{r3.status_code} back={back}")

    # C18 — fix round 6 (Grok post-landing, finding 1): an Ollama body. A
    # switch onto it starts at its registry DEFAULT (the row's
    # context_window — 40,960 under a 128,000 maximum, model_swap's I9 row)
    # and its rule can only LOWER that, so a CONTEXT 65,536 cannot come
    # back: 40,960 does. That is what is remembered (it re-applies to
    # itself), the note names both numbers, and away and back = the record.
    root = tmp / "c18"
    _write_manifest(root)
    cl = StubClient(OLLAMA_Q, 40_960)
    with wbc(root, cl, extra_patches=(
            mock.patch.object(model_swap, "two_step_model_swap",
                              _fake_swap),)) as (tc, lock, lease):
        r1 = _context(tc, 65_536)
        rec = _manifest(root).get("context_window")
        live = cl.llm.context_window
        r_again = _context(tc, 65_536)
        r2 = _model(tc, GPT4O)
        r3 = _model(tc, OLLAMA_Q)
        back = cl.llm.context_window
    j1 = r1.json() if r1.status_code == 200 else {}
    w1 = str(j1.get("warning"))
    _record("C18 CONTEXT 65,536 on an Ollama body whose default is 40,960: "
            "65,536 holds live, but a switch back starts at the default and "
            "only lowers it — remembered as 40,960 with a note naming both, "
            "the same request again is the no-op, away and back = 40,960",
            r1.status_code == 200 and live == 65_536
            and rec == {OLLAMA_Q: 40_960}
            and all(s in w1 for s in ("40,960", "65,536"))
            and r_again.status_code == 400
            and r2.status_code == 200 and r3.status_code == 200
            and back == 40_960,
            f"{r1.status_code} live={live} record={rec!r} warning={w1!r} "
            f"again={r_again.status_code} "
            f"swaps={r2.status_code}/{r3.status_code} back={back}")


# ── D-block ──────────────────────────────────────────────────────────────────
def run_d_block(tmp: Path) -> None:
    def plan(handle: str, cw: int, target: int, durable=None,
             tag: str = "") -> dict:
        root = tmp / f"d-{handle.replace('/', '_')}-{target}{tag}"
        _write_manifest(root, durable)
        cl = StubClient(handle, cw)
        with wbc(root, cl) as (tc, lock, lease):
            r = tc.get(f"/api/manage/agents/{BEING}/context-window/plan",
                       params={"context_window": target})
        _LEAK.append(r.text)
        return r.json()

    def overrun(p: dict) -> list:
        return [w for w in p.get("warnings", []) if "reply allowance" in w]

    p1 = plan(GPT4O, 96_000, 118_000)
    w1 = " ".join(overrun(p1))
    _record("D01 GPT-4o at 118,000: the dry-run warns, naming 118,000 + "
            "16,384 = 134,384 over 128,000 (111,616 keeps the full reply)",
            all(s in w1 for s in ("118,000", "16,384", "134,384", "128,000",
                                  "111,616"))
            and p1.get("eligible_for_live_apply") is True,
            f"warnings={p1.get('warnings')} blocking="
            f"{p1.get('blocking_reasons')}")
    p2 = plan(GPT4O, 96_000, 110_000)
    _record("D02 GPT-4o at 110,000 fits -> no overrun warning",
            not overrun(p2), f"warnings={p2.get('warnings')}")
    p3 = plan(LOCAL, 32_768, 30_000)
    _record("D03 a local model -> no overrun warning",
            not overrun(p3), f"warnings={p3.get('warnings')}")
    notes = " ".join(p1.get("warnings", []))
    # Fix round 1 (PM, on Codex finding 3): the note names the channels that
    # honour the remembered window today — never "every swap restores it".
    # Since Stream J3's shared post-swap step landed, Sessions and Orchestra
    # days honour it too, so the note no longer says "not yet".
    _record("D04 the swap note says the window is remembered for this model "
            "and names the channels that honour it: the WBC, the Lounge, "
            "Sessions and Orchestra days",
            "may reset context_window" not in notes
            and "remembered" in notes and GPT4O in notes
            and "Well-Being Center" in notes and "Lounge" in notes
            and "Session" in notes and "Orchestra" in notes
            and "does not apply remembered windows yet" not in notes
            and "coming back to this one restores it" not in notes,
            f"warnings={p1.get('warnings')}")

    # D05 — fix round 1 (Codex finding 4): the dry-run mirrors the apply.
    p5 = plan(GPT4O, 110_000, 110_000, tag="-unrecorded")
    p6 = plan(GPT4O, 110_000, 110_000, durable={GPT4O: 110_000},
              tag="-recorded")
    _record("D05 live already at the target but not remembered -> eligible, "
            "record_only, says so; remembered too -> the no-op stays blocked",
            p5.get("eligible_for_live_apply") is True
            and p5.get("record_only") is True
            and any("not yet remembered" in w for w in p5.get("warnings", []))
            and p6.get("eligible_for_live_apply") is False
            and p6.get("record_only") is False
            and "requested context_window equals the current value (no-op)"
            in p6.get("blocking_reasons", []),
            f"p5={p5.get('eligible_for_live_apply')}/{p5.get('record_only')}"
            f" {p5.get('warnings')} p6={p6.get('blocking_reasons')}")

    # D06 — fix round 3 (Grok LOW 2): the dry-run says, before the gate,
    # the value a swap back re-applies and the record keeps.
    p7 = plan(GPT4O, 96_000, 111_616)
    _record("D06 GPT-4o at 111,616: the dry-run says it is remembered as "
            "the 111,000 a swap back re-applies; still eligible",
            any("111,000" in w and "remembered" in w
                for w in p7.get("warnings", []))
            and p7.get("eligible_for_live_apply") is True,
            f"warnings={p7.get('warnings')}")


def main() -> int:
    print("Probe — per-model context-window overrides (M2)")
    for block in (run_r_block, run_p_block, run_c_block, run_d_block):
        with tempfile.TemporaryDirectory() as td:
            block(Path(td))
    leaked = [t for t in _LEAK if AGENT_ID in t]
    _record("Z01 leakage floor: the agent id never appears in a response",
            not leaked, f"{len(leaked)} response(s) carried it")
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
