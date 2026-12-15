"""Fair lane dispatch and local write retries for a single worker."""

from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import datetime
from typing import NamedTuple, final

import anyio
from anyio.streams.memory import MemoryObjectSendStream

from .parcel import Parcel
from .store import Settlement, WaitingHead, due_at


class _Retry(NamedTuple):
    head: WaitingHead
    pending: Settlement[Parcel] | None


@final
class Dispatch:
    def __init__(self) -> None:
        self.busy = False
        self._last_lane: str | None = None
        self._changed = anyio.Event()
        self._retries: dict[str, _Retry] = {}

    def retry(self, head: WaitingHead, when: datetime, pending: Settlement[Parcel] | None) -> None:
        self._retries[head.lane] = _Retry(replace(head, due_at=when), pending)

    def clear_retry(self, lane: str) -> None:
        _ = self._retries.pop(lane, None)

    def pending(self, lane: str) -> Settlement[Parcel] | None:
        retry = self._retries.get(lane)
        return retry.pending if retry else None

    def heads(self, waiting: tuple[WaitingHead, ...]) -> list[WaitingHead]:
        heads: list[WaitingHead] = []
        cooldowns: dict[str, datetime] = {}
        for head, pending in self._retries.values():
            if pending is None:
                continue
            # Writing an existing result never calls the station. Only new calls must wait.
            heads.append(head)
            until = pending.resource_available_at
            if until is not None:
                cooldowns[head.resource] = max(cooldowns.get(head.resource, until), until)
        for head in waiting:
            retry = self._retries.get(head.lane)
            if retry and retry.pending is not None:
                continue
            deadline = due_at(head.due_at, cooldowns.get(head.resource))
            if retry:
                deadline = due_at(deadline, retry.head.due_at)
            heads.append(replace(head, due_at=deadline) if deadline != head.due_at else head)
        return heads

    def subscribe_wakeup(self) -> Callable[[], Awaitable[None]]:
        """Capture this wait function before querying deadlines; a concurrent commit wakes that generation."""
        return self._changed.wait

    def wake(self) -> None:
        """Signal a committed state change (or a clock advance); multiple notifications may coalesce."""
        previous, self._changed = self._changed, anyio.Event()
        previous.set()

    def offer(self, send: MemoryObjectSendStream[WaitingHead], heads: list[WaitingHead], now: datetime) -> bool:
        due = [head for head in heads if head.due_at is None or head.due_at <= now]
        if not due:
            return False
        # Stable lane order with a moving cursor, independent of backend enumeration order.
        last = self._last_lane
        selected = min(due, key=lambda head: (last is not None and head.lane <= last, head.lane))
        send.send_nowait(selected)
        self._last_lane, self.busy = selected.lane, True
        return True
