import json
from collections import Counter
from datetime import UTC, datetime, timedelta
from io import StringIO
from unittest.mock import patch

import anyio
from loguru import logger
from sqlalchemy.ext.asyncio import AsyncConnection

from courier import Courier
from courier.events import DeliverySettled, Event, ExecutionRecovered
from courier.parcel import Dead, Delivered, Delivering, Parcel, Receipt, ReceiptStatus
from courier.station import Registry
from courier.store import ParcelStatus, Settlement
from tests.stores import StoreFactory


async def test_instance_logs_report_only_committed_transport_facts_even_with_a_broken_sink(
    factory: StoreFactory,
) -> None:
    secret = "secret-never-write-this"
    now = datetime(2030, 1, 1, tzinfo=UTC)
    calls: list[str] = []
    failed: list[bool] = []

    async def station(parcel: Parcel) -> Parcel | None:
        calls.append(parcel.id)
        return (
            Parcel.new(id="child", address="missing", kind="post", payload=secret) if parcel.id == "recovered" else None
        )

    def broken_sink(_message: str) -> None:
        raise OSError("observer failed")

    routes = Registry()
    routes.register("send", station, kind="post", channel="room", resource=lambda _: "room", side_effecting=True)
    store = factory(routes.resources)
    begin_attempt = store.begin_attempt
    settle = store.settle

    async def stale_selection(parcel_id: str, *, now: datetime) -> Parcel | None:
        if parcel_id == "flaky":
            return None
        return await begin_attempt(parcel_id, now=now)

    async def fail_one_settle(
        settlement: Settlement[Parcel], *, connection: AsyncConnection | None = None
    ) -> ParcelStatus:
        if settlement.parcel.id == "flaky" and not failed:
            failed.append(True)
            raise OSError(secret)
        return await settle(settlement, connection=connection)

    original = Parcel.new(
        id="recovered",
        address="send",
        kind="post",
        payload=secret,
        metadata={"token": secret},
        receipt=Receipt(state=Delivering(phase="executing")),
    )
    _ = await store.enqueue(original)

    observed: list[Event] = []
    other_events: list[Event] = []

    def observe(event: Event) -> None:
        observed.append(event)
        raise ValueError(secret)

    records = StringIO()
    capture = logger.add(records, serialize=True, filter=lambda r: r["extra"].get("host") == "test-host")
    broken = logger.add(broken_sink, filter=lambda r: r["extra"].get("host") == "test-host", catch=False)
    try:
        service = Courier(
            store,
            routes,
            logger=logger.bind(host="test-host").opt(exception=True),
            now=lambda: now,
            automated=False,
            observe=observe,
        )
        other = Courier(
            factory({}), Registry(), logger=logger.bind(host="other"), automated=False, observe=other_events.append
        )

        async def step() -> None:
            done = service.subscribe_wakeup()
            assert await service.dispatch_one()
            await done()

        finished = False
        with anyio.fail_after(3):
            async with anyio.create_task_group() as host:
                await service.start(host)
                await other.start(host)
                await step()  # The recovered parent requested DELIVERED but its child has no route.
                _ = await service.post(Parcel.new(id="flaky", address="send", kind="post", payload=secret))
                with patch.object(store, "begin_attempt", stale_selection):
                    await step()  # The selection no longer qualifies; the store does not say why.
                with patch.object(store, "settle", fail_one_settle):
                    await step()  # Store write fails, before a settlement event can be reported.
                assert observed == [ExecutionRecovered("recovered"), DeliverySettled("recovered", ReceiptStatus.DEAD)]
                now += timedelta(seconds=5)
                await step()
                assert calls == ["recovered", "flaky"]
                assert isinstance((await store.read("recovered")).parcel.receipt.state, Dead)
                assert isinstance((await store.read("flaky")).parcel.receipt.state, Delivered)
                finished = True
                host.cancel_scope.cancel()
        assert finished
    finally:
        logger.remove(broken)
        logger.remove(capture)

    assert observed == [
        ExecutionRecovered("recovered"),
        DeliverySettled("recovered", ReceiptStatus.DEAD),
        DeliverySettled("flaky", ReceiptStatus.DELIVERED),
    ]
    assert other_events == []
    raw = records.getvalue()
    assert secret not in raw
    rows = [json.loads(line)["record"] for line in raw.splitlines()]
    assert all(r["exception"] is None for r in rows)
    events = [r["extra"] for r in rows]
    assert all(e["component"] == "courier" and e["host"] == "test-host" for e in events)
    counts = Counter(e["event"] for e in events)
    assert counts["service_ready"] == counts["service_stopped"] == counts["execution_recovered"] == 1
    assert counts["execution_started"] == counts["delivery_settled"] == 2
    assert counts["observer_failed"] == 3
    decisions = [
        (e["event"], row["level"]["name"], e["parcel_id"], e["resource"])
        for row in rows
        if (e := row["extra"])["event"] in {"selection_not_started", "settlement_retry_started"}
    ]
    assert decisions == [
        ("selection_not_started", "DEBUG", "flaky", "room"),
        ("settlement_retry_started", "DEBUG", "flaky", "room"),
    ]
    rejected, retried = (e for e in events if e["event"] == "delivery_settled")
    assert (rejected["parcel_id"], rejected["status"], rejected["reason"], rejected["outcome_unknown"]) == (
        "recovered",
        "DEAD",
        "outputs_rejected",
        True,
    )
    (error,) = (e for e in events if e["event"] == "delivery_system_failed")
    assert (error["operation"], error["error_type"], retried["parcel_id"], retried["status"]) == (
        "settle",
        "OSError",
        "flaky",
        "DELIVERED",
    )
