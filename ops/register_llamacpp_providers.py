#!/usr/bin/env python3
"""Register (or re-point) the Hearth's llama.cpp providers in Letta — one per roster
alias, named `llamacpp-<key>` for good (WARM_WAKE_PLAN Phase 3; the gate's names).

Why one name forever: Letta 0.16.8 soft-deletes a provider and its model rows, and
the provider_models unique constraint ignores is_deleted — a provider created under
a NEW name gets its openai-proxy/<alias> model skipped as a duplicate and the handle
never lists. A same-name create restores the old provider, re-points its base_url
and undeletes its models, with the server DOWN (Letta lists handles from its own
rows): registering the roster costs no GPU time.

    register_llamacpp_providers.py --check              # what Letta holds vs the table
    register_llamacpp_providers.py --apply [KEY ...]     # create/restore/re-point (all keys by default)
    register_llamacpp_providers.py --apply --direct ...  # base_url at the server port, not the proxy's
    register_llamacpp_providers.py --windows             # overlay vs what Letta STORED (no server touched)
    register_llamacpp_providers.py --refresh KEY ...     # re-enumerate one key's models (server must be UP)
    register_llamacpp_providers.py --residents           # who lives here, on which model, is anyone busy (read-only)

WHY --windows EXISTS (2026-09-20). Letta enumerates a provider's models at create
time and STORES each model's max_context_window in provider_models. Raising
ops/model_specs/overlay.json afterwards changes nothing for a provider that already
exists: the stored row keeps the window that was true on its create date. Every
llama.cpp handle here was stamped 131072 in September 12-15, so ling and inkling —
raised to 262144 in the overlay on 2026-09-17 — were still handing beings 118,000.
Nothing surfaced the drift, because every other surface (the overlay, the built
spec file, the container's own copy) read correctly. --windows is that missing check.

WHY --refresh IS PARANOID. PATCH /v1/providers/<id>/refresh re-lists the provider's
models and DOES update an existing row's max_context_window. But it also removes rows
for models the listing no longer returns — and that handle is what a being's agent is
bound to. A refused connection is safe (Letta's sync raises and swallows it); a 200
carrying no usable model list is not. Our own warm proxy answers 502 when its target
is down (ops/warm_proxy.py _bad_gateway), not an empty 200, which narrows the hazard
but does not close it: Letta's handling of that 502 body is not certified here, and
the server can die in the gap between the check and the sync.

So there are two defences, and the SECOND one is the one that matters:
  1. before: probe the provider's OWN STORED base_url (not a recomputed one — those
     diverge the moment --direct is used on one call and not the other) and refuse
     unless it is listing this alias right now;
  2. after: require the handle to still be there, with an integer window. HTTP 200 is
     NOT the success predicate — Letta returns 200 for the deletion too.
Defence 1 can always be raced. Defence 2 cannot, which is why a lost handle is a loud
non-zero exit rather than a cheerful "refreshed 131072 -> None".

WHEN SOMEONE LIVES HERE (2026-10-11). Models are added after beings have moved in, so
--apply and --refresh first read who lives in the house and which model handle each one
is set to (occupancy(): the being manifests and Letta's agent list, read-only). With
residents present they will not re-point or refresh a provider whose handle a resident
is set to — a re-point takes the warm proxy out from under them, a refresh can delete
the handle — and --apply wants its keys named. "Could not tell who lives here" is
refused like "someone does", never read as "empty". With nobody home nothing changes.
The procedure is docs/MODEL_ADMISSION_WITH_RESIDENTS.md.

Default base_url = the warm proxy's port (server port + 10000) — the Phase 3 shape,
where the model's Helm start script launches the proxy beside the server
(<PFX>_WARM_PROXY=1). --direct points at the server itself (no proxy). The Letta
password is read by probe_lifecycle.load_env and never printed; provider ids are
printed as an 8-char prefix only.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))

from probe_lifecycle import load_env  # noqa: E402

PROXY_OFFSET = 10000

# key -> (alias as the server reports it, server port). The alias is what the handle
# carries (openai-proxy/<alias>); it must match the start script's --alias exactly.
ROSTER: dict[str, tuple[str, int]] = {
    "qwen235": ("qwen3-235b-2507", 8113),
    "glm47flash": ("glm-4.7-flash", 8123),
    "glm47full": ("glm-4.7", 8129),
    "qwen122": ("qwen3.5-122b", 8105),
    "flashnext": ("qwen38-flash-next", 8128),
    "gemma31": ("gemma4-31b-it", 8112),
    "gemma26": ("gemma4-26b-a4b", 8126),
    "mistral4": ("mistral-small-4", 8103),
    "dsv4": ("deepseek-v4-flash", 8099),
    "dsv4split": ("deepseek-v4-flash-2box", 8134),   # the two-box split (this box + the Z13 over RPC); unit deepseek-v4-split; gate PASS 2026-09-14
    "inkling":   ("inkling-small",          8136),   # Inkling-Small (Thinking Machines, 276B/12B) — llama.cpp PR #25731 build; unit inkling-small; gate PASS 2026-09-14
    "qwen397": ("qwen3.5-397b", 8107),
    # wave 2 (2026-09-13): passed the gate; Helm service qwen38 (:8109)
    "qwen38": ("qwen3.8-27b", 8109),
    # wave 2 (2026-09-13): passed the gate; Helm service pending Grant's install (install-packs/qwen36)
    "qwen36": ("qwen3.6-27b", 8116),
    # wave 2 (2026-09-13): passed the gate; Helm service pending Grant's install (install-packs/ling)
    "ling": ("ling-3.0-flash", 8132),
    # 2026-09-21: Helm service m27 (unit minimax-m27, warm proxy :18131), gate PASS the same day. The key
    # MUST stay m27: the 2026-09-13 gate created llamacpp-m27 and its teardown soft-deleted it, so only
    # this name restores the openai-proxy/minimax-m2.7 row (a new name would have the handle skipped).
    "m27": ("minimax-m2.7", 8131),
    # 2026-10-07: Helm service dsv41 (unit deepseek-v41, warm proxy :18135). The key must stay dsv41:
    # one provider name per alias, forever (Letta soft-deletes; a new name would have the handle skipped).
    "dsv41": ("deepseek-v4.1-flash", 8135),
    # 2026-10-08: Helm service qwen35-27b (unit qwen35-27b, warm proxy :18138). The key must stay qwen35-27b:
    # one provider name per alias, forever (Letta soft-deletes; a new name would have the handle skipped).
    "qwen35-27b": ("qwen3.5-27b", 8138),
    # 2026-10-08: Helm service glm53 (unit glm53-flash, warm proxy :18118). The key must stay glm53:
    # one provider name per alias, forever (Letta soft-deletes; a new name would have the handle skipped).
    "glm53": ("glm-5.3-flash", 8118),
    # 2026-10-09: Helm service qwen36a3b (unit qwen36-35b-a3b, warm proxy :18119). The key must stay qwen36a3b:
    # one provider name per alias, forever (Letta soft-deletes; a new name would have the handle skipped).
    "qwen36a3b": ("qwen3.6-35b-a3b", 8119),
    # 2026-10-22 (Grant: "The existing Muse glimmer and new Muse spark and the Hemingway should all be tested for the Hearth"):
    # Helm services muse (unit muse-glimmer-30b, warm proxy :18111), muse-spark (unit muse-spark, :18127) and hemmingway
    # (unit hemmingway, :18114). The keys must stay as they are: one provider name per alias, forever (Letta soft-deletes).
    "muse": ("muse-glimmer-30b", 8111),
    "muse-spark": ("muse-spark-open", 8127),
    "hemmingway": ("hemmingway-1", 8114),
    # 2026-10-23 (Grant: "let's prepare the Ornith 122B with thinking on for the helm and the hearth gate. We should go ahead and
    # add it."): Helm service ornith122 (unit ornith-122b, warm proxy :18130). One provider name per alias, forever.
    "ornith122": ("ornith-1.5-122b", 8130),
    # 2026-10-22 (Grant: "Mimi, Beam, GPT OSS 120B. If those aren't currently available in the hearth, can we please add them?"):
    # Helm services mimo (unit mimo-v26-flash, warm proxy :18139), beam (unit beam, :18133) and gptoss120 (unit gpt-oss-120b,
    # :18122). The keys must stay as they are: one provider name per alias, forever (Letta soft-deletes).
    "mimo": ("mimo-v2.6-flash", 8139),
    "beam": ("beam-1.0", 8133),
    "gptoss120": ("gpt-oss-120b", 8122),
}


def provider_name(key: str) -> str:
    return f"llamacpp-{key}"


def base_url_for(key: str, direct: bool) -> str:
    port = ROSTER[key][1] + (0 if direct else PROXY_OFFSET)
    return f"http://host.docker.internal:{port}/v1"


def handle_for(key: str) -> str:
    return f"openai-proxy/{ROSTER[key][0]}"


class Letta:
    def __init__(self, env: dict):
        self.base = env["LETTA_BASE_URL"].rstrip("/")
        self._hdr = {"Authorization": f"Bearer {env['LETTA_SERVER_PASSWORD']}", "Content-Type": "application/json"}

    def call(self, method: str, path: str, body=None, timeout: int = 120):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=self._hdr)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
                return r.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                return e.code, json.loads(raw) if raw else None
            except ValueError:
                return e.code, raw.decode("utf-8", "replace")[:200]

    def providers(self) -> list[dict]:
        st, body = self.call("GET", "/v1/providers/")
        return body if st == 200 and isinstance(body, list) else []

    def handles(self) -> set[str]:
        st, body = self.call("GET", "/v1/models/")
        return {m.get("handle") for m in body} if st == 200 and isinstance(body, list) else set()


def short(pid: str | None) -> str:
    return (pid or "")[:8] + "…" if pid else "-"


def plan(letta: Letta, keys: list[str], direct: bool) -> list[dict]:
    have = {p.get("name"): p for p in letta.providers()}
    handles = letta.handles()
    rows = []
    for key in keys:
        want = base_url_for(key, direct)
        p = have.get(provider_name(key))
        rows.append({
            "key": key, "name": provider_name(key), "handle": handle_for(key), "want": want,
            "id": p.get("id") if p else None, "current": p.get("base_url") if p else None,
            "listed": handle_for(key) in handles,
            "action": ("create" if p is None else ("repoint" if p.get("base_url") != want else "ok")),
        })
    return rows


def apply(letta: Letta, rows: list[dict]) -> int:
    rc = 0
    for r in rows:
        if r["action"] == "ok":
            print(f"  {r['key']:<11} ok        {r['want']}  ({short(r['id'])})")
            continue
        if r["action"] == "repoint":
            st, body = letta.call("PATCH", f"/v1/providers/{r['id']}", {"base_url": r["want"], "api_key": "local-no-key"})
            verb = "repointed"
        else:
            # Letta enumerates a provider's models ONLY at create time. Created against the warm-proxy
            # port, a brand-new alias can come back empty (the proxy had no target / had never seen the
            # alias — dsv4split, 2026-09-14) and a later re-point never fills it. So: create against the
            # server's DIRECT port, wait for the handle to list, then re-point to the proxy.
            direct = base_url_for(r["key"], True)
            st, body = letta.call("POST", "/v1/providers/",
                                  {"name": r["name"], "provider_type": "openai", "api_key": "local-no-key",
                                   "base_url": direct})
            verb = "created  "
            pid0 = body.get("id") if isinstance(body, dict) else None
            if st == 200 and pid0 and direct != r["want"]:
                for _ in range(6):
                    if r["handle"] in letta.handles():
                        break
                    time.sleep(5)
                st2, _ = letta.call("PATCH", f"/v1/providers/{pid0}", {"base_url": r["want"], "api_key": "local-no-key"})
                verb = "created→proxy" if st2 == 200 else "created (proxy re-point FAILED)"
        ok = st == 200
        rc |= 0 if ok else 1
        pid = body.get("id") if isinstance(body, dict) else None
        print(f"  {r['key']:<11} {verb if ok else 'FAILED   '} {r['want']}  ({short(pid or r['id'])}) http={st}"
              + ("" if ok else f" {str(body)[:120]}"))
    handles = letta.handles()
    missing = [r["handle"] for r in rows if r["handle"] not in handles]
    if missing:
        print("  handles NOT listed after apply (the alias never enumerated — start that server once and "
              "re-run, or check the alias spelling): " + ", ".join(missing))
        rc |= 2
    else:
        print(f"  all {len(rows)} handles listed")
    return rc


def overlay_windows() -> tuple[dict[str, int], str | None]:
    """alias -> max_input_tokens from the Hearth's own overlay, plus why it is empty.

    Returns the reason as a string rather than {} on failure: an unreadable overlay must
    NOT be reported as "no drift" — that is the exact class of silence this flag exists
    to break."""
    path = REPO / "ops" / "model_specs" / "overlay.json"
    try:
        models = json.loads(path.read_text())["models"]
    except Exception as e:
        return {}, f"{type(e).__name__} reading {path}"
    out = {k: v["max_input_tokens"] for k, v in models.items()
           if isinstance(v, dict) and isinstance(v.get("max_input_tokens"), int)
           and not isinstance(v.get("max_input_tokens"), bool)}
    return out, None


def stored_windows(letta: "Letta") -> tuple[dict[str, int], str | None]:
    """handle -> the max_context_window Letta actually holds, plus why it is empty.

    A row whose window is missing or non-integer is left OUT of the dict on purpose;
    callers must treat "absent" as unknown, never as agreement."""
    try:
        st, body = letta.call("GET", "/v1/models/")
    except Exception as e:
        return {}, f"{type(e).__name__} from GET /v1/models/"
    if st != 200 or not isinstance(body, list):
        return {}, f"GET /v1/models/ returned http={st} type={type(body).__name__}"
    return {m.get("handle"): m.get("max_context_window") for m in body
            if isinstance(m, dict) and isinstance(m.get("max_context_window"), int)
            and not isinstance(m.get("max_context_window"), bool)}, None


def being_window(stored: int | None) -> str:
    """What a being on this handle would actually hold — model_swap's own arithmetic,
    called rather than re-implemented, so the two can never drift apart."""
    if not isinstance(stored, int) or isinstance(stored, bool):
        return "?"
    try:
        sys.path.insert(0, str(REPO / "scripts"))
        from model_swap import llamacpp_target_window
    except Exception:
        return "?"
    got = llamacpp_target_window(stored)
    return "-" if got is None else f"{got:,}"


def windows_report(letta: "Letta", keys: list[str]) -> int:
    """Read-only. 0 = every key compared and agreed · 1 = compared and DRIFTED ·
    2 = could not determine (missing operand). 2 is never folded into 0."""
    want, werr = overlay_windows()
    have, herr = stored_windows(letta)
    for err in (werr, herr):
        if err:
            print(f"CANNOT DETERMINE: {err}")
    print(f"{'key':<11} {'alias':<24} {'overlay':>9} {'in Letta':>9}   being gets")
    drift, unknown = [], []
    for key in keys:
        alias = ROSTER[key][0]
        w, h = want.get(alias), have.get(handle_for(key))
        note = ""
        if w is None or h is None:
            note = "  <-- UNKNOWN (" + ("no overlay entry" if w is None else "not in Letta's registry") + ")"
            unknown.append(key)
        elif w != h:
            note = "  <-- DRIFT, needs --refresh"
            drift.append(key)
        print(f"{key:<11} {alias:<24} {str(w if w is not None else '?'):>9} "
              f"{str(h if h is not None else '?'):>9}   {being_window(h):>9}{note}")
    if drift:
        print("\nStale rows stamped at provider-create time. Each needs its server UP, then:")
        print("  ops/register_llamacpp_providers.py --refresh " + " ".join(drift))
        print("One at a time — they are one exclusion group.")
    if unknown:
        print(f"\ncould not compare: {' '.join(unknown)} — fix that before trusting this table")
        return 2
    if drift:
        return 1
    print("\nno drift: every key's stored window matches the overlay")
    return 0


def probe_url_for(base_url: str) -> str:
    """The provider's OWN stored base_url, as this host can reach it. Letta calls
    host.docker.internal; from here that same listener is the docker bridge."""
    return base_url.replace("host.docker.internal", "172.17.0.1").rstrip("/") + "/models"


def alias_is_listed(key: str, base_url: str) -> tuple[bool, str]:
    """Is the provider's stored base_url listing this alias RIGHT NOW?

    Probes the stored URL, never a recomputed one: --direct on one call and not the
    next would otherwise check one port while Letta syncs another."""
    url = probe_url_for(base_url)
    try:
        with urllib.request.urlopen(url, timeout=20) as r:
            data = json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return False, f"http {e.code} from {url} (not a refused connection — refusing anyway)"
    except Exception as e:
        return False, f"{type(e).__name__} from {url} (server down)"
    rows = data if isinstance(data, list) else (data.get("data") if isinstance(data, dict) else None)
    ids = [m.get("id") for m in rows if isinstance(m, dict)] if isinstance(rows, list) else []
    if ROSTER[key][0] in ids:
        return True, f"{url} lists {ROSTER[key][0]}"
    return False, f"{url} answered but did NOT list {ROSTER[key][0]} (ids={ids}) — a refresh would DELETE the handle"


def refresh(letta: "Letta", keys: list[str]) -> int:
    """Re-enumerate each key's models so a stale max_context_window catches up.

    Exit bits: 1 = refused or failed · 4 = A HANDLE WAS LOST (or can no longer be read
    back), which is the outcome this whole function exists to make impossible to miss."""
    have = {p.get("name"): p for p in letta.providers()}
    before, _ = stored_windows(letta)
    rc = 0
    for key in keys:
        p = have.get(provider_name(key))
        if not p:
            print(f"  {key:<11} SKIPPED   no provider {provider_name(key)} — run --apply first")
            rc |= 1
            continue
        stored_url = p.get("base_url") or ""
        if not stored_url:
            print(f"  {key:<11} REFUSED   provider has no base_url to verify")
            rc |= 1
            continue
        expected = base_url_for(key, False), base_url_for(key, True)
        if stored_url.rstrip("/") not in [u.rstrip("/") for u in expected]:
            print(f"  {key:<11} NOTE      stored base_url {stored_url} is neither the proxy nor the "
                  f"direct port for this key; probing it anyway because it is what Letta will sync")
        ok, why = alias_is_listed(key, stored_url)
        if not ok:
            print(f"  {key:<11} REFUSED   {why}")
            rc |= 1
            continue
        was = before.get(handle_for(key))
        try:
            st, _ = letta.call("PATCH", f"/v1/providers/{p['id']}/refresh", {}, timeout=300)
        except Exception as e:
            st = -1
            print(f"  {key:<11} TRANSPORT {type(e).__name__} during the sync — Letta may have changed "
                  f"anyway; checking the handle")
        # THE post-condition. Letta answers 200 for a deletion too, so 200 proves nothing.
        after, aerr = stored_windows(letta)
        now = after.get(handle_for(key))
        if now is None:
            print(f"  {key:<11} *** HANDLE LOST *** {handle_for(key)} is no longer readable "
                  f"(was {was}){' — ' + aerr if aerr else ''}. Re-run --apply to restore it, and do "
                  f"not refresh this key again until the listing is understood. http={st}")
            rc |= 4
            continue
        verb = "refreshed" if st == 200 else f"http={st}  "
        if st != 200:
            rc |= 1
        print(f"  {key:<11} {verb} {was} -> {now}  (being gets {being_window(now)})  [{why}]")
    return rc


# ---------------------------------------------------------------- occupancy ----
BEINGS_ROOT = Path("/mnt/vault/beings")
PROBE_PREFIX = "hearth-probe-"          # AGENTS.md §2.13: every test entity carries it
AGENT_LIST_LIMIT = 1000
LOCAL_PREFIXES = ("openai-proxy/", "ollama/")
_MODEL_KEYS = ("model", "handle", "model_handle")


def _manifest_handles(node, out: set) -> None:
    """Every model handle a manifest names (the being's own, and each conversation
    profile's — a profile thread is pinned to its own model). Too many is the safe side."""
    if isinstance(node, dict):
        for k, v in node.items():
            if k in _MODEL_KEYS and isinstance(v, str) and "/" in v:
                out.add(v.strip())
            else:
                _manifest_handles(v, out)
    elif isinstance(node, list):
        for v in node:
            _manifest_handles(v, out)


def occupancy(letta: "Letta", beings_root: Path | None = None) -> dict:
    """Who lives here and which model handles they are set to. READ-ONLY.

    {"residents": [names], "manifests": [names], "in_use": {handle: [names]},
     "unknown": [reasons]}. A resident is every being manifest in the beings folder plus
    every Letta agent whose name is not a probe's (that takes in a being's Sleeptime
    worker and a leftover disposable home: both are somebody's until removed). Anything
    that could not be read goes into "unknown", and callers must treat it as OCCUPIED."""
    root = BEINGS_ROOT if beings_root is None else Path(beings_root)
    occ: dict = {"residents": [], "manifests": [], "in_use": {}, "unknown": []}
    names: set[str] = set()

    def use(handle, who: str) -> None:
        if isinstance(handle, str) and handle.strip():
            users = occ["in_use"].setdefault(handle.strip(), [])
            if who not in users:
                users.append(who)

    try:
        entries = sorted(root.iterdir()) if root.exists() else []
    except OSError as e:
        entries = []
        occ["unknown"].append(f"the beings folder could not be listed ({type(e).__name__})")
    for p in entries:
        if p.suffix != ".yaml" or p.name.startswith(".") or p.stem.startswith(PROBE_PREFIX):
            continue
        names.add(p.stem)
        occ["manifests"].append(p.stem)
        try:
            import yaml
            found: set[str] = set()
            _manifest_handles(yaml.safe_load(p.read_text(encoding="utf-8")) or {}, found)
            for h in sorted(found):
                use(h, p.stem)
        except Exception as e:
            occ["unknown"].append(f"{p.stem}'s manifest could not be read ({type(e).__name__})")

    try:
        st, body = letta.call("GET", f"/v1/agents/?limit={AGENT_LIST_LIMIT}")
    except Exception as e:
        st, body = type(e).__name__, None
    if st != 200 or not isinstance(body, list):
        occ["unknown"].append(f"Letta's agent list could not be read (http={st})")
        body = []
    elif len(body) >= AGENT_LIST_LIMIT:
        occ["unknown"].append(f"Letta's agent list may be cut short at {AGENT_LIST_LIMIT} rows")
    for a in body:
        name = a.get("name") if isinstance(a, dict) else None
        if not isinstance(name, str) or not name or name.startswith(PROBE_PREFIX):
            continue
        names.add(name)
        cfg = a.get("llm_config") if isinstance(a.get("llm_config"), dict) else {}
        handle = cfg.get("handle") or (a.get("model") if "/" in str(a.get("model") or "") else None)
        if handle:
            use(handle, name)
        else:
            occ["unknown"].append(f"{name}'s model could not be read from Letta")
    occ["residents"] = sorted(names)
    return occ


def is_occupied(occ: dict) -> bool:
    return bool(occ["residents"] or occ["unknown"])


def _busy_checks() -> list:
    """(what it means in plain words, fn(being) -> bool). Loaded lazily, and the Hearth's
    own readers: one rule for "mid-turn" and one for "a day is running", not a copy."""
    sys.path.insert(0, str(REPO / "scripts"))
    import turn_lease
    import conductor
    return [("has a turn in progress (the turn lease is held)", turn_lease.lease_busy),
            ("has an interrupted turn the house is still checking",
             lambda b: turn_lease.unresolved_turns(b) > 0),
            ("has a day running", conductor._day_is_live),
            ("has a manual session running", conductor._manual_session_live)]


def busy_now(beings: list[str], checks: list | None = None) -> tuple[list[str], list[str]]:
    """(busy lines, could-not-tell lines) for the named beings. READ-ONLY. A check that
    cannot run is "could not tell" — which a caller refuses on, exactly like "busy"."""
    busy, unknown = [], []
    try:
        checks = _busy_checks() if checks is None else checks
    except Exception as e:
        return [], [f"the house's turn and day readers could not be loaded ({type(e).__name__})"]
    for b in beings:
        for words, fn in checks:
            try:
                if fn(b):
                    busy.append(f"{b} {words}")
            except Exception as e:
                unknown.append(f"could not tell whether {b} {words} ({type(e).__name__})")
    return busy, unknown


def occupied_refusals(occ: dict, mode: str, rows: list[dict]) -> dict[str, str]:
    """key -> why the registrar will not touch it while someone lives here. Pure.

    rows: plan() rows for "apply"; {"key", "handle"} is enough for "refresh". A CREATE
    is never refused: with no provider there is nothing to take from anyone (it is also
    how a lost handle is put back). Nobody home -> {} (the empty house is unchanged)."""
    out: dict[str, str] = {}
    if not is_occupied(occ):
        return out
    for r in rows:
        if mode == "apply" and r.get("action") != "repoint":
            continue
        verb = "re-point its provider" if mode == "apply" else "refresh it"
        users = occ["in_use"].get(r["handle"], [])
        if users:
            risk = ("a re-point changes the address their turns go to (it can take the warm proxy, "
                    "and with it their standing notes, out from under them)" if mode == "apply"
                    else "a refresh can delete the handle, and Letta answers 200 for that too")
            out[r["key"]] = (f"{', '.join(users)} is set to {r['handle']}: will not {verb} — {risk}. "
                             "Move them to another model first (Well-Being Center), then re-run.")
        elif occ["unknown"]:
            out[r["key"]] = (f"could not tell who is set to {r['handle']} ({'; '.join(occ['unknown'])}): "
                             f"will not {verb} until that can be read.")
    return out


def residents_report(letta: "Letta", beings_root: Path | None = None, checks: list | None = None) -> int:
    """Read-only. 0 = nobody home, or everyone at rest · 1 = someone is busy ·
    2 = could not tell. Names and model handles only — never an id."""
    occ = occupancy(letta, beings_root)
    if not is_occupied(occ):
        print("nobody lives here: the house is empty")
        return 0
    busy, unknown = busy_now(occ["manifests"], checks)
    by_name: dict[str, list[str]] = {n: [] for n in occ["residents"]}
    for h, users in sorted(occ["in_use"].items()):
        for u in users:
            by_name.setdefault(u, []).append(h)
    print(f"{len(by_name)} living here:")
    for n in sorted(by_name):
        local = any(h.startswith(LOCAL_PREFIXES) for h in by_name[n])
        print(f"  {n:<24} {', '.join(by_name[n]) or '?'}" + ("   (a local model: needs the card)" if local else ""))
    for line in busy:
        print(f"BUSY: {line}")
    for line in occ["unknown"] + unknown:
        print(f"COULD NOT TELL: {line}")
    if occ["unknown"] or unknown:
        return 2
    if busy:
        return 1
    print("at rest: no turn, no day and no session is running")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("keys", nargs="*", help=f"roster keys (default all): {' '.join(ROSTER)}")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--check", action="store_true", help="show the plan, change nothing")
    g.add_argument("--apply", action="store_true", help="create / restore / re-point")
    g.add_argument("--windows", action="store_true", help="overlay vs what Letta stored (read-only)")
    g.add_argument("--refresh", action="store_true", help="re-enumerate models so a stale window catches up")
    g.add_argument("--residents", action="store_true",
                   help="who lives here, on which model, and whether anyone is mid-turn or mid-day (read-only)")
    ap.add_argument("--direct", action="store_true", help="base_url at the server port (no warm proxy)")
    a = ap.parse_args()
    keys = a.keys or list(ROSTER)
    bad = [k for k in keys if k not in ROSTER]
    if bad:
        print("unknown key(s): " + ", ".join(bad), file=sys.stderr)
        return 2
    letta = Letta(load_env())
    if a.residents:
        return residents_report(letta)
    if a.windows:
        return windows_report(letta, keys)
    occ = occupancy(letta) if (a.apply or a.refresh) else None
    if a.refresh:
        if not a.keys:
            print("--refresh needs explicit keys: each one's server must be UP, and they are "
                  "one exclusion group (one at a time).", file=sys.stderr)
            return 2
        if a.direct:
            print("--refresh ignores --direct: it probes the provider's own stored base_url, "
                  "which is the URL Letta will actually sync.", file=sys.stderr)
        refused = occupied_refusals(occ, "refresh", [{"key": k, "handle": handle_for(k)} for k in keys])
        for k, why in refused.items():
            print(f"  {k:<11} REFUSED   {why}")
        keys = [k for k in keys if k not in refused]
        if not keys:
            return 1
        print("refreshing:")
        return refresh(letta, keys) | (1 if refused else 0)
    rows = plan(letta, keys, a.direct)
    print(f"llama.cpp providers in Letta ({'server ports' if a.direct else 'warm-proxy ports'}):")
    for r in rows:
        print(f"  {r['key']:<11} {r['action']:<8} listed={'yes' if r['listed'] else 'no '}  "
              f"now={r['current'] or '-':<44} want={r['want']}")
    if a.check:
        return 0
    if is_occupied(occ) and not a.keys:
        print("REFUSED: someone lives here (" + (", ".join(occ["residents"]) or "; ".join(occ["unknown"]))
              + "). Name the key(s) to apply — with residents present the registrar works on the "
              "bodies it is told to, never the whole table.", file=sys.stderr)
        return 1
    refused = occupied_refusals(occ, "apply", rows)
    for k, why in refused.items():
        print(f"  {k:<11} REFUSED   {why}")
    rows = [r for r in rows if r["key"] not in refused]
    if not rows:
        return 1
    print("applying:")
    return apply(letta, rows) | (1 if refused else 0)


if __name__ == "__main__":
    sys.exit(main())
