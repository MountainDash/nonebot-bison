"""A component owns its client, not the services it borrows from the host."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Annotated, ClassVar

import anyio
import pytest
from loguru import logger
from pydantic import BaseModel

from bison.component import Kind, StationPolicy
from bison.registry import Dock, Registry
from courier import Courier, station
from courier.di import DependencyDispatcher, FromPayload
from courier.parcel import Delivering, Parcel
from tests.stores import StoreFactory


class Config(BaseModel):
    pass


@dataclass
class Account:
    closed: bool = False

    async def aclose(self) -> None:
        self.closed = True


@dataclass
class Sender:
    kind: ClassVar[Kind] = Kind.SENDER
    config_model: ClassVar[type[BaseModel]] = Config
    station_policy: ClassVar[StationPolicy] = StationPolicy(side_effecting=False)
    name: str
    events: list[str]
    fail_start: bool = False
    entered: anyio.Event = field(default_factory=anyio.Event)

    @asynccontextmanager
    async def lifespan(self) -> AsyncGenerator[None]:
        self.events.append(f"open:{self.name}")
        if self.fail_start:
            raise RuntimeError("could not open client")
        try:
            yield
        finally:
            await anyio.lowlevel.checkpoint()
            self.events.append(f"close:{self.name}")

    async def run(self, item: str, ctx: Account) -> str:
        assert not ctx.closed
        self.events.append(item)
        if item == "reject":
            raise station.StationFailure(station.Credential(), outcome_unknown=False)
        if item == "block":
            self.entered.set()
            try:
                await anyio.sleep_forever()
            finally:
                with anyio.CancelScope(shield=True):
                    await anyio.lowlevel.checkpoint()
                    self.events.append("call exited")
        return "accepted"


@dataclass
class ManagedParser:
    kind: ClassVar[Kind] = Kind.PARSER
    config_model: ClassVar[type[BaseModel]] = Config
    name: str
    events: list[str]
    fail_start: bool = False

    @asynccontextmanager
    async def lifespan(self) -> AsyncGenerator[None]:
        self.events.append(f"open:{self.name}")
        if self.fail_start:
            raise RuntimeError("could not open client")
        try:
            yield
        finally:
            await anyio.lowlevel.checkpoint()
            self.events.append(f"close:{self.name}")

    async def run(self, item: str, _ctx: None) -> str:
        return item


def _bind(text: Annotated[str, FromPayload()], account: Account) -> tuple[str, Account]:
    return text, account


def _dock(events: list[str]) -> Dock[str, str, Account]:
    async def finish(parent: Parcel, result: str) -> None:
        events.append(f"{parent.id}:{result}")

    return Dock[str, str, Account](
        route=station.Route("send:demo", "text"),
        channel="account",
        resource=lambda _: "account",
        bind=_bind,
        handoff=finish,
    )


def _parcel(text: str) -> Parcel:
    return Parcel.new(id=text, address="send:demo", kind="text", payload=text)


async def test_failed_start_releases_only_successfully_opened_instances_in_reverse_order() -> None:
    registry = Registry(station.Registry())
    events: list[str] = []
    first = ManagedParser("first", events)
    registry.register("first", first)
    registry.register("another-name", first)
    registry.register("second", ManagedParser("second", events))
    registry.register("failure", ManagedParser("failure", events, fail_start=True))
    registry.register("later", ManagedParser("later", events))
    assert not events
    with pytest.raises(RuntimeError, match="could not open client"):
        async with registry.lifespan():
            pytest.fail("must not start the worker")
    assert events == ["open:first", "open:second", "open:failure", "close:second", "close:first"]
    with pytest.raises(RuntimeError, match="already entered"):
        async with registry.lifespan():
            pytest.fail("must not reopen a failed assembly")


async def test_cancelled_host_waits_for_async_resource_cleanup() -> None:
    registry = Registry(station.Registry())
    events: list[str] = []
    registry.register("parser", ManagedParser("client", events))
    with anyio.CancelScope() as scope:
        async with registry.lifespan():
            with pytest.raises(RuntimeError, match="closed"):
                registry.register("late", ManagedParser("late", events))
            scope.cancel()
            await anyio.lowlevel.checkpoint()
        pytest.fail("the registry swallowed cancellation")
    assert scope.cancelled_caught
    assert events == ["open:client", "close:client"]


async def test_component_cleanup_cannot_suppress_a_host_failure() -> None:
    class SuppressingParser(ManagedParser):
        @asynccontextmanager
        async def lifespan(self) -> AsyncGenerator[None]:
            try:
                yield
            except RuntimeError:
                self.events.append("caught")
            finally:
                self.events.append("closed")

    registry = Registry(station.Registry())
    events: list[str] = []
    registry.register("demo", SuppressingParser("client", events))
    with pytest.raises(RuntimeError, match="startup failed"):
        async with registry.lifespan():
            raise RuntimeError("startup failed")
    assert events == ["closed"]


async def test_terminal_handoff_runs_only_on_success_and_failure_keeps_its_classification() -> None:
    di = DependencyDispatcher()
    di.register(Account, lambda: Account())
    stations = station.Registry(di)
    registry = Registry(stations)
    events: list[str] = []
    dock = _dock(events)
    registry.register("demo", Sender("client", events), dock=dock)
    async with registry.lifespan():
        assert stations.freeze() == {dock.route: True}
        target = stations.lookup(dock.route)
        assert target is not None
        assert await target.invoke(_parcel("hello")) == ()
        with pytest.raises(station.StationFailure) as caught:
            _ = await target.invoke(_parcel("reject"))
        assert isinstance(caught.value.reason, station.Credential) and not caught.value.outcome_unknown
    assert events == ["open:client", "hello", "hello:accepted", "reject", "close:client"]


async def test_waiting_for_a_service_does_not_count_as_a_send_attempt(factory: StoreFactory) -> None:
    di = DependencyDispatcher()
    events: list[str] = []

    @di.provider
    async def account() -> Account:
        events.append("waiting for account")
        await anyio.Event().wait()
        return Account()

    stations = station.Registry(di)
    registry = Registry(stations)
    registry.register("demo", Sender("client", events), dock=_dock(events))
    store = factory(stations.resources)
    courier = Courier(store, stations, logger=logger, automated=False, delivery_timeout=0.05)
    with anyio.fail_after(4):
        async with registry.lifespan(), anyio.create_task_group() as host:
            await courier.start(host)
            _ = await courier.post(_parcel("hello"))
            finished = courier.subscribe_wakeup()
            assert await courier.dispatch_one()
            await finished()
            await courier.close()
    assert events == ["open:client", "waiting for account", "close:client"]
    receipt = (await store.read("hello")).parcel.receipt
    assert receipt.state == Delivering(phase="executing")
    assert receipt.attempts == {} and not receipt.outcome_unknown and receipt.last_failure is None


async def test_shutdown_joins_run_before_releasing_owned_client_and_leaves_host_service_open(
    factory: StoreFactory,
) -> None:
    di = DependencyDispatcher()
    account = Account()
    di.register(Account, lambda: account)
    stations = station.Registry(di)
    registry = Registry(stations)
    events: list[str] = []
    sender = Sender("client", events)
    registry.register("demo", sender, dock=_dock(events))
    store = factory(stations.resources)
    courier = Courier(store, stations, logger=logger, drain_timeout=0)
    with anyio.fail_after(4):
        async with registry.lifespan(), anyio.create_task_group() as host:
            await courier.start(host)
            _ = await courier.post(_parcel("block"))
            await sender.entered.wait()
            await courier.close()
            assert events == ["open:client", "block", "call exited"]
    assert events == ["open:client", "block", "call exited", "close:client"]
    assert not account.closed
    receipt = (await store.read("block")).parcel.receipt
    assert receipt.state == Delivering(phase="executing") and not receipt.attempts
    await account.aclose()
