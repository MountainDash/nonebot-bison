from collections.abc import Sequence
from dataclasses import replace
from typing import Protocol, final

from .model import Binding, BindingPlan, ExactBinding, ParameterSpec, RegistrySnapshot


class BindingBackend(Protocol):
    """Select registered providers for a parameter; multiple candidates are an ambiguity."""

    def bind(self, parameter: ParameterSpec, snapshot: RegistrySnapshot) -> tuple[Binding, ...]: ...


@final
class ExactKeyBindingBackend:
    def bind(self, parameter: ParameterSpec, snapshot: RegistrySnapshot) -> tuple[Binding, ...]:
        return tuple(ExactBinding(spec) for spec in snapshot.providers if spec.key == parameter.key)


def bind_plan(
    plan: BindingPlan,
    snapshot: RegistrySnapshot,
    backends: Sequence[BindingBackend] | None = None,
) -> BindingPlan:
    """Match the captured signatures without reading any callable's annotations again."""
    selected = (ExactKeyBindingBackend(),) if backends is None else backends

    def bind_one(node: BindingPlan) -> BindingPlan:
        bindings = tuple(
            tuple(candidate for backend in selected for candidate in backend.bind(parameter, snapshot))
            if parameter.depends is None
            else ()
            for parameter in node.parameters
        )
        return replace(node, bindings=bindings)

    return replace(bind_one(plan), dependencies=tuple(bind_one(node) for node in plan.dependencies))


def bind_providers(
    snapshot: RegistrySnapshot,
    backends: Sequence[BindingBackend] | None = None,
) -> RegistrySnapshot:
    return RegistrySnapshot(
        tuple(replace(spec, plan=bind_plan(spec.plan, snapshot, backends)) for spec in snapshot.providers)
    )
