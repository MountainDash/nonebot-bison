from datetime import UTC, datetime, timedelta
from typing import Literal

import pytest

from courier.parcel import Delivered, Delivering, ErrorKind, Failure, Parcel, Receipt, ReceiptStatus
from courier.station import Route
from courier.store import ParcelStatus, Settlement
from tests.stores import StoreFactory


def _parcel(id_: str, *, address: str = "send", kind: str = "post", receipt: Receipt | None = None) -> Parcel:
    return Parcel.new(id=id_, address=address, kind=kind, payload=None, receipt=receipt)


def _delivered(parcel: Parcel) -> Parcel:
    receipt = parcel.receipt.model_copy(update={"state": Delivered()})
    return parcel.model_copy(update={"receipt": receipt})


async def test_shared_resource_settles_in_admission_order_and_projects_each_heads_own_receipt(
    factory: StoreFactory,
) -> None:
    store = factory({Route("send", "post"): lambda _: "shared", Route("relay", "post"): lambda _: "shared"})
    assert await store.lane("shared") is None
    first_failure = Failure(kind=ErrorKind.TRANSIENT, message="timeout")
    second_failure = Failure(kind=ErrorKind.TRANSIENT, message="disconnected")
    c = _parcel("a", receipt=Receipt(attempts={"relay": 1}))
    b = _parcel("m", address="relay", receipt=Receipt(attempts={"send": 3, "relay": 1}, last_failure=second_failure))
    a = _parcel("z", receipt=Receipt(attempts={"send": 2}, last_failure=first_failure))
    for parcel in (a, b, c):
        _ = await store.enqueue(parcel)

    for parcel, count, failure in ((a, 2, first_failure), (b, 1, second_failure), (c, 0, None)):
        lane = await store.lane("shared")
        assert lane is not None
        assert (lane.resource, lane.head) == ("shared", parcel.id)
        assert (lane.attempt_count, lane.last_failure) == (count, failure)
        assert await store.settle(Settlement(_delivered(parcel))) == ParcelStatus(ReceiptStatus.DELIVERED)


@pytest.mark.parametrize(
    ("phase_of_b", "order_after_resume"),
    [("waiting", ("A", "B", "C")), ("executing", ("B", "A", "C"))],
)
async def test_resuming_restores_position_without_preempting_an_executing_head(
    factory: StoreFactory, phase_of_b: Literal["waiting", "executing"], order_after_resume: tuple[str, ...]
) -> None:
    store = factory({Route("send", "post"): lambda _: "shared"})
    parcels = {
        "A": _parcel("A"),
        "B": _parcel("B", receipt=Receipt(state=Delivering(phase=phase_of_b))),
        "C": _parcel("C"),
    }
    _ = await store.enqueue(parcels["A"])
    await store.set_held("A", held=True)
    _ = await store.enqueue(parcels["B"])
    _ = await store.enqueue(parcels["C"])
    lane = await store.lane("shared")
    assert lane is not None and lane.head == "B"

    await store.set_held("A", held=False)
    for id_ in order_after_resume:
        lane = await store.lane("shared")
        assert lane is not None and lane.head == id_
        _ = await store.settle(Settlement(_delivered(parcels[id_])))


async def test_resource_deadline_survives_head_changes_and_an_empty_lane_but_not_across_resources(
    factory: StoreFactory,
) -> None:
    store = factory({Route("send", "post"): lambda _: "shared", Route("send", "notice"): lambda _: "other"})
    early = datetime(2030, 1, 1, tzinfo=UTC)
    resource_until = early + timedelta(minutes=5)
    late = early + timedelta(minutes=10)
    a = _parcel("A")
    b = _parcel("B", receipt=Receipt(state=Delivering(next_attempt_at=late)))
    c = _parcel("C", receipt=Receipt(state=Delivering(next_attempt_at=early)))
    other = _parcel("X", kind="notice")
    for parcel in (a, b, c, other):
        _ = await store.enqueue(parcel)

    _ = await store.settle(Settlement(_delivered(a), resource_available_at=resource_until))
    lane = await store.lane("shared")
    assert lane is not None
    assert (lane.head, lane.resource_available_at, lane.next_attempt_at) == (b.id, resource_until, late)
    independent = await store.lane("other")
    assert independent is not None
    assert (independent.head, independent.resource_available_at, independent.next_attempt_at) == (other.id, None, None)

    _ = await store.settle(Settlement(_delivered(b), resource_available_at=early))
    lane = await store.lane("shared")
    assert lane is not None
    assert (lane.head, lane.resource_available_at, lane.next_attempt_at) == (c.id, resource_until, resource_until)

    _ = await store.settle(Settlement(_delivered(c), resource_available_at=None))
    lane = await store.lane("shared")
    assert lane is not None
    assert (lane.head, lane.resource_available_at, lane.next_attempt_at) == (None, resource_until, None)

    _ = await store.enqueue(_parcel("D"))
    lane = await store.lane("shared")
    assert lane is not None
    assert (lane.head, lane.resource_available_at, lane.next_attempt_at) == ("D", resource_until, resource_until)
    independent = await store.lane("other")
    assert independent is not None
    assert (independent.head, independent.resource_available_at, independent.next_attempt_at) == (other.id, None, None)
