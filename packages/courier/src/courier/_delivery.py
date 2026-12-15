"""Translate one station invocation into a detached settlement."""

from collections.abc import Callable
from datetime import datetime, timedelta
from math import isfinite
from random import random
from typing import final

import anyio
from anyio.lowlevel import checkpoint_if_cancelled

import courier.station as station

from .di import BoundCall, MissingCurrentParcelError, ParcelInputError
from .parcel import Dead, Delivered, Delivering, ErrorKind, Failure, Parcel
from .store import Settlement

_RETRY_DELAYS = (timedelta(seconds=5), timedelta(seconds=30))
_ZERO = timedelta(0)


@final
class Delivery:
    def __init__(
        self, registry: station.Registry, now: Callable[[], datetime], timeout: float, retry_jitter: timedelta
    ) -> None:
        if not isfinite(timeout) or timeout <= 0:
            raise ValueError("delivery_timeout must be finite and positive")
        if retry_jitter < _ZERO:
            raise ValueError("retry_jitter must be nonnegative")
        self.registry = registry
        self._now = now
        self._timeout = timeout
        self._retry_jitter = retry_jitter

    async def execute(self, parcel: Parcel) -> Settlement[Parcel]:
        address = parcel.waybill.address
        receipt = parcel.receipt
        if receipt.attempts.get(address, 0) >= 1 + len(_RETRY_DELAYS):
            reason = receipt.last_failure or Failure(
                kind=ErrorKind.PERMANENT, message="station attempt budget exhausted"
            )
            exhausted = receipt.model_copy(update={"state": Dead(), "last_failure": reason})
            return Settlement(parcel.model_copy(update={"receipt": exhausted}))
        target = self.registry.lookup(station.Route.from_waybill(parcel.waybill))
        produced: tuple[Parcel, ...] = ()
        failure: Failure | None = None
        uncertain = False
        call: BoundCall[station.Output] | None = None
        resource_retry_after = _ZERO
        parcel_retry_after = _ZERO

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
                reason = error.reason
                failure = Failure(kind=reason.kind, message=f"station reported {reason.kind.value}")
                if isinstance(reason, station.Transient):
                    resource_retry_after = reason.resource_retry_after or _ZERO
                    parcel_retry_after = reason.parcel_retry_after or _ZERO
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
            resource_retry_after = max(resource_retry_after, target.min_interval)
        available = finished_at + resource_retry_after if resource_retry_after else None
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
                state = Delivering(next_attempt_at=finished_at + max(delay, parcel_retry_after))
        updated = receipt.model_copy(
            update={
                "state": state,
                "attempts": attempts,
                "last_failure": failure or receipt.last_failure,
                "outcome_unknown": receipt.outcome_unknown or uncertain,
            }
        )
        return Settlement(parcel.model_copy(update={"receipt": updated}), produced, resource_available_at=available)
