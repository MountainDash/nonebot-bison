"""Explicit sources of callable arguments from one delivery."""

import json
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Any, TypeIs, assert_never, cast

if TYPE_CHECKING:
    from typing_extensions import TypeForm

from pydantic import TypeAdapter

from ..parcel import Parcel


class _Field(Enum):
    PAYLOAD = "payload"
    METADATA = "metadata"


@dataclass(frozen=True, slots=True)
class _Key:
    name: str


type Selector = _Field | _Key


def is_selector(value: object) -> TypeIs[Selector]:
    return isinstance(value, (_Field, _Key))


# Python cannot type a default as both a declaration marker and the argument it supplies.
# Only these factories erase the marker type; the parameter keeps its annotation.
def FromPayload() -> Any:
    """Read the current parcel's payload."""
    return _Field.PAYLOAD


def FromMetadata() -> Any:
    """Read the current parcel's complete metadata object."""
    return _Field.METADATA


def MetaKey(key: str) -> Any:
    """Require this metadata key even when the declared type accepts null."""
    return _Key(key)


class ParcelInputError(ValueError):
    """This delivery cannot supply a declared parcel input."""


class MissingCurrentParcelError(ParcelInputError):
    """The caller didn't supply a delivery; this is not a defect in any stored parcel."""


@dataclass(frozen=True, slots=True)
class ParcelInput:
    label: str
    read: Callable[[Parcel], object]


CURRENT_PARCEL = ParcelInput("Parcel", lambda parcel: parcel)


def selector_label(selector: Selector) -> str:
    return f"metadata[{selector.name!r}]" if isinstance(selector, _Key) else selector.value


def compile_input(selector: Selector, annotation: object, location: str) -> ParcelInput:
    label = selector_label(selector)
    # Reflection erases the type-form annotation; TypeAdapter builds its schema here, not per call.
    adapter = TypeAdapter(cast("TypeForm[object]", annotation))

    def read(parcel: Parcel) -> object:
        match selector:
            case _Key(name):
                if name not in parcel.metadata:
                    raise ParcelInputError(f"{location}: missing {label}")
                value = parcel.metadata[name]
            case _Field.PAYLOAD:
                value = parcel.payload
            case _Field.METADATA:
                value = parcel.metadata
            case _:
                assert_never(selector)

        # Use JSON semantics: e.g. a strict datetime is still represented by a string on the wire.
        try:
            return adapter.validate_json(json.dumps(value, allow_nan=False), strict=True)
        except ValueError, TypeError:
            pass
        # Do not chain a validation exception containing the payload or metadata.
        raise ParcelInputError(f"{location}: invalid {label}")

    return ParcelInput(label, read)
