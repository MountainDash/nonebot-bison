from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import anyio
import pytest
from loguru import logger

from courier import Courier
from courier.di import DependencyDispatcher
from courier.parcel import Dead, Delivered, Delivering, ErrorKind, Failure, Parcel, Receipt
from courier.station import Registry, Route, StationFailure
from tests.stores import StoreFactory


@dataclass
class _Clock:
    now: datetime = datetime(2040, 1, 1, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


def _parcel(id_: str, receipt: Receipt | None = None) -> Parcel:
    return Parcel.new(id=id_, address="send", kind="post", payload=id_, receipt=receipt)


@asynccontextmanager
async def _running(service: Courier) -> AsyncGenerator[None]:
    with anyio.fail_after(4):
        async with anyio.create_task_group() as host:
            await service.start(host)
            yield
            host.cancel_scope.cancel()


async def _step(service: Courier) -> None:
    settled = service.subscribe_wakeup()
    assert await service.dispatch_one()
    await settled()


@pytest.mark.parametrize(("jitter_seconds", "draw"), [(0, 0.5), (4, 0.0), (4, 0.9999999)])
async def test_three_transient_calls_use_separate_parcel_and_resource_deadlines(
    factory: StoreFactory, jitter_seconds: int, draw: float
) -> None:
    clock = _Clock()
    calls: list[str] = []
    limits = iter((1, 90, 120))
    registry = Registry()

    @registry.register("send", kind="post", channel="dest", resource=lambda p: p.id.split(":")[0], side_effecting=True)
    def send(parcel: Parcel) -> None:
        calls.append(parcel.id)
        if parcel.id == "x:1":
            raise StationFailure(
                ErrorKind.TRANSIENT, outcome_unknown=False, retry_after=timedelta(seconds=next(limits))
            )

    store = factory(registry.resources)
    courier = Courier(
        store, registry, logger=logger, now=clock, automated=False, retry_jitter=timedelta(seconds=jitter_seconds)
    )
    first = _parcel("x:1", Receipt(attempts={"render": 3}))
    async with _running(courier):
        _ = await courier.post(first)
        _ = await courier.post(_parcel("x:2"))
        with patch("courier._delivery.random", return_value=draw):
            for call, (backoff, limit) in enumerate(((5, 1), (30, 90)), start=1):
                await _step(courier)
                receipt = (await store.read(first.id)).parcel.receipt
                parcel_due = clock.now + timedelta(seconds=backoff + jitter_seconds * draw)
                resource_due = clock.now + timedelta(seconds=limit)
                assert receipt.state == Delivering(next_attempt_at=parcel_due)
                assert receipt.attempts == {"render": 3, "send": call} and receipt.route == ("send",)
                assert not receipt.outcome_unknown and (await store.read(first.id)).parcel.waybill == first.waybill
                lane = await store.lane("x")
                due = max(parcel_due, resource_due)
                assert lane is not None and (lane.resource_available_at, lane.next_attempt_at) == (resource_due, due)
                clock.now = due - timedelta(microseconds=1)
                assert not await courier.dispatch_one()
                clock.now = due
            await _step(courier)
        letter = await store.dead_letter(first.id)
        assert letter is not None and letter.last_failure is not None
        assert (letter.attempt_count, letter.last_failure.kind, letter.route) == (3, ErrorKind.TRANSIENT, ("send",))
        due = clock.now + timedelta(seconds=120)
        lane = await store.lane("x")
        assert lane is not None and (lane.head, lane.attempt_count, lane.next_attempt_at) == ("x:2", 0, due)
        assert lane.resource_available_at == due
        _ = await courier.post(_parcel("y:1"))
        await _step(courier)
        assert not await courier.dispatch_one()
        clock.now = due
        await _step(courier)
    assert calls == [first.id, first.id, first.id, "y:1", "x:2"]


@pytest.mark.parametrize(
    "kind", [ErrorKind.PERMANENT, ErrorKind.CREDENTIAL, ErrorKind.ROUTING, ErrorKind.FANOUT_EXCEEDED]
)
async def test_declared_terminal_failure_ends_the_generation_after_one_call(
    factory: StoreFactory, kind: ErrorKind
) -> None:
    registry = Registry()
    secret = "private-provider-diagnostics"

    @registry.register("send", kind="post", channel="dest", resource=lambda _: "room", side_effecting=True)
    async def send() -> None:
        raise StationFailure(kind, outcome_unknown=False) from ValueError(secret)

    store = factory(registry.resources)
    courier = Courier(store, registry, logger=logger, now=_Clock(), automated=False)
    async with _running(courier):
        _ = await courier.post(_parcel("p"))
        await _step(courier)
        assert await courier.next_due_at() is None
    letter = await store.dead_letter("p")
    assert letter is not None and letter.stage == Route("send", "post") and letter.attempt_count == 1
    assert letter.last_failure is not None and letter.last_failure.kind == kind
    assert secret not in repr(letter) and not letter.outcome_unknown


@pytest.mark.parametrize("last_failure", [Failure(kind=ErrorKind.TRANSIENT, message="station timed out"), None])
async def test_already_exhausted_head_settles_without_touching_the_station_or_delaying_the_next_head(
    factory: StoreFactory,
    last_failure: Failure | None,
) -> None:
    calls: list[str] = []
    registry = Registry()

    @registry.register("send", kind="post", channel="dest", resource=lambda _: "room", min_interval=timedelta(hours=1))
    async def send(parcel: Parcel) -> None:
        calls.append(parcel.id)

    store = factory(registry.resources)
    clock = _Clock()
    courier = Courier(store, registry, logger=logger, now=clock, automated=False)
    async with _running(courier):
        _ = await courier.post(
            _parcel("full", Receipt(attempts={"send": 3}, last_failure=last_failure, outcome_unknown=True))
        )
        _ = await courier.post(_parcel("next"))
        await _step(courier)
        letter = await store.dead_letter("full")
        assert letter is not None and letter.attempt_count == 3 and letter.outcome_unknown
        assert letter.last_failure is not None
        if last_failure is not None:
            assert letter.last_failure == last_failure
        else:
            assert "budget exhausted" in letter.last_failure.message
        assert await courier.next_due_at() == clock.now
        await _step(courier)
    assert calls == ["next"]


async def test_timeout_during_dependency_preparation_leaves_the_attempt_unsettled(factory: StoreFactory) -> None:
    entered, factory_started = anyio.Event(), anyio.Event()
    di = DependencyDispatcher()

    @di.provider
    async def account() -> str:
        factory_started.set()
        await anyio.Event().wait()
        return "account"

    registry = Registry(di)

    @registry.register("send", kind="post", channel="room", resource=lambda _: "room", side_effecting=True)
    async def send(_account: str) -> None:
        entered.set()

    store = factory(registry.resources)
    courier = Courier(store, registry, logger=logger, now=_Clock(), delivery_timeout=0.05, automated=False)
    async with _running(courier):
        _ = await courier.post(_parcel("p"))
        await _step(courier)
        assert factory_started.is_set() and not entered.is_set() and not await courier.dispatch_one()
    receipt = (await store.read("p")).parcel.receipt
    assert receipt.state == Delivering(phase="executing") and receipt.attempts == {}
    assert not receipt.outcome_unknown and receipt.last_failure is None and await store.dead_letter("p") is None


async def test_bound_calls_track_entry_independently() -> None:
    entered, release = anyio.Event(), anyio.Event()
    di = DependencyDispatcher()

    @di.prepare
    async def target() -> None:
        entered.set()
        await release.wait()

    _ = di.freeze()
    first, second = await target.bind(), await target.bind()
    with anyio.fail_after(3):
        async with anyio.create_task_group() as group:
            _ = group.start_soon(first.invoke)
            await entered.wait()
            assert first.started and not second.started
            release.set()
        await second.invoke()
    assert second.started
    with pytest.raises(RuntimeError, match="already been invoked"):
        await first.invoke()


async def test_waiting_for_thread_capacity_does_not_start_a_sync_station(factory: StoreFactory) -> None:
    calls: list[str] = []
    registry = Registry()

    @registry.register("send", kind="post", channel="room", resource=lambda _: "room", side_effecting=True)
    def send(parcel: Parcel) -> None:
        calls.append(parcel.id)

    store = factory(registry.resources)
    courier = Courier(store, registry, logger=logger, automated=False, delivery_timeout=0.05)
    limiter = anyio.to_thread.current_default_thread_limiter()
    previous = limiter.total_tokens
    limiter.total_tokens = 1
    try:
        async with _running(courier), limiter:
            _ = await courier.post(_parcel("waiting"))
            await _step(courier)
    finally:
        limiter.total_tokens = previous
    receipt = (await store.read("waiting")).parcel.receipt
    assert not calls and receipt.state == Delivering(phase="executing")
    assert receipt.attempts == {} and not receipt.outcome_unknown


@pytest.mark.parametrize("side_effecting", [False, True])
async def test_disconnect_unknown_outcome_follows_station_declaration_through_a_successful_retry(
    factory: StoreFactory,
    side_effecting: bool,
) -> None:
    calls = 0
    clock = _Clock()
    registry = Registry()

    @registry.register("send", kind="post", channel="room", resource=lambda _: "room", side_effecting=side_effecting)
    async def send() -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ConnectionResetError("private upstream url")

    store = factory(registry.resources)
    courier = Courier(store, registry, logger=logger, now=clock, automated=False)
    async with _running(courier):
        _ = await courier.post(_parcel("p"))
        await _step(courier)
        first = (await store.read("p")).parcel.receipt
        assert first.outcome_unknown is side_effecting and first.state == Delivering(
            next_attempt_at=clock.now + timedelta(seconds=5)
        )
        clock.now += timedelta(seconds=5)
        await _step(courier)
    receipt = (await store.read("p")).parcel.receipt
    assert calls == 2 and receipt.state == Delivered() and receipt.outcome_unknown is side_effecting
    assert receipt.last_failure == first.last_failure and "private upstream url" not in repr(receipt)


@pytest.mark.parametrize("sent", [False, True], ids=["connection-pool", "awaiting-ack"])
async def test_translated_sdk_timeout_preserves_the_adapters_knowledge_of_the_send(
    factory: StoreFactory, sent: bool
) -> None:
    registry, clock = Registry(), _Clock()

    @registry.register("send", kind="post", channel="room", resource=lambda _: "room", side_effecting=True)
    async def send(parcel: Parcel) -> None:
        if parcel.receipt.attempts:
            raise StationFailure(ErrorKind.CREDENTIAL, outcome_unknown=False)
        raise StationFailure(ErrorKind.TRANSIENT, outcome_unknown=sent) from TimeoutError("private SDK details")

    store = factory(registry.resources)
    courier = Courier(store, registry, logger=logger, now=clock, automated=False)
    async with _running(courier):
        _ = await courier.post(_parcel("p"))
        await _step(courier)
        first = (await store.read("p")).parcel.receipt
        assert first.outcome_unknown is sent and first.state == Delivering(
            next_attempt_at=clock.now + timedelta(seconds=5)
        )
        clock.now += timedelta(seconds=5)
        await _step(courier)
    letter = await store.dead_letter("p")
    assert letter is not None and letter.outcome_unknown is sent and letter.attempt_count == 2
    assert letter.last_failure is not None and letter.last_failure.kind is ErrorKind.CREDENTIAL
    assert "private SDK details" not in repr(first) and "private SDK details" not in repr(letter)


async def test_persisted_unregistered_route_dies_without_a_phantom_invocation(factory: StoreFactory) -> None:
    store = factory({Route("send", "post"): lambda _: "room"})
    courier = Courier(store, Registry(), logger=logger, automated=False)
    parcel = _parcel("no-station")
    async with _running(courier):
        _ = await courier.post(parcel)
        await _step(courier)
    row = await store.read(parcel.id)
    letter = await store.dead_letter(parcel.id)
    assert isinstance(row.parcel.receipt.state, Dead) and row.parcel.receipt.attempts == {}
    assert letter is not None and letter.last_failure is not None and letter.last_failure.kind is ErrorKind.ROUTING


def test_retry_configuration_rejects_negative_delays_and_retry_after_on_a_final_failure(factory: StoreFactory) -> None:
    with pytest.raises(ValueError, match="retry_after"):
        _ = StationFailure(ErrorKind.TRANSIENT, outcome_unknown=False, retry_after=timedelta(seconds=-1))
    with pytest.raises(ValueError, match="retry_after"):
        _ = StationFailure(ErrorKind.CREDENTIAL, outcome_unknown=False, retry_after=timedelta(seconds=1))
    with pytest.raises(ValueError, match="retry_jitter"):
        _ = Courier(factory({}), Registry(), logger=logger, retry_jitter=timedelta(seconds=-1))
