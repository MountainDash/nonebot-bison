"""A station declares its input route and how new parcels select their lane and resource."""

from collections.abc import AsyncGenerator, AsyncIterable, Awaitable, Callable, Iterable, Mapping, Set
from dataclasses import dataclass, field
from datetime import timedelta
from types import MappingProxyType
from typing import Literal, NamedTuple, NotRequired, Protocol, Self, TypedDict, Unpack, final, overload

from anyio import to_thread

from .di import BoundCall, DependencyDispatcher, DependencyKey, DependencyValidationError, PreparedCall
from .parcel import ErrorKind, Parcel, Waybill

__all__ = [
    "AdmissionSelector",
    "Credential",
    "FailureReason",
    "FanoutExceeded",
    "InvalidStationOutput",
    "Output",
    "Permanent",
    "Registry",
    "ResourceSelector",
    "Route",
    "Routing",
    "Selectors",
    "Station",
    "StationFailure",
    "Transient",
    "collect",
]

type Output = Parcel | Iterable[Parcel] | AsyncIterable[Parcel] | None
type ResourceSelector = Callable[[Parcel], str]
type _Target = Callable[..., Output | Awaitable[Output]]
_NO_INTERVAL = timedelta(0)


@dataclass(frozen=True, slots=True)
class Selectors:
    """Separate the order of work from the external limit shared by several lanes."""

    resource: ResourceSelector
    order_by: Callable[[Parcel], str]


type AdmissionSelector = ResourceSelector | Selectors


class _Options(TypedDict):
    channel: str
    resource: ResourceSelector
    kind: str
    order_by: NotRequired[Callable[[Parcel], str] | None]
    side_effecting: NotRequired[bool]
    min_interval: NotRequired[timedelta]


class _Registration(Protocol):
    def __call__[F: _Target](self, fn: F, /) -> F: ...


class Route(NamedTuple):
    address: str
    kind: str

    @classmethod
    def from_waybill(cls, waybill: Waybill) -> Self:
        return cls(address=waybill.address, kind=waybill.kind)


@final
@dataclass(frozen=True, slots=True, kw_only=True)
class Transient:
    """Independent minimum waits for the shared resource and the current parcel."""

    kind: Literal[ErrorKind.TRANSIENT] = field(default=ErrorKind.TRANSIENT, init=False)
    resource_retry_after: timedelta | None = None
    parcel_retry_after: timedelta | None = None

    def __post_init__(self) -> None:
        for name, delay in (
            ("resource_retry_after", self.resource_retry_after),
            ("parcel_retry_after", self.parcel_retry_after),
        ):
            if delay is not None and delay < _NO_INTERVAL:
                raise ValueError(f"{name} must be nonnegative")


@final
@dataclass(frozen=True, slots=True)
class Permanent:
    kind: Literal[ErrorKind.PERMANENT] = field(default=ErrorKind.PERMANENT, init=False)


@final
@dataclass(frozen=True, slots=True)
class Credential:
    kind: Literal[ErrorKind.CREDENTIAL] = field(default=ErrorKind.CREDENTIAL, init=False)


@final
@dataclass(frozen=True, slots=True)
class Routing:
    kind: Literal[ErrorKind.ROUTING] = field(default=ErrorKind.ROUTING, init=False)


@final
@dataclass(frozen=True, slots=True)
class FanoutExceeded:
    kind: Literal[ErrorKind.FANOUT_EXCEEDED] = field(default=ErrorKind.FANOUT_EXCEEDED, init=False)


type FailureReason = Transient | Permanent | Credential | Routing | FanoutExceeded


def _failure_reason(value: object) -> FailureReason:
    """Validate dynamically typed callers at the exception boundary."""
    if not isinstance(value, (Transient, Permanent, Credential, Routing, FanoutExceeded)):
        raise TypeError("reason must be a station failure variant")
    return value


@final
class StationFailure(Exception):
    """Report a failure reason and whether this call's external action might already have taken effect."""

    def __init__(
        self,
        reason: FailureReason,
        *,
        outcome_unknown: bool,
    ) -> None:
        self.reason: FailureReason = _failure_reason(reason)
        self.outcome_unknown: bool = outcome_unknown
        super().__init__(self.reason.kind.value)


class InvalidStationOutput(ValueError):
    """A station did not hand off an ordered collection of parcels."""


@dataclass(frozen=True, slots=True)
class Station:
    _call: PreparedCall[Output]
    channel: str
    min_interval: timedelta
    side_effecting: bool

    @property
    def needs(self) -> tuple[DependencyKey, ...]:
        return self._call.needs

    async def bind(self, parcel: Parcel) -> BoundCall[Output]:
        return await self._call.bind(parcel)

    async def invoke(self, parcel: Parcel) -> tuple[Parcel, ...]:
        call = await self.bind(parcel)
        return await collect(await call.invoke())


async def collect(output: Output) -> tuple[Parcel, ...]:
    match output:
        case None:
            return ()
        case Parcel() as child:
            return (child.model_copy(deep=True),)
        case AsyncIterable() as batch:
            return await _snapshot_async_batch(batch)
        case batch:
            # Iterating a lazy batch runs station code. Join it before handing off the snapshots.
            return await to_thread.run_sync(_snapshot_batch, batch, abandon_on_cancel=False)


async def _snapshot_async_batch(batch: AsyncIterable[Parcel]) -> tuple[Parcel, ...]:
    iterator = aiter(batch)
    try:
        children = [_snapshot_child(child) async for child in iterator]
    finally:
        # Rejected output must not leave a generator suspended at yield.
        if isinstance(iterator, AsyncGenerator):
            await iterator.aclose()
    return tuple(children)


_NON_BATCH = (Set, Mapping, str, bytes, bytearray)


def _snapshot_batch(batch: object) -> tuple[Parcel, ...]:
    """Snapshot a station's ordered batch without swallowing errors from its iterator."""
    if not isinstance(batch, Iterable) or isinstance(batch, _NON_BATCH):
        raise InvalidStationOutput("a batch must be an ordered iterable of parcels")
    return tuple(_snapshot_child(child) for child in batch)


def _snapshot_child(child: object) -> Parcel:
    if not isinstance(child, Parcel):
        raise InvalidStationOutput("each station output must be a parcel")
    return child.model_copy(deep=True)


@final
class Registry:
    """Share the resource view with the store; register each address only once."""

    def __init__(self, dispatcher: DependencyDispatcher | None = None) -> None:
        self._di = dispatcher if dispatcher is not None else DependencyDispatcher()
        self._routes: dict[Route, Station] = {}
        self._selectors: dict[Route, AdmissionSelector] = {}
        self._sealed = False

    @property
    def resources(self) -> Mapping[Route, AdmissionSelector]:
        return MappingProxyType(self._selectors)

    @property
    def sealed(self) -> bool:
        return self._sealed

    @overload
    def register(self, address: str, station: _Target, **options: Unpack[_Options]) -> None: ...

    @overload
    def register(self, address: str, **options: Unpack[_Options]) -> _Registration: ...

    def register(
        self,
        address: str,
        station: _Target | None = None,
        *,
        channel: str,
        resource: ResourceSelector,
        kind: str,
        order_by: Callable[[Parcel], str] | None = None,
        side_effecting: bool = False,
        min_interval: timedelta = _NO_INTERVAL,
    ) -> _Registration | None:
        """Register directly or decorate a function without changing its identity or signature.

        order_by selects the FIFO lane. Omit it to use the resource key for both purposes.
        Set side_effecting for an irreversible external result, such as a chat send.
        """
        if self._sealed:
            raise RuntimeError("station registration has closed")
        if station is None:

            def decorate[F: _Target](fn: F, /) -> F:
                self.register(
                    address,
                    fn,
                    channel=channel,
                    resource=resource,
                    order_by=order_by,
                    kind=kind,
                    side_effecting=side_effecting,
                    min_interval=min_interval,
                )
                return fn

            return decorate
        if not address or not channel or not kind or min_interval < _NO_INTERVAL:
            raise ValueError("stations require an address, channel, kind and a nonnegative resource interval")
        if any(route.address == address for route in self._routes):
            raise ValueError(f"duplicate station address: {address}")
        route = Route(address, kind)
        self._routes[route] = Station(self._di.prepare(station), channel, min_interval, side_effecting)
        self._selectors[route] = resource if order_by is None else Selectors(resource, order_by)

    def freeze(self) -> Mapping[Route, bool]:
        """Validate the declarations and freeze DI before recovering interrupted executions."""
        self._sealed = True
        intervals: dict[str, timedelta] = {}
        conflicts = {
            s.channel
            for s in self._routes.values()
            if intervals.setdefault(s.channel, s.min_interval) != s.min_interval
        }
        if conflicts:
            pacing = ValueError(f"conflicting resource intervals for channels: {', '.join(sorted(conflicts))}")
            report = self._di.validate()
            if not report.is_ok:
                raise ExceptionGroup("invalid stations", [pacing, DependencyValidationError(report)])
            raise pacing
        _ = self._di.freeze()
        return {key: station.side_effecting for key, station in self._routes.items()}

    def lookup(self, route: Route) -> Station | None:
        return self._routes.get(route)
