"""Station inputs come from the current delivery, never from the service registry."""

import asyncio
import traceback
from datetime import UTC, datetime
from typing import Annotated

import pytest
from pydantic import BaseModel, Field

from courier.di import (
    DependencyDispatcher,
    DependencyKey,
    Depends,
    FromMetadata,
    FromPayload,
    MetaKey,
    ResolutionError,
    SignatureError,
    StationInputError,
)
from courier.parcel import JsonValue, Parcel


class Message(BaseModel):
    text: str
    scheduled_at: datetime


class Sender:
    pass


def parcel(payload: JsonValue = None, **metadata: JsonValue) -> Parcel:
    return Parcel.new(id="delivery", address="send", kind="message", payload=payload, metadata=metadata)


# Immutable declarations work both as defaults and as Annotated metadata.
PAYLOAD = FromPayload()
METADATA = FromMetadata()
CHANNEL = MetaKey("channel")
type PositiveCount = Annotated[int, Field(gt=0), MetaKey("count")]


async def test_default_sugar_and_annotated_read_the_same_typed_inputs() -> None:
    def defaults(
        message: Message = PAYLOAD, metadata: dict[str, str] = METADATA, channel: str = CHANNEL
    ) -> tuple[Message, dict[str, str], str]:
        return message, metadata, channel

    def markers(
        message: Annotated[Message, FromPayload()],
        metadata: Annotated[dict[str, str], FromMetadata()],
        channel: Annotated[str, MetaKey("channel")],
    ) -> tuple[Message, dict[str, str], str]:
        return message, metadata, channel

    di = DependencyDispatcher()
    sugar = di.prepare_station(defaults)
    annotated = di.prepare_station(markers)
    assert sugar.needs == annotated.needs == ()
    assert di.freeze().is_ok

    delivery = parcel({"text": "hello", "scheduled_at": "2026-01-02T03:04:00Z"}, channel="news", tenant="acme")
    expected = Message(text="hello", scheduled_at=datetime(2026, 1, 2, 3, 4, tzinfo=UTC))
    assert await sugar(delivery) == await annotated(parcel=delivery) == (expected, delivery.metadata, "news")


async def test_services_are_shared_but_each_call_supplies_its_own_parcel() -> None:
    calls: list[Sender] = []

    def make_sender() -> Sender:
        sender = Sender()
        calls.append(sender)
        return sender

    async def station(
        current: Parcel, sender: Sender, data: Annotated[str, FromPayload()], channel: Annotated[str, CHANNEL]
    ) -> tuple[Parcel, Sender, str, str]:
        return current, sender, data, channel

    def service_only(sender: Sender) -> Sender:
        return sender

    di = DependencyDispatcher()
    di.register(Sender, make_sender)
    prepared = di.prepare_station(station)
    only_service = di.prepare_station(service_only)
    assert prepared.needs == only_service.needs == (DependencyKey.of(Sender),)
    assert set(di.snapshot()) == {str(DependencyKey.of(Sender))}
    assert di.freeze().is_ok
    assert calls == []

    first, second = parcel("one", channel="a"), parcel("two", channel="b")
    one, two = await asyncio.gather(prepared(first), prepared(second))
    sender = await only_service()
    with pytest.raises(TypeError, match="context"):
        await only_service(context={"sender": Sender()})  # pyright: ignore[reportCallIssue]
    assert calls == [sender]
    assert one[0] is first and two[0] is second
    assert one[1:] == (sender, "one", "a")
    assert two[1:] == (sender, "two", "b")
    assert await prepared(first) == one


async def test_strict_json_validation_keeps_alias_constraints_and_redacts_errors() -> None:
    received: list[int] = []

    def station(attempts: PositiveCount) -> None:
        received.append(attempts)

    di = DependencyDispatcher()
    prepared = di.prepare_station(station)
    assert di.freeze().is_ok
    await prepared(parcel(count=2))
    for invalid in ("2", 0, "secret-value-must-not-appear"):
        delivery = parcel(count=invalid)
        with pytest.raises(StationInputError) as caught:
            await prepared(delivery)
        message = str(caught.value)
        assert all(part in message for part in (station.__qualname__, "attempts", "metadata", "count"))
        assert "secret-value-must-not-appear" not in "".join(traceback.format_exception(caught.value))
    assert received == [2]


async def test_nullable_metadata_requires_a_present_key() -> None:
    def station(label: Annotated[str | None, MetaKey("tag")]) -> str | None:
        return label

    di = DependencyDispatcher()
    prepared = di.prepare_station(station)
    assert di.freeze().is_ok
    assert await prepared(parcel(tag=None)) is None
    assert await prepared(parcel(tag="present")) == "present"
    with pytest.raises(StationInputError) as caught:
        _ = await prepared(parcel(unrelated="secret"))
    message = str(caught.value)
    assert all(part in message for part in ("station", "label", "tag"))
    assert "secret" not in message


def test_conflicting_sources_and_untyped_sugar_fail_when_preparing() -> None:
    def duplicate(_a: Annotated[str, FromPayload(), FromPayload()]) -> None:
        pass

    def cross_annotation(_a: Annotated[str, FromMetadata(), MetaKey("field")]) -> None:
        pass

    def cross_default(_a: Annotated[str, MetaKey("field")] = PAYLOAD) -> None:
        pass

    def alias_conflict(_a: Annotated[PositiveCount, FromPayload()]) -> None:
        pass

    def local_and_input(_a: Annotated[Sender, Depends(Sender)] = METADATA) -> None:
        pass

    def untyped(_a=PAYLOAD) -> None:  # pyright: ignore[reportMissingParameterType]
        pass

    di = DependencyDispatcher()
    for station in (duplicate, cross_annotation, cross_default, alias_conflict, local_and_input, untyped):
        with pytest.raises(SignatureError):
            _ = di.prepare_station(station)


def test_registered_factories_cannot_capture_delivery_inputs() -> None:
    def from_parcel(_current: Parcel) -> Sender:
        return Sender()

    def from_payload(_data: Annotated[str, FromPayload()]) -> Sender:
        return Sender()

    for factory in (from_parcel, from_payload):
        with pytest.raises(SignatureError):
            DependencyDispatcher().register(Sender, factory)


async def test_nested_depends_and_same_named_service_override_respect_input_boundaries() -> None:
    def helper(value: Annotated[str, FromPayload()]) -> str:
        return value

    def station(value: Sender, derived: Annotated[str, Depends(helper)]) -> tuple[Sender, str]:
        return value, derived

    di = DependencyDispatcher()
    di.register(Sender, Sender)
    prepared = di.prepare_station(station)
    assert prepared.needs == (DependencyKey.of(Sender),)
    assert di.freeze().is_ok

    sender = Sender()
    assert await prepared(parcel("real"), overrides={"value": sender}) == (sender, "real")
    with pytest.raises(StationInputError) as caught:
        _ = await prepared(parcel(False), overrides={"value": sender})
    assert all(part in str(caught.value) for part in (station.__qualname__, "derived", helper.__qualname__, "payload"))
    assert (await prepared(parcel("real"), overrides={"derived": "local override"}))[1] == "local override"


async def test_input_only_names_are_not_override_slots() -> None:
    def station(current: Parcel, body: Annotated[str, FromPayload()]) -> str:
        return current.id + body

    di = DependencyDispatcher()
    prepared = di.prepare_station(station)
    assert di.freeze().is_ok
    with pytest.raises(StationInputError, match="no current Parcel"):
        _ = await prepared()
    delivery = parcel(42)
    for name, bypass in (("current", parcel("fake")), ("body", "fake")):
        with pytest.raises(ResolutionError, match=name):
            _ = await prepared(delivery, overrides={name: bypass})
