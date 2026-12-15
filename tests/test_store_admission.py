import asyncio
from unittest.mock import Mock

import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncConnection

from courier.parcel import Dead, Parcel, Receipt, ReceiptStatus
from courier.presets.memory_store import MemoryStore
from courier.station import Route
from courier.store import (
    EnqueueOutcome,
    ParcelConflictError,
    ParcelStatus,
    Settlement,
    StoredParcel,
    StoreError,
)
from tests.stores import StoreFactory


async def test_selectors_freeze_resources_per_parcel_not_per_address(factory: StoreFactory) -> None:
    def fetch_resource(parcel: Parcel) -> str:
        return f"host#{parcel.metadata['credential_id']}"

    store = factory(
        {
            Route("fetch", "k"): fetch_resource,
            Route("refresh", "k"): fetch_resource,
            Route("render", "k"): lambda _: "renderer",
        }
    )
    for id_, address, credential, resource in [
        ("first", "fetch", "account-1", "host#account-1"),
        ("rotated", "fetch", "account-2", "host#account-2"),
        ("shared", "refresh", "account-2", "host#account-2"),
        ("forwarded", "render", "account-2", "renderer"),
    ]:
        parcel = Parcel.new(
            id=id_,
            address=address,
            kind="k",
            payload=None,
            metadata={"credential_id": credential},
            parent_id="first" if id_ == "forwarded" else None,
        )
        assert await store.enqueue(parcel) is EnqueueOutcome.ENQUEUED
        assert await store.read(id_) == StoredParcel(parcel, resource, resource)
    assert (await store.read("first")).resource == "host#account-1"


async def test_replay_and_conflict_preserve_first_parcel_without_reselecting(factory: StoreFactory) -> None:
    calls: list[str] = []

    def select(parcel: Parcel) -> str:
        calls.append(parcel.id)
        return f"lane-{len(calls)}"

    store = factory({Route("send", "k"): select})
    first = Parcel.new(id="p", address="send", kind="k", payload="same", parent_id="first")
    replay = Parcel.new(
        id="p", address="send", kind="k", payload="same", parent_id="different", receipt=Receipt(state=Dead())
    )
    conflict = Parcel.new(id="p", address="send", kind="k", payload="different")
    assert await store.enqueue(first) is EnqueueOutcome.ENQUEUED
    assert await store.enqueue(replay) is EnqueueOutcome.ALREADY_EXISTS
    with pytest.raises(ParcelConflictError) as caught:
        _ = await store.enqueue(conflict)
    assert (caught.value.parcel_id, caught.value.stored_hash, caught.value.attempted_hash) == (
        first.id,
        first.waybill.content_hash,
        conflict.waybill.content_hash,
    )
    assert await store.read(first.id) == StoredParcel(first, "lane-1", "lane-1")
    assert calls == [first.id]


async def test_submitted_and_returned_parcels_do_not_alias_stored_json(factory: StoreFactory) -> None:
    store = factory({Route("a", "k"): lambda _: "lane"})
    parcel = Parcel.new(id="p", address="a", kind="k", payload=[1], metadata={"value": "old"})
    expected = parcel.model_copy(deep=True)
    _ = await store.enqueue(parcel)
    assert isinstance(parcel.payload, list)
    parcel.payload.append(2)
    parcel.metadata.clear()
    row = await store.read(parcel.id)
    row.parcel.receipt.attempts["a"] = 7
    assert await store.read(parcel.id) == StoredParcel(expected, "lane", "lane")


async def test_invalid_snapshot_and_selector_failures_leave_no_row(factory: StoreFactory) -> None:
    def select(parcel: Parcel) -> str:
        key = parcel.metadata["key"]
        assert isinstance(key, str)
        return key

    store = factory({Route("a", "k"): select})
    parcel = Parcel.new(id="p", address="a", kind="k", payload=None)
    with pytest.raises(KeyError, match="key"):
        _ = await store.enqueue(parcel)
    parcel.metadata["key"] = ""
    with pytest.raises(ValueError, match="resource selector"):
        _ = await store.enqueue(parcel)
    parcel.metadata["key"] = "valid"
    parcel.receipt.attempts["a"] = -1
    with pytest.raises(ValidationError):
        _ = await store.enqueue(parcel)
    assert await store.parcel_status(["p"]) == {"p": None}
    parcel.receipt.attempts.clear()
    assert await store.enqueue(parcel) is EnqueueOutcome.ENQUEUED


async def test_batch_status_projects_stored_receipts_and_missing_ids(factory: StoreFactory) -> None:
    store = factory({Route("a", "k"): lambda _: "lane"})
    for parcel in (
        Parcel.new(id="pending", address="a", kind="k", payload=None),
        Parcel.new(id="dead", address="a", kind="k", payload=None, receipt=Receipt(state=Dead())),
    ):
        _ = await store.enqueue(parcel)
    assert await store.parcel_status(["absent", "pending", "dead", "pending"]) == {
        "absent": None,
        "pending": ParcelStatus(ReceiptStatus.DELIVERING),
        "dead": ParcelStatus(ReceiptStatus.DEAD),
    }


async def test_new_generation_gets_its_own_resource_while_the_dead_parcel_stays_put(factory: StoreFactory) -> None:
    def select(parcel: Parcel) -> str:
        return f"host#{parcel.metadata['credential_id']}"

    store = factory({Route("fetch", "poll"): select})
    old = Parcel.new(
        id="g0",
        address="fetch",
        kind="poll",
        payload="same",
        metadata={"credential_id": "old"},
        receipt=Receipt(state=Dead()),
    )
    assert await store.enqueue(old) is EnqueueOutcome.ENQUEUED
    new = await store.requeue(
        old.id,
        new_id="g1",
        requeue_from="fetch",
        route=Route("fetch", "poll"),
        payload="same",
        metadata={"credential_id": "rotated"},
        now=old.waybill.created_at,
    )
    assert old.waybill.content_hash == new.waybill.content_hash
    assert await store.read(old.id) == StoredParcel(old, "host#old", "host#old")
    assert await store.read(new.id) == StoredParcel(new, "host#rotated", "host#rotated")


async def test_concurrent_replays_admit_only_one_parcel(factory: StoreFactory) -> None:
    parcel = Parcel.new(id="p", address="a", kind="k", payload=None)
    store = factory({Route("a", "k"): lambda _: "lane"})
    outcomes = await asyncio.gather(*(store.enqueue(parcel) for _ in range(8)))
    assert outcomes.count(EnqueueOutcome.ENQUEUED) == 1
    assert outcomes.count(EnqueueOutcome.ALREADY_EXISTS) == 7


async def test_memory_store_refuses_every_caller_transaction_before_reading_or_writing() -> None:
    connection = Mock(spec=AsyncConnection)
    store = MemoryStore({Route("a", "k"): lambda _: "lane"})
    parcel = Parcel.new(id="p", address="a", kind="k", payload=None)
    dead = parcel.model_copy(update={"receipt": Receipt(state=Dead())})
    with pytest.raises(StoreError, match="transaction"):
        _ = await store.enqueue(parcel, connection=connection)
    with pytest.raises(StoreError, match="transaction"):
        _ = await store.enqueue_many((parcel,), connection=connection)
    with pytest.raises(StoreError, match="transaction"):
        _ = await store.settle(Settlement(parcel), connection=connection)
    with pytest.raises(StoreError, match="transaction"):
        _ = await store.requeue(
            dead.id,
            new_id="g1",
            requeue_from="a",
            route=Route("a", "k"),
            payload=None,
            now=parcel.waybill.created_at,
            connection=connection,
        )
    with pytest.raises(StoreError, match="transaction"):
        _ = await store.parcel_status([parcel.id], connection=connection)
    assert await store.parcel_status([parcel.id]) == {parcel.id: None}
