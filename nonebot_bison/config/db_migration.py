"""把旧版本数据库中的数据迁移到 nb orm 中.

bison 先后使用过两种数据库:

1. tinydb: 数据保存在 `data/bison.json` 中, 0.7 之前的版本使用;
2. nonebot_plugin_datastore: 数据保存在 `nonebot_bison_*` 表中, 0.7 之后的版本使用.

这里的迁移顺序是 tinydb -> datastore -> nb orm:

1. 按旧版 datastore 的迁移脚本把 `nonebot_bison_*` 表滚到最新版本 (没有表则先建表);
2. 把 tinydb 中的数据写进 `nonebot_bison_*` 表;
3. 把 `nonebot_bison_*` 表中的数据复制到 nb orm 建出的同名表中.

旧版 datastore 的迁移脚本保存在 `datastore_migrations` 目录中, 只在迁移旧数据时运行,
bison 本身不再依赖 nonebot_plugin_datastore.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from functools import cache
from pathlib import Path
from typing import Any

from alembic.config import Config as AlembicConfig
from alembic.runtime.environment import EnvironmentContext
from alembic.script import ScriptDirectory
from nonebot import get_plugin_config
from nonebot.compat import model_dump
from nonebot.log import logger
from nonebot_plugin_saa import TargetQQGroup, TargetQQPrivate
from pydantic import BaseModel
from sqlalchemy import URL, Connection, MetaData, Table, func, insert, inspect, make_url, select, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from .config_legacy import Config as LegacyConfig
from .config_legacy import ConfigContent, drop
from .config_legacy import start_up as legacy_db_start_up

DATASTORE_PLUGIN_NAME = "nonebot_bison"
"""datastore 时代 bison 使用的插件名, 表名和版本表都以它开头"""

DATASTORE_VERSION_TABLE = f"{DATASTORE_PLUGIN_NAME}_alembic_version"
DATASTORE_SCRIPT_LOCATION = Path(__file__).parent / "datastore_migrations"

DATASTORE_TABLES = (
    "nonebot_bison_user",
    "nonebot_bison_target",
    "nonebot_bison_subscribe",
    "nonebot_bison_scheduletimeweight",
    "nonebot_bison_cookie",
    "nonebot_bison_cookietarget",
)
"""按外键依赖排序, 复制数据时要先写被引用的表"""

DEFAULT_SCHEDULE_WEIGHT = 10
"""旧版 Target 模型的默认调度权重, 与 `db_model.Target` 保持一致"""


class _DatastoreConfig(BaseModel):
    """旧版 datastore 插件的配置项, 这里只保留定位旧数据库需要的字段"""

    datastore_enable_database: bool = True
    datastore_database_url: str = ""
    datastore_data_dir: Path | None = None


def get_datastore_database_url() -> str | None:
    """推断旧版 datastore 使用的数据库地址, 没有启用数据库时返回 None"""
    config = get_plugin_config(_DatastoreConfig)
    if not config.datastore_enable_database:
        return None

    if config.datastore_database_url:
        return config.datastore_database_url

    from nonebot_plugin_localstore import get_data_dir

    data_dir = config.datastore_data_dir or get_data_dir("")
    return f"sqlite+aiosqlite:///{Path(data_dir) / 'data.db'}"


def create_datastore_engine() -> AsyncEngine:
    """创建连接旧版 datastore 数据库的引擎"""
    url = get_datastore_database_url()
    assert url is not None
    if (path := _sqlite_database_path(make_url(url))) is not None:
        # 表不存在时需要新建数据库文件, 先建好文件夹
        path.parent.mkdir(parents=True, exist_ok=True)
    return create_async_engine(url)


def _sqlite_database_path(url: URL) -> Path | None:
    """sqlite 数据库对应的文件, 不是文件形式的 sqlite 时返回 None"""
    if not url.drivername.startswith("sqlite"):
        return None
    if url.database in (None, "", ":memory:"):
        return None
    return Path(url.database)


def _get_table_names(sync_conn: Connection) -> list[str]:
    return inspect(sync_conn).get_table_names()


async def _get_table_names_async(conn: AsyncConnection) -> list[str]:
    return await conn.run_sync(_get_table_names)


@cache
def _get_alembic_config() -> AlembicConfig:
    config = AlembicConfig()
    config.set_main_option("script_location", str(DATASTORE_SCRIPT_LOCATION))
    config.set_main_option("version_path_separator", "os")
    return config


@cache
def _get_script_directory() -> ScriptDirectory:
    return ScriptDirectory.from_config(_get_alembic_config())


def _is_legacy_revision(revision: str) -> bool:
    return any(script.revision == revision for script in _get_script_directory().walk_revisions())


async def _rename_old_version_table(engine: AsyncEngine) -> None:
    """更老的版本把版本号记在 `alembic_version` 表中, 这里把它改成 datastore 的版本表"""
    async with engine.begin() as conn:
        table_names = await _get_table_names_async(conn)
        if DATASTORE_VERSION_TABLE in table_names or "alembic_version" not in table_names:
            return

        revision = await conn.scalar(text("select version_num from alembic_version"))
        if not isinstance(revision, str) or not _is_legacy_revision(revision):
            logger.warning(f"bison: alembic_version 表中的版本 {revision} 不属于 bison, 跳过旧数据迁移")
            return

        logger.debug(f"bison: 把旧版的 alembic_version 表改名为 {DATASTORE_VERSION_TABLE}")
        await conn.execute(text(f"alter table alembic_version rename to {DATASTORE_VERSION_TABLE}"))


@contextmanager
def _keep_alembic_proxy() -> Iterator[None]:
    """在 orm 的迁移里再跑一层 alembic 迁移时, 保住外层的 alembic 代理

    alembic 把 `context` / `op` 的代理装进这两个模块的全局变量里, 卸载时直接删掉,
    所以在迁移过程中再跑一层迁移时, 内层卸载会把外层还要用的代理一起删掉.
    这里在进入前保存, 退出时还原.
    """
    from alembic import context as alembic_context
    from alembic import op as alembic_op

    saved_context = dict(alembic_context.__dict__)
    saved_op = dict(alembic_op.__dict__)
    try:
        yield
    finally:
        alembic_context.__dict__.update(saved_context)
        alembic_op.__dict__.update(saved_op)


async def _upgrade_datastore_schema(engine: AsyncEngine, revision: str = "head") -> None:
    """把 datastore 时代的表滚到指定版本, 表不存在时按迁移脚本从零建表"""
    config = _get_alembic_config()
    script = _get_script_directory()

    def upgrade(current_revision: str | None, _context: Any) -> list[Any]:
        return list(script._upgrade_revs(revision, current_revision))

    def do_run_migrations(sync_conn: Connection) -> None:
        with (
            _keep_alembic_proxy(),
            EnvironmentContext(config, script, fn=upgrade, destination_rev=revision) as environment,
        ):
            environment.configure(connection=sync_conn, version_table=DATASTORE_VERSION_TABLE)
            with environment.begin_transaction():
                environment.run_migrations()

    async with engine.begin() as conn:
        await conn.run_sync(do_run_migrations)


async def _has_datastore_data(engine: AsyncEngine) -> bool:
    """datastore 数据库里有没有 bison 的旧数据"""
    async with engine.connect() as conn:
        table_names = await _get_table_names_async(conn)
        if DATASTORE_VERSION_TABLE in table_names:
            return True
        if any(table in table_names for table in DATASTORE_TABLES):
            return True
        if "alembic_version" not in table_names:
            return False
        # 更老的版本把版本号记在 alembic_version 表中, 靠版本号判断这些表是不是 bison 的
        revision = await conn.scalar(text("select version_num from alembic_version"))
        return isinstance(revision, str) and _is_legacy_revision(revision)


async def _reflect(conn: AsyncConnection, names: tuple[str, ...]) -> MetaData:
    metadata = MetaData()
    table_names = await _get_table_names_async(conn)
    existing = [name for name in names if name in table_names]
    await conn.run_sync(lambda sync_conn: metadata.reflect(bind=sync_conn, only=existing))
    return metadata


async def _next_id(conn: AsyncConnection, table: Table) -> int:
    max_id = await conn.scalar(select(func.max(table.c.id)))
    return (max_id or 0) + 1


async def _migrate_tinydb(engine: AsyncEngine) -> None:
    """把 tinydb 中的数据写进 datastore 时代的表中"""
    legacy_config = LegacyConfig()
    if not legacy_config.available:
        return

    logger.warning("bison: 发现 tinydb 数据库, 正在把数据迁移到 datastore")
    # 先把 tinydb 自己的数据版本升到最新, 再读取数据
    legacy_db_start_up(with_send_cache=False)
    all_subs = [ConfigContent(**item) for item in legacy_config.get_all_subscribe().all()]

    async with engine.begin() as conn:
        metadata = await _reflect(conn, DATASTORE_TABLES)
        user_table = metadata.tables["nonebot_bison_user"]
        target_table = metadata.tables["nonebot_bison_target"]
        subscribe_table = metadata.tables["nonebot_bison_subscribe"]

        next_user_id = await _next_id(conn, user_table)
        next_target_id = await _next_id(conn, target_table)
        next_subscribe_id = await _next_id(conn, subscribe_table)

        user_rows: list[dict[str, Any]] = []
        target_rows: list[dict[str, Any]] = []
        subscribe_rows: list[dict[str, Any]] = []
        # 同一个 target 只建一条记录, 顺便记下它的名字, 方便提示数据不一致
        platform_target_map: dict[str, tuple[int, str]] = {}

        for user in all_subs:
            if user["user_type"] == "group":
                user_target = TargetQQGroup(group_id=user["user"])
            else:
                user_target = TargetQQPrivate(user_id=user["user"])
            current_user_id = next_user_id
            next_user_id += 1
            user_rows.append({"id": current_user_id, "user_target": model_dump(user_target)})

            user_sub_set: set[str] = set()
            for sub in user["subs"]:
                target = sub["target"]
                platform_name = sub["target_type"]
                target_name = sub["target_name"]
                key = f"{target}-{platform_name}"
                if key in user_sub_set:
                    # 同一个用户订阅了同一个 target 两次
                    logger.error(
                        f"用户 {user['user_type']}-{user['user']} 订阅了 {platform_name}-{target_name} 两次, "
                        "随机采用了一个订阅",
                    )
                    continue
                user_sub_set.add(key)

                if key in platform_target_map:
                    current_target_id, current_target_name = platform_target_map[key]
                    if current_target_name != target_name:
                        logger.error(
                            "你的旧版本数据库中存在数据不一致问题, "
                            f"请完成迁移后重新添加 {platform_name} 平台的 {target}, "
                            f"它的名字可能为 {current_target_name} 或 {target_name}"
                        )
                else:
                    current_target_id = next_target_id
                    next_target_id += 1
                    platform_target_map[key] = (current_target_id, target_name)
                    target_rows.append(
                        {
                            "id": current_target_id,
                            "platform_name": platform_name,
                            "target": target,
                            "target_name": target_name,
                            "default_schedule_weight": DEFAULT_SCHEDULE_WEIGHT,
                        }
                    )

                subscribe_rows.append(
                    {
                        "id": next_subscribe_id,
                        "target_id": current_target_id,
                        "user_id": current_user_id,
                        "categories": sub["cats"],
                        "tags": sub["tags"],
                    }
                )
                next_subscribe_id += 1

        if user_rows:
            await conn.execute(insert(user_table), user_rows)
        if target_rows:
            await conn.execute(insert(target_table), target_rows)
        if subscribe_rows:
            await conn.execute(insert(subscribe_table), subscribe_rows)

    drop()
    logger.info(f"bison: tinydb 中的 {len(user_rows)} 个用户、{len(subscribe_rows)} 条订阅已迁移到 datastore")


async def _copy_datastore_to_orm(datastore_engine: AsyncEngine, orm_conn: AsyncConnection) -> None:
    """把 datastore 时代的表中的数据复制到 nb orm 建出的同名表中"""
    async with datastore_engine.connect() as datastore_conn:
        datastore_metadata = await _reflect(datastore_conn, DATASTORE_TABLES)
        orm_metadata = await _reflect(orm_conn, DATASTORE_TABLES)

        for name in DATASTORE_TABLES:
            datastore_table = datastore_metadata.tables.get(name)
            orm_table = orm_metadata.tables.get(name)
            if datastore_table is None or orm_table is None:
                continue

            rows = (await datastore_conn.execute(select(datastore_table))).mappings().all()
            if not rows:
                continue

            await orm_conn.execute(insert(orm_table), [dict(row) for row in rows])
            logger.info(f"bison: 从 datastore 迁移了 {len(rows)} 条 {name} 数据")


async def migrate_data(orm_conn: AsyncConnection) -> None:
    """把旧版本的数据迁移到 orm 表中, 需要在 orm 建表之后调用"""
    url = get_datastore_database_url()
    if url is None:
        logger.debug("bison: 旧版 datastore 没有启用数据库, 跳过旧数据迁移")
        return

    has_tinydb = LegacyConfig().available
    sqlite_path = _sqlite_database_path(make_url(url))
    if not has_tinydb and sqlite_path is not None and not sqlite_path.exists():
        logger.debug(f"bison: 没有找到 {sqlite_path}, 跳过旧数据迁移")
        return

    datastore_engine = create_datastore_engine()
    try:
        if not has_tinydb and not await _has_datastore_data(datastore_engine):
            logger.debug("bison: datastore 数据库中没有 bison 的表, 跳过旧数据迁移")
            return

        # 1. datastore 的表滚到最新
        await _rename_old_version_table(datastore_engine)
        await _upgrade_datastore_schema(datastore_engine)
        # 2. tinydb 的数据迁移到 datastore
        await _migrate_tinydb(datastore_engine)
        # 3. datastore 的数据复制到 orm
        await _copy_datastore_to_orm(datastore_engine, orm_conn)
    finally:
        await datastore_engine.dispose()
