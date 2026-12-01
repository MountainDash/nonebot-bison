import functools
from collections.abc import Callable, Sequence
from dataclasses import FrozenInstanceError
from typing import Annotated, final

import pytest

from courier._di import (
    Binding,
    BindingBackend,
    BindingPlan,
    DependencyKey,
    Depends,
    DuplicateProviderError,
    ExactBinding,
    ExactKeyBindingBackend,
    ExactProviderSpec,
    ParameterSpec,
    RegistrySnapshot,
    SignatureError,
    StrictGraphValidationBackend,
    ValidationReport,
    bind_plan,
    bind_providers,
    compile_plan,
)


@final
class Token:
    pass


@final
class OtherToken:
    pass


@final
class MissingOne:
    pass


@final
class MissingTwo:
    pass


@final
class ForwardA:
    pass


@final
class ForwardB:
    pass


def make_forward_a(_value: ForwardB) -> ForwardA:
    return ForwardA()


def make_forward_b() -> ForwardB:
    return ForwardB()


@final
class CycleA:
    pass


@final
class CycleB:
    pass


@final
class CycleC:
    pass


def make_cycle_a(_value: CycleB) -> CycleA:
    return CycleA()


def make_cycle_b(_value: CycleA) -> CycleB:
    return CycleB()


def make_indirect_a(_value: CycleB) -> CycleA:
    return CycleA()


def make_indirect_b(_value: CycleC) -> CycleB:
    return CycleB()


def make_indirect_c(_value: CycleA) -> CycleC:
    return CycleC()


def depends_self(
    value: Annotated[
        int, Depends(depends_self)  # pyright: ignore[reportUndefinedVariable, reportUnknownArgumentType]
    ],
) -> int:
    return value


def depends_left(
    value: Annotated[
        int, Depends(depends_right)  # pyright: ignore[reportUndefinedVariable, reportUnknownArgumentType]
    ],
) -> int:
    return value


def make_local_other(_value: Token) -> OtherToken:
    return OtherToken()


OTHER_DEFAULT = OtherToken()


def depends_right(value: Annotated[int, Depends(depends_left)]) -> int:
    return value


def _bind_graph(
    snapshot: RegistrySnapshot,
    roots: Sequence[BindingPlan],
    backends: Sequence[BindingBackend] | None = None,
) -> tuple[RegistrySnapshot, tuple[BindingPlan, ...]]:
    bound = bind_providers(snapshot, backends)
    return bound, tuple(bind_plan(root, bound, backends) for root in roots)


def _validate(
    snapshot: RegistrySnapshot,
    *roots: BindingPlan,
    backends: Sequence[BindingBackend] | None = None,
) -> ValidationReport:
    bound, plans = _bind_graph(snapshot, roots, backends)
    return StrictGraphValidationBackend().validate(bound, plans)


def test_exact_keys_and_annotated_markers_are_distinct() -> None:
    plain = ExactProviderSpec.from_factory(str, lambda: "plain")
    marked = ExactProviderSpec.from_factory(Annotated[str, "tenant"], lambda: "marked")
    snapshot = RegistrySnapshot((plain, marked))

    def root(_plain_value: str, _marked_value: Annotated[str, "tenant"]) -> None:
        pass

    bound, plans = _bind_graph(snapshot, (compile_plan(root),))
    report = StrictGraphValidationBackend().validate(bound, plans)

    assert report.ok
    (plain_binding,), (marked_binding,) = plans[0].bindings
    assert plain_binding.provider.key == DependencyKey.of(str)
    assert marked_binding.provider.key == DependencyKey.of(Annotated[str, "tenant"])


@pytest.mark.parametrize("annotation", [str, Annotated[str, "tenant"]])
def test_plain_and_marked_keys_never_fall_back_to_each_other(annotation: object) -> None:
    registered = Annotated[str, "tenant"] if annotation is str else str
    snapshot = RegistrySnapshot((ExactProviderSpec.from_factory(registered, lambda: "value"),))

    def plain_root(_value: str) -> None:
        pass

    def marked_root(_value: Annotated[str, "tenant"]) -> None:
        pass

    root = plain_root if annotation is str else marked_root
    report = _validate(snapshot, compile_plan(root))

    assert [issue.code for issue in report.issues] == ["missing"]
    assert report.issues[0].key == DependencyKey.of(annotation)


def test_dependency_key_rejects_unhashable_parts_at_construction() -> None:
    with pytest.raises(TypeError):
        _ = DependencyKey(["unhashable"])
    with pytest.raises(TypeError):
        _ = DependencyKey.of(Annotated[int, ["unhashable"]])


def test_declared_default_does_not_rescue_a_missing_binding() -> None:
    def root(_value: MissingOne | None = None) -> None:
        pass

    report = _validate(RegistrySnapshot(()), compile_plan(root))

    assert [issue.code for issue in report.issues] == ["missing"]
    assert report.issues[0].key == DependencyKey.of(MissingOne | None)
    assert "declared default does not rescue" in report.issues[0].message


def test_duplicate_exact_key_is_rejected_and_snapshot_is_frozen() -> None:
    provider = ExactProviderSpec.from_factory(Token, Token)
    with pytest.raises(DuplicateProviderError):
        _ = RegistrySnapshot((provider, provider))

    snapshot = RegistrySnapshot((provider,))
    attribute = "providers"
    with pytest.raises(FrozenInstanceError):
        setattr(snapshot, attribute, ())
    extended = RegistrySnapshot((*snapshot.providers, ExactProviderSpec.from_factory(OtherToken, OtherToken)))
    assert len(extended.providers) == 2
    assert len(snapshot.providers) == 1


def test_out_of_order_forward_declarations_bind() -> None:
    snapshot = RegistrySnapshot(
        (
            ExactProviderSpec.from_factory(ForwardA, make_forward_a),
            ExactProviderSpec.from_factory(ForwardB, make_forward_b),
        )
    )

    def root(_value: ForwardA) -> None:
        pass

    assert _validate(snapshot, compile_plan(root)).ok


def test_multiple_missing_needs_are_aggregated_and_sorted() -> None:
    def root(_z: MissingTwo, _a: MissingOne) -> None:
        pass

    report = _validate(RegistrySnapshot(), compile_plan(root))

    assert [issue.code for issue in report.issues] == ["missing", "missing"]
    assert [issue.parameter for issue in report.issues] == ["_a", "_z"]
    assert report == _validate(RegistrySnapshot(), compile_plan(root))


def test_provider_factory_transitive_missing_is_reported_even_when_unused() -> None:
    def needs_missing(_value: MissingOne) -> ForwardB:
        return ForwardB()

    snapshot = RegistrySnapshot(
        (
            ExactProviderSpec.from_factory(ForwardA, make_forward_a),
            ExactProviderSpec.from_factory(ForwardB, needs_missing),
        )
    )

    report = _validate(snapshot)

    assert [issue.code for issue in report.issues] == ["missing"]
    assert report.issues[0].owner.endswith("needs_missing")
    assert report.issues[0].key == DependencyKey.of(MissingOne)


def test_direct_provider_cycle_is_reported() -> None:
    def self_provider(value: CycleA) -> CycleA:
        return value

    report = _validate(RegistrySnapshot((ExactProviderSpec.from_factory(CycleA, self_provider),)))

    assert [issue.code for issue in report.issues] == ["provider_cycle"]
    assert report.issues[0].cycle[0] == report.issues[0].cycle[-1]


def test_indirect_provider_cycles_are_reported() -> None:
    direct = RegistrySnapshot(
        (ExactProviderSpec.from_factory(CycleA, make_cycle_a), ExactProviderSpec.from_factory(CycleB, make_cycle_b))
    )
    indirect = RegistrySnapshot(
        (
            ExactProviderSpec.from_factory(CycleA, make_indirect_a),
            ExactProviderSpec.from_factory(CycleB, make_indirect_b),
            ExactProviderSpec.from_factory(CycleC, make_indirect_c),
        )
    )

    for snapshot in (direct, indirect):
        report = _validate(snapshot)
        assert [issue.code for issue in report.issues] == ["provider_cycle"]


def test_direct_and_indirect_depends_cycles_are_reported() -> None:
    def direct(_value: Annotated[int, Depends(depends_self)]) -> None:
        pass

    def indirect(_value: Annotated[int, Depends(depends_left)]) -> None:
        pass

    for root, cycle_length in ((direct, 2), (indirect, 3)):
        report = _validate(RegistrySnapshot(), compile_plan(root))
        assert [issue.code for issue in report.issues] == ["depends_cycle"]
        assert len(report.issues[0].cycle) == cycle_length


def test_diamond_is_not_a_cycle() -> None:
    def make_d() -> Token:
        return Token()

    def make_b(_value: Token) -> CycleB:
        return CycleB()

    def make_c(_value: Token) -> CycleC:
        return CycleC()

    def make_a(_left: CycleB, _right: CycleC) -> CycleA:
        return CycleA()

    snapshot = RegistrySnapshot(
        (
            ExactProviderSpec.from_factory(Token, make_d),
            ExactProviderSpec.from_factory(CycleB, make_b),
            ExactProviderSpec.from_factory(CycleC, make_c),
            ExactProviderSpec.from_factory(CycleA, make_a),
        )
    )

    assert _validate(snapshot).ok


def test_needs_match_signature_semantics_before_and_after_binding() -> None:
    def root(
        _required: Annotated[str, "tenant"] = "still required",
        _ignored=42,  # pyright: ignore[reportMissingParameterType]
        _local_value: Annotated[OtherToken, Depends(make_local_other)] = OTHER_DEFAULT,
    ) -> None:
        pass

    unbound = compile_plan(root)
    snapshot = RegistrySnapshot((ExactProviderSpec.from_factory(Annotated[str, "tenant"], lambda: "value"),))
    bound, plans = _bind_graph(snapshot, (unbound,))

    assert unbound.needs == plans[0].needs == (DependencyKey.of(Annotated[str, "tenant"]),)
    assert [parameter.name for parameter in plans[0].parameters] == ["_required", "_local_value"]
    assert plans[0].dependencies[0].needs == (DependencyKey.of(Token),)
    report = StrictGraphValidationBackend().validate(bound, plans)
    assert [issue.key for issue in report.issues] == [DependencyKey.of(Token)]


def test_signature_errors_and_provider_depends_are_eager() -> None:
    def missing_annotation(_value) -> None:  # pyright: ignore[reportMissingParameterType, reportUnknownParameterType]
        pass

    def positional_only(_value: Token, /) -> None:
        pass

    def var_positional(*_args: Token) -> None:
        pass

    def var_keyword(**_kwargs: Token) -> None:
        pass

    def invalid_provider(_value: Annotated[Token, Depends(Token)]) -> OtherToken:
        return OtherToken()

    with pytest.raises(SignatureError):
        _ = compile_plan(missing_annotation)  # pyright: ignore[reportUnknownArgumentType]
    with pytest.raises(SignatureError, match="positional-only"):
        _ = compile_plan(positional_only)
    with pytest.raises(SignatureError, match="variadic"):
        _ = compile_plan(var_positional)
    with pytest.raises(SignatureError, match="variadic"):
        _ = compile_plan(var_keyword)
    with pytest.raises(SignatureError, match="must not use Depends"):
        _ = ExactProviderSpec.from_factory(OtherToken, invalid_provider)


def test_compile_plan_supports_class_init_and_callable_instance() -> None:
    @final
    class Service:
        token: Token

        def __init__(self, token: Token) -> None:
            self.token = token

    @final
    class CallableStation:
        def __call__(self, token: Token) -> Token:
            return token

    assert compile_plan(Service).needs == (DependencyKey.of(Token),)
    assert compile_plan(CallableStation()).needs == (DependencyKey.of(Token),)


def test_validation_never_invokes_exact_factories() -> None:
    calls: list[str] = []

    def token_factory() -> Token:
        calls.append("token")
        return Token()

    def other_factory(_token: Token) -> OtherToken:
        calls.append("other")
        return OtherToken()

    def root(_value: OtherToken) -> None:
        pass

    token_spec = ExactProviderSpec.from_factory(Token, token_factory)
    assert token_spec.plan.target is token_factory
    assert not hasattr(token_spec, "factory")
    snapshot = RegistrySnapshot((token_spec, ExactProviderSpec.from_factory(OtherToken, other_factory)))
    assert _validate(snapshot, compile_plan(root)).ok
    assert calls == []


@final
class NoBindings:
    def bind(self, parameter: ParameterSpec, snapshot: RegistrySnapshot) -> tuple[Binding, ...]:
        del parameter, snapshot
        return ()


@final
class IndependentValidation:
    def validate(self, snapshot: RegistrySnapshot, plans: Sequence[BindingPlan]) -> ValidationReport:
        del snapshot, plans
        return ValidationReport()


def test_custom_binding_and_validation_backends_are_independent() -> None:
    def root(_value: Token) -> None:
        pass

    snapshot = RegistrySnapshot((ExactProviderSpec.from_factory(Token, Token),))
    bound, plans = _bind_graph(snapshot, (compile_plan(root),), (NoBindings(),))
    assert [issue.code for issue in StrictGraphValidationBackend().validate(bound, plans).issues] == ["missing"]
    assert IndependentValidation().validate(bound, plans).ok

    exact_bound, exact_plans = _bind_graph(snapshot, (compile_plan(root),), (ExactKeyBindingBackend(),))
    assert StrictGraphValidationBackend().validate(exact_bound, exact_plans).ok


@final
class BySelectedKey:
    """Policy outside the DI core: a vocabulary alias may select other registered keys."""

    def __init__(self, *keys: object) -> None:
        self.keys: tuple[DependencyKey, ...] = tuple(DependencyKey.of(key) for key in keys)

    def bind(self, parameter: ParameterSpec, snapshot: RegistrySnapshot) -> tuple[Binding, ...]:
        del parameter
        return tuple(ExactBinding(spec) for spec in snapshot.providers if spec.key in self.keys)


def test_custom_backend_selects_real_provider_and_rejects_multiple_matches() -> None:
    def root(_value: OtherToken) -> None:
        pass

    snapshot = RegistrySnapshot(
        (ExactProviderSpec.from_factory(Token, Token), ExactProviderSpec.from_factory(str, lambda: ""))
    )
    plan = compile_plan(root)
    bound, (matched,) = _bind_graph(snapshot, (plan,), (BySelectedKey(Token),))
    assert StrictGraphValidationBackend().validate(bound, (matched,)).ok
    assert matched.bindings[0][0].provider is bound.providers[0]

    report = _validate(snapshot, plan, backends=(BySelectedKey(Token), BySelectedKey(str)))
    assert [issue.code for issue in report.issues] == ["ambiguous"]
    assert report.issues[0].key == DependencyKey.of(OtherToken)


def test_custom_backend_cycles_follow_selected_key_not_declared_key() -> None:
    def needs_token(_value: Token) -> OtherToken:
        return OtherToken()

    snapshot = RegistrySnapshot((ExactProviderSpec.from_factory(OtherToken, needs_token),))
    (issue,) = _validate(snapshot, backends=(BySelectedKey(OtherToken),)).issues
    assert issue.code == "provider_cycle"
    assert issue.cycle == (str(DependencyKey.of(OtherToken)),) * 2


@pytest.mark.parametrize("foreign_key", [OtherToken, Token])
def test_backend_cannot_select_unregistered_factory(foreign_key: object) -> None:
    foreign = ExactProviderSpec.from_factory(foreign_key, lambda: Token())

    class ForeignBackend:
        def bind(self, parameter: ParameterSpec, snapshot: RegistrySnapshot) -> tuple[Binding, ...]:
            del parameter, snapshot
            return (ExactBinding(foreign),)

    def root(_value: Token) -> None:
        pass

    snapshot = RegistrySnapshot((ExactProviderSpec.from_factory(Token, Token),))
    report = _validate(snapshot, compile_plan(root), backends=(ForeignBackend(),))
    assert [issue.code for issue in report.issues] == ["unregistered"]


def test_local_signatures_are_captured_before_binding(monkeypatch: pytest.MonkeyPatch) -> None:
    def local(token: Token) -> Token:
        return token

    def root(_first: Annotated[Token, Depends(local)], _second: Annotated[Token, Depends(local, cache=True)]) -> None:
        pass

    plan = compile_plan(root)
    assert plan.needs == ()
    (node,) = plan.dependencies
    assert node.target is local
    assert node.needs == (DependencyKey.of(Token),)
    first, second = (parameter.depends for parameter in plan.parameters)
    assert first is not None and not first.cache
    assert second is not None and second.cache
    field = "cache"
    with pytest.raises(FrozenInstanceError):
        setattr(first, field, True)

    monkeypatch.setattr(local, "__annotations__", {"token": OtherToken})
    snapshot = RegistrySnapshot((ExactProviderSpec.from_factory(Token, Token),))
    bound = bind_plan(plan, snapshot)
    assert bound.bindings == ((), ())
    assert bound.dependencies[0].needs == node.needs
    assert StrictGraphValidationBackend().validate(snapshot, (bound,)).ok


def test_duplicate_and_conflicting_depends_are_rejected() -> None:
    def duplicate(_value: Annotated[Token, Depends(Token), Depends(Token)]) -> None:
        pass

    def conflict(_value: Annotated[Token, Depends(Token), Depends(OtherToken)]) -> None:
        pass

    for target in (duplicate, conflict):
        with pytest.raises(SignatureError, match="multiple Depends"):
            _ = compile_plan(target)


def test_depends_default_is_not_an_alternative_declaration() -> None:
    default = Depends(Token)

    def root(_value: Annotated[object, Depends(OtherToken)] = default) -> None:
        pass

    with pytest.raises(SignatureError, match="Annotated, not a default"):
        _ = compile_plan(root)


def test_unsupported_local_signature_fails_at_compile_not_bind() -> None:
    def invalid(*_values: Token) -> Token:
        return Token()

    def root(_value: Annotated[Token, Depends(invalid)]) -> None:
        pass

    with pytest.raises(SignatureError, match="variadic"):
        _ = compile_plan(root)


def test_decorated_callables_and_partials_use_underlying_type_hints() -> None:
    def decorate[**P, R](fn: Callable[P, R]) -> Callable[P, R]:
        @functools.wraps(fn)
        def wrapped(*args: P.args, **kwargs: P.kwargs) -> R:
            return fn(*args, **kwargs)

        return wrapped

    @final
    class Service:
        @decorate
        def __init__(self, token: Token) -> None:
            pass

    @final
    class Factory:
        @decorate
        def __call__(self, token: Token) -> Token:
            return token

    @decorate
    def station(_fixed: int, token: Token) -> Token:
        return token

    for target in (Service, Factory(), functools.partial(station, 17)):
        spec = ExactProviderSpec.from_factory(OtherToken, target, singleton=False)
        assert not spec.singleton
        assert spec.plan.needs == (DependencyKey.of(Token),)
