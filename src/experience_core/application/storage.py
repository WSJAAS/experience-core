"""存储底座：数据库生命周期、原文落盘与只读查询。

写入顺序遵循规范 §3 的硬性要求：**先安全落盘原文，再提交可解析引用**；失败只留下
可回收的残留，不留下指向不存在文件的正式引用。

由于原文按内容寻址，落盘是幂等的：同一内容重复导入指向同一文件。因此「原文已写、
事务失败」留下的只是未被引用的文件，不构成悬空引用，且下次同内容导入会直接复用。
本子项不自动删除这类残留——删除语义尚未确定，规范禁止在此之前提供破坏性清理。

本模块**不提供写入口**：权限校验、幂等判定与版本竞争由唯一写入闭环
``application.writes.WriteCoordinator`` 承担，避免出现绕过这些约束的第二条路径。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from experience_core.adapters.files.text_store import TextStore
from experience_core.adapters.sqlite import schema
from experience_core.adapters.sqlite.connection import connect_database
from experience_core.adapters.sqlite.repository import (
    SourceRepository,
)
from experience_core.errors import InvalidInputError, StorageFailedError

DATABASE_FILE_NAME = "experience_core.db"
TEXT_DIR_NAME = "text"


def utc_now() -> str:
    """当前 UTC 时间（ISO 8601，带时区）。

    事件时间统一带时区；不使用无时区的 ``datetime.now()``
    （docs/PYTHON_STYLE.md 第 5 节）。
    """
    return datetime.now(UTC).isoformat()


@dataclass(frozen=True, slots=True)
class StoragePaths:
    """数据目录下的固定布局。"""

    data_dir: Path

    @property
    def database_path(self) -> Path:
        return self.data_dir / DATABASE_FILE_NAME

    @property
    def text_root(self) -> Path:
        return self.data_dir / TEXT_DIR_NAME


class StorageService:
    """存储底座入口：建库、迁移、原文读取与一致性检查。

    连接生命周期由本类管理：``open()`` 返回连接，调用方用 ``with`` 使用。
    写命令走 ``application.writes.WriteCoordinator``。
    """

    def __init__(self, paths: StoragePaths, *, text_collection: str = "text") -> None:
        if text_collection not in {"text", "memos", "skills"}:
            raise InvalidInputError("unknown text collection")
        self._paths = paths
        self._text_collection = text_collection

    @property
    def paths(self) -> StoragePaths:
        return self._paths

    def initialize(self, *, now: str | None = None) -> int:
        """建库并把 schema 迁移到最新版本，返回本次应用的迁移数量。

        这是唯一允许创建数据目录与数据库文件的入口；其余读取路径要求库已存在，
        不会因为打错路径而静默新建空库。
        """
        timestamp = now or utc_now()
        self._create_data_directory()
        with self._open_for_create() as connection:
            applied = schema.migrate(connection.raw, applied_at=timestamp)
            version = schema.read_schema_version(connection.raw)
        if version != schema.LATEST_SCHEMA_VERSION:
            raise StorageFailedError(
                f"schema is at version {version}, expected {schema.LATEST_SCHEMA_VERSION}"
            )
        return applied

    def open(self) -> _StorageConnection:
        """打开已初始化的数据库连接。

        数据库文件不存在时明确报输入错误，而不是让 ``sqlite3.connect`` 静默新建
        一个空库——那会让「打错路径」表现为「有库但所有表都缺失」，并在后续查询
        抛出未处理的 ``OperationalError``（规范 §2：区分输入错误与存储故障）。

        **不在此处强制 schema 版本等于最新**：迁移路径本身需要打开旧版本的库
        （逐步升级、旧备份核对）。版本不符导致查询失败时的分类与提示，
        统一在 CLI 边界处理——见 ``cli.py`` 对 ``sqlite3.DatabaseError`` 的转换。
        """
        if not self._paths.database_path.is_file():
            raise InvalidInputError(
                f"database does not exist: {self._paths.database_path}; run initialize first"
            )
        return _StorageConnection(connect_database(self._paths.database_path))

    def _open_for_create(self) -> _StorageConnection:
        """仅供 ``initialize`` 使用：允许连接时创建数据库文件。"""
        return _StorageConnection(connect_database(self._paths.database_path))

    def _create_data_directory(self) -> None:
        """创建数据目录，并把路径类型错误与真实存储故障分开。

        ``mkdir(exist_ok=True)`` 只在目标**已是目录**时容忍已存在；目标是普通文件
        （或其父路径是普通文件）时抛 ``FileExistsError``／``NotADirectoryError``。
        这属于输入或配置错误——换一个路径即可解决——必须以 ``InvalidInputError``
        逃出边界，而不是让入口给出 traceback 与未分类退出码。

        权限不足、磁盘满等其他 ``OSError`` 是真实存储故障：分类为
        ``StorageFailedError`` 并保留底层原因，不按错误文本分支。
        """
        try:
            self._paths.data_dir.mkdir(parents=True, exist_ok=True)
        except (FileExistsError, NotADirectoryError) as exc:
            raise InvalidInputError(
                "data directory cannot be created because the path or a parent path is "
                f"not a directory: {self._paths.data_dir}"
            ) from exc
        except OSError as exc:
            raise StorageFailedError(
                f"failed to create data directory {self._paths.data_dir}: {exc}"
            ) from exc

    def verify_consistency(self) -> None:
        """核对数据库自身的一致性：schema 版本与迁移记录必须吻合。

        读取/检查路径也要执行该校验，否则被外部改动的 ``user_version`` 会被当成
        正常状态展示（规范 §3：schema 变化提供版本化迁移及验证）。
        """
        with self.open() as connection:
            schema.verify_consistency(connection.raw)

    def text_store(self) -> TextStore:
        return TextStore(self._paths.text_root, collection=self._text_collection)

    def unreadable_text_locators(self) -> tuple[str, ...]:
        """列出数据库已引用、但磁盘上取不到的原文定位。

        这是应当为空的不变量；不为空说明数据目录被外部改动，需要显式报告。
        """
        store = self.text_store()
        with self.open() as connection:
            rows = connection.raw.execute(
                "SELECT locator FROM source_text ORDER BY source_id, source_version"
            ).fetchall()
        return tuple(str(row["locator"]) for row in rows if not store.exists(str(row["locator"])))

    def read_source_text(self, source_id: str, source_version: int) -> bytes:
        """按源版本读取原文；先查定位再读文件，两者都必须存在。"""
        with self.open() as connection:
            record = SourceRepository(connection.raw).get_source_text(source_id, source_version)
        return self.text_store().read_bytes(record.locator)


class _StorageConnection:
    """持有数据库连接的上下文管理器；连接所有权在本类。"""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    @property
    def raw(self) -> sqlite3.Connection:
        """底层 ``sqlite3.Connection``，供仓库层使用。"""
        return self._connection

    def __enter__(self) -> _StorageConnection:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self._connection.close()
