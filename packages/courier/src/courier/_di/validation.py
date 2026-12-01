from collections.abc import Callable, Hashable, Sequence
from inspect import Parameter
from typing import Protocol, final

from .model import BindingPlan, DependencyKey, ExactProviderSpec, RegistrySnapshot, ValidationIssue, ValidationReport


class ValidationBackend(Protocol):
    """Check the bound snapshot and root plans without running their callables."""

    def validate(self, snapshot: RegistrySnapshot, plans: Sequence[BindingPlan]) -> ValidationReport: ...


def _cycles[N: Hashable](graph: dict[N, tuple[N, ...]], label: Callable[[N], str]) -> tuple[tuple[N, ...], ...]:
    state: dict[N, int] = {}
    stack: list[N] = []
    found: set[tuple[N, ...]] = set()

    def visit(node: N) -> None:
        state[node] = 1
        stack.append(node)
        for following in sorted(graph[node], key=label):
            if following not in graph:
                continue
            if state.get(following, 0) == 0:
                visit(following)
            elif state[following] == 1:
                loop = stack[stack.index(following) :]
                rotations = [tuple(loop[index:] + loop[:index]) for index in range(len(loop))]
                found.add(min(rotations, key=lambda cycle: tuple(label(node) for node in cycle)))
        _ = stack.pop()
        state[node] = 2

    for node in sorted(graph, key=label):
        if state.get(node, 0) == 0:
            visit(node)
    return tuple(sorted(found, key=lambda cycle: tuple(label(node) for node in cycle)))


def _requirements(
    plan: BindingPlan, registered: dict[DependencyKey, ExactProviderSpec], issues: list[ValidationIssue]
) -> tuple[DependencyKey, ...]:
    edges: list[DependencyKey] = []
    for index, parameter in enumerate(plan.parameters):
        if parameter.depends is not None:
            continue
        candidates = plan.bindings[index] if index < len(plan.bindings) else ()
        subject = f"{plan.owner} parameter {parameter.name!r}"
        if len(candidates) == 0:
            code, message = "missing", f"{subject} needs {parameter.key}"
            if parameter.default is not Parameter.empty:
                message += " (declared default does not rescue)"
        elif len(candidates) > 1:
            names = ", ".join(sorted(str(binding.provider.key) for binding in candidates))
            code, message = "ambiguous", f"{subject} has multiple binding candidates: {names}"
        else:
            selected = candidates[0].provider
            actual = registered.get(selected.key)
            # Binding a provider creates a new immutable spec but preserves the underlying registration.
            if actual and actual.plan.target is selected.plan.target and actual.singleton == selected.singleton:
                edges.append(selected.key)
                continue
            code, message = "unregistered", f"{subject} selects unregistered provider {selected.key}: {selected.name}"
        issues.append(ValidationIssue(code, message, plan.owner, parameter.name, parameter.key))
    return tuple(edges)


@final
class StrictGraphValidationBackend:
    def validate(self, snapshot: RegistrySnapshot, plans: Sequence[BindingPlan]) -> ValidationReport:
        issues: list[ValidationIssue] = []
        registered = {spec.key: spec for spec in snapshot.providers}
        provider_graph = {key: _requirements(spec.plan, registered, issues) for key, spec in registered.items()}
        for cycle in _cycles(provider_graph, str):
            names = tuple(str(key) for key in (*cycle, cycle[0]))
            issues.append(
                ValidationIssue("provider_cycle", "provider cycle: " + " -> ".join(names), names[0], cycle=names)
            )

        for root in plans:
            graph: dict[int, tuple[int, ...]] = {}
            labels: dict[int, str] = {}
            for node in (root, *root.dependencies):
                _ = _requirements(node, registered, issues)
                labels[id(node.target)] = node.owner
                graph[id(node.target)] = tuple(id(p.depends.target) for p in node.parameters if p.depends is not None)
            for cycle in _cycles(graph, labels.__getitem__):
                names = tuple(labels[identity] for identity in (*cycle, cycle[0]))
                issues.append(
                    ValidationIssue("depends_cycle", "Depends cycle: " + " -> ".join(names), names[0], cycle=names)
                )
        return ValidationReport(tuple(dict.fromkeys(issues)))
