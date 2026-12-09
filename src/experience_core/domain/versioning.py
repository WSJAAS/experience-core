"""版本值对象。

``SchemaVersion`` 描述持久化结构版本，``Revision`` 描述资产内容修订号；
两者语义独立，不得用一个冒充另一个（docs/CODING_STANDARDS.md 第 3 节：按目标/实际版本
校验结构及历史连续性）。
具体 schema 取值由 S1-01.2 的版本化迁移确定，此处不预填。
"""

from __future__ import annotations

from dataclasses import dataclass

from experience_core.validation import require_positive_int


@dataclass(frozen=True, slots=True, order=True)
class Revision:
    """资产内容修订号；从 1 开始，只增不减。"""

    value: int

    def __post_init__(self) -> None:
        require_positive_int(self.value, field_name="revision")

    def next_revision(self) -> Revision:
        """返回下一个修订号；当前对象保持不变。"""
        return Revision(self.value + 1)


@dataclass(frozen=True, slots=True, order=True)
class SchemaVersion:
    """持久化结构版本号；从 1 开始。"""

    value: int

    def __post_init__(self) -> None:
        require_positive_int(self.value, field_name="schema_version")
