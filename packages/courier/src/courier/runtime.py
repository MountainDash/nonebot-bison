"""Host-owned service lifetime; one worker executes the deliveries chosen by a scheduler."""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from math import isfinite
from typing import Literal, final

import anyio
from anyio.abc import TaskGroup, TaskStatus
from anyio.lowlevel import checkpoint_if_cancelled
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream

import courier.station as station

from ._delivery import Delivery
from ._dispatch import Dispatch
from .events import DeliverySettled, Event, ExecutionRecovered, Observer
from .log import Logger, TransportLog
from .parcel import JsonValue, Parcel
from .store import EnqueueOutcome, Settlement, Store, WaitingHead

__all__ = ["Courier"]

_SYSTEM_BACKOFF = 1.0
_ZERO = timedelta(0)


def _utcnow() -> datetime:
    return datetime.now(UTC)


@dataclass(slots=True)
class _Service:
    drain_timeout: float
    phase: Literal["new", "starting", "running", "closing", "closed"] = "new"
    stopped: anyio.Event = field(default_factory=anyio.Event)
    scope: anyio.CancelScope | None = None
    assignments: MemoryObjectSendStream[WaitingHead] | None = None

    def require_running(self) -> None:
        if self.phase != "running":
            raise RuntimeError("Courier is not ready")

    def start_closing(self, busy: bool) -> bool:
        if self.phase == "new":
            self.finish()
            return False
        if self.phase in ("closing", "closed"):
            return False
        self.phase = "closing"
        if self.scope is not None:
            if busy:
                self.scope.deadline = anyio.current_time() + self.drain_timeout
            else:
                self.scope.cancel()
        return True

    def finish(self) -> None:
        self.phase = "closed"
        self.scope = None
        self.stopped.set()


@final
class Courier:
    """Set automated=False to let the host drive dispatch_one instead of running a second scheduler."""

    def __init__(
        self,
        store: Store[Parcel],
        registry: station.Registry,
        *,
        logger: Logger,
        observe: Observer | None = None,
        now: Callable[[], datetime] = _utcnow,
        delivery_timeout: float = 30,
        drain_timeout: float = 10,
        automated: bool = True,
        retry_jitter: timedelta = _ZERO,
    ) -> None:
        if not isfinite(drain_timeout) or drain_timeout < 0:
            raise ValueError("drain_timeout must be finite and nonnegative")
        self._store = store
        self._log = TransportLog(logger)
        self._observe = observe
        self._clock = now
        self._delivery = Delivery(registry, self._now, delivery_timeout, retry_jitter)
        self._automated = automated
        self._service = _Service(drain_timeout)
        self._dispatch = Dispatch()

    def _notify(self, event: Event) -> None:
        if self._observe is not None:
            try:
                self._observe(event)
            except (Exception, anyio.get_cancelled_exc_class()) as error:
                self._log.error("observer_failed", observed_event=type(event).__name__, error_type=type(error).__name__)

    def _now(self) -> datetime:
        value = self._clock()
        if value.utcoffset() is None:
            raise ValueError("the clock must return timezone-aware datetimes")
        return value

    async def start(self, host_tg: TaskGroup) -> None:
        if self._service.phase != "new":
            raise RuntimeError("Courier already started")
        self._service.phase = "starting"
        try:
            side_effecting_by_route = self._delivery.registry.freeze()
            _ = self._now()
            await host_tg.start(self._run, side_effecting_by_route)
        except Exception as error:
            self._log.error("startup_failed", error_type=type(error).__name__)
            raise
        finally:
            if self._service.scope is None:
                self._service.finish()

    async def close(self) -> None:
        """Stop accepting work, drain the active delivery and join the service in its own scope."""
        if self._service.start_closing(self._dispatch.busy):
            self.wake()
        await self._service.stopped.wait()

    async def _run(
        self, side_effecting_by_route: Mapping[station.Route, bool], *, task_status: TaskStatus[None]
    ) -> None:
        try:
            with anyio.CancelScope() as lifetime:
                self._service.scope = lifetime
                if self._service.phase == "closing":
                    raise RuntimeError("Courier closed during startup")
                for parcel_id in await self._store.recover_interrupted(side_effecting_by_route):
                    self._log.info("execution_recovered", parcel_id=parcel_id)
                    self._notify(ExecutionRecovered(parcel_id))
                await self._serve(task_status)
        finally:
            self._log.info("service_stopped")
            self._service.finish()

    async def _serve(self, task_status: TaskStatus[None]) -> None:
        send, receive = anyio.create_memory_object_stream[WaitingHead](1)
        async with send, receive, anyio.create_task_group() as service:
            await service.start(self._worker, receive)
            try:
                # This task drives the standalone scheduler; only its worker child runs stations.
                while True:
                    if self._service.phase == "closing":
                        await anyio.sleep_forever()
                    wait = self.subscribe_wakeup()
                    try:
                        heads = (
                            self._dispatch.heads(await self._store.waiting_heads())
                            if self._automated and not self._dispatch.busy
                            else []
                        )
                    except Exception as error:
                        if self._service.assignments is None:  # The initial scheduling read is part of readiness.
                            raise
                        self._log.error("scheduling_failed", error_type=type(error).__name__)
                        await anyio.sleep(_SYSTEM_BACKOFF)
                        continue
                    if self._service.assignments is None:
                        self._service.phase = "running"
                        self._service.assignments = send
                        self._log.info("service_ready", automated=self._automated)
                        task_status.started()
                    if not self._automated:
                        await anyio.sleep_forever()
                    _ = self._offer(send, heads)
                    deadline = None if self._dispatch.busy else self._earliest(heads)
                    delay = None if deadline is None else max(0.0, (deadline - self._now()).total_seconds())
                    with anyio.move_on_after(delay):
                        await wait()
            finally:
                self._service.assignments = None
                self.wake()

    def subscribe_wakeup(self) -> Callable[[], Awaitable[None]]:
        """Capture this wait function before querying deadlines; a concurrent commit wakes that generation."""
        return self._dispatch.subscribe_wakeup()

    def wake(self) -> None:
        """Signal a committed state change (or a clock advance); multiple notifications may coalesce."""
        self._dispatch.wake()

    async def post(self, parcel: Parcel) -> EnqueueOutcome:
        """Pass this bound method to producers; a relay returns its children for atomic settlement instead."""
        self._service.require_running()
        try:
            outcome = await self._store.enqueue(parcel)
        except Exception as error:
            self._log.error("admission_failed", parcel_id=parcel.id, error_type=type(error).__name__)
            raise
        self.wake()
        self._log.debug(
            "admission_finished", parcel_id=parcel.id, root_id=parcel.waybill.root_id, outcome=outcome.value
        )
        return outcome

    async def post_many(self, parcels: tuple[Parcel, ...]) -> tuple[EnqueueOutcome, ...]:
        """Admit an independent ordered batch. Relay outputs belong to the parent settlement."""
        self._service.require_running()
        outcomes = await self._store.enqueue_many(parcels)
        if EnqueueOutcome.ENQUEUED in outcomes:
            self.wake()
        return outcomes

    async def requeue(
        self,
        dead_id: str,
        *,
        new_id: str,
        requeue_from: str,
        route: station.Route,
        payload: JsonValue,
        metadata: dict[str, JsonValue] | None = None,
        content_hash: str | None = None,
    ) -> Parcel:
        """Return the dead letter's committed successor and wake the scheduler."""
        self._service.require_running()
        successor = await self._store.requeue(
            dead_id,
            new_id=new_id,
            requeue_from=requeue_from,
            route=route,
            payload=payload,
            metadata=metadata,
            content_hash=content_hash,
            now=self._now(),
        )
        self.wake()
        return successor

    def _earliest(self, heads: list[WaitingHead]) -> datetime | None:
        now = self._now()
        return min((max(head.due_at or now, now) for head in heads), default=None)

    async def next_due_at(self) -> datetime | None:
        """The earliest eligible head, or no work while the worker is occupied."""
        if self._service.phase != "running" or self._dispatch.busy:
            return None
        heads = self._dispatch.heads(await self._store.waiting_heads())
        return self._earliest(heads) if self._service.phase == "running" else None

    async def dispatch_one(self) -> bool:
        """Offer at most one due head to the worker without waiting for its station."""
        send = self._service.assignments
        if self._service.phase != "running" or send is None:
            raise RuntimeError("Courier is not ready")
        if self._dispatch.busy:
            return False
        return self._offer(send, self._dispatch.heads(await self._store.waiting_heads()))

    def _offer(self, send: MemoryObjectSendStream[WaitingHead], heads: list[WaitingHead]) -> bool:
        if self._service.phase != "running" or self._dispatch.busy or self._service.assignments is not send:
            return False
        return self._dispatch.offer(send, heads, self._now())

    async def _worker(self, receive: MemoryObjectReceiveStream[WaitingHead], *, task_status: TaskStatus[None]) -> None:
        task_status.started()
        async for head in receive:
            resource = head.resource
            pending: Settlement[Parcel] | None = None
            operation = "begin_attempt"
            try:
                if self._service.phase == "closing":
                    continue
                pending = self._dispatch.pending(resource)
                if pending is None:
                    parcel = await self._store.begin_attempt(head.parcel_id, now=self._now())
                    if parcel is None:
                        self._log.debug("selection_not_started", parcel_id=head.parcel_id, resource=resource)
                        continue
                    await checkpoint_if_cancelled()
                    self._log.debug(
                        "execution_started",
                        parcel_id=parcel.id,
                        root_id=parcel.waybill.root_id,
                        resource=resource,
                    )
                    operation = "invoke"
                    pending = await self._delivery.execute(parcel)
                else:
                    self._log.debug(
                        "settlement_retry_started",
                        parcel_id=pending.parcel.id,
                        root_id=pending.parcel.waybill.root_id,
                        resource=resource,
                    )
                await checkpoint_if_cancelled()
                operation = "settle"
                result = await self._store.settle(pending)
                self._dispatch.clear_retry(resource)
                self._log.settled(pending.parcel, resource, result.status)
                self._notify(DeliverySettled(pending.parcel.id, result.status))
            except Exception as error:
                # An uncommitted execution remains in the store. Never settle it as a business failure.
                self._log.error(
                    "delivery_system_failed",
                    operation=operation,
                    parcel_id=head.parcel_id,
                    resource=resource,
                    error_type=type(error).__name__,
                )
                self._dispatch.retry(
                    resource,
                    self._now() + timedelta(seconds=_SYSTEM_BACKOFF),
                    pending if operation == "settle" else None,
                )
            finally:
                self._dispatch.busy = False
                self.wake()
                if self._service.phase == "closing" and self._service.scope is not None:
                    self._service.scope.cancel()
