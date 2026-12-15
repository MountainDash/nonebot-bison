"""Storage boundary shared by courier and its hosts.

Hosts construct a backend with its own required dependencies and pass the instance
as a Store. Database backends require the host's engine; they never create their
own engine or pool. A process-local backend needs no database runtime.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Final, Protocol, Self, final

from sqlalchemy.ext.asyncio import AsyncConnection

import courier.station as station

from .parcel import Failure, JsonValue, Parcel, ReceiptStatus, Waybill

DEFAULT_DESCENDANT_LIMIT: Final = 1000

__all__ = [
    "DEFAULT_DESCENDANT_LIMIT",
    "DeadLetter",
    "EnqueueOutcome",
    "Lane",
    "ParcelConflictError",
    "ParcelStatus",
    "ReceiptStatus",
    "Settlement",
    "Store",
    "StoreError",
    "StoredParcel",
    "WaitingHead",
    "due_at",
]


class StoreError(Exception):
    """Base class for storage-boundary errors."""


@final
class ParcelConflictError(StoreError):
    """Raised when an existing parcel id is written again with a different content_hash.

    Must never be silently ignored or turned into an overwrite; the original record and
    its audit fields stay untouched.
    """

    def __init__(self, parcel_id: str, stored_hash: str, attempted_hash: str) -> None:
        self.parcel_id = parcel_id
        self.stored_hash = stored_hash
        self.attempted_hash = attempted_hash
        super().__init__(
            f"parcel {parcel_id!r} exists with content_hash {stored_hash!r}; attempted to write {attempted_hash!r}"
        )


class EnqueueOutcome(Enum):
    """Result of enqueueing one parcel."""

    ENQUEUED = "enqueued"
    # Same id and same content_hash: no write occurs and the stored lineage stays untouched.
    ALREADY_EXISTS = "already_exists"


def _key(value: object, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} selector must return a non-empty string")
    return value


@dataclass(frozen=True, slots=True)
class StoredParcel:
    """Keys are frozen at admission and stay outside the parcel's wire format and digest."""

    parcel: Parcel
    resource: str
    lane: str

    @classmethod
    def admit(cls, snapshot: Parcel, select: station.AdmissionSelector) -> Self:
        # Selectors may access mutable payloads. Neither may alter the other's input or the stored row.
        if isinstance(select, station.Selectors):
            resource = _key(select.resource(snapshot.model_copy(deep=True)), "resource")
            lane = _key(select.order_by(snapshot.model_copy(deep=True)), "order_by")
        else:
            lane = resource = _key(select(snapshot.model_copy(deep=True)), "resource")
        return cls(snapshot, resource, lane)


@dataclass(frozen=True, slots=True)
class Lane:
    """FIFO projection plus the current resource deadline supplied at read time."""

    key: str
    resource: str
    head: str | None = None
    parcel_due_at: datetime | None = None
    attempt_count: int = 0
    last_failure: Failure | None = None
    resource_available_at: datetime | None = field(default=None, kw_only=True)

    @property
    def next_attempt_at(self) -> datetime | None:
        if self.head is None:
            return None
        return due_at(self.parcel_due_at, self.resource_available_at)


def due_at(parcel: datetime | None, resource: datetime | None) -> datetime | None:
    if parcel is None:
        return resource
    return parcel if resource is None else max(parcel, resource)


@dataclass(frozen=True, slots=True)
class WaitingHead:
    """A waiting parcel at the front of its lane. None means neither parcel nor resource delays it."""

    lane: str
    resource: str
    parcel_id: str
    due_at: datetime | None


@dataclass(frozen=True, slots=True)
class DeadLetter:
    """Audit facts of the generation that ended here; never include payload or metadata."""

    parcel_id: str
    waybill: Waybill
    route: tuple[str, ...]
    attempt_count: int
    last_failure: Failure | None
    outcome_unknown: bool = False
    requeued_to: str | None = None

    @property
    def stage(self) -> station.Route:
        """The station route where this generation ended."""
        return station.Route.from_waybill(self.waybill)

    @classmethod
    def from_parcel(cls, parcel: Parcel) -> Self:
        receipt = parcel.receipt
        return cls(
            parcel.id,
            parcel.waybill,
            receipt.route,
            receipt.attempts.get(parcel.waybill.address, 0),
            receipt.last_failure,
            outcome_unknown=receipt.outcome_unknown,
        )

    def repack(
        self,
        *,
        new_id: str,
        requeue_from: str,
        route: station.Route,
        payload: JsonValue,
        now: datetime,
        metadata: dict[str, JsonValue] | None = None,
        content_hash: str | None = None,
    ) -> Parcel:
        """Build a fresh candidate from the host's inputs. Only requeue can admit it and record its id."""
        if not requeue_from:
            raise ValueError("a redelivery requires a requeue_from entry point")
        return Parcel.new(
            id=new_id,
            address=route.address,
            kind=route.kind,
            payload=payload,
            metadata=metadata,
            content_hash=content_hash,
            retry_of=self.parcel_id,
            requeue_from=requeue_from,
            generation=self.waybill.generation + 1,
            created_at=now,
        )


@dataclass(frozen=True, slots=True)
class ParcelStatus:
    """Reconciliation status for one parcel; absent ids map to None in batch queries."""

    status: ReceiptStatus


@dataclass(frozen=True, slots=True)
class Settlement[ParcelT]:
    """Proposed changes for the current head, not a replacement for its stored parcel.

    Only the parent's receipt is updated. Only normal delivery may produce children,
    in delivery order. The resource deadline applies to the parent's frozen resource;
    it may postpone availability, but never shorten or clear an existing constraint.
    """

    parcel: ParcelT
    produced: tuple[ParcelT, ...] = ()
    resource_available_at: datetime | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        if type(self.produced) is not tuple:
            raise TypeError("produced must already be a tuple in delivery order")
        if self.resource_available_at is not None and self.resource_available_at.utcoffset() is None:
            raise ValueError("resource_available_at must be timezone-aware")


class Store[ParcelT](Protocol):
    """Persistence boundary for enqueueing, unified settlement, and status reconciliation.

    Backends use DEFAULT_DESCENDANT_LIMIT per root unless the host supplies an explicit limit.

    A database store owns the transaction when ``connection`` is omitted. When a
    connection is supplied, only the caller may commit or roll back. A backend that
    cannot join that transaction must reject the call, not perform a separate write.
    """

    async def enqueue(self, parcel: ParcelT, *, connection: AsyncConnection | None = None) -> EnqueueOutcome:
        """Persist one parcel idempotently.

        Same id with same content_hash returns ``ALREADY_EXISTS`` without altering stored
        lineage; same id with a different content_hash must raise ``ParcelConflictError``
        (do not swallow conflicts with ``ON CONFLICT DO NOTHING``). New roots carrying retry_of must go through
        requeue so their source dead letter records the successor in the same transaction.
        """
        ...

    async def enqueue_many(
        self, parcels: tuple[ParcelT, ...], *, connection: AsyncConnection | None = None
    ) -> tuple[EnqueueOutcome, ...]:
        """Admit an ordered batch atomically, returning one enqueue result per input position.

        Check each id against committed rows and earlier members of this batch. Any refusal or storage
        fault aborts the batch. With a caller-owned connection, the caller controls the final commit.
        """
        ...

    async def waiting_heads(self) -> tuple[WaitingHead, ...]:
        """List only waiting heads, including those not yet due. Use the later of the parcel and resource deadlines."""
        ...

    async def begin_attempt(self, parcel_id: str, *, now: datetime) -> ParcelT | None:
        """Mark a waiting head executing only if its parcel and shared resource are both due.

        Recheck at the supplied timezone-aware time. A stale or not-yet-due selection returns None, never
        another parcel. Commit the marker and route before returning a detached parcel; marking consumes no retry.
        """
        ...

    async def recover_interrupted(self, side_effecting_by_route: Mapping[station.Route, bool]) -> tuple[str, ...]:
        """Restore all executing parcels to waiting atomically; return only the IDs restored by this commit.

        Mark outcomes unknown for side-effecting routes without clearing earlier unknown outcomes.
        An undeclared route aborts recovery: it is not equivalent to a known, side-effect-free route.
        """
        ...

    async def settle(
        self, settlement: Settlement[ParcelT], *, connection: AsyncConnection | None = None
    ) -> ParcelStatus:
        """Return the parent status written by atomic settlement, not the requested status.

        Rejected outputs are discarded and the parent is written as DEAD; storage faults
        raise instead. With a caller-owned connection, the returned write is not a commit.
        """
        ...

    async def requeue(
        self,
        dead_id: str,
        *,
        new_id: str,
        requeue_from: str,
        route: station.Route,
        payload: JsonValue,
        now: datetime,
        metadata: dict[str, JsonValue] | None = None,
        content_hash: str | None = None,
        connection: AsyncConnection | None = None,
    ) -> ParcelT:
        """Atomically link the dead letter to a fresh waiting root and admit it under a newly selected resource.

        The new root records retry_of=dead_id, generation+1 and the host's entry point. Return its detached
        snapshot. Once linked, return the recorded successor even if the request supplies a different plan.
        A missing dead letter, occupied new id or failed admission leaves both sides untouched.
        """
        ...

    async def parcel_status(
        self, ids: Sequence[str], *, connection: AsyncConnection | None = None
    ) -> Mapping[str, ParcelStatus | None]:
        """Look up statuses for a batch of parcel ids without cross-schema joins; missing ids map to None."""
        ...
