import threading
from collections.abc import Mapping
from unittest.mock import patch

import anyio
import pytest
from loguru import logger

from courier import Courier
from courier.parcel import Delivered, Delivering, Parcel
from courier.station import Registry, Route
from tests.stores import StoreFactory


def _parcel(id_: str) -> Parcel:
    return Parcel.new(id=id_, address="send", kind="post", payload=id_)


@pytest.mark.parametrize("automated", [True, False])
async def test_close_drains_current_delivery_rejects_intake_and_preserves_host(
    factory: StoreFactory, automated: bool
) -> None:
    entered, finish = anyio.Event(), anyio.Event()
    calls: list[str] = []
    routes = Registry()

    @routes.register("send", channel="room", kind="post", resource=lambda _: "room")
    async def send(p: Parcel) -> None:
        calls.append(p.id)
        entered.set()
        await finish.wait()

    store = factory(routes.resources)
    service = Courier(store, routes, logger=logger, automated=automated)
    closed: list[bool] = []

    async def close() -> None:
        await service.close()
        closed.append(True)

    with anyio.fail_after(4):
        async with anyio.create_task_group() as host:
            await service.start(host)
            _ = await service.post_many((_parcel("first"), _parcel("next")))
            if not automated:
                assert await service.dispatch_one()
            await entered.wait()
            closing = service.subscribe_wakeup()
            _ = host.start_soon(close)
            await closing()
            _ = host.start_soon(close)
            assert await service.next_due_at() is None
            with pytest.raises(RuntimeError):
                _ = await service.post(_parcel("late"))
            with pytest.raises(RuntimeError):
                _ = await service.post_many((_parcel("late"),))
            with pytest.raises(RuntimeError):
                _ = await service.redeliver(
                    "dead", new_id="late", route=Route("send", "post"), restart_at="send", payload=None
                )
            with pytest.raises(RuntimeError):
                _ = await service.dispatch_one()
            assert not closed
            finish.set()
            await service.close()
            assert (await store.read("first")).parcel.receipt.state == Delivered()
            assert (await store.read("next")).parcel.receipt.state == Delivering() and calls == ["first"]
            ok = anyio.Event()

            async def unrelated() -> None:
                ok.set()

            _ = host.start_soon(unrelated)
            await ok.wait()
    assert closed == [True, True]


async def test_close_deadline_cancels_the_delivery_and_joins_its_shielded_cleanup(factory: StoreFactory) -> None:
    entered, cleaning, release, exited, closed = (anyio.Event() for _ in range(5))
    routes = Registry()

    async def child() -> None:
        entered.set()
        try:
            await anyio.sleep_forever()
        finally:
            with anyio.CancelScope(shield=True):
                cleaning.set()
                await release.wait()
                exited.set()

    @routes.register("send", kind="post", channel="room", resource=lambda _: "room", side_effecting=True)
    async def send() -> None:
        async with anyio.create_task_group() as group:
            _ = group.start_soon(child)

    store = factory(routes.resources)
    service = Courier(store, routes, logger=logger, drain_timeout=0.01)

    async def close() -> None:
        await service.close()
        closed.set()

    with anyio.fail_after(3):
        async with anyio.create_task_group() as host:
            await service.start(host)
            _ = await service.post(_parcel("x"))
            await entered.wait()
            _ = host.start_soon(close)
            try:
                await cleaning.wait()
                assert not closed.is_set()
            finally:
                release.set()
            await closed.wait()
            assert exited.is_set()
    receipt = (await store.read("x")).parcel.receipt
    assert receipt.state == Delivering(phase="executing") and receipt.attempts == {}
    assert await store.dead_letter("x") is None


async def test_close_waits_for_a_running_sync_target_even_with_zero_grace(factory: StoreFactory) -> None:
    entered, exited, closed = anyio.Event(), threading.Event(), anyio.Event()
    release = threading.Event()
    routes = Registry()

    @routes.register("send", kind="post", channel="room", resource=lambda _: "room")
    def send() -> None:
        anyio.from_thread.run_sync(entered.set)
        assert release.wait(3)
        exited.set()

    store = factory(routes.resources)
    service = Courier(store, routes, logger=logger, drain_timeout=0)

    async def close() -> None:
        await service.close()
        closed.set()

    with anyio.fail_after(4):
        async with anyio.create_task_group() as host:
            await service.start(host)
            _ = await service.post(_parcel("x"))
            await entered.wait()
            _ = host.start_soon(close)
            try:
                await anyio.wait_all_tasks_blocked()
                assert not closed.is_set() and not exited.is_set()
            finally:
                release.set()
            await closed.wait()
            assert exited.is_set()
    assert (await store.read("x")).parcel.receipt.state == Delivering(phase="executing")


async def test_close_before_readiness_is_terminal_and_joins_startup(factory: StoreFactory) -> None:
    recovering, exited = anyio.Event(), anyio.Event()
    stuck = factory({})
    recover_interrupted = stuck.recover_interrupted

    async def recover(side_effecting_by_route: Mapping[Route, bool]) -> tuple[str, ...]:
        recovering.set()
        try:
            await anyio.Event().wait()
            return await recover_interrupted(side_effecting_by_route)
        finally:
            exited.set()

    fresh = Courier(factory({}), Registry(), logger=logger)
    with patch.object(stuck, "recover_interrupted", recover), anyio.fail_after(4):
        service = Courier(stuck, Registry(), logger=logger)
        async with anyio.create_task_group() as host:

            async def startup() -> None:
                with pytest.raises(RuntimeError):
                    await service.start(host)

            _ = host.start_soon(startup)
            await recovering.wait()
            await service.close()
            assert exited.is_set()
            await fresh.close()
            await fresh.close()
            with pytest.raises(RuntimeError):
                await fresh.start(host)
