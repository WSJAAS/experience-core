"""共享知识条目的领域概念：分区、状态、裁定与体积预算。

这些类型表达不变量，不接触数据库、网络或模型（docs/CODING_STANDARDS.md 第 2 节）。

- **分区是显式字段**，与 ``AssetKind`` 的 knowledge／skill 维度独立；标签只辅助查找，
  不能代替分区（任务书 §节点二「简介与分区」）。
- **体积预算集中在这里**，使「索引不夹带全文」「简介有界」「正文读取有上限」成为
  可测试的单一来源，而不是散落在 CLI 与仓储里的字面量。
- **是否需要审核由规则推导**，不接受载荷自报：忠实且无冲突的新知识可直接入库，
  新推断、更正（冲突）与技能变更一律待审（AGENTS.md「始终保留」）。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from experience_core.domain.catalog import normalize_tags
from experience_core.domain.storage import EvidenceRole
from experience_core.errors import InvalidInputError

# 稳定 ID 的格式：小写字母数字与连字符。不含分隔符，因此可安全编入续查令牌。
_ASSET_ID_MAX_LENGTH: Final = 64
_TITLE_MAX_LENGTH: Final = 200
_SUMMARY_MAX_LENGTH: Final = 500
# 续查令牌用 '|' 分隔两个字段，取值本身不得含它。
_CURSOR_SEPARATOR: Final = "|"

# 对外契约版本：调用方据此判断字段兼容性（docs/EXTENSION_CONTRACTS.md 第 2 节）。
# 定义在 domain，使应用层与 CLI 共用同一个取值，而不是各自写一个字面量。
CONTRACT_VERSION: Final = 2

# 体积预算（字节）。索引只带元信息与短摘要；正文另按 ID／修订读取。
INDEX_DEFAULT_LIMIT: Final = 5
INDEX_MAX_LIMIT: Final = 50
INDEX_MAX_BYTES: Final = 8192
BODY_MAX_BYTES: Final = 262144
# 简介是有界的个人背景；预算独立于索引，按用户决定采用 8 KiB。
PROFILE_MAX_ITEMS: Final = 12
PROFILE_MAX_BYTES: Final = 8192
# 提交时用于查重比对而回显的候选数量上限。
DEDUP_CANDIDATE_LIMIT: Final = 5


class KnowledgePartition(StrEnum):
    """知识条目的分区；个人背景与通用知识分开检索，不共用一份默认结果。"""

    PERSONAL = "personal"
    GENERAL = "general"


class KnowledgeState(StrEnum):
    """条目的生命周期状态；停用后简介与检索都不再引用，但历史与正文仍可回查。"""

    ACTIVE = "active"
    RETIRED = "retired"


class KnowledgeOrigin(StrEnum):
    """一次提交的来源性质，决定它能否直接入库还是必须待审。

    ``FAITHFUL`` 指对已授权材料的忠实转述且与现有正式内容不冲突；
    ``CORRECTION`` 指对既有条目的更正（天然构成冲突修订）；
    ``INFERENCE`` 指模型的新推断。
    """

    FAITHFUL = "faithful"
    CORRECTION = "correction"
    INFERENCE = "inference"


class ReviewDecision(StrEnum):
    """人工对某个待审修订的裁定结果。"""

    APPROVED = "approved"
    REJECTED = "rejected"


@dataclass(frozen=True, slots=True)
class ReviewDecisionRecordInput:
    """「审核批准」与正式修订**同一事务**提交所需的裁定载荷。

    批准在业务上是一次动作，但在数据上产生两样东西：一个新的正式修订（成为
    ``current``）和一条裁定留痕。两者必须同生共死——若分两次事务，中断会留下
    「修订已发布、裁定无留痕」的状态，而且被裁定的那个待审修订会因为不再是最大
    修订而从待审列表消失，既不能批准也不能驳回，重试又因幂等而永不补齐。

    本类型是那条留痕的输入：``reviewed_revision`` 是被裁定的**待审**修订号（不是
    新产生的正式修订号），``audit_action`` 是它要在审计里留下的事件名。
    """

    reviewed_revision: int
    decision: ReviewDecision
    reason: str
    subject_id: str
    audit_action: str

    def __post_init__(self) -> None:
        if self.reviewed_revision <= 0:
            raise InvalidInputError("reviewed_revision 必须是正整数。")
        if not self.reason.strip():
            raise InvalidInputError("裁定必须给出依据。")
        if not self.subject_id.strip():
            raise InvalidInputError("subject_id 不能为空。")
        if not self.audit_action.strip():
            raise InvalidInputError("audit_action 不能为空。")


@dataclass(frozen=True, slots=True)
class EvidenceRoleRecordInput:
    """一条来源在某次修订里的证据角色（写入输入）。

    取值范围与校验集中在 ``domain.storage.EvidenceRole``：角色决定这条来源能否算作
    独立证据，不能由调用方用自由文本自报（验收 V02）。
    ``note`` 可选，用于记录「这份总结派生自哪次上游」等当时已知的说明。
    """

    source_id: str
    source_version: int
    role: EvidenceRole
    note: str | None = None

    def __post_init__(self) -> None:
        if not self.source_id.strip():
            raise InvalidInputError("证据角色的 source_id 不能为空。")
        if isinstance(self.source_version, bool) or not isinstance(self.source_version, int):
            raise InvalidInputError("证据角色的 source_version 必须是整数。")
        if self.source_version <= 0:
            raise InvalidInputError("证据角色的 source_version 必须是正整数。")
        if self.note is not None and not self.note.strip():
            # 「未提供」与「提供了空串」必须可区分：空串会变成一条没有内容的说明。
            raise InvalidInputError("证据角色的 note 不能为空串；未提供时省略该参数。")


def requires_review(
    *,
    origin: KnowledgeOrigin,
    supersedes_revision: int | None,
    has_content_revision: bool = False,
) -> bool:
    """判断一次提交是否必须待审。

    **这是规则而不是请求**：调用方即使持有 ``REVIEW`` 能力、即使显式要求直接发布，
    只要来源是新推断、更正或附带了被替代修订，就必须待审。这样「候选载荷不能自授
    审核能力」由实现保证，而不是靠调用方自律。
    """
    if supersedes_revision is not None or has_content_revision:
        return True
    return origin is not KnowledgeOrigin.FAITHFUL


def require_asset_id(value: object, *, field_name: str = "asset_id") -> str:
    """把外部值收窄为合法条目 ID。

    限制字符集不只是风格问题：续查令牌把 ``created_at`` 与 ``asset_id`` 用 '|' 连接，
    若 ID 允许该字符，令牌就会产生歧义而无法稳定还原。
    """
    if not isinstance(value, str):
        raise InvalidInputError(f"{field_name} must be a string")
    candidate = value.strip()
    if not candidate:
        raise InvalidInputError(f"{field_name} must not be empty")
    if len(candidate) > _ASSET_ID_MAX_LENGTH:
        raise InvalidInputError(f"{field_name} must be at most {_ASSET_ID_MAX_LENGTH} characters")
    if not candidate[0].isalnum() or not candidate[0].isascii():
        raise InvalidInputError(f"{field_name} must start with an ASCII letter or digit")
    if not all(char.isascii() and (char.isalnum() or char == "-") for char in candidate):
        raise InvalidInputError(f"{field_name} may contain only ASCII letters, digits and hyphen")
    if candidate.endswith("-"):
        raise InvalidInputError(f"{field_name} must not end with a hyphen")
    if _CURSOR_SEPARATOR in candidate:
        raise InvalidInputError(f"{field_name} must not contain {_CURSOR_SEPARATOR!r}")
    return candidate


def truncate_text(text: str, *, max_bytes: int) -> tuple[str, bool]:
    """按字节上限截断文本，并返回是否发生了截断。

    按 UTF-8 字节而不是字符计上限，因为预算约束的是进入模型的传输体积；
    截断后回退到最后一个完整字符边界，避免产出非法字节或半个汉字
    （docs/PYTHON_STYLE.md 第 5 节：不用 ``errors="ignore"`` 静默丢内容）。
    """
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text, False
    cut = encoded[:max_bytes]
    while cut:
        try:
            return cut.decode("utf-8"), True
        except UnicodeDecodeError:
            cut = cut[:-1]
    return "", True


@dataclass(frozen=True, slots=True)
class KnowledgeMetadata:
    """知识修订的展示元信息：标题、短摘要与标签。

    摘要属于**这次修订的内容**而不是条目的固定字段：更正后摘要随之更新，
    因此它随修订一起接受审核，不会出现「正文已换、摘要还是旧的」。
    """

    title: str
    summary: str
    tags: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        title = self.title.strip()
        if not title or len(title) > _TITLE_MAX_LENGTH:
            raise InvalidInputError(f"标题须为 1—{_TITLE_MAX_LENGTH} 字。")
        summary = self.summary.strip()
        if not summary or len(summary) > _SUMMARY_MAX_LENGTH:
            raise InvalidInputError(f"摘要须为 1—{_SUMMARY_MAX_LENGTH} 字。")
        object.__setattr__(self, "title", title)
        object.__setattr__(self, "summary", summary)
        object.__setattr__(self, "tags", normalize_tags(self.tags))


@dataclass(frozen=True, slots=True)
class KnowledgeIndexCursor:
    """索引续查令牌。

    排序键是 ``(created_at DESC, asset_id ASC)``，令牌携带上一页最后一条的这两个值，
    因此续查是键集分页：并发新增不会像 OFFSET 那样造成漏读或重复
    （docs/EXTENSION_CONTRACTS.md 第 2 节：集合读取必须有稳定排序和继续标记）。
    """

    created_at: str
    asset_id: str

    def __post_init__(self) -> None:
        for name, value in (("created_at", self.created_at), ("asset_id", self.asset_id)):
            if not value.strip():
                raise InvalidInputError(f"cursor {name} must not be empty")
            if _CURSOR_SEPARATOR in value:
                raise InvalidInputError(f"cursor {name} must not contain {_CURSOR_SEPARATOR!r}")

    def to_token(self) -> str:
        """编码为单行令牌，便于在 CLI 参数与 JSON 字段里传递。"""
        return f"{self.created_at}{_CURSOR_SEPARATOR}{self.asset_id}"

    @classmethod
    def from_token(cls, token: str) -> KnowledgeIndexCursor:
        """从令牌还原；格式非法时明确报错，不静默退回首页。"""
        if not isinstance(token, str) or _CURSOR_SEPARATOR not in token:
            raise InvalidInputError("续查令牌格式非法。")
        created_at, _, asset_id = token.partition(_CURSOR_SEPARATOR)
        if not created_at.strip() or not asset_id.strip():
            raise InvalidInputError("续查令牌格式非法。")
        return cls(created_at=created_at, asset_id=asset_id)


def resolve_index_limit(requested: int | None) -> int:
    """把请求的条数收窄到允许区间；省略时用默认 5 条。

    超出上限不静默截断为上限值而不告知：那会让调用方以为拿到了全部结果。
    这里改为明确报错，要求调用方自己缩小范围（docs/EXTENSION_CONTRACTS.md 第 2 节）。
    """
    if requested is None:
        return INDEX_DEFAULT_LIMIT
    if isinstance(requested, bool) or not isinstance(requested, int):
        raise InvalidInputError("limit must be an integer")
    if requested <= 0:
        raise InvalidInputError("limit must be positive")
    if requested > INDEX_MAX_LIMIT:
        raise InvalidInputError(f"limit must be at most {INDEX_MAX_LIMIT}")
    return requested
