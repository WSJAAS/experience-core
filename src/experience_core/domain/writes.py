"""写入闭环的领域概念：可信上下文、幂等键与规范化载荷指纹。

这些类型表达不变量，不接触数据库或网络：

- **可信上下文**：主体、许可范围与请求追踪 ID 由入口绑定，业务载荷中的角色
  不能覆盖它（docs/EXTENSION_CONTRACTS.md 第 2 节）。
- **幂等键**：按（主体、操作、范围）识别。同键同载荷复用既有结果；同键异载荷
  明确冲突。追踪 ID 与传输时间**不**参与业务语义，因此不进入指纹。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Final

from experience_core.errors import InvalidInputError, PermissionDeniedError
from experience_core.validation import require_positive_int

# 规范化载荷指纹固定为 sha256 十六进制表示，与内容指纹同长度但语义不同：
# 前者描述「一次请求的业务语义」，后者描述「一段内容的字节」。
REQUEST_FINGERPRINT_LENGTH: Final = 64


class WriteStatus(StrEnum):
    """一次写命令的结果状态。

    ``APPLIED`` 与 ``REUSED`` 都表示最终状态一致，但调用方需要区分「本次真的写入」
    与「复用幂等结果」，因此不合并成一个值。
    """

    APPLIED = "applied"
    REUSED = "reused"


class Capability(StrEnum):
    """调用上下文可持有的能力。

    首版只有本机用户，但能力仍由入口绑定而不是由载荷自报——这样「查看」与
    「审核」可以在同一进程内互相隔离，Worker 也不会自动继承审核能力。
    """

    # 读取正式内容（不含待审正文）。
    READ = "read"
    # 写入来源与资产。
    WRITE = "write"
    # 审核并裁定提案。首版写入闭环尚不发布，但能力先在此登记以便消费方区分。
    REVIEW = "review"
    # 按已批准规则把**忠实且无冲突**的知识自动入库。
    #
    # 它与 REVIEW 刻意分开：`INGEST` 只能让符合规则的内容直接生效，**不能**裁定
    # 任何待审候选。因此持有 ingest 的提交路径即使遇到规则判定失误，也无法批准一条
    # 待审修订——「候选载荷不能自授审核能力」由此成为能力边界，而不是调用方纪律
    # （AGENTS.md「始终保留」、任务书 §节点二「自动积累」）。
    INGEST = "ingest"


@dataclass(frozen=True, slots=True)
class WriteContext:
    """一次写操作的受信上下文。

    ``subject_id`` 是主体标识；``capabilities`` 是该入口实际授予的能力集合。
    ``trace_id`` 只用于日志关联，不参与幂等判定。
    """

    subject_id: str
    capabilities: frozenset[Capability]
    trace_id: str

    def __post_init__(self) -> None:
        if not self.subject_id.strip():
            raise InvalidInputError("subject_id must not be empty")
        if not self.trace_id.strip():
            raise InvalidInputError("trace_id must not be empty")

    def require(self, capability: Capability) -> None:
        """确认该上下文持有指定能力；缺失时抛权限错误。

        权限失败与输入错误必须区分：调用方据此决定「补充权限」还是「修正请求」
        （docs/EXTENSION_CONTRACTS.md 第 6 节）。
        """
        if capability not in self.capabilities:
            raise PermissionDeniedError(
                f"context lacks the required capability: {capability.value}"
            )

    def has(self, capability: Capability) -> bool:
        """判断是否持有某项能力（用于展示与分支判断，不做隐式授权）。"""
        return capability in self.capabilities


@dataclass(frozen=True, slots=True)
class IdempotencyKey:
    """写命令的幂等键：主体、操作与请求范围。"""

    subject_id: str
    action: str
    scope: str

    def __post_init__(self) -> None:
        for name, value in (
            ("subject_id", self.subject_id),
            ("action", self.action),
            ("scope", self.scope),
        ):
            if not value.strip():
                raise InvalidInputError(f"{name} must not be empty")
            if value != value.strip():
                raise InvalidInputError(f"{name} must not have surrounding whitespace")


@dataclass(frozen=True, slots=True)
class WritePayload:
    """一次写命令的业务载荷，用于计算规范化指纹。

    这里只放**决定业务语义**的字段。追踪 ID、传输时间、客户端版本等不影响结果的
    信息不得加入，否则同一逻辑请求换个 trace 就会被判成异载荷
    （docs/EXTENSION_CONTRACTS.md 第 2 节）。
    """

    target_kind: str
    target_id: str
    expected_revision: int | None
    # 字段值允许为 None，表示「未提供」。这是**结构化**的区分：JSON 的 null 与
    # 任何字符串（包括含 NUL 的字符串）都不同，因此不需要哨兵值，也就不存在
    # 「调用方恰好传入哨兵字面量」而与本意碰撞的可能。
    fields: tuple[tuple[str, str | None], ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        if not self.target_kind.strip():
            raise InvalidInputError("target_kind must not be empty")
        if not self.target_id.strip():
            raise InvalidInputError("target_id must not be empty")
        if self.expected_revision is not None:
            require_positive_int(self.expected_revision, field_name="expected_revision")
        seen: set[str] = set()
        for name, _ in self.fields:
            if not name.strip():
                raise InvalidInputError("payload field names must not be empty")
            if name in seen:
                # 重复字段会让「规范化」失去确定性，必须拒绝而不是取其一。
                raise InvalidInputError(f"payload contains a duplicate field: {name}")
            seen.add(name)

    def canonical_form(self) -> str:
        """规范的字符串表示：字段按名称排序，使用稳定 JSON 分隔符。

        排序使指纹与调用方传入字段的顺序无关；同一逻辑载荷必须得到同一指纹。
        ``None`` 编码为 JSON ``null``，与任何字符串值（含含 NUL 者）都不同。
        """
        ordered = sorted(self.fields)
        return json.dumps(
            {
                "target_kind": self.target_kind,
                "target_id": self.target_id,
                "expected_revision": self.expected_revision,
                "fields": ordered,
            },
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )

    def fingerprint(self) -> str:
        """计算规范化业务载荷的指纹。"""
        return hashlib.sha256(self.canonical_form().encode("utf-8")).hexdigest()
