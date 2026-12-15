import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Iterator, Mapping
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated
from unittest.mock import patch

import anyio
import pytest
from anyio.abc import TaskGroup
from loguru import logger
from sqlalchemy.ext.asyncio import AsyncConnection

from courier import Courier
from courier.di import BoundCall, DependencyValidationError, FromPayload, MetaKey, PreparedCall
from courier.parcel import Dead, Delivered, Delivering, ErrorKind, Parcel, Receipt, ReceiptStatus
from courier.station import Registry, Route
from courier.store import ParcelConflictError, ParcelStatus, Settlement
from tests.stores import StoreFactory, eventually


@dataclass
class _Clock:
    now: datetime = datetime(2040, 1, 1, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


def _parcel(id_: str, *, address: str = "send", receipt: Receipt | None = None) -> Parcel:
    return Parcel.new(id=id_, address=address, kind="post", payload=id_, receipt=receipt)


@asynccontextmanager
async def _host() -> AsyncGenerator[TaskGroup]:
    body_finished = False
    with anyio.fail_after(5):
        async with anyio.create_task_group() as host:
            try:
                yield host
                body_finished = True
            finally:
                host.cancel_scope.cancel()
    assert body_finished, "runtime cancelled its host before the test finished"


async def test_a_relay_cannot_block_its_lane_by_copying_the_execution_marker(factory: StoreFactory) -> None:
    registry = Registry()
    calls: list[str] = []

    @registry.register("relay", kind="post", channel="room", resource=lambda _: "room")
    async def relay(parent: Parcel) -> Parcel:
        return _parcel("child", receipt=parent.receipt)

    @registry.register("send", kind="post", channel="room", resource=lambda _: "room", side_effecting=True)
    async def send(parcel: Parcel) -> None:
        calls.append(parcel.id)

    store = factory(registry.resources)
    courier = Courier(store, registry, logger=logger, automated=False)
    async with _host() as host:
        await courier.start(host)
        _ = await courier.post(_parcel("parent", address="relay"))
        settled = courier.subscribe_wakeup()
        assert await courier.dispatch_one()
        await settled()
        assert await store.parcel_status(["parent", "child"]) == {
            "parent": ParcelStatus(ReceiptStatus.DEAD),
            "child": None,
        }
        _ = await courier.post(_parcel("next"))
        settled = courier.subscribe_wakeup()
        assert await courier.dispatch_one()
        await settled()
        await courier.close()
    assert calls == ["next"]
    assert (await store.read("next")).parcel.receipt.state == Delivered()
    assert await store.recover_interrupted({Route("send", "post"): True}) == ()


async def test_start_freezes_registration_and_waits_for_recovery_before_entering_a_station(
    factory: StoreFactory,
) -> None:
    recovering, commit, ready, both_visited = (anyio.Event() for _ in range(4))
    observations: dict[str, tuple[Receipt, Receipt]] = {}

    async def delivered() -> bool:
        statuses = await store.parcel_status([interrupted.id, waiting.id])
        return all(status is not None and status.status is ReceiptStatus.DELIVERED for status in statuses.values())

    async def send(parcel: Parcel, label: Annotated[str, FromPayload()]) -> None:
        persisted = await store.read(parcel.id)
        observations[label] = (parcel.receipt, persisted.parcel.receipt)
        if len(observations) == 2:
            both_visited.set()

    registry = Registry()
    registry.register("send", send, kind="post", channel="endpoint", resource=lambda p: p.id, side_effecting=True)
    store = factory(registry.resources)
    recover_interrupted = store.recover_interrupted

    async def gated_recovery(side_effecting_by_route: Mapping[Route, bool]) -> tuple[str, ...]:
        recovering.set()
        await commit.wait()
        return await recover_interrupted(side_effecting_by_route)

    courier = Courier(store, registry, logger=logger, now=_Clock(), delivery_timeout=2)
    interrupted = _parcel("interrupted", receipt=Receipt(state=Delivering(phase="executing")))
    waiting = _parcel("waiting")
    _ = await store.enqueue(interrupted)
    _ = await store.enqueue(waiting)

    async def start(host: TaskGroup) -> None:
        await courier.start(host)
        ready.set()

    with patch.object(store, "recover_interrupted", gated_recovery):
        async with _host() as host:
            _ = host.start_soon(start, host)
            await recovering.wait()
            await anyio.wait_all_tasks_blocked()
            assert not ready.is_set() and not observations
            with pytest.raises(RuntimeError):
                registry.register("late", send, kind="post", channel="other", resource=lambda _: "other")
            commit.set()
            await ready.wait()
            await both_visited.wait()
            await eventually(delivered)
            for parcel, unknown in ((interrupted, True), (waiting, False)):
                received, persisted = observations[parcel.id]
                assert received == persisted and received.outcome_unknown is unknown
                assert isinstance(persisted.state, Delivering) and persisted.state.phase == "executing"
                final = (await store.read(parcel.id)).parcel.receipt
                assert isinstance(final.state, Delivered) and final.outcome_unknown is unknown


async def test_start_reports_both_resource_profile_conflicts_and_missing_station_services(
    factory: StoreFactory,
) -> None:
    registry = Registry()

    def first(_needed: str) -> None:
        return None

    registry.register("one", first, kind="post", channel="room", resource=lambda _: "room")
    registry.register(
        "two", first, kind="post", channel="room", resource=lambda _: "room", min_interval=timedelta(seconds=1)
    )
    store = factory(registry.resources)
    parcel = _parcel("untouched", address="one", receipt=Receipt(state=Delivering(phase="executing")))
    _ = await store.enqueue(parcel)
    async with _host() as host:
        with pytest.raises(ExceptionGroup) as caught:
            await Courier(store, registry, logger=logger).start(host)
        assert caught.value.subgroup(ValueError) is not None
        assert caught.value.subgroup(DependencyValidationError) is not None
        assert (await store.read(parcel.id)).parcel == parcel


async def test_recovery_failure_reaches_start_without_leaving_work_in_the_host(factory: StoreFactory) -> None:
    refused = OSError("recovery failed")
    called = anyio.Event()

    async def failed_recovery(side_effecting_by_route: Mapping[Route, bool]) -> tuple[str, ...]:
        assert Route("send", "post") in side_effecting_by_route
        raise refused

    async def station() -> None:
        called.set()

    registry = Registry()
    registry.register("send", station, kind="post", channel="room", resource=lambda _: "room")
    store = factory(registry.resources)
    _ = await store.enqueue(_parcel("waiting"))
    courier = Courier(store, registry, logger=logger, now=_Clock(), delivery_timeout=2)

    with patch.object(store, "recover_interrupted", failed_recovery):
        async with _host() as host:
            before = {t.id for t in anyio.get_running_tasks()}
            with pytest.raises(OSError) as caught:
                await courier.start(host)
            assert caught.value is refused
            await anyio.wait_all_tasks_blocked()
            assert not called.is_set()
            assert {t.id for t in anyio.get_running_tasks()} <= before


async def test_uncommitted_execution_marker_does_not_invoke_the_station(factory: StoreFactory) -> None:
    writing, finish_write, called = (anyio.Event() for _ in range(3))
    refused = OSError("marker failed")

    async def station() -> None:
        called.set()

    registry = Registry()
    registry.register("send", station, kind="post", channel="room", resource=lambda _: "room")
    store = factory(registry.resources)
    begin_attempt = store.begin_attempt

    async def failed_marker(parcel_id: str, *, now: datetime) -> Parcel | None:
        if writing.is_set():
            return await begin_attempt(parcel_id, now=now)
        writing.set()
        await finish_write.wait()
        raise refused

    courier = Courier(store, registry, logger=logger, now=_Clock(), delivery_timeout=2)
    parcel = _parcel("unchanged")
    with patch.object(store, "begin_attempt", failed_marker):
        async with _host() as host:
            await courier.start(host)
            _ = await courier.post(parcel)
            await writing.wait()
            assert not called.is_set()
            finish_write.set()
            await anyio.wait_all_tasks_blocked()
            assert not called.is_set() and (await store.read(parcel.id)).parcel == parcel


async def test_due_lane_takes_its_turn_while_another_lane_has_more_ready_heads(factory: StoreFactory) -> None:
    started, release, finished = (anyio.Event() for _ in range(3))
    calls: list[str] = []

    async def station(parcel: Parcel) -> None:
        calls.append(parcel.id)
        if len(calls) == 1:
            started.set()
            await release.wait()
        if len(calls) == 4:
            finished.set()

    registry = Registry()
    registry.register("send", station, kind="post", channel="endpoint", resource=lambda p: p.id[0])
    store = factory(registry.resources)
    for id_ in ("A1", "A2", "B1", "B2"):
        _ = await store.enqueue(_parcel(id_))
    courier = Courier(store, registry, logger=logger, now=_Clock(), delivery_timeout=2)
    async with _host() as host:
        await courier.start(host)
        await started.wait()
        await anyio.wait_all_tasks_blocked()
        assert len(calls) == 1
        release.set()
        await finished.wait()
        assert calls in (["A1", "B1", "A2", "B2"], ["B1", "A1", "B2", "A2"])


async def test_resource_pacing_uses_the_injected_clock_across_heads(factory: StoreFactory) -> None:
    clock = _Clock()
    interval = timedelta(hours=1)
    calls: list[str] = []
    first, second = anyio.Event(), anyio.Event()

    async def station(parcel: Parcel) -> None:
        calls.append(parcel.id)
        (first if parcel.id == "first" else second).set()

    registry = Registry()
    registry.register("send", station, kind="post", channel="room", resource=lambda _: "room", min_interval=interval)
    store = factory(registry.resources)
    for id_ in ("first", "second"):
        _ = await store.enqueue(_parcel(id_))
    courier = Courier(store, registry, logger=logger, now=clock, delivery_timeout=2)
    async with _host() as host:
        settled = courier.subscribe_wakeup()
        await courier.start(host)
        await first.wait()
        await settled()
        lane = await store.lane("room")
        assert lane is not None and lane.head == "second"
        due = clock.now + interval
        assert lane.resource_available_at == due
        clock.now = due - timedelta(seconds=1)
        courier.wake()
        await anyio.wait_all_tasks_blocked()
        assert calls == ["first"]
        clock.now = due
        courier.wake()
        await second.wait()
        assert calls == ["first", "second"]


async def test_autonomous_scheduler_wakes_at_a_future_deadline_without_another_post(factory: StoreFactory) -> None:
    arrived = anyio.Event()

    async def station() -> None:
        arrived.set()

    routes = Registry()
    routes.register("send", station, kind="post", channel="room", resource=lambda _: "room")
    courier = Courier(factory(routes.resources), routes, logger=logger)
    async with _host() as host:
        await courier.start(host)
        deadline = datetime.now(UTC) + timedelta(milliseconds=50)
        _ = await courier.post(_parcel("timer", receipt=Receipt(state=Delivering(next_attempt_at=deadline))))
        await arrived.wait()
        assert datetime.now(UTC) >= deadline


async def test_timeout_joins_child_cleanup_before_next_lane_and_keeps_host_sibling_alive(factory: StoreFactory) -> None:
    entered, cleaning, release, exited, next_calls = (anyio.Event() for _ in range(5))
    host_proceed, host_ok = anyio.Event(), anyio.Event()
    observed: list[tuple[bool, bool]] = []

    async def unrelated() -> None:
        await host_proceed.wait()
        host_ok.set()

    async def child() -> None:
        entered.set()
        try:
            await anyio.sleep_forever()
        finally:
            # Simulate cleanup that cannot finish until an external resource acknowledges release.
            with anyio.CancelScope(shield=True):
                cleaning.set()
                await release.wait()
                exited.set()

    async def slow() -> None:
        async with anyio.create_task_group() as children:
            _ = children.start_soon(child)

    async def fast() -> None:
        observed.append((exited.is_set(), (await store.read("X")).parcel.receipt.outcome_unknown))
        next_calls.set()

    registry = Registry()
    registry.register("send", slow, kind="post", channel="x", resource=lambda _: "x", side_effecting=True)
    registry.register("next", fast, kind="post", channel="y", resource=lambda _: "y")
    store = factory(registry.resources)
    courier = Courier(store, registry, logger=logger, now=_Clock(), delivery_timeout=0.1)
    async with _host() as host:
        _ = host.start_soon(unrelated)
        await courier.start(host)
        try:
            _ = await courier.post(_parcel("X"))
            await entered.wait()
            _ = await courier.post(_parcel("Y", address="next"))
            await cleaning.wait()
            await anyio.wait_all_tasks_blocked()
            assert not next_calls.is_set()
            host_proceed.set()
            await host_ok.wait()
        finally:
            release.set()
        await next_calls.wait()
        assert observed == [(True, True)]


async def test_host_driven_step_only_wakes_on_commit_and_does_not_wait_for_the_station(factory: StoreFactory) -> None:
    clock = _Clock()
    entered, release = anyio.Event(), anyio.Event()
    consumed: list[str] = []

    async def relay() -> Iterator[Parcel]:
        entered.set()
        await release.wait()
        return (_parcel(id_, address="next") for id_ in ("a", "b"))

    def accept(label: Annotated[str, FromPayload()]) -> None:
        consumed.append(label)

    routes = Registry()
    store = factory(routes.resources)
    routes.register("send", relay, channel="from", kind="post", resource=lambda _: "source")
    routes.register("next", accept, channel="to", kind="post", resource=lambda _: "sink")
    courier = Courier(store, routes, logger=logger, now=clock, automated=False)
    parent = _parcel("parent")
    async with _host() as host:
        await courier.start(host)
        assert await courier.next_due_at() is None
        changed = courier.subscribe_wakeup()
        _ = await courier.post(parent)
        await changed()
        assert await courier.next_due_at() == clock.now
        unchanged, notified = courier.subscribe_wakeup(), anyio.Event()

        async def observe() -> None:
            await unchanged()
            notified.set()

        _ = host.start_soon(observe)
        with pytest.raises(ParcelConflictError):
            _ = await courier.post(Parcel.new(id=parent.id, address="send", kind="post", payload="different"))
        await anyio.wait_all_tasks_blocked()
        assert not notified.is_set()
        assert not entered.is_set()  # No autonomous scheduler in this mode.
        assert await courier.dispatch_one()
        assert not await courier.dispatch_one()
        await entered.wait()
        finished = courier.subscribe_wakeup()
        release.set()
        await finished()
        for _ in range(2):
            done = courier.subscribe_wakeup()
            assert await courier.dispatch_one()
            await done()
        assert consumed == ["a", "b"] and await courier.next_due_at() is None


@pytest.mark.parametrize("main_fails", [False, True], ids=["handoff", "interrupted"])
async def test_decorated_relay_can_branch_while_processing_without_publishing_early(
    factory: StoreFactory, main_fails: bool
) -> None:
    registry = Registry()
    register = registry.register
    store = factory(registry.resources)
    yielded, resume = anyio.Event(), anyio.Event()
    received: dict[str, str] = {}

    payload, room_key = FromPayload(), MetaKey("room")

    @register("relay", kind="post", channel="input", resource=lambda _: "source")
    async def relay(parent: Parcel, text: str = payload, room: str = room_key) -> AsyncIterator[Parcel]:
        def child(destination: str, body: str) -> Parcel:
            return Parcel.new(
                id=f"{parent.id}:{destination}",
                address=destination,
                kind="post",
                payload=body,
                parent_id=parent.id,
                root_id=parent.waybill.root_id,
            )

        yield child("archive", text)
        yielded.set()
        await resume.wait()
        if main_fails:
            raise ConnectionError("main line interrupted")
        yield child("send", f"{room}:{text}")

    @register("archive", kind="post", channel="archive", resource=lambda _: "archive")
    def accept(parcel: Parcel, text: str = payload) -> None:
        received[parcel.waybill.address] = text

    registry.register("send", accept, kind="post", channel="send", resource=lambda _: "send")
    courier = Courier(store, registry, logger=logger, now=_Clock(), automated=False)
    parent = Parcel.new(id="p", address="relay", kind="post", payload="news", metadata={"room": "A"})
    children = ["p:archive", "p:send"]
    async with _host() as host:
        await courier.start(host)
        _ = await courier.post(parent)
        settled = courier.subscribe_wakeup()
        assert await courier.dispatch_one()
        try:
            await yielded.wait()
            assert await store.parcel_status(children) == dict.fromkeys(children)
        finally:
            resume.set()
        await settled()
        if main_fails:
            assert await store.parcel_status(children) == dict.fromkeys(children)
            state = (await store.read(parent.id)).parcel.receipt.state
            assert isinstance(state, Delivering) and state.phase == "waiting"
            assert not received
        else:
            assert isinstance((await store.read(parent.id)).parcel.receipt.state, Delivered)
            waiting = ParcelStatus(ReceiptStatus.DELIVERING)
            assert await store.parcel_status(children) == dict.fromkeys(children, waiting)
            for _ in children:
                delivered = courier.subscribe_wakeup()
                assert await courier.dispatch_one()
                await delivered()
            assert received == {"archive": "news", "send": "A:news"}


async def test_uncommitted_settlement_is_retried_without_another_side_effect_or_blocking_other_lanes(
    factory: StoreFactory,
) -> None:
    clock = _Clock()
    refused = anyio.Event()
    calls: list[str] = []
    child = _parcel("child", address="next")

    async def station(parcel: Parcel) -> Parcel | None:
        calls.append(parcel.id)
        return child if parcel.id == "X" else None

    routes = Registry()
    routes.register("send", station, kind="post", channel="dest", resource=lambda p: p.id, side_effecting=True)
    routes.register("next", station, kind="post", channel="dest", resource=lambda p: p.id)
    store = factory(routes.resources)
    settle = store.settle

    async def fail_one_settle(
        settlement: Settlement[Parcel], *, connection: AsyncConnection | None = None
    ) -> ParcelStatus:
        if settlement.parcel.id == "X" and not refused.is_set():
            refused.set()
            raise OSError("storage unavailable")
        return await settle(settlement, connection=connection)

    courier = Courier(store, routes, logger=logger, now=clock, automated=False)
    async with _host() as host:
        with patch.object(store, "settle", fail_one_settle):
            await courier.start(host)
            _ = await courier.post(_parcel("X"))
            failed = courier.subscribe_wakeup()
            assert await courier.dispatch_one()
            await failed()
            assert refused.is_set() and (await store.read("X")).parcel.receipt.state == Delivering(phase="executing")
            child.metadata["changed-after-return"] = True
            retry_at = await courier.next_due_at()
            assert retry_at is not None and retry_at > clock.now and not await courier.dispatch_one()
            _ = await courier.post(_parcel("Y"))
            done = courier.subscribe_wakeup()
            assert await courier.dispatch_one()
            await done()
            assert (await store.read("Y")).parcel.receipt.state == Delivered()
            clock.now = retry_at
            done = courier.subscribe_wakeup()
            assert await courier.dispatch_one()
            await done()
        assert calls == ["X", "Y"] and (await store.read("X")).parcel.receipt.state == Delivered()
        assert (await store.read(child.id)).parcel.metadata == {}


@pytest.mark.parametrize("missing_delivery", [False, True])
async def test_persisted_bad_input_and_missing_invocation_context_settle_differently(
    factory: StoreFactory, missing_delivery: bool
) -> None:
    entered = anyio.Event()

    async def send(_label: Annotated[str, MetaKey("label")]) -> None:
        entered.set()

    routes = Registry()
    routes.register("send", send, channel="room", kind="post", resource=lambda _: "room")
    store = factory(routes.resources)
    courier = Courier(store, routes, logger=logger, automated=False)
    parcel = _parcel("p")
    if missing_delivery:
        parcel.metadata["label"] = "valid"
    async with _host() as host:
        await courier.start(host)
        _ = await courier.post(parcel)
        done = courier.subscribe_wakeup()
        original = PreparedCall[None].bind

        async def omit_parcel(prepared: PreparedCall[None], _delivery: Parcel) -> BoundCall[None]:
            return await original(prepared)

        with patch.object(PreparedCall, "bind", omit_parcel) if missing_delivery else nullcontext():
            assert await courier.dispatch_one()
            await done()
        receipt = (await store.read(parcel.id)).parcel.receipt
        assert not entered.is_set()
        if missing_delivery:
            lane = await store.lane("room")
            assert lane is not None and lane.head == parcel.id
            assert receipt.state == Delivering(phase="executing") and receipt.attempts == {}
            assert await store.dead_letter(parcel.id) is None
        else:
            assert isinstance(receipt.state, Dead) and receipt.attempts == {}
            assert receipt.last_failure is not None and receipt.last_failure.kind is ErrorKind.PERMANENT


async def test_cancelled_station_future_backs_off_but_host_cancellation_leaves_an_interrupted_execution(
    factory: StoreFactory,
) -> None:
    clock, in_flight = _Clock(), anyio.Event()
    calls: list[str] = []

    async def station(parcel: Parcel) -> None:
        calls.append(parcel.id)
        if parcel.id == "X":
            reply: asyncio.Future[None] = asyncio.get_running_loop().create_future()
            _ = reply.cancel()
            await reply
        elif parcel.id == "stop":
            in_flight.set()
            await anyio.sleep_forever()

    routes = Registry()
    routes.register("send", station, channel="destination", resource=lambda p: p.id, kind="post", side_effecting=True)
    store = factory(routes.resources)
    courier = Courier(store, routes, logger=logger, now=clock, automated=False)
    async with _host() as host:
        await courier.start(host)
        _ = await courier.post(_parcel("X"))
        for i in range(2):
            done = courier.subscribe_wakeup()
            assert await courier.dispatch_one()
            await done()
            retry = (await store.read("X")).parcel.receipt
            assert isinstance(retry.state, Delivering) and retry.outcome_unknown
            deadline = retry.state.next_attempt_at
            assert deadline is not None and deadline > clock.now
            y = _parcel(f"Y{i}")
            _ = await courier.post(y)
            done = courier.subscribe_wakeup()
            assert await courier.dispatch_one()
            await done()
            assert (await store.read(y.id)).parcel.receipt.state == Delivered()
            if i == 0:
                clock.now = deadline
        assert calls == ["X", "Y0", "X", "Y1"]
        _ = await courier.post(_parcel("stop"))
        assert await courier.dispatch_one()
        await in_flight.wait()
    interrupted = (await store.read("stop")).parcel.receipt
    assert interrupted.state == Delivering(phase="executing") and interrupted.attempts == {}
