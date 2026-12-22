"""Store 的事务参与接口、通用写集与宿主边界。"""

import inspect
import pathlib
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from typing import assert_type, get_type_hints

import pytest
from sqlalchemy.ext.asyncio import AsyncConnection

from courier.store import ParcelStatus, ReceiptStatus, Settlement, Store


def test_settlement_keeps_positional_outputs_and_an_optional_keyword_only_resource_deadline() -> None:
    deadline = datetime(2026, 1, 1, tzinfo=timezone(timedelta(hours=8)))
    relay = Settlement("parent", ("first", "second"), resource_available_at=deadline)
    _ = assert_type(relay, Settlement[str])
    assert relay.produced == ("first", "second")
    assert relay.resource_available_at == deadline
    assert Settlement("parent").resource_available_at is None
    param = inspect.signature(Settlement).parameters["resource_available_at"]
    assert param.kind is inspect.Parameter.KEYWORD_ONLY
    with pytest.raises(ValueError, match="resource_available_at"):
        _ = Settlement("parent", resource_available_at=datetime(2026, 1, 1))


def test_unordered_or_lazy_outputs_are_not_accepted_as_a_normalized_write_set() -> None:
    with pytest.raises(TypeError, match="produced"):
        _ = Settlement("parent", {"child"})  # pyright: ignore[reportArgumentType]
    iterator = iter(("child",))
    with pytest.raises(TypeError, match="produced"):
        _ = Settlement("parent", iterator)  # pyright: ignore[reportArgumentType]
    assert next(iterator) == "child"


def test_store_surface_has_no_sqlite_specific_parameters() -> None:
    forbidden = {
        "journal_mode",
        "synchronous",
        "busy_timeout",
        "isolation_level",
        "detect_types",
        "check_same_thread",
    }

    for name in ("enqueue", "settle", "redeliver", "parcel_status"):
        method = getattr(Store, name)
        parameters = inspect.signature(method).parameters
        assert not forbidden.intersection(parameters), name
        connection = parameters["connection"]
        assert connection.kind is inspect.Parameter.KEYWORD_ONLY
        assert connection.default is None
        assert get_type_hints(method)["connection"] == (AsyncConnection | None)
    for name in ("waiting_heads", "begin_attempt", "recover_interrupted"):
        parameters = inspect.signature(getattr(Store, name)).parameters
        assert "connection" not in parameters and not forbidden.intersection(parameters), name
    assert get_type_hints(Store[str].settle)["return"] is ParcelStatus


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


def test_shared_types_import_without_presets_and_memory_store_without_host_frameworks() -> None:
    code = """
import sys
from courier import Courier
from courier.station import ResourceSelector, Route
from courier.store import DeadLetter, Lane, StoredParcel, WaitingHead
assert not any(name == 'courier.presets' or name.startswith('courier.presets.') for name in sys.modules)

import courier.presets.memory_store
from courier.presets.sqlite_store.schema import metadata, check_schema_version, install_schema
assert 'courier_parcels' in metadata.tables
forbidden = ('nonebot', 'entari', 'launart', 'satori', 'alembic')
loaded = [name for name in sys.modules if name.lower().startswith(forbidden)]
assert not loaded, loaded
"""
    _ = subprocess.run([sys.executable, "-c", code], check=True)


def test_courier_source_never_creates_its_own_database_runtime() -> None:
    """engine 由宿主注入，courier 不自建运行时或内置数据库连接串。"""
    forbidden = ("create_async_engine", "create_engine", "sqlite+", "postgresql+", "mysql+", "mssql+")
    source_root = pathlib.Path(__file__).parent.parent / "packages" / "courier" / "src"

    offenders = sorted(
        f"{path.name}: {line.strip()}"
        for path in source_root.rglob("*.py")
        for line in path.read_text().splitlines()
        if any(token in line for token in forbidden)
    )

    assert not offenders, offenders
