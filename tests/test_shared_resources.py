"""保序范围与共享资源彼此独立。"""

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import anyio
import pytest
from loguru import logger
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from courier import Courier
from courier.parcel import Dead, Delivered, Delivering, Parcel, Receipt
from courier.presets.sqlite_store import SQLiteStore
from courier.presets.sqlite_store.schema import install_schema
from courier.station import Registry, Route, Selectors, StationFailure, Transient
from courier.store import EnqueueOutcome, ParcelStatus, Settlement, StoreError
from tests.stores import StoreFactory

_START = datetime(2030, 1, 1, tzinfo=UTC)
_DELAY = timedelta(seconds=10)


def _item(name: str, resource: str = "C") -> Parcel:
    return Parcel.new(id=name, address="fetch", kind="poll", payload=name, metadata={"resource": resource})


def _registry() -> Registry:
    registry = Registry()

    @registry.register(
        "fetch", kind="poll", channel="host", resource=lambda p: str(p.metadata["resource"]), order_by=lambda p: p.id[0]
    )
    async def fetch() -> None:
        pass

    return registry


def _done(parcel: Parcel) -> Parcel:
    return parcel.model_copy(update={"receipt": parcel.receipt.model_copy(update={"state": Delivered()})})


async def _step(courier: Courier) -> None:
    finished = courier.subscribe_wakeup()
    assert await courier.dispatch_one()
    await finished()


@pytest.mark.parametrize("cooled", [False, True], ids=["only-U1", "shared-credential"])
async def test_poll_retry_keeps_the_original_identity_and_only_a_shared_limit_delays_u2(
    factory: StoreFactory, cooled: bool
) -> None:
    registry, now = Registry(), _START
    calls: list[str] = []

    @registry.register("fetch", kind="poll", channel="host", resource=lambda _: "C", order_by=lambda p: p.id)
    async def fetch(parcel: Parcel) -> None:
        calls.append(parcel.id)
        if len(calls) == 1:
            raise StationFailure(
                Transient(parcel_retry_after=_DELAY, resource_retry_after=_DELAY if cooled else None),
                outcome_unknown=False,
            )

    store = factory(registry.resources)
    courier = Courier(store, registry, logger=logger, now=lambda: now, automated=False)
    p0 = _item("U1")
    async with anyio.create_task_group() as host:
        await courier.start(host)
        _ = await courier.post(p0)
        await _step(courier)
        now += timedelta(seconds=5)
        _ = await courier.post(_item("U2"))
        if cooled:
            assert not await courier.dispatch_one()
            assert await store.begin_attempt("U2", now=now) is None
        else:
            await _step(courier)
            assert calls == ["U1", "U2"]
        assert await courier.next_due_at() == _START + _DELAY
        now = _START + _DELAY
        if cooled:
            await _step(courier)
        await _step(courier)
        await courier.close()
    assert calls == ["U1", "U2", "U1"]
    result = (await store.read("U1")).parcel
    assert result.waybill == p0.waybill and result.receipt.attempts == {"fetch": 2}
    assert result.receipt.state == Delivered()


async def test_same_chat_keeps_each_sources_order_while_a_different_source_can_send(factory: StoreFactory) -> None:
    now, registry = _START, Registry()
    calls: list[str] = []

    @registry.register(
        "send", kind="post", channel="room", resource=lambda _: "group", order_by=lambda p: f"{p.id[0]}:sub:v1"
    )
    async def send(parcel: Parcel) -> None:
        calls.append(parcel.id)
        if len(calls) == 1:
            raise StationFailure(Transient(), outcome_unknown=False)

    store = factory(registry.resources)
    courier = Courier(store, registry, logger=logger, now=lambda: now, automated=False)
    async with anyio.create_task_group() as host:
        await courier.start(host)
        _ = await courier.post_many(
            tuple(Parcel.new(id=name, address="send", kind="post", payload=name) for name in ("A1", "A2", "B1"))
        )
        await _step(courier)
        await _step(courier)
        assert not await courier.dispatch_one()
        assert await store.begin_attempt("A2", now=now) is None
        now += timedelta(seconds=5)
        await _step(courier)
        await _step(courier)
        await courier.close()
    assert calls == ["A1", "B1", "A1", "A2"]


async def test_next_head_uses_its_own_frozen_resource_and_rechecks_shared_deadlines(factory: StoreFactory) -> None:
    store = factory(_registry().resources)
    a, next_a, b = _item("A1"), _item("A2", "rotated"), _item("B1")
    _ = await store.enqueue_many((a, next_a, b))
    assert {head.lane for head in await store.waiting_heads()} == {"A", "B"}
    with pytest.raises(StoreError, match="current lane head"):
        _ = await store.settle(Settlement(_done(next_a)))
    _ = await store.settle(Settlement(_done(a), resource_available_at=_START + _DELAY))
    assert await store.begin_attempt(b.id, now=_START) is None
    assert await store.begin_attempt(next_a.id, now=_START) is not None
    assert await store.enqueue(_item("B1", "changed")) is EnqueueOutcome.ALREADY_EXISTS
    assert (await store.read(b.id)).resource == "C"
    assert (await store.read(next_a.id)).lane == "A"
    await store.set_held(b.id, held=True)
    await store.set_held(b.id, held=False)
    assert await store.begin_attempt(b.id, now=_START) is None
    assert await store.begin_attempt(b.id, now=_START + _DELAY) is not None


@pytest.mark.parametrize("cooled", [False, True])
async def test_pending_settlement_is_lane_local_but_its_known_cooldown_is_shared(
    factory: StoreFactory, cooled: bool
) -> None:
    now, registry = _START, Registry()
    calls: list[str] = []

    @registry.register("fetch", kind="poll", channel="host", order_by=lambda p: p.id, resource=lambda _: "C")
    async def fetch(parcel: Parcel) -> None:
        calls.append(parcel.id)
        if cooled and parcel.id == "A":
            raise StationFailure(Transient(resource_retry_after=_DELAY), outcome_unknown=False)

    store = factory(registry.resources)
    courier = Courier(store, registry, logger=logger, now=lambda: now, automated=False)
    settle = store.settle
    attempts: list[str] = []

    async def fail_first(write: Settlement[Parcel], *, connection: AsyncConnection | None = None) -> ParcelStatus:
        attempts.append(write.parcel.id)
        if len(attempts) == 1:
            raise OSError("write failed")
        return await settle(write, connection=connection)

    with patch.object(store, "settle", fail_first):
        async with anyio.create_task_group() as host:
            await courier.start(host)
            _ = await courier.post_many((_item("A"), _item("B")))
            await _step(courier)
            if cooled:
                assert not await courier.dispatch_one()
            else:
                await _step(courier)
                assert calls == ["A", "B"]
            now += timedelta(seconds=1)
            await _step(courier)
            if cooled:
                assert await courier.next_due_at() == _START + _DELAY
                assert not await courier.dispatch_one()
                now = _START + _DELAY
                await _step(courier)
            await courier.close()
    assert calls == ["A", "B"]
    assert attempts == (["A", "A", "B"] if cooled else ["A", "B", "A"])


async def test_handoff_and_redelivery_select_keys_once_per_new_parcel(factory: StoreFactory) -> None:
    route = Route("send", "post")
    selections: list[str] = []

    def order_by(parcel: Parcel) -> str:
        selections.append(parcel.id)
        return str(parcel.metadata["source"])

    store = factory(
        {
            Route("fetch", "poll"): lambda _: "upstream",
            route: Selectors(lambda p: str(p.metadata["room"]), order_by),
        }
    )
    parent = _item("poll")
    _ = await store.enqueue(parent)
    child = parent.derive(
        address="send", kind="post", variant="a", payload="post", metadata={"source": "A", "room": "G"}
    )
    _ = await store.settle(Settlement(_done(parent), (child,)))
    assert await store.enqueue(child) is EnqueueOutcome.ALREADY_EXISTS
    row = await store.read(child.id)
    assert (row.lane, row.resource) == ("A", "G")
    _ = await store.settle(Settlement(row.parcel.model_copy(update={"receipt": Receipt(state=Dead())})))
    for _ in range(2):
        successor = await store.requeue(
            child.id,
            new_id="again",
            requeue_from="send",
            route=route,
            payload="post",
            metadata={"source": "B", "room": "H"},
            now=_START,
        )
        assert successor.waybill.generation == 1
    assert selections == [child.id, "again"]
    successor_row = await store.read("again")
    assert (successor_row.lane, successor_row.resource) == ("B", "H")
    assert (await store.read(child.id)).lane == "A"


async def test_invalid_order_key_rejects_the_whole_admission(factory: StoreFactory) -> None:
    store = factory({Route("fetch", "poll"): Selectors(lambda _: "C", lambda p: "" if p.id == "bad" else "A")})
    with pytest.raises(ValueError, match="order_by"):
        _ = await store.enqueue_many((_item("ok"), _item("bad")))
    assert await store.waiting_heads() == ()
    assert await store.parcel_status(["ok", "bad"]) == {"ok": None, "bad": None}


async def test_empty_lane_cooldown_survives_restart_and_blocks_another_lane(sql_engine: AsyncEngine) -> None:
    async with sql_engine.begin() as conn:
        _ = await install_schema(conn)
    registry = _registry()
    store = SQLiteStore(sql_engine, registry.resources)
    first = _item("A1")
    _ = await store.enqueue(first)
    _ = await store.settle(Settlement(_done(first), resource_available_at=_START + _DELAY))
    await sql_engine.dispose()
    reopened = SQLiteStore(sql_engine, registry.resources)
    _ = await reopened.enqueue(_item("B1"))
    assert await reopened.begin_attempt("B1", now=_START) is None
    begun = await reopened.begin_attempt("B1", now=_START + _DELAY)
    assert begun is not None and begun.receipt.state == Delivering(phase="executing")
    assert await reopened.recover_interrupted({Route("fetch", "poll"): False}) == ("B1",)
    assert (await reopened.waiting_heads())[0].lane == "B"
