#!/usr/bin/env python3
"""Probe — a Lounge memory save must not overwrite a being's own edit.

Hermetic: fake Letta client, patched lease. No network, no vault write, no
real being. Synthetic names only.

The defect: POST /api/memory wrote the textarea's whole value with no lock,
no turn lease, and nothing to compare against what the panel had loaded. A
being's own edit since the page opened was replaced. Letta 0.16.8 also stores
an over-limit value verbatim.

  R1  stored value's digest differs from the one the panel loaded -> 409,
      nothing written
  R2  the per-agent lock already held -> the ordinary busy 409, nothing written
  R3  the turn lease busy (mid-turn / mid-move-in) -> the same busy 409,
      nothing written
  R4  value longer than the block's limit -> refused, nothing written
  R5  digest matches -> one write, then a read-back; the reported length is
      the stored length
  R6  no digest (an old open page) -> refused, the message says to reload,
      nothing written
  R7  a write whose stored text does not match is reported as not saved
  P1–P4  the Lounge page keeps the loaded digest, refuses a stale save
      without discarding typed text, says mid-turn when busy, and refreshes
      a clean panel after a completed turn

Run:
    python probes/probe_lounge_memory_save_units.py
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import shutil
import subprocess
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
sys.path.insert(0, str(HERE / "fixtures"))

from hermetic_env import synthetic_env_files  # noqa: E402

with synthetic_env_files(REPO):
    import server  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

BEING = "save-check"
AGENT = "agent-save-check-0001"
LABEL = "notes"
LOADED = "loaded morning text"
TYPED = "loaded morning text plus a typo fix"
OTHER = "the being wrote this later"
BUSY = {
    "error": "agent_busy",
    "message": "agent is busy — try again after the current turn completes.",
}

_fails = 0


def check(label: str, cond: bool, detail: str = "") -> None:
    global _fails
    if not cond:
        _fails += 1
    print(f"  {'PASS' if cond else 'FAIL'}  {label}"
          + (f"  — {detail}" if detail and not cond else ""))


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class _Store:
    """One block. update() stores the value; list() returns what is stored."""

    def __init__(self, value: str, limit: int | None = 2000,
                 read_only: bool = False) -> None:
        self.value = value
        self.limit = limit
        self.read_only = read_only
        self.updates: list[dict] = []
        self.lists = 0
        self.recompiles = 0

    def list_blocks(self, agent_id: str) -> list[dict]:
        self.lists += 1
        return [{
            "label": LABEL,
            "value": self.value,
            "limit": self.limit,
            "chars_used": len(self.value),
            "read_only": self.read_only,
        }]

    def update(self, **kw) -> None:
        self.updates.append(kw)
        self.value = kw.get("value", "")

    def recompile(self, **kw) -> None:
        self.recompiles += 1


@contextlib.contextmanager
def _quiet_lease(*_a, **_k):
    yield


def _post(store: _Store, body: dict, *, lock_held: bool = False,
          lease_busy: bool = False, lease_raise: bool = False,
          store_unreadable: bool = False, lease_unresolved: bool = False):
    fake = types.SimpleNamespace(agents=types.SimpleNamespace(
        blocks=types.SimpleNamespace(update=store.update),
        recompile=store.recompile))

    @contextlib.contextmanager
    def _lease(*_a, **_k):
        if store_unreadable:
            raise server.turn_store_mod.TurnStoreUnreadable(
                "turn store could not be read (OperationalError)")
        if lease_raise:
            raise server.oc.LeaseBusy("lease busy at acquire")
        if lease_unresolved:
            raise server.oc.LeaseUnresolved(BEING, 1)
        yield

    lock = server._get_lock(AGENT)
    held = False
    if lock_held and not lock.locked():
        asyncio.run(lock.acquire())
        held = True
    try:
        with contextlib.ExitStack() as st:
            st.enter_context(mock.patch.object(server, "client", fake))
            st.enter_context(mock.patch.object(
                server, "_resolve_agent_id", lambda b: AGENT))
            st.enter_context(mock.patch.object(
                server, "_blocks_for", store.list_blocks))
            st.enter_context(mock.patch.object(
                server.oc, "lease_busy", lambda *_a, **_k: lease_busy))
            st.enter_context(mock.patch.object(
                server.oc, "turn_lease",
                _lease if (lease_raise or store_unreadable or lease_unresolved)
                else _quiet_lease))
            resp = TestClient(
                server.app, raise_server_exceptions=not store_unreadable,
            ).post("/api/memory", json=body)
        return resp
    finally:
        if held:
            lock.release()


def _body(value: str, loaded: str | None, *, sha: str | None = None) -> dict:
    out = {"being": BEING, "label": LABEL, "value": value}
    if loaded is not None:
        out["loaded_sha"] = sha if sha is not None else _sha(loaded)
    return out


def run_route() -> None:
    print("Route — POST /api/memory")

    store = _Store(OTHER)
    r = _post(store, _body(TYPED, LOADED))
    check("R1 a digest that is not the stored value is 409 and writes nothing",
          r.status_code == 409 and not store.updates
          and r.json().get("error") == "memory_changed"
          and OTHER not in r.text and TYPED not in r.text,
          f"status={r.status_code} writes={len(store.updates)} "
          f"body={r.text[:180]!r}")

    store = _Store(LOADED)
    r = _post(store, _body(TYPED, LOADED), lock_held=True)
    check("R2 a held per-agent lock is the ordinary busy 409 and writes nothing",
          r.status_code == 409 and r.json() == BUSY and not store.updates,
          f"status={r.status_code} body={r.text[:180]!r} writes={len(store.updates)}")

    store = _Store(LOADED)
    r = _post(store, _body(TYPED, LOADED), lease_busy=True)
    check("R3 a busy turn lease is the same busy 409 and writes nothing",
          r.status_code == 409 and r.json() == BUSY and not store.updates,
          f"status={r.status_code} body={r.text[:180]!r} writes={len(store.updates)}")

    store = _Store(LOADED)
    r = _post(store, _body(TYPED, LOADED), lease_raise=True)
    check("R3b a lease lost at acquire is the same busy 409 and writes nothing",
          r.status_code == 409 and r.json() == BUSY and not store.updates,
          f"status={r.status_code} body={r.text[:180]!r} writes={len(store.updates)}")

    store = _Store(LOADED, limit=8)
    r = _post(store, _body("123456789", LOADED))
    got = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    check("R4 a value over the block limit is refused and writes nothing",
          r.status_code == 409 and not store.updates
          and got.get("error") == "over_limit"
          and "123456789" not in r.text,
          f"status={r.status_code} writes={len(store.updates)} "
          f"body={r.text[:180]!r}")
    check("R4b the over-limit refusal says how many characters, and nothing else",
          got.get("detail") == "This memory can hold 8 characters; your text has 9."
          and got.get("chars") == 9 and got.get("limit") == 8
          and "fresh" not in r.text.lower() and ">" not in r.text,
          f"body={r.text[:180]!r}")

    store = _Store(LOADED, limit=2000)
    r = _post(store, _body(TYPED, LOADED))
    got = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    check("R5 a matching digest writes once and reports the stored length",
          r.status_code == 200 and got.get("ok") is True
          and len(store.updates) == 1 and store.updates[0].get("value") == TYPED
          and store.lists >= 2 and got.get("chars_used") == len(store.value)
          and store.value == TYPED and store.recompiles == 0,
          f"status={r.status_code} writes={len(store.updates)} lists={store.lists} "
          f"chars={got.get('chars_used')} recompiles={store.recompiles} "
          f"body={r.text[:180]!r}")

    store = _Store(LOADED)
    r = _post(store, {"being": BEING, "label": LABEL, "value": TYPED})
    detail = (r.json().get("detail") or "") if r.headers.get(
        "content-type", "").startswith("application/json") else ""
    check("R6 a save with no digest is refused and says to reload this page",
          r.status_code == 409 and not store.updates
          and "reload this page" in detail.lower(),
          f"status={r.status_code} writes={len(store.updates)} "
          f"body={r.text[:180]!r}")

    store = _Store(LOADED)

    def _lie(**kw):
        store.updates.append(kw)
        store.value = "something else was stored"

    store.update = _lie  # type: ignore[method-assign]
    r = _post(store, _body(TYPED, LOADED))
    got = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    check("R7 a read-back that does not match is reported as not saved",
          r.status_code != 200 and got.get("ok") is not True
          and got.get("chars_used") == len("something else was stored")
          and "not saved" in (got.get("detail") or "").lower()
          and TYPED not in r.text,
          f"status={r.status_code} body={r.text[:180]!r}")

    store = _Store(TYPED)
    r = _post(store, _body(TYPED, LOADED))
    got = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    check("R8 text already stored is already saved, not a change by the being",
          r.status_code == 200 and got.get("ok") is True
          and got.get("already_saved") is True and got.get("error") != "memory_changed"
          and not store.updates and got.get("chars_used") == len(TYPED)
          and "changed" not in r.text.lower() and TYPED not in r.text,
          f"status={r.status_code} writes={len(store.updates)} body={r.text[:180]!r}")

    store = _Store(TYPED)
    r = _post(store, {"being": BEING, "label": LABEL, "value": TYPED})
    got = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    check("R8b text already stored still needs a digest",
          r.status_code == 409 and not store.updates
          and got.get("error") == "reload_required",
          f"status={r.status_code} writes={len(store.updates)} body={r.text[:180]!r}")

    store = _Store(LOADED)
    try:
        r = _post(store, _body(TYPED, LOADED), store_unreadable=True)
    except Exception as exc:
        check("R9 an unreadable turn store answers the house's sentence and a reference",
              False, f"raised {type(exc).__name__}")
    else:
        got = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        detail = got.get("detail") or ""
        check("R9 an unreadable turn store answers the house's sentence and a reference",
              r.status_code == 500 and not store.updates
              and not server._get_lock(AGENT).locked()
              and detail.startswith("internal error while saving the memory block (ref: ")
              and detail.endswith(")")
              and "OperationalError" not in r.text
              and "TurnStoreUnreadable" not in r.text
              and "could not be read" not in r.text,
              f"status={r.status_code} writes={len(store.updates)} body={r.text[:220]!r}")

    store = _Store(LOADED)
    r = _post(store, _body(TYPED, LOADED), lease_unresolved=True)
    check("R3c an unresolved turn is a 409 that says the being is recovering "
          "its previous answer and nothing was changed — not the busy line — "
          "and writes nothing",
          r.status_code == 409 and not store.updates and r.json() == {
              "error": "turn_unresolved", "status": "turn_unresolved",
              "message": "being is recovering its previous answer after an "
                         "interruption; nothing was changed"},
          f"status={r.status_code} body={r.text[:180]!r} writes={len(store.updates)}")

    store = _Store(LOADED)
    hold = (f"{BEING} is paused: an earlier compaction is still being checked. "
            "Nothing was changed.")
    with mock.patch.object(server.turn_reconcile, "pending_change_refusal",
                           lambda _store, being: hold if being == BEING else None):
        r = _post(store, _body(TYPED, LOADED), lease_unresolved=True)
    check("R3d when an unfinished change is what pauses the being, the 409 "
          "carries that hold's own sentence",
          r.status_code == 409 and not store.updates
          and r.json().get("error") == "turn_unresolved"
          and r.json().get("message") == hold,
          f"status={r.status_code} body={r.text[:180]!r}")

    store = _Store(LOADED)
    def _boom(*_a, **_k):
        raise RuntimeError("store could not be read")
    with mock.patch.object(server.turn_reconcile, "pending_change_refusal", _boom):
        r = _post(store, _body(TYPED, LOADED), lease_unresolved=True)
    check("R3e a hold look that fails still answers the interrupted-turn "
          "sentence, with no error text",
          r.status_code == 409 and not store.updates
          and r.json().get("message", "").startswith("being is recovering")
          and "could not be read" not in r.text,
          f"status={r.status_code} body={r.text[:180]!r}")

    store = _Store(LOADED)
    def _read_back_boom(agent_id):
        store.lists += 1
        if store.lists >= 2:
            raise RuntimeError("read-back boom")
        return [{
            "label": LABEL, "value": store.value, "limit": store.limit,
            "chars_used": len(store.value), "read_only": False,
        }]
    store.list_blocks = _read_back_boom  # type: ignore[method-assign]
    try:
        r = _post(store, _body(TYPED, LOADED))
    except Exception as exc:
        check("R10 a read-back exception is the house's sentence, not the raw error",
              False, f"raised {type(exc).__name__}")
    else:
        got = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        detail = got.get("detail") or ""
        check("R10 a read-back exception is the house's sentence, not the raw error",
              r.status_code == 500 and len(store.updates) == 1
              and detail.startswith("internal error while saving the memory block (ref: ")
              and "boom" not in r.text and "RuntimeError" not in r.text,
              f"status={r.status_code} writes={len(store.updates)} body={r.text[:220]!r}")

    trace: list[tuple] = []
    lease_box = {"held": False, "calls": []}

    @contextlib.contextmanager
    def _recording_lease(being, holder, blocking=False, **_k):
        lease_box["calls"].append((being, holder, blocking))
        lease_box["held"] = True
        try:
            yield
        finally:
            lease_box["held"] = False

    store = _Store(LOADED)
    real_list = store.list_blocks
    real_update = store.update

    def _traced_list(agent_id):
        trace.append(("list", lease_box["held"], server._get_lock(AGENT).locked()))
        return real_list(agent_id)

    def _traced_update(**kw):
        trace.append(("update", lease_box["held"], server._get_lock(AGENT).locked()))
        return real_update(**kw)

    store.list_blocks = _traced_list  # type: ignore[method-assign]
    store.update = _traced_update  # type: ignore[method-assign]
    fake = types.SimpleNamespace(agents=types.SimpleNamespace(
        blocks=types.SimpleNamespace(update=store.update),
        recompile=store.recompile))
    with contextlib.ExitStack() as st:
        st.enter_context(mock.patch.object(server, "client", fake))
        st.enter_context(mock.patch.object(server, "_resolve_agent_id", lambda b: AGENT))
        st.enter_context(mock.patch.object(server, "_blocks_for", store.list_blocks))
        st.enter_context(mock.patch.object(server.oc, "lease_busy", lambda *_a, **_k: False))
        st.enter_context(mock.patch.object(server.oc, "turn_lease", _recording_lease))
        r = TestClient(server.app).post("/api/memory", json=_body(TYPED, LOADED))
    ops = [row[0] for row in trace]
    under = all(held and locked for _op, held, locked in trace)
    check("R11 read, check and write run under the lock and the lounge-mutation lease",
          r.status_code == 200 and ops == ["list", "update", "list"] and under
          and lease_box["calls"] == [(BEING, "lounge-mutation", False)]
          and lease_box["held"] is False
          and not server._get_lock(AGENT).locked(),
          f"status={r.status_code} ops={ops!r} trace={trace!r} "
          f"lease={lease_box['calls']!r}")


# ── page ─────────────────────────────────────────────────────────────────────

def _extract(src: str, name: str) -> str | None:
    """One function, brace-balanced, skipping strings, comments and `${...}`
    so a template expression does not close the function early."""
    i = -1
    for marker in (f"async function {name}", f"function {name}"):
        i = src.find(marker)
        if i >= 0:
            break
    if i < 0:
        return None
    j = src.find("{", i)
    if j < 0:
        return None
    depth = 0
    k = j
    mode = "code"
    expr_depths: list[int] = []
    n = len(src)
    while k < n:
        c = src[k]
        nxt = src[k + 1] if k + 1 < n else ""
        if mode == "line":
            if c == "\n":
                mode = "code"
            k += 1
            continue
        if mode == "block":
            if c == "*" and nxt == "/":
                mode = "code"
                k += 2
                continue
            k += 1
            continue
        if mode in ("sq", "dq"):
            if c == "\\":
                k += 2
                continue
            if c == ("'" if mode == "sq" else '"'):
                mode = "code"
            k += 1
            continue
        if mode == "tmpl":
            if c == "\\":
                k += 2
                continue
            if c == "`":
                mode = "code"
                k += 1
                continue
            if c == "$" and nxt == "{":
                depth += 1
                expr_depths.append(depth)
                mode = "code"
                k += 2
                continue
            k += 1
            continue
        if c == "/" and nxt == "/":
            mode = "line"
            k += 2
            continue
        if c == "/" and nxt == "*":
            mode = "block"
            k += 2
            continue
        if c == "'":
            mode = "sq"
            k += 1
            continue
        if c == '"':
            mode = "dq"
            k += 1
            continue
        if c == "`":
            mode = "tmpl"
            k += 1
            continue
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if expr_depths and depth == expr_depths[-1] - 1:
                expr_depths.pop()
                mode = "tmpl"
            if depth == 0:
                return src[i:k + 1]
        k += 1
    return None


_PRELUDE = r"""
var nodeCrypto = require('crypto');
if (!globalThis.crypto || !globalThis.crypto.subtle) {
  globalThis.crypto = nodeCrypto.webcrypto;
}
function mk(tag) {
  var n = { tag: tag, id: '', className: '', textContent: '',
            disabled: false, readOnly: false, hidden: false, children: [], parent: null,
            dataset: {}, attrs: {}, handlers: {} };
  var storedValue = '';
  Object.defineProperty(n, 'value', {
    get: function () { return storedValue; },
    set: function (v) {
      storedValue = String(v == null ? '' : v).replace(/\r\n?/g, '\n');
    },
  });
  n.appendChild = function (c) {
    c.parent = n; c.parentElement = n; n.children.push(c); return c;
  };
  n.remove = function () {
    if (!n.parent) return;
    n.parent.children = n.parent.children.filter(function (c) { return c !== n; });
    n.parent = null; n.parentElement = null;
  };
  Object.defineProperty(n, 'innerHTML', {
    get: function () { return ''; },
    set: function () { n.children = []; },
  });
  n.contains = function (other) {
    var p = other;
    while (p) {
      if (p === n) return true;
      p = p.parent;
    }
    return false;
  };
  n.setAttribute = function (k, v) { n.attrs[k] = String(v); };
  n.addEventListener = function (t, fn) { (n.handlers[t] = n.handlers[t] || []).push(fn); };
  n.click = function () {
    return Promise.all((n.handlers.click || []).map(function (f) { return f(); }));
  };
  n.querySelector = function (sel) { return _qs(n, sel, true); };
  n.querySelectorAll = function (sel) {
    var out = [];
    _walk(n, function (c) { if (c !== n && _match(c, sel)) out.push(c); });
    return out;
  };
  return n;
}
function _match(n, sel) {
  if (sel.charAt(0) === '.') return (n.className || '').split(/\s+/).indexOf(sel.slice(1)) >= 0;
  return n.tag === sel;
}
function _walk(n, fn) {
  fn(n);
  for (var i = 0; i < n.children.length; i++) _walk(n.children[i], fn);
}
function _qs(n, sel, skipSelf) {
  var found = null;
  _walk(n, function (c) {
    if (found) return;
    if (skipSelf && c === n) return;
    if (_match(c, sel)) found = c;
  });
  return found;
}
var root = mk('body');
var elMemory = mk('div'); elMemory.id = 'memory'; root.appendChild(elMemory);
var elMemoryDisclosure = mk('details'); elMemoryDisclosure.id = 'memory-disclosure';
var elMemorySummary = mk('span'); elMemorySummary.id = 'memory-summary';
globalThis.document = {
  createElement: mk,
  getElementById: function (id) {
    var found = null;
    _walk(root, function (n) { if (!found && n.id === id) found = n; });
    return found;
  },
};
globalThis.setTimeout = function () { return 1; };
var selectedAgentId = 'save-check';
function selectedAgent() { return { name: selectedAgentId }; }
var cueLines = [];
function setCue(text, isError) { cueLines.push({ text: String(text || ''), isError: !!isError }); }
var calls = [];
var script = [];
var fetchSeq = 0;
var fetchWaiters = [];
function releaseFetch(id) {
  for (var i = 0; i < fetchWaiters.length; i++) {
    if (fetchWaiters[i].id !== id) continue;
    var w = fetchWaiters.splice(i, 1)[0];
    var next = w.next;
    w.resolve({
      ok: next.status >= 200 && next.status < 300,
      status: next.status,
      json: async function () { return next.body; },
    });
    return;
  }
  throw new Error('harness: no deferred fetch ' + id);
}
globalThis.fetch = async function (url, init) {
  var body = null;
  if (init && init.body) body = JSON.parse(init.body);
  var rec = { url: String(url), method: init && init.method, body: body, deferId: null };
  calls.push(rec);
  var next = script.shift();
  if (!next) throw new Error('harness: unscripted fetch ' + url);
  if (next.defer) {
    var id = ++fetchSeq;
    rec.deferId = id;
    return await new Promise(function (resolve) {
      fetchWaiters.push({ id: id, resolve: resolve, next: next });
    });
  }
  return { ok: next.status >= 200 && next.status < 300, status: next.status,
           json: async function () { return next.body; } };
};
"""

_HARNESS = r"""
function nodeText(n) {
  if (!n) return '';
  if (n.children && n.children.length) {
    return n.children.map(nodeText).join('');
  }
  return n.textContent || '';
}
function textOf(sel) {
  var n = elMemory.querySelector(sel);
  return n ? nodeText(n) : null;
}
function buttons() {
  return elMemory.querySelectorAll('.memory-save').map(function (b) { return b.textContent; });
}
function area() {
  return elMemory.querySelector('textarea') || elMemory.querySelectorAll('.memory-value')[0] || null;
}
function currentView() {
  var box = elMemory.querySelector('.memory-current');
  return box ? box.querySelector('.memory-value') : null;
}
function wrapOf(node) {
  var p = node;
  while (p) {
    if ((p.className || '').split(/\s+/).indexOf('memory-block') >= 0) return p;
    p = p.parentElement || p.parent;
  }
  return null;
}
function shownNodeOf(box) {
  var block = wrapOf(box);
  return block ? block.querySelector('.memory-shown') : null;
}
async function observedSha(box) {
  if (!box) return null;
  var node = shownNodeOf(box);
  if (node) return sha256Hex(String(node.textContent || ''));
  return box.dataset ? (box.dataset.loadedSha || null) : null;
}
function observedLoaded(box) {
  if (!box) return null;
  var node = shownNodeOf(box);
  if (node) return String(node.textContent || '').replace(/\r\n?/g, '\n');
  return box._loadedValue;
}
async function observedShaFromWrap(wrap, box) {
  var node = wrap ? wrap.querySelector('.memory-shown') : null;
  if (node) return sha256Hex(String(node.textContent || ''));
  return box && box.dataset ? (box.dataset.loadedSha || null) : null;
}

(async function () {
  var out = { extracted: typeof saveBlock === 'function' && typeof renderMemory === 'function' };
  if (!out.extracted) { console.log(JSON.stringify(out)); return; }
  selectedAgentId = 'save-check';
  script = [{ status: 200, body: [
    { label: 'notes', value: 'loaded morning text', limit: 2000, chars_used: 19, read_only: false }
  ] }];
  await renderMemory(selectedAgent());
  var box = area();
  out.loadedSha = await observedSha(box);
  out.loadedValue = observedLoaded(box);
  if (box) box.value = 'loaded morning text plus a typo fix';
  script = [{ status: 409, body: { error: 'memory_changed',
    detail: 'this memory changed since you opened it' } }];
  var btn = elMemory.querySelector('.memory-save');
  await saveBlock('save-check', 'notes', box, elMemory.querySelector('.memory-meta'), btn);
  var sent = calls.filter(function (c) { return c.url === '/api/memory'; });
  out.save = sent.length ? sent[0].body : null;
  out.kept = box ? box.value : null;
  out.note = textOf('.memory-error');
  out.reload = buttons().indexOf('Reload') >= 0;
  script = [{ status: 200, body: [
    { label: 'notes', value: 'the being wrote this later', limit: 2000,
      chars_used: 26, read_only: false }
  ] }];
  var reload = elMemory.querySelectorAll('.memory-save').filter(function (b) {
    return b.textContent === 'Reload';
  })[0];
  if (reload) await reload.click();
  var areas = elMemory.querySelectorAll('.memory-value');
  out.afterReload = {
    typed: box ? box.value : null,
    shown: areas.map(function (a) { return a.value; }),
    fetches: calls.filter(function (c) { return String(c.url).indexOf('/api/memory/') === 0; }).length
  };

  elMemory.children = [];
  script = [{ status: 200, body: [
    { label: 'notes', value: 'loaded morning text', limit: 2000, chars_used: 19, read_only: false }
  ] }];
  await renderMemory(selectedAgent());
  box = area();
  script = [{ status: 409, body: { error: 'agent_busy',
    message: 'agent is busy — try again after the current turn completes.' } }];
  btn = elMemory.querySelector('.memory-save');
  await saveBlock('save-check', 'notes', box, elMemory.querySelector('.memory-meta'), btn);
  out.busy = textOf('.memory-error');

  elMemory.children = [];
  script = [{ status: 200, body: [
    { label: 'notes', value: 'loaded morning text', limit: 2000, chars_used: 19, read_only: false }
  ] }];
  await renderMemory(selectedAgent());
  box = area();
  box.value = 'a correction';
  script = [{ status: 200, body: { ok: true, label: 'notes', chars_used: 12 } }];
  btn = elMemory.querySelector('.memory-save');
  await saveBlock('save-check', 'notes', box, elMemory.querySelector('.memory-meta'), btn);
  out.afterSave = { sha: await observedSha(box), loaded: observedLoaded(box) };

  out.hasRefresh = typeof refreshMemoryIfClean === 'function';
  if (out.hasRefresh) {
    elMemory.children = [];
    script = [{ status: 200, body: [
      { label: 'notes', value: 'fresh after the turn', limit: 2000, chars_used: 20, read_only: false }
    ] }];
    await refreshMemoryIfClean();
    out.cleanRefresh = area() ? area().value : null;
    if (area()) area().value = 'unsaved typing';
    var before = calls.length;
    var skipped = refreshMemoryIfClean();
    out.dirtySkipped = skipped === undefined && calls.length === before
      && area().value === 'unsaved typing';
  }

  out.race = {};
  try {
    function block(value, chars) {
      return { label: 'notes', value: value, limit: 2000,
               chars_used: chars, read_only: false };
    }
    elMemory.children = [];
    selectedAgentId = 'save-check';
    script = [{ status: 200, body: [block('loaded morning text', 19)] }];
    await renderMemory(selectedAgent());
    var keptBox = area();
    script = [{ status: 200, defer: true, body: [block('from the older refresh', 22)] }];
    var pA = refreshMemoryIfClean();
    var idA = calls[calls.length - 1].deferId;
    out.race.blanked = area() !== keptBox;
    out.race.during = area() ? area().value : null;
    script = [{ status: 200, defer: true, body: [block('from the newer refresh', 22)] }];
    var pB = refreshMemoryIfClean();
    var idB = calls[calls.length - 1].deferId;
    releaseFetch(idB);
    await pB;
    var edited = area();
    if (edited) edited.value = 'UNSAVED-EDIT';
    out.race.beforeOld = edited ? edited.value : null;
    releaseFetch(idA);
    await pA;
    out.race.afterOld = area() ? area().value : null;

    elMemory.children = [];
    script = [{ status: 200, body: [block('loaded morning text', 19)] }];
    await renderMemory(selectedAgent());
    script = [{ status: 500, defer: true, body: {} }];
    var pErr = refreshMemoryIfClean();
    var idErr = calls[calls.length - 1].deferId;
    script = [{ status: 200, defer: true, body: [block('newer still', 11)] }];
    var pOk = refreshMemoryIfClean();
    var idOk = calls[calls.length - 1].deferId;
    releaseFetch(idOk);
    await pOk;
    if (area()) area().value = 'KEEP-ME';
    releaseFetch(idErr);
    await pErr;
    out.race.afterError = area() ? area().value : null;
    out.race.errorPanel = textOf('.memory-error');

    elMemory.children = [];
    elMemoryDisclosure.hidden = false;
    script = [{ status: 200, body: [block('loaded morning text', 19)] }];
    await renderMemory(selectedAgent());
    script = [{ status: 200, defer: true, body: [] }];
    var pEmpty = refreshMemoryIfClean();
    var idEmpty = calls[calls.length - 1].deferId;
    script = [{ status: 200, defer: true, body: [block('newer still', 11)] }];
    var pNew = refreshMemoryIfClean();
    var idNew = calls[calls.length - 1].deferId;
    releaseFetch(idNew);
    await pNew;
    if (area()) area().value = 'KEEP-EMPTY';
    releaseFetch(idEmpty);
    await pEmpty;
    out.race.afterEmpty = area() ? area().value : null;
    out.race.hiddenAfterEmpty = elMemoryDisclosure.hidden;

    elMemory.children = [];
    script = [{ status: 200, body: [block('loaded morning text', 19)] }];
    await renderMemory(selectedAgent());
    script = [{ status: 200, defer: true, body: [block('should not replace a draft', 26)] }];
    var pType = refreshMemoryIfClean();
    var idType = calls[calls.length - 1].deferId;
    out.race.stayed = !!(area() && area().value === 'loaded morning text');
    if (area()) area().value = 'typed while fetching';
    releaseFetch(idType);
    await pType;
    out.race.typedSurvived = area() ? area().value : null;

    elMemory.children = [];
    script = [{ status: 200, body: [block('loaded morning text', 19)] }];
    await renderMemory(selectedAgent());
    var same = area();
    script = [{ status: 200, body: [block('loaded morning text', 19)] }];
    await refreshMemoryIfClean();
    out.race.sameNode = area() === same;

    elMemory.children = [];
    selectedAgentId = 'save-check';
    script = [{ status: 200, body: [block('loaded morning text', 19)] }];
    await renderMemory(selectedAgent());
    script = [{ status: 200, defer: true, body: [block('stale after switch', 18)] }];
    var pStale = refreshMemoryIfClean();
    var idStale = calls[calls.length - 1].deferId;
    selectedAgentId = 'other-being';
    script = [{ status: 200, body: [block('other being memory', 18)] }];
    await renderMemory(selectedAgent());
    selectedAgentId = 'save-check';
    script = [{ status: 200, body: [block('back again', 10)] }];
    await renderMemory(selectedAgent());
    releaseFetch(idStale);
    await pStale;
    out.race.afterSwitch = area() ? area().value : null;

    script = [{ status: 200, defer: true, body: [block('explicit', 8)] }];
    var pEx = renderMemory(selectedAgent());
    var idEx = calls[calls.length - 1].deferId;
    out.race.explicitCleared = area() === null;
    releaseFetch(idEx);
    await pEx;
    out.race.explicitLanded = area() ? area().value : null;

    elMemory.children = [];
    selectedAgentId = 'save-check';
    script = [{ status: 200, body: [block('line\r\none', 9)] }];
    await renderMemory(selectedAgent());
    var crlfBox = area();
    var beforeCrlf = calls.length;
    script = [{ status: 200, body: [block('line\r\none', 9)] }];
    var crlfRefresh = refreshMemoryIfClean();
    out.crlf = {
      dirty: memoryPanelDirty(),
      value: crlfBox ? crlfBox.value : null,
      loaded: observedLoaded(crlfBox),
      sha: await observedSha(crlfBox),
      refreshFetched: calls.length > beforeCrlf,
    };
    if (crlfRefresh) await crlfRefresh;

    elMemory.children = [];
    script = [{ status: 200, body: [block('loaded morning text', 19)] }];
    await renderMemory(selectedAgent());
    var repBox = area();
    if (repBox) repBox.value = 'a draft to replace';
    script = [{ status: 409, body: { error: 'memory_changed',
      detail: 'this memory changed since you opened it' } }];
    var repBtn = elMemory.querySelector('.memory-save');
    await saveBlock('save-check', 'notes', repBox, elMemory.querySelector('.memory-meta'), repBtn);
    script = [{ status: 200, body: [block('line\r\ntwo', 9)] }];
    var repReload = elMemory.querySelectorAll('.memory-save').filter(function (b) {
      return b.textContent === 'Reload';
    })[0];
    if (repReload) await repReload.click();
    var repUse = elMemory.querySelectorAll('.memory-save').filter(function (b) {
      return b.textContent === 'Replace my text with the current memory';
    })[0];
    if (repUse) await repUse.click();
    out.crlfReplace = {
      dirty: memoryPanelDirty(),
      value: repBox ? repBox.value : null,
      sha: await observedSha(repBox),
    };
  } catch (err) {
    out.race.error = String(err && err.stack || err);
  }
  out.merge = {};
  try {
    function one(value, chars) {
      return { label: 'notes', value: value, limit: 2000, chars_used: chars, read_only: false };
    }
    elMemory.children = [];
    selectedAgentId = 'save-check';
    script = [{ status: 200, body: [one('loaded morning text', 19)] }];
    await renderMemory(selectedAgent());
    var box = area();
    var openedSha = await observedSha(box);
    if (box) box.value = 'loaded morning text plus a typo fix';
    script = [{ status: 409, body: { error: 'memory_changed',
      detail: 'this memory changed since you opened it' } }];
    var btn = elMemory.querySelector('.memory-save');
    await saveBlock('save-check', 'notes', box, elMemory.querySelector('.memory-meta'), btn);
    script = [{ status: 200, body: [one('the being wrote this later', 26)] }];
    var reload = elMemory.querySelectorAll('.memory-save').filter(function (b) {
      return b.textContent === 'Reload';
    })[0];
    if (reload) await reload.click();
    var view = currentView();
    var baseline = await observedSha(box);
    var note = textOf('.memory-error');
    var readOnly = view ? view.readOnly === true : false;
    var disabled = view ? view.disabled === true : true;
    box.value = 'the being wrote this later plus my correction';
    script = [{ status: 200, body: { ok: true, label: 'notes', chars_used: 48 } }];
    var saveBtn = elMemory.querySelectorAll('.memory-save').filter(function (b) {
      return b.textContent === 'Save';
    })[0];
    await saveBlock('save-check', 'notes', box, elMemory.querySelector('.memory-meta'), saveBtn);
    var saves = calls.filter(function (c) { return c.url === '/api/memory' && c.method === 'POST'; });
    out.merge = {
      typedKept: box.value,
      baseline: baseline,
      opened: openedSha,
      readOnly: readOnly,
      disabled: disabled,
      note: note,
      sent: saves.length ? saves[saves.length - 1].body : null,
    };

    elMemory.children = [];
    script = [{ status: 200, body: [one('loaded morning text', 19)] }];
    await renderMemory(selectedAgent());
    box = area();
    if (box) box.value = 'loaded morning text plus a typo fix';
    script = [{ status: 409, body: { error: 'memory_changed',
      detail: 'this memory changed since you opened it' } }];
    btn = elMemory.querySelector('.memory-save');
    await saveBlock('save-check', 'notes', box, elMemory.querySelector('.memory-meta'), btn);
    script = [{ status: 200, body: [one('the being wrote this later', 26)] }];
    reload = elMemory.querySelectorAll('.memory-save').filter(function (b) {
      return b.textContent === 'Reload';
    })[0];
    if (reload) await reload.click();
    script = [{ status: 409, body: { error: 'memory_changed',
      detail: 'this memory changed since you opened it' } }];
    saveBtn = elMemory.querySelectorAll('.memory-save').filter(function (b) {
      return b.textContent === 'Save';
    })[0];
    await saveBlock('save-check', 'notes', box, elMemory.querySelector('.memory-meta'), saveBtn);
    saves = calls.filter(function (c) { return c.url === '/api/memory' && c.method === 'POST'; });
    out.merge.again = saves.length ? saves[saves.length - 1].body : null;
    out.merge.againNote = textOf('.memory-error');
    out.merge.againKept = box.value;

    elMemory.children = [];
    script = [{ status: 200, body: [one('loaded morning text', 19)] }];
    await renderMemory(selectedAgent());
    box = area();
    script = [{ status: 409, body: { error: 'over_limit', chars: 2100, limit: 2000,
      detail: 'value would exceed the fresh limit (2100 > 2000 chars)' } }];
    btn = elMemory.querySelector('.memory-save');
    await saveBlock('save-check', 'notes', box, elMemory.querySelector('.memory-meta'), btn);
    out.overLimit = textOf('.memory-error');

    elMemory.children = [];
    script = [{ status: 200, body: [one('loaded morning text', 19)] }];
    await renderMemory(selectedAgent());
    box = area();
    script = [{ status: 409, body: { error: 'agent_busy',
      message: 'agent is busy — try again after the current turn completes.' } }];
    btn = elMemory.querySelector('.memory-save');
    await saveBlock('save-check', 'notes', box, elMemory.querySelector('.memory-meta'), btn);
    out.busyLine = textOf('.memory-error');

    elMemory.children = [];
    script = [{ status: 200, body: [one('loaded morning text', 19)] }];
    await renderMemory(selectedAgent());
    box = area();
    script = [{ status: 409, body: { error: 'turn_unresolved', status: 'turn_unresolved',
      message: 'being is recovering its previous answer after an interruption; nothing was changed' } }];
    btn = elMemory.querySelector('.memory-save');
    await saveBlock('save-check', 'notes', box, elMemory.querySelector('.memory-meta'), btn);
    out.unresolvedLine = textOf('.memory-error');
    out.unresolvedKept = box.value;

    elMemory.children = [];
    script = [{ status: 200, body: [one('loaded morning text', 19)] }];
    await renderMemory(selectedAgent());
    box = area();
    script = [{ status: 409, body: { error: 'reload_required',
      detail: 'reload this page before saving this memory' } }];
    btn = elMemory.querySelector('.memory-save');
    await saveBlock('save-check', 'notes', box, elMemory.querySelector('.memory-meta'), btn);
    out.reloadRequired = textOf('.memory-error');

    elMemory.children = [];
    script = [{ status: 200, body: [one('loaded morning text', 19)] }];
    await renderMemory(selectedAgent());
    box = area();
    script = [{ status: 409, body: { error: 'not_saved',
      detail: 'the memory was not saved — the stored text does not match',
      chars_used: 4, saved: false } }];
    btn = elMemory.querySelector('.memory-save');
    await saveBlock('save-check', 'notes', box, elMemory.querySelector('.memory-meta'), btn);
    out.notSaved = textOf('.memory-error');
  } catch (err) {
    out.merge.error = String(err && err.stack || err);
  }
  out.detached = {};
  try {
    function blockOf(value, chars) {
      return { label: 'notes', value: value, limit: 2000, chars_used: chars, read_only: false };
    }
    function lastPost() {
      var posts = calls.filter(function (c) {
        return c.url === '/api/memory' && c.method === 'POST';
      });
      return posts.length ? posts[posts.length - 1].body : null;
    }
    function saveBtn() {
      return elMemory.querySelectorAll('.memory-save').filter(function (b) {
        return b.textContent === 'Save';
      })[0];
    }
    function reloadBtn() {
      return elMemory.querySelectorAll('.memory-save').filter(function (b) {
        return b.textContent === 'Reload';
      })[0];
    }
    var OPENED = 'loaded morning text';
    var DRAFT = 'loaded morning text plus a typo fix';
    var UNSEEN = 'the being wrote this later';
    var LATER = 'a later memory line';
    var changed = { status: 409, body: { error: 'memory_changed',
      detail: 'this memory changed since you opened it' } };
    elMemory.children = [];
    selectedAgentId = 'save-check';
    script = [{ status: 200, body: [blockOf(OPENED, 19)] }];
    await renderMemory(selectedAgent());
    var box = area();
    var openedSha = await observedSha(box);
    if (box) box.value = DRAFT;
    script = [changed];
    await saveBlock('save-check', 'notes', box, elMemory.querySelector('.memory-meta'), saveBtn());
    var firstErr = elMemory.querySelector('.memory-error');
    script = [{ status: 200, defer: true, body: [blockOf(UNSEEN, 26)] }];
    var pReload = reloadBtn().click();
    var idReload = calls[calls.length - 1].deferId;
    script = [changed];
    await saveBlock('save-check', 'notes', box, elMemory.querySelector('.memory-meta'), saveBtn());
    var secondSave = lastPost();
    releaseFetch(idReload);
    await pReload;
    var liveCurrent = elMemory.querySelector('.memory-current');
    var detachedView = firstErr ? firstErr.querySelector('.memory-value') : null;
    out.detached = {
      secondSha: secondSave ? secondSave.loaded_sha : null,
      openedSha: openedSha,
      shaAfterLate: await observedSha(box),
      comparisonVisible: !!liveCurrent,
      oldErrorDetached: !firstErr.parent,
      detachedValue: detachedView ? detachedView.value : null,
      draft: box.value,
    };
    script = [changed];
    await saveBlock('save-check', 'notes', box, elMemory.querySelector('.memory-meta'), saveBtn());
    out.detached.finalSave = lastPost();
    try {
      script = [{ status: 200, body: [blockOf(UNSEEN, 26)] }];
      var liveReload = reloadBtn();
      if (liveReload) await liveReload.click();
      var shown = currentView();
      out.detached.visibleShown = !!(shown && shown.value === UNSEEN
        && elMemory.contains(shown));
      out.detached.shaAfterVisible = await observedSha(box);
      out.detached.noteAfterVisible = textOf('.memory-error');
      script = [{ status: 200, body: { ok: true, label: 'notes', chars_used: 48 } }];
      await saveBlock('save-check', 'notes', box, elMemory.querySelector('.memory-meta'), saveBtn());
      out.detached.visibleSave = lastPost();
    } catch (err) {
      out.detached.visibleError = String(err && err.stack || err);
    }
  } catch (err) {
    out.detached.error = String(err && err.stack || err);
  }
  out.reloadRace = {};
  try {
    function blockOf(value, chars) {
      return { label: 'notes', value: value, limit: 2000, chars_used: chars, read_only: false };
    }
    function lastPost() {
      var posts = calls.filter(function (c) {
        return c.url === '/api/memory' && c.method === 'POST';
      });
      return posts.length ? posts[posts.length - 1].body : null;
    }
    var OPENED = 'loaded morning text';
    var DRAFT = 'loaded morning text plus a typo fix';
    var UNSEEN = 'the being wrote this later';
    var LATER = 'a later memory line';
    var FRESH = 'fresh load text';
    var changed = { status: 409, body: { error: 'memory_changed',
      detail: 'this memory changed since you opened it' } };
    elMemory.children = [];
    selectedAgentId = 'save-check';
    script = [{ status: 200, body: [blockOf(OPENED, 19)] }];
    await renderMemory(selectedAgent());
    var box = area();
    if (box) box.value = DRAFT;
    script = [changed];
    var btn = elMemory.querySelector('.memory-save');
    await saveBlock('save-check', 'notes', box, elMemory.querySelector('.memory-meta'), btn);
    script = [
      { status: 200, defer: true, body: [blockOf(UNSEEN, 26)] },
      { status: 200, defer: true, body: [blockOf(LATER, 20)] },
    ];
    var reload = elMemory.querySelectorAll('.memory-save').filter(function (b) {
      return b.textContent === 'Reload';
    })[0];
    var pOld = reload.click();
    var idOld = calls[calls.length - 1].deferId;
    var pNew = reload.click();
    var idNew = calls[calls.length - 1].deferId;
    releaseFetch(idNew);
    await pNew;
    var newestView = currentView();
    out.reloadRace.newestShown = newestView ? newestView.value : null;
    out.reloadRace.shaAfterNewest = await observedSha(box);
    releaseFetch(idOld);
    await pOld;
    var olderView = currentView();
    out.reloadRace.afterOlderShown = olderView ? olderView.value : null;
    out.reloadRace.shaAfterOlder = await observedSha(box);

    elMemory.children = [];
    script = [{ status: 200, body: [blockOf(OPENED, 19)] }];
    await renderMemory(selectedAgent());
    box = area();
    if (box) box.value = DRAFT;
    script = [changed];
    btn = elMemory.querySelector('.memory-save');
    await saveBlock('save-check', 'notes', box, elMemory.querySelector('.memory-meta'), btn);
    script = [{ status: 200, body: [blockOf(UNSEEN, 26)] }];
    reload = elMemory.querySelectorAll('.memory-save').filter(function (b) {
      return b.textContent === 'Reload';
    })[0];
    if (reload) await reload.click();
    script = [{ status: 200, defer: true, body: [blockOf(LATER, 20)] }];
    reload = elMemory.querySelectorAll('.memory-save').filter(function (b) {
      return b.textContent === 'Reload';
    })[0];
    var pLate = reload.click();
    var idLate = calls[calls.length - 1].deferId;
    var repUse = elMemory.querySelectorAll('.memory-save').filter(function (b) {
      return b.textContent === 'Replace my text with the current memory';
    })[0];
    if (repUse) await repUse.click();
    releaseFetch(idLate);
    await pLate;
    out.reloadRace.shaAfterReplaceRace = await observedSha(box);
    out.reloadRace.textAfterReplaceRace = box.value;
    out.reloadRace.unseenAfterReplace = !!elMemory.querySelector('.memory-current');

    elMemory.children = [];
    script = [{ status: 200, body: [blockOf(OPENED, 19)] }];
    await renderMemory(selectedAgent());
    box = area();
    var oldBox = box;
    var oldWrap = wrapOf(box);
    if (box) box.value = DRAFT;
    script = [changed];
    btn = elMemory.querySelector('.memory-save');
    await saveBlock('save-check', 'notes', box, elMemory.querySelector('.memory-meta'), btn);
    script = [{ status: 200, defer: true, body: [blockOf(UNSEEN, 26)] }];
    reload = elMemory.querySelectorAll('.memory-save').filter(function (b) {
      return b.textContent === 'Reload';
    })[0];
    var pLoad = reload.click();
    var idLoad = calls[calls.length - 1].deferId;
    script = [{ status: 200, body: [blockOf(FRESH, 15)] }];
    await renderMemory(selectedAgent());
    releaseFetch(idLoad);
    await pLoad;
    out.reloadRace.oldShaAfterLoad = await observedShaFromWrap(oldWrap, oldBox);
    out.reloadRace.liveAfterLoad = area() ? area().value : null;
    out.reloadRace.liveShaAfterLoad = await observedSha(area());
    out.reloadRace.loadShowedUnseen = !!elMemory.querySelector('.memory-current');
  } catch (err) {
    out.reloadRace.error = String(err && err.stack || err);
  }
  out.metaRefresh = {};
  try {
    function blockMeta(value, limit, readOnly) {
      return { label: 'notes', value: value, limit: limit,
               chars_used: value.length, read_only: readOnly };
    }
    function snapMeta() {
      var box = area();
      var meta = elMemory.querySelector('.memory-meta');
      var saves = elMemory.querySelectorAll('.memory-save');
      return {
        limit: meta ? String(meta.dataset.limit) : null,
        text: meta ? meta.textContent : null,
        readOnly: meta ? (meta.dataset.readOnly || '') : null,
        disabled: box ? box.disabled === true : null,
        save: saves.some(function (b) { return b.textContent === 'Save'; }),
        value: box ? box.value : null,
      };
    }
    elMemory.children = [];
    selectedAgentId = 'save-check';
    script = [{ status: 200, body: [blockMeta('loaded morning text', 2000, false)] }];
    await renderMemory(selectedAgent());
    script = [{ status: 200, body: [blockMeta('loaded morning text', 100, true)] }];
    await refreshMemoryIfClean();
    out.metaRefresh.tightened = snapMeta();
    elMemory.children = [];
    script = [{ status: 200, body: [blockMeta('loaded morning text', 2000, false)] }];
    await renderMemory(selectedAgent());
    script = [{ status: 200, body: [blockMeta('loaded morning text', 100, false)] }];
    await refreshMemoryIfClean();
    out.metaRefresh.limitOnly = snapMeta();
    elMemory.children = [];
    script = [{ status: 200, body: [blockMeta('loaded morning text', 2000, true)] }];
    await renderMemory(selectedAgent());
    script = [{ status: 200, body: [blockMeta('loaded morning text', 2000, false)] }];
    await refreshMemoryIfClean();
    out.metaRefresh.madeEditable = snapMeta();
  } catch (err) {
    out.metaRefresh.error = String(err && err.stack || err);
  }
  out.emptyRefresh = {};
  try {
    elMemory.children = [];
    selectedAgentId = 'save-check';
    elMemoryDisclosure.hidden = true;
    script = [{ status: 200, body: [] }];
    await renderMemory(selectedAgent());
    out.emptyRefresh.afterEmpty = elMemoryDisclosure.hidden === true
      && area() === null;
    script = [{ status: 200, body: [
      { label: 'notes', value: 'attached later', limit: 2000, chars_used: 14, read_only: false }
    ] }];
    await refreshMemoryIfClean();
    out.emptyRefresh.panelHidden = elMemoryDisclosure.hidden === true;
    out.emptyRefresh.hasTextarea = !!area();
    out.emptyRefresh.value = area() ? area().value : null;
  } catch (err) {
    out.emptyRefresh.error = String(err && err.stack || err);
  }
  out.fix3 = {};
  try {
    var realTimeout = require('timers').setTimeout;
    function waitTick() {
      return new Promise(function (resolve) { realTimeout(resolve, 0); });
    }
    async function deferredId(pred) {
      for (var spin = 0; spin < 40; spin++) {
        var last = calls[calls.length - 1];
        if (last && last.deferId && (!pred || pred(last))) return last.deferId;
        await waitTick();
      }
      throw new Error('harness: deferred fetch did not start');
    }
    function blockOf3(label, value) {
      return { label: label, value: value, limit: 2000,
               chars_used: value.length, read_only: false };
    }
    function lastPost() {
      var posts = calls.filter(function (c) {
        return c.url === '/api/memory' && c.method === 'POST';
      });
      return posts.length ? posts[posts.length - 1].body : null;
    }
    function saveBtnFor(label) {
      return elMemory.querySelectorAll('.memory-save').filter(function (b) {
        return b.textContent === 'Save' && b.dataset.label === label;
      })[0];
    }
    function reloadBtnFor(label) {
      var draft = draftFor(label);
      var wrap = wrapOf(draft);
      if (!wrap) return null;
      var buttons = wrap.querySelectorAll('.memory-save');
      for (var i = 0; i < buttons.length; i++) {
        if (buttons[i].textContent === 'Reload') return buttons[i];
      }
      return null;
    }
    function replaceBtnFor(label) {
      var draft = draftFor(label);
      var wrap = wrapOf(draft);
      if (!wrap) return null;
      var buttons = wrap.querySelectorAll('.memory-save');
      for (var i = 0; i < buttons.length; i++) {
        if (buttons[i].textContent === 'Replace my text with the current memory') return buttons[i];
      }
      return null;
    }
    function draftFor(label) {
      var drafts = elMemory.querySelectorAll('textarea');
      for (var i = 0; i < drafts.length; i++) {
        if (drafts[i].dataset && drafts[i].dataset.label === label && !drafts[i].readOnly) {
          return drafts[i];
        }
      }
      return null;
    }
    function metaFor(label) {
      var draft = draftFor(label);
      var wrap = wrapOf(draft);
      return wrap ? wrap.querySelector('.memory-meta') : null;
    }
    var changed = { status: 409, body: { error: 'memory_changed',
      detail: 'this memory changed since you opened it' } };
    var OPENED = 'loaded morning text';
    var DRAFT = 'loaded morning text plus a typo fix';
    var OTHER = 'the being wrote this later';
    var EXTRA = 'loaded morning text plus a typo fix and more';
    elMemory.children = [];
    selectedAgentId = 'save-check';
    script = [{ status: 200, body: [blockOf3('notes', OPENED)] }];
    await renderMemory(selectedAgent());
    var box = area();
    if (box) box.value = DRAFT;
    script = [changed];
    await saveBlock('save-check', 'notes', box, elMemory.querySelector('.memory-meta'),
      elMemory.querySelector('.memory-save'));
    script = [{ status: 200, body: [blockOf3('notes', OTHER)] }];
    var reload = elMemory.querySelectorAll('.memory-save').filter(function (b) {
      return b.textContent === 'Reload';
    })[0];
    if (reload) await reload.click();
    box.value = 'too long for a moment';
    script = [{ status: 409, body: { error: 'over_limit', chars: 2100, limit: 2000,
      detail: 'value would exceed the fresh limit (2100 > 2000 chars)' } }];
    await saveBlock('save-check', 'notes', box, elMemory.querySelector('.memory-meta'),
      elMemory.querySelectorAll('.memory-save').filter(function (b) {
        return b.textContent === 'Save';
      })[0]);
    var refusedView = currentView();
    out.fix3.afterRefusal = {
      comparison: !!elMemory.querySelector('.memory-current'),
      shown: refusedView ? refusedView.value : null,
      note: textOf('.memory-error'),
    };
    box.value = 'shortened draft';
    out.fix3.atRetry = {
      comparison: !!elMemory.querySelector('.memory-current'),
      shown: currentView() ? currentView().value : null,
    };
    script = [{ status: 200, body: { ok: true, label: 'notes', chars_used: 15 } }];
    await saveBlock('save-check', 'notes', box, elMemory.querySelector('.memory-meta'),
      elMemory.querySelectorAll('.memory-save').filter(function (b) {
        return b.textContent === 'Save';
      })[0]);
    out.fix3.retry = lastPost();

    elMemory.children = [];
    script = [{ status: 200, body: [blockOf3('notes', OPENED)] }];
    await renderMemory(selectedAgent());
    box = area();
    box.value = DRAFT;
    script = [{ status: 200, defer: true, body: { ok: true, label: 'notes', chars_used: 35 } }];
    var pSave = saveBlock('save-check', 'notes', box, elMemory.querySelector('.memory-meta'),
      elMemory.querySelector('.memory-save'));
    var idSave = await deferredId(function (c) { return c.url === '/api/memory'; });
    box.value = EXTRA;
    releaseFetch(idSave);
    await pSave;
    out.fix3.typedDuring = {
      sha: await observedSha(box),
      loaded: observedLoaded(box),
      dirty: memoryPanelDirty(),
      draft: box.value,
      storedSha: box.dataset ? (box.dataset.loadedSha || null) : null,
    };
    script = [{ status: 200, body: { ok: true, label: 'notes', chars_used: 48 } }];
    await saveBlock('save-check', 'notes', box, elMemory.querySelector('.memory-meta'),
      elMemory.querySelector('.memory-save'));
    out.fix3.typedNext = lastPost();

    elMemory.children = [];
    script = [{ status: 200, body: [
      blockOf3('alpha', 'alpha loaded'), blockOf3('beta', 'beta loaded')
    ] }];
    await renderMemory(selectedAgent());
    var alpha = draftFor('alpha');
    var beta = draftFor('beta');
    alpha.value = 'alpha draft';
    script = [changed];
    await saveBlock('save-check', 'alpha', alpha, metaFor('alpha'), saveBtnFor('alpha'));
    script = [{ status: 200, defer: true, body: [
      blockOf3('alpha', 'alpha current'), blockOf3('beta', 'beta loaded')
    ] }];
    var pAlpha = reloadBtnFor('alpha').click();
    var idAlpha = calls[calls.length - 1].deferId;
    beta.value = 'beta edit';
    script = [{ status: 200, body: { ok: true, label: 'beta', chars_used: 9 } }];
    await saveBlock('save-check', 'beta', beta, metaFor('beta'), saveBtnFor('beta'));
    releaseFetch(idAlpha);
    await pAlpha;
    var alphaBox = wrapOf(alpha) ? wrapOf(alpha).querySelector('.memory-current') : null;
    var alphaView = alphaBox ? alphaBox.querySelector('.memory-value') : null;
    out.fix3.crossSave = alphaView ? alphaView.value : null;

    elMemory.children = [];
    script = [{ status: 200, body: [
      blockOf3('alpha', 'alpha loaded'), blockOf3('beta', 'beta loaded')
    ] }];
    await renderMemory(selectedAgent());
    alpha = draftFor('alpha');
    beta = draftFor('beta');
    beta.value = 'beta draft';
    script = [changed];
    await saveBlock('save-check', 'beta', beta, metaFor('beta'), saveBtnFor('beta'));
    script = [{ status: 200, body: [
      blockOf3('alpha', 'alpha loaded'), blockOf3('beta', 'beta current')
    ] }];
    var betaReload = reloadBtnFor('beta');
    if (betaReload) await betaReload.click();
    alpha.value = 'alpha draft';
    script = [changed];
    await saveBlock('save-check', 'alpha', alpha, metaFor('alpha'), saveBtnFor('alpha'));
    script = [{ status: 200, defer: true, body: [
      blockOf3('alpha', 'alpha current'), blockOf3('beta', 'beta current')
    ] }];
    pAlpha = reloadBtnFor('alpha').click();
    idAlpha = calls[calls.length - 1].deferId;
    var betaReplace = replaceBtnFor('beta');
    if (betaReplace) await betaReplace.click();
    releaseFetch(idAlpha);
    await pAlpha;
    alphaBox = wrapOf(alpha) ? wrapOf(alpha).querySelector('.memory-current') : null;
    alphaView = alphaBox ? alphaBox.querySelector('.memory-value') : null;
    out.fix3.crossReplace = alphaView ? alphaView.value : null;

    elMemory.children = [];
    script = [{ status: 200, body: [blockOf3('notes', OPENED)] }];
    await renderMemory(selectedAgent());
    box = area();
    script = [changed];
    await saveBlock('save-check', 'notes', box, elMemory.querySelector('.memory-meta'),
      elMemory.querySelector('.memory-save'));
    script = [{ status: 200, defer: true, body: [blockOf3('notes', OTHER)] }];
    var pClean = elMemory.querySelectorAll('.memory-save').filter(function (b) {
      return b.textContent === 'Reload';
    })[0].click();
    var idClean = calls[calls.length - 1].deferId;
    script = [{ status: 500, body: {} }];
    var pFail = refreshMemoryIfClean();
    if (pFail && pFail.then) await pFail;
    releaseFetch(idClean);
    await pClean;
    out.fix3.afterFailedRefresh = currentView() ? currentView().value : null;

    elMemory.children = [];
    script = [{ status: 200, body: [blockOf3('notes', OPENED)] }];
    await renderMemory(selectedAgent());
    box = area();
    script = [{ status: 200, defer: true, body: [blockOf3('notes', 'from the refresh before save')] }];
    var pRef = refreshMemoryIfClean();
    var idRef = calls[calls.length - 1].deferId;
    box.value = 'saved during the refresh';
    script = [{ status: 200, body: { ok: true, label: 'notes', chars_used: 24 } }];
    await saveBlock('save-check', 'notes', box, elMemory.querySelector('.memory-meta'),
      elMemory.querySelector('.memory-save'));
    releaseFetch(idRef);
    await pRef;
    out.fix3.refreshAcrossSave = {
      value: box.value,
      sha: await observedSha(box),
      live: area() ? area().value : null,
    };
  } catch (err) {
    out.fix3.error = String(err && err.stack || err);
  }
  out.fix4 = {};
  try {
    var realTimeout = require('timers').setTimeout;
    function waitTick() {
      return new Promise(function (resolve) { realTimeout(resolve, 0); });
    }
    function blockOf4(label, value) {
      return { label: label, value: value, limit: 2000,
               chars_used: value.length, read_only: false };
    }
    function saveButton(label) {
      return elMemory.querySelectorAll('.memory-save').filter(function (b) {
        return b.dataset && b.dataset.label === label;
      })[0];
    }
    function buttonNamed(text) {
      return elMemory.querySelectorAll('.memory-save').filter(function (b) {
        return b.textContent === text;
      })[0];
    }
    var changed4 = { status: 409, body: { error: 'memory_changed',
      detail: 'this memory changed since you opened it' } };
    async function missingSecondReload(list) {
      elMemory.children = [];
      elMemoryDisclosure.hidden = false;
      selectedAgentId = 'save-check';
      script = [{ status: 200, body: [blockOf4('notes', 'block A')] }];
      await renderMemory(selectedAgent());
      var box = area();
      box.value = 'CARE-DRAFT';
      script = [changed4];
      await saveBlock('save-check', 'notes', box, elMemory.querySelector('.memory-meta'),
        saveButton('notes'));
      script = [{ status: 200, body: [blockOf4('notes', 'block B')] }];
      await buttonNamed('Reload').click();
      script = [{ status: 200, body: list }];
      await buttonNamed('Reload').click();
      var shown = elMemory.querySelectorAll('.memory-shown');
      var snap = {
        draft: box.value,
        shownNodes: shown.length,
        shownText: shown.length ? String(shown[0].textContent || '') : null,
        dirty: memoryPanelDirty(),
        note: textOf('.memory-error'),
      };
      var before = calls.length;
      script = [{ status: 200, body: list }];
      var pref = refreshMemoryIfClean();
      if (pref && pref.then) await pref;
      snap.refreshFetched = calls.length !== before;
      snap.live = area() ? area().value : null;
      snap.hidden = elMemoryDisclosure.hidden === true;
      return snap;
    }
    out.fix4.missingEmpty = await missingSecondReload([]);
    out.fix4.missingOther = await missingSecondReload([
      blockOf4('other', 'other text')
    ]);

    elMemory.children = [];
    elMemoryDisclosure.hidden = false;
    script = [{ status: 200, body: [blockOf4('notes', 'block A')] }];
    await renderMemory(selectedAgent());
    var box = area();
    box.value = 'CARE-DRAFT';
    script = [changed4];
    await saveBlock('save-check', 'notes', box, elMemory.querySelector('.memory-meta'),
      saveButton('notes'));
    script = [{ status: 200, body: [blockOf4('notes', 'current memory text')] }];
    await buttonNamed('Reload').click();
    var replace = buttonNamed('Replace my text with the current memory');
    var saveBtn = saveButton('notes');
    script = [{ status: 200, defer: true, body: { ok: true, label: 'notes', chars_used: 10 } }];
    var mark = calls.length;
    var pSave = saveBlock('save-check', 'notes', box, elMemory.querySelector('.memory-meta'),
      saveBtn);
    var idSave = null;
    for (var spin = 0; spin < 40; spin++) {
      var last = calls[calls.length - 1];
      if (calls.length > mark && last && last.deferId) { idSave = last.deferId; break; }
      await waitTick();
    }
    out.fix4.replaceDuringSave = {
      saving: saveBtn.textContent,
      disabled: replace ? replace.disabled === true : false,
      draft: box.value,
      shown: currentView() ? currentView().value : null,
    };
    if (replace) await replace.click();
    out.fix4.replaceDuringSave.afterClick = box.value;
    out.fix4.replaceDuringSave.shownAfter = currentView() ? currentView().value : null;
    if (idSave) releaseFetch(idSave);
    await pSave;

    var queuedTimers = [];
    var prevTimeout = globalThis.setTimeout;
    globalThis.setTimeout = function (fn) {
      queuedTimers.push(fn);
      return queuedTimers.length;
    };
    function fireTimers() {
      var batch = queuedTimers.slice();
      queuedTimers = [];
      for (var ti = 0; ti < batch.length; ti++) batch[ti]();
    }
    var realSha = sha256Hex;
    var hashWaiters = [];
    sha256Hex = function (text) {
      return new Promise(function (resolve, reject) {
        hashWaiters.push(function () {
          Promise.resolve(realSha(text)).then(resolve, reject);
        });
      });
    };
    function releaseOneHash() {
      var fn = hashWaiters.shift();
      if (fn) fn();
    }
    elMemory.children = [];
    script = [{ status: 200, body: [blockOf4('notes', 'opened text')] }];
    await renderMemory(selectedAgent());
    box = area();
    box.value = 'typed once';
    saveBtn = saveButton('notes');
    var postsBefore = calls.filter(function (c) {
      return c.url === '/api/memory' && c.method === 'POST';
    }).length;
    script = [
      { status: 200, defer: true, body: { ok: true, label: 'notes', chars_used: 10 } },
      { status: 200, defer: true, body: { ok: true, label: 'notes', chars_used: 10 } },
    ];
    var mark = calls.length;
    var pFirst = saveBlock('save-check', 'notes', box, elMemory.querySelector('.memory-meta'),
      saveBtn);
    var pSecond = saveBlock('save-check', 'notes', box, elMemory.querySelector('.memory-meta'),
      saveBtn);
    releaseOneHash();
    await waitTick();
    await waitTick();
    var started = calls.slice(mark).filter(function (c) { return c.deferId; });
    releaseOneHash();
    await waitTick();
    await waitTick();
    started = calls.slice(mark).filter(function (c) { return c.deferId; });
    if (started[0]) releaseFetch(started[0].deferId);
    await waitTick();
    if (started[1]) releaseFetch(started[1].deferId);
    await pFirst;
    if (pSecond && pSecond.then) await pSecond;
    fireTimers();
    var postsAfter = calls.filter(function (c) {
      return c.url === '/api/memory' && c.method === 'POST';
    }).length;
    out.fix4.doubleClick = {
      posts: postsAfter - postsBefore,
      text: saveBtn.textContent,
      disabled: saveBtn.disabled === true,
      panelSaving: memoryPanelSaving(),
    };
    elMemory.children = [];
    script = [{ status: 200, body: [blockOf4('notes', 'opened text')] }];
    await renderMemory(selectedAgent());
    box = area();
    saveBtn = saveButton('notes');
    hashWaiters = [];
    var pSwap = saveBlock('save-check', 'notes', box, elMemory.querySelector('.memory-meta'),
      saveBtn);
    script = [{ status: 200, body: [blockOf4('notes', 'replaced panel')] }];
    await renderMemory(selectedAgent());
    var postsSwap = calls.filter(function (c) {
      return c.url === '/api/memory' && c.method === 'POST';
    }).length;
    script = [{ status: 200, body: { ok: true, label: 'notes', chars_used: 10 } }];
    releaseOneHash();
    await waitTick();
    await waitTick();
    if (pSwap && pSwap.then) await pSwap;
    var postsSwapAfter = calls.filter(function (c) {
      return c.url === '/api/memory' && c.method === 'POST';
    }).length;
    out.fix4.hashSwap = { posted: postsSwapAfter !== postsSwap };
    sha256Hex = realSha;
    globalThis.setTimeout = prevTimeout;

    elMemory.children = [];
    elMemoryDisclosure.hidden = false;
    selectedAgentId = 'save-check';
    script = [{ status: 200, body: [blockOf4('notes', 'A from open')] }];
    await renderMemory(selectedAgent());
    box = area();
    script = [changed4];
    await saveBlock('save-check', 'notes', box, elMemory.querySelector('.memory-meta'),
      saveButton('notes'));
    script = [{ status: 200, defer: true, body: [blockOf4('notes', 'B1 from earlier refresh')] }];
    var pOlder = refreshMemoryIfClean();
    var idOlder = calls[calls.length - 1].deferId;
    script = [{ status: 200, body: [blockOf4('notes', 'B2 from later Reload')] }];
    await buttonNamed('Reload').click();
    await buttonNamed('Replace my text with the current memory').click();
    out.fix4.refreshAcrossReplace = { replaced: area() ? area().value : null };
    releaseFetch(idOlder);
    if (pOlder && pOlder.then) await pOlder;
    out.fix4.refreshAcrossReplace.after = area() ? area().value : null;

    elMemory.children = [];
    script = [{ status: 200, body: [blockOf4('notes', 'A from open')] }];
    await renderMemory(selectedAgent());
    box = area();
    script = [changed4];
    await saveBlock('save-check', 'notes', box, elMemory.querySelector('.memory-meta'),
      saveButton('notes'));
    script = [{ status: 200, defer: true, body: [blockOf4('notes', 'B2 from later Reload')] }];
    var pRel = buttonNamed('Reload').click();
    var idRel = calls[calls.length - 1].deferId;
    script = [{ status: 200, defer: true, body: [blockOf4('notes', 'refresh during reload')] }];
    var pDuring = refreshMemoryIfClean();
    var idDuring = calls[calls.length - 1].deferId;
    releaseFetch(idRel);
    await pRel;
    out.fix4.reloadSurvivedRefresh = currentView() ? currentView().value : null;
    releaseFetch(idDuring);
    if (pDuring && pDuring.then) await pDuring;

    queuedTimers = [];
    prevTimeout = globalThis.setTimeout;
    globalThis.setTimeout = function (fn) {
      queuedTimers.push(fn);
      return queuedTimers.length;
    };
    elMemory.children = [];
    script = [{ status: 200, body: [blockOf4('notes', 'opened text')] }];
    await renderMemory(selectedAgent());
    box = area();
    box.value = 'typed once';
    saveBtn = saveButton('notes');
    script = [{ status: 200, body: { ok: true, label: 'notes', chars_used: 10 } }];
    await saveBlock('save-check', 'notes', box, elMemory.querySelector('.memory-meta'), saveBtn);
    var oldTimers = queuedTimers.slice();
    queuedTimers = [];
    script = [{ status: 200, defer: true, body: { ok: true, label: 'notes', chars_used: 10 } }];
    mark = calls.length;
    var pAgain = saveBlock('save-check', 'notes', box, elMemory.querySelector('.memory-meta'),
      saveBtn);
    var idAgain = null;
    for (spin = 0; spin < 40; spin++) {
      last = calls[calls.length - 1];
      if (calls.length > mark && last && last.deferId) { idAgain = last.deferId; break; }
      await waitTick();
    }
    for (ti = 0; ti < oldTimers.length; ti++) oldTimers[ti]();
    out.fix4.savedTimer = {
      during: saveBtn.textContent,
      panelSaving: memoryPanelSaving(),
      disabled: saveBtn.disabled === true,
    };
    if (idAgain) releaseFetch(idAgain);
    if (pAgain && pAgain.then) await pAgain;
    fireTimers();
    out.fix4.savedTimer.after = saveBtn.textContent;
    globalThis.setTimeout = prevTimeout;
  } catch (err) {
    out.fix4.error = String(err && err.stack || err);
  }
  // L-L8 — the answer to a save arrives after the Steward moved to another
  // being: a save that did not happen is said in the cue line, with the
  // being and the memory named; one that did happen says nothing.
  out.ll8 = {};
  try {
    async function lateAnswer(answer, switchAway) {
      cueLines.length = 0;
      elMemory.children = [];
      selectedAgentId = 'save-check';
      script = [{ status: 200, body: [
        { label: 'notes', value: 'opened text', limit: 2000, chars_used: 11, read_only: false }] }];
      await renderMemory(selectedAgent());
      var box = area();
      box.value = 'opened text plus an edit';
      var btn = elMemory.querySelector('.memory-save');
      script = [{ status: answer.status, defer: true, body: answer.body }];
      var mark = calls.length;
      var p = saveBlock('save-check', 'notes', box, elMemory.querySelector('.memory-meta'), btn);
      var id = null;
      for (var i = 0; i < 50 && !id; i++) {
        var last = calls[calls.length - 1];
        if (calls.length > mark && last && last.deferId) id = last.deferId;
        else await new Promise(function (r) { setImmediate(r); });
      }
      if (switchAway) selectedAgentId = 'other-being';
      if (id) releaseFetch(id);
      await p;
      var res = { cue: cueLines.slice(), note: textOf('.memory-error'), sent: !!id };
      selectedAgentId = 'save-check';
      return res;
    }
    var failed = { status: 500, body: { detail: 'memory save failed (ref: ab12cd34)\nSECOND-LINE' } };
    var busy = { status: 409, body: { error: 'agent_busy' } };
    var changed8 = { status: 409, body: { error: 'memory_changed' } };
    var fine = { status: 200, body: { ok: true, label: 'notes', chars_used: 24 } };
    out.ll8.failedAway = await lateAnswer(failed, true);
    out.ll8.busyAway = await lateAnswer(busy, true);
    out.ll8.changedAway = await lateAnswer(changed8, true);
    out.ll8.fineAway = await lateAnswer(fine, true);
    out.ll8.failedHere = await lateAnswer(failed, false);
  } catch (err) {
    out.ll8.error = String(err && err.stack || err);
  }
  console.log(JSON.stringify(out));
})().catch(function (err) {
  console.log(JSON.stringify({ thrown: String(err && err.stack || err) }));
});
"""


def run_page() -> None:
    print("Page — index.html memory panel")
    page = (REPO / "index.html").read_text(encoding="utf-8")
    names = ("sha256Hex", "normMemoryText", "blockWrap", "shownMemoryNode",
             "shownText", "digestOfShown", "installShownHolder",
             "publishShownBox", "replaceShownText", "inMemoryTree",
             "bumpReload", "shownMemoryMatches", "renderMemory", "renderMeta",
             "clearMemoryNote", "showMemoryNote", "showCurrentMemory",
             "showChangedMemory", "saveBlock", "memoryPanelDirty",
             "memoryPanelSaving", "refreshMemoryIfClean", "reloadAnswerLive",
             "saveAnswerLive")
    parts = {n: _extract(page, n) for n in names}
    start = page.find("if (evt.event_type === 'turn_result')")
    end = page.find("if (evt.event_type === 'stop_reason')", start)
    turn = page[start:end] if start >= 0 and end > start else ""
    check("P0 a completed Lounge turn refreshes a clean memory panel",
          "refreshMemoryIfClean" in turn and "return true;" in turn,
          "turn_result branch does not call refreshMemoryIfClean")

    node = shutil.which("node")
    if not node:
        check("P0b node is available to drive the page", False, "node not on PATH")
        return
    work = Path(tempfile.mkdtemp(prefix="hearth-memory-save-"))
    try:
        script = work / "memory_save.js"
        gen = ""
        if "let memoryLoadGen = 0;" in page:
            gen += "let memoryLoadGen = 0;\n"
        if "let memorySaveGen = 0;" in page:
            gen += "let memorySaveGen = 0;\n"
        if "let memoryPanelRev = 0;" in page:
            gen += "let memoryPanelRev = 0;\n"
        body = _PRELUDE + gen + "\n".join(p for p in parts.values() if p) + _HARNESS
        script.write_text(body, encoding="utf-8")
        proc = subprocess.run([node, str(script)], capture_output=True, text=True,
                               timeout=30)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    if proc.returncode != 0:
        check("P1 the page harness ran", False, (proc.stderr or "")[-400:])
        return
    try:
        out = json.loads(proc.stdout.strip().splitlines()[-1])
    except (json.JSONDecodeError, IndexError) as exc:
        check("P1 the page harness printed a result", False, f"{exc} {proc.stdout[-200:]!r}")
        return
    if out.get("thrown"):
        check("P1 the page functions ran", False, out["thrown"][-400:])
        return
    sent = out.get("save") or {}
    check("P1 a save sends the digest of the loaded value, not the typed text",
          out.get("extracted") is True
          and sent.get("loaded_sha") == _sha(LOADED)
          and sent.get("value") == TYPED
          and sent.get("loaded_sha") != _sha(TYPED),
          f"sent={sent!r} loadedSha={out.get('loadedSha')!r}")
    check("P2 a changed answer keeps the typed text and offers Reload",
          out.get("kept") == TYPED and out.get("reload") is True
          and "changed this memory" in (out.get("note") or "")
          and "Your text is kept here" in (out.get("note") or ""),
          f"kept={out.get('kept')!r} note={out.get('note')!r} reload={out.get('reload')}")
    shown = (out.get("afterReload") or {}).get("shown") or []
    check("P3 Reload shows the current memory and does not discard the typed text",
          (out.get("afterReload") or {}).get("typed") == TYPED
          and OTHER in shown and (out.get("afterReload") or {}).get("fetches", 0) >= 1,
          f"after={out.get('afterReload')!r}")
    check("P4 a busy answer says the being is busy right now",
          (out.get("busy") or "") == "save-check is busy right now — try again in a moment."
          and "mid-turn" not in (out.get("busy") or ""),
          f"busy={out.get('busy')!r}")
    check("P5 a successful save updates the panel's digest",
          (out.get("afterSave") or {}).get("sha") == _sha("a correction")
          and (out.get("afterSave") or {}).get("loaded") == "a correction",
          f"afterSave={out.get('afterSave')!r}")
    check("P6 a clean panel refreshes after a turn; a dirty one does not",
          out.get("hasRefresh") is True and out.get("cleanRefresh") == "fresh after the turn"
          and out.get("dirtySkipped") is True,
          f"has={out.get('hasRefresh')} clean={out.get('cleanRefresh')!r} "
          f"dirty={out.get('dirtySkipped')}")
    race = out.get("race") or {}
    check("P7 a late refresh does not erase a newer unsaved edit",
          race.get("afterOld") == "UNSAVED-EDIT"
          and race.get("beforeOld") == "UNSAVED-EDIT"
          and not race.get("error"),
          f"race={race!r}")
    check("P7b an automatic refresh keeps the panel while it fetches "
          "and does not replace a draft typed during the fetch",
          race.get("blanked") is False and race.get("during") == LOADED
          and race.get("stayed") is True
          and race.get("typedSurvived") == "typed while fetching",
          f"race={race!r}")
    check("P7c a late error or an empty result does not replace a newer panel",
          race.get("afterError") == "KEEP-ME" and not race.get("errorPanel")
          and race.get("afterEmpty") == "KEEP-EMPTY"
          and race.get("hiddenAfterEmpty") is False,
          f"race={race!r}")
    check("P7d a refresh started before a being switch does not land on the way back",
          race.get("afterSwitch") == "back again",
          f"race={race!r}")
    check("P7e an unchanged refresh keeps the same box; an explicit load still clears",
          race.get("sameNode") is True and race.get("explicitCleared") is True
          and race.get("explicitLanded") == "explicit",
          f"race={race!r}")
    crlf = out.get("crlf") or {}
    check("P8 a stored carriage return does not leave the panel dirty forever",
          crlf.get("dirty") is False
          and crlf.get("value") == "line\none"
          and crlf.get("sha") == _sha("line\r\none")
          and crlf.get("refreshFetched") is True
          and not race.get("error"),
          f"crlf={crlf!r} raceError={race.get('error')!r}")
    replaced = out.get("crlfReplace") or {}
    check("P8b Replace with a carriage-return memory does not leave the panel dirty",
          replaced.get("dirty") is False
          and replaced.get("value") == "line\ntwo"
          and replaced.get("sha") == _sha("line\r\ntwo"),
          f"crlfReplace={replaced!r}")
    merge = out.get("merge") or {}
    sent = merge.get("sent") or {}
    again = merge.get("again") or {}
    check("P9 Reload lets a merged draft save against the memory just shown",
          merge.get("typedKept") == "the being wrote this later plus my correction"
          and merge.get("baseline") == _sha(OTHER)
          and merge.get("baseline") != merge.get("opened")
          and merge.get("readOnly") is True and merge.get("disabled") is False
          and "Saving now will replace the memory shown below with your text."
             in (merge.get("note") or "")
          and sent.get("loaded_sha") == _sha(OTHER)
          and sent.get("value") == "the being wrote this later plus my correction"
          and not merge.get("error"),
          f"merge={merge!r}")
    check("P9b a further change after Reload is still refused, and the draft stays",
          again.get("loaded_sha") == _sha(OTHER)
          and again.get("value") == TYPED
          and "changed this memory" in (merge.get("againNote") or "")
          and merge.get("againKept") == TYPED,
          f"again={again!r} note={merge.get('againNote')!r}")
    check("P10 an over-limit save says how many characters this memory can hold",
          out.get("overLimit") == "This memory can hold 2000 characters; your text has 2100.",
          f"overLimit={out.get('overLimit')!r} mergeError={merge.get('error')!r}")
    check("P10b a busy save does not say mid-turn",
          out.get("busyLine") == "save-check is busy right now — try again in a moment.",
          f"busyLine={out.get('busyLine')!r}")
    check("a save refused because the being is recovering an interrupted turn "
          "shows the server's sentence, not 'busy — try again in a moment', and "
          "keeps the typed text",
          out.get("unresolvedLine") == "Not saved — being is recovering its "
          "previous answer after an interruption; nothing was changed."
          and out.get("unresolvedKept") == "loaded morning text",
          f"line={out.get('unresolvedLine')!r} kept={out.get('unresolvedKept')!r}")
    check("P10c a page that must reload, and a save that did not stick, say so",
          "reload this page" in (out.get("reloadRequired") or "")
          and "not saved" in (out.get("notSaved") or "").lower()
          and "Save failed" in (out.get("notSaved") or ""),
          f"reload={out.get('reloadRequired')!r} notSaved={out.get('notSaved')!r}")
    detached = out.get("detached") or {}
    final = detached.get("finalSave") or {}
    visible = detached.get("visibleSave") or {}
    check("P11 a late Reload does not grant a save against memory that was never shown",
          detached.get("comparisonVisible") is False
          and detached.get("oldErrorDetached") is True
          and detached.get("detachedValue") is None
          and detached.get("shaAfterLate") == _sha(LOADED)
          and detached.get("shaAfterLate") != _sha(OTHER)
          and detached.get("draft") == TYPED
          and detached.get("secondSha") == _sha(LOADED)
          and final.get("loaded_sha") == _sha(LOADED)
          and final.get("loaded_sha") != _sha(OTHER)
          and final.get("value") == TYPED
          and not detached.get("error"),
          f"detached={detached!r}")
    check("P11b a Reload whose comparison is on screen still lets the draft save against it",
          detached.get("visibleShown") is True
          and detached.get("shaAfterVisible") == _sha(OTHER)
          and "Saving now will replace the memory shown below with your text."
             in (detached.get("noteAfterVisible") or "")
          and visible.get("loaded_sha") == _sha(OTHER)
          and visible.get("value") == TYPED
          and not detached.get("visibleError"),
          f"detached={detached!r}")
    race2 = out.get("reloadRace") or {}
    later = "a later memory line"
    fresh = "fresh load text"
    check("P11c an older Reload cannot replace a newer one",
          race2.get("newestShown") == later
          and race2.get("shaAfterNewest") == _sha(later)
          and race2.get("afterOlderShown") == later
          and race2.get("shaAfterOlder") == _sha(later)
          and not race2.get("error"),
          f"reloadRace={race2!r}")
    check("P11d Replace drops a pending Reload, and a new load drops one too",
          race2.get("shaAfterReplaceRace") == _sha(OTHER)
          and race2.get("textAfterReplaceRace") == OTHER
          and race2.get("unseenAfterReplace") is False
          and race2.get("oldShaAfterLoad") == _sha(LOADED)
          and race2.get("liveAfterLoad") == fresh
          and race2.get("liveShaAfterLoad") == _sha(fresh)
          and race2.get("loadShowedUnseen") is False,
          f"reloadRace={race2!r}")
    meta = out.get("metaRefresh") or {}
    tight = meta.get("tightened") or {}
    limit_only = meta.get("limitOnly") or {}
    editable = meta.get("madeEditable") or {}
    check("P12 a refresh notices a tighter limit and a read-only change",
          tight.get("limit") == "100"
          and tight.get("disabled") is True
          and tight.get("save") is False
          and "100" in (tight.get("text") or "")
          and "read only" in (tight.get("text") or "")
          and tight.get("value") == LOADED
          and not meta.get("error"),
          f"metaRefresh={meta!r}")
    empty_refresh = out.get("emptyRefresh") or {}
    check("P13 a refresh after an empty load can show memory that was attached",
          empty_refresh.get("afterEmpty") is True
          and empty_refresh.get("panelHidden") is False
          and empty_refresh.get("hasTextarea") is True
          and empty_refresh.get("value") == "attached later"
          and not empty_refresh.get("error"),
          f"emptyRefresh={empty_refresh!r}")
    fix3 = out.get("fix3") or {}
    refused = fix3.get("afterRefusal") or {}
    at_retry = fix3.get("atRetry") or {}
    retry = fix3.get("retry") or {}
    typed = fix3.get("typedDuring") or {}
    typed_next = fix3.get("typedNext") or {}
    across = fix3.get("refreshAcrossSave") or {}
    check("P14 a refused save keeps the current memory on screen",
          refused.get("comparison") is True
          and refused.get("shown") == OTHER
          and refused.get("note") == "This memory can hold 2000 characters; your text has 2100."
          and at_retry.get("comparison") is True
          and at_retry.get("shown") == OTHER
          and retry.get("loaded_sha") == _sha(OTHER)
          and retry.get("value") == "shortened draft"
          and not fix3.get("error"),
          f"fix3={fix3!r}")
    check("P15 typing during a save does not blame the being for that save",
          typed.get("sha") == _sha(TYPED)
          and typed.get("sha") != _sha(LOADED)
          and typed.get("loaded") == TYPED
          and typed.get("dirty") is True
          and typed.get("draft") == "loaded morning text plus a typo fix and more"
          and not typed.get("storedSha")
          and typed_next.get("loaded_sha") == _sha(TYPED)
          and typed_next.get("value") == "loaded morning text plus a typo fix and more"
          and not fix3.get("error"),
          f"fix3={fix3!r}")
    check("P16 a Reload on one block survives a Save or Replace on another",
          fix3.get("crossSave") == "alpha current"
          and fix3.get("crossReplace") == "alpha current"
          and fix3.get("afterFailedRefresh") == OTHER
          and not fix3.get("error"),
          f"fix3={fix3!r}")
    check("P17 a refresh that started before a save does not put the old text back",
          across.get("value") == "saved during the refresh"
          and across.get("live") == "saved during the refresh"
          and across.get("sha") == _sha("saved during the refresh")
          and not fix3.get("error"),
          f"fix3={fix3!r}")
    check("P12b a limit-only change, and making a block editable again, both show",
          limit_only.get("limit") == "100"
          and limit_only.get("disabled") is False
          and limit_only.get("save") is True
          and "read only" not in (limit_only.get("text") or "")
          and editable.get("limit") == "2000"
          and editable.get("disabled") is False
          and editable.get("save") is True
          and editable.get("readOnly") == ""
          and "read only" not in (editable.get("text") or "")
          and editable.get("value") == LOADED,
          f"metaRefresh={meta!r}")
    fix4 = out.get("fix4") or {}
    missing_empty = fix4.get("missingEmpty") or {}
    missing_other = fix4.get("missingOther") or {}
    check("P18 a second Reload that finds no memory keeps the shown text and the draft",
          missing_empty.get("draft") == "CARE-DRAFT"
          and missing_empty.get("shownNodes") == 1
          and missing_empty.get("shownText") == "block B"
          and missing_empty.get("dirty") is True
          and "no longer there" in (missing_empty.get("note") or "")
          and missing_empty.get("refreshFetched") is False
          and missing_empty.get("live") == "CARE-DRAFT"
          and missing_empty.get("hidden") is False
          and missing_other.get("draft") == "CARE-DRAFT"
          and missing_other.get("shownNodes") == 1
          and missing_other.get("dirty") is True
          and missing_other.get("refreshFetched") is False
          and missing_other.get("live") == "CARE-DRAFT"
          and missing_other.get("hidden") is False
          and not fix4.get("error"),
          f"fix4={fix4!r}")
    during = fix4.get("replaceDuringSave") or {}
    check("P19 Replace is not clickable while a save is in flight",
          during.get("saving") == "Saving…"
          and during.get("disabled") is True
          and during.get("draft") == "CARE-DRAFT"
          and during.get("shown") == "current memory text"
          and during.get("afterClick") == "CARE-DRAFT"
          and during.get("shownAfter") == "current memory text"
          and not fix4.get("error"),
          f"replaceDuringSave={during!r} fix4Error={fix4.get('error')!r}")
    overlap = fix4.get("doubleClick") or {}
    check("P20 two quick Saves cannot overlap, and the button is not left Saving",
          overlap.get("posts") == 1
          and overlap.get("text") == "Save"
          and overlap.get("disabled") is False
          and overlap.get("panelSaving") is False
          and (fix4.get("hashSwap") or {}).get("posted") is False
          and not fix4.get("error"),
          f"doubleClick={overlap!r} hashSwap={fix4.get('hashSwap')!r} fix4Error={fix4.get('error')!r}")
    across = fix4.get("refreshAcrossReplace") or {}
    check("P21 a refresh started before Reload and Replace does not paint the old text",
          across.get("replaced") == "B2 from later Reload"
          and across.get("after") == "B2 from later Reload"
          and fix4.get("reloadSurvivedRefresh") == "B2 from later Reload"
          and not fix4.get("error"),
          f"refreshAcrossReplace={across!r} survived={fix4.get('reloadSurvivedRefresh')!r} "
          f"fix4Error={fix4.get('error')!r}")
    saved_timer = fix4.get("savedTimer") or {}
    l8 = out.get("ll8") or {}

    def _cue(key):
        return [c["text"] for c in (l8.get(key) or {}).get("cue", [])]

    check("L-L8 a save that fails after the Steward moved to another being is said in the "
          "cue line, naming the being and the memory",
          not l8.get("error") and (l8.get("failedAway") or {}).get("sent") is True
          and len(_cue("failedAway")) == 1
          and _cue("failedAway")[0].startswith("save-check's \"notes\" memory was not saved.")
          and "ref: ab12cd34" in _cue("failedAway")[0]
          and "SECOND-LINE" not in _cue("failedAway")[0]
          and (l8.get("failedAway") or {}).get("cue", [{}])[0].get("isError") is True,
          json.dumps(l8)[:600])
    check("L-L8 a busy or changed-memory refusal after a switch is said there too",
          any("busy right now" in c for c in _cue("busyAway"))
          and any("changed this memory" in c for c in _cue("changedAway"))
          and all(c.startswith("save-check's \"notes\" memory was not saved.")
                  for c in _cue("busyAway") + _cue("changedAway")),
          json.dumps([_cue("busyAway"), _cue("changedAway")]))
    check("L-L8 a save that succeeded after a switch, and a failure with its own button "
          "still on screen, leave the cue line alone",
          _cue("fineAway") == [] and _cue("failedHere") == []
          and "Save failed" in ((l8.get("failedHere") or {}).get("note") or ""),
          json.dumps([l8.get("fineAway"), l8.get("failedHere")]))
    check("P22 a Save within the Saved pause is not reset by the old timer",
          saved_timer.get("during") == "Saving…"
          and saved_timer.get("panelSaving") is True
          and saved_timer.get("disabled") is True
          and saved_timer.get("after") == "Save"
          and not fix4.get("error"),
          f"savedTimer={saved_timer!r} fix4Error={fix4.get('error')!r}")


def main() -> int:
    print("Probe — Lounge memory save does not overwrite a being's own edit")
    run_route()
    run_page()
    print(f"\n{'PASS' if _fails == 0 else 'FAIL'}  {_fails} failed")
    return 1 if _fails else 0


if __name__ == "__main__":
    sys.exit(main())
