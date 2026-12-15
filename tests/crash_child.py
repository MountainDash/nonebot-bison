"""崩溃注入的子进程：执行一次真实的存储操作，并在指定位置不展开栈地退出。

`os._exit` 不回滚、不关闭连接，等同于进程被强杀；未提交的事务留给 SQLite 的日志在下次打开时回滚。
"""

import asyncio
import os
import sys
from datetime import UTC, datetime

from sqlalchemy import Connection, Engine, event, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from courier.parcel import Dead, Delivered, ErrorKind, Failure, Parcel
from courier.presets.sqlite_store import SQLiteStore
from courier.station import ResourceSelector, Route
from courier.store import EnqueueOutcome, Settlement
from tests.crashes import CRASH_EXIT
from tests.stores import matches_write

_SEND = Route("send", "post")
_RELAY = Route("relay", "post")
_RESOURCES: dict[Route, ResourceSelector] = {_SEND: lambda _: "room", _RELAY: lambda _: "out"}
_NOW = datetime(2030, 1, 1, tzinfo=UTC)
_SETTLE_POINTS = ("before-commit", "after-commit", "child-write", "dead-letter-write")


def _parcel(id_: str) -> Parcel:
    return Parcel.new(id=id_, address=_SEND.address, kind=_SEND.kind, payload=id_)


def _children(parent: Parcel, count: int) -> tuple[Parcel, ...]:
    return tuple(
        parent.derive(address=_RELAY.address, kind=_RELAY.kind, variant=str(n), payload=str(n)) for n in range(count)
    )


def _die_after_statement(engine: AsyncEngine, table: str, key: str) -> None:
    """Die after the selected row write, while the transaction is still open."""

    def after(
        _connection: object, _cursor: object, statement: str, parameters: tuple[object, ...], *_rest: object
    ) -> None:
        if matches_write(statement, parameters, table=table, key=key):
            os._exit(CRASH_EXIT)

    event.listen(engine.sync_engine, "after_cursor_execute", after)


def _die_at_commit(target: Connection | Engine) -> None:
    def at_commit(_connection: Connection) -> None:
        os._exit(CRASH_EXIT)

    event.listen(target, "commit", at_commit)


async def _executing_head(store: SQLiteStore, parcel: Parcel) -> Parcel:
    _ = await store.enqueue(parcel)
    begun = await store.begin_attempt(parcel.id, now=_NOW)
    assert begun is not None
    return begun


async def _settle(store: SQLiteStore, engine: AsyncEngine, point: str) -> None:
    parent = _parcel("parent")
    begun = await _executing_head(store, parent)
    if point == "after-commit":
        # A waiting follower behind the executing head shows that the handoff advanced the lane.
        _ = await store.enqueue(_parcel("follower"))
        _ = await store.settle(Settlement(_delivered(begun), _children(parent, 1)))
        os._exit(CRASH_EXIT)
    elif point == "child-write":
        children = _children(parent, 7)
        _die_after_statement(engine, "courier_parcels", children[6].id)
        _ = await store.settle(Settlement(_delivered(begun), children))
    elif point == "dead-letter-write":
        _die_after_statement(engine, "courier_dead_letters", parent.id)
        _ = await store.settle(Settlement(_dead(begun)))
    elif point == "before-commit":
        _die_at_commit(engine.sync_engine)
        _ = await store.settle(Settlement(_delivered(begun), _children(parent, 1)))


def _delivered(parcel: Parcel) -> Parcel:
    receipt = parcel.receipt.model_copy(update={"state": Delivered()})
    return parcel.model_copy(update={"receipt": receipt})


def _dead(parcel: Parcel) -> Parcel:
    receipt = parcel.receipt.model_copy(
        update={"state": Dead(), "last_failure": Failure(kind=ErrorKind.PERMANENT, message="destination unavailable")}
    )
    return parcel.model_copy(update={"receipt": receipt})


async def _source_transaction(store: SQLiteStore, engine: AsyncEngine, point: str) -> None:
    async with engine.begin() as connection:
        _ = await connection.execute(text("INSERT INTO host_sources VALUES ('feed')"))
        outcome = await store.enqueue(_parcel("fetch:1"), connection=connection)
        assert outcome is EnqueueOutcome.ENQUEUED
        if point == "before-commit":
            await connection.run_sync(_die_at_commit)
    if point == "after-commit":
        os._exit(CRASH_EXIT)


async def _main(point: str, url: str) -> None:
    engine = create_async_engine(url)
    try:
        store = SQLiteStore(engine, _RESOURCES)
        operation, _, boundary = point.partition("-")
        if operation == "settle" and boundary in _SETTLE_POINTS:
            await _settle(store, engine, boundary)
        elif operation == "source" and boundary in ("before-commit", "after-commit"):
            await _source_transaction(store, engine, boundary)
        else:
            raise ValueError(f"unknown crash point {point!r}")
        raise AssertionError(f"child returned without reaching crash point {point!r}")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(_main(*sys.argv[1:]))
