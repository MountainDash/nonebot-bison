"""崩溃注入的子进程：执行一次真实的存储操作，并在指定位置不展开栈地退出。

`os._exit` 不回滚、不关闭连接，等同于进程被强杀；未提交的事务留给 SQLite 的日志在下次打开时回滚。
"""

import asyncio
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

import anyio
from loguru import logger
from sqlalchemy import Connection, Engine, event, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from courier import Courier
from courier.parcel import Dead, Delivered, ErrorKind, Failure, Parcel
from courier.presets.sqlite_store import SQLiteStore
from courier.presets.sqlite_store.profile import apply_profile
from courier.station import Registry, ResourceSelector, Route
from courier.store import EnqueueOutcome, Settlement
from tests.crashes import CRASH_EXIT
from tests.stores import matches_write

_SEND = Route("send", "post")
_RELAY = Route("relay", "post")
_RESOURCES: dict[Route, ResourceSelector] = {_SEND: lambda _: "room", _RELAY: lambda _: "out"}
_NOW = datetime(2030, 1, 1, tzinfo=UTC)
_POINTS = frozenset(
    {
        "settle-before-commit",
        "settle-after-commit",
        "settle-child-write",
        "settle-dead-letter-write",
        "source-before-commit",
        "source-after-commit",
        "interrupted-after-mark",
        "station-after-send",
        "recover-before-commit",
        "recover-after-commit",
    }
)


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


async def _interrupted(store: SQLiteStore, engine: AsyncEngine, point: str) -> None:
    """Leave one execution marked as executing, then die before, inside or after its recovery."""
    begun = await _executing_head(store, _parcel("parent"))
    assert not begun.receipt.outcome_unknown
    if point == "after-mark":
        os._exit(CRASH_EXIT)
    if point == "before-commit":
        _die_after_statement(engine, "courier_parcels", "parent")
    recovered = await store.recover_interrupted({_SEND: True})
    assert recovered == ("parent",)
    if point == "after-commit":
        os._exit(CRASH_EXIT)


async def _send(store: SQLiteStore) -> None:
    registry = Registry()

    def send(parcel: Parcel) -> None:
        assert isinstance(parcel.payload, str)
        with Path(parcel.payload).open("a", encoding="utf-8") as record:
            print(parcel.id, parcel.waybill.generation, sep="\t", file=record, flush=True)
            os.fsync(record.fileno())
        os._exit(CRASH_EXIT)

    registry.register("send", send, kind="post", channel="room", resource=lambda _: "room", side_effecting=True)
    courier = Courier(store, registry, logger=logger, automated=False)
    with anyio.fail_after(5):
        async with anyio.create_task_group() as host:
            await courier.start(host)
            settled = courier.subscribe_wakeup()
            assert await courier.dispatch_one()
            await settled()
            await courier.close()


async def _main(point: str, url: str, mode: str | None = None) -> None:
    if point not in _POINTS or mode not in (None, "profile"):
        raise ValueError(f"unknown crash point or profile: {point!r}, {mode!r}")
    engine = create_async_engine(url)
    try:
        if mode == "profile":
            apply_profile(engine)
        store = SQLiteStore(engine, _RESOURCES)
        operation, _, boundary = point.partition("-")
        if operation == "settle":
            await _settle(store, engine, boundary)
        elif operation == "source":
            await _source_transaction(store, engine, boundary)
        elif point == "station-after-send":
            await _send(store)
        else:
            await _interrupted(store, engine, boundary)
        raise AssertionError(f"child returned without reaching crash point {point!r}")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(_main(*sys.argv[1:]))
