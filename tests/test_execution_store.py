from datetime import UTC, datetime, timedelta
from types import MappingProxyType
from unittest.mock import patch

import pytest

from courier.parcel import Delivered, Delivering, ErrorKind, Failure, Parcel, Receipt
from courier.presets.memory_store import MemoryStore
from courier.station import ResourceSelector, Route
from courier.store import EnqueueOutcome, Settlement, StoreError, WaitingHead

NOW = datetime(2030, 1, 1, tzinfo=UTC)


def _parcel(id_: str, *, address: str = "send", receipt: Receipt | None = None) -> Parcel:
    return Parcel.new(id=id_, address=address, kind="post", payload=[id_], receipt=receipt)


def _deliver(parcel: Parcel) -> Parcel:
    return parcel.model_copy(update={"receipt": parcel.receipt.model_copy(update={"state": Delivered()})})


async def test_begin_rechecks_selection_and_deadlines_before_publishing_an_isolated_execution() -> None:
    store = MemoryStore({Route("send", "post"): lambda _: "shared"})
    due = NOW + timedelta(minutes=1)
    first = _parcel("first")
    second = _parcel("second", receipt=Receipt(route=("relay",), attempts={"relay": 2}))
    for parcel in (first, second):
        _ = await store.enqueue(parcel)
    assert await store.waiting_heads() == (WaitingHead("shared", first.id, None),)
    with pytest.raises(ValueError, match="timezone-aware"):
        _ = await store.begin_attempt(first.id, now=NOW.replace(tzinfo=None))
    assert await store.begin_attempt("missing", now=NOW) is None
    assert await store.begin_attempt(second.id, now=NOW) is None
    await store.set_held(first.id, held=True)
    assert await store.begin_attempt(first.id, now=NOW) is None
    await store.set_held(first.id, held=False)
    _ = await store.settle(Settlement(_deliver(first), resource_available_at=due))
    assert await store.begin_attempt(first.id, now=due) is None
    assert await store.waiting_heads() == (WaitingHead("shared", second.id, due),)
    assert await store.begin_attempt(second.id, now=NOW) is None
    assert (await store.read(second.id)).parcel == second

    attempted = await store.begin_attempt(second.id, now=due)
    assert attempted is not None and attempted.receipt.state == Delivering(phase="executing")
    assert attempted.receipt.route == ("relay", "send") and attempted.receipt.attempts == {"relay": 2}
    assert await store.begin_attempt(second.id, now=due) is None
    assert await store.waiting_heads() == ()
    assert isinstance(attempted.payload, list)
    attempted.payload.append("local edit")
    attempted.receipt.attempts.clear()
    stored = (await store.read(second.id)).parcel
    assert stored.payload == ["second"] and stored.receipt.attempts == {"relay": 2}

    later = due + timedelta(seconds=5)
    backoff = stored.receipt.model_copy(update={"state": Delivering(next_attempt_at=later)})
    _ = await store.settle(Settlement(stored.model_copy(update={"receipt": backoff})))
    assert await store.waiting_heads() == (WaitingHead("shared", second.id, later),)
    assert await store.begin_attempt(second.id, now=due) is None
    retry = await store.begin_attempt(second.id, now=later)
    assert retry is not None and retry.receipt.route == ("relay", "send")
    assert retry.receipt.state == Delivering(phase="executing", next_attempt_at=later)
    assert retry.receipt.attempts == {"relay": 2}


async def test_failed_execution_marker_is_not_visible_and_consumes_no_route_or_attempt() -> None:
    store = MemoryStore({Route("send", "post"): lambda _: "shared"})
    parcel = _parcel("p")
    _ = await store.enqueue(parcel)
    previous = await store.waiting_heads()
    with (
        patch("courier.presets.memory_store._State.project", side_effect=OSError("storage fault")),
        pytest.raises(OSError),
    ):
        _ = await store.begin_attempt(parcel.id, now=NOW)
    assert (await store.read(parcel.id)).parcel == parcel
    assert await store.waiting_heads() == previous


async def test_recovery_is_atomic_sticky_and_restores_the_original_admission_order() -> None:
    store = MemoryStore(
        {Route(address, "post"): lambda p: p.waybill.address for address in ("send", "render", "parse")}
    )
    a = _parcel("A")
    _ = await store.enqueue(a)
    await store.set_held(a.id, held=True)
    assert not await store.waiting_heads()
    history = Receipt(
        state=Delivering(next_attempt_at=NOW),
        route=("relay",),
        attempts={"send": 1},
        last_failure=Failure(kind=ErrorKind.TRANSIENT, message="previous failure"),
    )
    b = _parcel("B", receipt=history)
    c = _parcel("C", address="render", receipt=Receipt(outcome_unknown=True))
    d = _parcel("D", address="parse")
    for parcel in (b, c, d):
        _ = await store.enqueue(parcel)
    sending = await store.begin_attempt(b.id, now=NOW)
    rendering = await store.begin_attempt(c.id, now=NOW)
    parsing = await store.begin_attempt(d.id, now=NOW)
    assert sending is not None and rendering is not None and parsing is not None
    await store.set_held(a.id, held=False)
    assert not await store.waiting_heads()
    with pytest.raises(StoreError, match="unknown route"):
        _ = await store.recover_interrupted({Route("send", "post"): True, Route("render", "other kind"): False})
    assert (await store.read(b.id)).parcel == sending
    assert (await store.read(c.id)).parcel == rendering
    assert (await store.read(d.id)).parcel == parsing
    assert not await store.waiting_heads()

    flags = {
        Route("send", "post"): True,
        Route("render", "post"): False,
        Route("parse", "post"): False,
    }
    restored = await store.recover_interrupted(flags)
    assert sorted(restored) == [b.id, c.id, d.id]
    recovered = (await store.read(b.id)).parcel.receipt
    assert recovered == history.model_copy(update={"route": ("relay", "send"), "outcome_unknown": True})
    assert (await store.read(c.id)).parcel.receipt == Receipt(route=("render",), outcome_unknown=True)
    assert (await store.read(d.id)).parcel.receipt == Receipt(route=("parse",))
    assert {head.parcel_id for head in await store.waiting_heads()} == {a.id, c.id, d.id}
    assert await store.recover_interrupted({}) == ()
    assert (await store.read(b.id)).parcel.receipt == recovered
    _ = await store.settle(Settlement(_deliver(a)))
    resumed = await store.begin_attempt(b.id, now=NOW)
    assert resumed is not None and resumed.receipt.route == recovered.route and resumed.receipt.outcome_unknown


async def test_memory_store_retains_a_registry_resource_view_but_snapshots_an_ordinary_mapping() -> None:
    selectors: dict[Route, ResourceSelector] = {}
    live = MemoryStore(MappingProxyType(selectors))
    copied = MemoryStore(selectors)
    selectors[Route("send", "post")] = lambda _: "shared"
    parcel = _parcel("p")
    assert await live.enqueue(parcel) is EnqueueOutcome.ENQUEUED
    with pytest.raises(StoreError):
        _ = await copied.enqueue(parcel)
