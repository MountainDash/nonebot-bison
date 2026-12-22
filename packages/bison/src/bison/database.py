"""Prepare the ORM bind before migration or application code checks out a connection."""

from nonebot.drivers import Driver
from nonebot_plugin_orm import Config as OrmConfig
from nonebot_plugin_orm import get_session
from sqlalchemy import URL, make_url
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from .storage.backend import DatabaseBackend, SQLiteBackend


def configure_database(
    driver: Driver,
    config: OrmConfig,
    backend: DatabaseBackend | None = None,
) -> None:
    """Register models and lifecycle hooks only after validating the ORM configuration."""
    active = SQLiteBackend() if backend is None else backend
    if not config.alembic_startup_check:
        raise ValueError("bison requires ALEMBIC_STARTUP_CHECK; use nb orm upgrade, not schema sync")
    binds = config.sqlalchemy_binds
    if binds.keys() - {""} or ("" in binds and config.sqlalchemy_database_url):
        raise ValueError("bison requires a single default ORM bind")

    # ORM accepts an engine in place of its URL. Set the profile before its first migration connection.
    target = config.sqlalchemy_database_url or binds.get("")
    options = config.sqlalchemy_engine_options.copy()
    if isinstance(target, dict):
        settings = target.copy()
        target = settings.pop("url", None)
        options.update(settings)
    if not isinstance(target, (str, URL, AsyncEngine)) or not target:
        raise ValueError(f"configure a {active.dialect_name!r} URL via SQLALCHEMY_DATABASE_URL or SQLALCHEMY_BINDS['']")
    url = target.url if isinstance(target, AsyncEngine) else make_url(target)
    active.validate_url(url)
    owned = not isinstance(target, AsyncEngine)
    engine = (
        target if isinstance(target, AsyncEngine) else create_async_engine(url, **(options | {"hide_parameters": True}))
    )
    active.prepare_engine(engine)

    # Model registration is process-wide, so reject invalid connection options before importing it.
    from .storage.schema import CourierParcel, SourceRow

    if "" in binds:
        binds[""] = engine
    else:
        config.sqlalchemy_database_url = engine

    @driver.on_startup
    async def check_database() -> None:
        # The migration head does not tell us whether the transport format marker is intact.
        try:
            async with get_session() as session:
                for model in (SourceRow, CourierParcel):
                    if session.get_bind(mapper=model) is not engine.sync_engine:
                        raise RuntimeError("bison and courier must use the same profiled ORM engine")
            async with engine.connect() as connection:
                _ = await active.check_transport_schema(connection)
        except BaseException:
            if owned:
                await engine.dispose()
            raise

    if owned:
        _ = driver.on_shutdown(engine.dispose)
