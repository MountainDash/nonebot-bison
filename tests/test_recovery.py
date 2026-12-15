"""崩溃后的启动恢复：中断的执行按原代重入，恢复事务本身在提交前后被杀也不分叉。

这些测试只断言「允许在声明窗口内按原代重入」与「不丢 head、不重复清理」，不写成「重启不重复」。
"""

import os
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import anyio
import pytest
from loguru import logger
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from courier import Courier
from courier.parcel import Delivered, Delivering, Parcel, Receipt
from courier.presets.sqlite_store import SQLiteStore
from courier.presets.sqlite_store.profile import apply_profile
from courier.presets.sqlite_store.schema import install_schema
from courier.station import Registry, ResourceSelector, Route
from courier.store import ParcelStatus, ReceiptStatus, Settlement
from tests.crashes import crash_at

_SEND = Route("send", "post")
_RESOURCES: dict[Route, ResourceSelector] = {_SEND: lambda _: "room"}
_NOW = datetime(2030, 1, 1, tzinfo=UTC)


def _parcel(id_: str, *, receipt: Receipt | None = None) -> Parcel:
    return Parcel.new(id=id_, address=_SEND.address, kind=_SEND.kind, payload=id_, receipt=receipt)


@asynccontextmanager
async def _reopened(durable_engine: AsyncEngine) -> AsyncGenerator[SQLiteStore]:
    """A store on a new engine that opens the same database file under the profile."""
    engine = create_async_engine(durable_engine.url)
    apply_profile(engine)
    try:
        yield SQLiteStore(engine, _RESOURCES)
    finally:
        await engine.dispose()


async def test_an_interrupted_execution_recovers_as_an_unknown_outcome_without_a_failure_count(
    durable_engine: AsyncEngine,
) -> None:
    async with durable_engine.begin() as connection:
        _ = await install_schema(connection)
    crash_at("interrupted-after-mark", durable_engine.url, profiled=True)

    async with _reopened(durable_engine) as store:
        interrupted = (await store.read("parent")).parcel.receipt
        assert interrupted.state == Delivering(phase="executing")
        assert not interrupted.outcome_unknown and interrupted.attempts == {}

        assert await store.recover_interrupted({_SEND: True}) == ("parent",)
        recovered = (await store.read("parent")).parcel.receipt
        assert recovered.state == Delivering(phase="waiting")
        assert recovered.outcome_unknown
        # A crash during execution is not a recorded failure: the attempt count, route and backoff stay as they were.
        assert recovered.attempts == {} and recovered.route == ("send",) and recovered.last_failure is None
        room = await store.lane("room")
        assert room is not None and room.head == "parent"

        resumed = await store.begin_attempt("parent", now=_NOW)
        assert resumed is not None and resumed.receipt.outcome_unknown
        assert resumed.receipt.attempts == {} and resumed.waybill.generation == 0
        delivered = resumed.model_copy(update={"receipt": resumed.receipt.model_copy(update={"state": Delivered()})})
        assert await store.settle(Settlement(delivered)) == ParcelStatus(ReceiptStatus.DELIVERED)
        # A later success does not erase the fact that the outcome was once unknown.
        assert (await store.read("parent")).parcel.receipt.outcome_unknown


async def test_external_acceptance_before_a_crash_can_reenter_only_the_unsettled_generation(
    durable_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    accepted = tmp_path / "external-acceptances.tsv"
    parcel = Parcel.new(id="external", address=_SEND.address, kind=_SEND.kind, payload=str(accepted))
    async with durable_engine.begin() as conn:
        _ = await install_schema(conn)
    _ = await SQLiteStore(durable_engine, _RESOURCES).enqueue(parcel)
    await durable_engine.dispose()
    crash_at("station-after-send", durable_engine.url, profiled=True)
    assert accepted.read_text().splitlines() == ["external\t0"]

    unknown_at_call: list[bool] = []

    def send(current: Parcel) -> None:
        unknown_at_call.append(current.receipt.outcome_unknown)
        with accepted.open("a", encoding="utf-8") as out:
            print(current.id, current.waybill.generation, sep="\t", file=out, flush=True)
            os.fsync(out.fileno())

    def service(store: SQLiteStore) -> Courier:
        registry = Registry()
        registry.register("send", send, kind="post", channel="room", resource=lambda _: "room", side_effecting=True)
        return Courier(store, registry, logger=logger, automated=False)

    with anyio.fail_after(5):
        async with _reopened(durable_engine) as store, anyio.create_task_group() as host:
            interrupted = (await store.read(parcel.id)).parcel.receipt
            assert interrupted.state == Delivering(phase="executing") and not interrupted.outcome_unknown
            courier = service(store)
            await courier.start(host)
            recovered = (await store.read(parcel.id)).parcel.receipt
            assert recovered.state == Delivering() and recovered.outcome_unknown and recovered.attempts == {}
            settled = courier.subscribe_wakeup()
            assert await courier.dispatch_one()
            await settled()
            delivered = (await store.read(parcel.id)).parcel.receipt
            assert delivered.state == Delivered() and delivered.outcome_unknown and delivered.attempts == {"send": 1}
            await courier.close()
        async with _reopened(durable_engine) as store, anyio.create_task_group() as host:
            restarted = service(store)
            await restarted.start(host)
            assert not await restarted.dispatch_one()
            await restarted.close()
    assert unknown_at_call == [True]
    assert accepted.read_text().splitlines() == ["external\t0", "external\t0"]


async def test_a_kill_inside_the_recovery_transaction_leaves_the_execution_for_the_next_start(
    durable_engine: AsyncEngine,
) -> None:
    async with durable_engine.begin() as connection:
        _ = await install_schema(connection)
    crash_at("recover-before-commit", durable_engine.url, profiled=True)

    async with _reopened(durable_engine) as store:
        # Nothing is half recovered: the marker and the unknown outcome move together or not at all.
        interrupted = (await store.read("parent")).parcel.receipt
        assert interrupted.state == Delivering(phase="executing") and not interrupted.outcome_unknown
        room = await store.lane("room")
        assert room is not None and room.head == "parent"

        assert await store.recover_interrupted({_SEND: True}) == ("parent",)
        recovered = (await store.read("parent")).parcel.receipt
        assert recovered.state == Delivering(phase="waiting") and recovered.outcome_unknown


async def test_a_kill_after_the_recovery_commit_does_not_restore_the_execution_again(
    durable_engine: AsyncEngine,
) -> None:
    async with durable_engine.begin() as connection:
        _ = await install_schema(connection)
    crash_at("recover-after-commit", durable_engine.url, profiled=True)

    async with _reopened(durable_engine) as store:
        recovered = (await store.read("parent")).parcel.receipt
        assert recovered.state == Delivering(phase="waiting") and recovered.outcome_unknown
        # The second start finds nothing to clean up and the head is still there.
        assert await store.recover_interrupted({_SEND: True}) == ()
        room = await store.lane("room")
        assert room is not None and room.head == "parent"
        assert await store.waiting_heads() != ()


@pytest.mark.parametrize(
    ("parcel_minutes", "resource_minutes"),
    [
        pytest.param(10, 5, id="parcel-later"),
        pytest.param(5, 10, id="resource-later"),
        pytest.param(None, 10, id="resource-only"),
    ],
)
async def test_future_deadlines_and_resource_waits_still_fire_after_a_restart(
    durable_engine: AsyncEngine, parcel_minutes: int | None, resource_minutes: int
) -> None:
    async with durable_engine.begin() as connection:
        _ = await install_schema(connection)
    resource_until = _NOW + timedelta(minutes=resource_minutes)
    parcel_until = None if parcel_minutes is None else _NOW + timedelta(minutes=parcel_minutes)
    due = _NOW + timedelta(minutes=10)
    first = _parcel("first")
    second = _parcel("second", receipt=Receipt(state=Delivering(next_attempt_at=parcel_until)))
    third = _parcel("third")
    store = SQLiteStore(durable_engine, _RESOURCES)
    _ = await store.enqueue_many((first, second, third))
    begun = await store.begin_attempt(first.id, now=_NOW)
    assert begun is not None
    delivered = begun.model_copy(update={"receipt": begun.receipt.model_copy(update={"state": Delivered()})})
    assert await store.settle(Settlement(delivered, resource_available_at=resource_until)) == ParcelStatus(
        ReceiptStatus.DELIVERED
    )
    await durable_engine.dispose()

    engine = create_async_engine(durable_engine.url)
    apply_profile(engine)
    try:
        calls: list[str] = []
        registry = Registry()

        def send(parcel: Parcel) -> None:
            calls.append(parcel.id)

        registry.register("send", send, kind="post", channel="room", resource=lambda _: "room")
        clock = _Clock()
        store = SQLiteStore(engine, registry.resources)
        restarted = Courier(store, registry, logger=logger, now=clock, automated=False)
        with anyio.fail_after(4):
            async with anyio.create_task_group() as host:
                await restarted.start(host)
                assert (await store.read(second.id)).parcel.receipt.state == Delivering(next_attempt_at=parcel_until)
                lane = await store.lane("room")
                assert lane is not None and lane.resource_available_at == resource_until
                assert await restarted.next_due_at() == due
                clock.now = due - timedelta(microseconds=1)
                assert not await restarted.dispatch_one()
                clock.now = due
                settled = restarted.subscribe_wakeup()
                assert await restarted.dispatch_one()
                await settled()
                assert calls == ["second"]
                # Moving the head on does not clear the resource's own wait.
                lane = await store.lane("room")
                assert lane is not None and lane.head == "third" and lane.resource_available_at == resource_until
                host.cancel_scope.cancel()
    finally:
        await engine.dispose()


class _Clock:
    def __init__(self) -> None:
        self.now: datetime = _NOW

    def __call__(self) -> datetime:
        return self.now
