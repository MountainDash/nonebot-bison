"""同一套语义测试经两个后端各跑一遍所需的宿主装配、观测入口与故障注入。

测试经 `Store[Parcel]` 协议类型调用后端。`read` / `lane` / `dead_letter` / `set_held` 是两个后端
各自提供、不属于协议的入口，这里只为让同一套断言能观察它们。
"""

from collections.abc import Awaitable, Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pkgutil import resolve_name
from typing import Final, Protocol
from unittest.mock import patch

import anyio
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine

from courier.parcel import Parcel
from courier.presets.memory_store import MemoryStore
from courier.presets.sqlite_store import SQLiteStore
from courier.station import ResourceSelector, Route
from courier.store import DeadLetter, Lane, Store, StoredParcel

__all__ = ["BackendStore", "Faults", "Observable", "StoreFactory", "eventually", "matches_write"]

_FAULT: Final = "storage fault"
_MEMORY_ROW: Final = "courier.presets.memory_store._State.write_row"
_MEMORY_LANE: Final = "courier.presets.memory_store._State.project"


class Observable(Protocol):
    """Assertions read stored facts through these; the transport never calls them."""

    async def read(self, parcel_id: str) -> StoredParcel: ...
    async def lane(self, resource: str) -> Lane | None: ...
    async def dead_letter(self, parcel_id: str) -> DeadLetter | None: ...
    async def set_held(self, parcel_id: str, *, held: bool) -> None: ...


class BackendStore(Store[Parcel], Observable, Protocol):
    """What a backend under test offers: the store contract plus the observation entry points."""


@dataclass(frozen=True, slots=True)
class StoreFactory:
    """Builds one store per call, as the host would."""

    engine: AsyncEngine | None

    def __call__(
        self,
        resources: Mapping[Route, ResourceSelector],
        *,
        descendant_limit: int | None = None,
    ) -> BackendStore:
        if descendant_limit is None:
            return MemoryStore(resources) if self.engine is None else SQLiteStore(self.engine, resources)
        if self.engine is None:
            return MemoryStore(resources, descendant_limit=descendant_limit)
        return SQLiteStore(self.engine, resources, descendant_limit=descendant_limit)


def matches_write(statement: str, parameters: tuple[object, ...], *, table: str, key: str | None) -> bool:
    """Inserts bind the key first; updates bind their WHERE key last. None selects any insert."""
    if not parameters:
        return False
    head = statement.lstrip().upper()
    if head.startswith(f"INSERT INTO {table.upper()} "):
        return key is None or parameters[0] == key
    if head.startswith(f"UPDATE {table.upper()} "):
        return key is not None and parameters[-1] == key
    return False


@dataclass(frozen=True, slots=True)
class Faults:
    """Fail one storage write after it happened and before the transaction committed."""

    engine: AsyncEngine | None

    @contextmanager
    def after_row(self, parcel_id: str) -> Generator[None]:
        """Fail the write of one parcel row, whether it inserts or updates."""
        if self.engine is not None:
            with self._fail_statement("courier_parcels", parcel_id):
                yield
            return
        write_row = resolve_name(_MEMORY_ROW)

        def failing(state: object, row: StoredParcel, deadline: datetime | None = None) -> None:
            write_row(state, row, deadline)
            if row.parcel.id == parcel_id:
                raise OSError(_FAULT)

        with patch(_MEMORY_ROW, new=failing):
            yield

    @contextmanager
    def after_lane(self, resource: str) -> Generator[None]:
        """Fail the rebuilt projection of one lane."""
        if self.engine is not None:
            with self._fail_statement("courier_lanes", resource):
                yield
            return
        project = resolve_name(_MEMORY_LANE)

        def failing(state: object, lane_resource: str, deadline: datetime | None) -> None:
            project(state, lane_resource, deadline)
            if lane_resource == resource:
                raise OSError(_FAULT)

        with patch(_MEMORY_LANE, new=failing):
            yield

    @contextmanager
    def on_dead_letter(self, parcel_id: str | None = None) -> Generator[None]:
        """Fail the dead-letter write of one parcel, or of whichever parcel dies next."""
        if self.engine is not None:
            with self._fail_statement("courier_dead_letters", parcel_id):
                yield
            return
        from_parcel = DeadLetter.from_parcel

        def failing(_cls: type[DeadLetter], parcel: Parcel) -> DeadLetter:
            if parcel_id is None or parcel.id == parcel_id:
                raise OSError(_FAULT)
            return from_parcel(parcel)

        with patch.object(DeadLetter, "from_parcel", classmethod(failing)):
            yield

    @contextmanager
    def _fail_statement(self, table: str, key: str | None) -> Generator[None]:
        """Fail the insert or update of one table once the statement has run inside the transaction."""
        if self.engine is None:
            raise RuntimeError("only a database backend executes statements")

        def failing(
            _connection: object, _cursor: object, statement: str, parameters: tuple[object, ...], *_rest: object
        ) -> None:
            if matches_write(statement, parameters, table=table, key=key):
                raise OSError(_FAULT)

        event.listen(self.engine.sync_engine, "after_cursor_execute", failing)
        try:
            yield
        finally:
            event.remove(self.engine.sync_engine, "after_cursor_execute", failing)


async def eventually(condition: Callable[[], Awaitable[bool]], *, timeout: float = 2) -> None:
    """Wait until a committed fact is visible.

    A database commit runs outside the event loop, so "every task is blocked" does not mean the
    worker's transaction has committed. Use this only where a wakeup cannot be captured in time.
    """
    with anyio.fail_after(timeout):
        while not await condition():
            await anyio.sleep(0)
