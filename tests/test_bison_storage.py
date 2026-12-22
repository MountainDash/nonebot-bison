"""Bison SQLite schema, natural identity immutability, unique constraints, and shared transactions."""

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from unittest.mock import Mock

import nonebot
import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Connection, inspect, select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from bison.migrations import initial
from bison.models import DestinationIdentity, SourceIdentity
from courier.parcel import Parcel
from courier.presets.sqlite_store import SQLiteStore
from courier.presets.sqlite_store import schema as courier_schema
from courier.station import Route

if TYPE_CHECKING:
    from bison.storage import BusinessRepository

_T0 = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)


@pytest.fixture(scope="module")
def repo(tmp_path_factory: pytest.TempPathFactory) -> BusinessRepository:
    directory = tmp_path_factory.mktemp("orm")
    nonebot.init(
        driver="~none",
        localstore_data_dir=directory,
        localstore_config_dir=directory,
        localstore_cache_dir=directory,
        sqlalchemy_database_url=f"sqlite+aiosqlite:///{directory / 'host.db'}",
    )
    _ = nonebot.require("nonebot_plugin_orm")
    from bison.storage import BusinessRepository

    return BusinessRepository()


def _upgrade(sync: Connection) -> None:
    with Operations.context(MigrationContext.configure(sync)):
        initial.upgrade()


def _table_names(sync: Connection) -> set[str]:
    return set(inspect(sync).get_table_names())


async def test_business_schema_enforces_backend_dialect_and_migrates_both_table_sets(
    sql_engine: AsyncEngine,
    repo: BusinessRepository,
) -> None:
    other = Mock(spec=AsyncConnection)
    other.dialect.name = "postgresql"
    with pytest.raises(ValueError, match="expects dialect 'sqlite', got 'postgresql'"):
        _ = await repo.get_source(other, "any")
    other.execute.assert_not_called()

    async with sql_engine.begin() as conn:
        await conn.run_sync(_upgrade)

    async with sql_engine.connect() as conn:
        assert await courier_schema.check_schema_version(conn) == courier_schema.SCHEMA_VERSION
        tables = await conn.run_sync(_table_names)
        assert {
            "bison_sources",
            "bison_destinations",
            "bison_subscriptions",
            "bison_credentials",
            "courier_parcels",
            "courier_lanes",
            "courier_resources",
            "courier_dead_letters",
            "courier_schema_version",
        } == tables


async def test_bison_schema_first_install_rolls_back_cleanly(sql_engine: AsyncEngine) -> None:
    async with sql_engine.begin() as conn:
        await conn.run_sync(_upgrade)
        await conn.rollback()
    async with sql_engine.connect() as conn:
        assert await conn.run_sync(_table_names) == set()
        assert await courier_schema.read_schema_version(conn) is None


async def test_source_and_destination_natural_identities_are_unique_immutable_and_not_reused_after_delete(
    sql_engine: AsyncEngine,
    repo: BusinessRepository,
) -> None:
    from bison.storage import DuplicateIdentityError, IdentityImmutableError
    from bison.storage.schema import destinations, sources

    async with sql_engine.begin() as conn:
        await conn.run_sync(_upgrade)
        src = await repo.create_source(
            conn,
            line="rss",
            fetcher_id="rss",
            platform_key="https://example.com/a.xml",
            interval=timedelta(minutes=5),
            next_poll_at=_T0,
            cursor={"etag": "v1", "last_id": "42"},
        )
        dst = await repo.create_destination(conn, platform="qq", native_id="group:123", sender="saa")

        with pytest.raises(DuplicateIdentityError):
            _ = await repo.create_source(
                conn,
                line="rss",
                fetcher_id="rss",
                platform_key="https://example.com/a.xml",
                interval=timedelta(minutes=1),
                next_poll_at=_T0,
            )
        with pytest.raises(DuplicateIdentityError):
            _ = await repo.create_destination(conn, platform="qq", native_id="group:123", sender="other")

        with pytest.raises(IdentityImmutableError):
            _ = await repo.assert_source_identity_unchanged(
                conn, src.id, SourceIdentity(line="rss", fetcher_id="rss", platform_key="https://example.com/b.xml")
            )
        with pytest.raises(IdentityImmutableError):
            _ = await repo.assert_destination_identity_unchanged(
                conn, dst.id, DestinationIdentity(platform="qq", native_id="group:456")
            )

        # Database triggers also block raw SQL mutation of natural identity columns.
        with pytest.raises(DBAPIError, match="source natural identity is immutable"):
            async with conn.begin_nested():
                _ = await conn.execute(
                    update(sources).where(sources.c.id == src.id).values(platform_key="https://example.com/b.xml")
                )
        with pytest.raises(DBAPIError, match="destination natural identity is immutable"):
            async with conn.begin_nested():
                _ = await conn.execute(
                    update(destinations).where(destinations.c.id == dst.id).values(native_id="group:456")
                )

        # Cursor updates persist arbitrary JSON without changing revision or identity.
        updated_src = await repo.update_source_cursor(conn, src.id, cursor={"etag": "v2", "seen": ["a", "b"]})
        assert updated_src.cursor == {"etag": "v2", "seen": ["a", "b"]} and updated_src.revision == 1

        # Display name can be refreshed independently without blocking creation.
        named_src = await repo.update_source_display_name(
            conn, src.id, display_name="Example Blog", updated_at=_T0 + timedelta(hours=1)
        )
        assert named_src.display_name == "Example Blog" and named_src.revision == 1

        # Recreating after delete generates fresh IDs and never inherits cursor or subscriptions.
        _ = await repo.create_subscription(conn, source_id=src.id, destination_id=dst.id, renderer_id="basic")
        assert await repo.delete_source(conn, src.id)
        assert await repo.delete_destination(conn, dst.id)
        assert await repo.list_subscriptions_for_source(conn, src.id) == ()

        recreated_src = await repo.create_source(
            conn,
            line="rss",
            fetcher_id="rss",
            platform_key="https://example.com/a.xml",
            interval=timedelta(minutes=5),
            next_poll_at=_T0,
        )
        recreated_dst = await repo.create_destination(conn, platform="qq", native_id="group:123", sender="saa")
        assert recreated_src.id != src.id and recreated_src.cursor is None and recreated_src.display_name is None
        assert recreated_dst.id != dst.id
        assert await repo.list_subscriptions_for_source(conn, recreated_src.id) == ()


async def test_subscription_uniqueness_and_effective_revision_snapshot_evolution(
    sql_engine: AsyncEngine,
    repo: BusinessRepository,
) -> None:
    from bison.storage import DuplicateIdentityError, NotFoundError

    async with sql_engine.begin() as conn:
        await conn.run_sync(_upgrade)
        src = await repo.create_source(
            conn,
            line="rss",
            fetcher_id="rss",
            platform_key="https://example.com/feed.xml",
            interval=timedelta(minutes=5),
            next_poll_at=_T0,
        )
        dst = await repo.create_destination(conn, platform="qq", native_id="group:100", sender="saa")
        sub = await repo.create_subscription(
            conn,
            source_id=src.id,
            destination_id=dst.id,
            renderer_id="basic",
            filters={"tags": ["news"]},
            config={"max_images": 4},
            created_at=_T0,
        )

        with pytest.raises(DuplicateIdentityError):
            _ = await repo.create_subscription(conn, source_id=src.id, destination_id=dst.id, renderer_id="card")
        with pytest.raises(NotFoundError):
            _ = await repo.create_subscription(conn, source_id="missing", destination_id=dst.id, renderer_id="basic")

        snap_initial = await repo.capture_effective_revision(conn, sub.id, captured_at=_T0)
        assert (
            snap_initial.source_revision,
            snap_initial.subscription_revision,
            snap_initial.destination_revision,
        ) == (
            1,
            1,
            1,
        )
        assert snap_initial.sender == "saa" and snap_initial.renderer_id == "basic"

        # Updating subscription preferences bumps subscription.revision and effective_revision; old snapshot is frozen.
        updated_sub = await repo.update_subscription_preferences(
            conn, sub.id, renderer_id="card", config={"max_images": 9}
        )
        assert updated_sub.revision == 2 and updated_sub.filters == {"tags": ["news"]}
        snap_after_sub = await repo.capture_effective_revision(conn, sub.id, captured_at=_T0 + timedelta(seconds=10))
        assert snap_after_sub.effective_revision != snap_initial.effective_revision
        assert snap_after_sub.renderer_id == "card" and snap_initial.renderer_id == "basic"

        # Changing destination.sender bumps destination.revision; bumping source bumps source.revision.
        updated_dst = await repo.update_destination_sender(conn, dst.id, sender="saa-v2")
        assert updated_dst.revision == 2
        snap_after_dst = await repo.capture_effective_revision(conn, sub.id, captured_at=_T0 + timedelta(seconds=20))
        assert snap_after_dst.effective_revision not in {
            snap_initial.effective_revision,
            snap_after_sub.effective_revision,
        }
        assert snap_after_dst.sender == "saa-v2"

        updated_src = await repo.bump_source_revision(conn, src.id)
        assert updated_src.revision == 2
        snap_after_src = await repo.capture_effective_revision(conn, sub.id, captured_at=_T0 + timedelta(seconds=30))
        assert (
            len(
                {
                    snap_initial.effective_revision,
                    snap_after_sub.effective_revision,
                    snap_after_dst.effective_revision,
                    snap_after_src.effective_revision,
                }
            )
            == 4
        )


async def test_credential_persistence_and_shared_transaction_rollback_with_courier(
    sql_engine: AsyncEngine,
    repo: BusinessRepository,
) -> None:
    from bison.storage.schema import sources

    route = Route("fetch:rss", "poll")
    store = SQLiteStore(sql_engine, {route: lambda p: str(p.metadata["resource"])})
    async with sql_engine.begin() as conn:
        await conn.run_sync(_upgrade)

    async with sql_engine.begin() as conn:
        cred = await repo.create_credential(conn, host="example.com", secret="top-secret-token")
        loaded = await repo.get_credential(conn, cred.id)
        assert loaded is not None and loaded.resource_key == f"example.com#{cred.id}"
        assert loaded.secret.get_secret_value() == "top-secret-token"
        assert "top-secret-token" not in loaded.resource_key
        cooled = await repo.update_credential_status(
            conn, cred.id, cooldown_until=_T0 + timedelta(minutes=5), last_ok_at=_T0
        )
        assert cooled.cooldown_until == _T0 + timedelta(minutes=5) and cooled.last_ok_at == _T0
        assert await repo.list_credentials_for_host(conn, "example.com") == (cooled,)

    # Business write + courier enqueue share one caller-owned transaction and roll back together.
    with pytest.raises(RuntimeError, match="abort shared tx"):
        async with sql_engine.begin() as conn:
            src = await repo.create_source(
                conn,
                line="rss",
                fetcher_id="rss",
                platform_key="https://example.com/rollback.xml",
                interval=timedelta(minutes=5),
                next_poll_at=_T0,
            )
            parcel = Parcel.new(
                id=f"poll:{src.id}:0",
                address=route.address,
                kind=route.kind,
                payload={"source_id": src.id},
                metadata={"resource": cooled.resource_key},
            )
            _ = await store.enqueue(parcel, connection=conn)
            raise RuntimeError("abort shared tx")

    async with sql_engine.connect() as conn:
        assert (
            await repo.get_source_by_identity(
                conn, SourceIdentity(line="rss", fetcher_id="rss", platform_key="https://example.com/rollback.xml")
            )
            is None
        )
        assert (await conn.execute(select(sources.c.id))).all() == []
    assert await store.waiting_heads() == ()


async def test_shared_transaction_commits_bison_and_courier_together_and_triggers_work_with_durable_profile(
    durable_engine: AsyncEngine,
    repo: BusinessRepository,
) -> None:
    route = Route("fetch:rss", "poll")
    store = SQLiteStore(durable_engine, {route: lambda p: str(p.metadata["resource"])})
    async with durable_engine.begin() as conn:
        await conn.run_sync(_upgrade)

    async with durable_engine.begin() as conn:
        cred = await repo.create_credential(conn, host="example.com", secret="top-secret")
        src = await repo.create_source(
            conn,
            line="rss",
            fetcher_id="rss",
            platform_key="https://example.com/committed.xml",
            interval=timedelta(minutes=5),
            next_poll_at=_T0,
        )
        parcel = Parcel.new(
            id=f"poll:{src.id}:0",
            address=route.address,
            kind=route.kind,
            payload={"source_id": src.id},
            metadata={"resource": cred.resource_key},
        )
        _ = await store.enqueue(parcel, connection=conn)

    async with durable_engine.connect() as conn:
        stored = await repo.get_source(conn, src.id)
        assert stored == src
    heads = await store.waiting_heads()
    assert len(heads) == 1 and heads[0].parcel_id == f"poll:{src.id}:0" and heads[0].resource == cred.resource_key


def test_storage_config_and_backend_resolution() -> None:
    from pydantic import TypeAdapter, ValidationError
    from sqlalchemy import make_url

    from bison.storage import SQLiteBackend, SQLiteStorageConfig, StorageConfig, resolve_backend

    adapter: TypeAdapter[SQLiteStorageConfig] = TypeAdapter(StorageConfig)
    parsed = adapter.validate_python({"impl": "sqlite", "busy_timeout_ms": 1500})
    assert parsed == SQLiteStorageConfig(impl="sqlite", busy_timeout_ms=1500)
    assert parsed.busy_timeout == timedelta(milliseconds=1500)

    backend = resolve_backend(parsed)
    assert isinstance(backend, SQLiteBackend)
    assert backend.impl == "sqlite" and backend.dialect_name == "sqlite"
    backend.validate_url(make_url("sqlite+aiosqlite:///bison.db"))
    with pytest.raises(ValueError, match="requires a file database"):
        backend.validate_url(make_url("sqlite+aiosqlite:///:memory:"))
    with pytest.raises(ValueError, match="expects dialect 'sqlite', got 'postgresql'"):
        backend.validate_url(make_url("postgresql+asyncpg://localhost/bison"))

    with pytest.raises(ValidationError):
        _ = adapter.validate_python({"impl": "postgresql"})
    with pytest.raises(ValidationError):
        _ = adapter.validate_python({"impl": "sqlite", "busy_timeout_ms": -1})
