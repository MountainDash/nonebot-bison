"""The SQLite deployment profile: what a host configures on the engine it created.

Short transactions are part of the profile: the store's own transactions hold only database
statements and the resource selector, and a host that passes its own connection must not wait on
network, rendering or files inside that transaction.
"""

from collections.abc import Mapping
from contextlib import closing
from datetime import timedelta
from typing import Final

from sqlalchemy import Connection, Engine, event
from sqlalchemy.engine.interfaces import DBAPIConnection
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.pool import ConnectionPoolEntry

from ._transaction import require_sqlite

__all__ = ["DEFAULT_BUSY_TIMEOUT", "apply_profile"]

DEFAULT_BUSY_TIMEOUT: Final = timedelta(seconds=5)
_TRANSACTION_REQUIRED: Final = "the SQLite profile requires rollback-capable transactions, not AUTOCOMMIT"


def apply_profile(engine: AsyncEngine, *, busy_timeout: timedelta = DEFAULT_BUSY_TIMEOUT) -> None:
    """Configure every connection of this SQLite engine; call it once, right after creating the engine.

    WAL keeps readers independent of the single writer, FULL makes a committed transaction
    durable before the commit returns, and the busy timeout lets a second writer wait for the
    first one instead of failing at once.
    """
    require_sqlite(engine)
    if busy_timeout < timedelta(0):
        raise ValueError("busy_timeout must be nonnegative")
    milliseconds = round(busy_timeout.total_seconds() * 1000)
    if milliseconds > 2**31 - 1:
        raise ValueError("busy_timeout exceeds SQLite's signed 32-bit millisecond limit")

    def reject_autocommit(_target: Connection | Engine, options: Mapping[str, object]) -> None:
        if str(options.get("isolation_level")).upper() == "AUTOCOMMIT":
            raise ValueError(_TRANSACTION_REQUIRED)

    reject_autocommit(engine.sync_engine, engine.get_execution_options())
    event.listen(engine.sync_engine, "set_connection_execution_options", reject_autocommit)
    event.listen(engine.sync_engine, "set_engine_execution_options", reject_autocommit)

    @event.listens_for(engine.sync_engine, "connect")
    def _configure(dbapi_connection: DBAPIConnection, record: ConnectionPoolEntry) -> None:
        driver = record.driver_connection
        if driver is None or dbapi_connection.isolation_level is None:
            raise ValueError(_TRANSACTION_REQUIRED)
        with closing(dbapi_connection.cursor()) as cursor:
            # PEP 249 mode opens an empty transaction on connect. SQL ROLLBACK (unlike DBAPI
            # rollback) leaves it without immediately opening another one; restore it below.
            restore_transaction = driver.in_transaction
            if restore_transaction:
                _ = cursor.execute("ROLLBACK")
            else:
                # DBAPI autocommit=True can report the default isolation_level but ignore rollback.
                _ = cursor.execute("BEGIN")
                dbapi_connection.rollback()
                if driver.in_transaction:
                    raise ValueError(_TRANSACTION_REQUIRED)

            for name, setting, expected in (
                ("busy_timeout", milliseconds, milliseconds),
                ("journal_mode", "WAL", "wal"),
                ("synchronous", "FULL", 2),
            ):
                _ = cursor.execute(f"PRAGMA {name}={setting}")
                _ = cursor.execute(f"PRAGMA {name}")
                if cursor.fetchone() != (expected,):
                    raise ValueError(f"SQLite did not enable {name}={setting}")
            if restore_transaction:
                _ = cursor.execute("BEGIN")
