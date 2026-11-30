from pathlib import Path

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from tests.utils import AppReq


def _exists(path: str | Path) -> bool:
    """ruff 不允许在 async 函数里直接用 pathlib / os.path, 包一层"""
    return Path(path).exists()


async def _init_orm_with_migrations() -> None:
    """按迁移脚本建表并迁移数据, 而不是直接按模型建表"""
    from argparse import Namespace

    from nonebot_plugin_orm import AlembicConfig, _init_orm, migrate
    from sqlalchemy.util import greenlet_spawn

    _init_orm()
    cmd_opts = Namespace()
    cmd_opts.cmd = (migrate.upgrade, [], [])
    with AlembicConfig(cmd_opts=cmd_opts) as config:
        await greenlet_spawn(migrate.upgrade, config)


async def _make_datastore_db(path: Path, revision: str) -> None:
    """按旧版 datastore 的迁移脚本建一个指定版本的数据库"""
    from nonebot_bison.config.db_migration import _upgrade_datastore_schema

    path.parent.mkdir(parents=True, exist_ok=True)
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    try:
        await _upgrade_datastore_schema(engine, revision)
    finally:
        await engine.dispose()


@pytest.fixture
def datastore_db(tmp_path: Path, mocker) -> Path:
    """把旧版 datastore 的数据库指向一个临时文件"""
    path = tmp_path / "datastore" / "data.db"
    mocker.patch(
        "nonebot_bison.config.db_migration.get_datastore_database_url",
        return_value=f"sqlite+aiosqlite:///{path}",
    )
    return path


@pytest.fixture
def legacy_tinydb(app):
    """建一个空的 tinydb 数据库"""
    from nonebot_bison.config.config_legacy import Config, get_config_path
    from nonebot_bison.utils import Singleton

    path = Path(get_config_path()[0])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}", encoding="utf-8")
    Config()._do_init()

    yield Config()

    Singleton._instances.clear()


async def _table_names(engine: AsyncEngine) -> set[str]:
    async with engine.connect() as conn:
        return await conn.run_sync(lambda sync_conn: set(inspect(sync_conn).get_table_names()))


@pytest.mark.parametrize("app", [AppReq(no_init_db=True)], indirect=True)
async def test_migrate_tinydb(app, datastore_db: Path, legacy_tinydb):

    from nonebot_plugin_saa import TargetQQGroup

    from nonebot_bison.config.config_legacy import get_config_path
    from nonebot_bison.config.db_config import config

    legacy_tinydb.add_subscribe(
        user=123,
        user_type="group",
        target="weibo_id",
        target_name="weibo_name",
        target_type="weibo",
        cats=[2, 3],
        tags=[],
    )
    legacy_tinydb.add_subscribe(
        user=123,
        user_type="group",
        target="weibo_id2",
        target_name="weibo_name2",
        target_type="weibo",
        cats=[1, 2],
        tags=["tag"],
    )
    legacy_tinydb.add_subscribe(
        user=234,
        user_type="group",
        target="weibo_id",
        target_name="weibo_name",
        target_type="weibo",
        cats=[1],
        tags=[],
    )

    await _init_orm_with_migrations()

    user123_config = await config.list_subscribe(TargetQQGroup(group_id=123))
    assert len(user123_config) == 2
    for c in user123_config:
        if c.target.target == "weibo_id":
            assert c.target.target_name == "weibo_name"
            assert c.target.platform_name == "weibo"
            assert c.categories == [2, 3]
            assert c.tags == []
        elif c.target.target == "weibo_id2":
            assert c.target.target_name == "weibo_name2"
            assert c.target.platform_name == "weibo"
            assert c.categories == [1, 2]
            assert c.tags == ["tag"]

    user234_config = await config.list_subscribe(TargetQQGroup(group_id=234))
    assert len(user234_config) == 1
    assert user234_config[0].target.target == "weibo_id"
    assert user234_config[0].categories == [1]

    # tinydb 中的数据迁移完之后就不再使用了
    assert _exists(get_config_path()[0] + ".deprecated")


@pytest.mark.parametrize("app", [AppReq(no_init_db=True)], indirect=True)
async def test_migrate_tinydb_dup(app, datastore_db: Path, legacy_tinydb):

    from nonebot_plugin_saa import TargetQQGroup

    from nonebot_bison.config.db_config import config

    for _ in range(2):
        legacy_tinydb.add_subscribe(
            user=123,
            user_type="group",
            target="weibo_id",
            target_name="weibo_name",
            target_type="weibo",
            cats=[2, 3],
            tags=[],
        )

    await _init_orm_with_migrations()

    user123_config = await config.list_subscribe(TargetQQGroup(group_id=123))
    assert len(user123_config) == 1


@pytest.mark.parametrize("app", [AppReq(no_init_db=True)], indirect=True)
async def test_migrate_datastore_at_head(app, datastore_db: Path):
    """datastore 的表已经是最新版本时, 直接把数据搬过来"""

    from nonebot_plugin_saa import TargetQQGroup

    from nonebot_bison.config.db_config import config

    await _make_datastore_db(datastore_db, "head")

    engine = create_async_engine(f"sqlite+aiosqlite:///{datastore_db}")
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text("insert into nonebot_bison_user (id, user_target) values (1, :group_target)"),
                {"group_target": '{"platform_type": "QQ Group", "group_id": 123}'},
            )
            await conn.execute(
                text(
                    "insert into nonebot_bison_target "
                    "(id, platform_name, target, target_name, default_schedule_weight) values "
                    "(1, 'weibo', 'weibo_id', 'weibo_name', 10)"
                )
            )
            await conn.execute(
                text(
                    "insert into nonebot_bison_subscribe "
                    "(id, target_id, user_id, categories, tags) values "
                    "(1, 1, 1, '[2, 3]', '[]')"
                )
            )
            await conn.execute(
                text(
                    "insert into nonebot_bison_cookie "
                    "(id, site_name, content, cookie_name, last_usage, status, cd_milliseconds, "
                    "is_universal, is_anonymous, tags) values "
                    "(1, 'weibo', 'cookie', 'test cookie', '1970-01-01 00:00:00', '', 0, 0, 0, '{}')"
                )
            )
            await conn.execute(
                text("insert into nonebot_bison_cookietarget (id, target_id, cookie_id) values (1, 1, 1)")
            )
    finally:
        await engine.dispose()

    await _init_orm_with_migrations()

    user123_config = await config.list_subscribe(TargetQQGroup(group_id=123))
    assert len(user123_config) == 1
    assert user123_config[0].target.target == "weibo_id"
    assert user123_config[0].categories == [2, 3]

    cookies = await config.get_cookie("weibo")
    assert len(cookies) == 1
    assert cookies[0].cookie_name == "test cookie"


@pytest.mark.parametrize("app", [AppReq(no_init_db=True)], indirect=True)
async def test_migrate_datastore_old_version(app, datastore_db: Path):
    """datastore 的表还是老版本时, 先滚到最新, 再搬数据"""

    from nonebot_plugin_saa import TargetQQGroup

    from nonebot_bison.config.db_config import config

    # 2022 年的版本: 表名没有前缀, 版本记在 alembic_version 表中
    await _make_datastore_db(datastore_db, "0571870f5222")

    engine = create_async_engine(f"sqlite+aiosqlite:///{datastore_db}")
    try:
        assert "nonebot_bison_target" not in await _table_names(engine)
        async with engine.begin() as conn:
            # 老版本把版本号记在 alembic_version 表中
            await conn.execute(text("alter table nonebot_bison_alembic_version rename to alembic_version"))
            await conn.execute(text("insert into user (id, type, uid) values (1, 'group', 123), (2, 'group', 234)"))
            await conn.execute(
                text(
                    "insert into target (id, platform_name, target, target_name) values "
                    "(1, 'weibo', 'weibo_id', 'weibo_name')"
                )
            )
            await conn.execute(
                text(
                    "insert into subscribe (id, target_id, user_id, categories, tags) values "
                    "(1, 1, 1, '[2, 3]', '[]'), (2, 1, 2, '[1]', 'null')"
                )
            )
    finally:
        await engine.dispose()

    await _init_orm_with_migrations()

    user123_config = await config.list_subscribe(TargetQQGroup(group_id=123))
    assert len(user123_config) == 1
    assert user123_config[0].target.target == "weibo_id"
    assert user123_config[0].categories == [2, 3]
    assert user123_config[0].tags == []

    user234_config = await config.list_subscribe(TargetQQGroup(group_id=234))
    assert len(user234_config) == 1
    assert user234_config[0].categories == [1]
    assert user234_config[0].tags == []


@pytest.mark.parametrize("app", [AppReq(no_init_db=True)], indirect=True)
async def test_migrate_no_legacy_data(app, datastore_db: Path):
    """没有旧数据时不做任何事"""

    await _init_orm_with_migrations()

    assert not _exists(datastore_db)
