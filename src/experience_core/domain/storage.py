"""存储相关的领域取值、约束与状态。

这些枚举同时用于持久层的 ``CHECK`` 约束，使数据库自身拒绝非法取值，而不是只靠
应用层约定（docs/CODING_STANDARDS.md 第 2 节：外部输入需运行时校验）。
"""

from __future__ import annotations

from enum import StrEnum
from typing import Final

from experience_core.errors import InvalidInputError

# 内容指纹固定为 sha256 的十六进制表示长度。
FINGERPRINT_LENGTH: Final = 64
_HEX_DIGITS: Final = frozenset("0123456789abcdef")


class AssetKind(StrEnum):
    """正式资产的种类；短技巧仍属知识（见 CONTEXT.md 的 Skill 定义）。"""

    KNOWLEDGE = "knowledge"
    SKILL = "skill"


class Sensitivity(StrEnum):
    """源材料的敏感状态；受限材料不进入普通处理。"""

    NORMAL = "normal"
    RESTRICTED = "restricted"


class PublishedState(StrEnum):
    """发布状态；与验证状态独立（CONTEXT.md「正式资产」）。"""

    PUBLISHED = "published"
    PENDING_REVIEW = "pending_review"


class VerificationState(StrEnum):
    """验证状态；未验证标记不因反复引用而消失。"""

    UNVERIFIED = "unverified"
    VERIFIED = "verified"


class SourceState(StrEnum):
    """来源版本的有效性状态。

    来源被更正、撤回或定位不可解析时置 ``invalidated``：**历史定位与原文一律保留**
    （回查仍要能回到当时的依据），但依赖它的知识不再作为**当前有效依据**被自动引用
    （验收 V08、V11）。缺省没有记录即视为 ``ACTIVE``，因此只有真正失效过的来源才占一行。
    """

    ACTIVE = "active"
    INVALIDATED = "invalidated"


class EvidenceRole(StrEnum):
    """一条来源在一次知识修订里的**证据角色**。

    区分角色是「不虚增独立证据」的实现落点（验收 V02）：``SUMMARY`` 与 ``UNRESOLVED``
    都是 AI 派生材料，只有回到共同的上游根才可能构成独立证据；``SELF_ARCHIVE`` 是这条
    知识**自身的正文存档**（提交时按内容寻址落盘的那一份），它印证「我们收到了这段
    文本」，**不能**冒充未取得的原始对话，也不能算作独立验证证据。
    """

    # 本条知识正文自身的存档；证明「收到过这段文本」，不是独立证据。
    SELF_ARCHIVE = "self_archive"
    # 直接材料（用户自己写的正文或原始会话）。
    PRIMARY = "primary"
    # AI 派生总结；须回到上游根才可能构成独立证据。
    SUMMARY = "summary"
    # AI 派生但未取得上游，无法确认归属；保留标记，不并入某个经历。
    UNRESOLVED = "unresolved"
    # 其他支持材料。
    SUPPORTING = "supporting"


class AssertionBasis(StrEnum):
    """一条修订的**陈述主体**：这句话是谁主张的，验证到了哪一步。

    与 ``statement_type``（说的是事实还是决定）和 ``verification_state``（有没有验证）
    都不同：它回答「谁在说」。检索结果据此区分用户决定、作者声明、AI 推断、修复方
    自测与独立验证，避免把「修复方自测通过」表述成「独立验收通过」（验收 V07、V15）。

    ``UNKNOWN`` 是**历史记录的诚实缺省**：本字段引入之前写入的修订没有记录过主张方，
    补一个具体取值就等于伪造当时没有的信息（docs/PYTHON_STYLE.md 第 3 节：未知保持未知）。
    """

    UNKNOWN = "unknown"
    # 用户本人直接作出或声明的决定、偏好。
    USER_DIRECT = "user_direct"
    # 材料作者／文档的声明。
    AUTHOR = "author"
    # AI 提取或推断产生的结论。
    AI_INFERENCE = "ai_inference"
    # 修复方自测；只证明「在自测范围内通过」，不构成独立验收。
    FIXER_SELFTEST = "fixer_selftest"
    # 独立验证结论。只有它才可能把修订标为 verified。
    INDEPENDENT = "independent"


class CandidateChangeKind(StrEnum):
    """候选相对正式全文的一条差异类型。"""

    ADDED = "added"
    MODIFIED = "modified"
    REMOVED = "removed"
    # 被显式判定为必须继续保留的长期信息；单独留痕以便核对「漏项」是否复现。
    RETAINED = "retained"


class BranchState(StrEnum):
    """分支状态；保留分支不等于批准（规范 §3、CONTEXT.md「分支」）。"""

    OPEN = "open"
    APPROVED = "approved"
    REJECTED = "rejected"
    RETAINED = "retained"


class SubjectKind(StrEnum):
    """审计事件的主体类型，用于把事件关联回具体对象。"""

    SOURCE = "source"
    ASSET = "asset"
    REVISION = "revision"
    BRANCH = "branch"


class StatementType(StrEnum):
    """知识陈述的类型；区分事实、想法、决定与偏好。

    重要性或类型不表示真实性已获验证（CONTEXT.md「必须保留项」）。
    """

    FACT = "fact"
    IDEA = "idea"
    DECISION = "decision"
    PREFERENCE = "preference"


def require_content_fingerprint(value: object, *, field_name: str = "content_fingerprint") -> str:
    """校验内容指纹为非空的小写十六进制 sha256。

    指纹用于确定性去重与变化识别，不证明真实性
    （Human_AI_Shared_Core_Codex_Handoff_v0.3.md §3）。
    """
    if not isinstance(value, str):
        raise InvalidInputError(f"{field_name} must be a string")
    if len(value) != FINGERPRINT_LENGTH:
        raise InvalidInputError(f"{field_name} must be {FINGERPRINT_LENGTH} characters")
    if not set(value) <= _HEX_DIGITS:
        raise InvalidInputError(f"{field_name} must be lowercase hexadecimal")
    return value
