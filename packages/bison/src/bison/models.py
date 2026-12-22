"""Domain models with immutable natural identities, opaque credentials, and initial effective_revision snapshots."""

import hashlib
import json
import secrets
from datetime import UTC, datetime, timedelta
from typing import Annotated, ClassVar, Final

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    SecretStr,
    ValidationInfo,
    field_validator,
)

__all__ = [
    "DISPLAY_NAME_TTL",
    "Credential",
    "Destination",
    "DestinationIdentity",
    "EffectiveRevisionSnapshot",
    "Source",
    "SourceIdentity",
    "Subscription",
    "compute_effective_revision",
    "new_credential_id",
    "new_object_id",
]

DISPLAY_NAME_TTL: Final = timedelta(days=7)
_ZERO: Final = timedelta(0)

type _NonEmptyStr = Annotated[str, Field(min_length=1)]
type _PositiveInt = Annotated[int, Field(ge=1)]


def new_object_id() -> str:
    """Generate a fresh random object ID so recreating a deleted entity never reuses old identity."""
    return secrets.token_hex(16)


def new_credential_id() -> str:
    """Generate an opaque credential identifier that reveals nothing about the secret."""
    return f"cred_{secrets.token_hex(16)}"


class _Model(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, extra="forbid", strict=True, allow_inf_nan=False)


def _as_utc(value: datetime | None) -> datetime | None:
    return None if value is None else value.astimezone(UTC)


def _display_name_is_fresh(display_name: str | None, updated_at: datetime | None, now: datetime) -> bool:
    if now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    return display_name is not None and updated_at is not None and now.astimezone(UTC) - updated_at < DISPLAY_NAME_TTL


def _require_non_blank(value: str, field_name: str) -> str:
    if not value.strip():
        raise ValueError(f"{field_name} must not be blank")
    return value


class SourceIdentity(_Model):
    """Immutable natural identity of a monitored source."""

    line: _NonEmptyStr
    fetcher_id: _NonEmptyStr
    platform_key: _NonEmptyStr

    @field_validator("line", "fetcher_id", "platform_key")
    @classmethod
    def _non_blank(cls, value: str, info: ValidationInfo) -> str:
        return _require_non_blank(value, info.field_name or "field")


class DestinationIdentity(_Model):
    """Immutable natural identity of a delivery destination."""

    platform: _NonEmptyStr
    native_id: _NonEmptyStr

    @field_validator("platform", "native_id")
    @classmethod
    def _non_blank(cls, value: str, info: ValidationInfo) -> str:
        return _require_non_blank(value, info.field_name or "field")


class Source(_Model):
    """A monitored social-media account or feed, with cursor and poll-merge state."""

    id: _NonEmptyStr
    line: _NonEmptyStr
    fetcher_id: _NonEmptyStr
    platform_key: _NonEmptyStr
    interval: timedelta
    next_poll_at: AwareDatetime
    display_name: str | None = None
    display_name_updated_at: AwareDatetime | None = None
    merge_pending: bool = False
    latest_merged_slot: AwareDatetime | None = None
    cursor: JsonValue = None
    revision: _PositiveInt = 1
    enabled: bool = True

    @property
    def identity(self) -> SourceIdentity:
        return SourceIdentity(line=self.line, fetcher_id=self.fetcher_id, platform_key=self.platform_key)

    def is_display_name_fresh(self, now: datetime) -> bool:
        return _display_name_is_fresh(self.display_name, self.display_name_updated_at, now)

    @field_validator("id", "line", "fetcher_id", "platform_key")
    @classmethod
    def _non_blank(cls, value: str, info: ValidationInfo) -> str:
        return _require_non_blank(value, info.field_name or "field")

    @field_validator("interval")
    @classmethod
    def _positive_interval(cls, value: timedelta) -> timedelta:
        if value <= _ZERO:
            raise ValueError("interval must be positive")
        return value

    @field_validator("next_poll_at")
    @classmethod
    def _next_poll_utc(cls, value: datetime) -> datetime:
        return value.astimezone(UTC)

    @field_validator("display_name_updated_at", "latest_merged_slot")
    @classmethod
    def _optional_utc(cls, value: datetime | None) -> datetime | None:
        return _as_utc(value)


class Destination(_Model):
    """A delivery destination that can receive rendered content (e.g. a chat, channel, or webhook).

    ``display_name`` is an optional presentation cache populated from platform lookup APIs when
    available; delivery never depends on it, and callers can fall back to ``native_id`` when absent.
    """

    id: _NonEmptyStr
    platform: _NonEmptyStr
    native_id: _NonEmptyStr
    sender: _NonEmptyStr
    display_name: str | None = None
    display_name_updated_at: AwareDatetime | None = None
    revision: _PositiveInt = 1
    paused: bool = False

    @property
    def identity(self) -> DestinationIdentity:
        return DestinationIdentity(platform=self.platform, native_id=self.native_id)

    def is_display_name_fresh(self, now: datetime) -> bool:
        return _display_name_is_fresh(self.display_name, self.display_name_updated_at, now)

    @field_validator("id", "platform", "native_id", "sender")
    @classmethod
    def _non_blank(cls, value: str, info: ValidationInfo) -> str:
        return _require_non_blank(value, info.field_name or "field")

    @field_validator("display_name_updated_at")
    @classmethod
    def _optional_utc(cls, value: datetime | None) -> datetime | None:
        return _as_utc(value)


class Subscription(_Model):
    """A destination's subscription to one source with renderer, filters, and per-subscription config."""

    id: _NonEmptyStr
    source_id: _NonEmptyStr
    destination_id: _NonEmptyStr
    renderer_id: _NonEmptyStr
    filters: dict[str, JsonValue] = Field(default_factory=dict)
    config: dict[str, JsonValue] = Field(default_factory=dict)
    revision: _PositiveInt = 1
    paused: bool = False
    created_at: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))

    @field_validator("id", "source_id", "destination_id", "renderer_id")
    @classmethod
    def _non_blank(cls, value: str, info: ValidationInfo) -> str:
        return _require_non_blank(value, info.field_name or "field")

    @field_validator("created_at")
    @classmethod
    def _created_utc(cls, value: datetime) -> datetime:
        return value.astimezone(UTC)


class Credential(_Model):
    """Upstream credential data with an opaque random ID; secret is masked in repr/str."""

    id: _NonEmptyStr
    host: _NonEmptyStr
    secret: SecretStr
    cooldown_until: AwareDatetime | None = None
    last_ok_at: AwareDatetime | None = None

    @property
    def resource_key(self) -> str:
        """Opaque courier resource key for credential-scoped pacing, never containing secret material."""
        return f"{self.host}#{self.id}"

    @field_validator("id", "host")
    @classmethod
    def _non_blank(cls, value: str, info: ValidationInfo) -> str:
        return _require_non_blank(value, info.field_name or "field")

    @field_validator("secret")
    @classmethod
    def _non_empty_secret(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value():
            raise ValueError("secret must not be empty")
        return value

    @field_validator("cooldown_until", "last_ok_at")
    @classmethod
    def _optional_utc(cls, value: datetime | None) -> datetime | None:
        return _as_utc(value)


def compute_effective_revision(
    *,
    source_revision: int,
    subscription_revision: int,
    destination_revision: int,
    version: str = "v1",
) -> str:
    """Compute a deterministic, version-prefixed initial effective_revision from entity revisions."""
    if not version or not version.strip():
        raise ValueError("version must be a non-empty string")
    for name, value in (
        ("source_revision", source_revision),
        ("subscription_revision", subscription_revision),
        ("destination_revision", destination_revision),
    ):
        if type(value) is not int or value < 1:
            raise ValueError(f"{name} must be a positive integer")
    canonical = json.dumps(
        {
            "source_revision": source_revision,
            "subscription_revision": subscription_revision,
            "destination_revision": destination_revision,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    digest = hashlib.sha256(canonical.encode("ascii")).hexdigest()
    return f"{version}:{digest}"


class EffectiveRevisionSnapshot(_Model):
    """JSON-round-trippable snapshot captured for a subscription at content persistence time."""

    effective_revision: _NonEmptyStr
    source_id: _NonEmptyStr
    destination_id: _NonEmptyStr
    subscription_id: _NonEmptyStr
    source_revision: _PositiveInt
    subscription_revision: _PositiveInt
    destination_revision: _PositiveInt
    sender: _NonEmptyStr
    renderer_id: _NonEmptyStr
    filters: dict[str, JsonValue] = Field(default_factory=dict)
    config: dict[str, JsonValue] = Field(default_factory=dict)
    captured_at: AwareDatetime

    @classmethod
    def capture(
        cls,
        source: Source,
        subscription: Subscription,
        destination: Destination,
        *,
        captured_at: datetime,
    ) -> EffectiveRevisionSnapshot:
        if subscription.source_id != source.id:
            raise ValueError("subscription.source_id does not match source.id")
        if subscription.destination_id != destination.id:
            raise ValueError("subscription.destination_id does not match destination.id")
        if captured_at.utcoffset() is None:
            raise ValueError("captured_at must be timezone-aware")
        effective = compute_effective_revision(
            source_revision=source.revision,
            subscription_revision=subscription.revision,
            destination_revision=destination.revision,
        )
        return cls(
            effective_revision=effective,
            source_id=source.id,
            destination_id=destination.id,
            subscription_id=subscription.id,
            source_revision=source.revision,
            subscription_revision=subscription.revision,
            destination_revision=destination.revision,
            sender=destination.sender,
            renderer_id=subscription.renderer_id,
            filters=subscription.filters,
            config=subscription.config,
            captured_at=captured_at.astimezone(UTC),
        )

    @field_validator("captured_at")
    @classmethod
    def _captured_utc(cls, value: datetime) -> datetime:
        return value.astimezone(UTC)
