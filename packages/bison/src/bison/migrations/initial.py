"""Install the business schema and transport format 1 without adopting existing tables."""

import sqlalchemy as sa
from alembic import op

revision = "c18b1a000001"
down_revision = None
branch_labels = ("bison",)
depends_on = None


def upgrade(name: str = "") -> None:
    if name:
        return
    context = op.get_context()
    dialect = context.dialect.name
    _prepare_transaction(dialect, as_sql=context.as_sql)

    _business_tables()
    _identity_triggers(dialect)
    _transport_tables()


def _prepare_transaction(dialect: str, *, as_sql: bool) -> None:
    match dialect:
        case "sqlite":
            if as_sql:
                return
            # Legacy sqlite3 does not begin a transaction for DDL. Keep all tables, triggers
            # and the format marker in the transaction owned by the migration runner.
            connection = op.get_bind()
            driver = connection.connection.driver_connection
            if driver is None:
                raise RuntimeError("SQLite driver connection is unavailable")
            if not driver.in_transaction:
                _ = connection.exec_driver_sql("BEGIN")
        case _:
            raise ValueError(f"unsupported migration dialect: {dialect!r}")


def _identity_triggers(dialect: str) -> None:
    match dialect:
        case "sqlite":
            op.execute("""CREATE TRIGGER trg_bison_sources_identity_immutable
                BEFORE UPDATE OF line, fetcher_id, platform_key ON bison_sources
                WHEN OLD.line != NEW.line OR OLD.fetcher_id != NEW.fetcher_id OR OLD.platform_key != NEW.platform_key
                BEGIN SELECT RAISE(ABORT, 'source natural identity is immutable'); END""")
            op.execute("""CREATE TRIGGER trg_bison_destinations_identity_immutable
                BEFORE UPDATE OF platform, native_id ON bison_destinations
                WHEN OLD.platform != NEW.platform OR OLD.native_id != NEW.native_id
                BEGIN SELECT RAISE(ABORT, 'destination natural identity is immutable'); END""")
        case _:
            raise ValueError(f"unsupported migration dialect: {dialect!r}")


def _business_tables() -> None:
    _ = op.create_table(
        "bison_sources",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("line", sa.String(), nullable=False),
        sa.Column("fetcher_id", sa.String(), nullable=False),
        sa.Column("platform_key", sa.String(), nullable=False),
        sa.Column("display_name", sa.String()),
        sa.Column("display_name_updated_at", sa.String()),
        sa.Column("interval_us", sa.Integer(), nullable=False),
        sa.Column("next_poll_at", sa.String(), nullable=False),
        sa.Column("merge_pending", sa.Boolean(), nullable=False),
        sa.Column("latest_merged_slot", sa.String()),
        sa.Column("cursor_json", sa.String()),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.UniqueConstraint("line", "fetcher_id", "platform_key", name="uq_bison_sources_identity"),
    )
    op.create_index("ix_bison_sources_next_poll_at", "bison_sources", ["enabled", "next_poll_at"])
    _ = op.create_table(
        "bison_destinations",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("platform", sa.String(), nullable=False),
        sa.Column("native_id", sa.String(), nullable=False),
        sa.Column("sender", sa.String(), nullable=False),
        sa.Column("display_name", sa.String()),
        sa.Column("display_name_updated_at", sa.String()),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("paused", sa.Boolean(), nullable=False),
        sa.UniqueConstraint("platform", "native_id", name="uq_bison_destinations_identity"),
    )
    _ = op.create_table(
        "bison_subscriptions",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("source_id", sa.String(), sa.ForeignKey("bison_sources.id", ondelete="CASCADE"), nullable=False),
        sa.Column(
            "destination_id", sa.String(), sa.ForeignKey("bison_destinations.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("renderer_id", sa.String(), nullable=False),
        sa.Column("filters_json", sa.String(), nullable=False),
        sa.Column("config_json", sa.String(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("paused", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.String(), nullable=False),
        sa.UniqueConstraint("source_id", "destination_id", name="uq_bison_subscriptions_source_dest"),
    )
    op.create_index("ix_bison_subscriptions_destination", "bison_subscriptions", ["destination_id"])
    op.create_index("ix_bison_subscriptions_source", "bison_subscriptions", ["source_id"])
    _ = op.create_table(
        "bison_credentials",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("host", sa.String(), nullable=False),
        sa.Column("secret", sa.String(), nullable=False),
        sa.Column("cooldown_until", sa.String()),
        sa.Column("last_ok_at", sa.String()),
    )
    op.create_index("ix_bison_credentials_host", "bison_credentials", ["host"])


def _transport_tables() -> None:
    _ = op.create_table(
        "courier_parcels",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("resource", sa.Text(), nullable=False),
        sa.Column("lane", sa.Text(), nullable=False),
        sa.Column("budget_root_id", sa.Text()),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("phase", sa.Text()),
        sa.Column("parcel", sa.Text(), nullable=False),
        sa.UniqueConstraint("seq", name="uq_courier_parcels_seq"),
    )
    op.create_index("courier_parcels_lane_seq", "courier_parcels", ["lane", "seq"])
    op.create_index("courier_parcels_budget_root", "courier_parcels", ["budget_root_id"])
    op.create_index("courier_parcels_phase", "courier_parcels", ["phase"])
    _ = op.create_table(
        "courier_lanes",
        sa.Column("key", sa.Text(), primary_key=True),
        sa.Column("resource", sa.Text(), nullable=False),
        sa.Column("head", sa.Text()),
        sa.Column("parcel_due_at", sa.Text()),
        sa.Column("attempt_count", sa.Integer(), nullable=False),
        sa.Column("last_failure", sa.Text()),
    )
    _ = op.create_table(
        "courier_resources",
        sa.Column("resource", sa.Text(), primary_key=True),
        sa.Column("available_at", sa.Text(), nullable=False),
    )
    _ = op.create_table(
        "courier_dead_letters",
        sa.Column("parcel_id", sa.Text(), primary_key=True),
        sa.Column("waybill", sa.Text(), nullable=False),
        sa.Column("route", sa.Text(), nullable=False),
        sa.Column("attempt_count", sa.Integer(), nullable=False),
        sa.Column("last_failure", sa.Text()),
        sa.Column("outcome_unknown", sa.Boolean(), nullable=False),
        sa.Column("successor_id", sa.Text()),
    )
    version = op.create_table(
        "courier_schema_version",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("version", sa.Integer(), nullable=False),
    )
    op.bulk_insert(version, [{"id": 1, "version": 1}])


def downgrade(name: str = "") -> None:
    if name:
        return
    raise NotImplementedError("refusing to drop business or transport history; restore a backup instead")
