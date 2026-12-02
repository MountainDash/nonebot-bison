"""Store 边界的契约测试：验证协议签名与基本约束。"""

import inspect
import pathlib
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from typing import get_type_hints

import pytest
from sqlalchemy.ext.asyncio import AsyncConnection

from courier.store import (
    EnqueueOutcome,
    ParcelConflictError,
    ParcelStatus,
    ReceiptStatus,
    Settlement,
    Store,
    StoreError,
)


@dataclass(frozen=True, slots=True)
class FakeParcel:
    id: str
    content_hash: str


class MemoryFakeStore:
    """最小内存桩，验证 Store 协议可被结构化满足。"""

    def __init__(self) -> None:
        self.parcels: dict[str, FakeParcel] = {}
        self.settlements: list[Settlement[FakeParcel]] = []

    async def enqueue(self, parcel: FakeParcel, *, connection: AsyncConnection | None = None) -> EnqueueOutcome:
        del connection
        existing = self.parcels.get(parcel.id)
        if existing is None:
            self.parcels[parcel.id] = parcel
            return EnqueueOutcome.ENQUEUED
        if existing.content_hash != parcel.content_hash:
            raise ParcelConflictError(parcel.id, existing.content_hash, parcel.content_hash)
        return EnqueueOutcome.ALREADY_EXISTS

    async def settle(self, settlement: Settlement[FakeParcel], *, connection: AsyncConnection | None = None) -> None:
        del connection
        self.settlements.append(settlement)

    async def parcel_status(
        self, ids: Sequence[str], *, connection: AsyncConnection | None = None
    ) -> dict[str, ParcelStatus | None]:
        del connection
        return {id_: (ParcelStatus(ReceiptStatus.DELIVERING) if id_ in self.parcels else None) for id_ in ids}


async def test_fake_store_satisfies_the_protocol_boundary() -> None:
    fake: Store[FakeParcel] = MemoryFakeStore()

    assert await fake.enqueue(FakeParcel("p1", "hash-1")) is EnqueueOutcome.ENQUEUED
    assert await fake.enqueue(FakeParcel("p1", "hash-1")) is EnqueueOutcome.ALREADY_EXISTS


async def test_conflicting_content_hash_is_an_error_never_an_overwrite() -> None:
    fake: Store[FakeParcel] = MemoryFakeStore()

    assert await fake.enqueue(FakeParcel("p1", "hash-1")) is EnqueueOutcome.ENQUEUED
    with pytest.raises(ParcelConflictError) as caught:
        _ = await fake.enqueue(FakeParcel("p1", "hash-2"))

    error = caught.value
    assert isinstance(error, StoreError)
    assert error.parcel_id == "p1"
    assert error.stored_hash == "hash-1"
    assert error.attempted_hash == "hash-2"


async def test_settle_takes_the_whole_write_set_in_one_call() -> None:
    fake: Store[FakeParcel] = MemoryFakeStore()
    parcel = FakeParcel("p1", "hash-1")
    produced = tuple(FakeParcel(f"c{index}", f"hash-{index}") for index in range(3))

    await fake.settle(Settlement(parcel, produced))
    await fake.settle(Settlement(parcel))

    relay_settlement, terminal_settlement = fake.settlements
    assert relay_settlement.parcel is parcel
    assert relay_settlement.produced == produced
    assert terminal_settlement.parcel is parcel
    assert terminal_settlement.produced == ()


async def test_parcel_status_reconciles_a_batch_with_absent_ids() -> None:
    fake: Store[FakeParcel] = MemoryFakeStore()

    _ = await fake.enqueue(FakeParcel("p1", "hash-1"))
    status = await fake.parcel_status(["p1", "missing"])

    assert status["missing"] is None
    assert status["p1"] is not None
    assert status["p1"].status == "DELIVERING"


def test_store_surface_has_no_sqlite_specific_parameters() -> None:
    forbidden = {
        "journal_mode",
        "synchronous",
        "busy_timeout",
        "isolation_level",
        "detect_types",
        "check_same_thread",
    }

    for name in ("enqueue", "settle", "parcel_status"):
        method = getattr(Store, name)
        parameters = inspect.signature(method).parameters
        assert not forbidden.intersection(parameters), name
        connection = parameters["connection"]
        assert connection.kind is inspect.Parameter.KEYWORD_ONLY
        assert connection.default is None
        assert get_type_hints(method)["connection"] == (AsyncConnection | None)


def test_receipt_status_pins_the_vocabulary() -> None:
    hints = get_type_hints(ParcelStatus)

    assert hints["status"] is ReceiptStatus
    assert {status.value for status in ReceiptStatus} == {
        "DELIVERING",
        "DELIVERED",
        "DEAD",
        "CANCELLED",
        "DROPPED",
    }


def test_store_module_imports_no_host_frameworks() -> None:
    code = """
import sys
import courier.store
forbidden = ('nonebot', 'entari', 'launart', 'satori')
loaded = [name for name in sys.modules if name.lower().startswith(forbidden)]
assert not loaded, loaded
"""
    _ = subprocess.run([sys.executable, "-c", code], check=True)


def test_courier_source_never_creates_its_own_database_runtime() -> None:
    """engine 由宿主注入；courier 源码不得自建运行时或写死数据库方言。"""
    forbidden = ("create_async_engine", "create_engine", "sqlite+", "postgresql+", "mysql+", "mssql+")
    source_root = pathlib.Path(__file__).parent.parent / "packages" / "courier" / "src"

    offenders = sorted(
        f"{path.name}: {line.strip()}"
        for path in source_root.rglob("*.py")
        for line in path.read_text().splitlines()
        if any(token in line for token in forbidden)
    )

    assert not offenders, offenders
