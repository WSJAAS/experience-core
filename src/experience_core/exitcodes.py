"""进程退出码与错误码映射的唯一定义处。

``cli`` 与 ``cli_knowledge`` 两个入口必须对同一个失败给出**同一个退出码**，否则
调用方（DSH、Codex 或脚本）无法用一套判断处理两个入口的结果。因此这些取值只在
本模块维护，两个入口都从这里导入。

取值本身沿用已有约定（docs/EXTENSION_CONTRACTS.md 第 6 节、docs/CODING_STANDARDS.md
第 5 节）：输入/配置错误与存储故障必须分开，否则调用方无法区分「改参数即可」和
「数据目录需要人工检查」。
"""

from __future__ import annotations

from typing import Final

from experience_core.errors import ErrorCode

# 成功。
EXIT_OK: Final = 0
# 输入或配置错误：调用方修正参数即可重试。
EXIT_INVALID_INPUT: Final = 2
# 存储/审计等运行期故障：不是改参数能解决的，需人工检查数据目录。
EXIT_STORAGE_FAILED: Final = 3
# 权限不足：需要以具备相应能力的入口重试。
EXIT_PERMISSION_DENIED: Final = 4
# 版本或幂等冲突：需先读取当前状态再明确重提。
EXIT_CONFLICT: Final = 5

# 错误码到退出码的映射；未列出的按输入错误处理。
EXIT_CODES: Final = {
    ErrorCode.INVALID_INPUT: EXIT_INVALID_INPUT,
    ErrorCode.STORAGE_FAILED: EXIT_STORAGE_FAILED,
    ErrorCode.AUDIT_FAILED: EXIT_STORAGE_FAILED,
    ErrorCode.PERMISSION_DENIED: EXIT_PERMISSION_DENIED,
    ErrorCode.SOURCE_RESTRICTED: EXIT_PERMISSION_DENIED,
    ErrorCode.REVISION_CONFLICT: EXIT_CONFLICT,
    ErrorCode.SOURCE_CHANGED: EXIT_CONFLICT,
    ErrorCode.IDEMPOTENCY_CONFLICT: EXIT_CONFLICT,
}
