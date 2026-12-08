from unittest.mock import Mock, patch

import anyio
import pytest
from loguru import logger
from sqlalchemy.ext.asyncio import AsyncConnection

from courier import Courier
from courier.parcel import Delivered, Parcel, Receipt
from courier.presets.memory_store import MemoryStore
from courier.station import Registry, Route
from courier.store import EnqueueOutcome, ParcelConflictError, Settlement, StoreError


def _parent() -> Parcel:
    return Parcel.new(
        id="parent",
        address="relay",
        kind="report",
        payload=None,
        root_id="content",
        generation=2,
        receipt=Receipt(route=("relay",), attempts={"relay": 1}),
    )


def test_derived_identity_and_business_digest_survive_independent_replays() -> None:
    parent = _parent()

    def child(key: str, payload: str) -> Parcel:
        return parent.derive(address="send", kind="report", variant=key, payload=payload)

    a, b = child("room-A", "body"), child("room-B", "body")
    assert a.id == "child:d733da32e30553983b8fadaca4787abb82450e2374c81f4a2270db06070873db"
    assert a.id != b.id and a.waybill.content_hash == b.waybill.content_hash
    grandchild = a.derive(address="archive", kind="report", variant="room-A", payload="body")
    assert grandchild.waybill.parent_id == a.id
    assert grandchild.waybill.root_id == parent.waybill.root_id
    assert grandchild.waybill.generation == parent.waybill.generation
    changed = child("room-A", "changed")
    assert changed.id == a.id and changed.waybill.content_hash != a.waybill.content_hash
    assert (a.waybill.parent_id, a.waybill.root_id, a.waybill.generation) == (parent.id, "content", 2)
    assert a.receipt == Receipt(route=("relay",)) and Parcel.model_validate_json(a.model_dump_json()) == a
    with pytest.raises(ValueError):
        _ = child("", "body")


async def test_batch_commit_and_replay_preserve_positions_and_wake_once() -> None:
    registry = Registry()
    visited: list[str] = []

    @registry.register("send", channel="delivery", kind="report", resource=lambda _: "room")
    async def send(p: Parcel) -> None:
        visited.append(p.id)

    store = MemoryStore(registry.resources)
    service = Courier(store, registry, logger=logger, automated=False)
    a, b = (_parent().derive(address="send", kind="report", variant=v, payload=v) for v in ("A", "B"))
    with anyio.fail_after(4):
        async with anyio.create_task_group() as host:
            await service.start(host)
            with patch.object(service, "wake", wraps=service.wake) as wake:
                assert await service.post_many((b, a, b)) == (
                    EnqueueOutcome.ENQUEUED,
                    EnqueueOutcome.ENQUEUED,
                    EnqueueOutcome.ALREADY_EXISTS,
                )
                assert await service.post_many((a, b)) == (EnqueueOutcome.ALREADY_EXISTS,) * 2
                assert await service.post_many(()) == ()
                wake.assert_called_once_with()
            for _ in range(2):
                done = service.subscribe_wakeup()
                assert await service.dispatch_one()
                await done()
            host.cancel_scope.cancel()
    assert visited == [b.id, a.id]


async def test_batch_admission_rolls_back_earlier_new_rows_on_late_rejection_or_fault() -> None:
    parent = _parent()

    def select(p: Parcel) -> str:
        if p.payload == "private provider fault":
            raise OSError("selector")
        return "room"

    store = MemoryStore({Route("send", "report"): select})
    first = parent.derive(address="send", kind="report", variant="1", payload="first")
    conflict = parent.derive(address="send", kind="report", variant="1", payload="different")
    fault = parent.derive(address="send", kind="report", variant="2", payload="private provider fault")
    for bad, error in ((conflict, ParcelConflictError), (fault, OSError)):
        with pytest.raises(error):
            _ = await store.enqueue_many((first, bad))
        assert await store.lane("room") is None and await store.parcel_status([first.id]) == {first.id: None}
    with pytest.raises(StoreError, match="transaction"):
        _ = await store.enqueue_many((first,), connection=Mock(spec=AsyncConnection))
    with pytest.raises(TypeError, match="tuple"):
        _ = await store.enqueue_many(iter((first,)))  # pyright: ignore[reportArgumentType]


async def test_relay_reentry_deduplicates_an_existing_child_and_atomically_settles_the_sibling() -> None:
    parent = _parent()
    store = MemoryStore({Route("relay", "report"): lambda _: "source", Route("send", "report"): lambda _: "room"})

    def children() -> tuple[Parcel, ...]:
        return tuple(parent.derive(address="send", kind="report", variant=v, payload=v) for v in ("B", "A"))

    existing = children()[1]
    _ = await store.enqueue(existing)
    _ = await store.enqueue(parent)
    handoff = Settlement(parent.model_copy(update={"receipt": Receipt(state=Delivered())}), children())
    _ = await store.settle(handoff)
    assert (await store.read(existing.id)).parcel == existing
    lane = await store.lane("room")
    assert lane is not None and lane.head == existing.id
    _ = await store.settle(Settlement(existing.model_copy(update={"receipt": Receipt(state=Delivered())})))
    lane = await store.lane("room")
    assert lane is not None and lane.head == handoff.produced[0].id
