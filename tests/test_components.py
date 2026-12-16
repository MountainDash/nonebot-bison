"""The host owns parcel handling; a component sees a business value and a typed context."""

import asyncio
import traceback
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import Annotated, ClassVar, final, override
from unittest.mock import patch

import anyio
import pytest
from loguru import logger
from pydantic import BaseModel

from bison.component import Component, Kind, Stationed, StationPolicy
from bison.registry import Declaration, Dock, Registry
from courier import Courier, station
from courier.di import (
    DependencyDispatcher,
    DependencyKey,
    DependencyValidationError,
    FromPayload,
    MetaKey,
    ParcelInputError,
)
from courier.parcel import Dead, Parcel
from tests.stores import StoreFactory


class Config(BaseModel):
    prefix: str = ""


class Post(BaseModel):
    number: int


class Client:
    pass


@dataclass(frozen=True)
class Context:
    client: Client
    name: str


@final
class Renderer(Component[Post, str, Context]):
    kind: ClassVar[Kind] = Kind.RENDERER
    config_model: ClassVar[type[BaseModel]] = Config
    station_policy = StationPolicy(min_interval=timedelta(seconds=2))

    def __init__(self) -> None:
        self.calls: list[tuple[Post, Context]] = []

    @override
    async def run(self, item: Post, ctx: Context) -> str:
        self.calls.append((item, ctx))
        await anyio.lowlevel.checkpoint()
        return f"{ctx.name}:{item.number}"


async def _bind(
    post: Annotated[Post, FromPayload()], name: Annotated[str, MetaKey("name")], client: Client
) -> tuple[Post, Context]:
    return post, Context(client, name)


def _handoff(parent: Parcel, text: str) -> tuple[Parcel, ...]:
    return tuple(parent.derive(address="send", kind="text", variant=dest, payload=text) for dest in ("B", "A"))


_ROUTE = station.Route("render:example", "post")
_DOCK = Dock[Post, str, Context](
    route=_ROUTE,
    channel="renderer",
    resource=lambda _: "shared",
    order_by=lambda p: p.id,
    bind=_bind,
    handoff=_handoff,
)


def _parcel(name: str, number: int) -> Parcel:
    return Parcel.new(
        id=name, address=_ROUTE.address, kind=_ROUTE.kind, payload={"number": number}, metadata={"name": name}
    )


async def test_component_receives_only_current_inputs_and_shared_services() -> None:
    di = DependencyDispatcher()
    stations = station.Registry(di)
    registry = Registry(stations)
    renderer = Renderer()
    clients: list[Client] = []

    registry.register("example", renderer, dock=_DOCK)

    @di.provider
    async def client() -> Client:
        value = Client()
        clients.append(value)
        return value

    assert registry.entries[Kind.RENDERER, "example"] == Declaration(Config, _ROUTE, (DependencyKey.of(Client),))
    assert stations.freeze() == {_ROUTE: False}
    target = stations.lookup(_ROUTE)
    assert target is not None and target.min_interval == timedelta(seconds=2)
    selectors = stations.resources[_ROUTE]
    assert isinstance(selectors, station.Selectors)
    first, second = _parcel("one", 1), _parcel("two", 2)
    assert selectors.resource(first) == selectors.resource(second) == "shared"
    assert selectors.order_by(first) != selectors.order_by(second)
    assert clients == []

    one, two = await asyncio.gather(target.bind(first), target.bind(second))
    assert not one.started and not two.started and renderer.calls == []
    (shared,) = clients
    a, b = await asyncio.gather(one.invoke(), two.invoke())
    for parent, output, text in ((first, a, "one:1"), (second, b, "two:2")):
        children = await station.collect(output)
        assert [p.id for p in children] == [p.id for p in _handoff(parent, text)]
        assert all(p.payload == text and p.waybill.parent_id == parent.id for p in children)
    assert renderer.calls == [(Post(number=1), Context(shared, "one")), (Post(number=2), Context(shared, "two"))]


def test_missing_services_are_visible_to_the_host_before_startup() -> None:
    stations = station.Registry()
    registry = Registry(stations)
    registry.register("example", Renderer(), dock=_DOCK)
    with pytest.raises(DependencyValidationError) as caught:
        _ = stations.freeze()
    assert [issue.key for issue in caught.value.report.issues] == [DependencyKey.of(Client)]
    with pytest.raises(RuntimeError, match="closed"):
        registry.register("late", Parser())


@pytest.mark.parametrize("missing", [True, False])
async def test_bad_inputs_are_redacted_before_any_component_call(missing: bool) -> None:
    di = DependencyDispatcher()
    di.register(Client, Client)
    stations = station.Registry(di)
    renderer = Renderer()
    Registry(stations).register("example", renderer, dock=_DOCK)
    _ = stations.freeze()
    target = stations.lookup(_ROUTE)
    assert target is not None
    parcel = _parcel("private-value", 1)
    if missing:
        parcel.metadata.clear()
    else:
        parcel = parcel.model_copy(update={"payload": {"number": "private-value"}})
    with pytest.raises(ParcelInputError, match="metadata" if missing else "payload") as caught:
        _ = await target.bind(parcel)
    assert "private-value" not in "".join(traceback.format_exception(caught.value))
    assert renderer.calls == []


async def test_bad_persisted_payload_does_not_consume_an_attempt(factory: StoreFactory) -> None:
    di = DependencyDispatcher()
    di.register(Client, Client)
    stations = station.Registry(di)
    renderer = Renderer()
    registry = Registry(stations)
    registry.register("example", renderer, dock=_DOCK)
    store = factory(stations.resources)
    courier = Courier(store, stations, logger=logger, automated=False)
    parcel = _parcel("bad", 1).model_copy(update={"payload": {"number": "1"}})
    with anyio.fail_after(4):
        async with registry.lifespan(), anyio.create_task_group() as host:
            await courier.start(host)
            _ = await courier.post(parcel)
            settled = courier.subscribe_wakeup()
            assert await courier.dispatch_one()
            await settled()
            await courier.close()
    receipt = (await store.read("bad")).parcel.receipt
    assert isinstance(receipt.state, Dead) and receipt.attempts == {} and not receipt.outcome_unknown
    assert renderer.calls == []


@final
class Parser:
    kind: ClassVar[Kind] = Kind.PARSER
    config_model: ClassVar[type[BaseModel]] = Config

    async def run(self, item: str, _ctx: None) -> str:
        return item.strip()


def test_inline_components_are_not_stations_and_names_are_scoped_by_kind() -> None:
    stations = station.Registry()
    registry = Registry(stations)
    view = registry.entries
    parser: Component[str, str] = Parser()
    registry.register("example", parser)
    assert not stations.resources and not Registry(station.Registry()).entries
    assert view[Kind.PARSER, "example"] == Declaration(Config, None, ())
    registry.register("example", Renderer(), dock=_DOCK)
    with pytest.raises(ValueError, match="duplicate component"):
        registry.register("example", Renderer(), dock=replace(_DOCK, route=station.Route("other", "post")))
    with pytest.raises(ValueError, match="duplicate station"):
        registry.register("other", Renderer(), dock=_DOCK)
    assert len(view) == 2 and list(stations.resources) == [_ROUTE]
    with pytest.raises(TypeError):
        del view[Kind.PARSER, "example"]  # pyright: ignore[reportIndexIssue]


def test_stationed_protocol_supports_class_field_and_property_policies_and_strict_dock_matching() -> None:
    @final
    class PlainFetcher:
        kind: ClassVar[Kind] = Kind.FETCHER
        config_model: ClassVar[type[BaseModel]] = Config

        async def run(self, item: str, _ctx: None) -> str:
            return item

    @final
    @dataclass(frozen=True)
    class ExternalEnricher:
        kind: ClassVar[Kind] = Kind.ENRICHER
        config_model: ClassVar[type[BaseModel]] = Config
        station_policy: StationPolicy

        async def run(self, item: str, _ctx: None) -> str:
            return item

    @final
    class DynamicParser:
        kind: ClassVar[Kind] = Kind.PARSER
        config_model: ClassVar[type[BaseModel]] = Config

        def __init__(self, delay: timedelta) -> None:
            self._delay = delay

        @property
        def station_policy(self) -> StationPolicy:
            return StationPolicy(min_interval=self._delay, side_effecting=True)

        async def run(self, item: str, _ctx: None) -> str:
            return item

    def bind_text(text: Annotated[str, FromPayload()]) -> tuple[str, None]:
        return text, None

    def drop_output(_parent: Parcel, _result: str) -> None:
        return None

    def text_dock(address: str, channel: str) -> Dock[str, str, None]:
        return Dock[str, str, None](
            route=station.Route(address, "text"),
            channel=channel,
            resource=lambda _: channel,
            bind=bind_text,
            handoff=drop_output,
        )

    stations = station.Registry()
    registry = Registry(stations)
    fetcher = PlainFetcher()
    enricher = ExternalEnricher(StationPolicy(min_interval=timedelta(seconds=3)))
    dynamic_parser = DynamicParser(timedelta(seconds=5))
    assert not isinstance(fetcher, Stationed) and not isinstance(Parser(), Stationed)
    assert (
        isinstance(Renderer(), Stationed) and isinstance(enricher, Stationed) and isinstance(dynamic_parser, Stationed)
    )

    with pytest.raises(ValueError, match="requires a dock"):
        registry.register("rss", fetcher)
    with pytest.raises(ValueError, match="requires a dock"):
        registry.register("translate", enricher)
    with pytest.raises(ValueError, match="does not accept a dock"):
        registry.register("plain", Parser(), dock=text_dock("parse:plain", "parse"))
    assert not registry.entries and not stations.resources

    registry.register("rss", fetcher, dock=text_dock("fetch:rss", "fetch"))
    registry.register("translate", enricher, dock=text_dock("enrich:translate", "enrich"))
    registry.register("dynamic", dynamic_parser, dock=text_dock("parse:dynamic", "parse"))

    assert stations.freeze() == {
        station.Route("fetch:rss", "text"): False,
        station.Route("enrich:translate", "text"): False,
        station.Route("parse:dynamic", "text"): True,
    }
    fetch_station = stations.lookup(station.Route("fetch:rss", "text"))
    enrich_station = stations.lookup(station.Route("enrich:translate", "text"))
    parse_station = stations.lookup(station.Route("parse:dynamic", "text"))
    assert fetch_station is not None and fetch_station.min_interval == timedelta(0)
    assert enrich_station is not None and enrich_station.min_interval == timedelta(seconds=3)
    assert parse_station is not None and parse_station.min_interval == timedelta(seconds=5)


def test_invalid_component_declarations_do_not_install_routes() -> None:
    stations = station.Registry()
    registry = Registry(stations)
    with pytest.raises(ValueError, match="nonnegative"):
        _ = StationPolicy(min_interval=timedelta(seconds=-1))
    with pytest.raises(TypeError, match="bool"):
        _ = StationPolicy(side_effecting="yes")  # pyright: ignore[reportArgumentType]
    with pytest.raises(ValueError, match="name"):
        registry.register("  ", Renderer(), dock=_DOCK)
    with patch.object(Renderer, "kind", "other"), pytest.raises(ValueError, match="kind"):
        registry.register("example", Renderer(), dock=_DOCK)
    with patch.object(Renderer, "config_model", str), pytest.raises(TypeError, match="config_model"):
        registry.register("example", Renderer(), dock=_DOCK)
    with patch.object(Renderer, "run", lambda: None), pytest.raises(TypeError, match="async"):
        registry.register("example", Renderer(), dock=_DOCK)
    with patch.object(Renderer, "station_policy", "invalid"), pytest.raises(TypeError, match="StationPolicy"):
        registry.register("example", Renderer(), dock=_DOCK)
    assert not registry.entries and not stations.resources
