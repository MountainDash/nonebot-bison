"""Process-local parcel storage for a single event loop, without a database transaction."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncConnection

from ..parcel import Parcel
from ..store import EnqueueOutcome, ParcelConflictError, ParcelStatus, StoreError

__all__ = ["MemoryStore", "ResourceSelector", "StoredParcel"]

type ResourceSelector = Callable[[Parcel], str]


@dataclass(frozen=True, slots=True)
class StoredParcel:
    """The resource belongs to the stored row, not the parcel's wire format or digest."""

    parcel: Parcel
    resource: str


def _resource_key(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError("resource selector must return a non-empty string")
    return value


def _require_local(connection: AsyncConnection | None) -> None:
    if connection is not None:
        raise StoreError("MemoryStore cannot participate in a database transaction")


class MemoryStore:
    """Address-specific selectors must return opaque identities, never credential material."""

    def __init__(self, resources: Mapping[str, ResourceSelector]) -> None:
        self._resources: dict[str, ResourceSelector] = dict(resources)
        self._rows: dict[str, StoredParcel] = {}

    async def enqueue(self, parcel: Parcel, *, connection: AsyncConnection | None = None) -> EnqueueOutcome:
        _require_local(connection)
        # No suspension between lookup and insertion: two callers cannot both admit the same id.
        if (existing := self._rows.get(parcel.id)) is not None:
            stored_hash = existing.parcel.waybill.content_hash
            if stored_hash != parcel.waybill.content_hash:
                raise ParcelConflictError(parcel.id, stored_hash, parcel.waybill.content_hash)
            return EnqueueOutcome.ALREADY_EXISTS

        # model_validate(parcel) trusts existing models, including mutable receipt.attempts.
        # Dump Python fields so nested values are revalidated and detached on entry.
        snapshot = Parcel.model_validate(parcel.model_dump(warnings="error"))
        select = self._resources[parcel.waybill.address]
        resource = _resource_key(select(parcel))
        self._rows[parcel.id] = StoredParcel(snapshot, resource)
        return EnqueueOutcome.ENQUEUED

    async def read(self, parcel_id: str) -> StoredParcel:
        """Read a detached row by id; raise KeyError if it was not enqueued."""
        row = self._rows[parcel_id]
        return StoredParcel(row.parcel.model_copy(deep=True), row.resource)

    async def parcel_status(
        self, ids: Sequence[str], *, connection: AsyncConnection | None = None
    ) -> dict[str, ParcelStatus | None]:
        _require_local(connection)
        return {
            id_: ParcelStatus(row.parcel.receipt.state.status) if (row := self._rows.get(id_)) else None for id_ in ids
        }
