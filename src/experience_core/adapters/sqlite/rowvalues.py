"""sqlite3.Row 的取值收窄辅助。

这些函数原先私有定义在 ``repository.py``；共享知识仓储也要用同一套收窄规则，
因此移到本模块作为唯一定义处，``repository.py`` 以原名导入保持调用点不变。

规则：列缺失说明 schema 与代码不一致，属存储故障而不是输入错误，必须直接报错——
静默返回 ``None`` 会让「表被改动」表现为「该字段本来就为空」
（docs/CODING_STANDARDS.md 第 2 节：不一致明确报错，不做猜测性修复）。
``bool`` 是 ``int`` 的子类，因此整数收窄显式排除它（docs/PYTHON_STYLE.md 第 3 节）。
"""

from __future__ import annotations

import sqlite3

from experience_core.errors import StorageFailedError


def row_value(row: sqlite3.Row, column: str) -> object:
    """按列名取值；列缺失直接报错。"""
    try:
        return row[column]
    except IndexError as exc:  # sqlite3.Row 对未知列抛 IndexError
        raise StorageFailedError(f"query result is missing expected column: {column}") from exc


def require_str(row: sqlite3.Row, column: str) -> str:
    value = row_value(row, column)
    if not isinstance(value, str):
        raise StorageFailedError(f"column {column} is not TEXT")
    return value


def optional_str(row: sqlite3.Row, column: str) -> str | None:
    value = row_value(row, column)
    if value is None:
        return None
    if not isinstance(value, str):
        raise StorageFailedError(f"column {column} is not TEXT")
    return value


def require_int(row: sqlite3.Row, column: str) -> int:
    value = row_value(row, column)
    if isinstance(value, bool) or not isinstance(value, int):
        raise StorageFailedError(f"column {column} is not INTEGER")
    return value


def optional_int(row: sqlite3.Row, column: str) -> int | None:
    value = row_value(row, column)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise StorageFailedError(f"column {column} is not INTEGER")
    return value


def require_bool(row: sqlite3.Row, column: str) -> bool:
    value = require_int(row, column)
    if value not in (0, 1):
        raise StorageFailedError(f"column {column} must be 0 or 1")
    return value == 1
