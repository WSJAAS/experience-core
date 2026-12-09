"""导入相关的领域取值：清点分类、读取错误与来源身份线索。

依据 [来源契约](../../docs/EXTENSION_CONTRACTS.md) §3 与
[S1-02 计划](../../docs/plans/S1_02_IMPORT.md) §4：

- **清点分类互斥**：已导入可处理、受限、待确认、不支持、失败、尚未处理之和等于
  已清点条目总数。「新增/复用」是已导入结果的细分，不再次计入总量。
- **文件快照与经历身份分开**：路径用于定位、内容指纹用于变化检测，**两者都不单独
  证明同一经历**。身份不确定时显式留待裁定，不静默合并。
- **Codex 各层总结都是 AI 派生**：未取得上游会话时标明未解析，不伪造正式证据。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from experience_core.errors import InvalidInputError

# 单次读取的字节上限，防止把巨大文件读入内存。与原文存储上限保持一致口径。
DEFAULT_MAX_BYTES = 8 * 1024 * 1024


class SourceFormat(StrEnum):
    """已支持的来源格式；未列出的格式必须显式报告为不支持，不静默跳过。"""

    TEXT = "text"
    CODEX_MEMORY = "codex_memory"


class ScanOutcome(StrEnum):
    """清点分类；各分类互斥，合计等于已清点条目总数。"""

    # 已成功登记，可交下游处理。
    IMPORTED = "imported"
    # 疑似凭据等受限内容，只保留必要元信息。
    RESTRICTED = "restricted"
    # 身份或映射不确定，需人工裁定后才能处理。
    NEEDS_REVIEW = "needs_review"
    # 格式不受支持。
    UNSUPPORTED = "unsupported"
    # 读取失败（坏编码、不可读等）。
    FAILED = "failed"
    # 已清点但尚未处理。
    PENDING = "pending"


class ReadFailure(StrEnum):
    """读取失败的具体原因；坏编码与不可读必须分别报告。"""

    BAD_ENCODING = "bad_encoding"
    UNREADABLE = "unreadable"
    TOO_LARGE = "too_large"
    NOT_A_FILE = "not_a_file"
    SOURCE_CHANGED = "source_changed"
    UNRESOLVED_REFERENCE = "unresolved_reference"


class DerivationKind(StrEnum):
    """来源材料的派生层次。

    Codex 的 MEMORY、概览、raw_memories 与任务总结都是 **AI 派生**材料；
    原始对话本身才是直接材料。派生材料不增加独立证据
    （[验收标准](../../docs/ACCEPTANCE_v0.3.md) V02）。
    """

    # 直接材料（用户自己写的 Markdown/TXT，或原始会话）。
    DIRECT = "direct"
    # AI 派生总结（含各层汇总与任务总结）。
    AI_SUMMARY = "ai_summary"
    # 未取得上游的派生材料：标明未解析，不伪造上游。
    UNRESOLVED_DERIVATION = "unresolved_derivation"


class IdentityBasis(StrEnum):
    """身份判定依据；用于说明「凭什么认为是同一经历」。"""

    # 来源材料自带的稳定标识（如显式 source id）。
    DECLARED_ID = "declared_id"
    # 由共同上游引用推断。
    UPSTREAM_REFERENCE = "upstream_reference"
    # 仅路径/文件名（不足以证明同一经历）。
    PATH_ONLY = "path_only"
    # 无法判定。
    UNKNOWN = "unknown"


class IdentityKind(StrEnum):
    """可核对的来源身份类型；持久化在 ``source_identity`` 中。"""

    # 材料内显式声明的标识（如 ``source: 会话-123``）。
    DECLARED_ID = "declared_id"
    # 文件定位（路径）。仅用于「同路径是否同一份文件」的比对，不单独证明同一经历。
    LOCATOR = "locator"


class ImportBatchState(StrEnum):
    """一个导入批次的状态。

    ``running`` 不是错误状态：中断后它仍是 ``running``，由续跑接手。
    只有显式中止才标 ``aborted``；全部处理完才标 ``completed``。
    """

    RUNNING = "running"
    COMPLETED = "completed"
    ABORTED = "aborted"


@dataclass(frozen=True, slots=True)
class SourceSelection:
    """用户选定的读取范围。

    ``roots`` 是允许读取的目录；读取适配器不得越出该范围，也不得自动扩展到
    Codex 凭据、内部数据库或完整会话日志
    （[来源契约](../../docs/EXTENSION_CONTRACTS.md) §3）。
    """

    roots: tuple[str, ...]
    max_bytes: int = DEFAULT_MAX_BYTES

    def __post_init__(self) -> None:
        if not self.roots:
            raise InvalidInputError("selection must contain at least one root")
        for root in self.roots:
            if not root.strip():
                raise InvalidInputError("selection roots must not be blank")
        if isinstance(self.max_bytes, bool) or not isinstance(self.max_bytes, int):
            raise InvalidInputError("max_bytes must be an integer")
        if self.max_bytes <= 0:
            raise InvalidInputError("max_bytes must be positive")


@dataclass(frozen=True, slots=True)
class ScanCursor:
    """清点分页的继续标记：上一页最后一项的**稳定排序键**。

    刻意用排序键而不是下标：下标游标在翻页期间前序文件被删除时会让剩余项前移，
    从而**漏掉尚未处理的项**。键集游标只依赖项自身的顺序，与列表长度无关。
    """

    position: int = 0
    key: str = ""

    def __post_init__(self) -> None:
        if isinstance(self.position, bool) or not isinstance(self.position, int):
            raise InvalidInputError("cursor position must be an integer")
        if self.position < 0:
            raise InvalidInputError("cursor position must not be negative")


@dataclass(frozen=True, slots=True)
class SourceItem:
    """一项已清点的来源条目。

    ``snapshot_fingerprint`` 描述**文件快照**（用于变化检测），不是经历身份；
    ``identity`` 是经历身份的判定结果，两者不得互相替代。
    """

    locator: str
    display_name: str
    source_format: SourceFormat
    derivation: DerivationKind
    identity_basis: IdentityBasis
    snapshot_fingerprint: str
    byte_size: int
    modified_at: str
    # 来源材料中可核对的上游引用；未取得时为空元组。
    upstream_references: tuple[str, ...] = ()
    # 身份不确定时需要人工裁定的原因；为空表示无待裁定项。
    review_reason: str | None = None
    # 读取失败原因；非空表示该项未能读取。
    failure: ReadFailure | None = None

    def __post_init__(self) -> None:
        if not self.locator.strip():
            raise InvalidInputError("locator must not be empty")
        if not self.display_name.strip():
            raise InvalidInputError("display_name must not be empty")
        if self.byte_size < 0:
            raise InvalidInputError("byte_size must not be negative")
        if self.failure is not None and self.review_reason is not None:
            # 失败项与待裁定项是不同分类，不应同时成立，否则对账会重复计数。
            raise InvalidInputError("an item cannot be both failed and awaiting review")


@dataclass(frozen=True, slots=True)
class ScanPage:
    """一页清点结果；``next_cursor`` 为 ``None`` 表示已到末页。

    ``unsupported`` 列出范围内**存在但格式不受支持**的文件：契约要求不因未知格式
    静默跳过，因此它们必须可见，否则「清点总数」与目录内文件数对不上而无从察觉。
    """

    items: tuple[SourceItem, ...]
    next_cursor: ScanCursor | None
    unsupported: tuple[str, ...] = ()


def classify(item: SourceItem) -> ScanOutcome:
    """判定单项的清点分类。

    分类互斥：失败优先于待裁定，待裁定优先于其余；调用方据此对账，不重复计数。
    """
    if item.failure is not None:
        return ScanOutcome.FAILED
    if item.review_reason is not None:
        return ScanOutcome.NEEDS_REVIEW
    return ScanOutcome.PENDING
