"""SQLiteStore 独有的行为：宿主事务决定提交、重启后的耐久与顺序、跨实例并发。"""

import asyncio
import sqlite3
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest
from sqlalchemy import Connection, inspect, text
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

import courier.presets.sqlite_store._rows as _rows
from courier.parcel import (
    Cancelled,
    Dead,
    Delivered,
    Delivering,
    Dropped,
    ErrorKind,
    Failure,
    Parcel,
    Receipt,
    ReceiptState,
)
from courier.presets.sqlite_store import SQLiteStore
from courier.presets.sqlite_store.schema import install_schema
from courier.station import ResourceSelector, Route
from courier.store import (
    DeadLetter,
    EnqueueOutcome,
    Lane,
    ParcelStatus,
    ReceiptStatus,
    Settlement,
    StoreError,
    WaitingHead,
)
from tests.stores import Faults

_SEND = Route("send", "post")
_RELAY = Route("relay", "post")
_ARCHIVE = Route("archive", "post")
_RESOURCES: dict[Route, ResourceSelector] = {
    _SEND: lambda _: "room",
    _RELAY: lambda _: "out",
    _ARCHIVE: lambda _: "deep",
}
_NOW = datetime(2030, 1, 1, tzinfo=UTC)


def _parcel(id_: str, *, receipt: Receipt | None = None) -> Parcel:
    return Parcel.new(id=id_, address=_SEND.address, kind=_SEND.kind, payload=id_, receipt=receipt)


def _delivered(parcel: Parcel) -> Parcel:
    receipt = parcel.receipt.model_copy(update={"state": Delivered()})
    return parcel.model_copy(update={"receipt": receipt})


def _table_names(sync: Connection) -> list[str]:
    return inspect(sync).get_table_names()


async def test_only_a_changed_projection_writes_the_existing_lane(sql_engine: AsyncEngine) -> None:
    store = await _installed(sql_engine)
    first, following = _parcel("first"), _parcel("following")
    _ = await store.enqueue(first)
    async with sql_engine.begin() as conn:
        _ = await conn.exec_driver_sql("CREATE TABLE lane_writes (head TEXT)")
        _ = await conn.exec_driver_sql(
            """CREATE TRIGGER record_lane_update AFTER UPDATE ON courier_lanes
               BEGIN INSERT INTO lane_writes VALUES (NEW.head); END"""
        )

    _ = await store.enqueue(following)
    begun = await store.begin_attempt(first.id, now=_NOW)
    assert begun is not None and begun.receipt.state == Delivering(phase="executing")
    assert await store.waiting_heads() == ()
    assert await store.lane("room") == Lane("room", "room", first.id)
    async with sql_engine.connect() as conn:
        assert (await conn.exec_driver_sql("SELECT head FROM lane_writes")).all() == []

    # The same head can acquire a new deadline, then give way to its follower.
    due = _NOW + timedelta(seconds=5)
    retry = begun.receipt.model_copy(update={"state": Delivering(next_attempt_at=due)})
    _ = await store.settle(Settlement(begun.model_copy(update={"receipt": retry})))
    assert await store.waiting_heads() == (WaitingHead("room", "room", first.id, due),)
    resumed = await store.begin_attempt(first.id, now=due)
    assert resumed is not None
    _ = await store.settle(Settlement(_delivered(resumed)))
    assert await store.waiting_heads() == (WaitingHead("room", "room", following.id, None),)
    async with sql_engine.connect() as conn:
        writes = await conn.exec_driver_sql("SELECT head FROM lane_writes ORDER BY rowid")
        assert writes.scalars().all() == [first.id, following.id]


async def _installed(engine: AsyncEngine, *, descendant_limit: int = 1000) -> SQLiteStore:
    async with engine.begin() as connection:
        _ = await install_schema(connection)
    return SQLiteStore(engine, _RESOURCES, descendant_limit=descendant_limit)


def test_store_rejects_a_non_sqlite_engine_before_connecting() -> None:
    other = Mock(spec=AsyncEngine)
    other.dialect.name = "postgresql"
    with pytest.raises(ValueError, match="expected SQLite, got 'postgresql'"):
        _ = SQLiteStore(other, _RESOURCES)
    other.connect.assert_not_called()


async def test_foreign_connections_are_refused_before_joining_a_transaction(sql_engine: AsyncEngine) -> None:
    store = SQLiteStore(sql_engine, _RESOURCES)
    other = Mock(spec=AsyncConnection)
    other.dialect.name = "mysql"
    with pytest.raises(ValueError, match="expected SQLite, got 'mysql'"):
        _ = await store.enqueue(_parcel("p"), connection=other)
    with pytest.raises(ValueError, match="expected SQLite, got 'mysql'"):
        _ = await store.parcel_status(["p"], connection=other)
    other.begin.assert_not_called()
    other.execute.assert_not_called()


@pytest.mark.parametrize("connect_args", [{}, {"autocommit": False}], ids=["legacy", "pep249"])
async def test_writes_leave_the_schema_version_alone_and_preserve_the_hosts_transaction(
    tmp_path: Path, connect_args: dict[str, bool]
) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'shared.db'}", connect_args=connect_args)
    try:
        store = await _installed(engine)
        async with engine.begin() as conn:
            _ = await conn.exec_driver_sql("CREATE TABLE host_notes (id INTEGER)")
            _ = await conn.exec_driver_sql(
                """CREATE TRIGGER protect_version BEFORE UPDATE ON courier_schema_version
                   BEGIN SELECT RAISE(ABORT, 'version table is read only'); END"""
            )
        parent = _parcel("parent")
        _ = await store.enqueue(parent)
        async with engine.begin() as conn:
            _ = await conn.exec_driver_sql("INSERT INTO host_notes VALUES (1)")
            _ = await store.settle(Settlement(_delivered(parent)), connection=conn)
            assert await store.parcel_status([parent.id], connection=conn) == {
                parent.id: ParcelStatus(ReceiptStatus.DELIVERED)
            }
            await conn.rollback()
        async with engine.connect() as conn:
            assert (await conn.exec_driver_sql("SELECT id FROM host_notes")).all() == []
        assert (await store.read(parent.id)).parcel == parent
        assert await store.settle(Settlement(_delivered(parent))) == ParcelStatus(ReceiptStatus.DELIVERED)
    finally:
        await engine.dispose()


async def test_stale_wal_snapshot_leaves_the_host_in_control_of_retry(durable_engine: AsyncEngine) -> None:
    store = await _installed(durable_engine)
    async with durable_engine.connect() as host:
        _ = await host.exec_driver_sql("BEGIN")
        assert await store.parcel_status(["first"], connection=host) == {"first": None}
        _ = await store.enqueue(_parcel("first"))

        with pytest.raises(OperationalError) as failure:
            _ = await store.enqueue(_parcel("second"), connection=host)
        assert isinstance(failure.value.orig, sqlite3.OperationalError)
        assert failure.value.orig.sqlite_errorcode == sqlite3.SQLITE_BUSY_SNAPSHOT
        assert host.in_transaction()
        assert await store.parcel_status(["first", "second"], connection=host) == {"first": None, "second": None}
        await host.rollback()

    async with durable_engine.begin() as retry:
        assert await store.enqueue(_parcel("second"), connection=retry) is EnqueueOutcome.ENQUEUED
    assert await store.parcel_status(["first", "second"]) == {
        "first": ParcelStatus(ReceiptStatus.DELIVERING),
        "second": ParcelStatus(ReceiptStatus.DELIVERING),
    }


async def test_row_fault_ignores_writer_reservation_in_a_running_host_transaction(sql_engine: AsyncEngine) -> None:
    store = await _installed(sql_engine)
    async with sql_engine.begin() as conn:
        _ = await store.enqueue(_parcel("first"), connection=conn)
        with Faults(sql_engine).after_row("last"), pytest.raises(OSError, match="storage fault"):
            _ = await store.enqueue_many((_parcel("middle"), _parcel("last")), connection=conn)

    assert await store.parcel_status(["first", "middle", "last"]) == {
        "first": ParcelStatus(ReceiptStatus.DELIVERING),
        "middle": None,
        "last": None,
    }


async def test_a_caller_transaction_decides_whether_courier_writes_exist(sql_engine: AsyncEngine) -> None:
    store = await _installed(sql_engine)
    rolled, kept = _parcel("rolled"), _parcel("kept")

    async with sql_engine.connect() as connection:
        _ = await connection.begin()
        assert await store.enqueue(rolled, connection=connection) is EnqueueOutcome.ENQUEUED
        assert await store.parcel_status(["rolled"], connection=connection) == {
            "rolled": ParcelStatus(ReceiptStatus.DELIVERING)
        }
        # Another connection cannot see what the caller's transaction has not committed.
        assert await store.lane("room") is None
        await connection.rollback()
    assert await store.parcel_status(["rolled"]) == {"rolled": None}
    assert await store.lane("room") is None

    async with sql_engine.begin() as connection:
        _ = await store.enqueue(kept, connection=connection)
    assert (await store.read("kept")).parcel == kept
    lane = await store.lane("room")
    assert lane is not None and lane.head == "kept"


async def test_host_rows_and_courier_settlement_commit_or_roll_back_together(sql_engine: AsyncEngine) -> None:
    store = await _installed(sql_engine)
    async with sql_engine.begin() as connection:
        _ = await connection.exec_driver_sql("CREATE TABLE host_cursors (source TEXT NOT NULL PRIMARY KEY)")
    parent = _parcel("parent")
    _ = await store.enqueue(parent)
    begun = await store.begin_attempt(parent.id, now=_NOW)
    assert begun is not None
    child = parent.derive(address=_RELAY.address, kind=_RELAY.kind, variant="v", payload="child")
    settlement = Settlement(_delivered(begun), (child,))

    for committed in (False, True):
        async with sql_engine.connect() as connection:
            _ = await connection.begin()
            _ = await connection.execute(text("INSERT INTO host_cursors VALUES ('feed')"))
            assert await store.settle(settlement, connection=connection) == ParcelStatus(ReceiptStatus.DELIVERED)
            if committed:
                await connection.commit()
            else:
                await connection.rollback()
        async with sql_engine.connect() as connection:
            cursors = (await connection.execute(text("SELECT source FROM host_cursors"))).scalars().all()
        room = await store.lane("room")
        if not committed:
            assert cursors == []
            assert await store.parcel_status([parent.id, child.id]) == {
                parent.id: ParcelStatus(ReceiptStatus.DELIVERING),
                child.id: None,
            }
            assert room is not None and room.head == parent.id
            assert await store.lane("out") is None
        else:
            assert cursors == ["feed"]
            assert await store.parcel_status([parent.id, child.id]) == {
                parent.id: ParcelStatus(ReceiptStatus.DELIVERED),
                child.id: ParcelStatus(ReceiptStatus.DELIVERING),
            }
            assert room is not None and room.head is None
            out = await store.lane("out")
            assert out is not None and out.head == child.id


async def test_host_can_commit_its_audit_without_a_refused_batch(sql_engine: AsyncEngine) -> None:
    store = await _installed(sql_engine)
    async with sql_engine.begin() as conn:
        _ = await conn.exec_driver_sql("CREATE TABLE host_errors (reason TEXT)")
    missing = Parcel.new(id="bad", address="missing", kind="post", payload=None)
    async with sql_engine.begin() as conn:
        with pytest.raises(StoreError, match="unregistered"):
            _ = await store.enqueue_many((_parcel("first"), missing), connection=conn)
        _ = await conn.exec_driver_sql("INSERT INTO host_errors VALUES ('refused')")
    async with sql_engine.connect() as conn:
        assert (await conn.exec_driver_sql("SELECT reason FROM host_errors")).scalars().all() == ["refused"]
    assert await store.parcel_status(["first", "bad"]) == {"first": None, "bad": None}
    assert await store.lane("room") is None


async def test_host_can_catch_a_late_settlement_fault_without_committing_children(sql_engine: AsyncEngine) -> None:
    store = await _installed(sql_engine)
    parent = _parcel("parent")
    _ = await store.enqueue(parent)
    begun = await store.begin_attempt(parent.id, now=_NOW)
    assert begun is not None
    child = parent.derive(address=_RELAY.address, kind=_RELAY.kind, variant="v", payload=None)
    async with sql_engine.begin() as conn:
        _ = await conn.exec_driver_sql("CREATE TABLE host_notes (note TEXT)")
        _ = await conn.exec_driver_sql(
            """CREATE TRIGGER refuse_parent BEFORE UPDATE ON courier_parcels
               WHEN NEW.status = 'DELIVERED' BEGIN SELECT RAISE(ABORT, 'write failed'); END"""
        )
    async with sql_engine.begin() as conn:
        _ = await conn.exec_driver_sql("INSERT INTO host_notes VALUES ('before')")
        with pytest.raises(DBAPIError, match="write failed"):
            _ = await store.settle(Settlement(_delivered(begun), (child,)), connection=conn)
        _ = await conn.exec_driver_sql("INSERT INTO host_notes VALUES ('after')")
    async with sql_engine.connect() as conn:
        assert (await conn.exec_driver_sql("SELECT note FROM host_notes ORDER BY note")).scalars().all() == [
            "after",
            "before",
        ]
    assert (await store.read(parent.id)).parcel == begun
    assert await store.parcel_status([child.id]) == {child.id: None}
    assert await store.lane("out") is None
    assert await store.lane("room") == Lane("room", "room", parent.id)


async def test_host_can_commit_after_failed_redelivery_without_claiming_the_dead_letter(
    sql_engine: AsyncEngine,
) -> None:
    store = await _installed(sql_engine)
    old = _parcel("old", receipt=Receipt(state=Dead()))
    _ = await store.enqueue(old)
    async with sql_engine.begin() as conn:
        _ = await conn.exec_driver_sql(
            """CREATE TRIGGER refuse_successor BEFORE INSERT ON courier_parcels
               WHEN NEW.id = 'g1' BEGIN SELECT RAISE(ABORT, 'write failed'); END"""
        )
    async with sql_engine.begin() as conn:
        with pytest.raises(DBAPIError, match="write failed"):
            _ = await store.redeliver(
                old.id, new_id="g1", restart_at="send", route=_SEND, payload=None, now=_NOW, connection=conn
            )
        _ = await store.enqueue(_parcel("kept"), connection=conn)
    letter = await store.dead_letter(old.id)
    assert letter is not None and letter.successor_id is None
    assert await store.parcel_status(["g1", "kept"]) == {"g1": None, "kept": ParcelStatus(ReceiptStatus.DELIVERING)}


async def test_committed_lanes_survive_a_new_engine_with_their_order_and_deadlines(tmp_path: Path) -> None:
    url = f"sqlite+aiosqlite:///{tmp_path / 'courier.db'}"
    until = _NOW + timedelta(minutes=5)
    first = create_async_engine(url)
    store = await _installed(first)
    failure = Failure(kind=ErrorKind.TRANSIENT, message="timeout")
    a = _parcel("a")
    b = _parcel(
        "b",
        receipt=Receipt(state=Delivering(next_attempt_at=until), attempts={_SEND.address: 2}, last_failure=failure),
    )
    _ = await store.enqueue_many((a, b))
    _ = await store.settle(Settlement(_delivered(a), resource_available_at=until))
    await first.dispose()

    second = create_async_engine(url)
    try:
        restarted = SQLiteStore(second, _RESOURCES)
        assert await restarted.lane("room") == Lane("room", "room", "b", until, 2, failure, resource_available_at=until)
        assert await restarted.waiting_heads() == (WaitingHead("room", "room", "b", until),)
        assert await restarted.begin_attempt("b", now=until - timedelta(seconds=1)) is None
        resumed = await restarted.begin_attempt("b", now=until)
        assert resumed is not None and resumed.receipt.attempts == {_SEND.address: 2}
    finally:
        await second.dispose()


@pytest.mark.parametrize("updating", [False, True], ids=["insert", "update"])
@pytest.mark.parametrize(
    "state",
    [
        Delivering(),
        Delivering(phase="held"),
        Delivering(phase="executing"),
        Delivered(),
        Dead(),
        Cancelled(),
        Dropped(),
    ],
    ids=["waiting", "held", "executing", "delivered", "dead", "cancelled", "dropped"],
)
async def test_parcel_writes_create_an_audit_only_for_dead(
    sql_engine: AsyncEngine, updating: bool, state: ReceiptState
) -> None:
    store = await _installed(sql_engine)
    original = _parcel("parent")
    receipt = Receipt(
        state=state,
        route=(_SEND.address,),
        attempts={_SEND.address: 2},
        last_failure=Failure(kind=ErrorKind.PERMANENT, message="invalid"),
        outcome_unknown=True,
    )
    parcel = original.model_copy(update={"receipt": receipt})
    if updating:
        _ = await store.enqueue(original)
        async with sql_engine.begin() as conn:
            await _rows.update_parcel(conn, parcel)
    else:
        _ = await store.enqueue(parcel)

    assert (await store.read(parcel.id)).parcel == parcel
    expected = DeadLetter.from_parcel(parcel) if isinstance(state, Dead) else None
    assert await store.dead_letter(parcel.id) == expected


@pytest.mark.parametrize("external", [False, True], ids=["store", "host"])
async def test_a_failed_dead_letter_write_rolls_back_the_parcel_and_lane(
    sql_engine: AsyncEngine, external: bool
) -> None:
    store = await _installed(sql_engine)
    first, following = _parcel("first"), _parcel("following")
    _ = await store.enqueue_many((first, following))
    begun = await store.begin_attempt(first.id, now=_NOW)
    assert begun is not None
    previous_lane = await store.lane("room")
    death = begun.receipt.model_copy(
        update={
            "state": Dead(),
            "attempts": {_SEND.address: 1},
            "last_failure": Failure(kind=ErrorKind.PERMANENT, message="invalid"),
        }
    )
    parent = begun.model_copy(update={"receipt": death})
    until = _NOW + timedelta(seconds=10)
    settlement = Settlement(parent, resource_available_at=until)
    async with sql_engine.begin() as conn:
        _ = await conn.exec_driver_sql(
            """CREATE TRIGGER refuse_audit BEFORE INSERT ON courier_dead_letters
               BEGIN SELECT RAISE(ABORT, 'audit write failed'); END"""
        )

    async with sql_engine.begin() if external else nullcontext(None) as conn:
        with pytest.raises(DBAPIError, match="audit write failed"):
            _ = await store.settle(settlement, connection=conn)
    assert (await store.read(first.id)).parcel == begun
    assert await store.dead_letter(first.id) is None
    assert await store.lane("room") == previous_lane

    async with sql_engine.begin() as conn:
        _ = await conn.exec_driver_sql("DROP TRIGGER refuse_audit")
    assert await store.settle(settlement) == ParcelStatus(ReceiptStatus.DEAD)
    assert (await store.read(first.id)).parcel == parent
    assert await store.dead_letter(first.id) == DeadLetter.from_parcel(parent)
    lane = await store.lane("room")
    assert lane is not None and lane.head == following.id and lane.resource_available_at == until


async def test_a_recorded_successor_survives_a_restart_and_is_never_replaced(tmp_path: Path) -> None:
    url = f"sqlite+aiosqlite:///{tmp_path / 'courier.db'}"
    first = create_async_engine(url)
    store = await _installed(first)
    old = _parcel("old", receipt=Receipt(state=Dead(), attempts={_SEND.address: 3}))
    _ = await store.enqueue(old)
    successor = await store.redeliver(old.id, new_id="g1", restart_at="send", route=_SEND, payload="again", now=_NOW)
    await first.dispose()

    second = create_async_engine(url)
    try:
        restarted = SQLiteStore(second, _RESOURCES)
        letter = await restarted.dead_letter(old.id)
        assert letter is not None and letter.successor_id == "g1" and letter.attempt_count == 3
        assert (
            await restarted.redeliver(old.id, new_id="g2", restart_at="send", route=_SEND, payload="other", now=_NOW)
            == successor
        )
        assert await restarted.parcel_status(["g2"]) == {"g2": None}
    finally:
        await second.dispose()


async def test_a_new_root_child_still_charges_the_parents_budget_after_a_restart(tmp_path: Path) -> None:
    url = f"sqlite+aiosqlite:///{tmp_path / 'courier.db'}"
    first = create_async_engine(url)
    store = await _installed(first, descendant_limit=1)
    parent = _parcel("parent")
    _ = await store.enqueue(parent)
    report = parent.derive(address=_RELAY.address, kind=_RELAY.kind, variant="report", payload="r", new_root=True)
    assert await store.settle(Settlement(_delivered(parent), (report,))) == ParcelStatus(ReceiptStatus.DELIVERED)
    await first.dispose()

    second = create_async_engine(url)
    try:
        restarted = SQLiteStore(second, _RESOURCES, descendant_limit=1)
        admitted = (await restarted.read(report.id)).parcel
        assert admitted.waybill.root_id == report.id
        # The parent's budget was spent by the report even though the report carries its own root.
        with pytest.raises(StoreError, match="budget"):
            _ = await restarted.enqueue(
                Parcel.new(id="extra", address=_SEND.address, kind=_SEND.kind, payload="x", root_id=parent.id)
            )
        # The report's own root still has its full budget.
        archived = admitted.derive(address=_ARCHIVE.address, kind=_ARCHIVE.kind, variant="archive", payload="a")
        assert await restarted.settle(Settlement(_delivered(admitted), (archived,))) == ParcelStatus(
            ReceiptStatus.DELIVERED
        )
    finally:
        await second.dispose()


@pytest.mark.parametrize("connect_args", [{}, {"autocommit": False}], ids=["legacy", "pep249"])
@pytest.mark.parametrize("external", [False, True], ids=["store", "host"])
async def test_two_store_instances_share_one_database_and_one_successor(
    tmp_path: Path, connect_args: dict[str, bool], external: bool
) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'shared.db'}", connect_args=connect_args)
    try:
        left = await _installed(engine)
        right = SQLiteStore(engine, _RESOURCES)
        old = _parcel("old", receipt=Receipt(state=Dead()))
        _ = await left.enqueue(old)
        assert (await right.read(old.id)).parcel == old

        async def request(store: SQLiteStore, new_id: str) -> Parcel:
            async with engine.begin() if external else nullcontext(None) as conn:
                return await store.redeliver(
                    old.id, new_id=new_id, restart_at="send", route=_SEND, payload=new_id, now=_NOW, connection=conn
                )

        first, second = await asyncio.gather(request(left, "from-left"), request(right, "from-right"))
        assert first == second
        loser = "from-right" if first.id == "from-left" else "from-left"
        assert await right.parcel_status([first.id, loser]) == {
            first.id: ParcelStatus(ReceiptStatus.DELIVERING),
            loser: None,
        }
        letter = await left.dead_letter(old.id)
        assert letter is not None and letter.successor_id == first.id
    finally:
        await engine.dispose()


async def test_a_database_without_couriers_tables_is_not_completed_by_the_store(sql_engine: AsyncEngine) -> None:
    store = SQLiteStore(sql_engine, _RESOURCES)

    with pytest.raises(DBAPIError):
        _ = await store.enqueue(_parcel("p"))
    async with sql_engine.connect() as connection:
        assert await connection.run_sync(_table_names) == []
