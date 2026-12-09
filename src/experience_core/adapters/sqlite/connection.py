"""SQLite 连接工厂与事务边界。

连接级设置的顺序很关键，来自本模块的实验结论
（docs/research/S1_01_2_STORAGE_CANDIDATE.md §2.1、§2.2）：

- 外键是**每连接**设置，且必须在事务**外**设置；事务内执行
  ``PRAGMA foreign_keys=ON`` 会静默无效，外键形同不存在。
- 默认隐式事务模式把 DDL 留在事务外，迁移失败会留下半套表。
  因此统一使用 ``isolation_level=None`` 并由本模块显式发 ``BEGIN IMMEDIATE``。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Final

from experience_core.domain.evidence import is_unresolved_upstream_note
from experience_core.errors import StorageFailedError

# STRICT 表需要 SQLite 3.37+；低于该版本无法保证类型约束。
MINIMUM_SQLITE_VERSION: Final = (3, 37, 0)

# 写锁等待上限（毫秒）。并发写竞争转为可预期的等待或明确失败，而不是提交时才报错。
DEFAULT_BUSY_TIMEOUT_MS: Final = 5000


def sqlite_library_version() -> tuple[int, int, int]:
    """返回底层 SQLite 库版本，便于在缺失能力时明确报错。

    直接使用标准库提供的 ``sqlite_version_info``，不自行解析版本字符串。
    """
    info = sqlite3.sqlite_version_info
    return (int(info[0]), int(info[1]), int(info[2]) if len(info) > 2 else 0)


def ensure_supported_sqlite() -> None:
    """确认运行环境支持的 SQLite 具备本模块依赖的能力。"""
    actual = sqlite_library_version()
    if actual < MINIMUM_SQLITE_VERSION:
        required = ".".join(str(part) for part in MINIMUM_SQLITE_VERSION)
        found = ".".join(str(part) for part in actual)
        raise StorageFailedError(
            f"SQLite {required} or newer is required for STRICT tables; found {found}"
        )


def _apply_connection_pragmas(connection: sqlite3.Connection, *, busy_timeout_ms: int) -> None:
    """设置每连接 pragma。

    这些语句必须在事务外执行；调用方保证此处没有打开的事务。
    """
    if connection.in_transaction:
        raise StorageFailedError("cannot configure pragmas while a transaction is open")

    # WAL 让读不阻塞写，并在重开后保持（实验 §2.5）。
    connection.execute("PRAGMA journal_mode=WAL")
    # 外键是连接级设置，必须每连接开启。
    connection.execute("PRAGMA foreign_keys=ON")
    connection.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")

    # 静默失效是本项目最危险的失败模式，因此显式复核而不是假定已生效。
    if connection.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        raise StorageFailedError("failed to enable foreign key enforcement on this connection")


def _sqlite_error_details(error: sqlite3.Error) -> str:
    error_name: object = getattr(error, "sqlite_errorname", None)
    error_code: object = getattr(error, "sqlite_errorcode", None)
    if isinstance(error_name, str) and isinstance(error_code, int):
        return f"{error_name} ({error_code}): {error}"
    return str(error)


def connect_database(
    database_path: Path,
    *,
    busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS,
) -> sqlite3.Connection:
    """打开数据库连接，配置好 pragma 后返回。

    调用方负责关闭连接；本模块的公开入口都用 ``with`` 管理生命周期。
    """
    ensure_supported_sqlite()
    path = Path(database_path)
    if path.parent and not path.parent.exists():
        path.parent.mkdir(parents=True, exist_ok=True)

    # isolation_level=None -> 自动提交关闭，由本模块显式控制事务边界。
    try:
        connection = sqlite3.connect(
            str(path), isolation_level=None, timeout=busy_timeout_ms / 1000
        )
    except sqlite3.Error as exc:
        raise StorageFailedError(
            f"打开 SQLite 连接失败：{path}；{_sqlite_error_details(exc)}"
        ) from exc
    try:
        # 具名读取，避免按位置索引列；位置依赖会在迁移改列顺序时静默错位。
        connection.row_factory = sqlite3.Row
        # 旧 v17 库允许把未解析线索写进关系表。递归 SQL 和新请求共用同一判定。
        connection.create_function(
            "is_unresolved_upstream_note", 1, is_unresolved_upstream_note, deterministic=True
        )
        _apply_connection_pragmas(connection, busy_timeout_ms=busy_timeout_ms)
    except sqlite3.Error as exc:
        # WAL 文件无法打开、锁竞争与坏文件都可能在配置阶段失败；不能笼统宣称库损坏。
        connection.close()
        raise StorageFailedError(
            f"配置 SQLite 连接失败：{path}；{_sqlite_error_details(exc)}"
        ) from exc
    except Exception:
        connection.close()
        raise
    return connection


@contextmanager
def transaction(connection: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """在显式写事务内执行。

    使用 ``BEGIN IMMEDIATE``：写锁在事务开始时获取，使并发写竞争尽早表现为
    可预期的等待或明确失败，而不是在提交时才发现冲突（实验 §2.5）。

    ``user_version``、DDL 与数据写入都参与同一事务，失败整体回滚
    （实验 §2.3）。

    底层 SQLite 错误统一转换为项目自己的存储错误：无法获取写锁（``database is
    locked``）、提交失败等都不得以原始 ``sqlite3`` 异常逃出入口，否则可预期的
    失败会绕过退出码契约（规范 §2、契约 §6）。
    """
    try:
        connection.execute("BEGIN IMMEDIATE")
    except sqlite3.Error as exc:
        raise StorageFailedError(f"could not begin a write transaction: {exc}") from exc

    try:
        yield connection
    except Exception:
        try:
            connection.execute("ROLLBACK")
        except sqlite3.Error:  # pragma: no cover - 回滚失败时保留原始异常
            # 回滚本身失败不应掩盖触发回滚的原始异常。
            pass
        raise
    else:
        try:
            connection.execute("COMMIT")
        except sqlite3.Error as exc:
            raise StorageFailedError(f"could not commit the write transaction: {exc}") from exc
