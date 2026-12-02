"""Parcel 与 Receipt 的数据模型、业务摘要与 JSON 往返测试。"""

import asyncio
import io
import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta, timezone

import anyio
import pytest
from pydantic import TypeAdapter, ValidationError

from courier.parcel import (
    Cancelled,
    Dead,
    Delivered,
    Delivering,
    Dropped,
    ErrorKind,
    Failure,
    JsonValue,
    Parcel,
    Receipt,
    ReceiptState,
    ReceiptStatus,
    Waybill,
    compute_content_hash,
)


def _sample_time() -> datetime:
    return datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    "state",
    [
        Delivering(),
        Delivering(phase="held", next_attempt_at=datetime(2026, 12, 1, 12, 5, tzinfo=timezone(timedelta(hours=8)))),
        Delivering(phase="executing"),
        Delivered(),
        Dead(),
        Cancelled(),
        Dropped(),
    ],
)
def test_parcel_json_round_trip_across_all_five_statuses(state: ReceiptState) -> None:
    receipt = Receipt(
        state=state,
        route=("fetch:rss", "render:card"),
        attempts={"fetch:rss": 1, "render:card": 2},
        outcome_unknown=state.status is ReceiptStatus.DELIVERED,
        last_failure=Failure(kind=ErrorKind.TRANSIENT, message="upstream timeout"),
    )
    parcel = Parcel(
        id="send:sub-1:post-42",
        waybill=Waybill(
            address="send:saa",
            kind="send",
            content_hash="publisher:v3:post-42",
            parent_id="render:post-42",
            root_id="send:sub-1:post-42",
            retry_of="send:sub-1:post-42:gen0",
            generation=1,
            created_at=_sample_time(),
        ),
        payload={"text": "正文", "images": ["art:abc"], "count": 2, "ok": True, "extra": None},
        metadata={"source_id": "rss:1", "nested": {"k": [1, 2.5]}},
        receipt=receipt,
    )

    encoded = parcel.model_dump_json()
    decoded = Parcel.model_validate_json(encoded)

    assert decoded == parcel
    assert type(decoded.receipt.state) is type(state)
    assert decoded.receipt.state.status is state.status
    assert decoded.receipt.last_failure == receipt.last_failure
    assert decoded.waybill.created_at == _sample_time()
    envelope = json.loads(encoded)
    assert set(envelope) == {"id", "waybill", "payload", "metadata", "receipt"}
    assert envelope["waybill"] == parcel.waybill.model_dump(mode="json")
    wire = envelope["receipt"]
    assert wire["state"]["status"] == state.status.value
    assert "status" not in wire
    if state.status.is_terminal:
        assert wire["state"] == {"status": state.status.value}


@pytest.mark.parametrize(
    ("tag", "variant"),
    [
        ("DELIVERING", Delivering),
        ("DELIVERED", Delivered),
        ("DEAD", Dead),
        ("CANCELLED", Cancelled),
        ("DROPPED", Dropped),
    ],
)
def test_receipt_state_decodes_wire_tag_to_concrete_variant(tag: str, variant: type[ReceiptState]) -> None:
    adapter: TypeAdapter[ReceiptState] = TypeAdapter(ReceiptState)
    state = adapter.validate_json(json.dumps({"status": tag}))
    assert type(state) is variant


def test_receipt_status_terminal_classification() -> None:
    assert not ReceiptStatus.DELIVERING.is_terminal
    for terminal in (ReceiptStatus.DELIVERED, ReceiptStatus.DEAD, ReceiptStatus.CANCELLED, ReceiptStatus.DROPPED):
        assert terminal.is_terminal


def test_parcel_new_defaults_root_id_and_computes_content_hash() -> None:
    payload: JsonValue = {"post_id": "42", "text": "news"}
    parcel = Parcel.new(
        id="report:42", address="render:basic", kind="report", payload=payload, created_at=_sample_time()
    )

    assert parcel.waybill.root_id == "report:42"
    assert parcel.waybill.parent_id is None
    assert parcel.waybill.retry_of is None
    assert parcel.waybill.generation == 0
    assert parcel.waybill.content_hash == compute_content_hash(payload)
    assert parcel.receipt.state == Delivering(phase="waiting")
    assert parcel.receipt.last_failure is None
    assert not parcel.receipt.outcome_unknown


def test_complete_and_itemized_waybills_encode_identically() -> None:
    stamp = _sample_time()
    waybill = Waybill(address="send:saa", kind="send", content_hash="host:42", root_id="root", created_at=stamp)
    metadata: dict[str, JsonValue] = {"source": "rss"}
    receipt = Receipt(route=("render:basic",))
    packed = Parcel.new(id="p", waybill=waybill, payload=None, metadata=metadata, receipt=receipt)
    assembled = Parcel.new(
        id="p",
        address="send:saa",
        kind="send",
        content_hash="host:42",
        root_id="root",
        created_at=stamp,
        payload=None,
        metadata=metadata,
        receipt=receipt,
    )
    assert packed.waybill is waybill
    assert packed == assembled
    assert packed.model_dump_json() == assembled.model_dump_json()


def test_waybill_and_individual_fields_cannot_be_mixed() -> None:
    waybill = Waybill(address="send:saa", kind="send", content_hash="host:42", root_id="root")
    with pytest.raises(TypeError, match="address"):
        Parcel.new(id="p", waybill=waybill, address=waybill.address, payload=None)  # pyright: ignore[reportCallIssue]
    with pytest.raises(TypeError, match="parent_id"):
        Parcel.new(id="p", waybill=waybill, parent_id=None, payload=None)  # pyright: ignore[reportCallIssue]


def test_content_hash_is_canonical_versioned_and_independent_of_lineage() -> None:
    h1 = compute_content_hash({"b": 2, "a": [1, {"y": True, "x": None}]})
    h2 = compute_content_hash({"a": [1, {"x": None, "y": True}], "b": 2})
    h_v2 = compute_content_hash({"a": [1, {"x": None, "y": True}], "b": 2}, version="v2")

    assert h1 == h2
    assert h1.startswith("v1:")
    assert h_v2.startswith("v2:")
    assert h1 != h_v2

    first = Parcel.new(
        id="p1",
        address="send:saa",
        kind="send",
        payload={"b": 2, "a": 1},
        parent_id="parent-1",
        root_id="root-1",
        created_at=_sample_time(),
    )
    replay = Parcel.new(
        id="p1:gen2",
        address="send:saa",
        kind="send",
        payload={"a": 1, "b": 2},
        parent_id="parent-2",
        root_id="p1:gen2",
        retry_of="dead-0",
        generation=2,
        created_at=_sample_time() + timedelta(minutes=10),
        receipt=Receipt(state=Dead(), outcome_unknown=True),
    )
    assert first.waybill.content_hash == replay.waybill.content_hash


def test_runtime_objects_are_rejected_in_payload_metadata_and_content_hash() -> None:
    runtime_objects: list[object] = [
        asyncio.Event(),
        anyio.Lock(),
        io.StringIO("file-handle"),
        object(),
        lambda: None,
        b"raw-bytes",
        {"set-item"},
        ("tuple-item",),
        float("nan"),
        float("inf"),
    ]

    for bad in runtime_objects:
        with pytest.raises(ValidationError):
            _ = Parcel.new(
                id="p1",
                address="fetch:rss",
                kind="fetch",
                payload=bad,  # pyright: ignore[reportArgumentType]
                content_hash="v1:fixed",
            )
        with pytest.raises(ValidationError):
            _ = Parcel.new(
                id="p1",
                address="fetch:rss",
                kind="fetch",
                payload={"ok": True},
                metadata={"bad": bad},  # pyright: ignore[reportArgumentType]
            )
        with pytest.raises(ValidationError):
            _ = compute_content_hash(bad)  # pyright: ignore[reportArgumentType]


def test_non_str_dict_keys_are_rejected() -> None:
    with pytest.raises(ValidationError):
        _ = Parcel.new(
            id="p1",
            address="fetch:rss",
            kind="fetch",
            payload={1: "bad"},  # pyright: ignore[reportArgumentType]
            content_hash="v1:fixed",
        )


def test_parcel_isolates_caller_mutable_inputs() -> None:
    raw_payload: dict[str, JsonValue] = {"items": ["a"]}
    raw_metadata: dict[str, JsonValue] = {"tag": "initial"}
    raw_attempts = {"fetch:rss": 1}

    parcel = Parcel.new(
        id="p1",
        address="fetch:rss",
        kind="fetch",
        payload=raw_payload,
        metadata=raw_metadata,
        receipt=Receipt(attempts=raw_attempts),
    )

    raw_payload["items"] = ["mutated"]
    raw_metadata["tag"] = "mutated"
    raw_attempts["fetch:rss"] = 99

    assert parcel.payload == {"items": ["a"]}
    assert parcel.metadata == {"tag": "initial"}
    assert parcel.receipt.attempts == {"fetch:rss": 1}


def test_parcel_and_receipt_invariants() -> None:
    naive = datetime(2026, 12, 1, 12, 0, 0)

    with pytest.raises(ValidationError):
        _ = Parcel.new(id="p1", address="a", kind="k", payload=None, created_at=naive)

    with pytest.raises(ValidationError):
        _ = Delivering(next_attempt_at=naive)

    with pytest.raises(ValidationError, match="generation >= 1"):
        _ = Parcel.new(id="p2", address="a", kind="k", payload=None, retry_of="p1", generation=0)

    with pytest.raises(ValidationError):
        _ = Parcel.new(id="p1", address="a", kind="k", payload=None, generation=True)

    with pytest.raises(ValidationError):
        _ = Receipt(attempts={"a": -1})

    with pytest.raises(ValidationError):
        _ = Receipt(route=("",))


def test_deserialization_rejects_malformed_json_and_unknown_or_missing_fields() -> None:
    parcel = Parcel.new(id="p1", address="fetch:rss", kind="fetch", payload={"ok": True}, created_at=_sample_time())
    valid_dict = parcel.model_dump(mode="json")

    with pytest.raises(ValidationError):
        _ = Parcel.model_validate_json("{not json")

    with pytest.raises(ValidationError):
        _ = Parcel.model_validate_json("[]")

    missing = dict(valid_dict)
    missing["waybill"] = dict(valid_dict["waybill"])
    _ = missing["waybill"].pop("content_hash")
    with pytest.raises(ValidationError):
        _ = Parcel.model_validate_json(json.dumps(missing))

    extra = dict(valid_dict)
    extra["unexpected"] = 1
    with pytest.raises(ValidationError):
        _ = Parcel.model_validate_json(json.dumps(extra))


@pytest.mark.parametrize(
    ("raw", "error"),
    [
        ('{"state":{"status":"DEAD","phase":"executing"}}', "extra_forbidden"),
        ('{"state":{"status":"DELIVERED","next_attempt_at":null}}', "extra_forbidden"),
        ('{"state":{"status":"DELIVERING","phase":"held","attempt_in_progress":true}}', "extra_forbidden"),
        ('{"state":{"status":"DELIVERING","phase":"unknown"}}', "literal_error"),
        ('{"state":{"status":"UNKNOWN"}}', "union_tag_invalid"),
        ('{"state":{"phase":"waiting"}}', "union_tag_not_found"),
        ('{"last_failure":{"kind":"transient"}}', "missing"),
        ('{"last_failure":{"message":"timeout"}}', "missing"),
        ('{"status":"DELIVERING","held":true}', "extra_forbidden"),
    ],
)
def test_receipt_rejects_invalid_wire_states(raw: str, error: str) -> None:
    with pytest.raises(ValidationError) as caught:
        _ = Receipt.model_validate_json(raw)
    assert error in {issue["type"] for issue in caught.value.errors()}


def test_parcel_module_imports_no_host_frameworks() -> None:
    code = """
import sys
import courier.parcel
forbidden = ('nonebot', 'entari', 'launart', 'satori')
loaded = [name for name in sys.modules if name.lower().startswith(forbidden)]
assert not loaded, loaded
"""
    _ = subprocess.run([sys.executable, "-c", code], check=True)
