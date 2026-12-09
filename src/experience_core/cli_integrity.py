"""knowledge/skill CLI 共用的只读存储预检。

公开入口在业务读写前必须核对数据库自身结构、``user_version`` 与迁移历史。
预检**不迁移**、不把旧库强制升到最新版：``schema.verify_consistency`` 按库声明的
版本核对到该版本为止，因此完整旧版本库仍可在其实际支持的命令上读取。

这里不直接调用 ``read_applied_migrations`` 去探测迁移表：该函数带
``CREATE TABLE IF NOT EXISTS``，若迁移表被外部删除，预检本身就会补建一张空表，
违背只读要求。先只用 ``sqlite_master`` 查表是否存在，再在**同一连接**上执行
现有的一致性校验。
"""

from __future__ import annotations

from experience_core.adapters.sqlite import schema
from experience_core.application.storage import StorageService
from experience_core.errors import StorageFailedError

_MIGRATIONS_TABLE = "schema_migrations"


def verify_cli_storage(storage: StorageService) -> None:
    """在公开 CLI 业务读取或写入前执行只读一致性预检。

    Args:
        storage: 已按入口配置组装的存储服务；数据库必须已初始化。

    Raises:
        InvalidInputError: 数据库文件不存在（由 ``StorageService.open`` 抛出）。
        StorageFailedError: 结构缺失、迁移历史不连续或版本号矛盾。
        sqlite3.DatabaseError: 文件无法读取；由 CLI 顶层统一转换为存储故障。
    """
    with storage.open() as connection:
        migrations_table = connection.raw.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (_MIGRATIONS_TABLE,),
        ).fetchone()
        if migrations_table is None:
            raise StorageFailedError(
                f"database is missing required tables: ['{_MIGRATIONS_TABLE}']"
            )
        schema.verify_consistency(connection.raw)
