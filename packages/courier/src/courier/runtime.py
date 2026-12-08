"""Host-owned service lifetime; one worker executes the deliveries chosen by a scheduler."""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from math import isfinite
from random import random
from typing import Literal, final

import anyio
from anyio.abc import TaskGroup, TaskStatus
from anyio.lowlevel import checkpoint_if_cancelled
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream

import courier.station as station

from .di import BoundCall, MissingCurrentParcelError, ParcelInputError
from .events import DeliverySettled, Event, ExecutionRecovered, Observer
from .log import Logger, TransportLog
from .parcel import Dead, Delivered, Delivering, ErrorKind, Failure, JsonValue, Parcel
from .store import EnqueueOutcome, Settlement, Store, WaitingHead

__all__ = ["Courier"]

_SYSTEM_BACKOFF = 1.0
_RETRY_DELAYS = (timedelta(seconds=5), timedelta(seconds=30))
_ZERO = timedelta(0)


def _utcnow() -> datetime:
    return datetime.now(UTC)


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
        if not isfinite(delivery_timeout) or delivery_timeout <= 0:
            raise ValueError("delivery_timeout must be finite and positive")
        if not isfinite(drain_timeout) or drain_timeout < 0:
            raise ValueError("drain_timeout must be finite and nonnegative")
        if retry_jitter < _ZERO:
            raise ValueError("retry_jitter must be nonnegative")
        self._retry_jitter = retry_jitter
        self._store = store
        self._registry = registry
        self._log = TransportLog(logger)
        self._observe = observe
        self._clock = now
        self._timeout = delivery_timeout
        self._automated = automated
        self._drain_timeout = drain_timeout
        self._state: Literal["new", "starting", "running", "closing", "closed"] = "new"
        self._stopped = anyio.Event()
        self._lifetime: anyio.CancelScope | None = None
        self._assignments: MemoryObjectSendStream[WaitingHead] | None = None
        self._busy = False
        self._last_resource: str | None = None
        self._changed = anyio.Event()
        self._backoff: dict[str, datetime] = {}
        self._unsettled: dict[str, Settlement[Parcel]] = {}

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
        if self._state != "new":
            raise RuntimeError("Courier already started")
        self._state = "starting"
        try:
            side_effecting_by_route = self._registry.freeze()
            _ = self._now()
            await host_tg.start(self._run, side_effecting_by_route)
        except Exception as error:
            self._log.error("startup_failed", error_type=type(error).__name__)
            raise
        finally:
            if self._lifetime is None:
                self._state = "closed"
                self._stopped.set()

    async def close(self) -> None:
        """Stop accepting work, drain the active delivery and join the service in its own scope."""
        if self._state == "new":
            self._state = "closed"
            self._stopped.set()
        elif self._state not in ("closing", "closed"):
            self._state = "closing"
            self.wake()
            if self._lifetime is not None:
                if self._busy:
                    self._lifetime.deadline = anyio.current_time() + self._drain_timeout
                else:
                    self._lifetime.cancel()
        await self._stopped.wait()

    async def _run(
        self, side_effecting_by_route: Mapping[station.Route, bool], *, task_status: TaskStatus[None]
    ) -> None:
        try:
            with anyio.CancelScope() as lifetime:
                self._lifetime = lifetime
                if self._state == "closing":
                    raise RuntimeError("Courier closed during startup")
                for parcel_id in await self._store.recover_interrupted(side_effecting_by_route):
                    self._log.info("execution_recovered", parcel_id=parcel_id)
                    self._notify(ExecutionRecovered(parcel_id))
                await self._serve(task_status)
        finally:
            self._state = "closed"
            self._lifetime = None
            self._log.info("service_stopped")
            self._stopped.set()

    async def _serve(self, task_status: TaskStatus[None]) -> None:
        send, receive = anyio.create_memory_object_stream[WaitingHead](1)
        async with send, receive, anyio.create_task_group() as service:
            await service.start(self._worker, receive)
            try:
                # This task drives the standalone scheduler; only its worker child runs stations.
                while True:
                    if self._state == "closing":
                        await anyio.sleep_forever()
                    wait = self.subscribe_wakeup()
                    try:
                        heads = await self._heads() if self._automated and not self._busy else []
                    except Exception as error:
                        if self._assignments is None:  # The initial scheduling read is part of readiness.
                            raise
                        self._log.error("scheduling_failed", error_type=type(error).__name__)
                        await anyio.sleep(_SYSTEM_BACKOFF)
                        continue
                    if self._assignments is None:
                        self._state = "running"
                        self._assignments = send
                        self._log.info("service_ready", automated=self._automated)
                        task_status.started()
                    if not self._automated:
                        await anyio.sleep_forever()
                    _ = self._offer(send, heads)
                    deadline = None if self._busy else self._earliest(heads)
                    delay = None if deadline is None else max(0.0, (deadline - self._now()).total_seconds())
                    with anyio.move_on_after(delay):
                        await wait()
            finally:
                self._assignments = None
                self.wake()

    def subscribe_wakeup(self) -> Callable[[], Awaitable[None]]:
        """Capture this wait function before querying deadlines; a concurrent commit wakes that generation."""
        return self._changed.wait

    def wake(self) -> None:
        """Signal a committed state change (or a clock advance); multiple notifications may coalesce."""
        previous, self._changed = self._changed, anyio.Event()
        previous.set()

    async def post(self, parcel: Parcel) -> EnqueueOutcome:
        """Pass this bound method to producers; a relay returns its children for atomic settlement instead."""
        if self._state != "running":
            raise RuntimeError("Courier is not ready")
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
        if self._state != "running":
            raise RuntimeError("Courier is not ready")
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
        if self._state != "running":
            raise RuntimeError("Courier is not ready")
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

    async def _heads(self) -> list[WaitingHead]:
        heads: list[WaitingHead] = []
        for head in await self._store.waiting_heads():
            retry_at = self._backoff.get(head.resource)
            if retry_at is not None and (head.due_at is None or retry_at > head.due_at):
                head = replace(head, due_at=retry_at)
            heads.append(head)
        heads.extend(
            WaitingHead(resource=resource, parcel_id=pending.parcel.id, due_at=self._backoff[resource])
            for resource, pending in self._unsettled.items()
        )
        return heads

    def _earliest(self, heads: list[WaitingHead]) -> datetime | None:
        now = self._now()
        return min((max(head.due_at or now, now) for head in heads), default=None)

    async def next_due_at(self) -> datetime | None:
        """The earliest eligible head, or no work while the worker is occupied."""
        if self._state != "running" or self._busy:
            return None
        heads = await self._heads()
        return self._earliest(heads) if self._state == "running" else None

    async def dispatch_one(self) -> bool:
        """Offer at most one due head to the worker without waiting for its station."""
        send = self._assignments
        if self._state != "running" or send is None:
            raise RuntimeError("Courier is not ready")
        if self._busy:
            return False
        return self._offer(send, await self._heads())

    def _offer(self, send: MemoryObjectSendStream[WaitingHead], heads: list[WaitingHead]) -> bool:
        if self._state != "running" or self._busy or self._assignments is not send:
            return False
        now = self._now()
        due = [head for head in heads if head.due_at is None or head.due_at <= now]
        if not due:
            return False
        # Stable resource order with a moving cursor, independent of backend enumeration order.
        last = self._last_resource
        selected = min(due, key=lambda head: (last is not None and head.resource <= last, head.resource))
        send.send_nowait(selected)
        self._last_resource, self._busy = selected.resource, True
        return True

    async def _worker(self, receive: MemoryObjectReceiveStream[WaitingHead], *, task_status: TaskStatus[None]) -> None:
        task_status.started()
        async for head in receive:
            resource = head.resource
            operation = "begin_attempt"
            try:
                if self._state == "closing":
                    continue
                pending = self._unsettled.get(resource)
                if pending is None:
                    parcel = await self._store.begin_attempt(head.parcel_id, now=self._now())
                    if parcel is None:
                        self._log.debug("selection_not_started", parcel_id=head.parcel_id, resource=resource)
                        continue
                    self._log.debug(
                        "execution_started",
                        parcel_id=parcel.id,
                        root_id=parcel.waybill.root_id,
                        resource=resource,
                    )
                    operation = "invoke"
                    pending = await self._execute(parcel)
                else:
                    self._log.debug(
                        "settlement_retry_started",
                        parcel_id=pending.parcel.id,
                        root_id=pending.parcel.waybill.root_id,
                        resource=resource,
                    )
                await checkpoint_if_cancelled()
                operation = "settle"
                try:
                    result = await self._store.settle(pending)
                except Exception:
                    self._unsettled[resource] = pending
                    raise
                _ = self._unsettled.pop(resource, None)
                _ = self._backoff.pop(resource, None)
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
                self._backoff[resource] = self._now() + timedelta(seconds=_SYSTEM_BACKOFF)
            finally:
                self._busy = False
                self.wake()
                if self._state == "closing" and self._lifetime is not None:
                    self._lifetime.cancel()

    async def _execute(self, parcel: Parcel) -> Settlement[Parcel]:
        address = parcel.waybill.address
        receipt = parcel.receipt
        if receipt.attempts.get(address, 0) >= 1 + len(_RETRY_DELAYS):
            reason = receipt.last_failure or Failure(
                kind=ErrorKind.PERMANENT, message="station attempt budget exhausted"
            )
            exhausted = receipt.model_copy(update={"state": Dead(), "last_failure": reason})
            return Settlement(parcel.model_copy(update={"receipt": exhausted}))
        target = self._registry.lookup(station.Route.from_waybill(parcel.waybill))
        produced: tuple[Parcel, ...] = ()
        failure: Failure | None = None
        uncertain = False
        call: BoundCall[station.Output] | None = None
        retry_after = _ZERO

        if target is None:
            failure = Failure(kind=ErrorKind.ROUTING, message="unregistered station route")
        else:
            try:
                with anyio.move_on_after(self._timeout) as scope:
                    # Give the station its own parcel. Its mutable JSON is not the worker's audit record.
                    call = await target.bind(parcel.model_copy(deep=True))
                    produced = await station.collect(await call.invoke())
                if scope.cancel_called or anyio.current_time() >= scope.deadline:
                    raise TimeoutError
            except anyio.get_cancelled_exc_class():
                # A station may await a cancelled child without the host having cancelled this worker.
                await checkpoint_if_cancelled()
                if call is None or not call.started:
                    raise RuntimeError("dependency preparation interrupted") from None
                uncertain = target.side_effecting
                failure = Failure(kind=ErrorKind.TRANSIENT, message="station call interrupted")
            except MissingCurrentParcelError:
                raise
            except ParcelInputError, station.InvalidStationOutput:
                failure = Failure(kind=ErrorKind.PERMANENT, message="invalid station input or output")
            except station.StationFailure as error:
                if call is None or not call.started:
                    raise
                uncertain = error.outcome_unknown
                failure = Failure(kind=error.kind, message=f"station reported {error.kind.value}")
                if error.retry_after is not None:
                    retry_after = error.retry_after
            except (TimeoutError, ConnectionError) as error:
                if call is None or not call.started:
                    raise
                uncertain = target.side_effecting
                failure = Failure(
                    kind=ErrorKind.TRANSIENT,
                    message=("station timed out" if isinstance(error, TimeoutError) else "station connection lost"),
                )

        finished_at = self._now()
        entered = call is not None and call.started
        if entered and target is not None:
            retry_after = max(retry_after, target.min_interval)
        available = finished_at + retry_after if retry_after else None
        attempts = receipt.attempts.copy()
        if entered:
            attempts[address] = attempts.get(address, 0) + 1
        state: Delivered | Delivering | Dead = Delivered()
        if failure is not None:
            produced = ()
            state = Dead()
            if failure.kind is ErrorKind.TRANSIENT and attempts[address] <= len(_RETRY_DELAYS):
                delay = _RETRY_DELAYS[attempts[address] - 1]
                if self._retry_jitter:
                    delay += self._retry_jitter * random()
                state = Delivering(next_attempt_at=finished_at + delay)
        updated = receipt.model_copy(
            update={
                "state": state,
                "attempts": attempts,
                "last_failure": failure or receipt.last_failure,
                "outcome_unknown": receipt.outcome_unknown or uncertain,
            }
        )
        return Settlement(parcel.model_copy(update={"receipt": updated}), produced, resource_available_at=available)
