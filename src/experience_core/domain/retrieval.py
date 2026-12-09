"""有界本地检索的输入、字面规则与明确时间条件；不提供模型语义。"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from datetime import timezone as fixed_timezone
from enum import StrEnum
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from experience_core.domain.knowledge import KnowledgePartition, require_asset_id
from experience_core.errors import InvalidInputError


class RetrievalMode(StrEnum):
    LITERAL = "literal"
    LOCAL_EXPANDED = "local-expanded"
    SEMANTIC = "semantic"


class TimeField(StrEnum):
    OCCURRED_AT = "occurred_at"
    MENTIONED_AT = "mentioned_at"
    IMPORTED_AT = "imported_at"


def _positive(value: object, field: str, maximum: int) -> int:
    if type(value) is not int or not 1 <= value <= maximum:
        raise InvalidInputError(f"{field} 须为 1—{maximum} 的整数。")
    return value


def _text(value: object, field: str, maximum: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise InvalidInputError(f"{field} 须为非空文本，最多 {maximum} 字。")
    return value


@dataclass(frozen=True, slots=True)
class SnippetReference:
    """已加载摘录的精确定位；仅用于去除重复载荷，不赋予读取权限。"""

    asset_id: str
    revision: int
    statement_start: int
    statement_end: int

    def __post_init__(self) -> None:
        require_asset_id(self.asset_id)
        _positive(self.revision, "revision", 2**63 - 1)
        if type(self.statement_start) is not int or self.statement_start < 0:
            raise InvalidInputError("statement_start 须为非负整数。")
        if type(self.statement_end) is not int or self.statement_end <= self.statement_start:
            raise InvalidInputError("statement_end 须大于 statement_start。")

    def to_json(self) -> dict[str, object]:
        return {
            "asset_id": self.asset_id,
            "revision": self.revision,
            "statement_start": self.statement_start,
            "statement_end": self.statement_end,
        }


def parse_loaded_references(payload: object) -> tuple[SnippetReference, ...]:
    """解析最多 50 个精确定位，拒绝未知字段和无效范围。"""
    fields = {"asset_id", "revision", "statement_start", "statement_end"}
    if not isinstance(payload, list) or len(payload) > 50:
        raise InvalidInputError("已加载文件须为最多 50 项的 JSON 数组。")
    result: list[SnippetReference] = []
    for item in payload:
        if not isinstance(item, Mapping) or set(item) != fields:
            raise InvalidInputError("已加载定位须且仅须包含四个精确定位字段。")
        asset_id = _text(item["asset_id"], "asset_id", 64)
        start = item["statement_start"]
        end = item["statement_end"]
        if type(start) is not int or type(end) is not int:
            raise InvalidInputError("已加载定位须用整数字符范围。")
        result.append(
            SnippetReference(
                asset_id, _positive(item["revision"], "revision", 2**63 - 1), start, end
            )
        )
    return tuple(dict.fromkeys(result))


def _scope(partition: object, asset_ids: tuple[str, ...], limit: int, candidate_limit: int) -> None:
    if partition is not None and not isinstance(partition, KnowledgePartition):
        raise InvalidInputError("partition 须为 personal/general 或未提供。")
    if not isinstance(asset_ids, tuple) or len(asset_ids) > 50:
        raise InvalidInputError("asset_ids 最多 50 项。")
    for asset_id in asset_ids:
        require_asset_id(asset_id)
    _positive(limit, "limit", 50)
    _positive(candidate_limit, "candidate_limit", 200)
    if candidate_limit < limit:
        raise InvalidInputError("candidate_limit 不得小于 limit。")


@dataclass(frozen=True, slots=True)
class RetrievalRequest:
    query: str
    partition: KnowledgePartition | None = None
    asset_ids: tuple[str, ...] = ()
    mode: RetrievalMode = RetrievalMode.LOCAL_EXPANDED
    exact_terms: tuple[str, ...] = ()
    time_field: TimeField = TimeField.OCCURRED_AT
    time_start: str | None = None
    time_end: str | None = None
    reference_at: str | None = None
    timezone: str | None = None
    limit: int = 5
    candidate_limit: int = 100
    cursor: str | None = None
    loaded_references: tuple[SnippetReference, ...] = ()

    def __post_init__(self) -> None:
        _text(self.query, "query", 512)
        _scope(self.partition, self.asset_ids, self.limit, self.candidate_limit)
        if not isinstance(self.mode, RetrievalMode) or not isinstance(self.time_field, TimeField):
            raise InvalidInputError("检索模式或时间字段无效。")
        if not isinstance(self.exact_terms, tuple) or len(self.exact_terms) > 12:
            raise InvalidInputError("exact_terms 最多 12 项。")
        for term in self.exact_terms:
            _text(term, "exact_term", 100)
        if not isinstance(self.loaded_references, tuple) or len(self.loaded_references) > 50:
            raise InvalidInputError("已加载定位最多 50 项。")
        if any(not isinstance(item, SnippetReference) for item in self.loaded_references):
            raise InvalidInputError("已加载定位类型无效。")


@dataclass(frozen=True, slots=True)
class DuplicateMatchRequest:
    text: str
    partition: KnowledgePartition
    source_id: str | None = None
    source_version: int | None = None
    exclude_asset_id: str | None = None
    asset_ids: tuple[str, ...] = ()
    mode: RetrievalMode = RetrievalMode.LOCAL_EXPANDED
    limit: int = 5
    candidate_limit: int = 100
    cursor: str | None = None

    def __post_init__(self) -> None:
        _text(self.text, "text", 4096)
        if len(self.text.encode("utf-8")) > 4096:
            raise InvalidInputError("重复项比对输入最多 4096 UTF-8 字节，请选必要片段。")
        _scope(self.partition, self.asset_ids, self.limit, self.candidate_limit)
        if not isinstance(self.partition, KnowledgePartition) or not isinstance(
            self.mode, RetrievalMode
        ):
            raise InvalidInputError("重复项比对须明确分区与检索模式。")
        if (self.source_id is None) != (self.source_version is None):
            raise InvalidInputError("source_id/source_version 须成对提供。")
        if self.source_id is not None:
            _text(self.source_id, "source_id", 200)
            _positive(self.source_version, "source_version", 2**63 - 1)
        if self.exclude_asset_id is not None:
            require_asset_id(self.exclude_asset_id)


# 规则只扩展已明确的项目词汇；不重写原文，不推断验证状态、数值或否定。
_ALIASES = {
    "第三方验收": "独立验收",
    "自行测试": "自测",
    "自己测试": "自测",
    "待批准": "待审",
    "未审定": "待审",
    "顶掉": "覆盖",
    "断网": "离线",
    "阅读": "读取",
    "已经保存": "已有",
    "仍可": "仍能",
}
_QUESTION_WORDS = ("是否", "怎样", "怎么", "调整", "修改", "的", "了", "吗", "会", "算", "只")
_PROTECTED = re.compile(
    r"[a-z][a-z0-9_]*(?:[-./][a-z0-9_]+)*|"
    r"\d+(?:\.\d+)?\s*(?:gb|mb|kb|ms|分钟|小时|字节|毫秒|秒|%)?",
    re.IGNORECASE,
)


def normalized(text: str) -> str:
    """只在匹配副本中归一化宽度、大小写与数值单位空白。"""
    value = unicodedata.normalize("NFKC", text).casefold()
    return re.sub(r"(?<=\d)\s+(?=(?:gb|mb|kb|ms|分钟|小时|字节|毫秒|秒)\b)", "", value)


def canonical(text: str, *, expanded: bool, question: bool = False) -> str:
    value = normalized(text)
    if expanded:
        for alias, target in _ALIASES.items():
            value = value.replace(alias, target)
    if question:
        for word in _QUESTION_WORDS:
            value = value.replace(word, "")
    return "".join(char for char in value if char.isalnum() or char in "-._%")


def protected_terms(text: str) -> frozenset[str]:
    return frozenset(
        re.sub(r"\s+", "", match.group()) for match in _PROTECTED.finditer(normalized(text))
    )


def exact_match(term: str, text: str) -> bool:
    term, text = normalized(term), normalized(text)
    if term.isascii() and any(char.isalnum() for char in term):
        return (
            re.search(r"(?<![a-z0-9_.-])" + re.escape(term) + r"(?![a-z0-9_.-])", text) is not None
        )
    if term and term[0].isdigit():
        return re.search(r"(?<!\d)" + re.escape(term) + r"(?!\d)", text) is not None
    return term in text


def grams(text: str) -> frozenset[str]:
    return frozenset(text[index : index + 2] for index in range(len(text) - 1))


def search_terms(query: str, mode: RetrievalMode) -> tuple[str, ...]:
    if mode is RetrievalMode.LITERAL:
        # 仓储按原文字面查询；归一化后的单位空白不能替代原始候选词。
        return tuple(dict.fromkeys((query.casefold(), normalized(query))))
    value = canonical(query, expanded=True, question=True)
    return tuple(
        dict.fromkeys((normalized(query), *sorted(protected_terms(query)), *sorted(grams(value))))
    )[:64]


def match_score(query: str, text: str, mode: RetrievalMode) -> int:
    if normalized(query) in normalized(text):
        return 1000
    if mode is RetrievalMode.LITERAL:
        return 0
    query_grams = grams(canonical(query, expanded=True, question=True))
    text_grams = grams(canonical(text, expanded=True, question=True))
    if not query_grams:
        return 0
    ratio = len(query_grams & text_grams) / len(query_grams)
    return int(ratio * 900) if ratio >= 0.30 else 0


def duplicate_score(query: str, text: str, mode: RetrievalMode) -> int:
    if protected_terms(query) != protected_terms(text):
        return 0
    expanded = mode is RetrievalMode.LOCAL_EXPANDED
    # 否定须连同所在分句的对象比对；只数“不允许”会漏掉备份/上传权限反转。
    if _negative_clauses(query, expanded=expanded) != _negative_clauses(text, expanded=expanded):
        return 0
    scopes = r"(?:只适用于|适用范围(?:为)?|在|仅)[^，。；;\n]+"
    if re.findall(scopes, query) != re.findall(scopes, text):
        return 0
    left, right = canonical(query, expanded=expanded), canonical(text, expanded=expanded)
    if left == right:
        return 1000
    if mode is RetrievalMode.LITERAL:
        return 0
    left_grams, right_grams = grams(left), grams(right)
    ratio = len(left_grams & right_grams) / max(len(left_grams), len(right_grams), 1)
    return int(ratio * 900) if ratio >= 0.70 else 0


def _negative_clauses(text: str, *, expanded: bool) -> tuple[str, ...]:
    """保守保留否定分句的完整对象，不尝试推断自由文本的逻辑等价。"""
    return tuple(
        sorted(
            canonical(clause, expanded=expanded)
            for clause in re.split(r"[，,。.;；!?！？\n]+", text)
            if re.search(r"不|禁止|尚无|没有|未", clause)
        )
    )


def timestamp(value: object, field: str) -> datetime:
    value = _text(value, field, 100)
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise InvalidInputError(f"{field} 须为带时区的 ISO-8601 时间。") from exc
    if parsed.utcoffset() is None:
        raise InvalidInputError(f"{field} 须包含明确时区偏移。")
    return parsed.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class TimeRange:
    field: TimeField
    start: datetime | None
    end: datetime | None
    interpretation: str

    def to_json(self) -> dict[str, object]:
        return {
            "field": self.field.value,
            "start": None if self.start is None else self.start.isoformat(),
            "end": None if self.end is None else self.end.isoformat(),
            "interpretation": self.interpretation,
        }

    def contains(self, value: str | None) -> bool:
        if value is None:
            return False
        actual = timestamp(value, self.field.value)
        return (self.start is None or actual >= self.start) and (
            self.end is None or actual < self.end
        )


def _timezone(value: str) -> tzinfo:
    if value == "UTC":
        return UTC
    match = re.fullmatch(r"([+-])(\d{2}):(\d{2})", value)
    if match is not None:
        hours, minutes = int(match[2]), int(match[3])
        if hours > 23 or minutes > 59:
            raise InvalidInputError("timezone 偏移无效。")
        offset = timedelta(hours=hours, minutes=minutes)
        return fixed_timezone(offset if match[1] == "+" else -offset)
    try:
        return ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise InvalidInputError("timezone 须为明确偏移、UTC 或可用 IANA 名称。") from exc


def resolve_time(request: RetrievalRequest) -> tuple[TimeRange | None, str | None]:
    """解释显式区间或固定“昨晚”规则；未知不能静默变成无时间过滤。"""
    if request.reference_at is not None:
        timestamp(request.reference_at, "reference_at")
    if request.time_start is not None or request.time_end is not None:
        start = None if request.time_start is None else timestamp(request.time_start, "time_start")
        end = None if request.time_end is None else timestamp(request.time_end, "time_end")
        if start is not None and end is not None and start >= end:
            raise InvalidInputError("时间区间须正向，采用 [start,end)。")
        return TimeRange(request.time_field, start, end, "explicit_interval"), None
    # 识别常见的未实现时间表达并拒绝解释，不能把它们退成无时间过滤。
    if re.search(
        r"昨天|前天|今天|明天|后天|前晚|今晚|明晚|昨晨|今早|明早|"
        r"前年|去年|今年|明年|后年|"
        r"(?:上|下|本|这)(?:个)?(?:周|星期|月|季度|年)|"
        r"(?:过去|未来|最近)?[一二三四五六七八九十百两半\d]+(?:个)?"
        r"(?:分钟|小时|天|日|周|星期|月|年)(?:前|后|内)|"
        r"\d{4}年(?:\d{1,2}月)?",
        request.query,
    ):
        return None, "unsupported_time"
    if "昨晚" in request.query or "昨夜" in request.query:
        if request.reference_at is None or request.timezone is None:
            return None, "unresolved_time"
        local = timestamp(request.reference_at, "reference_at").astimezone(
            _timezone(request.timezone)
        )
        end = local.replace(hour=0, minute=0, second=0, microsecond=0)
        start = end - timedelta(hours=6)
        return TimeRange(
            request.time_field, start.astimezone(UTC), end.astimezone(UTC), "last_night_18_to_24"
        ), None
    return None, None
