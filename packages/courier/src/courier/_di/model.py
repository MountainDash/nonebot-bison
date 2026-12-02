import functools
import inspect
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Annotated, Self, TypeAliasType, get_args, get_origin, get_type_hints, override

from pydantic import PydanticUserError

from ..parcel import Parcel
from .inputs import CURRENT_PARCEL, ParcelInput, compile_input, is_selector, selector_label

type Factory = Callable[..., object]


class DIError(Exception):
    """Base class for dependency-injection errors."""


class SignatureError(DIError):
    """The callable cannot be invoked using declared keyword dependencies."""


class DuplicateProviderError(DIError):
    """An exact key was registered twice."""


def callable_name(target: object) -> str:
    module = getattr(target, "__module__", None)
    name = getattr(target, "__qualname__", None) or type(target).__qualname__
    return f"{module}.{name}" if module else str(name)


def callable_type_hints(target: Factory) -> dict[str, object]:
    """Resolve hints on the declaration behind the signature, not on its wrapper."""

    def unwrap(call: Factory) -> Factory:
        return inspect.unwrap(call)

    declaration = unwrap(target)
    while isinstance(declaration, functools.partial):
        declaration = unwrap(declaration.func)
    if inspect.isclass(declaration):
        declaration = declaration.__init__
        if declaration is object.__init__:
            return {}
    elif not inspect.isroutine(declaration):
        declaration = type(declaration).__call__
    return get_type_hints(unwrap(declaration), include_extras=True)


@dataclass(frozen=True, slots=True)
class Depends:
    """Annotated metadata declaring a local dependency, optionally shared within one call."""

    target: Factory
    cache: bool = False


@dataclass(frozen=True, slots=True)
class DependencyKey:
    base: object
    markers: tuple[object, ...] = ()

    def __post_init__(self) -> None:
        _ = hash(self)

    @classmethod
    def of(cls, annotation: object) -> Self:
        if get_origin(annotation) is Annotated:
            base, *markers = get_args(annotation)
            return cls(base, tuple(marker for marker in markers if not isinstance(marker, Depends)))
        return cls(annotation)

    @override
    def __str__(self) -> str:
        base = callable_name(self.base) if isinstance(self.base, type) else str(self.base)
        return base if not self.markers else f"{base}[{', '.join(repr(marker) for marker in self.markers)}]"


@dataclass(frozen=True, slots=True)
class ParameterSpec:
    name: str
    key: DependencyKey
    default: object = inspect.Parameter.empty
    source: Depends | ParcelInput | None = None

    @property
    def depends(self) -> Depends | None:
        return self.source if isinstance(self.source, Depends) else None


@dataclass(frozen=True, slots=True)
class BindingPlan:
    """One signature; the root also owns a flat index of all reachable local signatures."""

    target: Factory
    parameters: tuple[ParameterSpec, ...]
    owner: str
    bindings: tuple[tuple[Binding, ...], ...] = ()
    dependencies: tuple[BindingPlan, ...] = ()

    @property
    def needs(self) -> tuple[DependencyKey, ...]:
        return tuple(parameter.key for parameter in self.parameters if parameter.source is None)


@dataclass(frozen=True, slots=True)
class ExactProviderSpec:
    key: DependencyKey
    plan: BindingPlan
    singleton: bool = True

    @classmethod
    def from_factory(cls, key: object, factory: Factory, *, singleton: bool = True) -> Self:
        normalized = key if isinstance(key, DependencyKey) else DependencyKey.of(key)
        return cls(normalized, compile_plan(factory, provider=True), singleton)

    @property
    def name(self) -> str:
        return self.plan.owner


@dataclass(frozen=True, slots=True)
class ExactBinding:
    provider: ExactProviderSpec


type Binding = ExactBinding
type ProviderSpec = ExactProviderSpec


@dataclass(frozen=True, slots=True)
class RegistrySnapshot:
    providers: tuple[ProviderSpec, ...] = ()

    def __post_init__(self) -> None:
        seen: set[DependencyKey] = set()
        for provider in self.providers:
            if provider.key in seen:
                raise DuplicateProviderError(f"duplicate exact provider: {provider.key}")
            seen.add(provider.key)


@dataclass(frozen=True, slots=True)
class ValidationIssue:
    code: str
    message: str
    owner: str
    parameter: str | None = None
    key: DependencyKey | None = None
    cycle: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ValidationReport:
    issues: tuple[ValidationIssue, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "issues", tuple(sorted(self.issues, key=repr)))

    @property
    def is_ok(self) -> bool:
        return not self.issues


def _parameter(owner: str, name: str, hint: object, default: object, provider: bool) -> ParameterSpec:
    location = f"{owner} parameter {name!r}"
    # A named Annotated alias carries the same declaration as its inline spelling.
    base = hint
    marks: list[object] = []
    visited: set[TypeAliasType] = set()
    while True:
        if isinstance(base, TypeAliasType) and base not in visited and get_origin(base.__value__) is Annotated:
            visited.add(base)
            base = base.__value__
        if get_origin(base) is not Annotated:
            break
        base, *inner = get_args(base)
        marks[:0] = inner
    sources = [m for m in marks if isinstance(m, Depends) or is_selector(m)]
    if is_selector(default) or isinstance(default, Depends):
        sources.append(default)
    if len(sources) > 1:
        labels = ["Depends" if isinstance(m, Depends) else selector_label(m) for m in sources]
        raise SignatureError(f"{location}: multiple input sources: {', '.join(labels)}")
    if isinstance(default, Depends):
        raise SignatureError(f"{location}: Depends belongs in Annotated, not a default")
    source = sources[0] if sources else None
    if isinstance(source, Depends):
        if provider:
            raise SignatureError(f"provider {owner} must not use Depends")
        return ParameterSpec(name, DependencyKey.of(hint), default, source)
    if source is None and hint is not Parcel:
        return ParameterSpec(name, DependencyKey.of(hint), default)
    if provider:
        raise SignatureError(f"{location}: a service factory cannot consume a parcel input")
    projection = CURRENT_PARCEL
    if source is not None:
        constraints = tuple(m for m in marks if not is_selector(m))
        target = Annotated[base, *constraints] if constraints else base
        try:
            projection = compile_input(source, target, location)
        except PydanticUserError as error:
            raise SignatureError(f"{location}: unsupported input type for {selector_label(source)}") from error
    return ParameterSpec(name, DependencyKey(base), source=projection)


def _signature(target: Factory, *, provider: bool) -> BindingPlan:
    owner = callable_name(target)
    hints = callable_type_hints(target)
    parameters: list[ParameterSpec] = []
    for name, parameter in inspect.signature(target).parameters.items():
        if parameter.kind is inspect.Parameter.POSITIONAL_ONLY:
            raise SignatureError(f"{owner} parameter {name!r} is positional-only and cannot be injected")
        if parameter.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            raise SignatureError(f"{owner} variadic parameter {name!r} is not supported")

        default = parameter.default
        if name not in hints:
            if default is inspect.Parameter.empty or is_selector(default) or isinstance(default, Depends):
                raise SignatureError(f"{owner} parameter {name!r} has no type annotation")
            continue
        parameters.append(_parameter(owner, name, hints[name], default, provider))
    return BindingPlan(target, tuple(parameters), owner)


def compile_plan(target: Factory, *, provider: bool = False) -> BindingPlan:
    """Capture each reachable signature once. Keep cycle edges as Depends targets for validation."""
    signatures: dict[int, BindingPlan] = {}

    def visit(current: Factory) -> None:
        if id(current) in signatures:
            return
        plan = _signature(current, provider=provider)
        signatures[id(current)] = plan
        for parameter in plan.parameters:
            if parameter.depends is not None:
                visit(parameter.depends.target)

    visit(target)
    root, *dependencies = signatures.values()
    return replace(root, dependencies=tuple(dependencies))
