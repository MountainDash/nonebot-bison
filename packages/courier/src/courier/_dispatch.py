"""Fair resource dispatch and local write retries for a single worker."""

from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import datetime
from typing import NamedTuple, final

import anyio
from anyio.streams.memory import MemoryObjectSendStream

from .parcel import Parcel
from .store import Settlement, WaitingHead


class _Retry(NamedTuple):
    due_at: datetime
    pending: Settlement[Parcel] | None


@final
class Dispatch:
    def __init__(self) -> None:
        self.busy = False
        self._last_resource: str | None = None
        self._changed = anyio.Event()
        self._retries: dict[str, _Retry] = {}

    def retry(self, resource: str, due_at: datetime, pending: Settlement[Parcel] | None) -> None:
        self._retries[resource] = _Retry(due_at, pending)

    def clear_retry(self, resource: str) -> None:
        _ = self._retries.pop(resource, None)

    def pending(self, resource: str) -> Settlement[Parcel] | None:
        retry = self._retries.get(resource)
        return retry.pending if retry else None

    def heads(self, waiting: tuple[WaitingHead, ...]) -> list[WaitingHead]:
        heads: list[WaitingHead] = []
        for head in waiting:
            retry = self._retries.get(head.resource)
            if retry and (head.due_at is None or retry.due_at > head.due_at):
                head = replace(head, due_at=retry.due_at)
            heads.append(head)
        heads.extend(
            WaitingHead(resource, pending.parcel.id, due_at)
            for resource, (due_at, pending) in self._retries.items()
            if pending is not None
        )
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
        # Stable resource order with a moving cursor, independent of backend enumeration order.
        last = self._last_resource
        selected = min(due, key=lambda head: (last is not None and head.resource <= last, head.resource))
        send.send_nowait(selected)
        self._last_resource, self.busy = selected.resource, True
        return True
