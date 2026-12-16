"""Read and write courier rows on a connection supplied by the store."""

import json
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncConnection

from ...parcel import Dead, Delivering, Failure, Parcel, ReceiptStatus, Waybill
from ...store import DeadLetter, Lane, StoredParcel, WaitingHead, due_at
from .schema import dead_letters, lanes, parcels, resources


def _stamp(deadline: datetime | None) -> str | None:
    return None if deadline is None else deadline.isoformat()


def _parse_deadline(deadline: str | None) -> datetime | None:
    return None if deadline is None else datetime.fromisoformat(deadline)


def _phase(parcel: Parcel) -> str | None:
    state = parcel.receipt.state
    return state.phase if isinstance(state, Delivering) else None


def _failure_json(failure: Failure | None) -> str | None:
    return None if failure is None else failure.model_dump_json()


async def next_seq(connection: AsyncConnection) -> int:
    highest = await connection.scalar(select(func.coalesce(func.max(parcels.c.seq), 0)))
    return 1 if highest is None else int(highest) + 1


async def charged(connection: AsyncConnection, root_id: str) -> int:
    charged = await connection.scalar(
        select(func.count()).select_from(parcels).where(parcels.c.budget_root_id == root_id)
    )
    return 0 if charged is None else int(charged)


async def load_parcel(connection: AsyncConnection, parcel_id: str) -> StoredParcel | None:
    row = (
        await connection.execute(
            select(parcels.c.parcel, parcels.c.resource, parcels.c.lane).where(parcels.c.id == parcel_id)
        )
    ).first()
    if row is None:
        return None
    return StoredParcel(Parcel.model_validate_json(row.parcel), row.resource, row.lane)


async def first_active(connection: AsyncConnection, key: str) -> StoredParcel | None:
    row = (
        await connection.execute(
            select(parcels.c.parcel, parcels.c.resource, parcels.c.lane)
            .where(parcels.c.lane == key, parcels.c.status == ReceiptStatus.DELIVERING.value, parcels.c.phase != "held")
            .order_by(parcels.c.seq)
            .limit(1)
        )
    ).first()
    if row is None:
        return None
    return StoredParcel(Parcel.model_validate_json(row.parcel), row.resource, row.lane)


async def executing(connection: AsyncConnection, key: str | None = None) -> tuple[StoredParcel, ...]:
    query = select(parcels.c.parcel, parcels.c.resource, parcels.c.lane).where(parcels.c.phase == "executing")
    if key is not None:
        query = query.where(parcels.c.lane == key)
    rows = await connection.execute(query.order_by(parcels.c.seq))
    return tuple(StoredParcel(Parcel.model_validate_json(row.parcel), row.resource, row.lane) for row in rows)


async def waiting_heads(connection: AsyncConnection) -> tuple[WaitingHead, ...]:
    rows = await connection.execute(
        select(lanes.c.key, lanes.c.resource, lanes.c.head, lanes.c.parcel_due_at, resources.c.available_at)
        .select_from(lanes)
        .join(parcels, parcels.c.id == lanes.c.head)
        .outerjoin(resources, resources.c.resource == lanes.c.resource)
        .where(parcels.c.phase == "waiting")
        .order_by(lanes.c.key)
    )
    return tuple(
        WaitingHead(key, resource, head, due_at(_parse_deadline(local), _parse_deadline(shared)))
        for key, resource, head, local, shared in rows
    )


async def load_lane(connection: AsyncConnection, key: str) -> Lane | None:
    query = (
        select(lanes, resources.c.available_at)
        .outerjoin(resources, resources.c.resource == lanes.c.resource)
        .where(lanes.c.key == key)
    )
    row = (await connection.execute(query)).first()
    if row is None:
        return None
    return Lane(
        row.key,
        row.resource,
        row.head,
        _parse_deadline(row.parcel_due_at),
        row.attempt_count,
        None if row.last_failure is None else Failure.model_validate_json(row.last_failure),
        resource_available_at=_parse_deadline(row.available_at),
    )


async def postpone(connection: AsyncConnection, resource: str, deadline: datetime) -> None:
    # Compare instants in Python: text order is incorrect for timestamps with different offsets.
    match = resources.c.resource == resource
    previous = _parse_deadline(await connection.scalar(select(resources.c.available_at).where(match)))
    if previous is None:
        _ = await connection.execute(resources.insert().values(resource=resource, available_at=_stamp(deadline)))
    elif deadline > previous:
        _ = await connection.execute(resources.update().where(match).values(available_at=_stamp(deadline)))


async def write_lane(connection: AsyncConnection, lane: Lane, *, new: bool) -> None:
    values = dict(
        resource=lane.resource,
        head=lane.head,
        parcel_due_at=_stamp(lane.parcel_due_at),
        attempt_count=lane.attempt_count,
        last_failure=_failure_json(lane.last_failure),
    )
    if new:
        _ = await connection.execute(lanes.insert().values(key=lane.key, **values))
    else:
        _ = await connection.execute(lanes.update().where(lanes.c.key == lane.key).values(**values))


async def load_dead_letter(connection: AsyncConnection, parcel_id: str) -> DeadLetter | None:
    row = (await connection.execute(select(dead_letters).where(dead_letters.c.parcel_id == parcel_id))).first()
    if row is None:
        return None
    return DeadLetter(
        row.parcel_id,
        Waybill.model_validate_json(row.waybill),
        tuple(json.loads(row.route)),
        row.attempt_count,
        None if row.last_failure is None else Failure.model_validate_json(row.last_failure),
        outcome_unknown=row.outcome_unknown,
        successor_id=row.successor_id,
    )


async def insert_parcel(connection: AsyncConnection, row: StoredParcel, seq: int, budget_root_id: str | None) -> None:
    """Insert the parcel and, when dead, its audit in the caller's transaction."""
    parcel = row.parcel
    _ = await connection.execute(
        parcels.insert().values(
            id=parcel.id,
            seq=seq,
            resource=row.resource,
            lane=row.lane,
            budget_root_id=budget_root_id,
            status=parcel.receipt.state.status.value,
            phase=_phase(parcel),
            parcel=parcel.model_dump_json(),
        )
    )
    if isinstance(parcel.receipt.state, Dead):
        await insert_dead_letter(connection, parcel)


async def update_parcel(connection: AsyncConnection, parcel: Parcel) -> None:
    """Update the parcel and, when dead, insert its audit in the caller's transaction."""
    _ = await connection.execute(
        parcels.update()
        .where(parcels.c.id == parcel.id)
        .values(
            status=parcel.receipt.state.status.value,
            phase=_phase(parcel),
            parcel=parcel.model_dump_json(),
        )
    )
    if isinstance(parcel.receipt.state, Dead):
        await insert_dead_letter(connection, parcel)


async def insert_dead_letter(connection: AsyncConnection, parcel: Parcel) -> None:
    letter = DeadLetter.from_parcel(parcel)
    _ = await connection.execute(
        dead_letters.insert().values(
            parcel_id=letter.parcel_id,
            waybill=letter.waybill.model_dump_json(),
            route=json.dumps(letter.route, ensure_ascii=False),
            attempt_count=letter.attempt_count,
            last_failure=_failure_json(letter.last_failure),
            outcome_unknown=letter.outcome_unknown,
            successor_id=None,
        )
    )
