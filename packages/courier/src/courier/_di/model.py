import functools
import inspect
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Annotated, Self, cast, get_args, get_origin, get_type_hints, override

type Factory = Callable[..., object]


class DIError(Exception):
    """Base class for dependency-injection errors."""


class SignatureError(DIError):
    """The callable cannot be invoked using declared keyword dependencies."""


class DuplicateProviderError(DIError):
    """An exact key was registered twice."""


def callable_name(target: object) -> str:
    module = cast("object", getattr(target, "__module__", None))
    name = cast("object", getattr(target, "__qualname__", None)) or type(target).__qualname__
    return f"{module}.{name}" if module else str(name)


def callable_type_hints(target: Factory) -> dict[str, object]:
    """Resolve hints on the declaration behind the signature, not on its wrapper."""

    def unwrap(call: Factory) -> Factory:
        return cast("Factory", inspect.unwrap(call))

    declaration = unwrap(target)
    while isinstance(declaration, functools.partial):
        declaration = unwrap(cast("Factory", declaration.func))
    if inspect.isclass(declaration):
        declaration = declaration.__init__
        if declaration is object.__init__:
            return {}
    elif not inspect.isroutine(declaration):
        declaration = type(declaration).__call__
    return cast("dict[str, object]", get_type_hints(unwrap(declaration), include_extras=True))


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
            base, *markers = cast("tuple[object, ...]", get_args(annotation))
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
    depends: Depends | None = None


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
        return tuple(parameter.key for parameter in self.parameters if parameter.depends is None)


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
    def ok(self) -> bool:
        return not self.issues


def _signature(target: Factory, *, provider: bool) -> BindingPlan:
    owner = callable_name(target)
    hints = callable_type_hints(target)
    parameters: list[ParameterSpec] = []
    for name, parameter in inspect.signature(target).parameters.items():
        if parameter.kind is inspect.Parameter.POSITIONAL_ONLY:
            raise SignatureError(f"{owner} parameter {name!r} is positional-only and cannot be injected")
        if parameter.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            raise SignatureError(f"{owner} variadic parameter {name!r} is not supported")
        default = cast("object", parameter.default)
        if isinstance(default, Depends):
            raise SignatureError(f"{owner} parameter {name!r}: Depends belongs in Annotated, not a default")
        if name not in hints:
            if default is inspect.Parameter.empty:
                raise SignatureError(f"{owner} parameter {name!r} has no type annotation")
            continue
        hint = hints[name]
        markers = cast("tuple[object, ...]", get_args(hint))[1:] if get_origin(hint) is Annotated else ()
        local = [marker for marker in markers if isinstance(marker, Depends)]
        if len(local) > 1:
            raise SignatureError(f"{owner} parameter {name!r} declares multiple Depends markers")
        if local and provider:
            raise SignatureError(f"provider {owner} must not use Depends")
        parameters.append(ParameterSpec(name, DependencyKey.of(hint), default, local[0] if local else None))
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
