"""跨层复用的纯校验辅助。

只包含无副作用的收窄函数。这里不使用 ``assert``：优化运行会移除断言，
外部输入、配置与数据完整性校验必须走明确分支（docs/PYTHON_STYLE.md 第 4 节）。

``compute_fingerprint`` 也放在这里：它是纯计算，domain 与 adapters 都要用；
留在 adapters 会让 domain 反向依赖实现层（违反对应分层检查）。
"""

from __future__ import annotations

import hashlib

from experience_core.errors import InvalidInputError


def compute_fingerprint(payload: bytes) -> str:
    """计算内容指纹（sha256 十六进制）。

    指纹用于确定性去重与变化识别，**不**证明真实性，也不替代来源身份
    （Human_AI_Shared_Core_Codex_Handoff_v0.3.md §3：内容指纹用于确定性去重与变化识别，
    不证明真实性）。
    """
    return hashlib.sha256(payload).hexdigest()


def require_positive_int(value: object, *, field_name: str) -> int:
    """把外部值收窄为正整数。

    显式排除 ``bool``：Python 中 ``bool`` 是 ``int`` 的子类，类型检查会放行 ``True``，
    而它不能作为修订号或结构版本号。
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidInputError(f"{field_name} must be an integer")
    if value <= 0:
        raise InvalidInputError(f"{field_name} must be positive")
    return value
