import asyncio
import subprocess
import sys
import threading
from collections.abc import Awaitable, Sequence
from functools import partial
from typing import Annotated, final, override

import anyio
import pytest

from courier.di import (
    Binding,
    BindingPlan,
    DependencyDispatcher,
    DependencyKey,
    DependencyValidationError,
    Depends,
    DispatcherFrozenError,
    DispatcherNotFrozenError,
    DuplicateProviderError,
    ExactBinding,
    ExactKeyBindingBackend,
    ParameterSpec,
    RegistrySnapshot,
    ResolutionError,
    StrictGraphValidationBackend,
    ValidationReport,
)


@final
class Token:
    pass


@final
class Box:
    def __init__(self, token: Token) -> None:
        self.token = token


def depends_cycle(value: Annotated[int, Depends(depends_cycle)]) -> int:  # pyright: ignore[reportUndefinedVariable, reportUnknownArgumentType]
    return value


async def test_forward_registration_and_freeze_aggregate_without_invoking_factories() -> None:
    dispatcher = DependencyDispatcher()
    calls: list[str] = []

    def box_factory(token: Token) -> Box:
        calls.append("box")
        return Box(token)

    dispatcher.register(Box, box_factory)

    @dispatcher.prepare_station
    def station(box: Box, label: str = "not a binding") -> tuple[Box, str]:
        return box, label

    assert station.needs == (DependencyKey.of(Box), DependencyKey.of(str))
    with pytest.raises(DispatcherNotFrozenError):
        _ = await station()
    with pytest.raises(DispatcherNotFrozenError):
        _ = await dispatcher.resolve(Box)
    report = dispatcher.validate()
    assert {(issue.code, issue.key) for issue in report.issues} == {
        ("missing", DependencyKey.of(Token)),
        ("missing", DependencyKey.of(str)),
    }
    with pytest.raises(DependencyValidationError) as caught:
        _ = dispatcher.freeze()
    assert caught.value.report == report

    @dispatcher.provider
    async def token_factory() -> Token:
        calls.append("token")
        return Token()

    dispatcher.register(str, lambda: "bound")
    with pytest.raises(DuplicateProviderError):
        dispatcher.register(Token, Token)
    _ = dispatcher.freeze()
    assert calls == []
    box, label = await station()
    assert box.token is await dispatcher.resolve(Token)
    assert label == "bound"
    assert calls == ["token", "box"]
    assert dispatcher.snapshot()[str(DependencyKey.of(Box))] == {
        "singleton": True,
        "needs": [str(DependencyKey.of(Token))],
    }


def test_service_and_depends_cycles_are_reported_together() -> None:
    dispatcher = DependencyDispatcher()

    def make_token(_box: Box) -> Token:
        return Token()

    dispatcher.register(Box, Box)
    dispatcher.register(Token, make_token)
    _ = dispatcher.prepare_station(depends_cycle)
    with pytest.raises(DependencyValidationError) as caught:
        _ = dispatcher.freeze()
    assert {issue.code for issue in caught.value.report.issues} == {"provider_cycle", "depends_cycle"}


class AliasBackend:
    def bind(self, parameter: ParameterSpec, snapshot: RegistrySnapshot) -> tuple[Binding, ...]:
        key = DependencyKey.of(Annotated[Token, "actual"]) if parameter.key.base is Token else parameter.key
        return tuple(ExactBinding(spec) for spec in snapshot.providers if spec.key == key)


async def test_alias_backend_uses_selected_key_and_canonical_factory_plan() -> None:
    dispatcher = DependencyDispatcher(binding_backends=(AliasBackend(),))

    def actual_token(_seed: str) -> Token:
        return Token()

    dispatcher.register(Box, Box)  # Box.token binds against the raw provider snapshot.
    dispatcher.register(Annotated[Token, "actual"], actual_token)
    dispatcher.register(str, lambda: "seed")

    @dispatcher.prepare_station
    def station(box: Box, alias: Token) -> tuple[Box, Token]:
        return box, alias

    _ = dispatcher.freeze()
    box, alias = await station()
    assert alias is box.token is await dispatcher.resolve(Annotated[Token, "actual"])


async def test_resolution_error_carries_local_and_actual_service_key_chain(capsys: pytest.CaptureFixture[str]) -> None:
    dispatcher = DependencyDispatcher(binding_backends=(AliasBackend(),))
    cause = ValueError("seed failed")

    def bad_seed() -> str:
        raise cause

    def make_token(seed: str) -> Token:
        raise AssertionError(seed)

    dispatcher.register(str, bad_seed)
    dispatcher.register(Annotated[Token, "actual"], make_token)
    dispatcher.register(Box, Box)

    def label(box: Box) -> int:
        raise AssertionError(box)

    @dispatcher.prepare_station
    def station(size: Annotated[int, Depends(label)]) -> int:
        return size

    _ = dispatcher.freeze()
    with pytest.raises(ResolutionError) as caught:
        _ = await station()
    keys = tuple(map(DependencyKey.of, (int, Box, Annotated[Token, "actual"], str)))
    assert caught.value.owner == station.owner
    assert caught.value.parameter == "size"
    assert caught.value.keys == keys
    frames: list[tuple[str, str | None, tuple[DependencyKey, ...]]] = []
    error: BaseException | None = caught.value
    while isinstance(error, ResolutionError):
        frames.append((error.owner.rsplit(".", 1)[-1], error.parameter, error.keys))
        error = error.__cause__
    assert ("label", "box", keys[1:]) in frames
    assert ("Box", "token", keys[2:]) in frames
    assert ("make_token", "seed", keys[3:]) in frames
    assert ("bad_seed", None, keys[3:]) in frames
    assert error is cause
    assert capsys.readouterr().err == ""


def test_ambiguous_backend_choices_fail_at_freeze() -> None:
    class AllProviders:
        def bind(self, parameter: ParameterSpec, snapshot: RegistrySnapshot) -> tuple[Binding, ...]:
            del parameter
            return tuple(ExactBinding(spec) for spec in snapshot.providers)

    dispatcher = DependencyDispatcher(binding_backends=(AllProviders(),))
    dispatcher.register(Token, Token)
    dispatcher.register(Annotated[Token, "other"], Token)
    _ = dispatcher.prepare_station(Box)
    with pytest.raises(DependencyValidationError) as caught:
        _ = dispatcher.freeze()
    (issue,) = caught.value.report.issues
    assert issue.parameter == "token"


async def test_foreign_callable_metadata_is_not_a_provider_or_depends_marker() -> None:
    @final
    class ForeignMarker:
        target = staticmethod(lambda: "foreign")
        cache = True

    foreign = ForeignMarker()

    def station(one: Annotated[str, foreign], two: Annotated[str, "tenant"]) -> tuple[str, str]:
        return one, two

    station.__dict__["__providers__"] = [foreign]
    dispatcher = DependencyDispatcher()
    dispatcher.register(str, lambda: "plain")
    dispatcher.register(Annotated[str, "tenant"], lambda: "tenant")
    prepared = dispatcher.prepare_station(station)
    assert not dispatcher.validate().is_ok
    dispatcher.register(Annotated[str, foreign], lambda: "selected")
    _ = dispatcher.freeze()
    assert await prepared() == ("selected", "tenant")


@pytest.mark.parametrize("singleton", [True, False])
async def test_overrides_apply_only_to_station_and_local_depends(singleton: bool) -> None:
    dispatcher = DependencyDispatcher()
    registered = Token()
    override = Token()
    dispatcher.register(Token, lambda: registered)
    dispatcher.register(Box, Box, singleton=singleton)

    def helper(token: Token) -> Token:
        return token

    @dispatcher.prepare_station
    def station(value: Annotated[Token, Depends(helper)], box: Box) -> tuple[Token, Box]:
        return value, box

    assert station.needs == (DependencyKey.of(Box), DependencyKey.of(Token))
    _ = dispatcher.freeze()
    with pytest.raises(ResolutionError, match="unknown overrides: typo"):
        _ = await station(overrides={"typo": None})
    value, box = await station(overrides={"token": override})
    assert value is override
    assert box.token is registered
    assert (await station(overrides={"value": None}))[0] is None
    assert (await station())[0] is registered
    assert ((await station())[1] is box) is singleton


async def test_cached_helpers_share_by_identity_only_on_opted_in_edges_per_call() -> None:
    dispatcher = DependencyDispatcher()

    # Distinct but equal, unhashable callables must not collide in the local cache.
    @final
    class Helper:
        @override
        def __eq__(self, other: object) -> bool:
            return isinstance(other, Helper)

        def __call__(self) -> Token:
            return Token()

    first = Helper()
    other = Helper()

    def nested(value: Annotated[Token, Depends(first, cache=True)]) -> Token:
        return value

    @dispatcher.prepare_station
    def station(
        a: Annotated[Token, Depends(first, cache=True)],
        b: Annotated[Token, Depends(first)],
        c: Annotated[Token, Depends(nested)],
        d: Annotated[Token, Depends(other, cache=True)],
    ) -> tuple[Token, Token, Token, Token]:
        return a, b, c, d

    _ = dispatcher.freeze()
    a, b, c, d = await station()
    assert a is c
    assert len({a, b, d}) == 3
    assert (await station())[0] is not a


async def test_singleton_single_flight_failure_retry_and_none_result() -> None:
    dispatcher = DependencyDispatcher()
    calls = 0
    cause = ValueError("try again")

    async def factory() -> None:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0)
        if calls == 1:
            raise cause

    dispatcher.register(Token, factory)

    @dispatcher.prepare_station
    def station(value: Token) -> Token:
        return value

    _ = dispatcher.freeze()
    with pytest.raises(ResolutionError) as caught:
        _ = await dispatcher.resolve(Token)
    assert caught.value.__cause__ is cause
    assert await asyncio.gather(*(station() for _ in range(12))) == [None] * 12
    assert await dispatcher.resolve(Token) is None
    assert calls == 2


async def test_cancelled_singleton_does_not_publish_and_waiter_retries() -> None:
    dispatcher = DependencyDispatcher()
    started = asyncio.Event()
    calls = 0

    async def factory() -> Token:
        nonlocal calls
        calls += 1
        if calls == 1:
            started.set()
            await asyncio.Future[None]()
        return Token()

    dispatcher.register(Token, factory)
    _ = dispatcher.freeze()
    constructing = asyncio.create_task(dispatcher.resolve(Token))
    _ = await started.wait()
    waiter = asyncio.create_task(dispatcher.resolve(Token))
    _ = constructing.cancel("stop")
    with pytest.raises(asyncio.CancelledError, match="stop"):
        _ = await constructing
    assert await waiter is await dispatcher.resolve(Token)
    assert calls == 2


@pytest.mark.parametrize("native_cancel", [False, True])
async def test_cancellation_waits_for_sync_factory_and_does_not_publish(native_cancel: bool) -> None:
    dispatcher = DependencyDispatcher()
    started = asyncio.Event()
    release = threading.Event()
    finished = threading.Event()
    loop = asyncio.get_running_loop()
    calls = 0

    def factory() -> Token:
        nonlocal calls
        calls += 1
        if calls == 1:
            _ = loop.call_soon_threadsafe(started.set)
            assert release.wait(timeout=5)
            finished.set()
        return Token()

    dispatcher.register(Token, factory)
    _ = dispatcher.freeze()
    scope = anyio.CancelScope()

    async def construct() -> None:
        with scope:
            _ = await dispatcher.resolve(Token)
        assert scope.cancelled_caught and finished.is_set()

    pending = asyncio.create_task(construct())
    try:
        _ = await started.wait()
        if native_cancel:
            _ = pending.cancel("stop")
        else:
            scope.cancel()
        await anyio.wait_all_tasks_blocked()
        assert not pending.done()
    finally:
        release.set()
    if native_cancel:
        with pytest.raises(asyncio.CancelledError, match="stop"):
            await pending
    else:
        await pending
    assert finished.is_set()
    _ = await dispatcher.resolve(Token)
    assert calls == 2


async def test_async_runs_on_loop_and_sync_awaitable_and_class_run_offloop() -> None:
    loop_thread = threading.get_ident()
    dispatcher = DependencyDispatcher()

    @final
    class AsyncFactory:
        async def __call__(self) -> Token:
            assert threading.get_ident() == loop_thread
            return Token()

    def helper(token: Token) -> Awaitable[Box]:
        assert threading.get_ident() != loop_thread

        async def result() -> Box:
            assert threading.get_ident() == loop_thread
            return Box(token)

        return result()

    dispatcher.register(Token, partial(AsyncFactory()))

    @dispatcher.prepare_station
    def station(box: Annotated[Box, Depends(helper)]) -> Box:
        assert threading.get_ident() != loop_thread
        return box

    _ = dispatcher.freeze()
    assert (await station()).token is await dispatcher.resolve(Token)


async def test_station_business_exception_and_cancellation_propagate_unchanged(
    capsys: pytest.CaptureFixture[str],
) -> None:
    dispatcher = DependencyDispatcher()
    failure = ValueError("business failure")
    cancelled = asyncio.CancelledError("cancelled")

    @dispatcher.prepare_station
    def broken() -> None:
        raise failure

    @dispatcher.prepare_station
    async def interrupted() -> None:
        raise cancelled

    _ = dispatcher.freeze()
    with pytest.raises(ValueError) as business:
        _ = await broken()
    with pytest.raises(asyncio.CancelledError) as cancellation:
        _ = await interrupted()
    assert business.value is failure
    assert cancellation.value is cancelled
    assert not capsys.readouterr().err


async def test_backends_are_used_before_execution_and_frozen_afterwards() -> None:
    @final
    class Validator:
        calls: int = 0

        def validate(self, snapshot: RegistrySnapshot, plans: Sequence[BindingPlan]) -> ValidationReport:
            self.calls += 1
            return StrictGraphValidationBackend().validate(snapshot, plans)

    dispatcher = DependencyDispatcher(binding_backends=())
    dispatcher.register(Token, Token)
    prepared = dispatcher.prepare_station(Box)
    assert not dispatcher.validate().is_ok
    validator = Validator()
    dispatcher.set_binding_backends((ExactKeyBindingBackend(),))
    dispatcher.set_validation_backend(validator)
    _ = dispatcher.freeze()
    assert (await prepared()).token is await dispatcher.resolve(Token)
    assert validator.calls == 1
    with pytest.raises(DispatcherFrozenError):
        dispatcher.set_binding_backends(())
    with pytest.raises(DispatcherFrozenError):
        dispatcher.set_validation_backend(validator)
    with pytest.raises(DispatcherFrozenError):
        dispatcher.register(str, str)
    with pytest.raises(DispatcherFrozenError):
        _ = dispatcher.prepare_station(Box)
    with pytest.raises(DispatcherFrozenError):
        _ = dispatcher.freeze()


def test_clean_import_has_no_injection_or_host_frameworks() -> None:
    code = """
import sys
import courier.di
forbidden = {'arclet', 'nonebot', 'entari', 'launart', 'satori'}
assert not forbidden.intersection(name.split('.')[0] for name in sys.modules)
"""
    _ = subprocess.run([sys.executable, "-c", code], check=True)
