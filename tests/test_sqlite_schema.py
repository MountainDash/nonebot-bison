"""首次建库的表和索引、约束、版本及事务边界。"""

from unittest.mock import Mock

import pytest
from sqlalchemy import Connection, inspect, select
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from courier.presets.sqlite_store import schema
from courier.store import StoreError


def _table_names(sync: Connection) -> list[str]:
    return inspect(sync).get_table_names()


def _parcel_indexes(sync: Connection) -> dict[str | None, list[str | None]]:
    return {index["name"]: index["column_names"] for index in inspect(sync).get_indexes("courier_parcels")}


async def test_foreign_dialect_is_rejected_before_inspection_or_ddl() -> None:
    other = Mock(spec=AsyncConnection)
    other.dialect.name = "postgresql"
    with pytest.raises(ValueError, match="expected SQLite, got 'postgresql'"):
        _ = await schema.read_schema_version(other)
    with pytest.raises(ValueError, match="expected SQLite, got 'postgresql'"):
        _ = await schema.install_schema(other)
    other.run_sync.assert_not_called()


async def test_fresh_install_creates_the_transport_tables_and_indexes(sql_engine: AsyncEngine) -> None:
    async with sql_engine.begin() as connection:
        assert await schema.install_schema(connection) == schema.SCHEMA_VERSION
    async with sql_engine.connect() as connection:
        assert set(await connection.run_sync(_table_names)) == {
            "courier_parcels",
            "courier_lanes",
            "courier_resources",
            "courier_dead_letters",
            "courier_schema_version",
        }
        assert await connection.run_sync(_parcel_indexes) == {
            "courier_parcels_lane_seq": ["lane", "seq"],
            "courier_parcels_budget_root": ["budget_root_id"],
            "courier_parcels_phase": ["phase"],
        }


async def test_admission_order_is_unique_even_for_parcels_on_different_resources(sql_engine: AsyncEngine) -> None:
    async with sql_engine.begin() as connection:
        _ = await schema.install_schema(connection)
        insert = schema.parcels.insert().values(seq=1, status="DELIVERING", phase="waiting", parcel="{}")
        _ = await connection.execute(insert.values(id="first", resource="a", lane="one"))
        with pytest.raises(IntegrityError):
            _ = await connection.execute(insert.values(id="second", resource="b", lane="two"))


async def test_a_fresh_database_has_no_version_until_it_is_installed(sql_engine: AsyncEngine) -> None:
    async with sql_engine.connect() as connection:
        assert await schema.read_schema_version(connection) is None
        with pytest.raises(StoreError, match="version"):
            _ = await schema.check_schema_version(connection)
        assert await connection.run_sync(_table_names) == []
    async with sql_engine.begin() as connection:
        assert await schema.install_schema(connection) == schema.SCHEMA_VERSION
    async with sql_engine.connect() as connection:
        assert await schema.read_schema_version(connection) == schema.SCHEMA_VERSION
        assert await schema.check_schema_version(connection) == schema.SCHEMA_VERSION


async def test_rolling_back_a_first_install_leaves_no_tables_and_allows_retry(sql_engine: AsyncEngine) -> None:
    async with sql_engine.begin() as connection:
        _ = await schema.install_schema(connection)
        await connection.rollback()
    async with sql_engine.begin() as connection:
        assert await connection.run_sync(_table_names) == []
        assert await schema.install_schema(connection) == schema.SCHEMA_VERSION


async def test_installation_never_commits_an_existing_host_write(sql_engine: AsyncEngine) -> None:
    async with sql_engine.begin() as connection:
        _ = await connection.exec_driver_sql("CREATE TABLE host_notes (id INTEGER)")
    async with sql_engine.begin() as connection:
        _ = await connection.exec_driver_sql("INSERT INTO host_notes VALUES (1)")
        _ = await schema.install_schema(connection)
        await connection.rollback()
    async with sql_engine.connect() as connection:
        assert await connection.run_sync(_table_names) == ["host_notes"]
        assert (await connection.exec_driver_sql("SELECT id FROM host_notes")).all() == []


async def test_installing_again_keeps_existing_rows_and_tables_of_other_owners(sql_engine: AsyncEngine) -> None:
    async with sql_engine.begin() as connection:
        _ = await connection.exec_driver_sql("CREATE TABLE host_notes (id TEXT NOT NULL PRIMARY KEY)")
        _ = await schema.install_schema(connection)
        _ = await connection.execute(schema.lanes.insert().values(key="source", resource="room", attempt_count=0))
    async with sql_engine.begin() as connection:
        assert await schema.install_schema(connection) == schema.SCHEMA_VERSION
        assert (await connection.execute(select(schema.lanes.c.resource))).scalars().all() == ["room"]
        names = await connection.run_sync(_table_names)
    assert "host_notes" in names


async def test_a_database_written_by_another_version_is_refused_and_left_alone(sql_engine: AsyncEngine) -> None:
    version = schema.SCHEMA_VERSION + 1
    async with sql_engine.begin() as connection:
        _ = await schema.install_schema(connection)
        _ = await connection.execute(schema.schema_version.update().values(version=version))
        _ = await connection.execute(schema.lanes.insert().values(key="source", resource="room", attempt_count=2))
        definitions = (await connection.exec_driver_sql("SELECT name, sql FROM sqlite_master ORDER BY name")).all()

    async with sql_engine.begin() as connection:
        with pytest.raises(StoreError, match="version"):
            _ = await schema.check_schema_version(connection)
        with pytest.raises(StoreError, match="version"):
            _ = await schema.install_schema(connection)
    async with sql_engine.connect() as connection:
        assert await schema.read_schema_version(connection) == version
        current = await connection.exec_driver_sql("SELECT name, sql FROM sqlite_master ORDER BY name")
        assert current.all() == definitions
        rows = await connection.execute(
            select(schema.lanes.c.key, schema.lanes.c.resource, schema.lanes.c.attempt_count)
        )
        assert rows.all() == [("source", "room", 2)]


@pytest.mark.parametrize("invalid", [1.5, "invalid", b"1"])
async def test_a_non_integer_version_is_rejected_without_coercion(
    sql_engine: AsyncEngine, invalid: float | str | bytes
) -> None:
    async with sql_engine.begin() as connection:
        _ = await schema.install_schema(connection)
        _ = await connection.execute(schema.schema_version.update().values(version=invalid))

    async with sql_engine.begin() as connection:
        with pytest.raises(StoreError, match="invalid courier schema version"):
            _ = await schema.read_schema_version(connection)
        with pytest.raises(StoreError, match="invalid courier schema version"):
            _ = await schema.install_schema(connection)
        assert await connection.scalar(select(schema.schema_version.c.version)) == invalid


async def test_tables_without_a_recorded_version_are_not_silently_adopted(sql_engine: AsyncEngine) -> None:
    async with sql_engine.begin() as connection:
        _ = await connection.exec_driver_sql("CREATE TABLE courier_lanes (id TEXT NOT NULL PRIMARY KEY)")

    async with sql_engine.begin() as connection:
        with pytest.raises(DBAPIError):
            _ = await schema.install_schema(connection)
    async with sql_engine.connect() as connection:
        assert await connection.run_sync(_table_names) == ["courier_lanes"]
