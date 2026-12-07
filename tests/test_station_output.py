import threading
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Annotated, assert_type

import anyio
import pytest

from courier.di import FromPayload
from courier.parcel import Parcel
from courier.station import InvalidStationOutput, Output, Registry, Route, Station


def _station(target: Callable[[], Output]) -> Station:
    registry = Registry()
    route = Route(address="relay", kind="report")
    registry.register(route.address, target, kind=route.kind, channel="relay", resource=lambda _: "local")
    (registered,) = registry.resources
    assert (registered.address, registered.kind) == (route.address, route.kind)
    assert registry.freeze() == {route: False}
    station = registry.lookup(route)
    assert station is not None
    return station


def test_register_decorator_preserves_the_callable_and_rechecks_freeze_on_application() -> None:
    registry = Registry()
    register = registry.register
    seen: list[str] = []

    def send(*, text: Annotated[str, FromPayload()]) -> None:
        seen.append(text)

    registered = register("send", kind="post", channel="room", resource=lambda _: "room")(send)
    assert registered is send
    assert_type(registered(text="explicit"), None)
    assert seen == ["explicit"]
    with pytest.raises(ValueError, match="duplicate station address"):
        registry.register("send", send, kind="post", channel="room", resource=lambda _: "room")

    late = register("late", kind="post", channel="room", resource=lambda _: "room")
    _ = registry.freeze()
    with pytest.raises(RuntimeError, match="registration has closed"):
        _ = late(send)


async def test_invalid_station_output_is_rejected_and_async_generators_are_closed() -> None:
    parcel = Parcel.new(id="p", address="relay", kind="report", payload=None)
    output: object = None

    def unchecked() -> Output:
        # A third-party callable can violate its annotation at runtime.
        return output  # pyright: ignore[reportReturnType]

    station = _station(unchecked)
    invalid_values = ("", dict[str, Parcel](), set[Parcel](), (parcel, "not a parcel"), 42)
    for invalid in invalid_values:
        output = invalid
        with pytest.raises(InvalidStationOutput):
            _ = await station.invoke(parcel)
    output = iter(())
    assert await station.invoke(parcel) == ()

    closed = anyio.Event()

    async def bad_batch() -> AsyncIterator[str]:
        try:
            yield "not a parcel"
        finally:
            await anyio.sleep(0)
            closed.set()

    # Keep the iterator alive so cleanup must come from invoke, not garbage collection.
    output = bad_batch()
    with pytest.raises(InvalidStationOutput, match="each station output"):
        _ = await station.invoke(parcel)
    assert closed.is_set()


@pytest.mark.parametrize("error", [TypeError("iteration failed"), ValueError("iteration failed")])
async def test_generator_failure_is_a_station_exception_not_invalid_output(error: Exception) -> None:
    parcel = Parcel.new(id="p", address="relay", kind="report", payload=None)

    def broken() -> Iterator[Parcel]:
        yield parcel
        raise error

    with pytest.raises(type(error)) as caught:
        _ = await _station(broken).invoke(parcel)
    assert caught.value is error


async def test_lazy_output_is_joined_even_when_the_delivery_scope_is_cancelled() -> None:
    parcel = Parcel.new(id="p", address="relay", kind="report", payload=None)
    loop_thread = threading.get_ident()
    started, returned = anyio.Event(), anyio.Event()
    release, finished = threading.Event(), threading.Event()

    def blocked() -> Iterator[Parcel]:
        assert threading.get_ident() != loop_thread
        anyio.from_thread.run_sync(started.set)
        assert release.wait(timeout=2)
        finished.set()
        yield parcel

    station = _station(blocked)
    scope = anyio.CancelScope()

    async def run() -> None:
        with scope:
            _ = await station.invoke(parcel)
        returned.set()

    with anyio.fail_after(3):
        async with anyio.create_task_group() as group:
            _ = group.start_soon(run)
            try:
                await started.wait()
                scope.cancel()
                await anyio.wait_all_tasks_blocked()
                assert not returned.is_set()
            finally:
                release.set()
            await returned.wait()
            assert finished.is_set()
