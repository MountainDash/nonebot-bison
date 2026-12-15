"""SQLite parcel storage on the host's engine, using SQLAlchemy Core.

Reserve the writer before reading admission order, budgets or dead letters.
The host controls the final commit of any transaction it supplies.
"""

from collections.abc import AsyncGenerator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from itertools import batched
from types import MappingProxyType
from typing import Final, override

import anyio
from anyio.lowlevel import checkpoint_if_cancelled
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

import courier.presets.sqlite_store._rows as _rows
import courier.station as station

from ...parcel import (
    Cancelled,
    Dead,
    Delivered,
    Delivering,
    Dropped,
    ErrorKind,
    Failure,
    JsonValue,
    Parcel,
    Receipt,
    ReceiptStatus,
)
from ...store import (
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
from ._transaction import ensure_transaction_started, require_sqlite, reserve_writer
from .schema import dead_letters, parcels

__all__ = ["SQLiteStore"]

# Leave room below a driver's per-statement limit on bound parameters.
_STATUS_CHUNK: Final = 500


def _later(first: datetime | None, second: datetime | None) -> datetime | None:
    if first is None:
        return second
    return first if second is None else max(first, second)


def _snapshot(parcel: Parcel) -> Parcel:
    # model_validate(parcel) would trust mutable containers such as receipt.attempts.
    return Parcel.model_validate(parcel.model_dump(warnings="error"))


def _resource_key(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError("resource selector must return a non-empty string")
    return value


class _UnknownRoute(StoreError):
    """No resource selector is registered for this address and kind."""


class _RequeueRequired(StoreError):
    """Only a conditional dead-letter write can open a redelivery generation."""


@dataclass(frozen=True, slots=True)
class _Staged:
    parcel: Parcel
    resource: str
    budget_root_id: str


class SQLiteStore(Store[Parcel]):
    """Each (address, kind) selects an opaque resource identity, never credential material."""

    def __init__(
        self,
        engine: AsyncEngine,
        resources: Mapping[station.Route, station.ResourceSelector],
        *,
        descendant_limit: int = DEFAULT_DESCENDANT_LIMIT,
    ) -> None:
        require_sqlite(engine)
        if type(descendant_limit) is not int or descendant_limit < 0:
            raise ValueError("descendant_limit must be a nonnegative integer")
        self._engine: AsyncEngine = engine
        self._descendant_limit: int = descendant_limit
        # A registry supplies a live read-only view as stations are added; ordinary caller maps are snapshots.
        self._resources: Mapping[station.Route, station.ResourceSelector] = (
            resources if isinstance(resources, MappingProxyType) else dict(resources)
        )
        # Queue this instance's standalone writes before borrowing pool connections.
        # SQLite transactions coordinate writes across connections; host transactions bypass this lock.
        self._writer: anyio.Lock = anyio.Lock()

    @asynccontextmanager
    async def _writing(self, connection: AsyncConnection | None) -> AsyncGenerator[AsyncConnection]:
        await checkpoint_if_cancelled()
        if connection is not None:
            require_sqlite(connection)
            # The host may handle our error and still commit unrelated work.
            with anyio.CancelScope(shield=True):
                await reserve_writer(connection)
                async with connection.begin_nested():
                    yield connection
            return
        # Finish each short database operation and its cleanup before observing cancellation.
        # Keep the writer wait cancellable; callers can publish a committed result before their next await.
        async with self._writer:
            with anyio.CancelScope(shield=True):
                async with self._engine.begin() as conn:
                    await reserve_writer(conn)
                    yield conn

    @asynccontextmanager
    async def _reading(self, connection: AsyncConnection | None = None) -> AsyncGenerator[AsyncConnection]:
        await checkpoint_if_cancelled()
        with anyio.CancelScope(shield=True):
            if connection is not None:
                require_sqlite(connection)
                yield connection
                return
            async with self._engine.connect() as owned:
                yield owned

    async def _rebuild_lane(self, connection: AsyncConnection, resource: str, deadline: datetime | None = None) -> None:
        """Recompute the lane from its rows. The resource deadline belongs to the resource, not to a head."""
        previous = await _rows.load_lane(connection, resource)
        available = _later(previous.resource_available_at if previous is not None else None, deadline)
        current = await _rows.first_active(connection, resource)
        # A lane has one executing parcel at most; an older parcel that resumed cannot preempt it.
        for row in await _rows.executing(connection, resource):
            if (
                current is not None
                and row.parcel.id != current.id
                and (previous is None or previous.head != row.parcel.id)
            ):
                raise StoreError("a parcel cannot enter execution behind an active head")
            current = row.parcel
        if current is None:
            lane = Lane(resource, available)
        else:
            state = current.receipt.state
            assert isinstance(state, Delivering)
            lane = Lane(
                resource=resource,
                resource_available_at=available,
                head=current.id,
                next_attempt_at=_later(state.next_attempt_at, available),
                attempt_count=current.receipt.attempts.get(current.waybill.address, 0),
                last_failure=current.receipt.last_failure,
            )
        if lane != previous:
            await _rows.write_lane(connection, lane, new=previous is None)

    @override
    async def enqueue(self, parcel: Parcel, *, connection: AsyncConnection | None = None) -> EnqueueOutcome:
        (outcome,) = await self.enqueue_many((parcel,), connection=connection)
        return outcome

    @override
    async def enqueue_many(
        self, parcels: tuple[Parcel, ...], *, connection: AsyncConnection | None = None
    ) -> tuple[EnqueueOutcome, ...]:
        if type(parcels) is not tuple:
            raise TypeError("parcels must be a tuple in admission order")
        async with self._writing(connection) as conn:
            seq = await _rows.next_seq(conn)
            charged: dict[str, int] = {}
            admitted: dict[str, str] = {}
            touched: set[str] = set()
            outcomes: list[EnqueueOutcome] = []
            for parcel in parcels:
                stored_hash = admitted.get(parcel.id)
                if stored_hash is None:
                    stored = await _rows.load_parcel(conn, parcel.id)
                    stored_hash = None if stored is None else stored.parcel.waybill.content_hash
                if stored_hash is not None:
                    if stored_hash != parcel.waybill.content_hash:
                        raise ParcelConflictError(parcel.id, stored_hash, parcel.waybill.content_hash)
                    outcomes.append(EnqueueOutcome.ALREADY_EXISTS)
                    continue
                if parcel.waybill.retry_of is not None:
                    raise _RequeueRequired("admit a redelivery root through requeue")
                select = self._resources.get(station.Route.from_waybill(parcel.waybill))
                if select is None:
                    raise _UnknownRoute("unregistered address and kind")
                budget_root_id = parcel.waybill.root_id if parcel.waybill.root_id != parcel.id else None
                if budget_root_id is not None:
                    used = charged.get(budget_root_id)
                    if used is None:
                        used = await _rows.charged(conn, budget_root_id)
                    if used >= self._descendant_limit:
                        raise StoreError("descendant budget exhausted")
                    charged[budget_root_id] = used + 1
                snapshot = _snapshot(parcel)
                resource = _resource_key(select(parcel))
                await _rows.insert_parcel(conn, snapshot, resource, seq, budget_root_id)
                seq += 1
                admitted[parcel.id] = snapshot.waybill.content_hash
                touched.add(resource)
                outcomes.append(EnqueueOutcome.ENQUEUED)
            for resource in touched:
                await self._rebuild_lane(conn, resource)
            return tuple(outcomes)

    @override
    async def waiting_heads(self) -> tuple[WaitingHead, ...]:
        async with self._reading() as connection:
            return await _rows.waiting_heads(connection)

    @override
    async def begin_attempt(self, parcel_id: str, *, now: datetime) -> Parcel | None:
        if now.utcoffset() is None:
            raise ValueError("now must be timezone-aware")
        async with self._writing(None) as connection:
            row = await _rows.load_parcel(connection, parcel_id)
            lane = None if row is None else await _rows.load_lane(connection, row.resource)
            if row is None or lane is None or lane.head != parcel_id:
                return None
            if lane.next_attempt_at is not None and lane.next_attempt_at > now:
                return None
            receipt = row.parcel.receipt
            state = receipt.state
            if not isinstance(state, Delivering) or state.phase != "waiting":
                return None
            route = receipt.route
            if not route or route[-1] != row.parcel.waybill.address:
                route = (*route, row.parcel.waybill.address)
            executing = receipt.model_copy(
                update={"route": route, "state": state.model_copy(update={"phase": "executing"})}
            )
            marked = row.parcel.model_copy(update={"receipt": executing})
            # The head stays in place. waiting_heads() checks the parcel's phase directly.
            await _rows.update_parcel(connection, marked)
            return marked.model_copy(deep=True)

    @override
    async def recover_interrupted(self, side_effecting_by_route: Mapping[station.Route, bool]) -> tuple[str, ...]:
        async with self._writing(None) as connection:
            restored: list[str] = []
            touched: set[str] = set()
            for row in await _rows.executing(connection):
                parcel = row.parcel
                route = station.Route.from_waybill(parcel.waybill)
                effectful = side_effecting_by_route.get(route)
                if effectful is None:
                    raise StoreError(f"cannot recover interrupted parcel {parcel.id!r}: unknown route {route!r}")
                receipt = parcel.receipt
                state = receipt.state
                assert isinstance(state, Delivering)
                recovered = receipt.model_copy(
                    update={
                        "state": state.model_copy(update={"phase": "waiting"}),
                        "outcome_unknown": receipt.outcome_unknown or effectful,
                    }
                )
                await _rows.update_parcel(connection, parcel.model_copy(update={"receipt": recovered}))
                restored.append(parcel.id)
                touched.add(row.resource)
            for resource in touched:
                await self._rebuild_lane(connection, resource)
            return tuple(restored)

    async def _stage_outputs(
        self, connection: AsyncConnection, parent: Parcel, produced: tuple[Parcel, ...]
    ) -> Failure | tuple[_Staged, ...]:
        """Check every output against the stored rows without writing any of them."""
        route = parent.receipt.route
        if not route or route[-1] != parent.waybill.address:
            route = (*route, parent.waybill.address)
        root_id = parent.waybill.root_id
        charged = await _rows.charged(connection, root_id)
        admitted: dict[str, str] = {}
        staged: list[_Staged] = []
        for position, child in enumerate(produced, 1):
            stored_hash = admitted.get(child.id)
            if stored_hash is None:
                stored = await _rows.load_parcel(connection, child.id)
                stored_hash = None if stored is None else stored.parcel.waybill.content_hash
            if stored_hash is not None:
                if stored_hash != child.waybill.content_hash:
                    return Failure(kind=ErrorKind.PERMANENT, message=f"output {position}: conflicting content hash")
                if child.waybill.address in route:
                    return Failure(kind=ErrorKind.ROUTING, message=f"output {position}: address already visited")
                continue
            if child.waybill.retry_of is not None:
                return Failure(
                    kind=ErrorKind.PERMANENT, message=f"output {position}: redelivery requires a dead letter"
                )
            select = self._resources.get(station.Route.from_waybill(child.waybill))
            if select is None:
                return Failure(kind=ErrorKind.ROUTING, message=f"output {position}: unregistered address and kind")
            if child.waybill.address in route:
                return Failure(kind=ErrorKind.ROUTING, message=f"output {position}: address already visited")
            try:
                snapshot = _snapshot(child)
            except ValueError:
                # Wire validation and serialization errors may contain payload values; don't copy them to a dead letter.
                return Failure(kind=ErrorKind.PERMANENT, message=f"output {position}: invalid parcel data")
            state = snapshot.receipt.state
            if isinstance(state, Delivering) and state.phase == "executing":
                return Failure(kind=ErrorKind.PERMANENT, message=f"output {position}: new child cannot be executing")
            waybill = snapshot.waybill
            if waybill.parent_id not in (None, parent.id) or waybill.root_id not in (child.id, root_id):
                return Failure(kind=ErrorKind.ROUTING, message=f"output {position}: inconsistent lineage")
            if charged >= self._descendant_limit:
                return Failure(
                    kind=ErrorKind.FANOUT_EXCEEDED, message=f"output {position}: descendant budget exhausted"
                )
            charged += 1
            waybill = waybill.model_copy(
                update={
                    "parent_id": parent.id,
                    "root_id": waybill.root_id if waybill.parent_id is not None else root_id,
                    "generation": parent.waybill.generation,
                }
            )
            snapshot = snapshot.model_copy(
                update={"waybill": waybill, "receipt": snapshot.receipt.model_copy(update={"route": route})}
            )
            # Selector and storage exceptions escape; neither is evidence of a bad output.
            resource = _resource_key(select(snapshot.model_copy(deep=True)))
            admitted[snapshot.id] = snapshot.waybill.content_hash
            staged.append(_Staged(snapshot, resource, root_id))
        return tuple(staged)

    @override
    async def settle(
        self, settlement: Settlement[Parcel], *, connection: AsyncConnection | None = None
    ) -> ParcelStatus:
        parcel = settlement.parcel
        async with self._writing(connection) as conn:
            row = await _rows.load_parcel(conn, parcel.id)
            lane = None if row is None else await _rows.load_lane(conn, row.resource)
            if row is None or lane is None or lane.head != parcel.id:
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

            outputs = await self._stage_outputs(conn, original, settlement.produced)
            if isinstance(outputs, Failure):
                receipt = receipt.model_copy(update={"state": Dead(), "last_failure": outputs})
                staged = ()
            else:
                staged = outputs
            parent = original.model_copy(update={"receipt": receipt})
            seq = await _rows.next_seq(conn)
            touched = {row.resource}
            for item in staged:
                await _rows.insert_parcel(conn, item.parcel, item.resource, seq, item.budget_root_id)
                seq += 1
                touched.add(item.resource)
            await _rows.update_parcel(conn, parent)
            for resource in touched:
                deadline = settlement.resource_available_at if resource == row.resource else None
                await self._rebuild_lane(conn, resource, deadline)
            return ParcelStatus(receipt.state.status)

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
        async with self._writing(connection) as conn:
            letter = await _rows.load_dead_letter(conn, dead_id)
            if letter is None:
                raise StoreError("requeue requires an existing dead letter")
            if letter.requeued_to is not None:
                successor = await _rows.load_parcel(conn, letter.requeued_to)
                if successor is None:
                    raise StoreError(f"dead letter {dead_id!r} points at a missing parcel")
                return successor.parcel

            parcel = letter.repack(
                new_id=new_id,
                requeue_from=requeue_from,
                route=route,
                payload=payload,
                metadata=metadata,
                content_hash=content_hash,
                now=now,
            )
            stored = await _rows.load_parcel(conn, parcel.id)
            if stored is not None:
                stored_hash = stored.parcel.waybill.content_hash
                if stored_hash != parcel.waybill.content_hash:
                    raise ParcelConflictError(parcel.id, stored_hash, parcel.waybill.content_hash)
                raise StoreError("requeue requires an unused parcel id")
            select = self._resources.get(station.Route.from_waybill(parcel.waybill))
            if select is None:
                raise _UnknownRoute("unregistered address and kind")
            resource = _resource_key(select(parcel.model_copy(deep=True)))
            claimed = await conn.execute(
                update(dead_letters)
                .where(dead_letters.c.parcel_id == dead_id, dead_letters.c.requeued_to.is_(None))
                .values(requeued_to=parcel.id)
            )
            if claimed.rowcount != 1:
                # The link is written once; this transaction read the letter before another one linked it.
                raise StoreError(f"dead letter {dead_id!r} was linked to another redelivery")
            await _rows.insert_parcel(conn, parcel, resource, await _rows.next_seq(conn), None)
            await self._rebuild_lane(conn, resource)
            return parcel.model_copy(deep=True)

    async def set_held(self, parcel_id: str, *, held: bool) -> None:
        """Change eligibility without changing admission order. An executing parcel must settle first."""
        async with self._writing(None) as connection:
            row = await _rows.load_parcel(connection, parcel_id)
            if row is None:
                raise KeyError(parcel_id)
            state = row.parcel.receipt.state
            if not isinstance(state, Delivering) or state.phase == "executing":
                raise StoreError("only a waiting or held parcel can change hold status")
            phase = "held" if held else "waiting"
            if state.phase != phase:
                receipt = row.parcel.receipt.model_copy(update={"state": state.model_copy(update={"phase": phase})})
                await _rows.update_parcel(connection, row.parcel.model_copy(update={"receipt": receipt}))
                await self._rebuild_lane(connection, row.resource)

    async def read(self, parcel_id: str) -> StoredParcel:
        """Read a detached row by id; raise KeyError if it was not enqueued."""
        async with self._reading() as connection:
            row = await _rows.load_parcel(connection, parcel_id)
        if row is None:
            raise KeyError(parcel_id)
        return row

    async def lane(self, resource: str) -> Lane | None:
        async with self._reading() as connection:
            return await _rows.load_lane(connection, resource)

    async def dead_letter(self, parcel_id: str) -> DeadLetter | None:
        async with self._reading() as connection:
            return await _rows.load_dead_letter(connection, parcel_id)

    @override
    async def parcel_status(
        self, ids: Sequence[str], *, connection: AsyncConnection | None = None
    ) -> dict[str, ParcelStatus | None]:
        """Missing ids keep their None entry. Multi-chunk reads require transaction-wide snapshot isolation."""
        statuses: dict[str, ParcelStatus | None] = dict.fromkeys(ids)
        if not statuses:
            return statuses
        async with self._reading(connection) as conn:
            if len(statuses) > _STATUS_CHUNK:
                await ensure_transaction_started(conn)
            for chunk in batched(statuses, _STATUS_CHUNK, strict=False):
                rows = await conn.execute(select(parcels.c.id, parcels.c.status).where(parcels.c.id.in_(chunk)))
                for id_, status in rows:
                    statuses[id_] = ParcelStatus(ReceiptStatus(status))
        return statuses
