"""Tagged storage configuration and dialect-specific database backend strategies."""

from collections.abc import Mapping
from datetime import timedelta
from typing import Annotated, ClassVar, Final, Literal, Protocol, final, override

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import URL
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

import courier.station as station
from courier.parcel import Parcel
from courier.presets.sqlite_store import SQLiteStore
from courier.presets.sqlite_store.profile import DEFAULT_BUSY_TIMEOUT, apply_profile
from courier.presets.sqlite_store.schema import check_schema_version
from courier.store import DEFAULT_DESCENDANT_LIMIT, Store

__all__ = [
    "DatabaseBackend",
    "SQLiteBackend",
    "SQLiteStorageConfig",
    "StorageConfig",
    "resolve_backend",
]

_DEFAULT_BUSY_TIMEOUT_MS: Final = round(DEFAULT_BUSY_TIMEOUT.total_seconds() * 1000)
_MAX_BUSY_TIMEOUT_MS: Final = 2**31 - 1


class SQLiteStorageConfig(BaseModel):
    """SQLite deployment-profile options selected by `impl = "sqlite"`."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    impl: Literal["sqlite"] = "sqlite"
    busy_timeout_ms: int = Field(default=_DEFAULT_BUSY_TIMEOUT_MS, ge=0, le=_MAX_BUSY_TIMEOUT_MS)

    @property
    def busy_timeout(self) -> timedelta:
        return timedelta(milliseconds=self.busy_timeout_ms)


# Avoid PEP 695 `type` aliases here: NoneBot's config loader inspects `Annotated` directly
# and fails to JSON-decode environment variables wrapped in a `TypeAliasType`.
StorageConfig = Annotated[SQLiteStorageConfig, Field(discriminator="impl")]


class DatabaseBackend(Protocol):
    """Dialect-specific contract shared by ORM bootstrap, business storage, and courier."""

    @property
    def impl(self) -> str: ...

    @property
    def dialect_name(self) -> str: ...

    def validate_url(self, url: URL) -> None: ...

    def prepare_engine(self, engine: AsyncEngine) -> None: ...

    def require_connection(self, connection: AsyncConnection) -> None: ...

    async def ensure_transaction_started(self, connection: AsyncConnection) -> None: ...

    async def check_transport_schema(self, connection: AsyncConnection) -> int: ...

    def create_store(
        self,
        engine: AsyncEngine,
        resources: Mapping[station.Route, station.AdmissionSelector],
        *,
        descendant_limit: int = DEFAULT_DESCENDANT_LIMIT,
    ) -> Store[Parcel]: ...


@final
class SQLiteBackend(DatabaseBackend):
    """SQLite file backend wired to courier's durable profile and SQLiteStore."""

    def __init__(self, config: SQLiteStorageConfig | None = None) -> None:
        self._config: SQLiteStorageConfig = SQLiteStorageConfig() if config is None else config

    @property
    def config(self) -> SQLiteStorageConfig:
        return self._config

    @property
    @override
    def impl(self) -> str:
        return self._config.impl

    @property
    @override
    def dialect_name(self) -> str:
        return "sqlite"

    @override
    def validate_url(self, url: URL) -> None:
        if url.get_backend_name() != self.dialect_name:
            got = url.get_backend_name()
            raise ValueError(f"bison storage impl {self.impl!r} expects dialect {self.dialect_name!r}, got {got!r}")
        if url.database in (None, "", ":memory:") or url.query.get("mode") == "memory":
            raise ValueError("bison sqlite storage requires a file database, not an in-memory database")

    @override
    def prepare_engine(self, engine: AsyncEngine) -> None:
        apply_profile(engine, busy_timeout=self._config.busy_timeout)

    @override
    def require_connection(self, connection: AsyncConnection) -> None:
        if connection.dialect.name != self.dialect_name:
            got = connection.dialect.name
            raise ValueError(f"bison storage impl {self.impl!r} expects dialect {self.dialect_name!r}, got {got!r}")

    @override
    async def ensure_transaction_started(self, connection: AsyncConnection) -> None:
        """Start the SQLite driver transaction before savepoints so outer rollback remains intact."""
        self.require_connection(connection)
        if not connection.in_transaction():
            _ = await connection.begin()
        driver = (await connection.get_raw_connection()).driver_connection
        if driver is None:
            raise RuntimeError("SQLite driver connection is unavailable")
        if not driver.in_transaction:
            _ = await connection.exec_driver_sql("BEGIN")

    @override
    async def check_transport_schema(self, connection: AsyncConnection) -> int:
        self.require_connection(connection)
        return await check_schema_version(connection)

    @override
    def create_store(
        self,
        engine: AsyncEngine,
        resources: Mapping[station.Route, station.AdmissionSelector],
        *,
        descendant_limit: int = DEFAULT_DESCENDANT_LIMIT,
    ) -> Store[Parcel]:
        return SQLiteStore(engine, resources, descendant_limit=descendant_limit)


def resolve_backend(config: StorageConfig) -> DatabaseBackend:
    """Build the database backend strategy matching a validated tagged storage config."""
    match config:
        case SQLiteStorageConfig():
            return SQLiteBackend(config)
