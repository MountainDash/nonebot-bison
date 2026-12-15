"""批量状态对账：任意大小的 id 批次只读 courier 自己的表，宿主不必跨 schema join。"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, nullcontext

import pytest
from sqlalchemy import Connection, event, text
from sqlalchemy.engine import AdaptedConnection
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from courier.parcel import Dead, Delivered, Parcel, Receipt
from courier.presets.sqlite_store import SQLiteStore
from courier.presets.sqlite_store.schema import install_schema
from courier.station import ResourceSelector, Route
from courier.store import ParcelStatus, ReceiptStatus, Settlement

_SEND = Route("send", "post")
_RESOURCES: dict[Route, ResourceSelector] = {_SEND: lambda _: "room"}
_OLDEST_SQLITE_VARIABLE_LIMIT = 999


def _parcel(id_: str, *, dead: bool = False) -> Parcel:
    receipt = Receipt(state=Dead()) if dead else Receipt()
    return Parcel.new(id=id_, address=_SEND.address, kind=_SEND.kind, payload=id_, receipt=receipt)


@asynccontextmanager
async def _statements(engine: AsyncEngine) -> AsyncGenerator[list[tuple[str, tuple[object, ...]]]]:
    """Every statement the engine executes while the block runs, with its bound parameters."""
    seen: list[tuple[str, tuple[object, ...]]] = []

    def record(
        _connection: object, _cursor: object, statement: str, parameters: tuple[object, ...], *_rest: object
    ) -> None:
        seen.append((statement, parameters))

    event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        yield seen
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record)


async def test_a_batch_larger_than_the_parameter_limit_is_reconciled_in_chunks(sql_engine: AsyncEngine) -> None:
    async with sql_engine.begin() as connection:
        _ = await install_schema(connection)
    store = SQLiteStore(sql_engine, _RESOURCES)
    _ = await store.enqueue_many(tuple(_parcel(f"p{n}", dead=n % 2 == 0) for n in range(1200)))
    wanted = [f"p{n}" for n in range(0, 1200)] + [f"absent{n}" for n in range(40_000)]

    async with _statements(sql_engine) as seen:
        statuses = await store.parcel_status(wanted)

    expected: dict[str, ParcelStatus | None] = dict.fromkeys(wanted)
    for n in range(1200):
        expected[f"p{n}"] = ParcelStatus(ReceiptStatus.DELIVERING if n % 2 else ReceiptStatus.DEAD)
    assert statuses == expected
    reads = [(statement, params) for statement, params in seen if statement.startswith("SELECT")]
    assert len(reads) > 1
    assert all("host_" not in statement for statement, _ in seen)
    for statement, parameters in reads:
        assert "courier_parcels" in statement
        assert len(parameters) <= _OLDEST_SQLITE_VARIABLE_LIMIT


async def test_reconciliation_reads_the_hosts_own_refs_without_joining_them(sql_engine: AsyncEngine) -> None:
    async with sql_engine.begin() as connection:
        _ = await install_schema(connection)
        _ = await connection.exec_driver_sql("CREATE TABLE host_artifact_refs (parcel_id TEXT NOT NULL PRIMARY KEY)")
    store = SQLiteStore(sql_engine, _RESOURCES)
    _ = await store.enqueue_many((_parcel("kept"), _parcel("settled", dead=True)))

    async with sql_engine.begin() as connection:
        _ = await connection.execute(text("INSERT INTO host_artifact_refs VALUES ('kept'), ('settled'), ('gone')"))
        refs = (await connection.execute(text("SELECT parcel_id FROM host_artifact_refs"))).scalars().all()
        async with _statements(sql_engine) as seen:
            statuses = await store.parcel_status(refs, connection=connection)
        assert statuses == {
            "kept": ParcelStatus(ReceiptStatus.DELIVERING),
            "settled": ParcelStatus(ReceiptStatus.DEAD),
            "gone": None,
        }
    assert [statement for statement, _ in seen if "host_artifact_refs" in statement] == []


async def test_repeated_and_empty_batches_keep_one_entry_per_requested_id(sql_engine: AsyncEngine) -> None:
    async with sql_engine.begin() as connection:
        _ = await install_schema(connection)
    store = SQLiteStore(sql_engine, _RESOURCES)
    _ = await store.enqueue(_parcel("only"))

    assert await store.parcel_status([]) == {}
    assert await store.parcel_status(["only", "only", "missing"]) == {
        "only": ParcelStatus(ReceiptStatus.DELIVERING),
        "missing": None,
    }
    async with _statements(sql_engine) as seen:
        _ = await store.parcel_status([])
    assert seen == []


@pytest.mark.parametrize("external", [False, True], ids=["standalone", "host-transaction"])
async def test_a_handoff_between_chunks_cannot_split_the_snapshot(sql_engine: AsyncEngine, external: bool) -> None:
    async with sql_engine.connect() as conn:
        assert (await conn.exec_driver_sql("PRAGMA journal_mode=WAL")).scalar_one() == "wal"
    async with sql_engine.begin() as conn:
        _ = await install_schema(conn)
    resources: dict[Route, ResourceSelector] = {**_RESOURCES, Route("relay", "post"): lambda _: "out"}
    store = SQLiteStore(sql_engine, resources)
    parent = _parcel("parent")
    child = parent.derive(address="relay", kind="post", variant="v", payload=None)
    _ = await store.enqueue(parent)
    settlement = Settlement(parent.model_copy(update={"receipt": Receipt(state=Delivered())}), (child,))
    ids = [child.id, *(f"missing-{i}" for i in range(1000)), parent.id]
    writer = create_async_engine(sql_engine.url)
    committed = False

    def commit_after_first_read(conn: Connection, _cursor: object, statement: str, *_rest: object) -> None:
        nonlocal committed
        if committed or not statement.startswith("SELECT"):
            return
        adapted = conn.connection.dbapi_connection
        assert isinstance(adapted, AdaptedConnection)
        status = adapted.run_async(lambda _: SQLiteStore(writer, resources).settle(settlement))
        assert status == ParcelStatus(ReceiptStatus.DELIVERED)
        committed = True

    event.listen(sql_engine.sync_engine, "after_cursor_execute", commit_after_first_read)
    try:
        async with sql_engine.begin() if external else nullcontext(None) as conn:
            statuses = await store.parcel_status(ids, connection=conn)
    finally:
        event.remove(sql_engine.sync_engine, "after_cursor_execute", commit_after_first_read)
        await writer.dispose()
    assert committed and statuses[child.id] is None
    assert statuses[parent.id] == ParcelStatus(ReceiptStatus.DELIVERING)
    assert await store.parcel_status([parent.id, child.id]) == {
        parent.id: ParcelStatus(ReceiptStatus.DELIVERED),
        child.id: ParcelStatus(ReceiptStatus.DELIVERING),
    }


async def test_a_batch_reads_committed_rows_only(sql_engine: AsyncEngine) -> None:
    async with sql_engine.begin() as connection:
        _ = await install_schema(connection)
    committed = SQLiteStore(sql_engine, _RESOURCES)
    _ = await committed.enqueue(_parcel("committed"))
    other = create_async_engine(sql_engine.url)
    try:
        pending = SQLiteStore(other, _RESOURCES)
        async with other.connect() as connection:
            _ = await connection.begin()
            _ = await pending.enqueue(_parcel("pending"), connection=connection)
            assert await pending.parcel_status(["committed", "pending"], connection=connection) == {
                "committed": ParcelStatus(ReceiptStatus.DELIVERING),
                "pending": ParcelStatus(ReceiptStatus.DELIVERING),
            }
            assert await committed.parcel_status(["committed", "pending"]) == {
                "committed": ParcelStatus(ReceiptStatus.DELIVERING),
                "pending": None,
            }
    finally:
        await other.dispose()
