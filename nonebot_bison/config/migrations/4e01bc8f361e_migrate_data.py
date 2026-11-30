"""migrate data

迁移 ID: 4e01bc8f361e
父迁移: 0f2a5973c8ae
创建时间: 2023-10-12 19:49:27.835990

把旧版本 (tinydb, nonebot_plugin_datastore) 中的数据迁移到 nb orm 建出的表中,
详见 `nonebot_bison.config.db_migration`.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

from nonebot_bison.config.db_migration import migrate_data

revision: str = "4e01bc8f361e"
down_revision: str | Sequence[str] | None = "0f2a5973c8ae"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade(name: str = "") -> None:
    if name:
        return
    op.run_async(migrate_data)


def downgrade(name: str = "") -> None:
    if name:
        return
