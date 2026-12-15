"""Process-local parcel storage for a single event loop, without a database transaction."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from types import MappingProxyType
from typing import override

from sqlalchemy.ext.asyncio import AsyncConnection

import courier.station as station

from ..parcel import Cancelled, Dead, Delivered, Delivering, Dropped, ErrorKind, Failure, JsonValue, Parcel, Receipt
from ..store import (
    DEFAULT_DESCENDANT_LIMIT,
    DeadLetter,
    EnqueueOutcome,
    Lane,
    ParcelConflictError,
    ParcelStatus,
    Settlement,
    Store,
    StoredParcel,
    StoreError,
    WaitingHead,
)

__all__ = ["MemoryStore"]


def _later(first: datetime | None, second: datetime | None) -> datetime | None:
    if first is None:
        return second
    return first if second is None else max(first, second)


@dataclass(slots=True)
class _State:
    rows: dict[str, StoredParcel] = field(default_factory=dict)
    lanes: dict[str, Lane] = field(default_factory=dict)
    dead_letters: dict[str, DeadLetter] = field(default_factory=dict)

    descendants: dict[str, int] = field(default_factory=dict)

    def reserve(self, root_id: str, limit: int) -> bool:
        used = self.descendants.get(root_id, 0)
        if used >= limit:
            return False
        self.descendants[root_id] = used + 1
        return True

    def fork(self) -> _State:
        # Writers replace rows; no writer mutates containers inside an already published receipt or parcel.
        return _State(self.rows.copy(), self.lanes.copy(), self.dead_letters.copy(), self.descendants.copy())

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


class _RequeueRequired(StoreError):
    """Only a conditional dead-letter write can open a redelivery generation."""


def _snapshot(parcel: Parcel) -> Parcel:
    # model_validate(parcel) would trust mutable containers such as receipt.attempts.
    return Parcel.model_validate(parcel.model_dump(warnings="error"))


def _resource_key(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError("resource selector must return a non-empty string")
    return value


class MemoryStore(Store[Parcel]):
    """Each (address, kind) selects an opaque resource identity, never credential material."""

    def __init__(
        self,
        resources: Mapping[station.Route, station.ResourceSelector],
        *,
        descendant_limit: int = DEFAULT_DESCENDANT_LIMIT,
    ) -> None:
        if type(descendant_limit) is not int or descendant_limit < 0:
            raise ValueError("descendant_limit must be a nonnegative integer")
        self._descendant_limit: int = descendant_limit
        # A registry supplies a live read-only view as stations are added; ordinary caller maps are snapshots.
        self._resources: Mapping[station.Route, station.ResourceSelector] = (
            resources if isinstance(resources, MappingProxyType) else dict(resources)
        )
        self._state: _State = _State()

    def _select_for_new(
        self, state: _State, parcel: Parcel, *, requeue: bool = False
    ) -> station.ResourceSelector | None:
        if (existing := state.rows.get(parcel.id)) is not None:
            stored_hash = existing.parcel.waybill.content_hash
            if stored_hash != parcel.waybill.content_hash:
                raise ParcelConflictError(parcel.id, stored_hash, parcel.waybill.content_hash)
            return None

        if parcel.waybill.retry_of is not None and not requeue:
            raise _RequeueRequired("admit a redelivery root through requeue")
        select = self._resources.get(station.Route.from_waybill(parcel.waybill))
        if select is None:
            raise _UnknownRoute("unregistered address and kind")
        return select

    @override
    async def enqueue(self, parcel: Parcel, *, connection: AsyncConnection | None = None) -> EnqueueOutcome:
        (outcome,) = await self.enqueue_many((parcel,), connection=connection)
        return outcome

    @override
    async def enqueue_many(
        self, parcels: tuple[Parcel, ...], *, connection: AsyncConnection | None = None
    ) -> tuple[EnqueueOutcome, ...]:
        _require_local(connection)
        if type(parcels) is not tuple:
            raise TypeError("parcels must be a tuple in admission order")
        draft = self._state.fork()
        outcomes: list[EnqueueOutcome] = []
        for parcel in parcels:
            select = self._select_for_new(draft, parcel)
            if select is None:
                outcomes.append(EnqueueOutcome.ALREADY_EXISTS)
            else:
                if parcel.waybill.root_id != parcel.id and not draft.reserve(
                    parcel.waybill.root_id, self._descendant_limit
                ):
                    raise StoreError("descendant budget exhausted")
                snapshot = _snapshot(parcel)
                draft.write_row(StoredParcel(snapshot, _resource_key(select(parcel))))
                outcomes.append(EnqueueOutcome.ENQUEUED)
        result = tuple(outcomes)
        self._state = draft
        return result

    @override
    async def waiting_heads(self) -> tuple[WaitingHead, ...]:
        return tuple(
            WaitingHead(lane.resource, lane.head, lane.next_attempt_at)
            for lane in self._state.lanes.values()
            if lane.head is not None
            and isinstance(state := self._state.rows[lane.head].parcel.receipt.state, Delivering)
            and state.phase == "waiting"
        )

    @override
    async def begin_attempt(self, parcel_id: str, *, now: datetime) -> Parcel | None:
        if now.utcoffset() is None:
            raise ValueError("now must be timezone-aware")
        row = self._state.rows.get(parcel_id)
        if row is None:
            return None
        lane = self._state.lanes[row.resource]
        if lane.head != parcel_id or (lane.next_attempt_at is not None and lane.next_attempt_at > now):
            return None
        parcel = row.parcel
        receipt = parcel.receipt
        state = receipt.state
        if not isinstance(state, Delivering) or state.phase != "waiting":
            return None
        route = receipt.route
        if not route or route[-1] != parcel.waybill.address:
            route = (*route, parcel.waybill.address)
        executing = receipt.model_copy(
            update={"route": route, "state": state.model_copy(update={"phase": "executing"})}
        )
        marked = parcel.model_copy(update={"receipt": executing})
        draft = self._state.fork()
        draft.write_row(StoredParcel(marked, row.resource))
        result = marked.model_copy(deep=True)
        self._state = draft
        return result

    @override
    async def recover_interrupted(self, side_effecting_by_route: Mapping[station.Route, bool]) -> tuple[str, ...]:
        draft = self._state.fork()
        interrupted: list[str] = []
        for row in self._state.rows.values():
            parcel = row.parcel
            receipt = parcel.receipt
            state = receipt.state
            if not isinstance(state, Delivering) or state.phase != "executing":
                continue
            route = station.Route.from_waybill(parcel.waybill)
            effectful = side_effecting_by_route.get(route)
            if effectful is None:
                raise StoreError(f"cannot recover interrupted parcel {parcel.id!r}: unknown route {route!r}")
            recovered = receipt.model_copy(
                update={
                    "state": state.model_copy(update={"phase": "waiting"}),
                    "outcome_unknown": receipt.outcome_unknown or effectful,
                }
            )
            draft.write_row(StoredParcel(parcel.model_copy(update={"receipt": recovered}), row.resource))
            interrupted.append(parcel.id)
        restored_ids = tuple(interrupted)
        self._state = draft
        return restored_ids

    def _stage_outputs(self, draft: _State, parent: Parcel, produced: tuple[Parcel, ...]) -> Failure | None:
        route = parent.receipt.route
        if not route or route[-1] != parent.waybill.address:
            route = (*route, parent.waybill.address)
        for position, child in enumerate(produced, 1):
            try:
                select = self._select_for_new(draft, child)
            except _UnknownRoute:
                return Failure(kind=ErrorKind.ROUTING, message=f"output {position}: unregistered address and kind")
            except _RequeueRequired:
                return Failure(
                    kind=ErrorKind.PERMANENT, message=f"output {position}: redelivery requires a dead letter"
                )
            except ParcelConflictError:
                return Failure(kind=ErrorKind.PERMANENT, message=f"output {position}: conflicting content hash")
            if child.waybill.address in route:
                return Failure(kind=ErrorKind.ROUTING, message=f"output {position}: address already visited")
            if select is None:
                continue
            try:
                snapshot = _snapshot(child)
            except ValueError:
                # Wire validation and serialization errors may contain payload values; don't copy them to a dead letter.
                return Failure(kind=ErrorKind.PERMANENT, message=f"output {position}: invalid parcel data")
            state = snapshot.receipt.state
            if isinstance(state, Delivering) and state.phase == "executing":
                return Failure(kind=ErrorKind.PERMANENT, message=f"output {position}: new child cannot be executing")
            waybill = snapshot.waybill
            if waybill.parent_id not in (None, parent.id) or waybill.root_id not in (child.id, parent.waybill.root_id):
                return Failure(kind=ErrorKind.ROUTING, message=f"output {position}: inconsistent lineage")
            if not draft.reserve(parent.waybill.root_id, self._descendant_limit):
                return Failure(
                    kind=ErrorKind.FANOUT_EXCEEDED, message=f"output {position}: descendant budget exhausted"
                )
            root_id = waybill.root_id if waybill.parent_id is not None else parent.waybill.root_id
            waybill = waybill.model_copy(
                update={"parent_id": parent.id, "root_id": root_id, "generation": parent.waybill.generation}
            )
            snapshot = snapshot.model_copy(
                update={"waybill": waybill, "receipt": snapshot.receipt.model_copy(update={"route": route})}
            )
            # Selector and storage exceptions escape; neither is evidence of a bad output.
            draft.write_row(StoredParcel(snapshot, _resource_key(select(snapshot.model_copy(deep=True)))))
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
        if (rejection := self._stage_outputs(draft, original, settlement.produced)) is not None:
            draft = self._state.fork()  # Discard every staged child, including its lane projection.
            receipt = receipt.model_copy(update={"state": Dead(), "last_failure": rejection})
        parent = original.model_copy(update={"receipt": receipt})
        draft.write_row(StoredParcel(parent, row.resource), settlement.resource_available_at)
        result = ParcelStatus(receipt.state.status)
        # No suspension or writes to published rows between checking the head and publishing the whole write set.
        self._state = draft
        return result

    @override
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
    ) -> Parcel:
        _require_local(connection)
        letter = self._state.dead_letters.get(dead_id)
        if letter is None:
            raise StoreError("requeue requires an existing dead letter")
        if letter.requeued_to is not None:
            return self._state.rows[letter.requeued_to].parcel.model_copy(deep=True)

        parcel = letter.repack(
            new_id=new_id,
            requeue_from=requeue_from,
            route=route,
            payload=payload,
            metadata=metadata,
            content_hash=content_hash,
            now=now,
        )
        select = self._select_for_new(self._state, parcel, requeue=True)
        if select is None:
            raise StoreError("requeue requires an unused parcel id")
        resource = _resource_key(select(parcel.model_copy(deep=True)))
        draft = self._state.fork()
        draft.write_row(StoredParcel(parcel, resource))
        draft.dead_letters[dead_id] = replace(letter, requeued_to=parcel.id)
        result = parcel.model_copy(deep=True)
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
