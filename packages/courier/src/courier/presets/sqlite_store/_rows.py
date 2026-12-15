"""Read and write courier rows on a connection supplied by the store."""

import json
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncConnection

from ...parcel import Dead, Delivering, Failure, Parcel, ReceiptStatus, Waybill
from ...store import DeadLetter, Lane, StoredParcel, WaitingHead
from .schema import dead_letters, lanes, parcels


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
        await connection.execute(select(parcels.c.parcel, parcels.c.resource).where(parcels.c.id == parcel_id))
    ).first()
    if row is None:
        return None
    return StoredParcel(Parcel.model_validate_json(row.parcel), row.resource)


async def first_active(connection: AsyncConnection, resource: str) -> Parcel | None:
    document = await connection.scalar(
        select(parcels.c.parcel)
        .where(
            parcels.c.resource == resource,
            parcels.c.status == ReceiptStatus.DELIVERING.value,
            parcels.c.phase != "held",
        )
        .order_by(parcels.c.seq)
        .limit(1)
    )
    return None if document is None else Parcel.model_validate_json(document)


async def executing(connection: AsyncConnection, resource: str | None = None) -> tuple[StoredParcel, ...]:
    query = select(parcels.c.parcel, parcels.c.resource).where(parcels.c.phase == "executing")
    if resource is not None:
        query = query.where(parcels.c.resource == resource)
    rows = await connection.execute(query.order_by(parcels.c.seq))
    return tuple(StoredParcel(Parcel.model_validate_json(row.parcel), row.resource) for row in rows)


async def waiting_heads(connection: AsyncConnection) -> tuple[WaitingHead, ...]:
    rows = await connection.execute(
        select(lanes.c.resource, lanes.c.head, lanes.c.next_attempt_at)
        .join(parcels, parcels.c.id == lanes.c.head)
        .where(parcels.c.phase == "waiting")
        .order_by(lanes.c.resource)
    )
    return tuple(WaitingHead(resource, head, _parse_deadline(due)) for resource, head, due in rows)


async def load_lane(connection: AsyncConnection, resource: str) -> Lane | None:
    row = (await connection.execute(select(lanes).where(lanes.c.resource == resource))).first()
    if row is None:
        return None
    return Lane(
        row.resource,
        _parse_deadline(row.resource_available_at),
        row.head,
        _parse_deadline(row.next_attempt_at),
        row.attempt_count,
        None if row.last_failure is None else Failure.model_validate_json(row.last_failure),
    )


async def write_lane(connection: AsyncConnection, lane: Lane, *, new: bool) -> None:
    values = dict(
        head=lane.head,
        resource_available_at=_stamp(lane.resource_available_at),
        next_attempt_at=_stamp(lane.next_attempt_at),
        attempt_count=lane.attempt_count,
        last_failure=_failure_json(lane.last_failure),
    )
    if new:
        _ = await connection.execute(lanes.insert().values(resource=lane.resource, **values))
    else:
        _ = await connection.execute(lanes.update().where(lanes.c.resource == lane.resource).values(**values))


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
        requeued_to=row.requeued_to,
    )


async def insert_parcel(
    connection: AsyncConnection, parcel: Parcel, resource: str, seq: int, budget_root_id: str | None
) -> None:
    """Insert the parcel and, when dead, its audit in the caller's transaction."""
    _ = await connection.execute(
        parcels.insert().values(
            id=parcel.id,
            seq=seq,
            resource=resource,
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
            requeued_to=None,
        )
    )
