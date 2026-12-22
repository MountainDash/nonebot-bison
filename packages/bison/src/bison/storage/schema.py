"""Tables discovered by NoneBot ORM; business queries still use Core on the caller's connection."""

from typing import ClassVar, Final

from nonebot_plugin_orm import Model
from sqlalchemy import ForeignKey, Index, Table, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from courier.presets.sqlite_store.schema import metadata as transport


class SourceRow(Model):
    __tablename__: str = "bison_sources"
    __table_args__: tuple[UniqueConstraint | Index, ...] = (
        UniqueConstraint("line", "fetcher_id", "platform_key", name="uq_bison_sources_identity"),
        Index("ix_bison_sources_next_poll_at", "enabled", "next_poll_at"),
    )

    id: Mapped[str] = mapped_column(primary_key=True)
    line: Mapped[str] = mapped_column()
    fetcher_id: Mapped[str] = mapped_column()
    platform_key: Mapped[str] = mapped_column()
    display_name: Mapped[str | None] = mapped_column()
    display_name_updated_at: Mapped[str | None] = mapped_column()
    interval_us: Mapped[int] = mapped_column()
    next_poll_at: Mapped[str] = mapped_column()
    merge_pending: Mapped[bool] = mapped_column()
    latest_merged_slot: Mapped[str | None] = mapped_column()
    cursor_json: Mapped[str | None] = mapped_column()
    revision: Mapped[int] = mapped_column()
    enabled: Mapped[bool] = mapped_column()


class DestinationRow(Model):
    __tablename__: str = "bison_destinations"
    __table_args__: tuple[UniqueConstraint, ...] = (
        UniqueConstraint("platform", "native_id", name="uq_bison_destinations_identity"),
    )

    id: Mapped[str] = mapped_column(primary_key=True)
    platform: Mapped[str] = mapped_column()
    native_id: Mapped[str] = mapped_column()
    sender: Mapped[str] = mapped_column()
    display_name: Mapped[str | None] = mapped_column()
    display_name_updated_at: Mapped[str | None] = mapped_column()
    revision: Mapped[int] = mapped_column()
    paused: Mapped[bool] = mapped_column()


class SubscriptionRow(Model):
    __tablename__: str = "bison_subscriptions"
    __table_args__: tuple[UniqueConstraint | Index, ...] = (
        UniqueConstraint("source_id", "destination_id", name="uq_bison_subscriptions_source_dest"),
        Index("ix_bison_subscriptions_source", "source_id"),
        Index("ix_bison_subscriptions_destination", "destination_id"),
    )

    id: Mapped[str] = mapped_column(primary_key=True)
    source_id: Mapped[str] = mapped_column(ForeignKey("bison_sources.id", ondelete="CASCADE"))
    destination_id: Mapped[str] = mapped_column(ForeignKey("bison_destinations.id", ondelete="CASCADE"))
    renderer_id: Mapped[str] = mapped_column()
    filters_json: Mapped[str] = mapped_column()
    config_json: Mapped[str] = mapped_column()
    revision: Mapped[int] = mapped_column()
    paused: Mapped[bool] = mapped_column()
    created_at: Mapped[str] = mapped_column()


class CredentialRow(Model):
    __tablename__: str = "bison_credentials"
    __table_args__: tuple[Index, ...] = (Index("ix_bison_credentials_host", "host"),)

    id: Mapped[str] = mapped_column(primary_key=True)
    host: Mapped[str] = mapped_column()
    secret: Mapped[str] = mapped_column()
    cooldown_until: Mapped[str | None] = mapped_column()
    last_ok_at: Mapped[str | None] = mapped_column()


sources: Final = SourceRow.__table__
destinations: Final = DestinationRow.__table__
subscriptions: Final = SubscriptionRow.__table__
credentials: Final = CredentialRow.__table__


def _transport_table(name: str) -> Table:
    # ORM assigns a plugin bind key to each mapped table. Keep courier's originals unmodified.
    if name in Model.metadata.tables:
        raise ValueError(f"table already registered: {name}")
    return transport.tables[name].to_metadata(Model.metadata)


# An explicit name keeps plugin-orm from evaluating a SQLAlchemy Table as a boolean.
class CourierParcel(Model):
    __tablename__: str = "courier_parcels"
    __table__: ClassVar[Table] = _transport_table(__tablename__)


class CourierLane(Model):
    __tablename__: str = "courier_lanes"
    __table__: ClassVar[Table] = _transport_table(__tablename__)


class CourierResource(Model):
    __tablename__: str = "courier_resources"
    __table__: ClassVar[Table] = _transport_table(__tablename__)


class CourierDeadLetter(Model):
    __tablename__: str = "courier_dead_letters"
    __table__: ClassVar[Table] = _transport_table(__tablename__)


class CourierSchemaVersion(Model):
    __tablename__: str = "courier_schema_version"
    __table__: ClassVar[Table] = _transport_table(__tablename__)
