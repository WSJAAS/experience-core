"""候选组装：用正式全文与本次变化构造完整候选，并核对差异与依据。

依据 [共享记忆更新项目书](../../../docs/plans/KNOWLEDGE_EVOLUTION.md) §2「实现范围」第 3 条：

> 用正式全文与本次变化构造完整候选，列出新增、修改、删除及依据。仍有效的长期信息、
> 否定、单位、适用范围和必须保留项继续保留；明确更正则保留历史，不把旧结论继续混入
> 当前正文。只提交增量的调用方必须先完成候选组装，不能把增量直接交给全文替换入口。

本模块把这段话变成**可核对的不变量**，而不是靠调用方自律：

- 候选正文必须是**完整全文**，并与正式全文一起校验；只给增量的调用方无法通过校验，
  因为它没有保留未被声明删除／修改的正式内容。
- 每条差异都带**依据**，无依据的删除写不进来。
- 正式全文里的新增、删除必须**全部被声明**：正式版独有的片段要有对应的删除／修改声明，
  候选独有的片段要有对应的新增／修改声明。**静默删除因此不可能发生**。
- 必须保留项、否定、单位与适用范围按所在句／行核对；另一句里的相同词不能替代它。

核对粒度是**完整句／行**（见 :data:`_SEGMENT_PATTERN`）：anchor 与 replacement 可含
多句，必须精确对应正文里的连续片段。先按声明重建正文，再核对剩余内容全部属于已声明
新增；同一短词不会覆盖整句变化。句／行之间的空行和首尾空白不作为知识内容差异。

本模块是纯计算：不接触数据库、网络或模型（docs/CODING_STANDARDS.md 第 2 节）。
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from experience_core.domain.identity import find_marker_occurrences
from experience_core.domain.storage import CandidateChangeKind
from experience_core.errors import InvalidInputError

# 变化片段的切分粒度：按句读与换行切开，保留结尾标点。
_SEGMENT_PATTERN: Final = re.compile(r"[^。！？；!?;\n]+[。！？；!?;]?")

# 必须保留标记由 ``domain.identity`` 唯一定义，这里只复用，不另建一份标记表：
# 入库时认得的必须保留项与候选校验保护的必须保留项必须始终是同一批。
#
# 否定词：长词在前，使同一位置的匹配取最长者（「不要」优先于「不」）。
_NEGATION_MARKERS: Final[tuple[str, ...]] = (
    "不要忘记",
    "不要",
    "不得",
    "不能",
    "不会",
    "不需要",
    "不必",
    "不再",
    "不",
    "无需",
    "无须",
    "禁止",
    "避免",
    "别忘记",
    "never",
    "without",
    "not",
    "no",
)
# 单位与数值：数值加单位是一个整体，拆开核对会漏掉「30 分钟改成 30 秒」这类改动。
_UNIT_MARKERS: Final[tuple[str, ...]] = (
    "个月",
    "分钟",
    "小时",
    "字节",
    "公里",
    "千米",
    "KiB",
    "MiB",
    "GiB",
    "KB",
    "MB",
    "GB",
    "TB",
    "kg",
    "km",
    "秒",
    "天",
    "周",
    "月",
    "年",
    "次",
    "元",
    "米",
    "%",
    "％",
)
# 适用范围：限定条件的措辞。这些词消失往往意味着结论被无意扩大适用范围。
_SCOPE_MARKERS: Final[tuple[str, ...]] = (
    "适用范围",
    "仅适用于",
    "仅限",
    "仅限于",
    "仅适用",
    "限定于",
    "适用于",
    "范围内",
    "不适用",
    "场景",
)


def _alternation(markers: Sequence[str]) -> str:
    """把标记列表编译为「最长优先」的交替式。

    先按长度倒序排列再拼接：正则交替取第一个匹配的分支，若短词在前，
    「不要」会被拆成「不」+「要」，核对项就失去区分度。

    纯 ASCII 字母标记（never／not／no／without）追加 ``(?!\\w)`` 收尾，
    否则 ``not`` 会命中 ``note``、``no`` 会命中 ``normal``——那会把核对项
    变成噪声，而噪声会让人忽略真正的丢失。中文标记不加边界：中文没有词边界，
    且「重要」这类词包含在其他词中时本就应当被识别。
    """
    ordered = sorted(markers, key=len, reverse=True)
    parts: list[str] = []
    for marker in ordered:
        escaped = re.escape(marker)
        if marker.isascii() and marker.isalpha():
            parts.append(escaped + r"(?!\w)")
        else:
            parts.append(escaped)
    return "|".join(parts)


_NEGATION_PATTERN: Final = re.compile(_alternation(_NEGATION_MARKERS), re.IGNORECASE)
_UNIT_PATTERN: Final = re.compile(r"\d+(?:\.\d+)?\s*(?:" + _alternation(_UNIT_MARKERS) + r")")
_SCOPE_PATTERN: Final = re.compile(_alternation(_SCOPE_MARKERS), re.IGNORECASE)

# 「否定」与「范围」在中文里允许出现在词中（如「重要」包含「要」但不在否定表里），
# 因此不做词边界限制；纯 ASCII 字母标记由 _alternation 追加 (?!\w) 收尾，
# 避免 not 命中 note、no 命中 normal。


class PreservationKind(StrEnum):
    """核对项的种类；决定它在响应里如何被解释。"""

    # 原文中明确标记为重要／需记住的内容（验收 V27）。
    MUST_KEEP = "must_keep"
    # 否定条件；丢失会让结论被反向理解。
    NEGATION = "negation"
    # 数值与单位；丢失或偷换会让结论失去可核查性。
    UNIT = "unit"
    # 适用范围；丢失会让结论被过度泛化。
    SCOPE = "scope"


@dataclass(frozen=True, slots=True)
class PreservationItem:
    """正式全文中的一项长期约束；逐项核对是否仍在候选里。"""

    kind: PreservationKind
    text: str
    context: str

    def to_json(self) -> dict[str, object]:
        return {"kind": self.kind.value, "text": self.text, "context": self.context}


@dataclass(frozen=True, slots=True)
class CandidateChange:
    """候选相对正式全文的一条差异，及其依据。

    ``anchor`` 是**正式全文里**被改动或需要保留的片段，``replacement`` 是候选里的新文本。
    各类型的要求不同，由 ``__post_init__`` 收窄，非法组合在构造时就失败。
    """

    kind: CandidateChangeKind
    anchor: str
    replacement: str
    basis: str

    def __post_init__(self) -> None:
        basis = self.basis.strip()
        if not basis:
            # 依据不是可选注释：没有依据的删除无法与「漏项」区分开（验收 V28）。
            raise InvalidInputError("每条差异都必须给出依据（basis 不能为空）。")
        object.__setattr__(self, "basis", basis)

        anchor = self.anchor
        replacement = self.replacement
        if self.kind is CandidateChangeKind.ADDED:
            if anchor.strip():
                raise InvalidInputError("新增（added）不删除正式内容，anchor 必须为空。")
            if not replacement.strip():
                raise InvalidInputError("新增（added）必须给出非空的 replacement。")
        elif self.kind is CandidateChangeKind.MODIFIED:
            if not anchor.strip() or not replacement.strip():
                raise InvalidInputError("修改（modified）必须同时给出 anchor 与 replacement。")
            if anchor == replacement:
                raise InvalidInputError("修改（modified）的 anchor 与 replacement 不能相同。")
        elif self.kind is CandidateChangeKind.REMOVED:
            if not anchor.strip():
                raise InvalidInputError("删除（removed）必须给出非空的 anchor。")
            if replacement.strip():
                raise InvalidInputError("删除（removed）的 replacement 必须为空。")
        else:  # RETAINED
            if not anchor.strip():
                raise InvalidInputError("保留（retained）必须给出非空的 anchor。")
            if replacement.strip():
                raise InvalidInputError("保留（retained）的 replacement 必须为空。")

    def to_json(self) -> dict[str, object]:
        return {
            "kind": self.kind.value,
            "anchor": self.anchor,
            "replacement": self.replacement,
            "basis": self.basis,
        }


@dataclass(frozen=True, slots=True)
class CandidateAssembly:
    """一次候选组装的核对结果：完整正文 + 差异清单 + 长期约束核对。"""

    base_revision: int
    body: str
    changes: tuple[CandidateChange, ...]
    preserved: tuple[PreservationItem, ...]
    # 被某条带依据的差异覆盖的长期约束：仍需人工核对，因此单独列出而不是混入 preserved。
    changed: tuple[PreservationItem, ...]

    def change_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {kind.value: 0 for kind in CandidateChangeKind}
        for change in self.changes:
            counts[change.kind.value] += 1
        return counts

    def to_json(self) -> dict[str, object]:
        return {
            "base_revision": self.base_revision,
            "counts": self.change_counts(),
            "changes": [change.to_json() for change in self.changes],
            "preserved_items": [item.to_json() for item in self.preserved],
            "changed_items": [item.to_json() for item in self.changed],
        }


def collect_preservation_items(text: str) -> tuple[PreservationItem, ...]:
    """识别正式全文里的长期约束：必须保留项、否定、单位与适用范围。

    只做**定位**，不做语义判断，也不声称覆盖所有表达方式（与 ``domain.identity`` 的
    必须保留项同一立场）。它的作用是让「某项约束在候选里消失了」变成必须解释的事件，
    而不是让程序替人判断某句话该不该保留。
    """
    return tuple(item for context in _segments(text) for item in _items_in_context(context))


def _items_in_context(context: str) -> tuple[PreservationItem, ...]:
    """定位一段里的约束；去重限于该段，另一段的相同词仍是另一项。"""
    items: list[PreservationItem] = []
    seen: set[tuple[PreservationKind, str]] = set()

    def _add(kind: PreservationKind, value: str) -> None:
        key = (kind, value)
        if value and key not in seen:
            seen.add(key)
            items.append(PreservationItem(kind=kind, text=value, context=context))

    for marker, _offset in find_marker_occurrences(context):
        _add(PreservationKind.MUST_KEEP, marker)
    for match in _NEGATION_PATTERN.finditer(context):
        _add(PreservationKind.NEGATION, match.group(0))
    for match in _UNIT_PATTERN.finditer(context):
        _add(PreservationKind.UNIT, match.group(0))
    for match in _SCOPE_PATTERN.finditer(context):
        _add(PreservationKind.SCOPE, match.group(0))
    return tuple(items)


def assemble_candidate(
    *,
    base_revision: int,
    base_body: str,
    candidate_body: str,
    changes: Sequence[CandidateChange],
) -> CandidateAssembly:
    """用正式全文与本次变化核对完整候选，返回可供写入的组装结果。

    Args:
        base_revision: 本次变化所基于的**正式**修订号（不是最新候选修订号）。
        base_body: 该正式修订的完整正文；它是差异的另一半，不能省略。
        candidate_body: 调用方组装出的**完整**候选正文。
        changes: 本次变化清单，每条都带依据。

    Returns:
        含完整正文、差异清单与长期约束核对结果的 :class:`CandidateAssembly`。

    Raises:
        InvalidInputError: 正文为空、没有实际差异、某条差异与正文不符、
            存在未被声明的新增／删除，或某项长期约束消失且没有带依据的差异覆盖它。
    """
    if isinstance(base_revision, bool) or not isinstance(base_revision, int) or base_revision <= 0:
        raise InvalidInputError("base_revision 必须是正整数。")
    if not base_body.strip():
        raise InvalidInputError("正式全文为空，无法构造完整候选；该条目可能尚无正式版本。")
    if not candidate_body.strip():
        raise InvalidInputError("候选正文不能为空。")
    if not changes:
        # 没有差异就不是一次更新。允许空清单等于允许把「原样重写」当成更新提交，
        # 那会平白产生一个待审修订，让人以为内容变过。
        raise InvalidInputError("必须至少声明一条差异；没有变化就不构成更新。")
    if candidate_body == base_body:
        raise InvalidInputError("候选正文与正式全文完全相同，没有可提交的变化。")

    base_segments = _segments(base_body)
    candidate_segments = _segments(candidate_body)
    if base_segments == candidate_segments:
        raise InvalidInputError("候选只有句／行间空白变化，没有可提交的内容变化。")
    expected_segments = _apply_declared_edits(
        changes=changes,
        base_segments=base_segments,
        candidate_segments=candidate_segments,
    )
    _require_only_declared_additions(
        expected_segments=expected_segments,
        candidate_segments=candidate_segments,
        changes=changes,
    )
    preserved, changed = _check_preservation(
        base_body=base_body,
        candidate_body=candidate_body,
    )
    return CandidateAssembly(
        base_revision=base_revision,
        body=candidate_body,
        changes=tuple(changes),
        preserved=preserved,
        changed=changed,
    )


def parse_changes_payload(payload: object) -> tuple[CandidateChange, ...]:
    """把外部 JSON 载荷收窄为差异清单。

    未知字段一律拒绝：静默忽略拼错的键会让「以为声明了删除依据」变成「没有声明」，
    而本模块的核对正是建立在「声明必须完整」之上（docs/EXTENSION_CONTRACTS.md 第 2 节）。
    """
    if not isinstance(payload, list):
        raise InvalidInputError("差异清单必须是 JSON 数组。")
    allowed = {"kind", "anchor", "replacement", "basis"}
    changes: list[CandidateChange] = []
    for index, raw in enumerate(payload, start=1):
        if not isinstance(raw, dict):
            raise InvalidInputError(f"第 {index} 条差异必须是 JSON 对象。")
        unknown = sorted(str(key) for key in raw if key not in allowed)
        if unknown:
            raise InvalidInputError(f"第 {index} 条差异含未知字段：{unknown}")
        missing = sorted(allowed - {str(key) for key in raw})
        if missing:
            raise InvalidInputError(f"第 {index} 条差异缺字段：{missing}")
        kind_text = raw["kind"]
        if not isinstance(kind_text, str):
            raise InvalidInputError(f"第 {index} 条差异的 kind 必须是字符串。")
        try:
            kind = CandidateChangeKind(kind_text)
        except ValueError as exc:
            allowed_kinds = ", ".join(item.value for item in CandidateChangeKind)
            raise InvalidInputError(
                f"第 {index} 条差异的 kind 非法：{kind_text!r}（可选 {allowed_kinds}）"
            ) from exc
        changes.append(
            CandidateChange(
                kind=kind,
                anchor=_require_text(raw["anchor"], f"第 {index} 条差异的 anchor"),
                replacement=_require_text(raw["replacement"], f"第 {index} 条差异的 replacement"),
                basis=_require_text(raw["basis"], f"第 {index} 条差异的 basis"),
            )
        )
    return tuple(changes)


def _require_text(value: object, label: str) -> str:
    if not isinstance(value, str):
        raise InvalidInputError(f"{label} 必须是字符串。")
    return value


def _segments(text: str) -> tuple[str, ...]:
    """取得完整句／行片段；保留内部空白及标点，忽略片段外的排版空白。"""
    segments: list[str] = []
    for raw in _SEGMENT_PATTERN.findall(text):
        segment = raw.strip()
        if segment:
            segments.append(segment)
    return tuple(segments)


@dataclass(frozen=True, slots=True)
class _CandidateEdit:
    """相对正式正文定位的一次精确修改；所有位置都取自同一正式版。"""

    start: int
    stop: int
    replacement: tuple[str, ...]
    change_index: int


def _block_positions(segments: tuple[str, ...], block: tuple[str, ...]) -> tuple[int, ...]:
    if not block:
        return ()
    return tuple(
        index
        for index in range(len(segments) - len(block) + 1)
        if segments[index : index + len(block)] == block
    )


def _apply_declared_edits(
    *,
    changes: Sequence[CandidateChange],
    base_segments: tuple[str, ...],
    candidate_segments: tuple[str, ...],
) -> tuple[str, ...]:
    """精确应用正式版上的声明；短锚点、歧义定位和重叠修改都明确失败。"""
    edits: list[_CandidateEdit] = []
    for index, change in enumerate(changes, start=1):
        label = f"第 {index} 条差异（{change.kind.value}）"
        anchor = _segments(change.anchor)
        replacement = _segments(change.replacement)
        if change.kind is CandidateChangeKind.ADDED:
            if not _block_positions(candidate_segments, replacement):
                raise InvalidInputError(f"{label} 的 replacement 必须是候选中的完整句／行。")
            continue
        positions = _block_positions(base_segments, anchor)
        if not positions:
            raise InvalidInputError(f"{label} 的 anchor 必须是正式全文中的完整句／行。")
        if change.kind is CandidateChangeKind.RETAINED:
            if not _block_positions(candidate_segments, anchor):
                raise InvalidInputError(f"{label} 的 anchor 在候选里不存在，不能声明为保留。")
            continue
        if change.kind is CandidateChangeKind.MODIFIED:
            if anchor == replacement:
                raise InvalidInputError(f"{label} 没有实际内容变化。")
            if not _block_positions(candidate_segments, replacement):
                raise InvalidInputError(f"{label} 的 replacement 必须是候选中的完整句／行。")
        start = positions[0]
        expected = base_segments[:start] + replacement + base_segments[start + len(anchor) :]
        # 相邻相同句删除一份，所有定位会产生同一个结果；此时可按一次删除处理。
        # 若不同定位改变不同上下文，就不能猜测调用方指的是哪处，要求扩大完整锚点。
        if any(
            base_segments[:position] + replacement + base_segments[position + len(anchor) :]
            != expected
            for position in positions[1:]
        ):
            raise InvalidInputError(
                f"{label} 的 anchor 有多处不同定位，请提供更多完整句／行上下文。"
            )
        edits.append(_CandidateEdit(start, start + len(anchor), replacement, index))
    edits.sort(key=lambda edit: edit.start)
    result: list[str] = []
    previous_stop = 0
    previous_index = 0
    for edit in edits:
        if edit.start < previous_stop:
            raise InvalidInputError(
                f"第 {edit.change_index} 条差异与第 {previous_index} 条差异的 anchor 重叠。"
            )
        result.extend(base_segments[previous_stop : edit.start])
        result.extend(edit.replacement)
        previous_stop = edit.stop
        previous_index = edit.change_index
    result.extend(base_segments[previous_stop:])
    return tuple(result)


def _require_only_declared_additions(
    *,
    expected_segments: tuple[str, ...],
    candidate_segments: tuple[str, ...],
    changes: Sequence[CandidateChange],
) -> None:
    """重建后的正式内容必须按原顺序完整保留，额外片段按出现次数核对新增声明。"""
    expected_index = 0
    additions: list[str] = []
    for segment in candidate_segments:
        if expected_index < len(expected_segments) and segment == expected_segments[expected_index]:
            expected_index += 1
        else:
            additions.append(segment)
    if expected_index < len(expected_segments):
        raise InvalidInputError(
            "以下正式内容在候选里消失或被重排，但没有对应的删除／修改声明："
            + _preview(expected_segments[expected_index:])
        )
    actual = Counter(additions)
    declared = Counter(
        segment
        for change in changes
        if change.kind is CandidateChangeKind.ADDED
        for segment in _segments(change.replacement)
    )
    undeclared = actual - declared
    if undeclared:
        raise InvalidInputError(
            "以下候选内容是新出现的，但没有对应的新增／修改声明："
            + _preview(tuple(undeclared.elements()))
        )
    unapplied = declared - actual
    if unapplied:
        raise InvalidInputError(
            "以下新增声明没有对应的实际新增内容：" + _preview(tuple(unapplied.elements()))
        )


def _check_preservation(
    *,
    base_body: str,
    candidate_body: str,
) -> tuple[tuple[PreservationItem, ...], tuple[PreservationItem, ...]]:
    """按原句／行及出现次数报告约束；差异完整性已由正文重建校验保证。"""
    remaining = Counter(_segments(candidate_body))
    preserved: list[PreservationItem] = []
    changed: list[PreservationItem] = []
    for context in _segments(base_body):
        items = _items_in_context(context)
        if remaining[context] > 0:
            preserved.extend(items)
            remaining[context] -= 1
        else:
            changed.extend(items)
    return tuple(preserved), tuple(changed)


def _preview(segments: Sequence[str], *, limit: int = 3) -> str:
    """给出有限长度的片段预览；不整段回显正文，避免把大段原文搬进错误消息。"""
    shown = [segment if len(segment) <= 60 else segment[:60] + "…" for segment in segments[:limit]]
    suffix = "" if len(segments) <= limit else f" 等 {len(segments)} 处"
    return "；".join(shown) + suffix
