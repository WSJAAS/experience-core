"""聚合文件的条目身份：在文件快照变化时保持条目身份可追溯。

依据 [来源契约](../../docs/EXTENSION_CONTRACTS.md) §3：

> 聚合文件变化可能改变片段位置。S1-02 必须区分文件快照版本与可追溯条目身份，
> 身份不确定时显式留待裁定，**不能用全文哈希直接生成新的独立经历**。

一个聚合文件（例如 ``MEMORY.md`` 或某次任务总结）包含多个条目。文件快照指纹只能
说明「整份文件变了没有」；**它不能说明某个条目是否还是原来那个条目**。若把文件
快照指纹当条目身份，会出现两种错误：

- 文件里任意一处改动 → 所有条目的指纹都变 → **每个条目都被当成新经历**（虚增）。
- 条目在文件内重排 → 位置全变 → 若按位置识别，条目身份也跟着乱掉。

因此本模块用**条目自身的可核对标识**识别条目：

1. 条目内显式声明的标识（如 ``entry-id:``）——最强；
2. 否则用条目**正文内容指纹**（不随它在文件中的位置变化）——足以抵抗重排；
3. 内容指纹相同但归属不明（例如同文出现在不同经历）→ 留待裁定。

位置（``char_offset``）只用于回原文定位与「必须保留项」溯源，**不作为身份**。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from experience_core.domain.identity import IdentityDecision
from experience_core.errors import InvalidInputError
from experience_core.validation import compute_fingerprint

# 条目分隔：Markdown 二级/三级标题，或显式的条目标记行。
_ENTRY_HEADING: Final = re.compile(r"^(?P<hashes>#{2,3})\s+(?P<title>.+?)\s*$", re.MULTILINE)
# 首个标题之前的内容没有标题可用，给它一个稳定的占位标题。
_PREAMBLE_TITLE: Final = "(前言)"
# 条目内显式声明的标识（如有）：这是最强的条目身份依据。
_ENTRY_ID: Final = re.compile(
    r"^\s*(?:entry[-_ ]?id|条目[-_ ]?id)\s*[:：]\s*(?P<value>\S+)\s*$",
    re.IGNORECASE | re.MULTILINE,
)


class EntryBasis(StrEnum):
    """条目身份的依据。"""

    # 条目内显式声明的标识。
    DECLARED_ID = "declared_id"
    # 条目正文的内容指纹（不随位置变化）。
    CONTENT = "content"
    # 无法判定。
    UNKNOWN = "unknown"


class ScreeningDecision(StrEnum):
    """人工筛查决定：设限或解除误报。两种决定都要留痕。"""

    RESTRICT = "restrict"
    RELEASE = "release"


@dataclass(frozen=True, slots=True)
class EntrySnapshot:
    """聚合文件中的一个条目快照。

    ``entry_key`` 是**身份键**：显式标识优先，否则为正文内容指纹。
    ``char_offset`` 是它在**当前文件版本**中的位置，只用于回原文定位——重排后它
    会变，但身份键不变，这正是两者必须分开的原因。

    ``body_fingerprint`` 是**去掉标题行之后**的正文指纹，空正文时为 ``""``。它单独
    存在是因为 ``entry_key``/``content_fingerprint`` 都把标题行算进去：标题一改，
    这两个值就全变了，于是「只改标题」看起来和「新增一条」完全一样。留着这个字段，
    判定阶段才能把「正文没变、只有标题变了」认出来，转待确认而不是当成新经历。
    """

    entry_key: str
    title: str
    content_fingerprint: str
    body_fingerprint: str
    char_offset: int
    byte_size: int
    basis: EntryBasis

    def __post_init__(self) -> None:
        if not self.entry_key.strip():
            raise InvalidInputError("entry_key must not be empty")
        if not self.title.strip():
            raise InvalidInputError("entry title must not be empty")
        if self.char_offset < 0:
            raise InvalidInputError("entry char_offset must not be negative")
        if self.byte_size < 0:
            raise InvalidInputError("entry byte_size must not be negative")


@dataclass(frozen=True, slots=True)
class EntryMapping:
    """一个条目的身份映射结果。"""

    decision: IdentityDecision
    entry_key: str
    title: str
    char_offset: int
    previous_offset: int | None = None
    review_reason: str | None = None

    def __post_init__(self) -> None:
        if self.decision is IdentityDecision.NEEDS_REVIEW and not self.review_reason:
            raise InvalidInputError("a needs-review mapping must state a reason")


@dataclass(frozen=True, slots=True)
class AggregateDiff:
    """两个聚合文件版本之间的条目级差异。

    分类刻意按「**身份是否保持**」而不是按「位置是否变化」来区分主次：

    - ``stable``：身份保持，且位置也没变；
    - ``moved``：身份保持，但位置变了。**包括**用户在文件里重排条目，也包括前面
      某条被编辑后导致的顺移——两者的共同点是「这不是新条目」，这正是契约要求的
      区分：文件快照变了不等于条目身份变了；
    - ``added``：身份键在旧版本里不存在，确实是新条目；
    - ``awaiting``：条目身份本身无法确定（例如两条完全相同的条目），留待裁定。
    """

    stable: tuple[EntryMapping, ...]
    added: tuple[EntryMapping, ...]
    moved: tuple[EntryMapping, ...]
    awaiting: tuple[EntryMapping, ...]

    @property
    def unchanged_count(self) -> int:
        """身份保持的条目数（不管位置是否变化）。"""
        return len(self.stable) + len(self.moved)

    @property
    def total_entries(self) -> int:
        return len(self.stable) + len(self.added) + len(self.moved) + len(self.awaiting)


def split_entries(text: str) -> tuple[EntrySnapshot, ...]:
    """把聚合文件正文切成条目，并给出每条的**身份键**与字符偏移。

    切分依据是 Markdown 二级/三级标题：这是 Codex 各层总结实际使用的结构。没有
    标题的正文整体视为一个条目——宁可把它当一条，也不要凭空切出条目。
    """
    if not isinstance(text, str):
        raise InvalidInputError("aggregate text must be a string")

    matches = list(_ENTRY_HEADING.finditer(text))
    if not matches:
        payload = text.encode("utf-8")
        return (
            EntrySnapshot(
                entry_key=compute_fingerprint(payload),
                title="(no heading)",
                content_fingerprint=compute_fingerprint(payload),
                # 没有标题行可去，正文就是全文。
                body_fingerprint=compute_fingerprint(payload),
                char_offset=0,
                byte_size=len(payload),
                basis=EntryBasis.CONTENT,
            ),
        )

    entries: list[EntrySnapshot] = []
    # 首个标题之前的内容是**前言**（项目背景、"重要"说明等）。早先直接从
    # matches[0].start() 起算，前言既不属于任何条目、也不单独成条，于是整段
    # 被静默丢掉——原文件还在，但条目结果里查不到这段内容（评审 P2）。
    # 前言必须被某个条目覆盖，否则「扫描数量与处理数量可对账」不成立。
    if matches[0].start() > 0:
        preamble = text[: matches[0].start()]
        preamble_body = _canonical_entry_body(preamble)
        if preamble_body:
            payload = preamble_body.encode("utf-8")
            declared = _ENTRY_ID.search(preamble)
            entries.append(
                EntrySnapshot(
                    entry_key=declared.group("value") if declared else compute_fingerprint(payload),
                    title=_PREAMBLE_TITLE,
                    content_fingerprint=compute_fingerprint(payload),
                    body_fingerprint=compute_fingerprint(payload),
                    char_offset=0,
                    byte_size=len(preamble.encode("utf-8")),
                    basis=EntryBasis.DECLARED_ID if declared else EntryBasis.CONTENT,
                )
            )
    for index, match in enumerate(matches):
        start = match.start()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        body = text[start:end]
        # 身份键基于**条目自身的规范化内容**，不含条目之间的分隔空白。
        # 若直接用 text[start:end] 的字节算指纹，重排后同一条目会带上不同的前导/
        # 尾随空行，指纹随之改变——那等于又回到「重排即新条目」的错误。
        canonical = _canonical_entry_body(body)
        payload = canonical.encode("utf-8")
        declared = _ENTRY_ID.search(body)
        basis = EntryBasis.DECLARED_ID if declared else EntryBasis.CONTENT
        key = declared.group("value") if declared else compute_fingerprint(payload)
        # 标题以外的正文指纹：去掉标题行后再规范化。标题行是 `body` 的第一行
        # （`match` 就锚在该行）。留空时给 ""，表示「这条没有可比的正文」——
        # 不能让空正文和另一条空正文靠指纹偶然相等而混为一谈。
        body_without_title = _canonical_entry_body(body.split("\n", 1)[1] if "\n" in body else "")
        body_fp = (
            compute_fingerprint(body_without_title.encode("utf-8")) if body_without_title else ""
        )
        entries.append(
            EntrySnapshot(
                entry_key=key,
                title=match.group("title").strip(),
                content_fingerprint=compute_fingerprint(payload),
                body_fingerprint=body_fp,
                char_offset=start,
                byte_size=len(text[start:end].encode("utf-8")),
                basis=basis,
            )
        )
    return tuple(entries)


def _canonical_entry_body(body: str) -> str:
    """把条目正文规范化为与位置无关的形式。

    去掉首尾空白并统一换行为 ``\\n``：条目在文件中的位置变了，它的**内容**没变，
    身份键就必须一样。这是「区分文件快照版本与条目身份」的具体落实。
    """
    return body.strip().replace("\r\n", "\n").replace("\r", "\n")


def _duplicate_keys(entries: tuple[EntrySnapshot, ...]) -> list[str]:
    """返回在给定版本里出现多次的身份键（稳定排序）。"""
    counts: dict[str, int] = {}
    for entry in entries:
        counts[entry.entry_key] = counts.get(entry.entry_key, 0) + 1
    return sorted(key for key, count in counts.items() if count > 1)


def _awaiting_mapping(
    entry: EntrySnapshot,
    candidates: list[EntrySnapshot],
    claimant_count: int,
    situation: str,
) -> EntryMapping:
    """构造一条待裁定映射。

    ``candidates`` 是旧版本里**看起来像这条前身**的条目，``claimant_count`` 是当前
    版本里**同时认领这些候选**的条目数。只有「恰好一个候选、且只有一个认领方」时
    才给出 ``previous_offset``——其余情况给任何一个偏移都等于替人做了选择。
    """
    unambiguous = len(candidates) == 1 and claimant_count == 1
    sole_candidate = candidates[0] if unambiguous else None
    detail = f"{len(candidates)} candidate(s)"
    if claimant_count > 1:
        detail += f", claimed by {claimant_count} current entries"
    return EntryMapping(
        decision=IdentityDecision.NEEDS_REVIEW,
        entry_key=entry.entry_key,
        title=entry.title,
        char_offset=entry.char_offset,
        previous_offset=sole_candidate.char_offset if sole_candidate else None,
        review_reason=(
            f"{situation} ({entry.title!r}, {detail}); cannot tell "
            "a revision of that entry from a new experience"
        ),
    )


def diff_entries(
    previous: tuple[EntrySnapshot, ...], current: tuple[EntrySnapshot, ...]
) -> AggregateDiff:
    """比较两个文件版本的条目，按**身份键**判定稳定性。

    关键语义：条目在文件里换了位置**不算**新条目。只要身份键还在，它就是同一条目，
    只是 ``char_offset`` 变了——因此归入 ``moved`` 而不是 ``added``。这样「聚合文件
    局部变化或重排」都不会把全部条目变成新经历。

    身份键重复（例如两条正文与标题都相同）说明**条目身份本身不可靠**：此时无法
    判断哪个对应哪个，因此整体留待裁定，不猜、不任选。**两个版本都要查**——早先只
    查了旧版本，于是「旧版一条、新版复制成两条」会让两条都静默关联同一个旧身份
    （评审 P1：当前版本重复键未校验）。

    身份键对不上时不能一律判为新经历。契约要求「身份不确定时显式留待裁定，不能用
    全文哈希直接生成新的独立经历」。条目身份键把标题行也算在内，因此**改名与改正文
    都会让身份键失效**，两者都必须靠结构线索才能与「新增一条」区分：

    - 线索一：旧版本里存在**同标题**且未被本次匹配的条目 → 可能是正文被修订；
    - 线索二：旧版本里存在**正文相同（去标题后指纹相等）**且未被本次匹配的条目
      → 可能是只改了标题。

    命中任一线索即转入待审并给出原因，既不静默合并也不静默新建。只有两条线索都不
    命中，才是真正的新经历——此时旧版本里既没有同名条目，也没有同正文条目。
    """
    previous_duplicates = _duplicate_keys(previous)
    current_duplicates = _duplicate_keys(current)
    if previous_duplicates or current_duplicates:
        # 任一版本出现重复身份键，整体身份判定都不可靠：无法判断哪条对应哪条。
        reasons: list[str] = []
        if previous_duplicates:
            reasons.append(
                "duplicate entry keys in the previous version "
                f"({', '.join(previous_duplicates[:3])})"
            )
        if current_duplicates:
            reasons.append(
                f"duplicate entry keys in the current version ({', '.join(current_duplicates[:3])})"
            )
        reason = "; ".join(reasons) + "; entry identity is ambiguous"
        return AggregateDiff(
            stable=(),
            added=(),
            moved=(),
            awaiting=tuple(
                EntryMapping(
                    decision=IdentityDecision.NEEDS_REVIEW,
                    entry_key=entry.entry_key,
                    title=entry.title,
                    char_offset=entry.char_offset,
                    review_reason=reason,
                )
                for entry in current
            ),
        )

    previous_by_key = {entry.entry_key: entry for entry in previous}
    # 只把**本次没有被身份键匹配上**的旧条目当作「可能的修订前身」：若某旧条目
    # 已按身份键匹配到当前条目，同标题的另一条就是真正的新条目，不该转待审。
    current_keys = {entry.entry_key for entry in current}
    unmatched_previous = [entry for entry in previous if entry.entry_key not in current_keys]
    unmatched_previous_by_title: dict[str, list[EntrySnapshot]] = {}
    unmatched_previous_by_body: dict[str, list[EntrySnapshot]] = {}
    for entry in unmatched_previous:
        unmatched_previous_by_title.setdefault(entry.title, []).append(entry)
        if entry.body_fingerprint:
            unmatched_previous_by_body.setdefault(entry.body_fingerprint, []).append(entry)

    # 同一前身可能被**多条当前条目**认领（例如旧版一条、新版按同一正文复制成两条
    # 不同标题）。此时偏移指向谁都是猜：把认领方数量也算进候选数，使这种情况不给
    # previous_offset，并在原因里说明是「多条同时认领」。
    claims_by_title: dict[str, int] = {}
    claims_by_body: dict[str, int] = {}
    for entry in current:
        if entry.entry_key in previous_by_key:
            continue
        if entry.title in unmatched_previous_by_title:
            claims_by_title[entry.title] = claims_by_title.get(entry.title, 0) + 1
        elif entry.body_fingerprint and entry.body_fingerprint in unmatched_previous_by_body:
            claims_by_body[entry.body_fingerprint] = (
                claims_by_body.get(entry.body_fingerprint, 0) + 1
            )

    stable: list[EntryMapping] = []
    added: list[EntryMapping] = []
    moved: list[EntryMapping] = []
    awaiting: list[EntryMapping] = []

    for entry in current:
        previous_entry = previous_by_key.get(entry.entry_key)
        if previous_entry is None:
            # 线索一：同标题、正文指纹变了。可能是这条被修订。
            candidates = unmatched_previous_by_title.get(entry.title, [])
            if candidates:
                awaiting.append(
                    _awaiting_mapping(
                        entry,
                        candidates,
                        claims_by_title.get(entry.title, 1),
                        "entry content changed while a previous entry has the same title",
                    )
                )
                continue
            # 线索二：**正文一模一样、只有标题变了**（例如 `## 环境` 改名成
            # `## 运行环境`）。身份键与内容指纹都把标题算在内，所以这种情况看起来
            # 和「新增一条」完全一样；去掉标题的正文指纹是唯一能分辨它的结构证据。
            # 无法确定是改名还是新增，按契约留待裁定——不判新经历，也不静默关联。
            body_candidates = (
                unmatched_previous_by_body.get(entry.body_fingerprint, [])
                if entry.body_fingerprint
                else []
            )
            if body_candidates:
                awaiting.append(
                    _awaiting_mapping(
                        entry,
                        body_candidates,
                        claims_by_body.get(entry.body_fingerprint, 1),
                        "entry body is unchanged while its title changed",
                    )
                )
                continue
            added.append(
                EntryMapping(
                    decision=IdentityDecision.NEW_EXPERIENCE,
                    entry_key=entry.entry_key,
                    title=entry.title,
                    char_offset=entry.char_offset,
                )
            )
            continue
        mapping = EntryMapping(
            decision=IdentityDecision.LINK_EXISTING,
            entry_key=entry.entry_key,
            title=entry.title,
            char_offset=entry.char_offset,
            previous_offset=previous_entry.char_offset,
        )
        if previous_entry.char_offset == entry.char_offset:
            stable.append(mapping)
        else:
            moved.append(mapping)

    return AggregateDiff(
        stable=tuple(stable),
        added=tuple(added),
        moved=tuple(moved),
        awaiting=tuple(awaiting),
    )
