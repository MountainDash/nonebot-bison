import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from unittest.mock import Mock, patch

import anyio
import pytest
from loguru import logger
from sqlalchemy.ext.asyncio import AsyncConnection

from courier import Courier
from courier.parcel import (
    Cancelled,
    Dead,
    Delivered,
    Delivering,
    Dropped,
    ErrorKind,
    Failure,
    JsonValue,
    Parcel,
    Receipt,
)
from courier.presets.memory_store import MemoryStore
from courier.station import Registry, Route, StationFailure
from courier.store import DeadLetter, EnqueueOutcome, ParcelConflictError, Settlement, Store, StoredParcel, StoreError

_NOW = datetime(2040, 3, 10, tzinfo=UTC)
_SEND = Route("send:chat", "outbound")
_RENDER = Route("render:basic", "report")


def _original() -> Parcel:
    return Parcel.new(
        id="failed",
        address=_SEND.address,
        kind=_SEND.kind,
        payload="old artifact",
        parent_id="renderer",
        root_id="report:42",
        metadata={"account": "old"},
        receipt=Receipt(
            state=Dead(),
            route=("parse", _SEND.address),
            attempts={_SEND.address: 3},
            last_failure=Failure(kind=ErrorKind.TRANSIENT, message="timeout"),
            outcome_unknown=True,
        ),
    )


def test_repack_builds_a_detached_candidate_with_host_inputs_and_source_lineage() -> None:
    old = _original()
    letter = DeadLetter.from_parcel(old)
    metadata: dict[str, JsonValue] = {"account": "rotated"}
    candidate = letter.repack(
        new_id="new",
        requeue_from="render",
        route=_RENDER,
        payload={"report": 42},
        metadata=metadata,
        content_hash="host:report:42",
        now=_NOW,
    )
    metadata.clear()
    assert candidate == Parcel.new(
        id="new",
        address=_RENDER.address,
        kind=_RENDER.kind,
        payload={"report": 42},
        metadata={"account": "rotated"},
        content_hash="host:report:42",
        root_id="new",
        retry_of=old.id,
        generation=1,
        requeue_from="render",
        created_at=_NOW,
    )
    assert candidate.receipt == Receipt() and candidate.waybill.parent_id is None
    assert Parcel.model_validate_json(candidate.model_dump_json()) == candidate
    assert letter.requeued_to is None and letter.outcome_unknown


async def test_concurrent_requeue_commits_one_successor_and_returns_its_detached_snapshot() -> None:
    selected: list[str] = []

    def select(parcel: Parcel) -> str:
        selected.append(parcel.id)
        return f"account:{parcel.metadata['account']}"

    store = MemoryStore({_SEND: select, _RENDER: select})
    boundary: Store[Parcel] = store
    old = _original()
    _ = await boundary.enqueue(old)
    before = await store.dead_letter(old.id)
    assert before is not None and before.stage == _SEND and before.attempt_count == 3 and before.outcome_unknown
    metadata: dict[str, JsonValue] = {"account": "rotated"}
    requests = partial(boundary.requeue, old.id, now=_NOW, metadata=metadata)
    first, racing = await asyncio.gather(
        requests(new_id="new-render", requeue_from="render", route=_RENDER, payload={"report": 42}),
        requests(new_id="new-send", requeue_from="send", route=_SEND, payload="old artifact", content_hash="host:42"),
    )
    assert first == racing
    loser = "new-send" if first.id == "new-render" else "new-render"
    if first.id == "new-render":
        assert (first.waybill.requeue_from, Route.from_waybill(first.waybill), first.payload) == (
            "render",
            _RENDER,
            {"report": 42},
        )
    else:
        assert first.id == "new-send" and first.waybill.content_hash == "host:42"
        assert (first.waybill.requeue_from, Route.from_waybill(first.waybill), first.payload) == (
            "send",
            _SEND,
            "old artifact",
        )
    assert selected == [old.id, first.id]
    assert await store.dead_letter(old.id) == replace(before, requeued_to=first.id)
    assert await store.read(old.id) == StoredParcel(old, "account:old")
    assert await boundary.parcel_status([loser]) == {loser: None}
    expected = first.model_copy(deep=True)
    first.metadata.clear()
    metadata.clear()
    assert await store.read(first.id) == StoredParcel(expected, "account:rotated")

    finished = expected.model_copy(
        update={
            "receipt": Receipt(
                state=Dead(), last_failure=Failure(kind=ErrorKind.CREDENTIAL, message="credential rejected")
            )
        }
    )
    _ = await boundary.settle(Settlement(finished))
    # Even invalid new inputs must not cause another candidate to be built or a resource to be selected.
    assert await requests(new_id=loser, requeue_from="", route=Route("missing", "report"), payload=None) == finished
    assert selected == [old.id, first.id]
    second = await boundary.requeue(
        first.id,
        new_id="g2",
        requeue_from="render",
        route=_RENDER,
        payload={"report": 42},
        metadata={"account": "refreshed"},
        now=_NOW + timedelta(days=1),
    )
    assert (second.waybill.retry_of, second.waybill.generation, second.waybill.root_id) == (first.id, 2, second.id)
    assert await store.dead_letter(old.id) == replace(before, requeued_to=first.id)


async def test_failed_or_colliding_new_root_leaves_the_dead_letter_available() -> None:
    store = MemoryStore({_SEND: lambda _: "send", _RENDER: lambda _: "render"})
    old = _original()
    _ = await store.enqueue(old)
    before = await store.dead_letter(old.id)
    assert before is not None and before.requeued_to is None
    with pytest.raises(StoreError, match="unused parcel id"):
        _ = await store.requeue(
            old.id, new_id=old.id, requeue_from="render", route=_RENDER, payload=old.payload, now=_NOW
        )
    with pytest.raises(ParcelConflictError):
        _ = await store.requeue(old.id, new_id=old.id, requeue_from="render", route=_RENDER, payload=None, now=_NOW)
    with pytest.raises(StoreError, match="unregistered"):
        _ = await store.requeue(
            old.id, new_id="g1", requeue_from="render", route=Route("render:missing", "report"), payload=None, now=_NOW
        )
    with pytest.raises(StoreError, match="transaction"):
        _ = await store.requeue(
            old.id,
            new_id="g1",
            requeue_from="render",
            route=_RENDER,
            payload={"report": 42},
            now=_NOW,
            connection=Mock(spec=AsyncConnection),
        )
    with (
        patch("courier.presets.memory_store._State.project", side_effect=OSError("lane write failed")),
        pytest.raises(OSError),
    ):
        _ = await store.requeue(
            old.id, new_id="g1", requeue_from="render", route=_RENDER, payload={"report": 42}, now=_NOW
        )
    assert await store.dead_letter(old.id) == before
    assert await store.parcel_status(["g1"]) == {"g1": None}
    assert await store.lane("render") is None
    new = await store.requeue(
        old.id, new_id="g1", requeue_from="render", route=_RENDER, payload={"report": 42}, now=_NOW
    )
    assert await store.read(new.id) == StoredParcel(new, "render")


@pytest.mark.parametrize("state", [Delivering(), Cancelled(), Dropped(), Delivered()])
async def test_only_a_dead_letter_can_authorize_redelivery(state: Delivering | Cancelled | Dropped | Delivered) -> None:
    store = MemoryStore({_SEND: lambda _: "room", _RENDER: lambda _: "render"})
    other = _original().model_copy(update={"receipt": Receipt(state=state)})
    _ = await store.enqueue(other)
    for id_ in ("absent", other.id):
        with pytest.raises(StoreError, match="dead letter"):
            _ = await store.requeue(
                id_, new_id="g1", requeue_from="render", route=_RENDER, payload={"report": 42}, now=_NOW
            )
    assert await store.parcel_status(["g1"]) == {"g1": None}
    assert (await store.read(other.id)).parcel == other


async def test_intake_and_relay_cannot_open_another_generation_for_the_same_dead_letter() -> None:
    store = MemoryStore({_SEND: lambda _: "room", _RENDER: lambda _: "render"})
    old = _original()
    _ = await store.enqueue(old)
    new = await store.requeue(
        old.id, new_id="g1", requeue_from="render", route=_RENDER, payload={"report": 42}, now=_NOW
    )
    assert await store.enqueue(new) is EnqueueOutcome.ALREADY_EXISTS
    extra = new.model_copy(update={"id": "extra", "waybill": new.waybill.model_copy(update={"root_id": "extra"})})
    with pytest.raises(StoreError, match="requeue"):
        _ = await store.enqueue(extra)
    parent = new.model_copy(update={"receipt": Receipt(state=Delivered())})
    _ = await store.settle(Settlement(parent, (extra,)))
    letter = await store.dead_letter(new.id)
    assert letter is not None and letter.last_failure is not None and letter.last_failure.kind is ErrorKind.PERMANENT
    assert await store.parcel_status([extra.id]) == {extra.id: None}
    assert (
        await store.requeue(old.id, new_id="g1", requeue_from="render", route=_RENDER, payload={"report": 42}, now=_NOW)
        == (await store.read(new.id)).parcel
    )


async def test_courier_wakes_the_scheduler_only_after_admitting_a_redelivery() -> None:
    old = _original().model_copy(update={"receipt": Receipt()})
    registry = Registry()
    calls: list[str] = []
    now = _NOW
    interval = timedelta(minutes=2)

    async def accept(parcel: Parcel) -> None:
        calls.append(parcel.id)
        if parcel.waybill.address == _SEND.address:
            raise StationFailure(ErrorKind.CREDENTIAL, outcome_unknown=False)

    for route in (_SEND, _RENDER):
        registry.register(
            route.address, accept, kind=route.kind, channel="room", resource=lambda _: "room", min_interval=interval
        )
    store = MemoryStore(registry.resources)
    courier = Courier(store, registry, logger=logger, now=lambda: now, automated=False)
    with pytest.raises(RuntimeError, match="not ready"):
        _ = await courier.requeue(old.id, new_id="g1", requeue_from="render", route=_RENDER, payload={"report": 42})
    with anyio.fail_after(3):
        async with anyio.create_task_group() as host:
            await courier.start(host)
            _ = await courier.post(old)
            failed = courier.subscribe_wakeup()
            assert await courier.dispatch_one()
            await failed()
            original_receipt = (await store.read(old.id)).parcel.receipt
            assert original_receipt.state == Dead() and original_receipt.attempts == {_SEND.address: 1}
            assert await courier.next_due_at() is None
            notified = anyio.Event()
            wait = courier.subscribe_wakeup()

            async def observe() -> None:
                await wait()
                notified.set()

            _ = host.start_soon(observe)
            with pytest.raises(StoreError):
                _ = await courier.requeue(
                    "absent", new_id="g1", requeue_from="render", route=_RENDER, payload={"report": 42}
                )
            await anyio.wait_all_tasks_blocked()
            assert not notified.is_set()
            successor = await courier.requeue(
                old.id, new_id="g1", requeue_from="render", route=_RENDER, payload={"report": 42}
            )
            await notified.wait()
            assert successor.waybill.created_at == _NOW and successor.receipt == Receipt()
            assert await courier.next_due_at() == _NOW + interval and not await courier.dispatch_one()
            now += interval
            settled = courier.subscribe_wakeup()
            assert await courier.dispatch_one()
            await settled()
            assert (await store.read(old.id)).parcel.receipt == original_receipt
            host.cancel_scope.cancel()
    assert calls == [old.id, "g1"] and (await store.read("g1")).parcel.receipt.state == Delivered()
    letter = await store.dead_letter(old.id)
    assert letter is not None and letter.requeued_to == "g1" and letter.attempt_count == 1
    assert letter.last_failure is not None and letter.last_failure.kind is ErrorKind.CREDENTIAL
