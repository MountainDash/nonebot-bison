"""Instance-local component declarations and their optional courier stations."""

from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from inspect import iscoroutinefunction
from types import MappingProxyType
from typing import Annotated, Final, final

import anyio
from pydantic import BaseModel

from courier import station
from courier.di import DependencyKey, Depends
from courier.parcel import Parcel

from .component import Component, Kind, Managed, Stationed, StationPolicy

__all__ = ["Declaration", "Dock", "Registry"]

_STATIONED_KINDS: Final = frozenset({Kind.FETCHER, Kind.RENDERER, Kind.SENDER})
_DEFAULT_POLICY: Final = StationPolicy()


@dataclass(frozen=True, slots=True, kw_only=True)
class Dock[In, Out, Ctx = None]:
    """Host-side station wiring: binds parcel inputs/services and hands off business outputs."""

    route: station.Route
    channel: str
    resource: station.ResourceSelector
    bind: Callable[..., tuple[In, Ctx] | Awaitable[tuple[In, Ctx]]]
    handoff: Callable[[Parcel, Out], station.Output | Awaitable[station.Output]]
    order_by: station.ResourceSelector | None = None


@dataclass(frozen=True, slots=True)
class Declaration:
    config_model: type[BaseModel]
    route: station.Route | None
    needs: tuple[DependencyKey, ...]


def _validate(kind: object, config_model: object) -> None:
    """Check declarations from untyped component packages before installing a route."""
    if not isinstance(kind, Kind):
        raise ValueError("invalid component kind")
    if not isinstance(config_model, type) or not issubclass(config_model, BaseModel):
        raise TypeError("component config_model must be a Pydantic model")


def _require_policy(value: object) -> StationPolicy:
    if not isinstance(value, StationPolicy):
        raise TypeError("station_policy must be a StationPolicy")
    return value


def _station_policy(component: object, kind: Kind) -> StationPolicy | None:
    """Return the component's station policy if it requires a station, or None when inline."""
    if isinstance(component, Stationed):
        return _require_policy(component.station_policy)
    return _DEFAULT_POLICY if kind in _STATIONED_KINDS else None


@final
class Registry:
    def __init__(self, stations: station.Registry) -> None:
        self._stations = stations
        self._entries: dict[tuple[Kind, str], Declaration] = {}
        self._owners: dict[int, Managed] = {}
        self._sealed = False

    @property
    def entries(self) -> Mapping[tuple[Kind, str], Declaration]:
        return MappingProxyType(self._entries)

    def register[In, Out, Ctx](
        self,
        name: str,
        component: Component[In, Out, Ctx],
        *,
        dock: Dock[In, Out, Ctx] | None = None,
    ) -> None:
        """Install a station when required by kind or Stationed; reject mismatched dock arguments."""
        if self._sealed or self._stations.sealed:
            raise RuntimeError("component registration has closed")
        if not name.strip():
            raise ValueError("a component requires a name")
        _validate(component.kind, component.config_model)
        if not iscoroutinefunction(component.run):
            raise TypeError("component run must be async")
        policy = _station_policy(component, component.kind)
        key = (component.kind, name)
        if key in self._entries:
            raise ValueError(f"duplicate component: {component.kind}:{name}")
        if policy is None:
            if dock is not None:
                raise ValueError(f"inline component {component.kind}:{name} does not accept a dock")
            declaration = Declaration(component.config_model, None, ())
        else:
            if dock is None:
                raise ValueError(f"stationed component {component.kind}:{name} requires a dock")
            declaration = self._install(component, dock, policy)

        self._entries[key] = declaration
        if isinstance(component, Managed):
            self._owners[id(component)] = component

    def _install[In, Out, Ctx](
        self, component: Component[In, Out, Ctx], dock: Dock[In, Out, Ctx], policy: StationPolicy
    ) -> Declaration:
        # Binding must finish before courier counts an attempt or assumes an external effect.
        async def deliver(parent: Parcel, inputs: Annotated[tuple[In, Ctx], Depends(dock.bind)]) -> station.Output:
            item, ctx = inputs
            result = await component.run(item, ctx)
            output = dock.handoff(parent, result)
            return await output if isinstance(output, Awaitable) else output

        self._stations.register(
            dock.route.address,
            deliver,
            kind=dock.route.kind,
            channel=dock.channel,
            resource=dock.resource,
            order_by=dock.order_by,
            min_interval=policy.min_interval,
            side_effecting=component.kind is Kind.SENDER or policy.side_effecting,
        )
        target = self._stations.lookup(dock.route)
        assert target is not None
        return Declaration(component.config_model, dock.route, target.needs)

    @asynccontextmanager
    async def lifespan(self) -> AsyncGenerator[None]:
        """Enter once before worker startup; exit only after all invocations have stopped."""
        if self._sealed:
            raise RuntimeError("component lifetime already entered")
        self._sealed = True
        # Keep the shield outside any cancel scopes entered by component context managers.
        with anyio.CancelScope() as scope:
            stack = AsyncExitStack()
            try:
                for owner in self._owners.values():
                    await stack.enter_async_context(owner.lifespan())
                yield
            finally:
                # Owners release resources; they must not handle or suppress host failures.
                scope.shield = True
                await stack.aclose()
