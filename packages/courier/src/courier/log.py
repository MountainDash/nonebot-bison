"""Structured transport events on the caller's Loguru logger. Sink ownership stays with the caller."""

from contextlib import suppress
from typing import TYPE_CHECKING, Literal, final

from .parcel import Delivering, Parcel, ReceiptStatus

if TYPE_CHECKING:
    from loguru import Logger
else:
    # Loguru exposes Logger in its public stubs, but only the logger instance at runtime.
    from loguru import logger as _loguru_logger

    Logger = type(_loguru_logger)

__all__ = ["Logger", "TransportLog"]

type _Field = str | bool | int


@final
class TransportLog:
    def __init__(self, logger: Logger) -> None:
        self._logger: Logger = logger.bind(component="courier").opt(exception=False, depth=2)

    def _emit(self, level: Literal["DEBUG", "INFO", "WARNING", "ERROR"], event: str, fields: dict[str, _Field]) -> None:
        """Send an event name and safe scalar fields; a sink failure cannot undo a transport commit."""
        with suppress(Exception):
            self._logger.bind(event=event, **fields).log(level, event)

    def debug(self, event: str, **fields: _Field) -> None:
        self._emit("DEBUG", event, fields)

    def info(self, event: str, **fields: _Field) -> None:
        self._emit("INFO", event, fields)

    def warning(self, event: str, **fields: _Field) -> None:
        self._emit("WARNING", event, fields)

    def error(self, event: str, **fields: _Field) -> None:
        self._emit("ERROR", event, fields)

    def settled(self, parcel: Parcel, resource: str, status: ReceiptStatus) -> None:
        """The store may reject the outputs and write DEAD instead of the requested DELIVERED."""
        receipt = parcel.receipt
        warning = status in (ReceiptStatus.DEAD, ReceiptStatus.DELIVERING)
        details: dict[str, str] = {}
        if status != receipt.state.status:
            details["reason"] = "outputs_rejected"
        elif warning and receipt.last_failure is not None:
            details["error_kind"] = receipt.last_failure.kind.value
        if isinstance(receipt.state, Delivering) and receipt.state.next_attempt_at is not None:
            details["next_attempt_at"] = receipt.state.next_attempt_at.isoformat()
        write = self.warning if warning else self.info
        write(
            "delivery_settled",
            parcel_id=parcel.id,
            root_id=parcel.waybill.root_id,
            resource=resource,
            status=status.value,
            outcome_unknown=receipt.outcome_unknown,
            **details,
        )
