"""Settlement checks that depend on the original waybill and the child's admission state."""

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from courier.parcel import Dead, Delivered, Delivering, ErrorKind, Parcel, Receipt, ReceiptStatus
from courier.presets.memory_store import MemoryStore
from courier.presets.sqlite_store import SQLiteStore
from courier.presets.sqlite_store.schema import install_schema
from courier.station import ResourceSelector, Route
from courier.store import ParcelStatus, Settlement, StoreError, WaitingHead

_NOW = datetime(2030, 1, 1, tzinfo=UTC)
_RELAY = Route("relay", "post")
_SEND = Route("send", "post")
_RESOURCES: dict[Route, ResourceSelector] = {_RELAY: lambda _: "room", _SEND: lambda p: str(p.payload)}


@pytest.fixture(params=["memory", "sqlite"])
async def store(request: pytest.FixtureRequest, sql_engine: AsyncEngine) -> MemoryStore | SQLiteStore:
    if request.param == "memory":
        return MemoryStore(_RESOURCES)
    async with sql_engine.begin() as conn:
        _ = await install_schema(conn)
    return SQLiteStore(sql_engine, _RESOURCES)


def _delivered(parcel: Parcel) -> Parcel:
    return parcel.model_copy(update={"receipt": parcel.receipt.model_copy(update={"state": Delivered()})})


@pytest.mark.parametrize("resource", ["room", "other"])
async def test_a_new_child_cannot_inherit_the_parents_execution(
    store: MemoryStore | SQLiteStore, resource: str
) -> None:
    parent = Parcel.new(id="parent", address="relay", kind="post", payload=None)
    _ = await store.enqueue(parent)
    begun = await store.begin_attempt(parent.id, now=_NOW)
    assert begun is not None
    sibling = begun.derive(address="send", kind="post", variant="first", payload="archive")
    child = Parcel.new(id="child", address="send", kind="post", payload=resource, receipt=begun.receipt)
    result = await store.settle(Settlement(_delivered(begun), (sibling, child)))
    assert result == ParcelStatus(ReceiptStatus.DEAD)
    assert (await store.read(parent.id)).parcel.receipt.state == Dead()
    letter = await store.dead_letter(parent.id)
    assert letter is not None and letter.last_failure is not None
    assert letter.last_failure.kind is ErrorKind.PERMANENT and not letter.outcome_unknown
    assert await store.parcel_status([sibling.id, child.id]) == {sibling.id: None, child.id: None}
    assert await store.recover_interrupted({_RELAY: False, _SEND: True}) == ()
    _ = await store.enqueue(Parcel.new(id="next", address="send", kind="post", payload=resource))
    assert await store.waiting_heads() == (WaitingHead(resource, "next", None),)


async def test_an_existing_child_replay_never_replaces_its_execution_state(store: MemoryStore | SQLiteStore) -> None:
    parent = Parcel.new(id="parent", address="relay", kind="post", payload=None)
    child = parent.derive(address="send", kind="post", variant="v", payload="other")
    _ = await store.enqueue_many((parent, child))
    replay = child.model_copy(update={"receipt": Receipt(state=Delivering(phase="executing"))})
    assert await store.settle(Settlement(_delivered(parent), (replay,))) == ParcelStatus(ReceiptStatus.DELIVERED)
    assert (await store.read(child.id)).parcel == child
    assert await store.waiting_heads() == (WaitingHead("other", child.id, None),)


@pytest.mark.parametrize("fold", [0, 1])
async def test_settlement_distinguishes_both_occurrences_of_the_repeated_hour(
    store: MemoryStore | SQLiteStore, fold: int
) -> None:
    stamp = datetime(2026, 11, 1, 1, 30, tzinfo=ZoneInfo("America/New_York"), fold=fold)
    original = Parcel.new(id="p", address="relay", kind="post", payload=None, created_at=stamp)
    other = Parcel.new(id="p", address="relay", kind="post", payload=None, created_at=stamp.replace(fold=1 - fold))
    assert original.waybill.created_at == stamp.astimezone(UTC)
    assert Parcel.model_validate_json(original.model_dump_json()) == original
    _ = await store.enqueue(original)
    with pytest.raises(StoreError, match="waybill"):
        _ = await store.settle(Settlement(_delivered(other)))
    assert (await store.read(original.id)).parcel.waybill == original.waybill
    assert await store.settle(Settlement(_delivered(original))) == ParcelStatus(ReceiptStatus.DELIVERED)
