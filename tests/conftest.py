"""测试充当宿主时创建的资源；courier 自己不创建数据库运行时。"""

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine


@pytest.fixture
async def sql_engine(tmp_path: Path) -> AsyncIterator[AsyncEngine]:
    """一个由测试（宿主）创建的文件数据库 engine。"""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'courier.db'}")
    try:
        yield engine
    finally:
        await engine.dispose()
