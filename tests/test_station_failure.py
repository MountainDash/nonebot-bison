"""Failure variants constrain the fields a station can report."""

from dataclasses import FrozenInstanceError, fields
from datetime import timedelta
from inspect import signature
from typing import assert_type

import pytest

from courier.parcel import ErrorKind
from courier.station import Credential, FailureReason, FanoutExceeded, Permanent, Routing, StationFailure, Transient


@pytest.mark.parametrize(
    ("reason", "kind"),
    [
        (Transient(), ErrorKind.TRANSIENT),
        (Permanent(), ErrorKind.PERMANENT),
        (Credential(), ErrorKind.CREDENTIAL),
        (Routing(), ErrorKind.ROUTING),
        (FanoutExceeded(), ErrorKind.FANOUT_EXCEEDED),
    ],
)
@pytest.mark.parametrize("outcome_unknown", [False, True])
def test_each_variant_fixes_its_kind_and_preserves_the_calls_outcome(
    reason: FailureReason, kind: ErrorKind, outcome_unknown: bool
) -> None:
    error = StationFailure(reason, outcome_unknown=outcome_unknown)
    assert error.reason is reason and error.reason.kind is kind
    assert error.outcome_unknown is outcome_unknown
    assert error.args == (kind.value,) and str(error) == kind.value
    with pytest.raises(TypeError, match="kind"):
        _ = signature(type(reason)).bind(kind=kind)
    for member in fields(reason):
        with pytest.raises(FrozenInstanceError):
            setattr(reason, member.name, getattr(reason, member.name))


@pytest.mark.parametrize("reason", [Permanent(), Credential(), Routing(), FanoutExceeded()])
@pytest.mark.parametrize("field", ["resource_retry_after", "parcel_retry_after"])
def test_terminal_variants_have_no_delay_fields(
    reason: Permanent | Credential | Routing | FanoutExceeded, field: str
) -> None:
    assert not hasattr(reason, field)
    with pytest.raises(TypeError, match=field):
        _ = signature(type(reason)).bind(**{field: timedelta(seconds=1)})


def test_failure_wrapper_requires_the_outcome_and_places_delays_on_the_reason() -> None:
    call = signature(StationFailure)
    with pytest.raises(TypeError, match="outcome_unknown"):
        _ = call.bind(Transient())
    for field in ("retry_after", "resource_retry_after", "parcel_retry_after"):
        with pytest.raises(TypeError, match=field):
            _ = call.bind(Transient(), outcome_unknown=False, **{field: timedelta(seconds=1)})


@pytest.mark.parametrize("reason", [ErrorKind.TRANSIENT, "transient", None])
def test_untyped_callers_must_also_supply_a_failure_variant(reason: object) -> None:
    # Signature binding exercises a dynamically typed caller without widening the public API.
    arguments = signature(StationFailure).bind(reason, outcome_unknown=False)
    with pytest.raises(TypeError, match="reason must be a station failure variant"):
        _ = StationFailure(*arguments.args, **arguments.kwargs)


def test_transient_delays_are_available_after_narrowing() -> None:
    resource, parcel = timedelta(seconds=10), timedelta(seconds=30)
    reason: FailureReason = Transient(resource_retry_after=resource, parcel_retry_after=parcel)
    assert isinstance(reason, Transient)
    _ = assert_type(reason.resource_retry_after, timedelta | None)
    _ = assert_type(reason.parcel_retry_after, timedelta | None)
    assert reason.resource_retry_after == resource and reason.parcel_retry_after == parcel
