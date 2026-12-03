"""Process-local parcel storage for a single event loop, without a database transaction."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Self, override

from sqlalchemy.ext.asyncio import AsyncConnection

from ..parcel import Cancelled, Dead, Delivered, Delivering, Dropped, ErrorKind, Failure, Parcel, Receipt, Waybill
from ..store import EnqueueOutcome, ParcelConflictError, ParcelStatus, Settlement, Store, StoreError

__all__ = ["DeadLetter", "Lane", "MemoryStore", "ResourceSelector", "StoredParcel"]

type ResourceSelector = Callable[[Parcel], str]


@dataclass(frozen=True, slots=True)
class StoredParcel:
    """The resource belongs to the stored row, not the parcel's wire format or digest."""

    parcel: Parcel
    resource: str


@dataclass(frozen=True, slots=True)
class Lane:
    resource: str
    resource_available_at: datetime | None
    head: str | None = None
    next_attempt_at: datetime | None = None
    attempt_count: int = 0
    last_failure: Failure | None = None


@dataclass(frozen=True, slots=True)
class DeadLetter:
    """Audit facts of the generation that ended here; never include payload or metadata."""

    parcel_id: str
    waybill: Waybill
    route: tuple[str, ...]
    attempt_count: int
    last_failure: Failure | None

    @classmethod
    def from_parcel(cls, parcel: Parcel) -> Self:
        receipt = parcel.receipt
        return cls(
            parcel.id,
            parcel.waybill,
            receipt.route,
            receipt.attempts.get(parcel.waybill.address, 0),
            receipt.last_failure,
        )


def _later(first: datetime | None, second: datetime | None) -> datetime | None:
    if first is None:
        return second
    return first if second is None else max(first, second)


@dataclass(slots=True)
class _State:
    rows: dict[str, StoredParcel] = field(default_factory=dict)
    lanes: dict[str, Lane] = field(default_factory=dict)
    dead_letters: dict[str, DeadLetter] = field(default_factory=dict)

    def fork(self) -> _State:
        # Writers replace rows; no writer mutates containers inside an already published receipt or parcel.
        return _State(self.rows.copy(), self.lanes.copy(), self.dead_letters.copy())

    def write_row(self, row: StoredParcel, resource_available_at: datetime | None = None) -> None:
        parcel = row.parcel
        self.rows[parcel.id] = row
        if isinstance(parcel.receipt.state, Dead):
            self.dead_letters[parcel.id] = DeadLetter.from_parcel(parcel)
        self.project(row.resource, resource_available_at)

    def project(self, resource: str, deadline: datetime | None) -> None:
        previous = self.lanes.get(resource)
        available = _later(previous.resource_available_at if previous else None, deadline)
        lane = Lane(resource, available)
        # Dict insertion order is admission order; replacing a receipt never changes that position.
        for row in self.rows.values():
            parcel = row.parcel
            receipt = parcel.receipt
            state = receipt.state
            if row.resource != resource or not isinstance(state, Delivering) or state.phase == "held":
                continue
            if lane.head is not None:
                if state.phase != "executing":
                    continue
                # An older held parcel can resume while the previous head is already executing.
                if previous is None or previous.head != parcel.id:
                    raise StoreError("a parcel cannot enter execution behind an active head")
            lane = Lane(
                resource,
                available,
                parcel.id,
                _later(state.next_attempt_at, available),
                receipt.attempts.get(parcel.waybill.address, 0),
                receipt.last_failure,
            )
        self.lanes[resource] = lane


def _require_local(connection: AsyncConnection | None) -> None:
    if connection is not None:
        raise StoreError("MemoryStore cannot participate in a database transaction")


class _UnknownRoute(StoreError):
    """No resource selector is registered for this address and kind."""


def _snapshot(parcel: Parcel) -> Parcel:
    # model_validate(parcel) would trust mutable containers such as receipt.attempts.
    return Parcel.model_validate(parcel.model_dump(warnings="error"))


def _resource_key(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError("resource selector must return a non-empty string")
    return value


class MemoryStore(Store[Parcel]):
    """Each (address, kind) selects an opaque resource identity, never credential material."""

    def __init__(self, resources: Mapping[tuple[str, str], ResourceSelector]) -> None:
        self._resources: dict[tuple[str, str], ResourceSelector] = dict(resources)
        self._state: _State = _State()

    def _select_for_new(self, state: _State, parcel: Parcel) -> ResourceSelector | None:
        if (existing := state.rows.get(parcel.id)) is not None:
            stored_hash = existing.parcel.waybill.content_hash
            if stored_hash != parcel.waybill.content_hash:
                raise ParcelConflictError(parcel.id, stored_hash, parcel.waybill.content_hash)
            return None

        select = self._resources.get((parcel.waybill.address, parcel.waybill.kind))
        if select is None:
            raise _UnknownRoute("unregistered address and kind")
        return select

    @override
    async def enqueue(self, parcel: Parcel, *, connection: AsyncConnection | None = None) -> EnqueueOutcome:
        _require_local(connection)
        select = self._select_for_new(self._state, parcel)
        if select is None:
            return EnqueueOutcome.ALREADY_EXISTS
        draft = self._state.fork()
        snapshot = _snapshot(parcel)
        draft.write_row(StoredParcel(snapshot, _resource_key(select(parcel))))
        self._state = draft
        return EnqueueOutcome.ENQUEUED

    def _stage_outputs(self, draft: _State, produced: tuple[Parcel, ...]) -> Failure | None:
        for position, child in enumerate(produced, 1):
            try:
                select = self._select_for_new(draft, child)
            except _UnknownRoute:
                return Failure(kind=ErrorKind.ROUTING, message=f"output {position}: unregistered address and kind")
            except ParcelConflictError:
                return Failure(kind=ErrorKind.PERMANENT, message=f"output {position}: conflicting content hash")
            if select is None:
                continue
            try:
                snapshot = _snapshot(child)
            except ValueError:
                # Wire validation and serialization errors may contain payload values; don't copy them to a dead letter.
                return Failure(kind=ErrorKind.PERMANENT, message=f"output {position}: invalid parcel data")
            # Selector and storage exceptions escape; neither is evidence of a bad output.
            draft.write_row(StoredParcel(snapshot, _resource_key(select(child))))
        return None

    @override
    async def settle(
        self, settlement: Settlement[Parcel], *, connection: AsyncConnection | None = None
    ) -> ParcelStatus:
        _require_local(connection)
        parcel = settlement.parcel
        row = self._state.rows.get(parcel.id)
        if row is None or self._state.lanes[row.resource].head != parcel.id:
            raise StoreError("station settlement requires the current lane head")
        original = row.parcel
        if parcel.waybill != original.waybill:
            raise StoreError("station settlement cannot change the parent's waybill")
        # Only the receipt comes back from execution. Keep the admitted payload and metadata snapshot.
        receipt = Receipt.model_validate(parcel.receipt.model_dump(warnings="error"))
        if settlement.produced and not isinstance(receipt.state, Delivered):
            raise StoreError("only a delivered parent can produce downstream parcels")
        if isinstance(receipt.state, Delivering) and receipt.state.phase == "executing":
            raise StoreError("a completed execution cannot settle as executing")
        if original.receipt.outcome_unknown and not receipt.outcome_unknown:
            receipt = receipt.model_copy(update={"outcome_unknown": True})
        before = original.receipt.state
        if isinstance(receipt.state, (Cancelled, Dropped)) and (
            receipt.outcome_unknown or (isinstance(before, Delivering) and before.phase == "executing")
        ):
            raise StoreError("cannot cancel or drop an executing parcel or one with an unknown outcome")

        draft = self._state.fork()
        if (rejection := self._stage_outputs(draft, settlement.produced)) is not None:
            draft = self._state.fork()  # Discard every staged child, including its lane projection.
            receipt = receipt.model_copy(update={"state": Dead(), "last_failure": rejection})
        parent = original.model_copy(update={"receipt": receipt})
        draft.write_row(StoredParcel(parent, row.resource), settlement.resource_available_at)
        result = ParcelStatus(receipt.state.status)
        # No suspension or writes to published rows between checking the head and publishing the whole write set.
        self._state = draft
        return result

    async def set_held(self, parcel_id: str, *, held: bool) -> None:
        """Change eligibility without changing admission order. An executing parcel must settle first."""
        row = self._state.rows[parcel_id]
        receipt = row.parcel.receipt
        state = receipt.state
        if not isinstance(state, Delivering) or state.phase == "executing":
            raise StoreError("only a waiting or held parcel can change hold status")
        phase = "held" if held else "waiting"
        if state.phase != phase:
            updated = receipt.model_copy(update={"state": state.model_copy(update={"phase": phase})})
            draft = self._state.fork()
            draft.write_row(StoredParcel(row.parcel.model_copy(update={"receipt": updated}), row.resource))
            self._state = draft

    async def read(self, parcel_id: str) -> StoredParcel:
        """Read a detached row by id; raise KeyError if it was not enqueued."""
        row = self._state.rows[parcel_id]
        return StoredParcel(row.parcel.model_copy(deep=True), row.resource)

    async def lane(self, resource: str) -> Lane | None:
        return self._state.lanes.get(resource)

    async def dead_letter(self, parcel_id: str) -> DeadLetter | None:
        return self._state.dead_letters.get(parcel_id)

    @override
    async def parcel_status(
        self, ids: Sequence[str], *, connection: AsyncConnection | None = None
    ) -> dict[str, ParcelStatus | None]:
        _require_local(connection)
        return {
            id_: ParcelStatus(row.parcel.receipt.state.status) if (row := self._state.rows.get(id_)) else None
            for id_ in ids
        }
