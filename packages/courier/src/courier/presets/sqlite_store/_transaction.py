"""SQLite transaction state on a host-owned SQLAlchemy connection."""

from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from ...store import StoreError


def require_sqlite(bind: AsyncEngine | AsyncConnection) -> None:
    if bind.dialect.name != "sqlite":
        raise ValueError(f"expected SQLite, got {bind.dialect.name!r}")


async def transaction_started(connection: AsyncConnection) -> bool:
    # In legacy mode the driver delays BEGIN until DML, even inside engine.begin().
    if not connection.in_transaction():
        _ = await connection.begin()
    driver = (await connection.get_raw_connection()).driver_connection
    if driver is None:
        raise StoreError("SQLite driver connection is unavailable")
    return driver.in_transaction


async def ensure_transaction_started(connection: AsyncConnection) -> None:
    if not await transaction_started(connection):
        _ = await connection.exec_driver_sql("BEGIN")
