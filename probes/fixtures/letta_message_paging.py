"""Observed Letta 0.16.8 message pages, plus the installed SDK's iterator.

Evidence: archive/readiness/MODEL_FINALIZATION_2026-10-12/live/LIVE_A_PROOF.md
section A, and the three runs under live/paging/ there. Default/desc selects the
newest limit rows but returns them oldest first; after means newer than the
cursor. Ascending + after walks the whole history. Inputs are oldest first.
"""


def message_page(rows, *, limit=500, after=None, before=None, order=None):
    rows = list(rows)
    ids = [m.id for m in rows]
    start = ids.index(after) + 1 if after is not None else 0
    end = ids.index(before) if before is not None else len(rows)
    rows = rows[start:end]
    return rows[:limit] if order == "asc" else rows[-limit:]


class MessagePages:
    """Bounded fake with .items and real-SDK-style implicit auto-pagination."""

    def __init__(self, rows, default_limit=500, max_calls=200):
        self.rows = list(rows)
        self.default_limit = default_limit
        self.max_calls = max_calls
        self.calls = []

    def list(self, agent_id=None, **kwargs):
        self.calls.append(dict(kwargs))
        assert len(self.calls) <= self.max_calls, "paging test exceeded its bound"
        base = dict(kwargs)
        limit = base.get("limit", self.default_limit)
        items = message_page(self.rows, limit=limit, after=base.get("after"),
                             before=base.get("before"), order=base.get("order"))
        owner = self

        class Page:
            def __init__(self):
                self.items = items

            def __iter__(self):
                page = self
                while page.items:
                    yield from page.items
                    # letta_client/pagination.py SyncArrayPage.next_page_info.
                    if base.get("before"):
                        base["before"] = page.items[0].id
                    else:
                        base["after"] = page.items[-1].id
                    page = owner.list(agent_id=agent_id, **base)

        return Page()
