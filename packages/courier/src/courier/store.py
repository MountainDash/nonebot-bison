"""Storage boundary shared by courier and its hosts.

The database runtime belongs to the host: implementations must accept the host's
engine explicitly, never create their own engine or pool, and stay agnostic to the
concrete database backend.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from typing import Literal, Protocol, final

from sqlalchemy.ext.asyncio import AsyncConnection

__all__ = [
    "EnqueueOutcome",
    "ParcelConflictError",
    "ParcelStatus",
    "ReceiptStatus",
    "Settlement",
    "Store",
    "StoreError",
]

type ReceiptStatus = Literal["DELIVERING", "DELIVERED", "DEAD", "CANCELLED", "DROPPED"]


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


@dataclass(frozen=True, slots=True)
class ParcelStatus:
    """Reconciliation status for one parcel; absent ids map to None in batch queries."""

    status: ReceiptStatus


@dataclass(frozen=True, slots=True)
class Settlement[ParcelT]:
    """Atomic write set for one completed station execution.

    ``parcel`` carries the updated receipt (delivered, scheduled for retry, or dead).
    ``produced`` holds downstream parcels emitted by a relay station in delivery order;
    empty for terminal, retry, or dead settlements.
    """

    parcel: ParcelT
    produced: tuple[ParcelT, ...] = ()


class Store[ParcelT](Protocol):
    """Persistence boundary for enqueueing, unified settlement, and status reconciliation.

    Transaction ownership: when ``connection`` is omitted, the store opens and commits its
    own transaction; when ``connection`` is provided, the caller owns the transaction and
    the store must neither commit nor roll back that outer transaction.
    """

    async def enqueue(self, parcel: ParcelT, *, connection: AsyncConnection | None = None) -> EnqueueOutcome:
        """Persist one parcel idempotently.

        Same id with same content_hash returns ``ALREADY_EXISTS`` without altering stored
        lineage; same id with a different content_hash must raise ``ParcelConflictError``
        (do not swallow conflicts with ``ON CONFLICT DO NOTHING``).
        """
        ...

    async def settle(self, settlement: Settlement[ParcelT], *, connection: AsyncConnection | None = None) -> None:
        """Commit a station execution atomically: produced parcels, updated parcel receipt, and head advance."""
        ...

    async def parcel_status(
        self, ids: Sequence[str], *, connection: AsyncConnection | None = None
    ) -> Mapping[str, ParcelStatus | None]:
        """Look up statuses for a batch of parcel ids without cross-schema joins; missing ids map to None."""
        ...
