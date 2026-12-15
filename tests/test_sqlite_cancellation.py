"""Cancellation waits for short SQLite operations and their connection cleanup."""

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime
from threading import Event
from typing import Protocol, runtime_checkable
from unittest.mock import patch

import anyio
import pytest
from anyio.abc import TaskStatus
from anyio.lowlevel import checkpoint_if_cancelled
from loguru import logger
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

import courier.presets.sqlite_store._rows as _rows
from courier import Courier
from courier.parcel import Delivered, Delivering, Parcel, ReceiptStatus
from courier.presets.sqlite_store import SQLiteStore
from courier.presets.sqlite_store.schema import install_schema
from courier.station import Registry, Route
from courier.store import Settlement, StoredParcel

_NOW = datetime(2030, 1, 1, tzinfo=UTC)


@runtime_checkable
class _FunctionRegistrar(Protocol):
    async def create_function(self, name: str, num_params: int, func: Callable[[], int]) -> None: ...


@pytest.mark.parametrize("writing", [False, True], ids=["read", "settle"])
async def test_cancellation_joins_the_sql_operation_before_publishing_its_result(
    sql_engine: AsyncEngine, writing: bool
) -> None:
    async with sql_engine.begin() as connection:
        _ = await install_schema(connection)
    store = SQLiteStore(sql_engine, {Route("send", "post"): lambda _: "room"})
    parcel = Parcel.new(id="p", address="send", kind="post", payload=None)
    _ = await store.enqueue(parcel)
    delivered = parcel.model_copy(update={"receipt": parcel.receipt.model_copy(update={"state": Delivered()})})
    entered, finished = anyio.Event(), anyio.Event()
    release = Event()
    loop = asyncio.get_running_loop()
    load_parcel = _rows.load_parcel
    published: list[str] = []

    def pause() -> int:
        _ = loop.call_soon_threadsafe(entered.set)
        if not release.wait(5):
            raise TimeoutError("the test did not release its SQLite operation")
        return 1

    async def blocked_query(connection: AsyncConnection, parcel_id: str) -> StoredParcel | None:
        raw = await connection.get_raw_connection()
        driver = raw.driver_connection
        assert isinstance(driver, _FunctionRegistrar)
        await driver.create_function("pause_sql", 0, pause)
        _ = await connection.exec_driver_sql("SELECT pause_sql()")
        return await load_parcel(connection, parcel_id)

    async def operation(*, task_status: TaskStatus[anyio.CancelScope]) -> None:
        try:
            with anyio.CancelScope() as scope:
                task_status.started(scope)
                if writing:
                    _ = await store.settle(Settlement(delivered))
                else:
                    _ = await store.read(parcel.id)
                published.append(parcel.id)
                await checkpoint_if_cancelled()
                pytest.fail("cancellation was not observed after the result was published")
        finally:
            finished.set()

    before = set(asyncio.all_tasks())
    waiting_for_sql = False
    with anyio.fail_after(5), patch.object(_rows, "load_parcel", blocked_query):
        async with anyio.create_task_group() as group:
            try:
                scope = await group.start(operation)
                await entered.wait()
                scope.cancel()
                await anyio.wait_all_tasks_blocked()
                waiting_for_sql = not finished.is_set() and not published
            finally:
                release.set()
        assert waiting_for_sql
    assert published == [parcel.id] and finished.is_set()
    expected = ReceiptStatus.DELIVERED if writing else ReceiptStatus.DELIVERING
    assert (await store.read(parcel.id)).parcel.receipt.state.status is expected
    await sql_engine.dispose()
    await anyio.sleep(0)
    assert set(asyncio.all_tasks()) <= before


async def test_cancellation_after_a_shielded_execution_marker_cannot_enter_the_station(sql_engine: AsyncEngine) -> None:
    async with sql_engine.begin() as connection:
        _ = await install_schema(connection)
    registry, called = Registry(), anyio.Event()

    @registry.register("send", kind="post", channel="room", resource=lambda _: "room")
    async def send() -> None:
        called.set()

    store = SQLiteStore(sql_engine, registry.resources)
    parcel = Parcel.new(id="p", address="send", kind="post", payload=None)
    _ = await store.enqueue(parcel)
    begin_attempt = store.begin_attempt
    courier = Courier(store, registry, logger=logger, now=lambda: _NOW, automated=False)
    with anyio.fail_after(5):
        async with anyio.create_task_group() as host:

            async def cancel_after_mark(parcel_id: str, *, now: datetime) -> Parcel | None:
                with anyio.CancelScope(shield=True):
                    marked = await begin_attempt(parcel_id, now=now)
                    host.cancel_scope.cancel()
                    return marked

            with patch.object(store, "begin_attempt", cancel_after_mark):
                await courier.start(host)
                assert await courier.dispatch_one()
                await anyio.sleep_forever()
    assert not called.is_set()
    assert (await store.read(parcel.id)).parcel.receipt.state == Delivering(phase="executing")
