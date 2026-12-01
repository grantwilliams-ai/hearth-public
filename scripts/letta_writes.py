"""One attempt for Letta writes whose lost answer cannot justify a repeat."""
from __future__ import annotations

from contextvars import ContextVar
from functools import wraps


class _SendBoundary:
    """Borrow the HTTP client without changing its pool or other callers."""

    def __init__(self, client, dispatched):
        self._borrowed = client
        self._dispatched = dispatched

    def __getattr__(self, name):
        return getattr(self._borrowed, name)

    def send(self, *args, **kwargs):
        import httpx

        state = self._dispatched.get()
        state[0] = True
        stream = kwargs.get("stream", False)
        # Separate obtaining the response from reading its body. httpx.send's
        # default eager read can otherwise raise even a ConnectError AFTER the
        # transport returned a response. That is no longer a pre-send failure.
        kwargs["stream"] = True
        try:
            response = self._borrowed.send(*args, **kwargs)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            # These transport failures prove that no request bytes were sent.
            # The same types during later parsing do NOT cross this branch.
            state[0] = False
            raise
        if not stream:
            try:
                response.read()
            except BaseException:
                response.close()
                raise
        return response


# A several-thousand-message import can take longer than the SDK's 60s read.
# Only the import call uses this. Connect stays short so a dead Letta does
# not sit for ten minutes. Other calls keep the client's own timeout.
IMPORT_READ_S = 600.0


def import_read_timeout():
    """The read timeout for import_file, and only for that call."""
    import httpx
    return httpx.Timeout(connect=5.0, read=IMPORT_READ_S, write=60.0, pool=60.0)


def one_shot_client(client):
    """Share the SDK pool/auth/timeout, disabling retries only for this write.

    Reads and same-value writes on the original client retain their policy.
    Never close this copy: it shares the original pool. HTTP-free offline fakes
    without with_options have no retry layer and are returned unchanged.
    """
    with_options = getattr(client, "with_options", None)
    if with_options is None:
        return client
    write = with_options(max_retries=0)
    # Installed SDK request() includes request construction, send(), body reads
    # and eager response parsing. Track the actual send handoff, not the class
    # of a later exception. Context-local state also makes a reused copy safe.
    dispatched = ContextVar("one_shot_dispatched")
    write._client = _SendBoundary(write._client, dispatched)
    request = write.request

    @wraps(request)
    def guarded_request(*args, **kwargs):
        state = [False]
        token = dispatched.set(state)
        try:
            return request(*args, **kwargs)
        except BaseException as exc:
            # Preserve exception identity/type for existing caller handlers;
            # attach only dispatch evidence, never answer bytes or private data.
            exc._hearth_write_outcome_unknown = state[0]
            raise
        finally:
            dispatched.reset(token)

    write.request = guarded_request
    return write


def write_outcome_unknown(exc: BaseException) -> bool:
    """True when a one-shot write may still have been applied upstream.

    The shared boundary supplies evidence for every exception: before send is
    known; after handoff is unknown regardless of its type. This includes SDK
    status errors: never invite a blind repeat based on an exception alone.
    Legacy transport errors from HTTP-free test doubles retain their handling;
    an unrelated local error carries no evidence of dispatch.
    """
    import httpx
    from letta_client import APIConnectionError, APIStatusError
    evidence = getattr(exc, "_hearth_write_outcome_unknown", None)
    if evidence is not None:
        return evidence
    if isinstance(exc, APIConnectionError):   # APITimeoutError is a subclass
        return not isinstance(exc.__cause__, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout))
    if isinstance(exc, APIStatusError):
        status = getattr(exc, "status_code", None)
        return not (isinstance(status, int) and 400 <= status < 500 and status not in (408, 429))
    return False
