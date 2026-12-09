"""来源身份：文件快照与经历身份分离，以及必须保留项。

依据 [来源契约](../../docs/EXTENSION_CONTRACTS.md) §3：

> 聚合文件变化可能改变片段位置。S1-02 必须区分文件快照版本与可追溯条目身份，
> 身份不确定时显式留待裁定，**不能用全文哈希直接生成新的独立经历**。

由此确立两条互相独立的原则：

- **变化检测**用内容指纹（文件快照），它只说明「这份材料变了没有」。
- **身份判定**用可核对的来源标识与上游引用，它说明「这是不是同一次经历」。

两者不得互相代替。由此推出验收 [V01](../../docs/ACCEPTANCE_v0.3.md) 的两条要求：

- 同源同版本重复导入 → 复用同一身份（不是新建一个经历）。
- **不同经历同文** → 保留为不同经历（正文相同不构成同一经历的证据）。

「必须保留项」指原文中明确标记为重要/需记住的内容。标记的来源必须如实记录：
AI 派生材料里出现的标记是**转述**，不能冒充用户直接标记
（[S1-02 计划](../../docs/plans/S1_02_IMPORT.md) §4）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from experience_core.errors import InvalidInputError
from experience_core.validation import require_positive_int


class IdentityDecision(StrEnum):
    """对一份材料的身份判定结果。"""

    # 归入一个已存在的经历（同源同版本复用或可信上游关联）。
    LINK_EXISTING = "link_existing"
    # 建立新的经历。
    NEW_EXPERIENCE = "new_experience"
    # 身份不确定，留待人工裁定；不静默合并，也不静默新建。
    NEEDS_REVIEW = "needs_review"


class ExperienceRole(StrEnum):
    """材料在一次经历中扮演的角色。"""

    # 直接材料（用户自己写的正文或原始会话）。
    PRIMARY = "primary"
    # AI 派生总结。
    SUMMARY = "summary"
    # 派生材料，但未取得上游，无法确认归属。
    UNRESOLVED = "unresolved"


class MarkerOrigin(StrEnum):
    """必须保留项标记的来源；转述不得冒充用户直接标记。"""

    # 用户直接写下该标记。
    USER_DIRECT = "user_direct"
    # AI 派生材料中出现的标记——是转述，不是用户直接标记。
    AI_RELAYED = "ai_relayed"


@dataclass(frozen=True, slots=True)
class SnapshotVersion:
    """一份材料的**文件快照**版本：内容指纹 + 定位。

    这是变化检测的依据，**不是**经历身份。
    """

    locator: str
    content_fingerprint: str
    byte_size: int

    def __post_init__(self) -> None:
        if not self.locator.strip():
            raise InvalidInputError("snapshot locator must not be empty")
        if self.byte_size < 0:
            raise InvalidInputError("snapshot byte_size must not be negative")


@dataclass(frozen=True, slots=True)
class DeclaredIdentity:
    """材料中可核对的来源标识。

    ``identifier`` 来自材料自身（如 ``source: 会话-123``）；没有时为 ``None``。
    只有**可核对**的标识才能作为身份依据——文件名与正文哈希都不算。
    """

    identifier: str | None
    upstream_locators: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.identifier is not None and not self.identifier.strip():
            raise InvalidInputError("declared identifier must not be blank")


@dataclass(frozen=True, slots=True)
class EntryIdentity:
    """一次经历的身份；可由多份材料共同支持。"""

    experience_id: str
    role: ExperienceRole
    basis: str

    def __post_init__(self) -> None:
        if not self.experience_id.strip():
            raise InvalidInputError("experience_id must not be empty")
        if not self.basis.strip():
            raise InvalidInputError("identity basis must not be empty")


@dataclass(frozen=True, slots=True)
class MustKeepItem:
    """一条必须保留项：原文中的标记 + 它对应的源版本与字符偏移。

    ``char_offset`` 让下游能回到**确切位置**，而不是只拿到一段摘录
    （验收 V27：必须保留内容与原文定位可查）。
    """

    source_id: str
    source_version: int
    marker: str
    excerpt: str
    char_offset: int
    origin: MarkerOrigin

    def __post_init__(self) -> None:
        if not self.source_id.strip():
            raise InvalidInputError("must-keep source_id must not be empty")
        require_positive_int(self.source_version, field_name="source_version")
        if not self.marker.strip():
            raise InvalidInputError("must-keep marker must not be empty")
        if self.char_offset < 0:
            raise InvalidInputError("must-keep char_offset must not be negative")


# 明确标记为「需要保留」的说法。刻意保持短小可解释：这里只做**定位**，
# 不做语义判断，也不声称覆盖所有表达方式（验收 V27 只要求标记可查）。
#
# 用能覆盖常见说法的**核心词**：早先只列完整短语（「记住这个」「记住这一点」），
# 结果「请记住：项目使用 Python。」一条都识别不出。取核心词即可同时命中
# 「请记住」「要记住」「记住这个」等，且仍保持可解释。
_MUST_KEEP_MARKERS: Final[tuple[str, ...]] = (
    "重要",
    "记住",
    "必须保留",
    "务必保留",
    "不要忘记",
    "别忘记",
)
_EXCERPT_RADIUS: Final = 40


def find_marker_occurrences(text: str) -> tuple[tuple[str, int], ...]:
    """在文本中定位必须保留标记，返回 ``(marker, char_offset)`` 序列。

    与 :func:`find_must_keep_items` 共用同一套标记与「同一位置只记一条」的规则。
    候选组装（``domain.candidates``）只关心「长期信息还在不在」，不需要源身份；
    让它复用本函数而不是自己再写一份标记表，否则两处的判定会各自漂移：
    入库认得的必须保留项与候选校验保护的必须保留项必须始终是同一批。
    """
    pattern = re.compile("|".join(re.escape(marker) for marker in _MUST_KEEP_MARKERS))
    occurrences: list[tuple[str, int]] = []
    seen_offsets: set[int] = set()
    for match in pattern.finditer(text):
        start = match.start()
        if start in seen_offsets:
            continue
        seen_offsets.add(start)
        occurrences.append((match.group(0), start))
    return tuple(occurrences)


def find_must_keep_items(
    text: str,
    *,
    source_id: str,
    source_version: int,
    origin: MarkerOrigin,
) -> tuple[MustKeepItem, ...]:
    """在原文中定位必须保留标记，返回带字符偏移的条目。

    ``origin`` 由调用方按材料性质给出：直接材料用 ``USER_DIRECT``，AI 派生材料必须
    用 ``AI_RELAYED``——转述的用户偏好不冒充用户直接标记。

    同一位置命中多个标记时只记一条，避免同一处重复计入。
    """
    if not source_id.strip():
        raise InvalidInputError("source_id must not be empty")
    require_positive_int(source_version, field_name="source_version")

    items: list[MustKeepItem] = []
    for marker, start in find_marker_occurrences(text):
        excerpt = text[max(0, start - _EXCERPT_RADIUS) : start + len(marker) + _EXCERPT_RADIUS]
        items.append(
            MustKeepItem(
                source_id=source_id,
                source_version=source_version,
                marker=marker,
                excerpt=excerpt.strip(),
                char_offset=start,
                origin=origin,
            )
        )
    return tuple(items)


def role_for_derivation(*, is_ai_derived: bool, has_upstream: bool) -> ExperienceRole:
    """按材料性质决定它在经历中的角色。

    未取得上游的 AI 派生材料标为 ``UNRESOLVED``：它确实由某次经历派生，但我们
    **不知道**是哪一次，因此不能归入某个经历，也不伪造上游（验收 V02）。
    """
    if not is_ai_derived:
        return ExperienceRole.PRIMARY
    return ExperienceRole.SUMMARY if has_upstream else ExperienceRole.UNRESOLVED
