"""SQLAlchemy Core repository for Source, Destination, Subscription, and Credential.

Every method accepts an AsyncConnection owned by the caller so business writes can share
one database transaction with courier's Store without cross-schema joins.
"""

import json
from datetime import UTC, datetime, timedelta
from enum import Enum
from typing import Final, Literal, final

from pydantic import JsonValue, SecretStr
from sqlalchemy import RowMapping, delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection

from ..models import (
    Credential,
    Destination,
    DestinationIdentity,
    EffectiveRevisionSnapshot,
    Source,
    SourceIdentity,
    Subscription,
    new_credential_id,
    new_object_id,
)
from .backend import DatabaseBackend, SQLiteBackend
from .schema import (
    credentials,
    destinations,
    sources,
    subscriptions,
)

__all__ = [
    "BusinessRepository",
    "DuplicateIdentityError",
    "IdentityImmutableError",
    "NotFoundError",
]


class _UnsetType(Enum):
    UNSET = "UNSET"


_UNSET: Final = _UnsetType.UNSET
type _Unset = Literal[_UnsetType.UNSET]


class DuplicateIdentityError(ValueError):
    """An entity with the same natural identity already exists."""


class IdentityImmutableError(ValueError):
    """Natural identity fields cannot be modified after creation."""


class NotFoundError(LookupError):
    """The requested business entity does not exist."""


def _stamp(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.utcoffset() is None:
        raise ValueError("timestamps must be timezone-aware")
    return value.astimezone(UTC).isoformat()


def _parse_stamp(value: str | None) -> datetime | None:
    return None if value is None else datetime.fromisoformat(value).astimezone(UTC)


def _interval_us(value: timedelta) -> int:
    us = round(value.total_seconds() * 1_000_000)
    if us <= 0:
        raise ValueError("interval must be positive")
    return us


def _dump_json(value: JsonValue) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _source_from_row(row: RowMapping) -> Source:
    next_poll = _parse_stamp(row["next_poll_at"])
    assert next_poll is not None
    cursor = None if row["cursor_json"] is None else json.loads(row["cursor_json"])
    return Source(
        id=row["id"],
        line=row["line"],
        fetcher_id=row["fetcher_id"],
        platform_key=row["platform_key"],
        display_name=row["display_name"],
        display_name_updated_at=_parse_stamp(row["display_name_updated_at"]),
        interval=timedelta(microseconds=row["interval_us"]),
        next_poll_at=next_poll,
        merge_pending=bool(row["merge_pending"]),
        latest_merged_slot=_parse_stamp(row["latest_merged_slot"]),
        cursor=cursor,
        revision=row["revision"],
        enabled=bool(row["enabled"]),
    )


def _destination_from_row(row: RowMapping) -> Destination:
    return Destination(
        id=row["id"],
        platform=row["platform"],
        native_id=row["native_id"],
        sender=row["sender"],
        display_name=row["display_name"],
        display_name_updated_at=_parse_stamp(row["display_name_updated_at"]),
        revision=row["revision"],
        paused=bool(row["paused"]),
    )


def _subscription_from_row(row: RowMapping) -> Subscription:
    created_at = _parse_stamp(row["created_at"])
    assert created_at is not None
    return Subscription(
        id=row["id"],
        source_id=row["source_id"],
        destination_id=row["destination_id"],
        renderer_id=row["renderer_id"],
        filters=json.loads(row["filters_json"]),
        config=json.loads(row["config_json"]),
        revision=row["revision"],
        paused=bool(row["paused"]),
        created_at=created_at,
    )


def _credential_from_row(row: RowMapping) -> Credential:
    return Credential(
        id=row["id"],
        host=row["host"],
        secret=SecretStr(row["secret"]),
        cooldown_until=_parse_stamp(row["cooldown_until"]),
        last_ok_at=_parse_stamp(row["last_ok_at"]),
    )


@final
class BusinessRepository:
    """Core CRUD operations enforcing immutable natural identities and revision bumps."""

    def __init__(self, backend: DatabaseBackend | None = None) -> None:
        self._backend: DatabaseBackend = SQLiteBackend() if backend is None else backend

    async def create_source(
        self,
        connection: AsyncConnection,
        *,
        line: str,
        fetcher_id: str,
        platform_key: str,
        interval: timedelta,
        next_poll_at: datetime,
        display_name: str | None = None,
        display_name_updated_at: datetime | None = None,
        cursor: JsonValue = None,
        enabled: bool = True,
    ) -> Source:
        await self._backend.ensure_transaction_started(connection)
        source = Source(
            id=new_object_id(),
            line=line,
            fetcher_id=fetcher_id,
            platform_key=platform_key,
            interval=interval,
            next_poll_at=next_poll_at,
            display_name=display_name,
            display_name_updated_at=display_name_updated_at,
            cursor=cursor,
            revision=1,
            enabled=enabled,
        )
        try:
            async with connection.begin_nested():
                _ = await connection.execute(
                    sources.insert().values(
                        id=source.id,
                        line=source.line,
                        fetcher_id=source.fetcher_id,
                        platform_key=source.platform_key,
                        display_name=source.display_name,
                        display_name_updated_at=_stamp(source.display_name_updated_at),
                        interval_us=_interval_us(source.interval),
                        next_poll_at=_stamp(source.next_poll_at),
                        merge_pending=source.merge_pending,
                        latest_merged_slot=_stamp(source.latest_merged_slot),
                        cursor_json=None if source.cursor is None else _dump_json(source.cursor),
                        revision=source.revision,
                        enabled=source.enabled,
                    )
                )
        except IntegrityError as error:
            raise DuplicateIdentityError(
                f"source identity ({source.line!r}, {source.fetcher_id!r}, {source.platform_key!r}) already exists"
            ) from error
        return source

    async def get_source(self, connection: AsyncConnection, source_id: str) -> Source | None:
        self._backend.require_connection(connection)
        row = (await connection.execute(select(sources).where(sources.c.id == source_id))).mappings().first()
        return None if row is None else _source_from_row(row)

    async def get_source_by_identity(self, connection: AsyncConnection, identity: SourceIdentity) -> Source | None:
        self._backend.require_connection(connection)
        row = (
            (
                await connection.execute(
                    select(sources).where(
                        sources.c.line == identity.line,
                        sources.c.fetcher_id == identity.fetcher_id,
                        sources.c.platform_key == identity.platform_key,
                    )
                )
            )
            .mappings()
            .first()
        )
        return None if row is None else _source_from_row(row)

    async def _update_source(self, connection: AsyncConnection, source_id: str, **values: object) -> Source:
        self._backend.require_connection(connection)
        result = await connection.execute(update(sources).where(sources.c.id == source_id).values(**values))
        if result.rowcount != 1:
            raise NotFoundError(f"source {source_id!r} not found")
        updated = await self.get_source(connection, source_id)
        assert updated is not None
        return updated

    async def update_source_display_name(
        self, connection: AsyncConnection, source_id: str, *, display_name: str | None, updated_at: datetime
    ) -> Source:
        return await self._update_source(
            connection, source_id, display_name=display_name, display_name_updated_at=_stamp(updated_at)
        )

    async def update_source_cursor(self, connection: AsyncConnection, source_id: str, *, cursor: JsonValue) -> Source:
        """Update the catch-up cursor without altering natural identity or revision."""
        return await self._update_source(
            connection, source_id, cursor_json=None if cursor is None else _dump_json(cursor)
        )

    async def bump_source_revision(self, connection: AsyncConnection, source_id: str) -> Source:
        """Advance source.revision when source-level config or execution plan changes."""
        return await self._update_source(connection, source_id, revision=sources.c.revision + 1)

    async def assert_source_identity_unchanged(
        self, connection: AsyncConnection, source_id: str, identity: SourceIdentity
    ) -> Source:
        existing = await self.get_source(connection, source_id)
        if existing is None:
            raise NotFoundError(f"source {source_id!r} not found")
        if existing.identity != identity:
            raise IdentityImmutableError("source natural identity cannot be modified; create a new source instead")
        return existing

    async def delete_source(self, connection: AsyncConnection, source_id: str) -> bool:
        await self._backend.ensure_transaction_started(connection)
        _ = await connection.execute(delete(subscriptions).where(subscriptions.c.source_id == source_id))
        result = await connection.execute(delete(sources).where(sources.c.id == source_id))
        return result.rowcount == 1

    async def create_destination(
        self,
        connection: AsyncConnection,
        *,
        platform: str,
        native_id: str,
        sender: str,
        display_name: str | None = None,
        display_name_updated_at: datetime | None = None,
        paused: bool = False,
    ) -> Destination:
        await self._backend.ensure_transaction_started(connection)
        destination = Destination(
            id=new_object_id(),
            platform=platform,
            native_id=native_id,
            sender=sender,
            display_name=display_name,
            display_name_updated_at=display_name_updated_at,
            revision=1,
            paused=paused,
        )
        try:
            async with connection.begin_nested():
                _ = await connection.execute(
                    destinations.insert().values(
                        id=destination.id,
                        platform=destination.platform,
                        native_id=destination.native_id,
                        sender=destination.sender,
                        display_name=destination.display_name,
                        display_name_updated_at=_stamp(destination.display_name_updated_at),
                        revision=destination.revision,
                        paused=destination.paused,
                    )
                )
        except IntegrityError as error:
            raise DuplicateIdentityError(
                f"destination identity ({destination.platform!r}, {destination.native_id!r}) already exists"
            ) from error
        return destination

    async def get_destination(self, connection: AsyncConnection, destination_id: str) -> Destination | None:
        self._backend.require_connection(connection)
        row = (
            (await connection.execute(select(destinations).where(destinations.c.id == destination_id)))
            .mappings()
            .first()
        )
        return None if row is None else _destination_from_row(row)

    async def get_destination_by_identity(
        self, connection: AsyncConnection, identity: DestinationIdentity
    ) -> Destination | None:
        self._backend.require_connection(connection)
        row = (
            (
                await connection.execute(
                    select(destinations).where(
                        destinations.c.platform == identity.platform,
                        destinations.c.native_id == identity.native_id,
                    )
                )
            )
            .mappings()
            .first()
        )
        return None if row is None else _destination_from_row(row)

    async def _update_destination(
        self, connection: AsyncConnection, destination_id: str, **values: object
    ) -> Destination:
        self._backend.require_connection(connection)
        result = await connection.execute(
            update(destinations).where(destinations.c.id == destination_id).values(**values)
        )
        if result.rowcount != 1:
            raise NotFoundError(f"destination {destination_id!r} not found")
        updated = await self.get_destination(connection, destination_id)
        assert updated is not None
        return updated

    async def update_destination_sender(
        self, connection: AsyncConnection, destination_id: str, *, sender: str
    ) -> Destination:
        """Change the destination's sender and bump destination.revision for new content."""
        if not sender.strip():
            raise ValueError("sender must not be blank")
        return await self._update_destination(
            connection, destination_id, sender=sender, revision=destinations.c.revision + 1
        )

    async def update_destination_display_name(
        self, connection: AsyncConnection, destination_id: str, *, display_name: str | None, updated_at: datetime
    ) -> Destination:
        return await self._update_destination(
            connection, destination_id, display_name=display_name, display_name_updated_at=_stamp(updated_at)
        )

    async def assert_destination_identity_unchanged(
        self, connection: AsyncConnection, destination_id: str, identity: DestinationIdentity
    ) -> Destination:
        existing = await self.get_destination(connection, destination_id)
        if existing is None:
            raise NotFoundError(f"destination {destination_id!r} not found")
        if existing.identity != identity:
            raise IdentityImmutableError(
                "destination natural identity cannot be modified; create a new destination instead"
            )
        return existing

    async def delete_destination(self, connection: AsyncConnection, destination_id: str) -> bool:
        await self._backend.ensure_transaction_started(connection)
        _ = await connection.execute(delete(subscriptions).where(subscriptions.c.destination_id == destination_id))
        result = await connection.execute(delete(destinations).where(destinations.c.id == destination_id))
        return result.rowcount == 1

    async def create_subscription(
        self,
        connection: AsyncConnection,
        *,
        source_id: str,
        destination_id: str,
        renderer_id: str,
        filters: dict[str, JsonValue] | None = None,
        config: dict[str, JsonValue] | None = None,
        paused: bool = False,
        created_at: datetime | None = None,
    ) -> Subscription:
        await self._backend.ensure_transaction_started(connection)
        if await self.get_source(connection, source_id) is None:
            raise NotFoundError(f"source {source_id!r} not found")
        if await self.get_destination(connection, destination_id) is None:
            raise NotFoundError(f"destination {destination_id!r} not found")
        subscription = Subscription(
            id=new_object_id(),
            source_id=source_id,
            destination_id=destination_id,
            renderer_id=renderer_id,
            filters={} if filters is None else filters,
            config={} if config is None else config,
            revision=1,
            paused=paused,
            created_at=datetime.now(UTC) if created_at is None else created_at,
        )
        try:
            async with connection.begin_nested():
                _ = await connection.execute(
                    subscriptions.insert().values(
                        id=subscription.id,
                        source_id=subscription.source_id,
                        destination_id=subscription.destination_id,
                        renderer_id=subscription.renderer_id,
                        filters_json=_dump_json(subscription.filters),
                        config_json=_dump_json(subscription.config),
                        revision=subscription.revision,
                        paused=subscription.paused,
                        created_at=_stamp(subscription.created_at),
                    )
                )
        except IntegrityError as error:
            raise DuplicateIdentityError(
                f"subscription already exists for source {source_id!r} and destination {destination_id!r}"
            ) from error
        return subscription

    async def get_subscription(self, connection: AsyncConnection, subscription_id: str) -> Subscription | None:
        self._backend.require_connection(connection)
        row = (
            (await connection.execute(select(subscriptions).where(subscriptions.c.id == subscription_id)))
            .mappings()
            .first()
        )
        return None if row is None else _subscription_from_row(row)

    async def list_subscriptions_for_source(
        self, connection: AsyncConnection, source_id: str
    ) -> tuple[Subscription, ...]:
        self._backend.require_connection(connection)
        rows = (
            await connection.execute(
                select(subscriptions)
                .where(subscriptions.c.source_id == source_id)
                .order_by(subscriptions.c.created_at, subscriptions.c.id)
            )
        ).mappings()
        return tuple(_subscription_from_row(row) for row in rows)

    async def update_subscription_preferences(
        self,
        connection: AsyncConnection,
        subscription_id: str,
        *,
        renderer_id: str | _Unset = _UNSET,
        filters: dict[str, JsonValue] | _Unset = _UNSET,
        config: dict[str, JsonValue] | _Unset = _UNSET,
    ) -> Subscription:
        """Update renderer, filters, or render config and bump subscription.revision."""
        self._backend.require_connection(connection)
        current = await self.get_subscription(connection, subscription_id)
        if current is None:
            raise NotFoundError(f"subscription {subscription_id!r} not found")
        next_renderer = current.renderer_id if renderer_id is _UNSET else renderer_id
        next_filters = current.filters if filters is _UNSET else filters
        next_config = current.config if config is _UNSET else config
        candidate = Subscription(
            id=current.id,
            source_id=current.source_id,
            destination_id=current.destination_id,
            renderer_id=next_renderer,
            filters=next_filters,
            config=next_config,
            revision=current.revision + 1,
            paused=current.paused,
            created_at=current.created_at,
        )
        result = await connection.execute(
            update(subscriptions)
            .where(subscriptions.c.id == subscription_id)
            .values(
                renderer_id=candidate.renderer_id,
                filters_json=_dump_json(candidate.filters),
                config_json=_dump_json(candidate.config),
                revision=candidate.revision,
            )
        )
        if result.rowcount != 1:
            raise NotFoundError(f"subscription {subscription_id!r} not found")
        return candidate

    async def delete_subscription(self, connection: AsyncConnection, subscription_id: str) -> bool:
        self._backend.require_connection(connection)
        result = await connection.execute(delete(subscriptions).where(subscriptions.c.id == subscription_id))
        return result.rowcount == 1

    async def capture_effective_revision(
        self,
        connection: AsyncConnection,
        subscription_id: str,
        *,
        captured_at: datetime,
    ) -> EffectiveRevisionSnapshot:
        """Read source, subscription, and destination inside the caller's transaction to freeze a revision snapshot."""
        self._backend.require_connection(connection)
        subscription = await self.get_subscription(connection, subscription_id)
        if subscription is None:
            raise NotFoundError(f"subscription {subscription_id!r} not found")
        source = await self.get_source(connection, subscription.source_id)
        if source is None:
            raise NotFoundError(f"source {subscription.source_id!r} not found")
        destination = await self.get_destination(connection, subscription.destination_id)
        if destination is None:
            raise NotFoundError(f"destination {subscription.destination_id!r} not found")
        return EffectiveRevisionSnapshot.capture(source, subscription, destination, captured_at=captured_at)

    async def create_credential(
        self,
        connection: AsyncConnection,
        *,
        host: str,
        secret: str | SecretStr,
        cooldown_until: datetime | None = None,
        last_ok_at: datetime | None = None,
    ) -> Credential:
        self._backend.require_connection(connection)
        wrapped = secret if isinstance(secret, SecretStr) else SecretStr(secret)
        credential = Credential(
            id=new_credential_id(),
            host=host,
            secret=wrapped,
            cooldown_until=cooldown_until,
            last_ok_at=last_ok_at,
        )
        _ = await connection.execute(
            credentials.insert().values(
                id=credential.id,
                host=credential.host,
                secret=credential.secret.get_secret_value(),
                cooldown_until=_stamp(credential.cooldown_until),
                last_ok_at=_stamp(credential.last_ok_at),
            )
        )
        return credential

    async def get_credential(self, connection: AsyncConnection, credential_id: str) -> Credential | None:
        self._backend.require_connection(connection)
        row = (
            (await connection.execute(select(credentials).where(credentials.c.id == credential_id))).mappings().first()
        )
        return None if row is None else _credential_from_row(row)

    async def list_credentials_for_host(self, connection: AsyncConnection, host: str) -> tuple[Credential, ...]:
        self._backend.require_connection(connection)
        rows = (
            await connection.execute(select(credentials).where(credentials.c.host == host).order_by(credentials.c.id))
        ).mappings()
        return tuple(_credential_from_row(row) for row in rows)

    async def update_credential_status(
        self,
        connection: AsyncConnection,
        credential_id: str,
        *,
        cooldown_until: datetime | _Unset | None = _UNSET,
        last_ok_at: datetime | _Unset | None = _UNSET,
    ) -> Credential:
        self._backend.require_connection(connection)
        current = await self.get_credential(connection, credential_id)
        if current is None:
            raise NotFoundError(f"credential {credential_id!r} not found")
        next_cooldown = current.cooldown_until if cooldown_until is _UNSET else cooldown_until
        next_last_ok = current.last_ok_at if last_ok_at is _UNSET else last_ok_at
        updated = Credential(
            id=current.id,
            host=current.host,
            secret=current.secret,
            cooldown_until=next_cooldown,
            last_ok_at=next_last_ok,
        )
        result = await connection.execute(
            update(credentials)
            .where(credentials.c.id == credential_id)
            .values(
                cooldown_until=_stamp(updated.cooldown_until),
                last_ok_at=_stamp(updated.last_ok_at),
            )
        )
        if result.rowcount != 1:
            raise NotFoundError(f"credential {credential_id!r} not found")
        return updated

    async def delete_credential(self, connection: AsyncConnection, credential_id: str) -> bool:
        self._backend.require_connection(connection)
        result = await connection.execute(delete(credentials).where(credentials.c.id == credential_id))
        return result.rowcount == 1
