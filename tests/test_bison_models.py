"""Business entity models, opaque credentials, and initial effective_revision snapshots."""

import json
from datetime import UTC, datetime, timedelta, timezone

import pytest
from pydantic import SecretStr, ValidationError

from bison.models import (
    DISPLAY_NAME_TTL,
    Credential,
    Destination,
    DestinationIdentity,
    EffectiveRevisionSnapshot,
    Source,
    SourceIdentity,
    Subscription,
    compute_effective_revision,
    new_credential_id,
    new_object_id,
)
from courier.parcel import Parcel

_T0 = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
_CST = timezone(timedelta(hours=8))


def _source(*, source_id: str = "src-1", revision: int = 1) -> Source:
    return Source(
        id=source_id,
        line="rss",
        fetcher_id="rss",
        platform_key="https://example.com/feed.xml",
        interval=timedelta(minutes=5),
        next_poll_at=datetime(2026, 12, 20, 20, 0, tzinfo=_CST),
        revision=revision,
    )


def _destination(*, destination_id: str = "dst-1", sender: str = "saa", revision: int = 1) -> Destination:
    return Destination(
        id=destination_id,
        platform="qq",
        native_id="group:10001",
        sender=sender,
        revision=revision,
    )


def _subscription(
    *,
    subscription_id: str = "sub-1",
    source_id: str = "src-1",
    destination_id: str = "dst-1",
    renderer_id: str = "basic",
    revision: int = 1,
) -> Subscription:
    return Subscription(
        id=subscription_id,
        source_id=source_id,
        destination_id=destination_id,
        renderer_id=renderer_id,
        filters={"keywords": ["release"]},
        config={"show_images": True},
        revision=revision,
        created_at=_T0,
    )


def test_natural_identities_and_utc_normalization() -> None:
    source = _source()
    destination = _destination()
    assert source.identity == SourceIdentity(line="rss", fetcher_id="rss", platform_key="https://example.com/feed.xml")
    assert destination.identity == DestinationIdentity(platform="qq", native_id="group:10001")
    assert source.next_poll_at == _T0 and source.next_poll_at.tzinfo is UTC
    assert new_object_id() != new_object_id()

    with pytest.raises(ValidationError):
        _ = Source(
            id="src-1",
            line="rss",
            fetcher_id="rss",
            platform_key="   ",
            interval=timedelta(minutes=5),
            next_poll_at=_T0,
        )
    with pytest.raises(ValidationError):
        _ = Source(
            id="src-1",
            line="rss",
            fetcher_id="rss",
            platform_key="feed",
            interval=timedelta(0),
            next_poll_at=_T0,
        )
    with pytest.raises(ValidationError):
        _ = Source(
            id="src-1",
            line="rss",
            fetcher_id="rss",
            platform_key="feed",
            interval=timedelta(minutes=1),
            next_poll_at=datetime(2026, 12, 20, 12, 0),
        )
    with pytest.raises(ValidationError):
        _ = Destination(id="dst-1", platform="qq", native_id="   ", sender="saa")


def test_display_name_is_an_optional_seven_day_cache() -> None:
    source = _source()
    destination = _destination()
    assert not source.is_display_name_fresh(_T0)
    assert not destination.is_display_name_fresh(_T0)

    named_source = source.model_copy(update={"display_name": "Example Feed", "display_name_updated_at": _T0})
    named_dest = destination.model_copy(update={"display_name": "Main Group", "display_name_updated_at": _T0})
    assert named_source.is_display_name_fresh(_T0 + DISPLAY_NAME_TTL - timedelta(seconds=1))
    assert not named_source.is_display_name_fresh(_T0 + DISPLAY_NAME_TTL)
    assert named_dest.is_display_name_fresh(_T0 + timedelta(days=6))
    assert not named_dest.is_display_name_fresh(_T0 + DISPLAY_NAME_TTL)

    with pytest.raises(ValueError, match="timezone-aware"):
        _ = named_source.is_display_name_fresh(datetime(2026, 12, 20, 12, 0))


def test_credential_id_is_opaque_and_secret_never_leaks_into_resource_key_or_repr() -> None:
    raw_secret = "SESSDATA=super-sensitive-cookie-value"
    cred_a = Credential(id=new_credential_id(), host="api.bilibili.com", secret=SecretStr(raw_secret))
    cred_b = Credential(id=new_credential_id(), host="api.bilibili.com", secret=SecretStr(raw_secret))

    assert cred_a.id != cred_b.id
    assert cred_a.resource_key == f"api.bilibili.com#{cred_a.id}"
    assert raw_secret not in cred_a.id
    assert raw_secret not in cred_a.resource_key
    assert raw_secret not in repr(cred_a)
    assert raw_secret not in str(cred_a)
    assert raw_secret not in cred_a.model_dump_json()
    assert cred_a.secret.get_secret_value() == raw_secret

    with pytest.raises(ValidationError):
        _ = Credential(id=new_credential_id(), host="api.bilibili.com", secret=SecretStr(""))


def test_effective_revision_snapshot_changes_on_any_component_revision_and_round_trips_in_parcel() -> None:
    source = _source(revision=1)
    destination = _destination(revision=1)
    subscription = _subscription(revision=1)

    snap1 = EffectiveRevisionSnapshot.capture(source, subscription, destination, captured_at=_T0)
    snap1_again = EffectiveRevisionSnapshot.capture(source, subscription, destination, captured_at=_T0)
    assert snap1 == snap1_again
    assert snap1.effective_revision == compute_effective_revision(
        source_revision=1, subscription_revision=1, destination_revision=1
    )

    snap_source_changed = EffectiveRevisionSnapshot.capture(
        _source(revision=2), subscription, destination, captured_at=_T0
    )
    snap_sub_changed = EffectiveRevisionSnapshot.capture(
        source, _subscription(revision=2), destination, captured_at=_T0
    )
    snap_dest_changed = EffectiveRevisionSnapshot.capture(
        source, subscription, _destination(revision=2), captured_at=_T0
    )
    assert (
        len(
            {
                snap1.effective_revision,
                snap_source_changed.effective_revision,
                snap_sub_changed.effective_revision,
                snap_dest_changed.effective_revision,
            }
        )
        == 4
    )

    # Snapshot must fit cleanly inside a courier Parcel with strict JSON round-trip.
    wire = snap1.model_dump(mode="json")
    parcel = Parcel.new(id="send:sub-1:post-1", address="send:saa", kind="send", payload=wire)
    restored = Parcel.model_validate_json(parcel.model_dump_json())
    assert EffectiveRevisionSnapshot.model_validate_json(json.dumps(restored.payload)) == snap1

    with pytest.raises(ValueError, match="source_id"):
        _ = EffectiveRevisionSnapshot.capture(_source(source_id="other"), subscription, destination, captured_at=_T0)
    with pytest.raises(ValueError, match="destination_id"):
        _ = EffectiveRevisionSnapshot.capture(
            source, subscription, _destination(destination_id="other"), captured_at=_T0
        )
    with pytest.raises(ValueError, match="timezone-aware"):
        _ = EffectiveRevisionSnapshot.capture(
            source, subscription, destination, captured_at=datetime(2026, 12, 20, 12, 0)
        )
