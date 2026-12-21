"""Business components consume typed inputs and borrow only the services in their context."""

from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from typing import ClassVar, Protocol, runtime_checkable

from pydantic import BaseModel

__all__ = ["Component", "Kind", "Managed", "StationPolicy", "Stationed"]

_NO_INTERVAL = timedelta(0)


class Kind(StrEnum):
    FETCHER = "fetcher"
    PARSER = "parser"
    ENRICHER = "enricher"
    RENDERER = "renderer"
    SENDER = "sender"


class Component[In, Out, Ctx = None](Protocol):
    kind: ClassVar[Kind]
    config_model: ClassVar[type[BaseModel]]

    async def run(self, item: In, ctx: Ctx, /) -> Out: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class StationPolicy:
    """Station-level constraints owned by the component, distinct from source polling intervals."""

    min_interval: timedelta = _NO_INTERVAL
    side_effecting: bool = False

    def __post_init__(self) -> None:
        if self.min_interval < _NO_INTERVAL:
            raise ValueError("min_interval must be nonnegative")
        if type(self.side_effecting) is not bool:
            raise TypeError("side_effecting must be a bool")


@runtime_checkable
class Stationed(Protocol):
    """Declare that this component runs as its own station; class attribute, field, or property all satisfy it."""

    @property
    def station_policy(self) -> StationPolicy: ...


@runtime_checkable
class Managed(Protocol):
    """Optional lifetime for resources owned by the component across calls."""

    def lifespan(self) -> AbstractAsyncContextManager[None]: ...
