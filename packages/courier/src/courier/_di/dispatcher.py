import functools
import inspect
from collections.abc import Awaitable, Callable, Mapping, Sequence
from concurrent.futures import Future
from dataclasses import dataclass
from typing import Any, TypeIs, assert_never, cast, final, overload

from anyio import Lock, create_task_group, to_thread
from anyio.lowlevel import checkpoint_if_cancelled

from ..parcel import Parcel
from .binding import BindingBackend, ExactKeyBindingBackend, bind_plan, bind_providers
from .errors import (
    DependencyValidationError,
    DispatcherFrozenError,
    DispatcherNotFrozenError,
    DuplicateProviderError,
    ResolutionError,
    SignatureError,
)
from .inputs import MissingCurrentParcelError, ParcelInput, ParcelInputError
from .model import (
    BindingPlan,
    DependencyKey,
    Depends,
    ExactProviderSpec,
    Factory,
    RegistrySnapshot,
    ValidationReport,
    callable_type_hints,
    compile_plan,
)
from .validation import StrictGraphValidationBackend, ValidationBackend


@dataclass(frozen=True, slots=True)
class _Compiled:
    snapshot: RegistrySnapshot
    calls: tuple[BindingPlan, ...]


def _is_awaitable[T](value: T | Awaitable[T]) -> TypeIs[Awaitable[T]]:
    return inspect.isawaitable(value)


@final
class BoundCall[T]:
    """One invocation with resolved arguments. Even a cancelled invocation consumes this call."""

    def __init__(self, target: Callable[[], T | Awaitable[T]]) -> None:
        self._target: Callable[[], T | Awaitable[T]] | None = target
        self._started: bool = False

    @property
    def started(self) -> bool:
        """True once the target has received control, including when it subsequently raises."""
        return self._started

    async def invoke(self) -> T:
        target = self._target
        if target is None:
            raise RuntimeError("this bound call has already been invoked")
        self._target = None

        unwrapped: object = target
        while isinstance(unwrapped, functools.partial):
            unwrapped = unwrapped.func
        if inspect.iscoroutinefunction(unwrapped) or inspect.iscoroutinefunction(type(unwrapped).__call__):
            self._started = True
            return await cast("Awaitable[T]", target())

        def run_in_thread() -> T | Awaitable[T]:
            self._started = True
            return target()

        # A native asyncio Task.cancel() bypasses AnyIO's thread shield. Let a child
        # own the worker so group exit still joins it before releasing a singleton lock.
        outcome = Future[T]()

        async def join_worker() -> None:
            try:
                value = await to_thread.run_sync(run_in_thread, abandon_on_cancel=False)
                outcome.set_result(await value if _is_awaitable(value) else value)
            except BaseException as error:
                # A callable's exceptions must not become task group ExceptionGroups.
                outcome.set_exception(error)

        async with create_task_group() as tasks:
            _ = tasks.start_soon(join_worker)
        await checkpoint_if_cancelled()
        return outcome.result(timeout=0)


def _chain(key: DependencyKey, error: Exception) -> tuple[DependencyKey, ...]:
    return (key, *error.keys) if isinstance(error, ResolutionError) else (key,)


@final
@dataclass(frozen=True, slots=True)
class PreparedCall[T]:
    """A callable and its declared local needs. Execution requires a successful freeze."""

    owner: str
    needs: tuple[DependencyKey, ...]
    _get_plan: Callable[[], BindingPlan]
    _bind: Callable[[Parcel | None, Mapping[str, object] | None], Awaitable[BoundCall[object]]]

    @property
    def plan(self) -> BindingPlan:
        return self._get_plan()

    async def bind(
        self, parcel: Parcel | None = None, *, overrides: Mapping[str, object] | None = None
    ) -> BoundCall[T]:
        # The return type belongs to the original target passed to prepare.
        return cast("BoundCall[T]", await self._bind(parcel, overrides))

    async def __call__(self, parcel: Parcel | None = None, *, overrides: Mapping[str, object] | None = None) -> T:
        call = await self.bind(parcel, overrides=overrides)
        return await call.invoke()


@final
class DependencyDispatcher:
    """Register providers and prepare calls, then freeze before executing either."""

    def __init__(
        self,
        *,
        binding_backends: Sequence[BindingBackend] | None = None,
        validation_backend: ValidationBackend | None = None,
    ) -> None:
        self._binding_backends = (ExactKeyBindingBackend(),) if binding_backends is None else tuple(binding_backends)
        self._validation_backend = StrictGraphValidationBackend() if validation_backend is None else validation_backend
        self._providers: dict[DependencyKey, ExactProviderSpec] = {}
        self._calls: list[BindingPlan] = []
        self._compiled: _Compiled | None = None
        self._frozen_specs: dict[DependencyKey, ExactProviderSpec] | None = None
        self._values: dict[DependencyKey, object] = {}
        self._locks: dict[DependencyKey, Lock] = {}

    def _ensure_mutable(self) -> None:
        if self._frozen_specs is not None:
            raise DispatcherFrozenError("dependency dispatcher is frozen")

    def set_binding_backends(self, backends: Sequence[BindingBackend]) -> None:
        self._ensure_mutable()
        self._binding_backends = tuple(backends)
        self._compiled = None

    def set_validation_backend(self, backend: ValidationBackend) -> None:
        self._ensure_mutable()
        self._validation_backend = backend

    def register(self, key: object, factory: Factory, *, singleton: bool = True) -> None:
        self._ensure_mutable()
        normalized = key if isinstance(key, DependencyKey) else DependencyKey.of(key)
        if normalized == DependencyKey.of(Parcel):
            raise SignatureError("Parcel is supplied per delivery, not registered as a service")
        if normalized in self._providers:
            raise DuplicateProviderError(f"duplicate exact provider: {normalized}")
        self._providers[normalized] = ExactProviderSpec.from_factory(normalized, factory, singleton=singleton)
        self._compiled = None

    @overload
    def provider[F: Factory](self, factory: F, *, singleton: bool = True) -> F: ...

    @overload
    def provider[F: Factory](self, *, singleton: bool = True) -> Callable[[F], F]: ...

    def provider(self, factory: Factory | None = None, *, singleton: bool = True) -> Any:
        """Register by return annotation and leave the original callable untouched."""

        # The overloads carry the decorated callable's type.
        def decorate[F: Factory](target: F) -> F:
            hints = callable_type_hints(target)
            if "return" not in hints:
                raise SignatureError(f"provider {target!r} has no return annotation")
            self.register(hints["return"], target, singleton=singleton)
            return target

        return decorate if factory is None else decorate(factory)

    def prepare[T](self, target: Callable[..., Awaitable[T] | T]) -> PreparedCall[T]:
        """Prepare argument injection for a callable without invoking it."""
        self._ensure_mutable()
        plan = compile_plan(target)
        index = len(self._calls)
        self._calls.append(plan)
        self._compiled = None
        needs = tuple(dict.fromkeys(key for item in (plan, *plan.dependencies) for key in item.needs))
        return PreparedCall(plan.owner, needs, lambda: self._plans().calls[index], functools.partial(self._call, index))

    def _plans(self) -> _Compiled:
        if self._compiled is None:
            snapshot = bind_providers(RegistrySnapshot(tuple(self._providers.values())), self._binding_backends)
            calls = tuple(bind_plan(plan, snapshot, self._binding_backends) for plan in self._calls)
            self._compiled = _Compiled(snapshot, calls)
        return self._compiled

    def validate(self) -> ValidationReport:
        compiled = self._plans()
        return self._validation_backend.validate(compiled.snapshot, compiled.calls)

    def freeze(self) -> ValidationReport:
        self._ensure_mutable()
        report = self.validate()
        if not report.is_ok:
            raise DependencyValidationError(report)
        self._frozen_specs = {spec.key: spec for spec in self._plans().snapshot.providers}
        return report

    async def _call(
        self,
        index: int,
        parcel: Parcel | None,
        overrides: Mapping[str, object] | None,
    ) -> BoundCall[object]:
        if self._frozen_specs is None:
            raise DispatcherNotFrozenError("freeze the dispatcher before executing a prepared call")
        plan = self._plans().calls[index]
        explicit = {} if overrides is None else dict(overrides)
        known = {
            param.name
            for item in (plan, *plan.dependencies)
            for param in item.parameters
            if not isinstance(param.source, ParcelInput)
        }
        if unknown := explicit.keys() - known:
            raise ResolutionError(f"unknown overrides: {', '.join(sorted(unknown))}", owner=plan.owner)
        return await self._bind_plan(plan, explicit, parcel)

    async def _bind_plan(
        self,
        root: BindingPlan,
        overrides: Mapping[str, object],
        parcel: Parcel | None = None,
    ) -> BoundCall[object]:
        helpers = {id(plan.target): plan for plan in root.dependencies}
        cache: dict[int, object] = {}

        async def derive(depends: Depends) -> object:
            identity = id(depends.target)
            if not depends.cache:
                return await (await bind(helpers[identity])).invoke()
            if identity not in cache:
                cache[identity] = await (await bind(helpers[identity])).invoke()
            return cache[identity]

        async def bind(plan: BindingPlan) -> BoundCall[object]:
            kwargs: dict[str, object] = {}
            for param, bindings in zip(plan.parameters, plan.bindings, strict=True):
                source = param.source
                if param.name in overrides and not isinstance(source, ParcelInput):
                    kwargs[param.name] = overrides[param.name]
                    continue
                match source:
                    case ParcelInput():
                        if parcel is None:
                            raise MissingCurrentParcelError(
                                f"{plan.owner} parameter {param.name!r}: no current Parcel for {source.label}"
                            )
                        value = source.read(parcel)
                    case Depends():
                        try:
                            value = await derive(source)
                        except ParcelInputError as error:
                            raise type(error)(f"{plan.owner} parameter {param.name!r} -> {error}") from error
                        except Exception as error:
                            raise ResolutionError(
                                "dependency resolution failed",
                                owner=plan.owner,
                                parameter=param.name,
                                keys=_chain(param.key, error),
                            ) from error
                    case None:
                        key = param.key
                        try:
                            (binding,) = bindings
                            key = binding.provider.key
                            value = await self._resolve_key(key)
                        except Exception as error:
                            keys = error.keys if isinstance(error, ResolutionError) else (key,)
                            raise ResolutionError(
                                "dependency resolution failed",
                                owner=plan.owner,
                                parameter=param.name,
                                keys=keys,
                            ) from error
                    case _:
                        assert_never(source)
                kwargs[param.name] = value
            return BoundCall(functools.partial(plan.target, **kwargs))

        return await bind(root)

    async def resolve[T](self, key: type[T] | DependencyKey | object) -> T:
        """Resolve a registered key. Only plain class keys infer T."""
        if self._frozen_specs is None:
            raise DispatcherNotFrozenError("freeze the dispatcher before resolving dependencies")
        normalized = key if isinstance(key, DependencyKey) else DependencyKey.of(key)
        if normalized not in self._frozen_specs:
            raise ResolutionError("no exact provider", owner="DependencyDispatcher.resolve", keys=(normalized,))
        return cast("T", await self._resolve_key(normalized))

    async def _resolve_key(self, key: DependencyKey) -> object:
        # Bindings identify a registration, not necessarily a fully bound factory plan.
        assert self._frozen_specs is not None
        spec = self._frozen_specs[key]
        try:
            if not spec.singleton:
                return await (await self._bind_plan(spec.plan, {})).invoke()
            if key not in self._values:
                async with self._locks.setdefault(key, Lock()):
                    if key not in self._values:
                        self._values[key] = await (await self._bind_plan(spec.plan, {})).invoke()
            return self._values[key]
        except Exception as error:
            raise ResolutionError("provider factory failed", owner=spec.name, keys=_chain(key, error)) from error

    def snapshot(self) -> dict[str, dict[str, object]]:
        return {
            str(key): {"singleton": spec.singleton, "needs": [str(need) for need in spec.plan.needs]}
            for key, spec in self._providers.items()
        }
