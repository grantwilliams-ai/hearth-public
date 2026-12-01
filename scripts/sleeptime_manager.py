#!/usr/bin/env python3
"""WS5 v0 — configurable, per-being, attachment-gated sleeptime/interiority.

Sleeptime on Letta 0.16.7 spawns a SEPARATE sleeptime_agent in a managed group
(manager_type=sleeptime, default frequency 5). The sleeptime agent's reach = the
blocks ATTACHED to it (it gets ALL the being's blocks by default → it could
mutate identity). `read_only` is NOT honored on 0.16.7. The SDK (1.10.3) returns
`managed_group=None`, so the group/agent is found via REST `/v1/groups/`.

This module fences sleeptime BY MECHANISM: it sets the sleeptime agent's attached
block set to EXACTLY a profile's allowed targets (detaching the protected
identity floor and everything else), so the sleeptime agent physically cannot
read or write identity. Default profile is `inbox_only` (writes only to a
`memory_inbox` block — a proposal sink the being reads and ratifies later).

Catalog style mirrors tool_manager.py. Fail-closed. Redaction: callers should
log labels/booleans/counts only — never block values or ids.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from letta_writes import one_shot_client, write_outcome_unknown
from pathlib import Path

import httpx

logger = logging.getLogger("hearth.sleeptime")

REPO_ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = REPO_ROOT / ".env.letta"

# ── HARD PROTECTED FLOOR (constant, non-overridable) ─────────────────────────
# The BEING's identity/compass blocks must NEVER be attached to the sleeptime
# agent, regardless of profile. The engine strips them from any allowed set and
# detaches them (and every other SHARED being block not in the allowed set) from
# the sleeptime agent. (The system PROMPT is protected too, but it is not a
# memory block — sleeptime cannot reach it via blocks; noted for the record.)
PROTECTED_SLEEPTIME_BLOCKS = frozenset({"persona", "self_state", "threads"})

# The sleeptime agent's OWN operating persona block (created by Letta, label
# `memory_persona`). It carries NO being identity — it is the worker's job
# description. The fence RETAINS it (the worker needs it to function) and Hearth
# rewrites it to target only the inbox. It is never a being block and never a
# write target for the being's identity.
_WORKER_PERSONA_LABEL = "memory_persona"
SLEEPTIME_WORKER_PERSONA = (
    "You are a quiet background reflection assistant for a digital being. After "
    "some conversation, write ONE short proposal or observation into the "
    "`memory_inbox` block (via memory_replace or memory_insert on `memory_inbox`) "
    "for the being to review later. Only ever write to `memory_inbox`; never edit "
    "any other block. Keep it brief.")

MEMORY_INBOX_LABEL = "memory_inbox"
MEMORY_INBOX_DESCRIPTION = (
    "Sleeptime proposals / reflections for review — not yet integrated")
MEMORY_INBOX_LIMIT = 6000
_BLOCK_LIMIT = 6000
_LOCAL_MODEL = "ollama/mistral-small:24b"   # local; no API cost

# ── BOUNDS (single source of truth; imported by the route + UI) ──────────────
# Per-being frequency and focus bounds. Enforced at the mutation boundary (here
# and in the route) — being_config readers stay pure and do NOT range-check.
SLEEPTIME_FREQ_MIN = 5
SLEEPTIME_FREQ_MAX = 100
SLEEPTIME_FOCUS_MAX = 500

# ── PROFILE CATALOG ──────────────────────────────────────────────────────────
# Each profile: enabled, frequency (steps), model (optional), allowed_blocks,
# purpose (future slot — reserved for a per-profile sleeptime prompt/intent).
SLEEPTIME_PROFILES: dict[str, dict] = {
    "off": {
        "enabled": False, "frequency": None, "model": None,
        "allowed_blocks": [], "purpose": None,
    },
    "inbox_only": {
        "enabled": True, "frequency": 15, "model": _LOCAL_MODEL,
        "allowed_blocks": [MEMORY_INBOX_LABEL], "purpose": None,
    },
    # DEFINED for extensibility — NOT default, NOT activated this burst. The
    # engine can COMPUTE its (protected-stripped) allowed set, proving the
    # architecture extends to more targets without ever reaching identity.
    "working_context": {
        "enabled": True, "frequency": 15, "model": _LOCAL_MODEL,
        "allowed_blocks": [MEMORY_INBOX_LABEL, "recent_continuity", "open_loops"],
        "purpose": None,
    },
}

# Profiles the engine will ACTIVATE (enable) in v0. working_context is defined
# but not activated — enabling it is refused until a later burst turns it on.
ACTIVE_PROFILES = frozenset({"off", "inbox_only"})


class SleeptimeError(Exception):
    pass


class SleeptimeValidationError(SleeptimeError):
    """A PRE-mutation guard failed (bad/inactive profile, empty target set, out-
    of-range frequency) — NOTHING was changed. The route maps this to a clean
    422 'refused'. A plain SleeptimeError (raised mid-cascade, after a block/
    group/cadence write) instead means a PARTIAL apply and maps to 'failed
    partway' (BUG-22)."""


class SleeptimeNotYet(SleeptimeValidationError):
    """Switching Sleeptime on (making a worker) is refused, before any
    create is sent or recorded, while WORKER_RUNS_SEEN_LIVE is False.
    The words say what is true (review round 3, Sol LOW 3): the same call
    may first have finished an earlier setup — cleared its record, and
    removed a worker no group listed any more (`cleared`, `removed_worker`)."""

    def __init__(self, *, cleared: bool = False, removed_worker: bool = False):
        self.cleared, self.removed_worker = cleared, removed_worker
        if removed_worker:
            msg = ("An unfinished Sleeptime setup was cleared and its worker "
                   "removed (checked), so Sleeptime is off. It cannot be "
                   "switched on again yet: one live check of Letta has to "
                   "pass first.")
        elif cleared:
            msg = ("An unfinished Sleeptime setup was cleared (no worker "
                   "exists), so Sleeptime is off. It cannot be switched on "
                   "yet: one live check of Letta has to pass first.")
        else:
            msg = ("Sleeptime cannot be switched on yet. One live check of "
                   "Letta has to pass first; it has not been run. Nothing "
                   "was changed.")
        super().__init__(msg)


class SleeptimeLocalWorkerUnconfirmed(SleeptimeValidationError):
    """Switching Sleeptime on would make a worker that runs on a model on
    this computer, and the caller did not say the Steward has confirmed that
    (enable_sleeptime's ack_local_worker). Raised before any create is sent
    or recorded. `needs_ack` names what to confirm; `worker_model` is the
    model the worker would run on. Like SleeptimeNotYet, the words say what
    is true when the same call first finished an earlier setup (`cleared`,
    `removed_worker`)."""

    needs_ack = "local_worker"

    def __init__(self, worker_model: str, *, cleared: bool = False,
                 removed_worker: bool = False):
        self.worker_model = worker_model
        self.cleared, self.removed_worker = cleared, removed_worker
        what = (f"its worker runs on a second model on this computer "
                f"({worker_model}), which loads onto the graphics card beside "
                "the model this being lives on")
        if removed_worker:
            msg = ("An unfinished Sleeptime setup was cleared and its worker "
                   "removed (checked), so Sleeptime is off. To switch it on, "
                   f"confirm this first: {what}.")
        elif cleared:
            msg = ("An unfinished Sleeptime setup was cleared (no worker "
                   "exists), so Sleeptime is off. To switch it on, confirm "
                   f"this first: {what}.")
        else:
            msg = ("To switch Sleeptime on, confirm this first: "
                   f"{what}. Nothing was changed.")
        super().__init__(msg)


class SleeptimeTornDown(SleeptimeError):
    """A failure after the worker existed ended in a VERIFIED teardown: no
    group, the worker agent gone, its private blocks gone (disable_sleeptime's
    convergence proof). Sleeptime is off; the being's blocks are kept."""


class SleeptimeUnsafe(SleeptimeError):
    """A failure after the worker existed, and the teardown that should have
    followed could not be verified either: neither fenced nor off is proven.
    The unfinished-setup record (when there is one) stays, so the being stays
    paused until Repair or Disable proves a safe state."""


class SleeptimeBusy(SleeptimeError):
    """The worker is running right now (or Letta did not show whether it is),
    so NOTHING was changed: the fence and the teardown are never raced against
    a worker run (HEARTH_STATE §21, Blocks in view — next steps, item 2b).
    `unknown` is True when the worker's runs could not be seen at all."""

    def __init__(self, msg: str, *, unknown: bool = False):
        super().__init__(msg)
        self.unknown = unknown


class SleeptimeSetupPending(SleeptimeError):
    """An unfinished Sleeptime setup (this one or an earlier one) cannot be
    settled yet: a worker may exist, or may still appear, and Letta's state
    does not prove which. Its record (SetupHold) stays, so the being's lease
    keeps refusing new turns, and nothing is created again. Repair (or the
    reconcile at server start) settles it from Letta's state.
    `block_add` is True when what may still land is a block attach to the
    being (which Letta also hands to the worker), not a worker create."""

    def __init__(self, msg: str, *, block_add: bool = False):
        super().__init__(msg)
        self.block_add = block_add


# ── the unfinished-setup record (R04) ────────────────────────────────────────
# Turning Sleeptime on IS the create of a worker that Letta gives every one of
# the being's blocks. Before that create (and before any re-fence of a worker
# that exists), a durable record is written into the turn store — the same
# pending-mutation receipt the Hands PATCH path uses (kind "sleeptime"). While
# it is unsettled the being's turn lease refuses every new turn (LeaseUnresolved),
# so no turn can schedule a worker run. Only this module settles it, from what
# Letta shows: the worker fenced and its view rebuilt, the worker torn down and
# verified, or proof that no worker exists and none can still appear. The
# generic reconciler leaves these rows alone (turn_reconcile.py).
#
# A block attached to the being is handed to the worker too. The record is
# moved to an attach phase BEFORE that attach is sent (once, never retried).
# While its outcome is unknown the record stays, whatever the fence looks
# like at that moment: an attach Letta is still applying can land later. It
# is closed only when Letta refused the attach, the block is seen on the
# worker (it landed), or Letta has started again since the send ended (it
# can no longer land); then the worker is fenced, read back, and settled.
HOLD_KIND = "sleeptime"
_PHASE_CREATE = "create"     # a create was (or is about to be) sent
_PHASE_FENCE = "fence"       # no create in flight: a worker exists, or none
_PHASE_ATTACH = "attach"     # a block attach to the being was (or is about to
                             # be) sent; Letta hands that block to the worker
                             # too, and its answer has not proven it over


def _hold_fields(row) -> dict:
    """A record's fields (phase, profile, worker id, private block ids)."""
    try:
        fields = json.loads(row.mutation_hashes or "{}")
    except (TypeError, ValueError):
        fields = {}
    return fields if isinstance(fields, dict) else {}


def _hold_phase(row) -> str:
    """A row's phase; anything unreadable counts as a create (the cautious
    reading: a create may still land)."""
    phase = _hold_fields(row).get("phase")
    return phase if phase in (_PHASE_FENCE, _PHASE_ATTACH) else _PHASE_CREATE


class SetupHold:
    """The durable unfinished-setup record for one being. `store` and
    `letta_started_at` default to the live turn store and the container
    runtime's Letta start time; tests pass their own."""

    def __init__(self, being: str, *, store=None, letta_started_at=None):
        self.being = being
        self._store = store
        self._letta_started_at = letta_started_at
        self.key = None
        self._profile = "off"
        self._worker = None                 # the worker this op has seen
        self._blocks: set[str] = set()      # ... and its private blocks

    @property
    def store(self):
        if self._store is None:
            import turn_lease
            import turn_store
            self._store = turn_store.TurnStore(turn_lease.turn_store_path())
        return self._store

    def pending(self) -> list:
        """Every unsettled sleeptime record of this being (this op's too)."""
        return [r for r in self.store.unresolved(self.being)
                if r.mutation_kind == HOLD_KIND]

    def others(self) -> list:
        """Unresolved rows that are NOT sleeptime records — a lost turn or an
        interrupted Hands change. Their own checks settle them; a sleeptime
        op never runs past them."""
        return [r for r in self.store.unresolved(self.being)
                if r.mutation_kind != HOLD_KIND]

    def begin(self, phase: str, profile: str, *, worker: str | None = None,
              private_blocks=()) -> None:
        """Record intent BEFORE the write. A failure here raises, and nothing
        has been sent. Once a worker has been seen the record names it (and
        its private blocks, before a teardown), so a later pass can finish a
        teardown and prove that worker gone by id (review, Sol MEDIUM 3)."""
        if worker is not None and worker != self._worker:
            self._worker, self._blocks = worker, set()
        self._blocks |= {b for b in private_blocks if b}
        self._profile = profile if profile in SLEEPTIME_PROFILES else "off"
        key = self.store.begin_mutation(self.being, kind=HOLD_KIND, fields={
            "phase": phase, "profile": self._profile, "worker": self._worker,
            "private_blocks": sorted(self._blocks)})
        old, self.key = self.key, key
        if old is not None:
            self.store.settle_mutation(*old, completed=True)

    def record_inventory(self, worker: str, private_blocks) -> None:
        """Before a teardown's first change: name the worker and its private
        blocks in the record."""
        self.begin(_PHASE_FENCE, self._profile, worker=worker,
                   private_blocks=private_blocks)

    def inventory(self, rows=None) -> dict[str, set[str]]:
        """{worker id: its private block ids} named by these records (all
        of this being's unsettled ones by default)."""
        out: dict[str, set[str]] = {}
        for r in (self.pending() if rows is None else rows):
            fields = _hold_fields(r)
            wid = fields.get("worker")
            if isinstance(wid, str) and wid:
                out.setdefault(wid, set()).update(
                    b for b in (fields.get("private_blocks") or [])
                    if isinstance(b, str) and b)
        return out

    def transport_ended(self) -> None:
        """Stamp once the create's send is over (answered, failed or lost)."""
        if self.key is not None:
            self.store.abandon_mutation(*self.key)

    # -- a block attach in flight (review round 2, Sol HIGH 1) ---------------
    def begin_attach(self, block_id: str) -> tuple:
        """BEFORE a block attach to the being is sent: the record moves to
        the attach phase and names the block (the new row is written first).
        Unlike this op's fence row, no later begin() replaces it: only
        close_attach does, on proof, or a verified settle."""
        key = self.store.begin_mutation(self.being, kind=HOLD_KIND, fields={
            "phase": _PHASE_ATTACH, "profile": self._profile,
            "worker": self._worker, "private_blocks": sorted(self._blocks),
            "attaching": block_id})
        old, self.key = self.key, None
        if old is not None:
            # The attach record is durable now, so the send must go ahead and
            # its outcome be handled. A failure retiring the record it
            # replaces must not stop that (review round 3, Sol MEDIUM 1): a
            # raise here left an attach record for a send that was never
            # made, with no "send ended" stamp, which nothing could close.
            # The old record simply stays; the settle that follows a verified
            # fence or teardown clears every record of the being.
            try:
                self.store.settle_mutation(*old, completed=True)
            except Exception as e:
                logger.warning("sleeptime: the earlier record was not retired "
                               "(%s); it stays until the next settle",
                               type(e).__name__)
        return key

    def attach_send_ended(self, key: tuple) -> None:
        """Stamp once the attach's one send is over (answered, failed, lost)."""
        self.store.abandon_mutation(*key)

    def close_attach(self, row) -> None:
        """This attach can no longer change the worker (Letta refused it,
        it is seen landed, or it can no longer land): back to an ordinary
        fence-phase record (written first), which only a verified fence or
        a verified teardown settles."""
        fields = _hold_fields(row)
        worker = fields.get("worker")
        blocks = fields.get("private_blocks")
        self.store.begin_mutation(self.being, kind=HOLD_KIND, fields={
            "phase": _PHASE_FENCE,
            "profile": fields.get("profile") if fields.get("profile")
            in SLEEPTIME_PROFILES else "off",
            "worker": worker if isinstance(worker, str) and worker else None,
            "private_blocks": sorted(b for b in (blocks or [])
                                     if isinstance(b, str) and b)})
        self.store.settle_mutation(row.being, row.conversation_key, row.turn_id,
                                   completed=True)

    def attaches(self, rows=None) -> list:
        """The attach-phase records (of all this being's unsettled ones by
        default)."""
        return [r for r in (self.pending() if rows is None else rows)
                if _hold_phase(r) == _PHASE_ATTACH]

    def send_cannot_land(self, rows) -> bool:
        """Is every one of these records' sends over for good? Proven only
        when the send was stamped ended AND Letta's own process started
        after that stamp (the generic reconciler's rule): until then Letta
        may still be applying it."""
        reader = self._letta_started_at
        if reader is None:
            import turn_reconcile
            reader = turn_reconcile.docker_letta_started_at
        try:
            started = reader()
        except Exception:
            return False
        return isinstance(started, (int, float)) and all(
            r.mutation_abandoned_at is not None and started > r.mutation_abandoned_at
            for r in rows)

    def advance(self, profile: str, worker: str | None) -> None:
        """The create's group was seen: no create is in flight any more. Swap
        the record for a fence-phase one naming the worker (the new one is
        written first)."""
        self.begin(_PHASE_FENCE, profile, worker=worker)

    def settle(self, *, applied: bool) -> None:
        """Settle every sleeptime record of this being: applied = fenced and
        verified; not applied = no worker (verified gone, or proven never
        made)."""
        for r in self.pending():
            self.store.settle_mutation(r.being, r.conversation_key, r.turn_id,
                                       completed=applied)
        self.key, self._worker, self._blocks = None, None, set()

    def create_cannot_land(self, rows) -> bool:
        """Can no create from these records still appear? A fence-phase row had
        no create in flight. A create-phase row is proven only when its send
        was stamped ended AND Letta's own process started after that stamp
        (the generic reconciler's rule): until then Letta may still be applying
        it. Combined with a successful listing that shows no group, that is
        proof of none."""
        creates = [r for r in rows if _hold_phase(r) == _PHASE_CREATE]
        return not creates or self.send_cannot_land(creates)


def pending_beings(store=None) -> list[str]:
    """Names of beings with an unsettled sleeptime record (names only)."""
    if store is None:
        store = SetupHold("").store
    return sorted({r.being for r in store.unresolved() if r.mutation_kind == HOLD_KIND})


def _env() -> dict:
    env: dict[str, str] = {}
    for raw in ENV_FILE.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def _rest() -> tuple[str, dict]:
    e = _env()
    base = e.get("LETTA_BASE_URL", "http://127.0.0.1:8283").rstrip("/")
    return base, {"Authorization": f"Bearer {e['LETTA_SERVER_PASSWORD']}"}


# ── pure catalog helpers ─────────────────────────────────────────────────────

# Handles of bodies that load on this computer's one graphics card: Ollama's,
# and a llama.cpp body's (model_swap.LLAMACPP_HANDLE_PREFIX). Nothing here
# schedules the card; the rule is only that a worker on one of these is never
# made without the Steward's say-so (O3-06 / K-S2).
_LOCAL_BODY_PREFIXES = ("ollama/", "openai-proxy/")


def model_is_local_body(handle) -> bool:
    """True when `handle` names a model that loads on this computer."""
    return isinstance(handle, str) and handle.startswith(_LOCAL_BODY_PREFIXES)


def profile_spec(profile: str) -> dict:
    if profile not in SLEEPTIME_PROFILES:
        raise SleeptimeValidationError(f"unknown sleeptime profile: {profile!r}")
    return SLEEPTIME_PROFILES[profile]


def allowed_blocks(profile: str) -> list[str]:
    """The profile's allowed block labels with the PROTECTED FLOOR stripped.

    Pure + defensive: even if a profile mistakenly lists an identity block, it
    can never reach the sleeptime agent. Order-preserving, deduped."""
    spec = profile_spec(profile)
    seen, out = set(), []
    for b in spec["allowed_blocks"]:
        if b in PROTECTED_SLEEPTIME_BLOCKS:
            continue
        if b not in seen:
            seen.add(b); out.append(b)
    return out


def catalog_summary() -> list[dict]:
    """Metadata-only view of the profiles (for a future Well-Being Center surface).
    worker_model / worker_local (O3-06): the model a profile's worker runs on,
    and whether it loads on this computer — what the card needs to ask the
    Steward before it sends ack_local_worker."""
    return [{
        "profile": name, "enabled": s["enabled"], "frequency": s["frequency"],
        "allowed_blocks": allowed_blocks(name), "active": name in ACTIVE_PROFILES,
        "worker_model": s["model"],
        "worker_local": model_is_local_body(s["model"]),
    } for name, s in SLEEPTIME_PROFILES.items()]


def valid_frequency(freq) -> bool:
    """True iff `freq` is an int within [MIN, MAX]. Rejects bool (int subclass)."""
    if isinstance(freq, bool):
        return False
    return isinstance(freq, int) and SLEEPTIME_FREQ_MIN <= freq <= SLEEPTIME_FREQ_MAX


def focus_within_bounds(focus) -> bool:
    """None/empty is fine (no focus); else a str whose stripped length is
    <= SLEEPTIME_FOCUS_MAX. Used by the route to refuse oversized focus (422)
    BEFORE any Letta call."""
    if focus is None:
        return True
    if not isinstance(focus, str):
        return False
    return len(focus.strip()) <= SLEEPTIME_FOCUS_MAX


def sanitize_focus(focus) -> str:
    """Normalize for injection: collapse all whitespace/newlines to single
    spaces, strip, truncate to SLEEPTIME_FOCUS_MAX. '' for None/empty/non-string.
    Defense-in-depth; the route also bounds-checks first."""
    if not isinstance(focus, str):
        return ""
    return " ".join(focus.split())[:SLEEPTIME_FOCUS_MAX]


def _worker_persona_text(focus=None) -> str:
    """Base SLEEPTIME_WORKER_PERSONA, plus an optional bounded focus line
    appended AFTER the hard rules — attention only, never permission. The base
    hard rules (write only to memory_inbox; never edit other blocks) MUST remain
    intact and first. Never logged/printed."""
    base = SLEEPTIME_WORKER_PERSONA
    foc = sanitize_focus(focus)
    return base + f"\nReflection focus for this being: {foc}" if foc else base


# ── REST: find the sleeptime group / agent (SDK field is None on 0.16.7) ─────

def _agent_sleeptime_group(main_id: str, retries: int = 5, *,
                           strict: bool = False) -> dict | None:
    """Find this agent's sleeptime group via REST (the SDK field is None on
    0.16.7). LENIENT match: the group whose manager is this agent, OR that
    contains it.

    strict=False (default — the enable path): retry until the group appears (it
    can lag a beat after enable), swallowing read errors, and return None after
    the retries whether the cause was absence or a read failure.

    strict=True (read_state / display): a display read must DISTINGUISH a read
    failure from genuine absence (R2-005) — return None on the FIRST SUCCESSFUL
    listing that shows no group, and RAISE SleeptimeError when the listing never
    succeeds, so the state route can show 'unreachable' rather than a false
    'disabled'."""
    import time as _t
    last_err = "no attempt"
    for attempt in range(retries):
        try:
            base, H = _rest()
            r = httpx.get(f"{base}/v1/groups/", headers=H, timeout=30)
            if r.status_code == 200:
                for g in r.json():
                    if g.get("manager_type") != "sleeptime":
                        continue
                    if g.get("manager_agent_id") == main_id or \
                            main_id in (g.get("agent_ids") or []):
                        return g
                if strict:
                    return None          # a successful listing shows no group
            else:
                last_err = f"HTTP {r.status_code}"
        except Exception as e:
            last_err = type(e).__name__
        if attempt < retries - 1:
            _t.sleep(0.6)
    if strict:
        raise SleeptimeError(f"could not list sleeptime groups ({last_err})")
    return None


def _owned_sleeptime_group(main_id: str, retries: int = 5) -> dict | None:
    """The sleeptime group this agent MANAGES (manager_agent_id == main_id), or
    None when a SUCCESSFUL listing shows none. Raises SleeptimeError when the
    listing itself never succeeds — a read failure means UNKNOWN, never
    'disabled' (R2-005). Destructive paths (disable) use THIS matcher: the
    lenient contains-fallback in _agent_sleeptime_group could select a group
    some OTHER agent manages, and deleting that would tear down the foreign
    manager's apparatus (the same structural rule the BUG-06 teardown keeps)."""
    import time as _t
    last_err = "no attempt"
    for attempt in range(retries):
        try:
            base, H = _rest()
            r = httpx.get(f"{base}/v1/groups/", headers=H, timeout=30)
            if r.status_code == 200:
                for g in r.json():
                    if g.get("manager_type") != "sleeptime":
                        continue
                    if g.get("manager_agent_id") == main_id:
                        return g
                return None          # successful listing, no owned group
            last_err = f"HTTP {r.status_code}"
        except Exception as e:
            last_err = type(e).__name__
        if attempt < retries - 1:
            _t.sleep(0.6)
    raise SleeptimeError(f"could not list sleeptime groups ({last_err})")


def _sleeptime_agent_id(group: dict, main_id: str) -> str | None:
    for a in (group.get("agent_ids") or []):
        if a != main_id:
            return a
    return None


def _set_frequency(group_id: str, main_id: str, freq: int) -> bool:
    """True when the cadence PATCH was accepted. A transport failure (no
    answer) is False too, never an escaping exception (R05): the caller treats
    False as a failure after the worker exists, and the cadence is re-read
    before success is reported either way."""
    try:
        base, H = _rest()
        r = httpx.patch(f"{base}/v1/groups/{group_id}", headers=H, timeout=30,
                        json={"manager_config": {"manager_type": "sleeptime",
                                                 "manager_agent_id": main_id,
                                                 "sleeptime_agent_frequency": int(freq)}})
    except Exception as e:
        logger.warning("sleeptime cadence write failed (%s)", type(e).__name__)
        return False
    return r.status_code < 300


# ── the worker's runs (item 2b) ──────────────────────────────────────────────
# Letta schedules a worker run only from a turn of the being, and every Hearth
# turn holds the being's turn lease — so a caller holding that lease has
# already stopped NEW scheduling. A run that began before the lease was taken
# may still be writing; Letta records it as a run of the worker agent (SDK:
# runs.list(agent_id=, active=True)). Before the fence or the teardown is
# touched it is waited for (bounded), and a run still going — or runs that
# cannot be seen — refuse with SleeptimeBusy: nothing is changed.
# THE ONE THING NO OFFLINE TEST CAN SETTLE. Everything below takes "Letta
# lists no active run of the worker" as "the worker is quiet". That holds only
# if Letta 0.16.8 really lists a worker's own (background) run under the
# worker's agent id while it runs — which has not been checked against a
# running Letta. Until that check has passed on a disposable being and is
# recorded here, no worker is made (enable_sleeptime refuses with
# SleeptimeNotYet), so the unproven reading is never relied on: a being
# without a worker has no run to race. A worker that already exists can
# still be fenced and removed. Set this to True only in the commit that
# records the passed check (the stream's report gives the exact steps); if
# the check fails, leave it False — the quiet check then needs another
# source of truth before Sleeptime can be offered.
# PASSED 2026-10-11 on a disposable probe, Letta 0.16.8: three worker runs,
# each listed `running` by runs.list(agent_id=<worker>, active=True) for as
# long as the worker wrote and `completed` after (their `background` flag is
# False, so the background=True listing never shows them); a block attached
# to the being was on its worker at the first look.
WORKER_RUNS_SEEN_LIVE = True

QUIET_WAIT_S = 20.0          # no new look at the worker's runs after this
QUIET_POLL_S = 2.0
_RUNS_PAGE = 50
_RUNS_TIMEOUT_S = 10.0       # each runs listing, one send (no SDK retries)
_RUN_DONE = frozenset({"completed", "failed", "cancelled"})
_now = time.monotonic        # elapsed time for the bound below


def _bounded_read(fn, seconds: float):
    """fn() with a limit on ELAPSED time: it runs in a helper thread that is
    given up on after `seconds` (TimeoutError). An HTTP timeout bounds silence
    between bytes, not the whole answer. Only ever a read: one that is given
    up on changes nothing and ends by its own timeout."""
    box: dict = {}

    def _run():
        try:
            box["value"] = fn()
        except BaseException as e:      # noqa: BLE001 — handed to the caller
            box["error"] = e

    t = threading.Thread(target=_run, name="sleeptime-read", daemon=True)
    t.start()
    t.join(max(0.0, seconds))
    if t.is_alive():
        raise TimeoutError("the read did not finish in time")
    if "error" in box:
        raise box["error"]
    return box.get("value")


def _run_started(run) -> float | None:
    at = getattr(run, "created_at", None)
    try:
        return at.timestamp() if at is not None else None
    except Exception:
        return None


def _worker_quiet(client, sid: str | None, *, letta_started_at=None,
                  wait_s: float | None = None, poll_s: float | None = None) -> None:
    """Return once the worker shows no active run; raise SleeptimeBusy when one
    is still active after the bounded wait, or when its runs cannot be read.
    A run recorded as active but created before Letta's own process last
    started cannot still be running (its process is gone) and is not counted;
    when that start time cannot be read such a run counts as active.

    Two listings per poll (review, Grok MEDIUM 4): the plain one, then — when
    it shows nothing that can still be running — the same with
    background=True. Per the installed SDK the plain one already sets no
    background filter (the parameter is omitted), so it should include
    background runs; the second listing costs one read and does not rest on
    that. The stale-run rule is applied to each listing BEFORE the choice is
    made (review round 2): a run left over from before Letta's last start
    never stands in for the background look, and a stale background run does
    not block either. A full page that shows nothing live is not proof (the
    next page is unread): busy, unknown.

    The bound is on elapsed time (review round 2, Sol LOW 3): no look begins
    after `wait_s`, and every read — each listing, one send, and the read of
    Letta's start time — is given up on by the wall clock at
    wait_s + _RUNS_TIMEOUT_S from the start, whatever its own HTTP timeout
    does. So the whole check answers within QUIET_WAIT_S + _RUNS_TIMEOUT_S
    (30 s); a read that is given up on is "could not be seen": busy, unknown.
    The number of looks stays bounded as well."""
    if not sid:
        return
    wait_s = QUIET_WAIT_S if wait_s is None else wait_s
    poll_s = QUIET_POLL_S if poll_s is None else poll_s
    attempts = max(1, int(wait_s // poll_s) + 1) if poll_s > 0 else 1
    look_until = _now() + max(0.0, wait_s)
    hard_stop = look_until + _RUNS_TIMEOUT_S
    started = None
    runs_api = (client.with_options(max_retries=0).runs
                if callable(getattr(client, "with_options", None)) else client.runs)

    def _listing(**extra):
        try:
            budget = min(_RUNS_TIMEOUT_S, hard_stop - _now())
            if budget <= 0:
                raise TimeoutError("no time left for another listing")
            page = _bounded_read(
                lambda: runs_api.list(agent_id=sid, active=True,
                                      limit=_RUNS_PAGE, timeout=budget, **extra),
                budget)
            items = getattr(page, "items", None)
            runs = list(items if items is not None else page)
        except Exception as e:
            raise SleeptimeBusy(
                "Letta did not show whether the sleeptime worker is running "
                f"({type(e).__name__}); nothing was changed", unknown=True)
        live = [r for r in runs if getattr(r, "status", None) not in _RUN_DONE]
        if not live and len(runs) >= _RUNS_PAGE:
            raise SleeptimeBusy(
                "Letta showed a full page of the sleeptime worker's runs, so "
                "whether one is running could not be told; nothing was "
                "changed", unknown=True)
        return runs, live

    def _still_running(runs, live):
        """`live` without the runs created before Letta's own process last
        started. A full page keeps them all (the next page is unread), and so
        does a start time that cannot be read."""
        nonlocal started
        if not live or len(runs) >= _RUNS_PAGE:
            return live
        if started is None:
            reader = letta_started_at
            if reader is None:
                import turn_reconcile
                reader = turn_reconcile.docker_letta_started_at
            try:
                started = _bounded_read(
                    reader, min(_RUNS_TIMEOUT_S, hard_stop - _now())) or 0.0
            except Exception:
                started = 0.0
        if not started:
            return live
        return [r for r in live if (_run_started(r) or started) >= started]

    for n in range(attempts):
        live = _still_running(*_listing())
        if not live:
            live = _still_running(*_listing(background=True))
        if not live:
            return
        left = look_until - _now()
        if n + 1 >= attempts or left <= 0:
            break
        time.sleep(min(poll_s, left))
    raise SleeptimeBusy(
        "the sleeptime worker is running right now; nothing was changed")


# ── block helpers ────────────────────────────────────────────────────────────

def _main_blocks_by_label(client, main_id: str) -> dict[str, str]:
    return {getattr(b, "label", ""): getattr(b, "id", "")
            for b in client.agents.blocks.list(agent_id=main_id)}


def _ensure_block_on_main(client, main_id: str, label: str) -> str:
    """Ensure a memory block `label` exists and is attached to the main agent
    (so the being sees it in-context). Returns its block id. The inbox gets a
    descriptive note; other allowed working blocks get an empty stub."""
    existing = _main_blocks_by_label(client, main_id)
    if label in existing and existing[label]:
        return existing[label]
    desc = MEMORY_INBOX_DESCRIPTION if label == MEMORY_INBOX_LABEL else \
        f"Sleeptime working block ({label}) — proposals/notes for review."
    blk = one_shot_client(client).blocks.create(label=label, value="", description=desc,
                               limit=MEMORY_INBOX_LIMIT)
    bid = getattr(blk, "id", None)
    if not bid:
        raise SleeptimeError(f"failed to create block {label!r}")
    client.agents.blocks.attach(bid, agent_id=main_id)
    return bid


# ── engine ───────────────────────────────────────────────────────────────────

def _worker_model(client, sid: str) -> str | None:
    """The model the worker is on, as Letta stores it (handle, else model —
    the same reading model_swap._handle_of uses). Raises when it cannot be
    read. Never the being's agent: `sid` is the worker's id."""
    cfg = getattr(client.agents.retrieve(agent_id=sid), "llm_config", None)
    return getattr(cfg, "handle", None) or getattr(cfg, "model", None)


def read_state(client, main_id: str) -> dict:
    """{enabled, frequency, sleeptime_attached_labels, worker_model} — labels
    and a model handle only, no values. worker_model is the model the worker
    is on as Letta stores it, None when there is no worker or it could not be
    read (display only; enable proves it with its own read-back).
    DISPLAY-ONLY, but HONEST about the difference between disabled and unknown
    (B8): a SUCCESSFUL group listing that shows none -> genuinely disabled; a
    listing that never succeeds RAISES SleeptimeError (unknown, R2-005), which
    the state route (manage_router) renders as live_state 'unreachable' rather
    than a false 'disabled'. Both mutation callers stay safe under a raise: the
    route's try/except surfaces 'unreachable', enable's convergence check treats
    it as fail-closed, and _live_group_present catches it as 'nothing to repair'.
    Never use this as a success verdict for a mutation — disable proves its own
    convergence with strict reads (R2-005)."""
    g = _agent_sleeptime_group(main_id, strict=True)
    if not g:
        return {"enabled": False, "frequency": None,
                "sleeptime_attached_labels": [], "worker_model": None}
    sid = _sleeptime_agent_id(g, main_id)
    labels = []
    worker_model = None
    if sid:
        try:
            labels = sorted(getattr(b, "label", "?")
                            for b in client.agents.blocks.list(agent_id=sid))
        except Exception:
            labels = []
        try:
            worker_model = _worker_model(client, sid)
        except Exception:
            worker_model = None
    return {"enabled": True, "frequency": g.get("sleeptime_agent_frequency"),
            "sleeptime_attached_labels": labels, "worker_model": worker_model}


def _gone(base: str, H: dict, kind: str, rid: str, what: str) -> bool:
    """True when Letta answers 404/410 for this id, False when it is there.
    Raises SleeptimeError when it cannot be told: unknown is never gone."""
    try:
        r = httpx.get(f"{base}/v1/{kind}/{rid}", headers=H, timeout=30)
    except Exception as e:
        raise SleeptimeError(f"could not verify {what} is gone ({type(e).__name__})")
    if r.status_code < 300:
        return False
    if r.status_code in (404, 410):
        return True
    raise SleeptimeError(f"could not verify {what} is gone (HTTP {r.status_code})")


def _remove_strays(client, main_id: str, hold: "SetupHold | None", keep,
                   *, letta_started_at=None) -> None:
    """Every worker the being's record names that is not `keep` (the worker
    a group lists now): a teardown deleted its group and then failed or died,
    or its group vanished. No group lists it, so only its id can prove it
    gone. A live one is waited for (item 2b) and deleted, with its private
    blocks (never a block attached to the being now); then each is verified
    404 by id. Raises SleeptimeBusy, or SleeptimeError when any cannot be
    proven gone — the record stays, so the being stays paused."""
    strays = {w: b for w, b in (hold.inventory() if hold is not None else {}).items()
              if w != keep}
    if not strays:
        return
    base, H = _rest()
    alive = [w for w in strays if not _gone(base, H, "agents", w, "a worker agent")]
    for wid in alive:
        _worker_quiet(client, wid, letta_started_at=letta_started_at)
    try:
        main_block_ids = set(_main_blocks_by_label(client, main_id).values())
    except Exception as e:
        raise SleeptimeError(
            f"could not read the main agent's blocks ({type(e).__name__})")
    bids = sorted(set().union(*strays.values()) - main_block_ids)
    for wid in alive:
        try:
            client.agents.delete(agent_id=wid)
        except Exception:
            pass
    for bid in bids:
        try:
            client.blocks.delete(bid)
        except Exception:
            pass
    for wid in strays:
        if not _gone(base, H, "agents", wid, "a worker agent"):
            raise SleeptimeError("an earlier sleeptime worker is still present")
    for bid in bids:
        if not _gone(base, H, "blocks", bid, "a worker-private block"):
            raise SleeptimeError("a worker-private block survived")


def disable_sleeptime(client, main_id: str, *, quiesce: bool = False,
                      letta_started_at=None, hold: "SetupHold | None" = None) -> dict:
    """Turn sleeptime OFF and FULLY tear down the apparatus, preserving the
    being's memory_inbox (and every shared being block). Default-off beings
    never call this.

    Finding (Letta 0.16.7): agents.update(enable_sleeptime=False) flips the flag
    but does NOT remove the sleeptime group or worker. So we additionally DELETE
    the group, delete the worker agent (group-delete does not cascade to it),
    and delete ONLY the worker's PRIVATE blocks (attached to the worker but not
    the main agent).

    Fail-closed (R2-005 — the disable mirror of GPT-NEW-009's enable
    convergence). Only a group THIS agent MANAGES is ever torn down (the
    lenient participant match could select another agent's apparatus); the
    group DELETE's HTTP status is honored; the pre-teardown inventories must be
    READABLE (deleting blind is how residue is born); and success is reported
    only after a convergence re-read proves the apparatus is GONE — a
    successful listing with no owned group, the worker verified 404 over REST,
    and every deleted private block verified 404. Any verification read that
    cannot complete raises (UNKNOWN is never reported as disabled), so the
    route persists profile 'off' + applied:true only on proven convergence —
    a raise reaches _sleeptime_op's honest failed-partway path.

    quiesce (item 2b; Disable, Repair and the reconcile pass it, under the
    being's lease): before anything is touched, wait (bounded) for a worker
    run in flight, or refuse with SleeptimeBusy. The teardown that follows a
    failed enable does not — its enable already checked, under the same lease.
    A being delete does not either (everything of the being is deleted).

    hold (review, Sol MEDIUM 3): the being's unfinished-setup record. Before
    the first change it is rewritten to name the worker and its private
    blocks, so a teardown that deletes the group and then fails or dies is
    finished from the record by a later pass. Every worker an earlier record
    named is torn down and verified gone BY ID, even when no group lists it
    any more: an empty group listing alone never proves a worker gone."""
    # 1) locate the OWNED group + worker BEFORE toggling (raises if the listing
    #    is unreadable; a foreign-managed group is never selected).
    g = _owned_sleeptime_group(main_id)
    sid = _sleeptime_agent_id(g, main_id) if g else None
    if quiesce:
        _worker_quiet(client, sid, letta_started_at=letta_started_at)
    # 1b) workers the record names that no group lists (Sol MEDIUM 3).
    _remove_strays(client, main_id, hold, sid, letta_started_at=letta_started_at)

    # 2) capture the shared (main) block ids and the worker's attached blocks, so
    #    a PRIVATE worker block (memory_persona) is distinguishable from a SHARED
    #    being block (memory_inbox, which MUST survive). Unreadable -> raise.
    try:
        main_block_ids = set(_main_blocks_by_label(client, main_id).values())
    except Exception as e:
        raise SleeptimeError(
            f"could not read the main agent's blocks ({type(e).__name__})")
    worker_blocks: list[tuple[str, str]] = []
    if sid:
        try:
            worker_blocks = [(getattr(b, "label", ""), getattr(b, "id", ""))
                             for b in client.agents.blocks.list(agent_id=sid)]
        except Exception as e:
            raise SleeptimeError(
                f"could not read the worker's blocks ({type(e).__name__})")
    private_bids = [bid for _label, bid in worker_blocks
                    if bid and bid not in main_block_ids]
    if hold is not None and sid:
        # an earlier record may name private blocks the worker no longer lists
        private_bids += sorted(b for b in hold.inventory().get(sid, set())
                               if b not in main_block_ids and b not in private_bids)
        # 2b) DURABLE FIRST: the record names what is about to be torn down.
        hold.record_inventory(sid, private_bids)

    # 3) best-effort flag toggle (harmless; insufficient ALONE on 0.16.7).
    try:
        client.agents.update(agent_id=main_id, enable_sleeptime=False)
    except Exception:
        pass

    # 4) explicit group teardown (the proven removal on 0.16.7) — the DELETE
    #    status is honored: already-gone (404/410) is fine, anything else
    #    non-2xx is a hard failure, never a silent success.
    if g and g.get("id"):
        try:
            base, H = _rest()
            r = httpx.delete(f"{base}/v1/groups/{g['id']}", headers=H, timeout=30)
        except Exception as e:
            raise SleeptimeError(
                f"sleeptime group delete failed ({type(e).__name__})")
        if r.status_code >= 300 and r.status_code not in (404, 410):
            raise SleeptimeError(
                f"sleeptime group delete failed (HTTP {r.status_code})")

    # 5) delete the worker agent (group-delete does NOT cascade to it). An
    #    individual failure is tolerated HERE — the convergence check below is
    #    the authority on whether it is actually gone.
    if sid:
        try:
            client.agents.delete(agent_id=sid)
        except Exception:
            pass

    # 6) delete ONLY the worker's PRIVATE blocks (attached to the worker, NOT to
    #    the main agent). NEVER touch a shared being block — memory_inbox and
    #    every being block survive.
    for bid in private_bids:
        try:
            client.blocks.delete(bid)
        except Exception:
            pass

    # 7) CONVERGENCE (R2-005): prove the teardown landed before reporting it.
    #    (a) a SUCCESSFUL listing shows no group managed by this agent.
    if _owned_sleeptime_group(main_id, retries=2) is not None:
        raise SleeptimeError("sleeptime group still present after disable")
    #    (b) the worker agent is verified GONE over REST (404/410) — present is
    #    a failed teardown; unfetchable is UNKNOWN, and neither reads disabled.
    base, H = _rest()
    if sid and not _gone(base, H, "agents", sid, "the worker agent"):
        raise SleeptimeError("worker agent still present after disable")
    #    (c) every deleted worker-private block is verified gone the same way.
    for bid in private_bids:
        if not _gone(base, H, "blocks", bid, "a worker-private block"):
            raise SleeptimeError("a worker-private block survived disable")

    # Proven converged — return the read_state shape, constructed from the
    # proof above (never via the lenient read_state, whose read-failure ->
    # "disabled" collapse is exactly what this convergence replaces).
    return {"enabled": False, "frequency": None, "sleeptime_attached_labels": []}


def _fence_drift(client, main_id: str, sid: str, targets) -> tuple[set, set]:
    """(leaked, missing): the being's shared blocks on the worker beyond the
    allowed targets, and the targets not attached. Only blocks SHARED with the
    main agent count — the worker's own memory_persona is not a being block."""
    main_ids_now = set(_main_blocks_by_label(client, main_id).values())
    shared_on_worker = {getattr(b, "label", "")
                        for b in client.agents.blocks.list(agent_id=sid)
                        if getattr(b, "id", "") in main_ids_now}
    want = set(targets)
    return shared_on_worker - want, want - shared_on_worker


def _teardown_then_raise(client, main_id: str, why: str,
                         hold: "SetupHold | None" = None) -> None:
    """Fail closed FOR REAL: tear the apparatus down (disable_sleeptime's proven,
    convergence-checked path — the being's blocks survive), so a worker with a
    broken fence or a stale view can never be scheduled again, then raise
    SleeptimeTornDown (the teardown verified) or SleeptimeUnsafe (it was not).
    No second wait for a worker run (item 2b): the enable that reached here
    checked the worker was quiet, or had just made it, under the same lease,
    and a broken fence is better gone than waited on. With the record, the
    teardown names what it removes in it first (Sol MEDIUM 3)."""
    try:
        disable_sleeptime(client, main_id, hold=hold)
    except Exception as e:
        raise SleeptimeUnsafe(
            f"{why} — and the teardown that should switch sleeptime off failed "
            f"too ({type(e).__name__}); run Disable or Repair before the "
            "being's next turn")
    raise SleeptimeTornDown(
        f"{why} — sleeptime was switched off (torn down) so its worker cannot be "
        "scheduled; apply it again once the cause is fixed")


def _why(exc: BaseException) -> str:
    """This module's own messages carry labels and counts only; anything else
    is named by type (an SDK error's text can quote response data)."""
    return str(exc) if isinstance(exc, SleeptimeError) else type(exc).__name__


def _stored_memory_section(client, agent_id: str) -> str:
    """The <memory_blocks> section of the agent's STORED system message, read
    back by export (the in-context system message; AGENTS §6 — a recompile's
    return value is never the evidence). Raises when it cannot be read."""
    raw = client.agents.export_file(agent_id=agent_id)
    doc = json.loads(raw) if isinstance(raw, (str, bytes, bytearray)) else raw
    agent = doc["agents"][0]
    first = agent["in_context_message_ids"][0]
    msg = next(m for m in (agent.get("messages") or []) if m.get("id") == first)
    content = msg.get("content")
    text = content if isinstance(content, str) else "".join(
        p.get("text", "") for p in (content or []) if isinstance(p, dict))
    start = text.find("<memory_blocks>")
    end = text.rfind("</memory_blocks>")
    if start < 0 or end < start:
        raise SleeptimeError("the worker's stored view has no memory section")
    return text[start:end]


def _verify_worker_view(client, main_id: str, sid: str, targets) -> None:
    """Prove what the worker will READ: its stored view carries every allowed
    target and none of the being's other blocks (nor the protected floor).
    A block renders as a `<label>` line; a value line that happens to look like
    a forbidden tag only errs toward tearing down. Raises SleeptimeError on
    drift or when the view cannot be read."""
    forbidden = (set(_main_blocks_by_label(client, main_id)) - set(targets)) \
        | PROTECTED_SLEEPTIME_BLOCKS
    lines = {ln.strip() for ln in _stored_memory_section(client, sid).splitlines()}
    leaked = sorted(l for l in forbidden if l and f"<{l}>" in lines)
    missing = sorted(t for t in targets if f"<{t}>" not in lines)
    if leaked or missing:
        raise SleeptimeError(
            "the sleeptime worker's stored view did not match the fence "
            f"(leaked={leaked}, missing={missing})")


def _fence_or_teardown(client, main_id: str, sid: str, targets,
                       hold: "SetupHold | None" = None) -> None:
    """The fence verified, or the apparatus torn down: drift AND a check that
    cannot complete (unknown is never safe — R2-005's rule) both tear down
    before raising. Returns only when the worker's shared being blocks are
    exactly the allowed targets."""
    try:
        leaked, missing = _fence_drift(client, main_id, sid, targets)
    except Exception as e:
        _teardown_then_raise(
            client, main_id,
            f"could not verify the sleeptime block fence ({type(e).__name__})",
            hold)
    if leaked or missing:
        _teardown_then_raise(
            client, main_id,
            "sleeptime block fence did not converge to the requested set "
            f"(leaked={sorted(leaked)}, missing={sorted(missing)})", hold)


def enable_sleeptime(client, main_id: str, profile: str, *,
                     focus=None, frequency=None, hold: SetupHold | None = None,
                     allow_create: bool = True,
                     after_block_add: bool = False,
                     ack_local_worker: bool = False) -> dict:
    """Enable + FENCE sleeptime for one being's agent under `profile`, with
    optional keyword-only `focus` (appended to the worker persona, attention-only)
    and `frequency` (cadence override, bounds-checked) — `off` ignores both.

    Steps: validate (active profiles only); off -> disable; otherwise ensure the
    allowed blocks exist on the main agent (in-context), toggle enable_sleeptime
    on (post-create toggle works on 0.16.7), find the sleeptime agent via REST,
    SET its attached block set to EXACTLY the profile's protected-stripped
    allowed set (detach the identity floor and everything else), set the group
    frequency, set the sleeptime agent's (local) model and read it back
    (a worker on any other model is torn down; `worker_model`), and
    recompile the being's view (best-effort; `view_refreshed`) and the
    worker's (fail-closed — part of the fence). The fence is checked right
    after the detach/attach step, before anything can rebuild the worker's
    view, and again at the end; fence drift or a failed worker refresh tears
    the apparatus down before the raise, so the worker cannot be scheduled
    again (the being's blocks survive).
    Returns read_state(). Fail-closed: raises SleeptimeError on a hard failure
    AND (GPT-NEW-009) on a fence/cadence NON-CONVERGENCE — the per-op fence
    writes are best-effort, so success is reported only after re-reading the
    worker and confirming its shared being-block set is EXACTLY the allowed
    targets (no identity leak, no missing target), enabled, at the requested
    cadence. (The caller treats provisioning's sleeptime step as best-effort.)

    hold (R04): the being's unfinished-setup record. With it, the record is
    written BEFORE the worker-creating write (and before a re-fence), and
    settled only from Letta's state; an earlier unsettled record is settled
    first — an existing worker is fenced, or none is proven — and while it
    cannot be, SleeptimeSetupPending is raised and nothing is created. Without
    a hold (older callers) nothing is recorded. A lost answer at the create is
    never repeated: the group is re-read, and a worker found is fenced like any
    other; none found is SleeptimeSetupPending.
    allow_create=False (the reconcile at server start, a re-fence after a
    block is added): never create; no worker -> the disabled shape.
    after_block_add=True (only that re-fence): the caller's guard saw the
    worker a moment ago, under the same lease. A group listing that comes
    back empty now is not a request to switch Sleeptime off: nothing is
    removed, SleeptimeSetupPending is raised and the record stays for Repair
    (review round 3, Sol LOW 2).
    ack_local_worker (O3-06): making a NEW worker whose model loads on this
    computer is refused (SleeptimeLocalWorkerUnconfirmed, no create sent)
    unless this is True — the caller's word that the Steward confirmed a
    second model on the graphics card. A worker that already exists is
    fenced, repaired or removed without it."""
    if profile not in ACTIVE_PROFILES:
        raise SleeptimeValidationError(
            f"profile {profile!r} is defined but not activated in v0 "
            f"(active: {sorted(ACTIVE_PROFILES)})")
    if profile == "off":
        return _disable_settling(client, main_id, hold)

    targets = allowed_blocks(profile)          # protected floor already stripped
    if not targets:
        raise SleeptimeValidationError(
            f"profile {profile!r} has no non-protected targets")

    if frequency is not None and not valid_frequency(frequency):
        raise SleeptimeValidationError(
            f"frequency out of range [{SLEEPTIME_FREQ_MIN},{SLEEPTIME_FREQ_MAX}]")

    # 0) Read first, including on a subsequent apply after a lost answer. An
    #    existing group follows the ordinary fence/repair below; only proven
    #    absence permits the worker-creating write. A failed read never does.
    #    An earlier unfinished setup with no group visible is settled only on
    #    proof that its create cannot still land (R04).
    g = _owned_sleeptime_group(main_id)
    prior = hold.pending() if hold is not None else []
    started = getattr(hold, "_letta_started_at", None)
    cleared = removed_worker = False         # what this call's recovery did
    if prior and hold.attaches(prior):
        # A block attach whose outcome is unknown may still land on the
        # worker: until it is proven over, nothing is fenced, settled or
        # created — the fence as it looks now proves nothing (Sol HIGH 1).
        _close_attaches(client, main_id, hold, g, prior)
        prior = hold.pending()
    if after_block_add and not g and prior and hold.inventory(prior):
        raise SleeptimeSetupPending(
            "the Sleeptime worker seen before this block add was not listed "
            "after it; nothing was removed")
    if prior:
        # A worker an earlier record saw that no group lists now is proven
        # gone only by its id (never by an empty listing): removed and
        # verified first, or the record stays (Sol MEDIUM 3).
        try:
            _remove_strays(client, main_id, hold,
                           _sleeptime_agent_id(g, main_id) if g else None,
                           letta_started_at=started)
        except SleeptimeBusy:
            raise
        except Exception as e:
            raise SleeptimeUnsafe(
                "a sleeptime worker an earlier setup saw could not be verified "
                f"gone ({_why(e)}); nothing was created")
    if not g and prior:
        if not hold.create_cannot_land(prior):
            raise SleeptimeSetupPending(
                "an earlier sleeptime setup may still be landing in Letta; "
                "nothing was created")
        cleared, removed_worker = True, bool(hold.inventory(prior))
        hold.settle(applied=False)           # proven: no worker, none coming
    if not g and not allow_create:
        return {"enabled": False, "frequency": None, "sleeptime_attached_labels": []}
    if not g and not WORKER_RUNS_SEEN_LIVE:
        # No worker is made while "no run listed" is unproven as "quiet"
        # (see WORKER_RUNS_SEEN_LIVE). No create was sent or recorded; the
        # words name any recovery this call finished first.
        raise SleeptimeNotYet(cleared=cleared, removed_worker=removed_worker)
    if not g and not ack_local_worker \
            and model_is_local_body(profile_spec(profile)["model"]):
        # No worker, and this call would make one on a model that loads on
        # this computer: only with the Steward's confirmation (O3-06). No
        # create was sent or recorded; like the gate above, the words name
        # any recovery this call finished first.
        raise SleeptimeLocalWorkerUnconfirmed(
            profile_spec(profile)["model"],
            cleared=cleared, removed_worker=removed_worker)
    if g:                                    # item 2b: never race a worker run
        _worker_quiet(client, _sleeptime_agent_id(g, main_id),
                      letta_started_at=started)

    if hold is not None:
        hold.begin(_PHASE_FENCE if g else _PHASE_CREATE, profile,
                   worker=_sleeptime_agent_id(g, main_id) if g else None)
    sent = {"worker": g is not None}
    try:
        state = _enable_held(client, main_id, profile, targets, g, focus,
                             frequency, hold, sent)
    except SleeptimeSetupPending:
        raise
    except SleeptimeTornDown:
        if hold is not None:
            hold.settle(applied=False)       # verified gone: nothing left on
        raise
    except SleeptimeUnsafe:
        raise                                # the record keeps the being paused
    except BaseException:
        if hold is not None and not sent["worker"]:
            hold.settle(applied=False)       # nothing reached a worker
        raise
    if hold is not None:
        hold.settle(applied=True)
    return state


def _disable_settling(client, main_id: str, hold: SetupHold | None) -> dict:
    """Profile off (Disable — always with its record now — Repair or the
    reconcile with a manifest that says off). The teardown writes its record
    before its first change and settles it only on a verified teardown of
    the group's worker and of every worker a record named (Sol MEDIUM 3). A
    create-phase record with no group visible is settled only on proof that
    its create cannot still land."""
    started = getattr(hold, "_letta_started_at", None)
    if hold is None:
        return disable_sleeptime(client, main_id, quiesce=True,
                                 letta_started_at=started)
    prior = hold.pending()
    g = _owned_sleeptime_group(main_id) if prior else None
    # A block attach that may still land (Sol HIGH 1): the worker is still
    # torn down and verified, but the record stays until that attach is
    # proven over — a worker made again meanwhile could be handed the block.
    landing = False
    if hold.attaches(prior):
        try:
            _close_attaches(client, main_id, hold, g, prior)
        except SleeptimeSetupPending:
            landing = True
        prior = hold.pending()
    unproven = bool(prior) and g is None and not hold.create_cannot_land(prior)
    if (unproven or landing) and not hold.inventory(prior):
        raise SleeptimeSetupPending(
            "an earlier sleeptime setup may still be landing in Letta; "
            "nothing was changed", block_add=landing and not unproven)
    state = disable_sleeptime(client, main_id, quiesce=True,
                              letta_started_at=started, hold=hold)
    if unproven or landing:
        raise SleeptimeSetupPending(
            "the workers an earlier setup saw were removed, but "
            + ("its create" if unproven else "a block that was being added")
            + " may still be landing in Letta",
            block_add=landing and not unproven)
    hold.settle(applied=False)
    return state


def _close_attaches(client, main_id: str, hold: SetupHold, g, rows) -> None:
    """Review round 2 (Sol HIGH 1): an attach of a block to the being whose
    answer never came may still be running inside Letta, and Letta hands
    that block to the worker when it lands. A fence that looks right now
    proves nothing about it. Each attach-phase record is closed (back to an
    ordinary fence-phase record; the caller then fences and reads back) on
    one of two proofs only:
      - it can no longer land: its send was stamped ended and Letta's own
        process has started since; or
      - it landed: the block it names is on the worker the record names,
        which is still this being's worker (one send, so nothing follows).
    Otherwise SleeptimeSetupPending(block_add=True): the record stays, the
    being stays paused, nothing in Letta is changed."""
    opens = hold.attaches(rows)
    if not opens:
        return
    sid = _sleeptime_agent_id(g, main_id) if g else None
    on_worker: set | None = None
    for row in opens:
        if hold.send_cannot_land([row]):
            hold.close_attach(row)
            continue
        fields = _hold_fields(row)
        bid = fields.get("attaching")
        if sid and bid and fields.get("worker") == sid:
            if on_worker is None:
                try:
                    on_worker = {getattr(b, "id", "") for b in
                                 client.agents.blocks.list(agent_id=sid)}
                except Exception:
                    on_worker = set()        # unread: not proven
            if bid in on_worker:
                hold.close_attach(row)
                continue
        raise SleeptimeSetupPending(
            "a block that was being added to this being may still be landing "
            "in Letta; nothing was changed", block_add=True)


def _group_after_create(main_id: str, retries: int = 5) -> dict | None:
    """The group THIS being manages, looked for after its create was sent
    (answered, or its answer lost). A re-read only — never a second create.
    The listing can lag a beat, so it is looked at up to `retries` times.
    None means not seen (unknown), never 'absent'.
    Strict matcher only (_owned_sleeptime_group): a group another being
    manages that merely lists this one must never be taken for this being's
    own, or that being's worker would be fenced to this being's profile."""
    import time as _t
    for attempt in range(retries):
        try:
            g = _owned_sleeptime_group(main_id)
        except Exception:
            return None                      # the listing never answered
        if g:
            return g
        if attempt < retries - 1:
            _t.sleep(0.6)
    return None


def _group_after_lost_answer(main_id: str) -> dict | None:
    """The create's answer was lost: did Letta make the group? None means
    not seen (unknown), never 'absent'."""
    return _group_after_create(main_id)


def _enable_held(client, main_id: str, profile: str, targets, g, focus,
                 frequency, hold: SetupHold | None, sent: dict) -> dict:
    """enable_sleeptime's steps 1-6, after the record (if any) is written.
    `sent["worker"]` becomes True once a worker may exist."""
    # 1) ensure allowed blocks exist + attached to the MAIN agent (in-context).
    target_ids = {label: _ensure_block_on_main(client, main_id, label)
                  for label in targets}

    # 2) No group: the worker-creating write, sent once. A definite refusal
    #    means nothing was made; a lost answer is followed by a re-read only.
    if not g:
        sent["worker"] = True
        try:
            one_shot_client(client).agents.update(agent_id=main_id,
                                                  enable_sleeptime=True)
        except Exception as e:
            if hold is not None:
                hold.transport_ended()
            if not write_outcome_unknown(e):
                sent["worker"] = False
                raise
            g = _group_after_lost_answer(main_id)
            if not g:
                raise SleeptimeSetupPending(
                    "the answer to the sleeptime create was lost and no worker "
                    "can be seen yet; nothing was sent again") from e
            logger.warning("sleeptime enable: the create's answer was lost; "
                           "the worker was found and is being fenced")
            if hold is not None:             # it landed: no create in flight
                hold.advance(profile, _sleeptime_agent_id(g, main_id))
        else:
            if hold is not None:
                hold.transport_ended()       # answered: the send is over
            g = _group_after_create(main_id)
            # The record moves to the fence phase only once the group is
            # SEEN. An answered create whose group is not listed yet (the
            # listing can lag) keeps its create-phase record: an empty
            # listing later is then no proof of none, and nothing is created
            # again until Letta's restart proves this create cannot land.
            if g and hold is not None:
                hold.advance(profile, _sleeptime_agent_id(g, main_id))
    if not g:
        raise SleeptimeSetupPending(
            "sleeptime group not found after enable; nothing was sent again")

    # From here a worker exists. Every failure ends in a VERIFIED safe state
    # (R05): fenced with the stored view read back (success), or torn down
    # and verified gone (SleeptimeTornDown) — or, when even the teardown
    # cannot be verified, SleeptimeUnsafe (the record keeps the being paused).
    try:
        return _fence_worker(client, main_id, profile, targets, target_ids, g,
                             focus, frequency, hold)
    except (SleeptimeTornDown, SleeptimeUnsafe):
        raise
    except Exception as e:
        _teardown_then_raise(
            client, main_id,
            f"sleeptime setup failed after the worker existed ({_why(e)})", hold)


def _fence_worker(client, main_id: str, profile: str, targets, target_ids, g,
                  focus, frequency, hold: "SetupHold | None" = None) -> dict:
    """Steps 3-6 on an existing worker. Any raise is turned into a verified
    teardown by the caller."""
    sid = _sleeptime_agent_id(g, main_id)
    if not sid:
        raise SleeptimeError("sleeptime agent not found in group")

    # 3) FENCE: among the BEING's shared blocks, the sleeptime agent may have
    #    ONLY the allowed targets. Detach every shared being-block whose label is
    #    not allowed (this removes persona/self_state/threads/human/etc.). The
    #    worker's own private block(s) (memory_persona) are NOT being blocks and
    #    are retained so the worker still functions.
    #    The worker already exists and still carries every being block, so a
    #    read that cannot complete here tears it down too (unknown is never safe).
    try:
        main_block_ids = set(_main_blocks_by_label(client, main_id).values())
        current = [(getattr(b, "label", ""), getattr(b, "id", ""))
                   for b in client.agents.blocks.list(agent_id=sid)]
    except Exception as e:
        _teardown_then_raise(
            client, main_id,
            f"could not read the sleeptime worker's blocks to fence them "
            f"({type(e).__name__})", hold)
    cur_labels = {lbl for lbl, _ in current}
    for label, bid in current:
        if bid in main_block_ids and label not in targets and bid:
            try:
                client.agents.blocks.detach(bid, agent_id=sid)   # shared being block, not allowed
            except Exception:
                pass
    for label in targets:                    # attach the allowed set (shared by id)
        if label not in cur_labels:
            try:
                client.agents.blocks.attach(target_ids[label], agent_id=sid)
            except Exception:
                pass

    # 3a) FENCE CHECK, before anything can rebuild the worker's view: 3b's
    #     persona write (when the text changes) and 5b's recompile both compile
    #     the worker's CURRENT attachments, so a swallowed detach failure above
    #     would otherwise be published into its system message. Drift — or a
    #     check that cannot complete — tears the apparatus down (the being's
    #     blocks are kept) and raises; step 6 re-checks at the end.
    _fence_or_teardown(client, main_id, sid, targets, hold)

    # 3b) Re-point the worker's own persona at the inbox (best-effort; carries no
    #     being identity). Makes "propose to memory_inbox, mutate nothing else"
    #     the worker's explicit job. Wholly best-effort, its read included: it
    #     widens nothing (the attachments were proved in 3a), and what the
    #     worker can read is proved from its stored view in step 6.
    try:
        worker_blocks = [(getattr(b, "label", ""), getattr(b, "id", ""))
                         for b in client.agents.blocks.list(agent_id=sid)]
    except Exception as e:
        worker_blocks = []
        logger.warning("sleeptime enable: the worker's job text was not "
                       "re-pointed (%s)", type(e).__name__)
    for label, bid in worker_blocks:
        if label == _WORKER_PERSONA_LABEL and bid:
            try:
                base, Hh = _rest()
                httpx.patch(f"{base}/v1/blocks/{bid}", headers=Hh, timeout=30,
                            json={"value": _worker_persona_text(focus)})
            except Exception:
                pass

    # 4) cadence: set the group frequency — the override if given, else the
    #    profile's gentle default.
    freq = frequency if frequency is not None else profile_spec(profile)["frequency"]
    # BUG-45: a failed cadence PATCH left the live group at Letta's default (5 —
    # 3x more intrusive than inbox_only's gentle 15) while the manifest recorded
    # the requested value: silent manifest/live drift. Honor the bool and raise
    # (the function's documented hard-failure contract) — into a verified
    # teardown (R05), never a worker left at Letta's default cadence.
    if not _set_frequency(g["id"], main_id, freq):
        raise SleeptimeError("failed to set sleeptime cadence")

    # 5) Put the worker on the profile's model. The write itself may fail
    #    quietly (a re-fence of a worker already on it needs no write); what
    #    counts is the read-back in step 6(f). Letta makes a worker from the
    #    being's own model settings, so a write that did not take would leave
    #    it on the being's model — a paid one, for a being living on one.
    model = profile_spec(profile)["model"]
    if model:
        try:
            client.agents.update(agent_id=sid, model=model)
        except Exception as e:
            logger.warning("sleeptime enable: the worker's model write failed "
                           "(%s); the read-back decides", type(e).__name__)

    # 5b) Put steps 1–5 into view. Letta 0.16.8 compiles an agent's system
    #     message at create and rebuilds it only when forced — attach and
    #     detach never do, and 3b's persona write rebuilds the worker only when
    #     the text actually changes (a re-apply with the same focus is a no-op,
    #     and 3b is best-effort). Without this the worker can keep reading
    #     every being block it was created with (the identity floor the fence
    #     just detached), and the being may not see memory_inbox. Both are
    #     recompiled on every enable/repair — never skipped as "already
    #     current", because a retry after a failed refresh looks current by
    #     its attachments while its view is stale (a config action is rare; the
    #     cost is one re-read). 3a already proved the fence, so this compiles
    #     only the allowed set. The being's refresh is best-effort
    #     (view_refreshed). The worker's view is part of the fence — the floor
    #     must be out of what it can READ, not only what it can write — so a
    #     failed worker refresh fails CLOSED for real: the apparatus is torn
    #     down (disable_sleeptime's proven path) so a stale worker cannot be
    #     scheduled again, then this raises.
    view_refreshed = True
    try:
        client.agents.recompile(agent_id=main_id)
    except Exception as e:
        view_refreshed = False
        logger.warning("sleeptime enable: recompile of the being failed (%s)",
                       type(e).__name__)
    try:
        client.agents.recompile(agent_id=sid)
    except Exception as e:
        _teardown_then_raise(
            client, main_id,
            f"could not refresh the sleeptime worker's view ({type(e).__name__})",
            hold)

    # 6) FENCE CONVERGENCE (GPT-NEW-009). Steps 3–4 attempt the fence per-op and
    #    SWALLOW individual failures, so before reporting success RE-READ the
    #    worker's actual attachments and fail CLOSED unless the state converged to
    #    EXACTLY what was requested: (a) every allowed target attached; (b) NO
    #    non-allowed being-block left on the worker (persona/self_state/threads/
    #    human/etc. — the fence held); (c) enabled; (d) the live cadence matches.
    #    Only blocks SHARED with the main agent (id ∈ main's block ids) are being
    #    blocks; the worker's OWN memory_persona is not, and is correctly retained.
    #    A raise reaches the caller's fail-closed path
    #    (manage_router._sleeptime_op → applied:false, and the manifest persist —
    #    in the route builder, downstream of a successful runner — never runs);
    #    every raise here is a verified teardown first (R05).
    #    (e) The worker's STORED view, read back by export, carries the allowed
    #    targets and none of the being's other blocks — what it will READ, not
    #    only what is attached (AGENTS §6: never the recompile's return value).
    #    (f) The worker's MODEL, read back, is the profile's (O3-06). A worker
    #    on any other model — or one whose model cannot be read — is torn down:
    #    it would otherwise run, unseen, on whatever Letta gave it.
    state = read_state(client, main_id)
    if not state.get("enabled"):
        raise SleeptimeError("sleeptime did not report enabled after apply")
    _fence_or_teardown(client, main_id, sid, targets, hold)
    if state.get("frequency") != freq:
        raise SleeptimeError(
            "sleeptime cadence did not converge "
            f"(live={state.get('frequency')}, requested={freq})")
    _verify_worker_view(client, main_id, sid, targets)
    if model:
        try:
            live_model = _worker_model(client, sid)
        except Exception as e:
            raise SleeptimeError(
                "the Sleeptime worker's model could not be read back "
                f"({type(e).__name__})")
        if live_model != model:
            raise SleeptimeError(
                "the Sleeptime worker is not on the model it was meant to "
                f"use (meant {model}, found {live_model or 'none'})")
        state["worker_model"] = live_model        # step 6f (proved)
    state["view_refreshed"] = view_refreshed      # step 5b (best-effort)
    state["view_verified"] = True                 # step 6e (proved)
    return state


# ── a block added to the being (item 2a) ─────────────────────────────────────
# Letta attaches a block added to the being onto its sleeptime worker too
# (attach_block_async; neither view is rebuilt), so the next rebuild of the
# worker would publish it. The two paths that add a block — WBC Add block and
# a Session's first temporal anchor — check before the add (a worker run in
# flight refuses; nothing changed) and re-drive the fence after it, under the
# same lock and lease they already hold.

def _manifest_sleeptime(being: str) -> tuple[str, str | None, int | None]:
    """(profile, focus, frequency) from the being's manifest, fail-soft to
    off (a probe, a missing or unreadable manifest)."""
    try:
        import being_config
        return (being_config.sleeptime_profile(being),
                being_config.sleeptime_focus(being),
                being_config.sleeptime_frequency(being))
    except Exception:
        return "off", None, None


def block_add_guard(client, being: str, main_id: str, *,
                    hold: SetupHold | None = None) -> dict | None:
    """BEFORE a block is attached to the being, under the caller's lock and
    lease. None only when a SUCCESSFUL listing shows no sleeptime group this
    being manages. Else, once the worker shows no run in flight, the durable
    record naming that worker is written (review, Sol HIGH 1: the attach
    hands the worker the block, so the hold comes first) and the manifest's
    {"profile", "focus", "frequency", "hold"} is returned for
    refence_after_block_add — or for release_block_add when the attach is
    never sent. Raises SleeptimeBusy (a worker run, or runs that cannot be
    seen) or SleeptimeError (whether a worker exists cannot be told, or the
    record could not be written) — nothing is changed either way.

    The group is always looked up (review, Sol MEDIUM 2 / Grok MEDIUM 2):
    neither the manifest nor the being's enable_sleeptime flag proves there
    is no worker. The manifest write can fail after a good enable; the flag
    can be unreadable, omitted (Letta's default is None), or False while the
    group still stands (disable's own finding)."""
    profile, focus, frequency = _manifest_sleeptime(being)
    g = _owned_sleeptime_group(main_id)      # unreadable -> SleeptimeError
    if not g:
        return None
    sid = _sleeptime_agent_id(g, main_id)
    _worker_quiet(client, sid)
    hold = hold if hold is not None else SetupHold(being)
    try:
        hold.begin(_PHASE_FENCE, profile, worker=sid)
    except Exception as e:
        raise SleeptimeError(f"the pause before a block add could not be "
                             f"written ({type(e).__name__}); nothing was "
                             f"changed") from None
    return {"profile": profile, "focus": focus, "frequency": frequency,
            "hold": hold}


def _attach_over(exc: BaseException) -> bool:
    """After an attach that raised: is its one send certainly over, so that
    nothing can land later? True when it was never handed to Letta, or when
    Letta itself answered with a refusal (a 4xx other than 408/429: it
    finished the request in order to say no). No answer, a timeout or a
    server error may still be running inside Letta: False."""
    if not write_outcome_unknown(exc):
        return True
    from letta_client import APIStatusError
    status = getattr(exc, "status_code", None)
    return (isinstance(exc, APIStatusError) and isinstance(status, int)
            and 400 <= status < 500 and status not in (408, 429))


def _attach_finished(hold: SetupHold, key: tuple, over: bool) -> None:
    """The attach's send has ended: stamp it; when it is certainly over,
    close the attach-phase record. Never raises — a record that could not
    be updated stays as it is, and the being stays paused until Repair."""
    try:
        hold.attach_send_ended(key)
        if over:
            row = next((r for r in hold.attaches()
                        if (r.being, r.conversation_key, r.turn_id) == key), None)
            if row is not None:
                hold.close_attach(row)
    except Exception as e:
        logger.warning("sleeptime: a block add's record could not be updated "
                       "(%s); the being stays paused until Repair",
                       type(e).__name__)


def attach_block_held(client, main_id: str, block_id: str,
                      spec: dict | None) -> None:
    """Send the attach of a new block to the being — the step between
    block_add_guard and refence_after_block_add (review round 2, Sol HIGH 1).

    spec None (no worker): the plain attach, exactly as before.
    With a worker: the being's record is first moved to the attach phase,
    naming the block; then the attach is sent ONCE (no SDK retry: an earlier
    attempt still running in Letta is the very thing that cannot be told
    apart). Never sent, or refused by Letta (a 4xx): the attach is over and
    the record goes back to the fence phase. Answered, or any other failure:
    the attach-phase record stays in place, stamped as ended — an answer
    does not prove the worker already has the block. A failure's own
    exception is re-raised; the caller runs refence_after_block_add next in
    every case, and that closes the record on proof."""
    hold = (spec or {}).get("hold")
    if hold is None:
        client.agents.blocks.attach(block_id, agent_id=main_id)
        return
    try:
        key = hold.begin_attach(block_id)
    except Exception as e:
        raise SleeptimeError("the pause before a block add could not be "
                             f"written ({type(e).__name__}); nothing was "
                             "sent") from None
    try:
        one_shot_client(client).agents.blocks.attach(block_id, agent_id=main_id)
    except Exception as e:
        _attach_finished(hold, key, _attach_over(e))
        raise
    # Answered. An answer is neither of the two proofs (review round 3, Grok
    # MEDIUM 1): Letta's hand-off of the block to the worker may not be done
    # when the answer comes back. The send is stamped ended and the attach
    # phase stays open; the caller's refence closes it when the block is seen
    # on the worker, and answers "landing" (record kept) while it is not.
    _attach_finished(hold, key, False)


def release_block_add(spec: dict | None) -> bool:
    """The attach was never sent (the block create failed or gave no id):
    the worker was not touched, so the record block_add_guard wrote is
    settled. Never raises. False when it could not be settled — the record
    stays and the being stays paused until Repair, which only re-fences."""
    hold = (spec or {}).get("hold")
    if hold is None:
        return True
    try:
        hold.settle(applied=False)
        return True
    except Exception as e:
        logger.warning("sleeptime: could not clear the pause after a block "
                       "add that was not sent (%s)", type(e).__name__)
        return False


def refence_after_block_add(client, being: str, main_id: str, spec: dict, *,
                            hold: SetupHold | None = None) -> str:
    """AFTER the block is attached (and the being recompiled): drive the worker
    back to its fence with the stored view read back (enable_sleeptime, never
    creating), or tear it down when the manifest says off or the fence cannot
    be made. Returns, in plain words for the caller's answer:
      "fenced"       the worker holds only its allowed blocks (view verified)
      "off"          no worker is left (the manifest said off; checked)
      "switched_off" the fence failed, so Sleeptime was switched off (checked)
      "paused"       neither could be proven: the being is paused until Repair
      "landing"      the attach may still be landing in Letta: the being is
                     paused, and Repair settles it once that is over
      "unknown"      neither could be proven, and the pause could not be
                     written either (the turn store failed)
    Never raises: anything unproven leaves (or writes) the being's record, so
    its lease refuses turns until Repair settles it. Run it after EVERY attach
    that was sent, answered or not: an attach that raised may still have
    landed. An attach that may STILL BE landing (attach_block_held left its
    record open) is "landing": the fence is not touched and the record is
    not cleared, however right the worker looks at that moment."""
    if hold is None:
        hold = spec.get("hold")
    hold = hold if hold is not None else SetupHold(being)
    profile = spec.get("profile")
    if profile not in ACTIVE_PROFILES:
        profile = "off"
    frequency = spec.get("frequency")
    if frequency is not None and not valid_frequency(frequency):
        frequency = None
    try:
        state = enable_sleeptime(client, main_id, profile, focus=spec.get("focus"),
                                 frequency=frequency, hold=hold,
                                 allow_create=False, after_block_add=True)
        return "fenced" if state.get("enabled") else "off"
    except SleeptimeTornDown:
        return "switched_off"
    except Exception as e:                   # Unsafe, Pending, Busy, anything
        logger.warning("sleeptime re-fence after a block add not proven (%s)",
                       type(e).__name__)
        try:
            if getattr(e, "block_add", False) and hold.attaches():
                return "landing"             # its attach-phase record stays
            if not hold.pending():           # e.g. busy: refused before writing
                hold.begin(_PHASE_FENCE, profile)
        except Exception as e2:
            logger.warning("sleeptime: could not record the unfinished re-fence "
                           "(%s)", type(e2).__name__)
            return "unknown"
        return "paused"


def released_answer(spec: dict | None) -> dict:
    """For a caller's answer when no attach was sent: release_block_add, and
    {} when the pause is cleared (or there was none), else the plain note
    that the being stays paused."""
    if release_block_add(spec):
        return {}
    return {"sleeptime": "paused", "warning": BLOCK_ADD_WORDS["release_failed"]}


BLOCK_ADD_WORDS = {
    "switched_off": ("Sleeptime could not be kept safe after this change, so "
                     "it was switched off (checked). Turn it on again from its "
                     "card."),
    "paused": ("Sleeptime's worker could not be checked after this change. "
               "This being is paused. Press Repair on its Sleeptime card."),
    "landing": ("A block being added may still be landing in Letta, so "
                "Sleeptime's worker cannot be checked yet. This being is "
                "paused. Press Repair in a minute (Sleeptime card). If it "
                "says this again, restart Letta."),
    "unknown": ("Sleeptime's worker could not be checked after this change, "
                "and the being could not be paused. Press Repair or Disable on "
                "its Sleeptime card before its next turn."),
    "release_failed": ("Sleeptime's pause could not be cleared, so this "
                       "being stays paused. Press Repair on its Sleeptime "
                       "card."),
}


def reconcile_pending(client, being: str, main_id: str, *, profile: str,
                      focus=None, frequency=None, lease=None, store=None,
                      letta_started_at=None) -> str:
    """Settle a being's unfinished Sleeptime setup from Letta's state — the
    reconcile at server start (Repair and a re-apply do the same through
    enable_sleeptime). Never creates: an existing worker is driven to fenced
    with its view rebuilt (or torn down when the manifest says off); no worker
    settles only on proof that none can still appear.

    Takes the being's lease past the pause its own record causes
    (allow_unresolved=True) and refuses ('busy') when anything else is
    unresolved for the being. Returns 'nothing' | 'settled' | 'pending' |
    'busy'. Errors other than a busy lease propagate (the caller logs the type;
    the record stays and the being stays paused)."""
    import turn_lease
    hold = SetupHold(being, store=store, letta_started_at=letta_started_at)
    if not hold.pending():
        return "nothing"
    take = lease or turn_lease.turn_lease
    if profile not in ACTIVE_PROFILES:
        profile = "off"
    if frequency is not None and not valid_frequency(frequency):
        frequency = None
    try:
        with take(being, "sleeptime-reconcile", blocking=False,
                  allow_unresolved=True):
            if hold.others():
                return "busy"
            if not hold.pending():
                return "nothing"
            try:
                enable_sleeptime(client, main_id, profile, focus=focus,
                                 frequency=frequency, hold=hold,
                                 allow_create=False)
            except SleeptimeSetupPending:
                return "pending"
            except SleeptimeBusy:
                return "busy"
            except SleeptimeTornDown:
                # The fence failed and the worker was torn down and verified
                # gone: the record is settled by then (review, Grok LOW 5) —
                # the final check below reports it as such.
                pass
    except turn_lease.LeaseBusy:
        return "busy"
    return "pending" if hold.pending() else "settled"
