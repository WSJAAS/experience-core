"""共用来源检查：读取保留历史，写事务拒绝已失效或无法定位的依据。"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Literal

from experience_core.adapters.files.text_store import compute_fingerprint
from experience_core.adapters.sqlite.knowledge import KnowledgeRepository
from experience_core.adapters.sqlite.repository import (
    AssetRepository,
    SourceLinkRecord,
    SourceRecord,
    SourceRepository,
    SourceTextRecord,
)
from experience_core.adapters.sqlite.summary import SummaryRepository
from experience_core.application.storage import StorageService
from experience_core.domain.evidence import MAX_CITATIONS, EvidenceCitationInput
from experience_core.domain.storage import Sensitivity, SourceState
from experience_core.errors import (
    InvalidInputError,
    SourceChangedError,
    SourceRestrictedError,
    StorageFailedError,
)

UpstreamState = Literal["not_recorded", "resolved", "unresolved", "invalidated"]


@dataclass(frozen=True, slots=True)
class SourceInspection:
    """源版本的读取快照；定位仅给存储根下的相对引用。"""

    source: SourceRecord
    text: SourceTextRecord | None
    locator_resolved: bool
    state: SourceState
    state_reason: str | None
    upstream: tuple[SourceLinkRecord, ...]
    origin_roots: frozenset[SourceLinkRecord]
    upstream_state: UpstreamState
    has_restricted_source: bool

    @property
    def active(self) -> bool:
        return (
            self.state is SourceState.ACTIVE
            and self.locator_resolved
            and self.upstream_state not in {"unresolved", "invalidated"}
            and not self.has_restricted_source
        )


def _text_location(
    repository: SourceRepository, storage: StorageService, link: SourceLinkRecord
) -> tuple[SourceTextRecord | None, bool]:
    try:
        text = repository.get_source_text(link.source_id, link.source_version)
    except InvalidInputError:
        return None, False
    try:
        resolved = storage.text_store().exists(text.locator)
    except (OSError, InvalidInputError, StorageFailedError):
        resolved = False
    return text, resolved


def _collect_upstreams(
    *,
    sources: SourceRepository,
    storage: StorageService,
    knowledge: KnowledgeRepository,
    root: SourceLinkRecord,
    root_record: SourceRecord,
) -> tuple[tuple[SourceLinkRecord, ...], frozenset[SourceLinkRecord], UpstreamState, bool]:
    """收集单链与已声明上游的**传递闭包**，并检测自引用与环。

    两个必须做对的地方（均为实测缺陷的成因）：

    - **自引用要先判、再查 visited**：把根节点预置进 ``seen`` 后，先查 ``seen`` 会让
      「材料把自己列为上游」被当成「已访问」而静默跳过，自环反而被算作有效依据。
    - **多跳必须真传递**：只检查直接父项自身的状态时，leaf→mid→top 链上撤回 leaf
      不会让 top 失效，于是「上游撤回后受影响内容不再作为当前依据」只在直接依赖成立。
      这里对每个父项**递归**下探，因此失效与受限状态沿整条链传播。

    Returns:
        (已收集上游, 全部终极源头, 上游状态, 是否含受限来源)。``UpstreamState`` 取
        ``not_recorded``／``resolved``／``unresolved``／``invalidated``；失效与无法解析
        优先于已解析，因为它决定这条链能否继续作为当前依据。
    """
    upstream: list[SourceLinkRecord] = []
    origin_roots: set[SourceLinkRecord] = set()
    collected: set[tuple[str, int]] = set()
    upstream_state: UpstreamState = "not_recorded"
    restricted = root_record.sensitivity is Sensitivity.RESTRICTED

    def visit(
        item: SourceLinkRecord, record: SourceRecord, on_path: frozenset[tuple[str, int]]
    ) -> None:
        nonlocal upstream_state, restricted
        parents: list[SourceLinkRecord] = []
        # 单链派生：字段只有一半说明登记不完整，判为无法解析。
        if (
            record.derived_from_source_id is not None
            or record.derived_from_source_version is not None
        ):
            if record.derived_from_source_id is None or record.derived_from_source_version is None:
                upstream_state = "unresolved"
            else:
                parents.append(
                    SourceLinkRecord(
                        record.derived_from_source_id, record.derived_from_source_version
                    )
                )
        for declared in sources.list_upstream_links(
            source_id=item.source_id, source_version=item.source_version
        ):
            parents.append(
                SourceLinkRecord(declared.parent_source_id, declared.parent_source_version)
            )

        if not parents:
            origin_roots.add(item)
        item_key = (item.source_id, item.source_version)
        for parent in parents:
            parent_key = (parent.source_id, parent.source_version)
            if parent_key == item_key:
                # 自引用：「这份材料依赖自己」恒成立，不能作为当前有效依据。
                upstream_state = "unresolved"
                continue
            if parent_key in on_path or parent_key in collected:
                # 环（回到当前路径上）或已访问过的分支（菱形）。环使该链无法解析；
                # 菱形只是重复到达，状态已在首次访问时评估过。
                if parent_key in on_path:
                    upstream_state = "unresolved"
                continue
            collected.add(parent_key)
            upstream.append(parent)
            try:
                parent_record = sources.get_source(parent.source_id, parent.source_version)
            except InvalidInputError:
                upstream_state = "unresolved"
                continue
            if parent_record.sensitivity is Sensitivity.RESTRICTED:
                restricted = True
            _, parent_resolved = _text_location(sources, storage, parent)
            parent_state = knowledge.get_source_state(parent.source_id, parent.source_version)
            if not parent_resolved or (
                parent_state is not None and parent_state.state is SourceState.INVALIDATED
            ):
                upstream_state = "invalidated"
            elif upstream_state == "not_recorded":
                upstream_state = "resolved"
            # 继续下探，使失效沿多跳链传播。
            visit(parent, parent_record, on_path | {parent_key})

    visit(root, root_record, frozenset({(root.source_id, root.source_version)}))
    return tuple(upstream), frozenset(origin_roots), upstream_state, restricted


def inspect_source(
    *,
    connection: sqlite3.Connection,
    storage: StorageService,
    link: SourceLinkRecord,
) -> SourceInspection:
    """检查材料本身及已知上游；未知上游不补造独立经历。

    这里只核对定位，不读取原文正文，所以索引与简介仍是元信息读取。
    已记录但不存在、成环或不可解析的上游使该材料不能作为当前依据。
    """
    sources = SourceRepository(connection)
    knowledge = KnowledgeRepository(connection)
    source = sources.get_source(link.source_id, link.source_version)
    text, resolved = _text_location(sources, storage, link)
    state_record = knowledge.get_source_state(link.source_id, link.source_version)
    state = SourceState.ACTIVE if state_record is None else state_record.state
    reason = None if state_record is None else state_record.reason
    upstream, origin_roots, upstream_state, restricted = _collect_upstreams(
        sources=sources,
        storage=storage,
        knowledge=knowledge,
        root=link,
        root_record=source,
    )
    return SourceInspection(
        source=source,
        text=text,
        locator_resolved=resolved,
        state=state,
        state_reason=reason,
        upstream=upstream,
        origin_roots=origin_roots,
        upstream_state=upstream_state,
        has_restricted_source=restricted,
    )


def inspect_revision_sources(
    *,
    connection: sqlite3.Connection,
    storage: StorageService,
    asset_id: str,
    revision: int,
) -> tuple[SourceInspection, ...]:
    """读取所选修订的来源状态；调用方另控制对外页数与字节预算。"""
    return tuple(
        inspect_source(connection=connection, storage=storage, link=link)
        for link in AssetRepository(connection).list_revision_sources(asset_id, revision)
    )


def revision_has_invalidated_source(
    *,
    connection: sqlite3.Connection,
    storage: StorageService,
    asset_id: str,
    revision: int,
) -> bool:
    return not SummaryRepository(connection).dependencies_current(asset_id, revision) or any(
        not item.active
        for item in inspect_revision_sources(
            connection=connection, storage=storage, asset_id=asset_id, revision=revision
        )
    )


def require_active_sources(
    *,
    connection: sqlite3.Connection,
    storage: StorageService,
    source_links: tuple[SourceLinkRecord, ...],
) -> tuple[SourceInspection, ...]:
    """写事务内重查选定来源及已知上游；实际原文需可读且匹配登记版本。"""
    checked: set[tuple[str, int]] = set()
    inspections: list[SourceInspection] = []
    for link in source_links:
        item = inspect_source(connection=connection, storage=storage, link=link)
        if item.has_restricted_source:
            raise SourceRestrictedError("选定来源或其已知上游受限，不能进入普通知识引用。")
        if not item.active:
            raise SourceChangedError(
                f"来源 {link.source_id} v{link.source_version} 已失效或原文定位不可解析。"
            )
        for selected in (link, *item.upstream):
            key = (selected.source_id, selected.source_version)
            if key not in checked:
                _read_verified_source(connection=connection, storage=storage, link=selected)
                checked.add(key)
        inspections.append(item)
    return tuple(inspections)


def _read_verified_source(
    *,
    connection: sqlite3.Connection,
    storage: StorageService,
    link: SourceLinkRecord,
) -> tuple[SourceTextRecord, bytes]:
    sources = SourceRepository(connection)
    source = sources.get_source(link.source_id, link.source_version)
    text = sources.get_source_text(link.source_id, link.source_version)
    try:
        payload = storage.text_store().read_bytes(text.locator)
    except (InvalidInputError, StorageFailedError) as exc:
        raise SourceChangedError("选定来源的原文定位已不可读取。") from exc
    if len(payload) != text.byte_size or compute_fingerprint(payload) != source.content_fingerprint:
        raise SourceChangedError("选定来源的原文已不匹配登记的确切源版本。")
    return text, payload


def require_valid_citations(
    *,
    connection: sqlite3.Connection,
    storage: StorageService,
    body: str,
    citations: tuple[EvidenceCitationInput, ...],
) -> None:
    """写事务中核对引用范围和确切源版本；不会把正文写入诊断。"""
    if len(citations) > MAX_CITATIONS:
        raise InvalidInputError(f"一次修订最多 {MAX_CITATIONS} 项引用。")
    links = tuple(
        SourceLinkRecord(source_id, source_version)
        for source_id, source_version in dict.fromkeys(
            (citation.source_id, citation.source_version) for citation in citations
        )
    )
    require_active_sources(connection=connection, storage=storage, source_links=links)
    source_texts: dict[tuple[str, int], str] = {}
    for link in links:
        text, payload = _read_verified_source(connection=connection, storage=storage, link=link)
        try:
            source_texts[(link.source_id, link.source_version)] = payload.decode(text.encoding)
        except (LookupError, UnicodeDecodeError) as exc:
            raise SourceChangedError("引用原文的编码不可解析。") from exc
    for citation in citations:
        original = source_texts[(citation.source_id, citation.source_version)]
        if citation.statement_end > len(body) or citation.source_end > len(original):
            raise InvalidInputError("引用字符范围超出所选正文或原文版本。")
        if not body[citation.statement_start : citation.statement_end].strip():
            raise InvalidInputError("引用的结论片段不能为空白。")
        if not original[citation.source_start : citation.source_end].strip():
            raise InvalidInputError("引用的原文片段不能为空白。")
