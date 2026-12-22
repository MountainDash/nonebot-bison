"""Run one ORM command or one real NoneBot lifespan in an isolated test directory."""

import runpy
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TypedDict

import nonebot
from nonebot.drivers.none import Driver
from sqlalchemy import Engine, event, select
from sqlalchemy.ext.asyncio import AsyncEngine

from courier.parcel import Parcel
from courier.presets.sqlite_store import SQLiteStore, schema
from courier.station import Route


async def _verify_transactions(engine: AsyncEngine, *, expected_busy_timeout_ms: int = 5000) -> None:
    from nonebot_plugin_orm import Model

    from bison.storage import BusinessRepository
    from bison.storage.schema import sources

    for name, original in schema.metadata.tables.items():
        mapped = Model.metadata.tables[name]
        assert mapped is not original and mapped.info["bind_key"] == "bison"
        assert "bind_key" not in original.info
    repo = BusinessRepository()
    route = Route("fetch:rss", "poll")
    store = SQLiteStore(engine, {route: lambda _: "feed"})
    for commit in (False, True):
        async with engine.begin() as connection:
            assert (await connection.exec_driver_sql("PRAGMA journal_mode")).scalar_one() == "wal"
            assert (await connection.exec_driver_sql("PRAGMA synchronous")).scalar_one() == 2
            assert (await connection.exec_driver_sql("PRAGMA busy_timeout")).scalar_one() == expected_busy_timeout_ms
            source = await repo.create_source(
                connection,
                line="rss",
                fetcher_id="rss",
                platform_key="feed",
                interval=timedelta(minutes=5),
                next_poll_at=datetime(2030, 1, 1, tzinfo=UTC),
            )
            parcel = Parcel.new(id=source.id, address=route.address, kind=route.kind, payload=None)
            _ = await store.enqueue(parcel, connection=connection)
            if not commit:
                await connection.rollback()
        async with engine.connect() as connection:
            assert (await connection.scalar(select(sources.c.id))) == (source.id if commit else None)
        assert [head.parcel_id for head in await store.waiting_heads()] == ([source.id] if commit else [])


class _Settings(TypedDict, total=False):
    sqlalchemy_database_url: str
    sqlalchemy_binds: dict[str, str | dict[str, str]]
    alembic_startup_check: bool
    bison_storage: dict[str, object]


def run(command: str, mode: str) -> None:
    url = f"sqlite+aiosqlite:///{Path.cwd() / 'host.db'}"
    config: dict[str, _Settings] = {
        "default": {"sqlalchemy_database_url": url},
        "bind": {"sqlalchemy_binds": {"": {"url": url}}},
        "custom_timeout": {
            "sqlalchemy_database_url": url,
            "bison_storage": {"impl": "sqlite", "busy_timeout_ms": 2345},
        },
        "env_timeout": {"sqlalchemy_database_url": url},
        "other": {"sqlalchemy_database_url": "postgresql+asyncpg://localhost/example"},
        "memory": {"sqlalchemy_database_url": "sqlite+aiosqlite:///:memory:"},
        "multiple": {"sqlalchemy_database_url": url, "sqlalchemy_binds": {"bison": url}},
        "sync": {"sqlalchemy_database_url": url, "alembic_startup_check": False},
        "bad_impl": {
            "sqlalchemy_database_url": url,
            "bison_storage": {"impl": "postgresql"},
        },
        "bad_option": {
            "sqlalchemy_database_url": url,
            "bison_storage": {"impl": "sqlite", "unexpected": 1},
        },
    }
    expected_timeout = 2345 if mode == "custom_timeout" else 1777 if mode == "env_timeout" else 5000
    nonebot.init(driver="~none", localstore_use_cwd=True, **config[mode])
    _ = nonebot.require("bison")
    if command == "load":
        return
    if command != "start":
        sys.argv = ["nb orm", command]
        _ = runpy.run_module("nonebot_plugin_orm", run_name="__main__")
        return

    from nonebot_plugin_orm import get_session

    driver = nonebot.get_driver()
    assert isinstance(driver, Driver)
    ready = False
    disposed: list[Engine] = []

    @driver.on_startup
    async def after_database() -> None:
        nonlocal ready
        async with get_session() as session:
            engine = session.bind
        assert isinstance(engine, AsyncEngine)
        event.listen(engine.sync_engine, "engine_disposed", disposed.append)
        await _verify_transactions(engine, expected_busy_timeout_ms=expected_timeout)
        ready = True
        _ = driver.task_group.start_soon(stop)

    async def stop() -> None:
        driver.exit()

    nonebot.run()
    assert ready, "startup failed before the application was ready"
    assert len(disposed) == 1


if __name__ == "__main__":
    run(sys.argv[1], sys.argv[2])
