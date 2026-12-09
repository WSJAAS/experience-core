"""结论与原文的确切字符定位；半开范围按 Unicode 字符计数。"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import InitVar, dataclass, replace
from typing import Final

from experience_core.errors import InvalidInputError

MAX_CITATIONS: Final = 100
_UPSTREAM_NOTE_MARKER: Final = re.compile(
    r"^\s*(verified|partial|unresolved)(?=$|[\s:：])", re.IGNORECASE
)
_CONTEXT_BOUNDARIES: Final = frozenset("。！？；!?;\n")
_FIELDS: Final = frozenset(
    (
        "source_id",
        "source_version",
        "statement_start",
        "statement_end",
        "source_start",
        "source_end",
    )
)


def _require_integer(value: object, field_name: str, *, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise InvalidInputError(f"{field_name} 必须是大于等于 {minimum} 的整数。")
    return value


@dataclass(frozen=True, slots=True)
class SourceUpstreamInput:
    """派生材料的一项已核实上游。可选 status 在 v17 的逐项核对备注中留存。"""

    parent_source_id: str
    parent_source_version: int
    note: str | None = None
    status: InitVar[str | None] = None

    def __post_init__(self, status: str | None) -> None:
        if not isinstance(self.parent_source_id, str) or not self.parent_source_id.strip():
            raise InvalidInputError("上游 source_id 不能为空。")
        if isinstance(self.parent_source_version, bool) or not isinstance(
            self.parent_source_version, int
        ):
            raise InvalidInputError("上游 source_version 必须是整数。")
        if self.parent_source_version <= 0:
            raise InvalidInputError("上游 source_version 必须是正整数。")
        if self.note is not None and (not isinstance(self.note, str) or not self.note.strip()):
            raise InvalidInputError("上游备注必须是非空字符串。")
        if status == "unresolved" or is_unresolved_upstream_note(self.note):
            raise InvalidInputError("尚未核实的 unresolved 线索不能登记为上游。")
        if status is not None:
            if status not in ("verified", "partial"):
                raise InvalidInputError("上游 status 只接受 verified 或 partial。")
            marker = _UPSTREAM_NOTE_MARKER.match(self.note or "")
            if marker is None:
                note = status if self.note is None else f"{status}：{self.note}"
                object.__setattr__(self, "note", note)
            elif marker[1].lower() != status:
                raise InvalidInputError("上游 status 与备注中的核对状态不一致。")


def is_unresolved_upstream_note(note: str | None) -> bool:
    """识别 v17 旧清单备注开头的独立 unresolved 标记。"""
    marker = _UPSTREAM_NOTE_MARKER.match(note or "")
    return marker is not None and marker[1].lower() == "unresolved"


@dataclass(frozen=True, slots=True)
class EvidenceCitationInput:
    """一项结论的依据：正文与确切源版本中各自的 ``[start, end)``。"""

    source_id: str
    source_version: int
    statement_start: int
    statement_end: int
    source_start: int
    source_end: int

    def __post_init__(self) -> None:
        if not isinstance(self.source_id, str) or not self.source_id.strip():
            raise InvalidInputError("引用的 source_id 必须是非空字符串。")
        _require_integer(self.source_version, "source_version", minimum=1)
        _require_integer(self.statement_start, "statement_start", minimum=0)
        _require_integer(self.statement_end, "statement_end", minimum=1)
        _require_integer(self.source_start, "source_start", minimum=0)
        _require_integer(self.source_end, "source_end", minimum=1)
        if self.statement_end <= self.statement_start:
            raise InvalidInputError("引用的正文字符范围必须非空且正向。")
        if self.source_end <= self.source_start:
            raise InvalidInputError("引用的来源字符范围必须非空且正向。")

    def to_json(self) -> dict[str, object]:
        return {
            "source_id": self.source_id,
            "source_version": self.source_version,
            "statement_start": self.statement_start,
            "statement_end": self.statement_end,
            "source_start": self.source_start,
            "source_end": self.source_end,
        }


def parse_citations_payload(payload: object) -> tuple[EvidenceCitationInput, ...]:
    """解析 UTF-8 JSON 数组；拒绝未知字段、布尔整数与倒置范围。"""
    if not isinstance(payload, list):
        raise InvalidInputError("引用文件必须包含 JSON 数组。")
    if len(payload) > MAX_CITATIONS:
        raise InvalidInputError(f"一次提交最多 {MAX_CITATIONS} 项引用。")
    citations: list[EvidenceCitationInput] = []
    for ordinal, item in enumerate(payload, 1):
        if not isinstance(item, Mapping) or set(item) != _FIELDS:
            raise InvalidInputError(f"第 {ordinal} 项引用须包含且仅包含六个定位字段。")
        source_id = item["source_id"]
        if not isinstance(source_id, str):
            raise InvalidInputError("引用的 source_id 必须是字符串。")
        citations.append(
            EvidenceCitationInput(
                source_id=source_id,
                source_version=_require_integer(
                    item["source_version"], "source_version", minimum=1
                ),
                statement_start=_require_integer(
                    item["statement_start"], "statement_start", minimum=0
                ),
                statement_end=_require_integer(item["statement_end"], "statement_end", minimum=1),
                source_start=_require_integer(item["source_start"], "source_start", minimum=0),
                source_end=_require_integer(item["source_end"], "source_end", minimum=1),
            )
        )
    return tuple(citations)


def remap_citations(
    *,
    base_body: str,
    candidate_body: str,
    citations: tuple[EvidenceCitationInput, ...],
) -> tuple[EvidenceCitationInput, ...]:
    """仅继承唯一精确保留且句／行上下文未改的结论。

    已删除、修改或否定／适用范围上下文改变的结论不继承旧依据。同一结论在新正文
    重复出现时要求明确定位，避免把依据挂到另一处同名陈述。
    """
    remapped: list[EvidenceCitationInput] = []
    for citation in citations:
        if citation.statement_end > len(base_body):
            raise InvalidInputError("既有引用超出其正式正文字符范围。")
        statement = base_body[citation.statement_start : citation.statement_end]
        start = candidate_body.find(statement)
        if start < 0:
            continue
        if candidate_body.find(statement, start + 1) >= 0:
            raise InvalidInputError("既有引用在候选正文不唯一，请重新提供确切引用定位。")
        if _claim_context(
            base_body, citation.statement_start, citation.statement_end
        ) != _claim_context(candidate_body, start, start + len(statement)):
            continue
        remapped.append(
            replace(citation, statement_start=start, statement_end=start + len(statement))
        )
    return tuple(remapped)


def _claim_context(body: str, start: int, end: int) -> str:
    """取涵盖引用范围的完整句／行，防止把保留子串误认为未改结论。"""
    left = start
    while left > 0 and body[left - 1] not in _CONTEXT_BOUNDARIES:
        left -= 1
    right = end
    if body[right - 1] not in _CONTEXT_BOUNDARIES:
        while right < len(body):
            boundary = body[right] in _CONTEXT_BOUNDARIES
            right += 1
            if boundary:
                break
    return body[left:right]
