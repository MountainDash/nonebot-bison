import pytest

from courier.parcel import Dead, Delivered, ErrorKind, Parcel, Receipt
from courier.station import Route
from courier.store import DEFAULT_DESCENDANT_LIMIT, ParcelStatus, ReceiptStatus, Settlement, Store
from tests.stores import BackendStore, Faults, StoreFactory


def _store(factory: StoreFactory, limit: int | None = None) -> BackendStore:
    return factory({Route(addr, "k"): lambda p: p.waybill.address for addr in "ABCD"}, descendant_limit=limit)


def _root() -> Parcel:
    return Parcel.new(id="p", address="A", kind="k", payload=None)


async def _handoff(store: BackendStore, parcel: Parcel, *children: Parcel) -> None:
    receipt = parcel.receipt.model_copy(update={"state": Delivered()})
    _ = await store.settle(Settlement(parcel.model_copy(update={"receipt": receipt}), children))


def _child(p: Parcel, addr: str, variant: str, *, reset: bool = False) -> Parcel:
    return p.derive(address=addr, kind="k", variant=variant, payload=variant, new_root=reset)


@pytest.mark.parametrize("indirect", [False, True])
async def test_cycle_rejects_all_outputs_even_across_a_budget_reset(factory: StoreFactory, indirect: bool) -> None:
    store, p = _store(factory), _root()
    _ = await store.enqueue(p)
    if indirect:
        middle = _child(p, "B", "new-report", reset=True)
        await _handoff(store, p, middle)
        p = (await store.read(middle.id)).parcel
        assert p.waybill.root_id == middle.id and p.receipt.route == ("A",)
    good = _child(p, "D", "uncommitted")
    loop = Parcel.new(id="loop", address="A", kind="k", payload=None, receipt=Receipt())
    await _handoff(store, p, good, loop)
    letter = await store.dead_letter(p.id)
    assert letter is not None and letter.last_failure is not None and letter.last_failure.kind == ErrorKind.ROUTING
    assert await store.parcel_status([good.id, loop.id]) == {good.id: None, loop.id: None}


async def test_budget_counts_new_descendants_only_and_rolls_back_a_partially_reserved_batch(
    factory: StoreFactory, faults: Faults
) -> None:
    store, p = _store(factory, 3), _root()
    _ = await store.enqueue(p)
    a, b = (_child(p, "B", v) for v in ("1", "2"))
    await _handoff(store, p, a, a, b)
    a, b = (await store.read(a.id)).parcel, (await store.read(b.id)).parcel
    extras = (_child(a, "C", "3"), _child(a, "C", "4"))
    await _handoff(store, a, *extras)
    letter = await store.dead_letter(a.id)
    assert (
        letter is not None and letter.last_failure is not None and letter.last_failure.kind == ErrorKind.FANOUT_EXCEEDED
    )
    assert all(v is None for v in (await store.parcel_status([x.id for x in extras])).values())
    last = _child(b, "D", "last")
    with faults.after_lane("D"), pytest.raises(OSError):
        await _handoff(store, b, last)
    assert (await store.read(b.id)).parcel == b
    await _handoff(store, b, last)
    last = (await store.read(last.id)).parcel
    await _handoff(store, last, _child(last, "C", "overflow"))
    assert isinstance((await store.read(last.id)).parcel.receipt.state, Dead)


async def test_explicit_new_root_uses_its_own_descendant_budget(factory: StoreFactory) -> None:
    store, p = _store(factory, 1), _root()
    _ = await store.enqueue(p)
    report = _child(p, "B", "report", reset=True)
    await _handoff(store, p, report)
    report = (await store.read(report.id)).parcel
    assert report.waybill.parent_id == p.id and report.waybill.root_id == report.id
    next_hop = _child(report, "C", "render")
    await _handoff(store, report, next_hop)
    assert (await store.read(next_hop.id)).parcel.waybill.root_id == report.id


async def test_default_budget_accepts_two_hundred_two_hop_subscriptions(factory: StoreFactory) -> None:
    store = factory({Route(addr, "k"): lambda p: p.waybill.address for addr in "ABC"})
    p = _root()
    _ = await store.enqueue(p)
    rendered = tuple(_child(p, "B", str(i)) for i in range(200))
    await _handoff(store, p, *rendered)
    for child in rendered:
        admitted = (await store.read(child.id)).parcel
        send = _child(admitted, "C", "send")
        await _handoff(store, admitted, send)
        assert (await store.read(send.id)).parcel.receipt.route == ("A", "B")


@pytest.fixture
def default_store(factory: StoreFactory) -> Store[Parcel]:
    return factory({Route(addr, "k"): lambda p: p.waybill.address for addr in "ABC"})


async def test_default_store_budget_boundary(default_store: Store[Parcel]) -> None:
    root = _root()
    _ = await default_store.enqueue(root)
    children = tuple(_child(root, "B", str(i)) for i in range(DEFAULT_DESCENDANT_LIMIT))
    delivered = Receipt(state=Delivered())
    assert await default_store.settle(
        Settlement(root.model_copy(update={"receipt": delivered}), children)
    ) == ParcelStatus(ReceiptStatus.DELIVERED)
    first = children[0]
    extra = _child(first, "C", "over-limit")
    assert await default_store.settle(
        Settlement(first.model_copy(update={"receipt": delivered}), (extra,))
    ) == ParcelStatus(ReceiptStatus.DEAD)
    assert await default_store.parcel_status([extra.id]) == {extra.id: None}
