"""SQLite crash injection matrix, run with and without the durability profile.

The child process exits after a real write at each crash point. A new engine then
checks whether the transaction committed as a whole.
"""

import subprocess
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import URL, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from courier.parcel import Dead, Delivered, Delivering, ErrorKind, Failure, Parcel
from courier.presets.sqlite_store import SQLiteStore
from courier.presets.sqlite_store.profile import apply_profile
from courier.presets.sqlite_store.schema import install_schema
from courier.station import ResourceSelector, Route
from courier.store import EnqueueOutcome, ParcelStatus, ReceiptStatus, Settlement
from tests.crashes import crash_at

_SEND = Route("send", "post")
_RELAY = Route("relay", "post")
_RESOURCES: dict[Route, ResourceSelector] = {_SEND: lambda _: "room", _RELAY: lambda _: "out"}
_NOW = datetime(2030, 1, 1, tzinfo=UTC)


@pytest.fixture(params=[False, True], ids=["unprofiled", "profiled"])
def profiled(request: pytest.FixtureRequest, sql_engine: AsyncEngine) -> bool:
    if request.param:
        apply_profile(sql_engine)
        return True
    return False


def _parcel(id_: str) -> Parcel:
    return Parcel.new(id=id_, address=_SEND.address, kind=_SEND.kind, payload=id_)


def _delivered(parcel: Parcel) -> Parcel:
    receipt = parcel.receipt.model_copy(update={"state": Delivered()})
    return parcel.model_copy(update={"receipt": receipt})


def _children(parent: Parcel, count: int) -> tuple[Parcel, ...]:
    return tuple(
        parent.derive(address=_RELAY.address, kind=_RELAY.kind, variant=str(n), payload=str(n)) for n in range(count)
    )


def test_crash_helper_rejects_a_child_that_returns_normally() -> None:
    with (
        patch("tests.crashes.subprocess.run", return_value=subprocess.CompletedProcess([], 0, stderr="")),
        pytest.raises(AssertionError, match="child exited with code 0"),
    ):
        crash_at("settle-before-commit", URL.create("sqlite+aiosqlite"))


async def test_crash_helper_runs_from_outside_the_checkout(
    sql_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async with sql_engine.begin() as connection:
        _ = await install_schema(connection)
    monkeypatch.chdir(tmp_path)
    crash_at("settle-after-commit", sql_engine.url)
    assert (await SQLiteStore(sql_engine, _RESOURCES).read("parent")).parcel.receipt.state == Delivered()


@asynccontextmanager
async def _reopened(sql_engine: AsyncEngine, *, profiled: bool) -> AsyncGenerator[tuple[AsyncEngine, SQLiteStore]]:
    """What another process sees when it opens the same database file."""
    engine = create_async_engine(sql_engine.url)
    if profiled:
        apply_profile(engine)
    try:
        yield engine, SQLiteStore(engine, _RESOURCES)
    finally:
        await engine.dispose()


async def test_a_kill_before_the_settlement_commit_leaves_the_execution_unsettled(
    sql_engine: AsyncEngine, profiled: bool
) -> None:
    async with sql_engine.begin() as connection:
        _ = await install_schema(connection)
    crash_at("settle-before-commit", sql_engine.url, profiled=profiled)
    parent = _parcel("parent")
    children = _children(parent, 1)

    async with _reopened(sql_engine, profiled=profiled) as (_, store):
        assert await store.parcel_status([parent.id, children[0].id]) == {
            parent.id: ParcelStatus(ReceiptStatus.DELIVERING),
            children[0].id: None,
        }
        assert (await store.read(parent.id)).parcel.receipt.state == Delivering(phase="executing")
        assert await store.dead_letter(parent.id) is None
        room, out = await store.lane("room"), await store.lane("out")
        assert room is not None and room.head == parent.id
        assert out is None
        assert await store.begin_attempt(parent.id, now=_NOW) is None
        assert await store.recover_interrupted({_SEND: True, _RELAY: False}) == (parent.id,)
        begun = await store.begin_attempt(parent.id, now=_NOW)
        assert begun is not None
        assert await store.settle(Settlement(_delivered(begun), children)) == ParcelStatus(ReceiptStatus.DELIVERED)


async def test_a_kill_after_the_settlement_commit_neither_re_enters_nor_loses_the_handoff(
    sql_engine: AsyncEngine, profiled: bool
) -> None:
    async with sql_engine.begin() as connection:
        _ = await install_schema(connection)
    crash_at("settle-after-commit", sql_engine.url, profiled=profiled)
    parent = _parcel("parent")
    children = _children(parent, 1)

    async with _reopened(sql_engine, profiled=profiled) as (_, store):
        assert await store.parcel_status([parent.id, children[0].id, "follower"]) == {
            parent.id: ParcelStatus(ReceiptStatus.DELIVERED),
            children[0].id: ParcelStatus(ReceiptStatus.DELIVERING),
            "follower": ParcelStatus(ReceiptStatus.DELIVERING),
        }
        assert await store.recover_interrupted({_SEND: True, _RELAY: False}) == ()
        assert await store.begin_attempt(parent.id, now=_NOW) is None
        assert await store.enqueue(children[0]) is EnqueueOutcome.ALREADY_EXISTS
        assert {head.parcel_id for head in await store.waiting_heads()} == {"follower", children[0].id}


async def test_a_kill_while_writing_children_leaves_no_partial_handoff(sql_engine: AsyncEngine, profiled: bool) -> None:
    async with sql_engine.begin() as connection:
        _ = await install_schema(connection)
    crash_at("settle-child-write", sql_engine.url, profiled=profiled)
    parent = _parcel("parent")
    children = _children(parent, 7)

    async with _reopened(sql_engine, profiled=profiled) as (_, store):
        assert await store.parcel_status([parent.id, *(child.id for child in children)]) == {
            parent.id: ParcelStatus(ReceiptStatus.DELIVERING),
            **dict.fromkeys(child.id for child in children),
        }
        assert (await store.read(parent.id)).parcel.receipt.state == Delivering(phase="executing")
        assert await store.lane("out") is None
        assert await store.recover_interrupted({_SEND: True, _RELAY: False}) == (parent.id,)
        begun = await store.begin_attempt(parent.id, now=_NOW)
        assert begun is not None
        assert await store.settle(Settlement(_delivered(begun), children)) == ParcelStatus(ReceiptStatus.DELIVERED)
        assert await store.parcel_status([child.id for child in children]) == dict.fromkeys(
            (child.id for child in children), ParcelStatus(ReceiptStatus.DELIVERING)
        )


async def test_a_kill_while_writing_the_dead_letter_leaves_the_generation_unsettled(
    sql_engine: AsyncEngine, profiled: bool
) -> None:
    async with sql_engine.begin() as connection:
        _ = await install_schema(connection)
    crash_at("settle-dead-letter-write", sql_engine.url, profiled=profiled)
    parent = _parcel("parent")
    failure = Failure(kind=ErrorKind.PERMANENT, message="destination unavailable")

    async with _reopened(sql_engine, profiled=profiled) as (_, store):
        assert (await store.read(parent.id)).parcel.receipt.state == Delivering(phase="executing")
        assert await store.dead_letter(parent.id) is None
        room = await store.lane("room")
        assert room is not None and room.head == parent.id
        assert await store.recover_interrupted({_SEND: True, _RELAY: False}) == (parent.id,)
        begun = await store.begin_attempt(parent.id, now=_NOW)
        assert begun is not None
        receipt = begun.receipt.model_copy(update={"state": Dead(), "last_failure": failure})
        assert await store.settle(Settlement(begun.model_copy(update={"receipt": receipt}))) == ParcelStatus(
            ReceiptStatus.DEAD
        )
        letter = await store.dead_letter(parent.id)
        assert letter is not None and letter.last_failure == failure


async def test_a_kill_in_a_source_scheduling_transaction_keeps_its_cursor_and_parcel_in_step(
    sql_engine: AsyncEngine, profiled: bool
) -> None:
    async with sql_engine.begin() as connection:
        _ = await install_schema(connection)
        _ = await connection.exec_driver_sql("CREATE TABLE host_sources (source TEXT NOT NULL PRIMARY KEY)")
    parcel = _parcel("fetch:1")
    crash_at("source-before-commit", sql_engine.url, profiled=profiled)

    async with _reopened(sql_engine, profiled=profiled) as (engine, store):
        async with engine.connect() as connection:
            assert (await connection.execute(text("SELECT source FROM host_sources"))).scalars().all() == []
        assert await store.parcel_status([parcel.id]) == {parcel.id: None}
        assert await store.lane("room") is None

    crash_at("source-after-commit", sql_engine.url, profiled=profiled)

    async with _reopened(sql_engine, profiled=profiled) as (engine, store):
        async with engine.connect() as connection:
            assert (await connection.execute(text("SELECT source FROM host_sources"))).scalars().all() == ["feed"]
        assert await store.parcel_status([parcel.id]) == {parcel.id: ParcelStatus(ReceiptStatus.DELIVERING)}
