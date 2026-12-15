"""测试充当宿主时创建的资源；courier 自己不创建数据库运行时。"""

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from courier.presets.sqlite_store.profile import apply_profile
from courier.presets.sqlite_store.schema import install_schema
from tests.stores import Faults, StoreFactory


@pytest.fixture
async def sql_engine(tmp_path: Path) -> AsyncIterator[AsyncEngine]:
    """一个由测试（宿主）创建的文件数据库 engine，尚未安装任何表。"""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'courier.db'}")
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest.fixture
def durable_engine(sql_engine: AsyncEngine) -> AsyncEngine:
    """Apply the deployment profile before the host checks out its first connection."""
    apply_profile(sql_engine)
    return sql_engine


@pytest.fixture(params=["memory", "sqlite"])
async def factory(request: pytest.FixtureRequest, sql_engine: AsyncEngine) -> StoreFactory:
    """同一套语义测试经两个后端各跑一遍；数据库后端由宿主先安装 courier 的表。"""
    if request.param == "sqlite":
        async with sql_engine.begin() as connection:
            _ = await install_schema(connection)
        return StoreFactory(sql_engine)
    return StoreFactory(None)


@pytest.fixture
def faults(factory: StoreFactory) -> Faults:
    return Faults(factory.engine)
