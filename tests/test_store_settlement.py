from dataclasses import replace
from datetime import UTC, datetime

import pytest

from courier.parcel import Cancelled, Dead, Delivered, Delivering, Dropped, ErrorKind, Failure, Parcel, Receipt
from courier.station import Route
from courier.store import ParcelStatus, ReceiptStatus, Settlement, Store, StoredParcel, StoreError
from tests.stores import BackendStore, Faults, StoreFactory


def _parcel(id_: str, *, address: str = "relay", kind: str = "post", receipt: Receipt | None = None) -> Parcel:
    return Parcel.new(id=id_, address=address, kind=kind, payload={"id": id_}, receipt=receipt)


def _with_receipt(parcel: Parcel, receipt: Receipt) -> Parcel:
    return parcel.model_copy(update={"receipt": receipt})


def _store(factory: StoreFactory) -> BackendStore:
    return factory({Route("relay", "post"): lambda _: "source", Route("send", "report"): lambda _: "out"})


def _children(count: int = 7) -> tuple[Parcel, ...]:
    return tuple(_parcel(f"c{i}", address="send", kind="report") for i in range(1, count + 1))


async def test_settlement_publishes_parent_with_ordered_children_but_never_rewrites_a_replay(
    factory: StoreFactory,
) -> None:
    store = _store(factory)
    boundary: Store[Parcel] = store
    parent, follower = _parcel("first"), _parcel("next")
    children = _children()[:2]
    for parcel in (parent, follower, children[0]):
        _ = await boundary.enqueue(parcel)
    replay = children[0].model_copy(update={"metadata": {"from": "replay"}})
    updated = _with_receipt(parent, Receipt(state=Delivered(), route=("relay",), attempts={"relay": 1}))
    returned = updated.model_copy(update={"payload": "local edit", "metadata": {"local": True}})
    assert await boundary.settle(Settlement(returned, (replay, children[1], children[1]))) == ParcelStatus(
        ReceiptStatus.DELIVERED
    )
    assert (await store.read(parent.id)).parcel == updated
    assert (await store.read(children[0].id)).parcel == children[0]
    admitted = (await store.read(children[1].id)).parcel
    assert admitted.waybill.parent_id == parent.id and admitted.waybill.root_id == parent.waybill.root_id
    assert admitted.payload == children[1].payload and admitted.receipt.route == ("relay",)
    for resource, head in [("source", follower.id), ("out", children[0].id)]:
        lane = await store.lane(resource)
        assert lane is not None and lane.head == head
    _ = await store.settle(Settlement(_with_receipt(children[0], Receipt(state=Delivered()))))
    lane = await store.lane("out")
    assert lane is not None and lane.head == children[1].id


async def test_dead_child_does_not_undo_the_handoff_or_stop_its_sibling(factory: StoreFactory) -> None:
    store = factory(
        {
            Route("relay", "post"): lambda _: "source",
            Route("send", "report"): lambda p: f"dest:{p.metadata['destination']}",
        }
    )
    parent = _parcel("post")
    a, b = (
        Parcel.new(
            id=f"send:{dest}",
            address="send",
            kind="report",
            payload="news",
            metadata={"destination": dest},
            parent_id=parent.id,
            root_id=parent.waybill.root_id,
        )
        for dest in ("A", "B")
    )
    _ = await store.enqueue(parent)
    handoff = _with_receipt(parent, Receipt(state=Delivered()))
    assert await store.settle(Settlement(handoff, (a, b))) == ParcelStatus(ReceiptStatus.DELIVERED)

    failure = Failure(kind=ErrorKind.PERMANENT, message="destination unavailable")
    assert await store.settle(
        Settlement(_with_receipt(a, Receipt(state=Dead(), last_failure=failure)))
    ) == ParcelStatus(ReceiptStatus.DEAD)
    assert await store.parcel_status([parent.id, a.id, b.id]) == {
        parent.id: ParcelStatus(ReceiptStatus.DELIVERED),
        a.id: ParcelStatus(ReceiptStatus.DEAD),
        b.id: ParcelStatus(ReceiptStatus.DELIVERING),
    }
    assert await store.settle(Settlement(_with_receipt(b, Receipt(state=Delivered())))) == ParcelStatus(
        ReceiptStatus.DELIVERED
    )
    assert (await store.read(parent.id)).parcel == handoff


async def test_settlement_audits_a_child_produced_dead_and_allows_its_redelivery(factory: StoreFactory) -> None:
    store = _store(factory)
    parent = _parcel("parent")
    stage = Route("send", "report")
    failure = Failure(kind=ErrorKind.PERMANENT, message="destination unavailable")
    child = _parcel(
        "child", address=stage.address, kind=stage.kind, receipt=Receipt(state=Dead(), last_failure=failure)
    )
    _ = await store.enqueue(parent)
    handoff = Settlement(_with_receipt(parent, Receipt(state=Delivered())), (child,))
    assert await store.settle(handoff) == ParcelStatus(ReceiptStatus.DELIVERED)

    letter = await store.dead_letter(child.id)
    assert letter is not None
    assert letter.parcel_id == child.id and letter.waybill.parent_id == parent.id
    assert (letter.stage, letter.route, letter.last_failure, letter.successor_id) == (
        stage,
        ("relay",),
        failure,
        None,
    )

    successor = await store.redeliver(
        child.id,
        new_id="child:g1",
        restart_at="send",
        route=stage,
        payload=child.payload,
        now=datetime(2030, 1, 1, tzinfo=UTC),
    )
    assert (
        successor.id == "child:g1" and successor.waybill.redelivery_of == child.id and successor.waybill.generation == 1
    )
    assert await store.dead_letter(child.id) == replace(letter, successor_id=successor.id)
    assert await store.parcel_status([parent.id, child.id, successor.id]) == {
        parent.id: ParcelStatus(ReceiptStatus.DELIVERED),
        child.id: ParcelStatus(ReceiptStatus.DEAD),
        successor.id: ParcelStatus(ReceiptStatus.DELIVERING),
    }


async def test_seventh_output_conflicts_with_stored_parcel_and_rejects_the_entire_batch(factory: StoreFactory) -> None:
    store = _store(factory)
    parent = _parcel("parent", receipt=Receipt(outcome_unknown=True))
    follower = _parcel("follower")
    original = _parcel("stored")
    for parcel in (parent, follower, original):
        _ = await store.enqueue(parcel)
    first_six = _children(6)
    conflict = Parcel.new(id=original.id, address="relay", kind="post", payload="different")
    until = datetime(2026, 12, 3, 12, tzinfo=UTC)
    requested = _with_receipt(parent, Receipt(state=Delivered(), route=("relay",), attempts={"relay": 2}))
    result = await store.settle(Settlement(requested, (*first_six, conflict), resource_available_at=until))

    assert result == ParcelStatus(ReceiptStatus.DEAD)
    receipt = (await store.read(parent.id)).parcel.receipt
    assert isinstance(receipt.state, Dead) and receipt.outcome_unknown
    assert receipt.last_failure is not None and receipt.last_failure.kind is ErrorKind.PERMANENT
    dead = await store.dead_letter(parent.id)
    assert dead is not None and dead.parcel_id == parent.id and dead.waybill == parent.waybill
    assert (dead.route, dead.attempt_count, dead.last_failure) == (("relay",), 2, receipt.last_failure)
    source = await store.lane("source")
    assert source is not None and (source.head, source.resource_available_at) == (follower.id, until)
    assert await store.read(original.id) == StoredParcel(original, "source", "source")
    assert await store.parcel_status([p.id for p in first_six]) == {p.id: None for p in first_six}
    assert await store.lane("out") is None


def _invalid_child() -> Parcel:
    child = _parcel("child", address="send", kind="report")
    child.receipt.attempts["relay"] = -1
    return child


@pytest.mark.parametrize(
    ("outputs", "kind"),
    [
        pytest.param(
            (
                _parcel("child", address="send", kind="report"),
                Parcel.new(id="child", address="send", kind="report", payload="different"),
            ),
            ErrorKind.PERMANENT,
            id="batch-conflict",
        ),
        pytest.param((_parcel("child", address="missing"),), ErrorKind.ROUTING, id="unknown-address"),
        pytest.param((_parcel("child", address="send", kind="post"),), ErrorKind.ROUTING, id="wrong-kind"),
        pytest.param((_invalid_child(),), ErrorKind.PERMANENT, id="invalid-data"),
    ],
)
async def test_rejected_outputs_record_the_failure_kind(
    factory: StoreFactory, outputs: tuple[Parcel, ...], kind: ErrorKind
) -> None:
    store = _store(factory)
    parent = _parcel("parent")
    _ = await store.enqueue(parent)
    requested = _with_receipt(parent, Receipt(state=Delivered()))
    assert await store.settle(Settlement(requested, outputs)) == ParcelStatus(ReceiptStatus.DEAD)
    ids = [child.id for child in outputs]
    assert await store.parcel_status(ids) == dict.fromkeys(ids)
    failure = (await store.read(parent.id)).parcel.receipt.last_failure
    assert failure is not None and failure.kind is kind


@pytest.mark.parametrize("error", [KeyError, ValueError])
async def test_an_exception_from_a_registered_selector_is_not_a_rejected_output(
    factory: StoreFactory, error: type[Exception]
) -> None:
    def resource(parcel: Parcel) -> str:
        if parcel.id == "c7":
            raise error("private provider failure")
        return "out"

    store = factory({Route("relay", "post"): lambda _: "source", Route("send", "report"): resource})
    parent = _parcel("parent")
    _ = await store.enqueue(parent)
    children = _children()
    with pytest.raises(error, match="private provider failure"):
        _ = await store.settle(Settlement(_with_receipt(parent, Receipt(state=Delivered())), children))
    assert (await store.read(parent.id)).parcel == parent
    assert await store.dead_letter(parent.id) is None and await store.lane("out") is None
    assert all(v is None for v in (await store.parcel_status([p.id for p in children])).values())


@pytest.mark.parametrize(
    ("shape", "failed_write"),
    [
        ("terminal", "parent"),
        ("single", "lane"),
        ("many", "seventh"),
        ("retry", "lane"),
        ("dead", "dead letter"),
        ("rejected", "dead letter"),
        ("rejected", "lane"),
    ],
)
async def test_storage_faults_leave_the_whole_previous_view_intact(
    factory: StoreFactory, faults: Faults, shape: str, failed_write: str
) -> None:
    store = _store(factory)
    parent, follower = _parcel("parent"), _parcel("follower")
    _ = await store.enqueue(parent)
    _ = await store.enqueue(follower)
    before = await store.lane("source")
    until = datetime(2026, 12, 3, tzinfo=UTC)
    receipt = Receipt(state=Delivered())
    children: tuple[Parcel, ...] = ()
    if shape == "single":
        children = _children()[:1]
    elif shape == "many":
        children = _children()
    elif shape == "retry":
        receipt = Receipt(state=Delivering(next_attempt_at=until), attempts={"relay": 1})
    elif shape == "dead":
        receipt = Receipt(state=Dead(), last_failure=Failure(kind=ErrorKind.PERMANENT, message="invalid"))
    elif shape == "rejected":
        children = (*_children()[:6], _parcel("bad", address="missing"))
    settlement = Settlement(_with_receipt(parent, receipt), children, resource_available_at=until)
    # Fail the actual write, after any earlier children have been staged.
    if failed_write == "parent":
        fault = faults.after_row(parent.id)
    elif failed_write == "seventh":
        fault = faults.after_row("c7")
    elif failed_write == "lane":
        fault = faults.after_lane("source")
    else:
        fault = faults.on_dead_letter(parent.id)
    with fault, pytest.raises(OSError, match="storage fault"):
        _ = await store.settle(settlement)
    assert (await store.read(parent.id)).parcel == parent
    assert await store.dead_letter(parent.id) is None
    assert await store.lane("source") == before and await store.lane("out") is None
    assert all(v is None for v in (await store.parcel_status([p.id for p in children])).values())
    expected = ReceiptStatus.DEAD if shape == "rejected" else receipt.state.status
    assert await store.settle(settlement) == ParcelStatus(expected)
    assert (await store.parcel_status([parent.id]))[parent.id] == ParcelStatus(expected)
    if shape == "retry":
        assert (await store.read(parent.id)).parcel.receipt == receipt
        lane = await store.lane("source")
        assert lane is not None and (lane.head, lane.next_attempt_at, lane.attempt_count) == (parent.id, until, 1)
    elif shape == "dead":
        dead = await store.dead_letter(parent.id)
        assert dead is not None and dead.last_failure == receipt.last_failure


async def test_not_head_or_altered_parent_never_replaces_a_stored_parcel(factory: StoreFactory) -> None:
    store = _store(factory)
    parent, follower = _parcel("parent"), _parcel("follower")
    _ = await store.enqueue(parent)
    _ = await store.enqueue(follower)
    other_waybill = parent.waybill.model_copy(update={"address": "send"})
    for wrong in (follower, _parcel("missing"), parent.model_copy(update={"waybill": other_waybill})):
        with pytest.raises(StoreError):
            _ = await store.settle(Settlement(_with_receipt(wrong, Receipt(state=Delivered())), _children()))
    with pytest.raises(StoreError):
        _ = await store.settle(Settlement(parent, _children()))
    assert (await store.read(parent.id)).parcel == parent
    assert (await store.read(follower.id)).parcel == follower
    assert await store.lane("out") is None


@pytest.mark.parametrize("state", [Cancelled(), Dropped()])
@pytest.mark.parametrize("receipt", [Receipt(outcome_unknown=True), Receipt(state=Delivering(phase="executing"))])
async def test_management_terminal_status_does_not_hide_uncertain_or_inflight_work(
    factory: StoreFactory, state: Cancelled | Dropped, receipt: Receipt
) -> None:
    store = _store(factory)
    parent = _parcel("parent", receipt=receipt)
    _ = await store.enqueue(parent)
    with pytest.raises(StoreError):
        _ = await store.settle(Settlement(_with_receipt(parent, Receipt(state=state))))
    assert (await store.read(parent.id)).parcel == parent
