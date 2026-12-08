"""Committed transport facts delivered to a host observer."""

from collections.abc import Callable
from dataclasses import dataclass

from .parcel import ReceiptStatus

__all__ = ["DeliverySettled", "Event", "ExecutionRecovered", "Observer"]


@dataclass(frozen=True, slots=True)
class ExecutionRecovered:
    """An interrupted execution was restored to waiting."""

    parcel_id: str


@dataclass(frozen=True, slots=True)
class DeliverySettled:
    """The receipt status committed for this parcel, including DELIVERING after a retry."""

    parcel_id: str
    status: ReceiptStatus


type Event = ExecutionRecovered | DeliverySettled
type Observer = Callable[[Event], None]
