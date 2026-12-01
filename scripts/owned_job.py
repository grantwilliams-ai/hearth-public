#!/usr/bin/env python3
"""owned_job.py — one job that owns what it takes; the request that asked never does.

The Hearth's guarded mutations (a model change, a block edit, a profile
re-pin, a restore-point export) take two things before they touch a being:
the in-process per-agent asyncio lock and the cross-process turn lease. Both
used to be held by the REQUEST coroutine, around an `await
asyncio.to_thread(...)`. A request can be cancelled while it waits — a
shutdown, a deadline — and cancellation unwinds the coroutine's `async with` /
`with` blocks at once, while the worker thread, which nothing can stop, goes
on writing. The lock and the lease were then free with the mutation still in
flight, and a second caller's completed model settlement could be overwritten
by the first one's tail (integration review I1, 2026-10-09; closure audit
rank 1). Shielding the await does not help: the cleanup is still the
request's.

`run` is the shape that does not have that problem (first built for
/api/profiles/enter and the Lounge export — P2 fix round 1, Codex M1):

  * `job(*args)` runs on its OWN thread, start to finish. Whatever it takes
    inside — the turn lease above all — it takes, holds and lets go of ON
    THAT THREAD, in its own try/finally. Nothing the request does can release
    it early.
  * `lock`, when given, is the per-agent asyncio lock the caller has ALREADY
    ACQUIRED (check `.locked()`, then `await lock.acquire()` — a free
    asyncio.Lock acquires without yielding, so the pair is atomic on the one
    event loop). From this call on the JOB owns it: it is released on the
    event loop when the job has ended, never when the waiter is cancelled
    (and by the job's own thread when that loop has stopped or closed).
    Release comes before the answer, so by the time a caller reads the
    result the being is already free.
  * The waiter gets the job's result, or its exception re-raised (an
    HTTPException for a refusal included). If the waiter has been cancelled
    there is nobody to answer; the outcome is not lost — one bounded log line
    under a reference carries its TYPE and, for a response, its status code
    (OCT-04: never its text). That line is written once, by the job's thread
    or by the loop, whichever learns second that the answer has no reader:
    it does not depend on the loop running again.

Not asyncio.to_thread: its shared pool can queue a job, and a queued job
whose waiter is cancelled never runs — its own cleanup with it. A non-daemon
thread, like the pool's: an exiting Hearth waits for a job it started.
"""
from __future__ import annotations

import asyncio
import logging
import threading

from fastapi import HTTPException

import error_surface  # scripts/ — the one place a failure is logged (OCT-04)

_LOGGER = logging.getLogger("hearth")
_PENDING_LOCK = threading.Lock()
_PENDING = {}  # loop -> {token: (ended/release callback, delivery future)}


def drain_completed(loop) -> None:
    """Before closing a stopped loop, acknowledge completed job releases.

    An accepted callback can be discarded by loop.close(). Retain its release
    until delivery acknowledges it; draining never releases a running worker.
    """
    with _PENDING_LOCK:
        pending = list(_PENDING.get(loop, {}).values())
    for finish, _ in pending:
        finish()


async def shutdown() -> None:
    """Drain this loop's owned jobs before application shutdown closes it.

    Wait for every worker's final delivery, including cancelled requests. The
    job keeps its lock and lease until it ends; there is no early release or
    timeout. Application shutdown stops admitting requests before this drain.
    """
    loop = asyncio.get_running_loop()
    while True:
        with _PENDING_LOCK:
            pending = list(_PENDING.get(loop, {}).values())
        if not pending:
            return
        await asyncio.gather(*(asyncio.shield(done) for _, done in pending))


def _forget(loop, token):
    with _PENDING_LOCK:
        entries = _PENDING.get(loop)
        if entries is not None:
            entries.pop(token, None)
            if not entries:
                _PENDING.pop(loop, None)


def _describe(result, error) -> dict:
    """What an undelivered outcome was, in content-free terms: the TYPE of the
    answer (or of the refusal), and an HTTP status when it has one. Never a
    body, never a detail string."""
    subject = error if error is not None else result
    out = {"event": "answer-undelivered", "answer": type(subject).__name__}
    status = getattr(subject, "status_code", None)
    if isinstance(status, int) and not isinstance(status, bool):
        out["status"] = status
    return out


def _bounded(value, limit: int = 80) -> str:
    """A label for a log line: one line, printable, capped."""
    return "".join(ch if ch.isprintable() else "?" for ch in str(value))[:limit]


def _log_undelivered(log, name: str, being, result, error) -> None:
    """One bounded line for an outcome nobody is left to read: a reference,
    the job's label, the being's name, the outcome's TYPE (+ status for a
    response; + a bounded stack for an unexpected exception). An outcome that
    was a FAILURE — an exception, a refusal, or an answer whose status is 400
    or above — is an error line; an answer that was a success is a plain info
    line with the same fields, so nobody scanning the log for failures finds
    successes filed among them (fix round 1, G-L1). Never raises."""
    try:
        ref = error_surface.new_ref()
        context = _describe(result, error)
        if isinstance(error, Exception) and not isinstance(error, HTTPException):
            error_surface.log_error(log, ref, error, stage=name, being=being,
                                    context=context)
        elif error is not None or context.get("status", 0) >= 400:
            error_surface.log_failure(log, ref, stage=name, being=being,
                                      context=context)
        else:
            status = context.get("status")
            log.info("%s [ref=%s] stage=%s being=%s answer=%s%s",
                     context["event"], ref, _bounded(name, 40),
                     _bounded(being) if being is not None else "-",
                     _bounded(context["answer"]),
                     f" status={status}" if status is not None else "")
    except Exception:  # noqa: BLE001 — bookkeeping never raises
        pass


async def run(name: str, job, *args, lock=None, logger=None, being=None):
    """Run `job(*args)` as one owned job and wait for its result.

    name    a short fixed label for the thread and the log line
            ("model-update", "wbc-mutation", ...) — never request text.
    lock    an asyncio.Lock the caller has ALREADY acquired, handed to the
            job: released on the event loop when the job ends (see the module
            docstring). None: the job owns only what it takes itself.
    logger  where an undelivered outcome is logged (default: the "hearth"
            logger). being: its NAME, for that line only.

    Returns the job's result; re-raises its exception. Cancelling the waiter
    cancels only the wait.
    """
    loop = asyncio.get_running_loop()
    waiter = loop.create_future()
    delivered = loop.create_future()
    token = object()
    log = logger or _LOGGER

    # Once-only bookkeeping shared by the job's thread and the event loop
    # (fix round 1, N2-6). An outcome nobody will read used to be recorded
    # only by the loop callback below — and a loop that has STOPPED still
    # accepts that callback and then throws it away at close. So the record
    # no longer depends on the callback: whichever side is the second to
    # learn that the answer has no reader — the job ending after the request
    # was cancelled, or the request being cancelled after the job ended —
    # writes the one line, under this lock, at most once.
    book = threading.Lock()
    state = {"ended": False, "result": None, "error": None,
             "abandoned": False, "noted": False, "released": False}

    def _release_lock() -> None:
        with book:
            if state["released"]:
                return
            state["released"] = True
        if lock is not None:
            try:
                lock.release()
            except RuntimeError:
                log.error("owned job %s: its lock was not held at release", name)
        _forget(loop, token)

    def _note_undelivered() -> None:
        with book:
            if state["noted"] or not state["ended"]:
                return
            state["noted"] = True
            result, error = state["result"], state["error"]
        _log_undelivered(log, name, being, result, error)

    def _deliver() -> None:
        # On the event loop, once the job has ended. Release first, exactly
        # once (the worker may already have released it on a stopped loop).
        try:
            _release_lock()
        finally:
            if not waiter.done():
                if state["error"] is not None:
                    waiter.set_exception(state["error"])
                else:
                    waiter.set_result(state["result"])
            else:
                # The waiter was cancelled: nobody to answer. The outcome is
                # recorded in one bounded line, never silently dropped.
                _note_undelivered()
            if not delivered.done():
                delivered.set_result(None)

    def _drain_completed() -> None:
        with book:
            ended = state["ended"]
            abandoned = state["abandoned"]
        if ended:
            _release_lock()
            if abandoned or not loop.is_running():
                _note_undelivered()

    def _run() -> None:
        result = error = None
        try:
            result = job(*args)
        except BaseException as e:       # handed to the waiter, never lost
            error = e
        with book:
            state.update(ended=True, result=result, error=error)
            abandoned = state["abandoned"]
        if abandoned:
            # The request was cancelled while the job ran. Recorded now, on
            # this thread — not left to a callback a stopped loop may drop.
            _note_undelivered()
        if not loop.is_running():
            # A stopped loop accepts callbacks that close later discards.
            # The worker is finished; release here once, rather than leave
            # the lock dependent on another iteration of that loop.
            _release_lock()
        try:
            loop.call_soon_threadsafe(_deliver)
        except RuntimeError:
            # The loop has CLOSED (the Hearth is shutting down — the likeliest
            # reason a request was cancelled at all): there is nobody to
            # answer and no loop left to run the release on. Both happen
            # here, on the job's own thread: the outcome is recorded, and the
            # lock, if it is still held, is let go (fix round 1, G-M3) — a
            # dead loop has no waiter to wake, and nothing else can touch a
            # lock whose loop is gone.
            _note_undelivered()
            _release_lock()

    with _PENDING_LOCK:
        _PENDING.setdefault(loop, {})[token] = (_drain_completed, delivered)
    try:
        threading.Thread(target=_run, name=f"hearth-{name}",
                         daemon=False).start()
    except BaseException:
        # The job never started, so nothing will ever hand the lock back:
        # the caller's acquire is undone here, and the failure propagates.
        if lock is not None:
            lock.release()
        _forget(loop, token)
        raise
    try:
        return await waiter
    except asyncio.CancelledError:
        # Nobody is waiting any more. Say so where the job's thread can see
        # it, and if the job has ALREADY ended — its answer set on a waiter
        # this coroutine will now never return — record that answer here.
        with book:
            state["abandoned"] = True
        _note_undelivered()
        raise
