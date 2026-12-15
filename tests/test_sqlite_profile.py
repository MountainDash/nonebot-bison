"""SQLite 部署档案：验证配置在独立连接上的实际值与事务行为。

崩溃耐久窗口由共享的 SQLite 语义崩溃矩阵覆盖。
"""

from datetime import timedelta
from unittest.mock import Mock

import pytest
from sqlalchemy import URL
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from courier.presets.sqlite_store.profile import apply_profile


@pytest.mark.parametrize("connect_args", [{}, {"autocommit": False}], ids=["legacy", "pep249"])
async def test_two_physical_connections_enforce_the_profile_and_rollback(
    sql_engine: AsyncEngine, connect_args: dict[str, bool]
) -> None:
    engine = create_async_engine(sql_engine.url, connect_args=connect_args)
    apply_profile(engine, busy_timeout=timedelta(milliseconds=731))
    try:
        async with engine.connect() as writer, engine.connect() as reader:
            first = (await writer.get_raw_connection()).driver_connection
            second = (await reader.get_raw_connection()).driver_connection
            assert first is not None and second is not None and first is not second
            for connection in (writer, reader):
                assert (await connection.exec_driver_sql("PRAGMA journal_mode")).scalar_one() == "wal"
                assert (await connection.exec_driver_sql("PRAGMA synchronous")).scalar_one() == 2
                assert (await connection.exec_driver_sql("PRAGMA busy_timeout")).scalar_one() == 731
                await connection.rollback()
            _ = await writer.exec_driver_sql("CREATE TABLE probe (value INTEGER)")
            await writer.commit()
            _ = await writer.exec_driver_sql("INSERT INTO probe VALUES (1)")
            assert (await reader.exec_driver_sql("SELECT value FROM probe")).all() == []
            await reader.rollback()
            await writer.rollback()
            _ = await writer.exec_driver_sql("INSERT INTO probe VALUES (2)")
            await writer.commit()
            assert (await reader.exec_driver_sql("SELECT value FROM probe")).scalars().all() == [2]
    finally:
        await engine.dispose()


@pytest.mark.parametrize(
    "options",
    [
        {"isolation_level": "AUTOCOMMIT"},
        {"connect_args": {"autocommit": True}},
        {"connect_args": {"isolation_level": None}},
        {"execution_options": {"isolation_level": "AUTOCOMMIT"}},
    ],
)
async def test_the_profile_rejects_autocommit(sql_engine: AsyncEngine, options: dict[str, object]) -> None:
    engine = create_async_engine(sql_engine.url, **options)
    try:
        with pytest.raises(ValueError, match="AUTOCOMMIT"):
            apply_profile(engine)
            async with engine.connect():
                pytest.fail("autocommit connection was admitted")
    finally:
        await engine.dispose()


async def test_cannot_switch_a_profiled_connection_to_autocommit(durable_engine: AsyncEngine) -> None:
    async with durable_engine.connect() as connection:
        with pytest.raises(ValueError, match="AUTOCOMMIT"):
            _ = await connection.execution_options(isolation_level="AUTOCOMMIT")
    with pytest.raises(ValueError, match="AUTOCOMMIT"):
        _ = durable_engine.execution_options(isolation_level="AUTOCOMMIT")


async def test_a_database_that_cannot_enter_wal_mode_is_refused() -> None:
    engine = create_async_engine(URL.create("sqlite+aiosqlite", database=":memory:"))
    apply_profile(engine)
    try:
        with pytest.raises(ValueError, match="journal_mode=WAL"):
            async with engine.connect():
                pytest.fail("in-memory connection was admitted")
    finally:
        await engine.dispose()


async def test_the_profile_refuses_another_dialect_and_invalid_busy_timeouts(durable_engine: AsyncEngine) -> None:
    other = Mock(spec=AsyncEngine)
    other.dialect.name = "postgresql"
    with pytest.raises(ValueError, match="postgresql"):
        apply_profile(other)
    with pytest.raises(ValueError, match="busy_timeout"):
        apply_profile(durable_engine, busy_timeout=timedelta(seconds=-1))
    with pytest.raises(ValueError, match="busy_timeout"):
        apply_profile(durable_engine, busy_timeout=timedelta(days=25))
