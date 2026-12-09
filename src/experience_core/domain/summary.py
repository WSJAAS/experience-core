"""项目决定与未决问题的确定性摘录，不推断资料中未明确表达的结论。"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from experience_core.domain.evidence import MAX_CITATIONS, EvidenceCitationInput
from experience_core.domain.knowledge import BODY_MAX_BYTES, KnowledgeState, require_asset_id
from experience_core.domain.storage import (
    AssertionBasis,
    PublishedState,
    VerificationState,
    require_content_fingerprint,
)
from experience_core.errors import InvalidInputError

EXTRACTOR_VERSION: Final = "project-excerpts-v1"
SUMMARY_CONFIGURE_ACTION: Final = "knowledge.summary.configure"
SUMMARY_REFRESH_ACTION: Final = "knowledge.summary.refresh"
SUMMARY_MAX_INPUTS: Final = 32
SUMMARY_INPUT_MAX_BYTES: Final = 2 * 1024 * 1024


class SummaryInputRole(StrEnum):
    PROJECT_BOOK = "project_book"
    TASK_PLAN = "task_plan"
    VERIFICATION = "verification"


@dataclass(frozen=True, slots=True)
class SummaryScopeInput:
    asset_id: str
    role: SummaryInputRole

    def __post_init__(self) -> None:
        require_asset_id(self.asset_id)
        if not isinstance(self.role, SummaryInputRole):
            raise InvalidInputError("摘要资料角色必须是 project_book/task_plan/verification。")

    def to_json(self) -> dict[str, object]:
        return {"asset_id": self.asset_id, "role": self.role.value}


@dataclass(frozen=True, slots=True)
class SummaryDefinitionInput:
    question: str
    scope: tuple[SummaryScopeInput, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.question, str) or not self.question.strip():
            raise InvalidInputError("摘要问题不能为空。")
        if len(self.question) > 500:
            raise InvalidInputError("摘要问题最多 500 个字符。")
        if not isinstance(self.scope, tuple) or not 1 <= len(self.scope) <= SUMMARY_MAX_INPUTS:
            raise InvalidInputError(f"摘要范围须有 1—{SUMMARY_MAX_INPUTS} 个正式知识资产。")
        if not all(isinstance(item, SummaryScopeInput) for item in self.scope):
            raise InvalidInputError("摘要范围项目不合法。")
        if len({item.asset_id for item in self.scope}) != len(self.scope):
            raise InvalidInputError("同一正式资产不能在摘要范围中重复登记。")

    def to_json(self) -> dict[str, object]:
        return {"question": self.question, "scope": [item.to_json() for item in self.scope]}


def parse_summary_definition_payload(payload: object) -> SummaryDefinitionInput:
    if not isinstance(payload, dict) or set(payload) != {"question", "scope"}:
        raise InvalidInputError("摘要定义只能包含 question 和 scope。")
    question = payload["question"]
    scope = payload["scope"]
    if not isinstance(question, str) or not isinstance(scope, list):
        raise InvalidInputError("question 须为文本，scope 须为数组。")
    items: list[SummaryScopeInput] = []
    for item in scope:
        if not isinstance(item, dict) or set(item) != {"asset_id", "role"}:
            raise InvalidInputError("每项摘要范围只能包含 asset_id 和 role。")
        asset_id, role = item["asset_id"], item["role"]
        if not isinstance(asset_id, str) or not isinstance(role, str):
            raise InvalidInputError("asset_id 和 role 须为文本。")
        try:
            input_role = SummaryInputRole(role)
        except ValueError as exc:
            raise InvalidInputError("未知摘要资料角色。") from exc
        items.append(SummaryScopeInput(asset_id, input_role))
    return SummaryDefinitionInput(question, tuple(sorted(items, key=lambda item: item.asset_id)))


@dataclass(frozen=True, slots=True)
class SummaryInputProgress:
    asset_id: str
    revision: int
    role: SummaryInputRole
    entry_state: KnowledgeState
    evidence_valid: bool
    data_sequence: int
    source_signature: str
    used_in_body: bool = False

    def __post_init__(self) -> None:
        require_asset_id(self.asset_id)
        if not isinstance(self.role, SummaryInputRole) or not isinstance(
            self.entry_state, KnowledgeState
        ):
            raise InvalidInputError("摘要处理记录的资料角色或状态不合法。")
        if (
            isinstance(self.revision, bool)
            or not isinstance(self.revision, int)
            or self.revision <= 0
        ):
            raise InvalidInputError("摘要依据修订必须是正整数。")
        if (
            isinstance(self.data_sequence, bool)
            or not isinstance(self.data_sequence, int)
            or self.data_sequence < 0
        ):
            raise InvalidInputError("摘要数据进度必须是非负整数。")
        if not isinstance(self.evidence_valid, bool) or not isinstance(self.used_in_body, bool):
            raise InvalidInputError("摘要依据有效性与使用标记须为布尔值。")
        require_content_fingerprint(self.source_signature, field_name="source_signature")

    def to_json(self) -> dict[str, object]:
        return {
            "asset_id": self.asset_id,
            "revision": self.revision,
            "role": self.role.value,
            "entry_state": self.entry_state.value,
            "evidence_valid": self.evidence_valid,
            "data_sequence": self.data_sequence,
            "source_signature": self.source_signature,
            "used_in_body": self.used_in_body,
        }

    def comparison_json(self) -> dict[str, object]:
        result = self.to_json()
        result.pop("used_in_body")
        return result


@dataclass(frozen=True, slots=True)
class SummaryMaterial:
    progress: SummaryInputProgress
    body: str
    title: str
    published_state: PublishedState
    verification_state: VerificationState
    assertion_basis: AssertionBasis
    verification_scope: str | None
    source_id: str
    source_version: int
    source_offset: int


@dataclass(frozen=True, slots=True)
class SummaryExtraction:
    body: str
    citations: tuple[EvidenceCitationInput, ...]
    used_assets: frozenset[str]
    warnings: tuple[str, ...]
    requires_review: bool


@dataclass(frozen=True, slots=True)
class SummaryRefreshInput:
    definition_revision: int
    input_progress: tuple[SummaryInputProgress, ...]
    input_fingerprint: str
    warnings: tuple[str, ...]

    def __post_init__(self) -> None:
        if (
            isinstance(self.definition_revision, bool)
            or not isinstance(self.definition_revision, int)
            or self.definition_revision <= 0
        ):
            raise InvalidInputError("摘要定义修订必须是正整数。")
        if (
            not isinstance(self.input_progress, tuple)
            or not 1 <= len(self.input_progress) <= SUMMARY_MAX_INPUTS
        ):
            raise InvalidInputError("摘要处理范围不合法。")
        if not all(isinstance(item, SummaryInputProgress) for item in self.input_progress):
            raise InvalidInputError("摘要处理记录类型不合法。")
        require_content_fingerprint(self.input_fingerprint, field_name="input_fingerprint")
        if not isinstance(self.warnings, tuple) or not all(
            isinstance(item, str) for item in self.warnings
        ):
            raise InvalidInputError("摘要遗漏提示类型不合法。")

    def to_json(self) -> dict[str, object]:
        return {
            "definition_revision": self.definition_revision,
            "input_progress": [item.to_json() for item in self.input_progress],
            "input_fingerprint": self.input_fingerprint,
            "warnings": list(self.warnings),
        }


_HEADING: Final = re.compile(r"^#{1,6}\s+(.+?)\s*#*\s*$")
_NUMBER: Final = re.compile(r"^\d+(?:\.\d+)*[.、]?\s*")
_EXPLICIT: Final = re.compile(
    r"^(?:[-*+]\s+)?(?P<label>已决定|当前决定|决定|未决问题|待决项|未决|待决)\s*[：:]"
)
_DECISION_HEADINGS: Final = frozenset(
    {
        "当前决定",
        "已决定",
        "决定",
        "产品决定",
        "定位与边界",
        "资产、来源与质量",
        "处理、分支与审核",
        "检索与 Skill 使用",
        "保存、同步与扩展",
    }
)
_QUESTION_HEADINGS: Final = frozenset({"未决问题", "待决项", "未决项", "待决定", "当前未决问题"})
_EVIDENCE_HEADINGS: Final = frozenset(
    {
        "已有成果与证据边界",
        "当前交付安排",
        "验收结果",
        "核验结果",
        "验证结果",
        "本轮结论",
        "实际验证",
        "验证范围",
        "核验范围",
        "未验证范围",
        "未验证项",
        "剩余范围",
        "剩余范围与未决项",
        "完成依据逐项验证（真实 CLI）",
        "自动化检查",
    }
)
_CONFLICT_HEADINGS: Final = frozenset({"当前冲突", "未解决冲突", "冲突项"})


@dataclass(frozen=True, slots=True)
class _Block:
    heading: str
    start: int
    end: int
    text: str


def _blocks(body: str) -> tuple[_Block, ...]:
    """段落和整张 Markdown 表保持完整，不拆掉范围或否定上下文。"""
    result: list[_Block] = []
    heading = "正文"
    start: int | None = None
    end = 0
    offset = 0
    in_fence = False
    for line in body.splitlines(keepends=True):
        stripped = line.strip()
        match = _HEADING.fullmatch(stripped) if not in_fence else None
        if match is not None or not stripped or stripped.startswith("```"):
            if start is not None:
                result.append(_Block(heading, start, end, body[start:end]))
                start = None
            if match is not None:
                heading = _NUMBER.sub("", match.group(1)).strip()
            if stripped.startswith("```"):
                in_fence = not in_fence
        elif not in_fence:
            if start is None:
                start = offset
            end = offset + len(line.rstrip("\r\n"))
        offset += len(line)
    if start is not None:
        result.append(_Block(heading, start, end, body[start:end]))
    return tuple(result)


def _category(block: _Block, role: SummaryInputRole) -> str | None:
    explicit = _EXPLICIT.match(block.text.strip())
    if explicit is not None:
        return (
            "未决问题"
            if explicit.group("label") in {"未决问题", "待决项", "未决", "待决"}
            else "明确决定"
        )
    if block.heading in _QUESTION_HEADINGS:
        return "未决问题"
    if block.heading in _CONFLICT_HEADINGS:
        return "当前冲突（待审）"
    if block.heading in _DECISION_HEADINGS:
        return "明确决定"
    if role in {SummaryInputRole.TASK_PLAN, SummaryInputRole.VERIFICATION}:
        if block.heading in _EVIDENCE_HEADINGS:
            return "进度与核验范围"
        if role is SummaryInputRole.TASK_PLAN and "未决问题" in block.text:
            # 材料自己明确称为未决，保留完整段落，不替它选择答案。
            return "未决问题"
    return None


def extract_project_summary(
    *, question: str, materials: tuple[SummaryMaterial, ...], unavailable: tuple[str, ...] = ()
) -> SummaryExtraction:
    """生成带原句和字符定位的完整摘录；未分类内容明确报告遗漏。"""
    pieces = [f"# {question}\n\n"]
    length = len(pieces[0])
    citations: list[EvidenceCitationInput] = []
    used: set[str] = set()
    warnings = [f"{asset_id} 当前停用或依据失效，未作为摘要依据。" for asset_id in unavailable]
    conflict = False
    topics: dict[str, str] = {}
    for material in materials:
        unclassified: list[str] = []
        for block in _blocks(material.body):
            category = _category(block, material.progress.role)
            if category is None:
                unclassified.append(block.heading)
                continue
            if category == "当前冲突（待审）":
                conflict = True
            explicit = _EXPLICIT.match(block.text.strip())
            if category == "明确决定" and explicit is not None:
                content = block.text.strip()[explicit.end() :].strip()
                topic_parts = re.split(r"[：:]", content, maxsplit=1)
                if len(topic_parts) == 2:
                    topic, value = (part.strip() for part in topic_parts)
                    if topic and value:
                        if topic in topics and topics[topic] != value:
                            conflict = True
                            warnings.append(f"明确决定主题「{topic}」存在不同表述，候选待审。")
                        topics[topic] = value
            prefix = (
                f"## {category} · {material.title} / {block.heading}\n"
                f"依据：{material.progress.asset_id} r{material.progress.revision}；"
                f"published_state={material.published_state.value}；"
                f"verification_state={material.verification_state.value}；"
                f"assertion_basis={material.assertion_basis.value}；"
                f"verification_scope={material.verification_scope or 'unknown'}\n\n"
            )
            pieces.append(prefix)
            length += len(prefix)
            start = length
            pieces.append(block.text + "\n\n")
            length += len(block.text) + 2
            citations.append(
                EvidenceCitationInput(
                    material.source_id,
                    material.source_version,
                    start,
                    start + len(block.text),
                    material.source_offset + block.start,
                    material.source_offset + block.end,
                )
            )
            used.add(material.progress.asset_id)
        if unclassified:
            headings = "、".join(dict.fromkeys(unclassified))
            warnings.append(
                f"{material.progress.asset_id} 有 {len(unclassified)} 段未分类（{headings}）；"
                "这些内容未升格为决定，摘要未涵盖全部正文。"
            )
    if not citations:
        pieces.append("选定的有效正式资料中未找到明确结构的决定、未决问题或核验范围。\n\n")
    if warnings:
        pieces.append(
            "## 资料范围与遗漏提示\n\n" + "\n".join(f"- {item}" for item in warnings) + "\n"
        )
    body = "".join(pieces)
    if len(body.encode("utf-8")) > BODY_MAX_BYTES or len(citations) > MAX_CITATIONS:
        raise InvalidInputError("摘要超出正文或逐项引用上限，请缩小选定资料范围。")
    return SummaryExtraction(body, tuple(citations), frozenset(used), tuple(warnings), conflict)


def canonical_scope(scope: tuple[SummaryScopeInput, ...]) -> str:
    return json.dumps([item.to_json() for item in scope], ensure_ascii=False, sort_keys=True)
