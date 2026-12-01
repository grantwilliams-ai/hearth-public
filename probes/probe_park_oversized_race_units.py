#!/usr/bin/env python3
"""GPT-NEW-006 — concurrent oversized route_to_file turns must not overwrite or
misroute parked payloads. The parking write happens ONLY under turn ownership
(the per-agent lock), so exactly one request parks; and the parked filename is
unique, so two same-second turns can never collide.

HERMETIC: drives N concurrent /api/converse calls for ONE being with faked
Letta dispatch, a temp being root, and a threading.Barrier that forces the race
DETERMINISTICALLY — all N rendezvous at the input-policy resolution (which runs
before the lock on both the pre-fix and fixed code), so on the pre-fix code they
all park, and on the fixed code the lock serializes them. Standalone main();
registered in SAFE_OFFLINE_TESTS after a hermeticity check.

RED (pre-fix, parking before the lock): N parked files (or a collided overwrite),
including orphans from the requests that then lost the lock and 409'd.
GREEN (fixed): exactly one parked file == the winner's payload; the winner's
pointer names it; the losers left nothing.
"""
from __future__ import annotations

import asyncio
import contextlib
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO))

import yaml  # noqa: E402
import server  # noqa: E402
import being_config  # noqa: E402
from server import ConverseRequest  # noqa: E402
from starlette.responses import StreamingResponse, JSONResponse  # noqa: E402

# server builds its converse-path standing-note reader on the Steward's LIVE
# notes file; the turns driven here would read it. This probe is about the
# parking race, so it runs without notes (a hermetic file reads nothing in the
# house).
server._CONVERSE_NOTES = None

_results: list[tuple[str, bool, str]] = []
BEING = "parkrace"
AGENT = "agent-parkrace"
N = 3


def check(name, ok, detail=""):
    _results.append((name, ok, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


async def _drive(root: Path):
    inbox = root / BEING / "Memory" / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    (root / f"{BEING}.yaml").write_text(
        yaml.safe_dump({"schema_version": 1, "agent_id": AGENT,
                        "status": "active",
                        "primary_conversation": {"mode": "implicit"}}),
        encoding="utf-8")
    turn_store = server.TurnStore(root / "turns.sqlite3")

    # Enough executor threads that N to_thread policy-resolutions can all block
    # at the barrier simultaneously without exhausting the pool.
    asyncio.get_running_loop().set_default_executor(
        ThreadPoolExecutor(max_workers=N + 8))

    barrier = threading.Barrier(N)
    captured: list = []   # (agent_id, dispatch_message) — one per DISPATCH (winner)
    park_calls: list = []  # one per PARKING WRITE — the decisive invariant
    _real_park = server._park_oversized_to_inbox

    def counting_park(being_name, text):
        park_calls.append(being_name)
        return _real_park(being_name, text)

    def fake_policy(agent_id):
        # Runs in a to_thread (before the lock on both code versions). Rendezvous
        # here forces all N past the busy-check with the lock still free.
        try:
            barrier.wait(timeout=30)
        except threading.BrokenBarrierError:
            pass
        return {"mode": "route_to_file", "threshold": 20}

    # **kwargs so this fake does not have to be edited every time the real
    # dispatcher gains an optional parameter (it gained images= with IMG-08).
    # The test asserts on what was DISPATCHED, not on the signature.
    async def fake_stream(client, agent_id, dispatch_message, pre_message,
                          conversation_id=None, **kwargs):
        captured.append((agent_id, dispatch_message))
        yield {"event_type": "assistant_message", "content": "ok",
               "message_id": "m1", "is_complete": True, "delta": None}

    reqs = [ConverseRequest(being=BEING,
                            message=f"SENTINEL-{i}-" + ("x" * 200),
                            skip_temporal_gap_note=True)
            for i in range(N)]

    with mock.patch.object(being_config, "BEINGS_ROOT", root), \
            mock.patch.object(server, "_resolve_agent_id", lambda b: AGENT), \
            mock.patch.object(server, "_turn_store", lambda: turn_store), \
            mock.patch.object(server, "_archived_agent_ids", lambda: set()), \
            mock.patch.object(server, "_input_policy_for_agent", fake_policy), \
            mock.patch.object(server, "stream_message", fake_stream), \
            mock.patch.object(server, "_park_oversized_to_inbox", counting_park), \
            mock.patch.object(server.oc, "set_floor", lambda *a, **k: None), \
            mock.patch.object(server.oc, "lease_busy", lambda *a, **k: False), \
            mock.patch.object(server.oc, "turn_lease",
                              lambda *a, **k: contextlib.nullcontext()):
        # (set_floor/lease_busy patched: the REAL ones write/read the LIVE
        # /mnt/vault/orchestra tree — a hermeticity hole this probe used to
        # have: every suite run left orchestra/floor/parkrace.json behind.)
        responses = await asyncio.gather(
            *[server.converse(r) for r in reqs], return_exceptions=True)
        # Let the winner's owner task finish parking + dispatch.
        for _ in range(50):
            await asyncio.gather(*list(server._turn_owner_tasks),
                                 return_exceptions=True)
            if captured:
                break
            await asyncio.sleep(0.01)
    return responses, reqs, inbox, captured, park_calls


async def _drive_lease_lost(root: Path):
    """R2-008: ONE oversized turn while an autonomous day HOLDS the lease. The
    lease must be acquired BEFORE parking/arming, so the refusal is a clean
    409 and the inbox stays empty. RED (pre-fix: pre-check passes, parking +
    arming happen, the late acquire loses): a 200 stream carrying an in-stream
    error, an ORPHANED parked file, and an undelivered pointer turn."""
    inbox = root / BEING / "Memory" / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    (root / f"{BEING}.yaml").write_text(
        yaml.safe_dump({"schema_version": 1, "agent_id": AGENT,
                        "status": "active",
                        "primary_conversation": {"mode": "implicit"}}),
        encoding="utf-8")
    turn_store = server.TurnStore(root / "turns.sqlite3")

    park_calls: list = []
    captured: list = []
    _real_park = server._park_oversized_to_inbox

    def counting_park(being_name, text):
        park_calls.append(being_name)
        return _real_park(being_name, text)

    class _BusyLease:
        def __enter__(self):
            raise server.oc.LeaseBusy("an autonomous day holds the lease")

        def __exit__(self, *exc):
            return False

    # **kwargs so this fake does not have to be edited every time the real
    # dispatcher gains an optional parameter (it gained images= with IMG-08).
    # The test asserts on what was DISPATCHED, not on the signature.
    async def fake_stream(client, agent_id, dispatch_message, pre_message,
                          conversation_id=None, **kwargs):
        captured.append((agent_id, dispatch_message))
        yield {"event_type": "assistant_message", "content": "ok",
               "message_id": "m1", "is_complete": True, "delta": None}

    req = ConverseRequest(being=BEING, message="LEASE-LOST-" + ("y" * 200),
                          skip_temporal_gap_note=True)
    with mock.patch.object(being_config, "BEINGS_ROOT", root), \
            mock.patch.object(server, "_resolve_agent_id", lambda b: AGENT), \
            mock.patch.object(server, "_turn_store", lambda: turn_store), \
            mock.patch.object(server, "_archived_agent_ids", lambda: set()), \
            mock.patch.object(server, "_input_policy_for_agent",
                              lambda aid: {"mode": "route_to_file",
                                           "threshold": 20}), \
            mock.patch.object(server, "stream_message", fake_stream), \
            mock.patch.object(server, "_park_oversized_to_inbox", counting_park), \
            mock.patch.object(server.oc, "set_floor", lambda *a, **k: None), \
            mock.patch.object(server.oc, "lease_busy", lambda *a, **k: False), \
            mock.patch.object(server.oc, "turn_lease",
                              lambda *a, **k: _BusyLease()):
        resp = await server.converse(req)
        await asyncio.gather(*list(server._turn_owner_tasks),
                             return_exceptions=True)
    return resp, inbox, park_calls, captured


def run() -> None:
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        responses, reqs, inbox, captured, park_calls = asyncio.run(_drive(Path(td)))

        winners = [i for i, r in enumerate(responses)
                   if isinstance(r, StreamingResponse)]
        busy = [i for i, r in enumerate(responses)
                if isinstance(r, JSONResponse) and r.status_code == 409]
        files = sorted(inbox.glob("received_*.md"))

        # THE decisive invariant (deterministic): only the turn owner parks.
        check("only the WINNER parks — exactly ONE parking write, not N",
              len(park_calls) == 1, f"park writes={len(park_calls)} (of {N} turns)")
        check("exactly ONE turn wins (StreamingResponse); the rest 409 busy",
              len(winners) == 1 and len(busy) == N - 1,
              f"winners={len(winners)} busy={len(busy)}")
        check("exactly ONE parked file in the inbox (no orphan from a 409'd turn)",
              len(files) == 1, f"files={[f.name for f in files]}")

        if len(winners) == 1 and len(files) == 1:
            win_msg = reqs[winners[0]].message
            content = files[0].read_text(encoding="utf-8")
            check("the parked file holds the WINNER's payload (no clobber)",
                  content == win_msg,
                  "match" if content == win_msg else "content != winner sentinel")
            # exactly one dispatch (the winner's), and its pointer names THE file
            check("exactly one dispatch (the winner's) — losers dispatched nothing",
                  len(captured) == 1, f"dispatches={len(captured)}")
            if captured:
                dispatch_msg = captured[0][1]
                check("the winner's dispatch pointer names the parked file",
                      files[0].name in dispatch_msg
                      and win_msg not in dispatch_msg,   # the full text never rides the pointer
                      "pointer names the file" if files[0].name in dispatch_msg
                      else "pointer does not name the file")
        else:
            check("the parked file holds the WINNER's payload (no clobber)",
                  False, "skipped — winner/file count wrong")
            check("exactly one dispatch (the winner's) — losers dispatched nothing",
                  False, "skipped")
            check("the winner's dispatch pointer names the parked file",
                  False, "skipped")

    # ── R2-008: lease lost to an autonomous day — refuse BEFORE parking ──
    with tempfile.TemporaryDirectory() as td:
        resp, inbox, park_calls, captured = asyncio.run(
            _drive_lease_lost(Path(td)))
        files = sorted(inbox.glob("received_*.md"))
        is_409 = (isinstance(resp, JSONResponse)
                  and resp.status_code == 409
                  and b"agent_busy" in bytes(resp.body))
        check("R2-008 lease-lost oversized turn refuses with the clean 409 "
              "(never a 200 stream)", is_409,
              f"resp={type(resp).__name__} "
              f"status={getattr(resp, 'status_code', '-')}")
        check("R2-008 lease-lost turn parks NOTHING (no orphan inbox file)",
              len(park_calls) == 0 and len(files) == 0,
              f"park_calls={len(park_calls)} files={[f.name for f in files]}")
        check("R2-008 lease-lost turn dispatches nothing",
              len(captured) == 0, f"dispatches={len(captured)}")


def main() -> int:
    print(f"Probe — oversized route_to_file parking race (GPT-NEW-006), N={N}")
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
