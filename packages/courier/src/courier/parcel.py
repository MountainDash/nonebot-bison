"""Parcel and Receipt data models with strict JSON round-trip validation.

Every field on a Parcel or Receipt must round-trip through JSON losslessly. Runtime objects
such as locks, events, connections, tasks, and file handles are rejected at construction.
"""

import hashlib
import json
from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, ClassVar, Literal, Self, TypedDict, Unpack, overload

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    NonNegativeInt,
    TypeAdapter,
    field_validator,
    model_validator,
)

__all__ = [
    "Cancelled",
    "Dead",
    "Delivered",
    "Delivering",
    "Dropped",
    "ErrorKind",
    "Failure",
    "JsonValue",
    "Parcel",
    "Receipt",
    "ReceiptState",
    "ReceiptStatus",
    "Waybill",
    "compute_content_hash",
]

type _NonEmptyStr = Annotated[str, Field(min_length=1)]
_VARIANT: TypeAdapter[str] = TypeAdapter(_NonEmptyStr)


class _WireModel(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, extra="forbid", strict=True, allow_inf_nan=False)


_JSON_ADAPTER: TypeAdapter[JsonValue] = TypeAdapter(JsonValue, config=ConfigDict(strict=True, allow_inf_nan=False))


class ReceiptStatus(StrEnum):
    """Lifecycle states of a parcel receipt."""

    DELIVERING = "DELIVERING"
    DELIVERED = "DELIVERED"
    DEAD = "DEAD"
    CANCELLED = "CANCELLED"
    DROPPED = "DROPPED"

    @property
    def is_terminal(self) -> bool:
        """Whether this status ends automatic delivery for the current generation."""
        return self is not ReceiptStatus.DELIVERING


class ErrorKind(StrEnum):
    """Classification of the last failure recorded on a receipt."""

    TRANSIENT = "transient"
    PERMANENT = "permanent"
    ROUTING = "routing"
    FANOUT_EXCEEDED = "fanout_exceeded"
    CREDENTIAL = "credential"


def compute_content_hash(content: JsonValue, *, version: str = "v1") -> str:
    """Compute a deterministic, version-prefixed digest of business content.

    Only pass business payload data here — never include execution lineage, scheduling
    timestamps, or receipt fields, so replays and retries compare identical hashes.
    """
    if not version:
        raise ValueError("version must be a non-empty str")
    normalized = _JSON_ADAPTER.validate_python(content)
    canonical = json.dumps(normalized, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return f"{version}:{digest}"


class Delivering(_WireModel):
    """Unsettled delivery. Holding a parcel does not reset its backoff deadline."""

    status: Literal[ReceiptStatus.DELIVERING] = ReceiptStatus.DELIVERING
    phase: Literal["waiting", "held", "executing"] = "waiting"
    next_attempt_at: AwareDatetime | None = None


class Delivered(_WireModel):
    status: Literal[ReceiptStatus.DELIVERED] = ReceiptStatus.DELIVERED


class Dead(_WireModel):
    status: Literal[ReceiptStatus.DEAD] = ReceiptStatus.DEAD


class Cancelled(_WireModel):
    status: Literal[ReceiptStatus.CANCELLED] = ReceiptStatus.CANCELLED


class Dropped(_WireModel):
    status: Literal[ReceiptStatus.DROPPED] = ReceiptStatus.DROPPED


type ReceiptState = Annotated[Delivering | Delivered | Dead | Cancelled | Dropped, Field(discriminator="status")]


class Failure(_WireModel):
    kind: ErrorKind
    message: str


class Receipt(_WireModel):
    """Delivery state and its history. A later success must not erase an earlier unknown outcome."""

    state: ReceiptState = Field(default_factory=Delivering)
    route: tuple[_NonEmptyStr, ...] = ()
    attempts: dict[_NonEmptyStr, NonNegativeInt] = Field(default_factory=dict)
    last_failure: Failure | None = None
    outcome_unknown: bool = False


class Waybill(_WireModel):
    """Destination, business digest and lineage of a single delivery."""

    address: _NonEmptyStr
    kind: _NonEmptyStr
    content_hash: _NonEmptyStr
    root_id: _NonEmptyStr
    parent_id: _NonEmptyStr | None = None
    redelivery_of: _NonEmptyStr | None = None
    restart_at: _NonEmptyStr | None = None
    generation: NonNegativeInt = 0
    created_at: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))

    @field_validator("created_at")
    @classmethod
    def _creation_instant(cls, value: datetime) -> datetime:
        # Local wall times can repeat. JSON carries the offset, but not the zone or fold.
        return value.astimezone(UTC)

    @model_validator(mode="after")
    def _validate_redelivery_generation(self) -> Self:
        if self.restart_at is not None and self.redelivery_of is None:
            raise ValueError("a restart_at entry point requires redelivery_of")
        if self.redelivery_of is not None and self.generation < 1:
            raise ValueError("redelivered parcel (redelivery_of set) must have generation >= 1")
        return self


def _require_waybill(value: object) -> Waybill:
    if not isinstance(value, Waybill):
        raise TypeError("waybill must be a Waybill")
    return value


class _WaybillOptions(TypedDict, total=False):
    content_hash: str | None
    root_id: str | None
    parent_id: str | None
    redelivery_of: str | None
    restart_at: str | None
    generation: int
    created_at: datetime | None


class _NewParcelFields(_WaybillOptions, total=False):
    address: str
    kind: str
    waybill: Waybill


class Parcel(_WireModel):
    """One delivery unit, with its own identity and a receipt recording its progress."""

    id: _NonEmptyStr
    waybill: Waybill
    payload: JsonValue
    metadata: dict[str, JsonValue] = Field(default_factory=dict)
    receipt: Receipt = Field(default_factory=Receipt)

    def derive(
        self,
        *,
        address: str,
        kind: str,
        variant: str,
        payload: JsonValue,
        new_root: bool = False,
        metadata: dict[str, JsonValue] | None = None,
        content_hash: str | None = None,
    ) -> Parcel:
        """Use a stable business variant for each output. Reordering siblings preserves their identities."""
        variant = _VARIANT.validate_python(variant, strict=True)
        key = json.dumps([self.id, address, variant], ensure_ascii=True, separators=(",", ":")).encode("ascii")
        return Parcel.new(
            id=f"child:{hashlib.sha256(key).hexdigest()}",
            address=address,
            kind=kind,
            payload=payload,
            metadata=metadata,
            content_hash=content_hash,
            parent_id=self.id,
            root_id=None if new_root else self.waybill.root_id,
            generation=self.waybill.generation,
            receipt=Receipt(route=self.receipt.route),
        )

    @overload
    @classmethod
    def new(
        cls,
        *,
        id: str,
        address: str,
        kind: str,
        payload: JsonValue,
        metadata: dict[str, JsonValue] | None = None,
        receipt: Receipt | None = None,
        **fields: Unpack[_WaybillOptions],
    ) -> Self: ...

    @overload
    @classmethod
    def new(
        cls,
        *,
        id: str,
        waybill: Waybill,
        payload: JsonValue,
        metadata: dict[str, JsonValue] | None = None,
        receipt: Receipt | None = None,
    ) -> Self: ...

    @classmethod
    def new(
        cls,
        *,
        id: str,
        payload: JsonValue,
        metadata: dict[str, JsonValue] | None = None,
        receipt: Receipt | None = None,
        **fields: Unpack[_NewParcelFields],
    ) -> Self:
        """Use a complete waybill unchanged, or fill one from individual fields, never both."""
        if "waybill" in fields:
            if mixed := fields.keys() - {"waybill"}:
                raise TypeError(f"waybill cannot be combined with: {', '.join(sorted(mixed))}")
            waybill = _require_waybill(fields["waybill"])
        else:
            if fields.get("content_hash") is None:
                fields["content_hash"] = compute_content_hash(payload)
            if fields.get("root_id") is None:
                fields["root_id"] = id
            if fields.get("created_at") is None:
                _ = fields.pop("created_at", None)
            waybill = Waybill.model_validate(fields)
        return cls(
            id=id,
            waybill=waybill,
            payload=payload,
            metadata={} if metadata is None else metadata,
            receipt=Receipt() if receipt is None else receipt,
        )
