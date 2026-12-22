"""Courier's table declarations supply both the initial DDL and the Core queries.

Deadlines retain their UTC offsets as ISO-8601 text for comparison in Python.
"""

from typing import ClassVar, Final

from sqlalchemy import Connection, Index, Text, inspect, select
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from ...store import StoreError
from ._transaction import ensure_transaction_started, require_sqlite

__all__ = ["SCHEMA_VERSION", "check_schema_version", "install_schema", "metadata", "read_schema_version"]

SCHEMA_VERSION: Final = 1


class _Base(DeclarativeBase):
    type_annotation_map: ClassVar[dict[type[str], type[Text]]] = {str: Text}


class ParcelRow(_Base):
    __tablename__: str = "courier_parcels"
    __table_args__: tuple[Index, ...] = (
        Index("courier_parcels_lane_seq", "lane", "seq"),
        Index("courier_parcels_budget_root", "budget_root_id"),
        Index("courier_parcels_phase", "phase"),
    )

    id: Mapped[str] = mapped_column(primary_key=True)
    seq: Mapped[int] = mapped_column(unique=True)
    resource: Mapped[str] = mapped_column()
    lane: Mapped[str] = mapped_column()
    # NULL when admission charged no descendant budget.
    budget_root_id: Mapped[str | None] = mapped_column()
    status: Mapped[str] = mapped_column()
    phase: Mapped[str | None] = mapped_column()
    parcel: Mapped[str] = mapped_column()


class LaneRow(_Base):
    __tablename__: str = "courier_lanes"

    key: Mapped[str] = mapped_column(primary_key=True)
    resource: Mapped[str] = mapped_column()
    head: Mapped[str | None] = mapped_column()
    parcel_due_at: Mapped[str | None] = mapped_column()
    attempt_count: Mapped[int] = mapped_column()
    last_failure: Mapped[str | None] = mapped_column()


class ResourceRow(_Base):
    __tablename__: str = "courier_resources"

    resource: Mapped[str] = mapped_column(primary_key=True)
    available_at: Mapped[str] = mapped_column()


class DeadLetterRow(_Base):
    __tablename__: str = "courier_dead_letters"

    parcel_id: Mapped[str] = mapped_column(primary_key=True)
    waybill: Mapped[str] = mapped_column()
    route: Mapped[str] = mapped_column()
    attempt_count: Mapped[int] = mapped_column()
    last_failure: Mapped[str | None] = mapped_column()
    outcome_unknown: Mapped[bool] = mapped_column()
    successor_id: Mapped[str | None] = mapped_column()


class SchemaVersionRow(_Base):
    __tablename__: str = "courier_schema_version"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    version: Mapped[int] = mapped_column()


metadata: Final = _Base.metadata
parcels: Final = metadata.tables[ParcelRow.__tablename__]
lanes: Final = metadata.tables[LaneRow.__tablename__]
resources: Final = metadata.tables[ResourceRow.__tablename__]
dead_letters: Final = metadata.tables[DeadLetterRow.__tablename__]
schema_version: Final = metadata.tables[SchemaVersionRow.__tablename__]


def _has_table(sync: Connection, name: str) -> bool:
    return inspect(sync).has_table(name)


async def read_schema_version(connection: AsyncConnection) -> int | None:
    """Return the recorded version, or None when there is no version row."""
    require_sqlite(connection)
    if not await connection.run_sync(_has_table, schema_version.name):
        return None
    recorded = await connection.scalar(select(schema_version.c.version).where(schema_version.c.id == 1))
    if recorded is None:
        return None
    if type(recorded) is not int:
        raise StoreError("invalid courier schema version")
    return recorded


def _compatible(version: int | None) -> int:
    if version != SCHEMA_VERSION:
        raise StoreError(f"courier schema version {version} is not the supported version {SCHEMA_VERSION}")
    return version


async def check_schema_version(connection: AsyncConnection) -> int:
    """Check a host-migrated database without creating tables or filling in a missing version."""
    return _compatible(await read_schema_version(connection))


async def install_schema(connection: AsyncConnection) -> int:
    """Install the tables in the host transaction, or confirm the recorded version."""
    installed = await read_schema_version(connection)
    if installed is not None:
        return _compatible(installed)
    await ensure_transaction_started(connection)
    async with connection.begin_nested():
        # A name collision during first install must roll back, even for an identically shaped table.
        await connection.run_sync(metadata.create_all, checkfirst=False)
        _ = await connection.execute(schema_version.insert().values(id=1, version=SCHEMA_VERSION))
    return SCHEMA_VERSION
