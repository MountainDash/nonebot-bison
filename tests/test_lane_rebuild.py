"""重建信道投影的每条路径：资源期限独立保留，退避、错误与尝试历史取自当前 head 的凭据。"""

from datetime import UTC, datetime, timedelta

import pytest

from courier.parcel import Dead, Delivered, Delivering, ErrorKind, Failure, Parcel, Receipt
from courier.station import ResourceSelector, Route
from courier.store import Lane, ParcelStatus, ReceiptStatus, Settlement
from tests.stores import BackendStore, StoreFactory

_SEND = Route("send", "post")
_RESOURCES: dict[Route, ResourceSelector] = {_SEND: lambda _: "room"}
_UNTIL = datetime(2030, 1, 1, tzinfo=UTC) + timedelta(minutes=5)
_BACKOFF = _UNTIL + timedelta(minutes=5)
_FAILURE = Failure(kind=ErrorKind.TRANSIENT, message="timeout")
_HEAD = Lane("room", "room", "second", _BACKOFF, 2, _FAILURE, resource_available_at=_UNTIL)
_EMPTY = Lane("room", "room", resource_available_at=_UNTIL)


def _parcel(id_: str) -> Parcel:
    return Parcel.new(id=id_, address=_SEND.address, kind=_SEND.kind, payload=id_)


def _projected(id_: str) -> Parcel:
    """A waiting parcel whose receipt carries an attempt, a failure and a backoff of its own."""
    return Parcel.new(
        id=id_,
        address=_SEND.address,
        kind=_SEND.kind,
        payload=id_,
        receipt=Receipt(state=Delivering(next_attempt_at=_BACKOFF), attempts={_SEND.address: 2}, last_failure=_FAILURE),
    )


def _settled(parcel: Parcel) -> Parcel:
    receipt = parcel.receipt.model_copy(update={"state": Delivered()})
    return parcel.model_copy(update={"receipt": receipt})


@pytest.fixture
async def backed_off_head(factory: StoreFactory) -> BackendStore:
    store = factory(_RESOURCES)
    first, second = _parcel("first"), _projected("second")
    _ = await store.enqueue_many((first, second))
    assert await store.settle(Settlement(_settled(first), resource_available_at=_UNTIL)) == ParcelStatus(
        ReceiptStatus.DELIVERED
    )
    assert await store.lane("room") == _HEAD
    return store


async def test_settling_the_last_head_only_clears_its_parcel_projection(backed_off_head: BackendStore) -> None:
    store = backed_off_head
    second = (await store.read("second")).parcel
    assert await store.settle(Settlement(_settled(second))) == ParcelStatus(ReceiptStatus.DELIVERED)
    assert await store.lane("room") == _EMPTY


async def test_enqueue_preserves_the_waiting_heads_own_history(backed_off_head: BackendStore) -> None:
    _ = await backed_off_head.enqueue(_parcel("third"))
    assert await backed_off_head.lane("room") == _HEAD


async def test_holding_then_resuming_restores_the_heads_history_and_resource_wait(
    backed_off_head: BackendStore,
) -> None:
    store = backed_off_head
    await store.set_held("second", held=True)
    assert await store.lane("room") == _EMPTY
    await store.set_held("second", held=False)
    assert await store.lane("room") == _HEAD


async def test_redelivery_behind_a_waiting_head_preserves_its_projection(backed_off_head: BackendStore) -> None:
    store = backed_off_head
    dead = _parcel("dead").model_copy(update={"receipt": Receipt(state=Dead())})
    _ = await store.enqueue(dead)
    _ = await store.requeue(dead.id, new_id="g1", requeue_from="send", route=_SEND, payload="again", now=_UNTIL)
    assert await store.lane("room") == _HEAD


async def test_recovering_an_execution_projects_its_own_receipt_and_keeps_the_resource_wait(
    backed_off_head: BackendStore,
) -> None:
    store = backed_off_head
    begun = await store.begin_attempt("second", now=_BACKOFF)
    assert begun is not None
    # Marking an execution keeps the parcel's own backoff; it does not clear it.
    assert begun.receipt.state == Delivering(phase="executing", next_attempt_at=_BACKOFF)

    assert await store.recover_interrupted({_SEND: True}) == ("second",)

    assert await store.lane("room") == _HEAD
    # Recovery records the unknown outcome, not a failure: the attempt count, error and backoff are untouched.
    recovered = (await store.read("second")).parcel.receipt
    assert recovered.outcome_unknown and recovered.attempts == {_SEND.address: 2}
    assert recovered.last_failure == _FAILURE and recovered.state == Delivering(next_attempt_at=_BACKOFF)
