"""共享知识用例：分区、简介、索引、提交、更正、裁定与停用。

分层与既有底座一致（docs/EXTENSION_CONTRACTS.md 第 1 节）：

- 权限、幂等、版本竞争与原子提交复用 ``WriteCoordinator``，本模块不另写一套写入
  路径，也不让调用方直接执行写库 SQL。
- **是否需要审核由规则推导**（``domain.knowledge.requires_review``），不接受载荷
  自报：忠实无冲突的新知识可直接发布，新推断、更正与附带被替代修订的提交一律待审。
- **裁定是独立动作**：批准时另写一个正式修订使其成为 current，而**不改动**那个待审
  修订。这样「待审修订本身」作为证据仍在，且发布中断不会丢失原正式版本——原正式
  修订从未被覆盖，只是多了一条新修订。
- 索引与简介都**不读正文**；正文只在 ``read_body`` 里按选中的 ID 与修订读取。

元信息（标题、摘要、标签）与修订**同一事务**提交，因此不存在「修订已可见但索引里
查不到」的中间态（见 ``WriteCoordinator.publish_asset_revision`` 的说明）。
"""

from __future__ import annotations

import base64
import binascii
import json
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass, replace
from uuid import uuid4

from experience_core.adapters.sqlite.knowledge import (
    KnowledgeRepository,
    KnowledgeReviewDecisionRecord,
    KnowledgeRevisionRecord,
    SourceStateRecord,
)
from experience_core.adapters.sqlite.repository import (
    AssetRepository,
    AuditRepository,
    HistoryCursor,
    SourceLinkRecord,
    SourceRepository,
)
from experience_core.adapters.sqlite.summary import SummaryRepository
from experience_core.application.knowledge_sources import (
    SourceInspection,
    inspect_source,
    revision_has_invalidated_source,
)
from experience_core.application.storage import StorageService
from experience_core.application.writes import (
    PUBLISH_ASSET_ACTION,
    REGISTER_SOURCE_ACTION,
    AdditionalAuditEvent,
    MutationResult,
    WriteCoordinator,
    WriteOutcome,
)
from experience_core.domain.candidates import (
    CandidateAssembly,
    CandidateChange,
    assemble_candidate,
)
from experience_core.domain.evidence import (
    MAX_CITATIONS,
    EvidenceCitationInput,
    SourceUpstreamInput,
)
from experience_core.domain.knowledge import (
    BODY_MAX_BYTES,
    CONTRACT_VERSION,
    DEDUP_CANDIDATE_LIMIT,
    INDEX_MAX_BYTES,
    INDEX_MAX_LIMIT,
    PROFILE_MAX_BYTES,
    PROFILE_MAX_ITEMS,
    EvidenceRoleRecordInput,
    KnowledgeMetadata,
    KnowledgeOrigin,
    KnowledgePartition,
    KnowledgeState,
    ReviewDecision,
    ReviewDecisionRecordInput,
    requires_review,
    resolve_index_limit,
    truncate_text,
)
from experience_core.domain.knowledge import (
    KnowledgeIndexCursor as _Cursor,
)
from experience_core.domain.storage import (
    AssertionBasis,
    AssetKind,
    CandidateChangeKind,
    EvidenceRole,
    PublishedState,
    SourceState,
    StatementType,
    SubjectKind,
    VerificationState,
)
from experience_core.domain.summary import SummaryRefreshInput
from experience_core.domain.writes import Capability, IdempotencyKey, WriteContext, WritePayload
from experience_core.errors import InvalidInputError, RevisionConflictError, StorageFailedError

ENTRY_REGISTER_ACTION: str = "knowledge.entry.register"
REVIEW_APPROVE_ACTION: str = "knowledge.review.approve"
REVIEW_REJECT_ACTION: str = "knowledge.review.reject"
RETIRE_ACTION: str = "knowledge.retire"
RESTORE_ACTION: str = "knowledge.restore"
INVALIDATE_SOURCE_ACTION: str = "knowledge.source.invalidate"
RESTORE_SOURCE_ACTION: str = "knowledge.source.restore"


@dataclass(frozen=True, slots=True)
class IndexEntry:
    """索引条目：一条知识在索引中的完整投影，**不含正文**。"""

    asset_id: str
    revision: int
    title: str
    summary: str
    partition: str
    tags: tuple[str, ...]
    source_id: str
    source_version: int
    published_state: str
    verification_state: str
    statement_type: str
    state: str
    created_at: str
    is_current: bool
    # 谁在说这句话／验证到哪一步（v13）。检索结果据此区分用户决定、作者声明、
    # AI 推断、修复方自测与独立验证，而不是把四者都显示成中性的「一条知识」。
    assertion_basis: str = AssertionBasis.UNKNOWN.value
    verification_scope: str | None = None
    # 依据是否已失效（v13）。为真时该条仍可回查，但**不再作为当前有效依据**引用。
    has_invalidated_source: bool = False

    @property
    def evidence_state(self) -> str:
        """依据有效性的对外取值：``current`` / ``invalidated``。

        单独给一个字段而不是让调用方自己判断 ``has_invalidated_source``：这个布尔名
        容易被读成「有过失效来源」，而它表达的是「**现在**不能再当有效依据用」。
        """
        return "invalidated" if self.has_invalidated_source else "current"

    def to_json(self) -> dict[str, object]:
        """结构化输出形态；字段名即对外契约。"""
        return {
            "asset_id": self.asset_id,
            "revision": self.revision,
            "title": self.title,
            "summary": self.summary,
            "partition": self.partition,
            "tags": list(self.tags),
            "source": {"source_id": self.source_id, "source_version": self.source_version},
            "published_state": self.published_state,
            "verification_state": self.verification_state,
            "statement_type": self.statement_type,
            "assertion_basis": self.assertion_basis,
            "verification_scope": self.verification_scope,
            "evidence_state": self.evidence_state,
            "state": self.state,
            "created_at": self.created_at,
            "is_current": self.is_current,
        }


@dataclass(frozen=True, slots=True)
class IndexPage:
    """一页索引结果，含体积预算与续查标记。"""

    items: tuple[IndexEntry, ...]
    next_cursor: str | None
    truncated: bool
    bytes_used: int
    budget_bytes: int

    def to_json(self) -> dict[str, object]:
        return {
            "items": [item.to_json() for item in self.items],
            "next_cursor": self.next_cursor,
            "truncated": self.truncated,
            "bytes_used": self.bytes_used,
            "budget_bytes": self.budget_bytes,
        }


@dataclass(frozen=True, slots=True)
class Profile:
    """简介：由正式 personal／general 条目有界聚合而成。

    **不是另一份事实源**：每一项都带 ``asset_id`` 与 ``revision``，可回查具体依据；
    简介本身不存正文，也不接受单独编辑——更正只能通过修订条目来体现。
    """

    sections: tuple[dict[str, object], ...]
    bytes_used: int
    budget_bytes: int
    truncated: bool

    def to_json(self) -> dict[str, object]:
        return {
            "sections": list(self.sections),
            "bytes_used": self.bytes_used,
            "budget_bytes": self.budget_bytes,
            "truncated": self.truncated,
        }


@dataclass(frozen=True, slots=True)
class BodyResult:
    """正文读取结果：显式带修订号与来源，便于调用方记录依据。"""

    asset_id: str
    revision: int
    partition: str
    title: str
    body: str
    source_id: str
    source_version: int
    published_state: str
    verification_state: str
    state: str
    body_truncated: bool
    # 谁在说这句话／验证到哪一步／依据是否仍有效（v13）。调用方转述正文时要把它们
    # 一并透出，否则「读到的内容」与「它的证据状态」在传播中失散（验收 V07、V15）。
    assertion_basis: str = AssertionBasis.UNKNOWN.value
    verification_scope: str | None = None
    has_invalidated_source: bool = False

    def to_json(self) -> dict[str, object]:
        return {
            "asset_id": self.asset_id,
            "revision": self.revision,
            "partition": self.partition,
            "title": self.title,
            "body": self.body,
            "body_truncated": self.body_truncated,
            "source": {"source_id": self.source_id, "source_version": self.source_version},
            "published_state": self.published_state,
            "verification_state": self.verification_state,
            "assertion_basis": self.assertion_basis,
            "verification_scope": self.verification_scope,
            "evidence_state": "invalidated" if self.has_invalidated_source else "current",
            "state": self.state,
        }


@dataclass(frozen=True, slots=True)
class ReferencePage:
    """来源或逐项引用的有界元信息页，不包含原文正文。"""

    items: tuple[dict[str, object], ...]
    next_cursor: str | None
    truncated: bool
    bytes_used: int
    budget_bytes: int = INDEX_MAX_BYTES

    def to_json(self) -> dict[str, object]:
        return {
            "items": list(self.items),
            "next_cursor": self.next_cursor,
            "truncated": self.truncated,
            "bytes_used": self.bytes_used,
            "budget_bytes": self.budget_bytes,
        }


@dataclass(frozen=True, slots=True)
class SubmitResult:
    """一次提交或裁定的结果。"""

    outcome: WriteOutcome
    asset_id: str
    revision: int
    partition: str
    requires_review: bool
    duplicate_candidates: tuple[dict[str, object], ...]

    def to_json(self) -> dict[str, object]:
        return {
            "status": self.outcome.status.value,
            "action": self.outcome.action,
            "asset_id": self.asset_id,
            "revision": self.revision,
            "reference": self.outcome.reference,
            "partition": self.partition,
            "requires_review": self.requires_review,
            "duplicate_candidates": list(self.duplicate_candidates),
            "event_id": self.outcome.event_id,
            "trace_id": self.outcome.trace_id,
        }


@dataclass(frozen=True, slots=True)
class FormalTextResult:
    """同一次读取取得的正式正文、正式基础和最新竞争修订。"""

    asset_id: str
    revision: int
    latest_revision: int
    body: str

    def to_json(self) -> dict[str, object]:
        return {
            "asset_id": self.asset_id,
            "revision": self.revision,
            "latest_revision": self.latest_revision,
            "body": self.body,
        }


class KnowledgeService:
    """共享知识的应用用例入口。"""

    def __init__(self, storage: StorageService) -> None:
        self._storage = storage

    @property
    def storage(self) -> StorageService:
        return self._storage

    # ---- 读取：简介 -------------------------------------------------------

    def profile(
        self,
        *,
        max_items: int = PROFILE_MAX_ITEMS,
        partitions: tuple[KnowledgePartition, ...] = (KnowledgePartition.PERSONAL,),
    ) -> Profile:
        """聚合简介：默认只取 **personal** 的正式、有效最新修订，总体积受预算约束。

        默认只聚合 personal（Codex 复核 R2）：简介是每轮对话的有限个人背景，通用知识
        应当按任务查索引取用，而不是常态注入。要一并查看 general，显式传入
        ``partitions``；这保留了「两区共用」的能力，同时不再把通用知识混进个人背景。

        每项带 ``verification_state`` 与 ``statement_type``，使未验证的推断不会被当成
        确定事实。超出预算时**截断并标记**，不静默丢弃。
        """
        if max_items <= 0:
            raise InvalidInputError("max_items must be positive")
        if not partitions:
            raise InvalidInputError("partitions must not be empty")
        candidates: list[tuple[KnowledgePartition, dict[str, object]]] = []
        with self._storage.open() as connection:
            repository = KnowledgeRepository(connection.raw)
            for partition in partitions:
                records, _ = _read_index_records(
                    repository=repository,
                    connection=connection.raw,
                    storage=self._storage,
                    partition=partition,
                    include_pending=False,
                    include_retired=False,
                    include_invalidated=False,
                    limit=max_items,
                    cursor=None,
                    query=None,
                    tag=None,
                )
                for record in records:
                    candidates.append(
                        (
                            partition,
                            {
                                "asset_id": record.asset_id,
                                "revision": record.revision,
                                "title": record.title,
                                "summary": record.summary,
                                "tags": list(record.tags),
                                "updated_at": record.created_at,
                                "verification_state": record.verification_state.value,
                                "statement_type": record.statement_type,
                                # 谁在说、验证到哪一步、依据是否仍有效都随简介保留：
                                # 简介是交给模型的背景，缺了这三项就会把修复方自测或
                                # 已撤回依据的内容当成确定事实使用（v13）。
                                "assertion_basis": record.assertion_basis.value,
                                "verification_scope": record.verification_scope,
                                "evidence_state": (
                                    "invalidated" if record.has_invalidated_source else "current"
                                ),
                            },
                        )
                    )
        return _fit_profile_budget(candidates=candidates, partitions=partitions)

    # ---- 读取：索引 -------------------------------------------------------

    def search_index(
        self,
        *,
        partition: KnowledgePartition | None = None,
        query: str | None = None,
        tag: str | None = None,
        limit: int | None = None,
        cursor: str | None = None,
        include_pending: bool = False,
        include_retired: bool = False,
        include_invalidated: bool = False,
    ) -> IndexPage:
        """索引查询：默认最多 5 条、只含已发布且有效的条目、**不含正文**。

        结果总量始终受 ``INDEX_MAX_BYTES`` 约束；截断时置 ``truncated`` 并给出可用的
        ``next_cursor``，使「续查」在预算受限时仍然成立。
        """
        resolved_limit = resolve_index_limit(limit)
        parsed_cursor = None if cursor is None else _Cursor.from_token(cursor)
        with self._storage.open() as connection:
            records, has_more = _read_index_records(
                repository=KnowledgeRepository(connection.raw),
                connection=connection.raw,
                storage=self._storage,
                partition=partition,
                include_pending=include_pending,
                include_retired=include_retired,
                include_invalidated=include_invalidated,
                limit=resolved_limit,
                cursor=parsed_cursor,
                query=query,
                tag=tag,
            )
        candidates = [_index_entry(record) for record in records]
        # 预算按**最终序列化结果**计量：只累加紧凑单项 JSON 会漏掉包装字段
        # （items／next_cursor／truncated／bytes_used／budget_bytes 本身），声明的上限
        # 就会小于真实响应（Codex 复核 R3；其残留成因见 _build_index_page）。
        return _fit_index_budget(
            candidates=candidates,
            has_next_page=has_more,
        )

    def read_body(self, asset_id: str, revision: int) -> BodyResult:
        """按 ID 与修订读取正文；超出字节上限时截断并标记。

        正文取自 ``asset_revision.statement``，来源定位一同返回，使调用方能记录
        「这次读了哪一版、来自哪份材料」。
        """
        if isinstance(revision, bool) or not isinstance(revision, int) or revision <= 0:
            raise InvalidInputError("revision 必须是正整数。")
        with self._storage.open() as connection:
            repository = KnowledgeRepository(connection.raw)
            record = repository.get_index_item(asset_id, revision)
            record = _source_checked_record(connection.raw, self._storage, record)
            statement = AssetRepository(connection.raw).get_revision(asset_id, revision).statement
        body, truncated = truncate_text(statement, max_bytes=BODY_MAX_BYTES)
        return BodyResult(
            asset_id=record.asset_id,
            revision=record.revision,
            partition=record.partition.value,
            title=record.title,
            body=body,
            source_id=record.source_id,
            source_version=record.source_version,
            published_state=record.published_state.value,
            verification_state=record.verification_state.value,
            state=record.entry_state.value,
            body_truncated=truncated,
            assertion_basis=record.assertion_basis.value,
            verification_scope=record.verification_scope,
            has_invalidated_source=record.has_invalidated_source,
        )

    def assemble(
        self,
        *,
        asset_id: str,
        candidate_body: str,
        changes: Sequence[CandidateChange],
        expected_base_revision: int | None = None,
    ) -> CandidateAssembly:
        """读正式全文，核对一份完整候选，返回差异与长期约束核对结果。

        这是「不能把增量直接交给全文替换入口」的落点：调用方必须交出**完整**候选正文
        与逐步差异，本用例自己从库里取正式全文做基准，因此调用方无法用一份自述代替
        真实基准（项目书 §2 第 3 条）。

        基准取**当前正式修订**（``is_current``）而不是最新修订：最新修订可能是别人刚提交
        的待审候选，拿它当基准会把「相对哪个正式版做的改动」搞错，差异清单随之失去意义。

        Args:
            asset_id: 目标条目。
            candidate_body: 调用方组装出的完整候选正文。
            changes: 本次变化清单，每条都带依据。
            expected_base_revision: 调用方以为的正式基准修订；与当前正式修订不符时报冲突，
                使「基于旧版组装」不会被静默接受（不会拿新正文去对一个旧基准）。

        Raises:
            InvalidInputError: 条目未知、尚无正式修订，或候选与差异不满足核对要求。
            RevisionConflictError: 基准修订与当前正式修订不符。
        """
        base_revision, base_body = self._current_formal_text(asset_id)
        if expected_base_revision is not None and expected_base_revision != base_revision:
            raise RevisionConflictError(
                f"基准修订不符：调用方基于 r{expected_base_revision}，"
                f"当前正式修订是 r{base_revision}。请重读正文后重新组装。"
            )
        return assemble_candidate(
            base_revision=base_revision,
            base_body=base_body,
            candidate_body=candidate_body,
            changes=changes,
        )

    def retag(
        self,
        *,
        context: WriteContext,
        key: IdempotencyKey,
        asset_id: str,
        tags: tuple[str, ...],
        expected_revision: int,
        expected_formal_revision: int,
        title: str | None = None,
        summary: str | None = None,
        allow_blocking_candidates: bool = False,
        now: str | None = None,
    ) -> SubmitResult:
        """只改标签（以及可选的标题／摘要），正文、来源、角色与引用原样保留。

        为什么单独做一条命令而不复用 ``submit``：``submit`` 会为新修订重新登记一份
        正文来源，同一段正文就会在来源表里出现第二个版本号——那正是「不另建正文副本」
        要避免的事。本命令让新修订**直接沿用正式修订的来源版本**，因此角色、逐项引用
        与字符定位都天然保持有效，不需要重新定位，也不会把旧坐标强行搬到改写过的地方。

        元信息变更仍形成一条新修订并留痕：旧修订的标签不被就地覆盖，因此「整理前是哪
        个标签」永远可回查（验收 V10、V13）。标签本身不是结论，正文与依据都不动。

        **为什么默认拒绝存在待审候选的条目**：整理会把正式修订推进到新编号，而批准
        要求候选的正式基础仍等于当前正式修订。实测后果是这些候选永久无法批准（只剩
        驳回），而整理标签与候选裁定之间并无业务冲突。因此默认拒绝并报出候选号，由
        调用方先裁定或显式 ``allow_blocking_candidates=True`` 承担该后果——不静默让
        别人的提案失效（属于「不能因为一次整理就没收既有提案」）。
        """
        if not tags:
            raise InvalidInputError("标签变更须至少给出一个标签；清空标签请显式传空计划。")
        context.require(Capability.WRITE)
        # 这里只读取构造载荷所需的正文与状态，**不做版本校验**：校验必须发生在写入事务
        # 内、且在同键幂等判定之后。否则原样重发同一请求会先撞上「最新修订已前移」，
        # 得到 REVISION_CONFLICT 而不是 reused——重试语义就断了（与 submit 不一致）。
        with self._storage.open() as connection:
            repository = KnowledgeRepository(connection.raw)
            entry = repository.find_entry(asset_id)
            if entry is None:
                raise InvalidInputError(f"未知条目：{asset_id}")
            formal = AssetRepository(connection.raw).find_current_published_revision(asset_id)
            if formal is None:
                raise InvalidInputError(f"条目 {asset_id} 还没有正式修订，无法只改标签。")
            current = repository.get_index_item(asset_id, formal.revision)

        metadata = KnowledgeMetadata(
            title=current.title if title is None else title,
            summary=current.summary if summary is None else summary,
            tags=tags,
        )
        outcome = WriteCoordinator(self._storage).publish_asset_revision(
            context=context,
            key=key,
            asset_id=asset_id,
            kind=AssetKind.KNOWLEDGE,
            statement=formal.statement,
            # 沿用正式修订的来源版本：正文一字未改，因此不需要第二份来源、也不重定位引用。
            source_id=formal.source_id,
            source_version=formal.source_version,
            expected_revision=expected_revision,
            expected_formal_revision=expected_formal_revision,
            published_state=PublishedState.PUBLISHED,
            verification_state=VerificationState(current.verification_state),
            statement_type=StatementType(current.statement_type),
            scope=entry.partition.value,
            knowledge_metadata=metadata,
            partition=entry.partition,
            assertion_basis=AssertionBasis(current.assertion_basis),
            verification_scope=current.verification_scope,
            metadata_only=True,
            allow_blocking_candidates=allow_blocking_candidates,
            now=now,
        )
        return SubmitResult(
            outcome=outcome,
            asset_id=asset_id,
            revision=outcome.revision,
            partition=entry.partition.value,
            requires_review=False,
            duplicate_candidates=(),
        )

    def formal_text(self, asset_id: str) -> tuple[int, str]:
        """返回当前**正式**修订号与完整正文，供调用方组装候选。

        与 ``read_body`` 的区别：``read_body`` 可按任意历史修订读取（回查用），本方法
        只给「当前正式版」，因为组装差异必须相对正式版才有意义。
        """
        snapshot = self.formal_snapshot(asset_id)
        return snapshot.revision, snapshot.body

    def formal_snapshot(self, asset_id: str) -> FormalTextResult:
        """在同一读取连接返回正式全文和两种基础修订。"""
        with self._storage.open() as connection:
            if KnowledgeRepository(connection.raw).find_entry(asset_id) is None:
                raise InvalidInputError(f"未知条目：{asset_id}")
            assets = AssetRepository(connection.raw)
            snapshot = assets.find_formal_snapshot(asset_id)
            if snapshot is None:
                raise InvalidInputError(
                    f"条目 {asset_id} 还没有正式（published）修订，无法构造完整候选。"
                )
            current, latest = snapshot
            return FormalTextResult(asset_id, current.revision, latest, current.statement)

    def _current_formal_text(self, asset_id: str) -> tuple[int, str]:
        """读取当前正式修订号与正文；没有正式修订时明确报错。"""
        return self.formal_text(asset_id)

    def revision_sources(self, asset_id: str, revision: int) -> tuple[dict[str, object], ...]:
        """列出某修订引用的全部来源及其证据角色与当前有效性。

        没有登记过角色的来源按 ``supporting`` 回显并标 ``role_recorded=false``：
        把「没登记」显示成某个具体角色，会让人以为当初判断过（docs/PYTHON_STYLE.md 第 3 节）。
        """
        result: list[dict[str, object]] = []
        cursor = None
        while True:
            page = self.source_page(asset_id, revision, limit=INDEX_MAX_LIMIT, cursor=cursor)
            result.extend(page.items)
            if page.next_cursor is None:
                break
            cursor = page.next_cursor
        return tuple(result)

    def source_page(
        self,
        asset_id: str,
        revision: int,
        *,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> ReferencePage:
        """有界读取材料定位、证据角色和已知上游；显式修订保留失效历史。"""
        _require_read_revision(revision)
        resolved_limit = resolve_index_limit(limit)
        after = None if cursor is None else _source_cursor_from_token(cursor)
        with self._storage.open() as connection:
            repository = KnowledgeRepository(connection.raw)
            repository.get_index_item(asset_id, revision)
            links = repository.list_revision_source_links(
                asset_id, revision, limit=resolved_limit, after=after
            )
            candidates: list[tuple[dict[str, object], str]] = []
            for link in links[:resolved_limit]:
                inspection = inspect_source(
                    connection=connection.raw, storage=self._storage, link=link
                )
                role = repository.find_revision_source_role(
                    asset_id, revision, link.source_id, link.source_version
                )
                metadata = _source_metadata(inspection)
                metadata.update(
                    {
                        "role": role.role.value
                        if role is not None
                        else EvidenceRole.SUPPORTING.value,
                        "role_recorded": role is not None,
                        "note": role.note if role is not None else None,
                    }
                )
                if (
                    not inspection.upstream
                    and role is not None
                    and role.role in {EvidenceRole.SUMMARY, EvidenceRole.UNRESOLVED}
                ):
                    metadata["upstream_state"] = "unresolved"
                candidates.append((metadata, _source_cursor_to_token(link)))
        return _fit_reference_budget(
            key="sources", candidates=candidates, has_more=len(links) > resolved_limit
        )

    def citation_page(
        self,
        asset_id: str,
        revision: int,
        *,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> ReferencePage:
        """有界读取结论与原文的字符定位；正文另按确切修订读取。"""
        _require_read_revision(revision)
        resolved_limit = resolve_index_limit(limit)
        after = 0
        if cursor is not None:
            if (
                len(cursor) > 3
                or not cursor.isascii()
                or not cursor.isdigit()
                or not 1 <= int(cursor) <= MAX_CITATIONS
            ):
                raise InvalidInputError("引用续查令牌必须是正整数 ordinal。")
            after = int(cursor)
        with self._storage.open() as connection:
            repository = KnowledgeRepository(connection.raw)
            repository.get_index_item(asset_id, revision)
            records = tuple(
                record
                for record in repository.list_revision_citations(asset_id, revision)
                if record.ordinal > after
            )
            candidates: list[tuple[dict[str, object], str]] = []
            for record in records[:resolved_limit]:
                inspection = inspect_source(
                    connection=connection.raw,
                    storage=self._storage,
                    link=SourceLinkRecord(record.source_id, record.source_version),
                )
                metadata = record.to_input().to_json()
                metadata.update(
                    {
                        "ordinal": record.ordinal,
                        "source_locator": (
                            inspection.text.locator if inspection.text is not None else None
                        ),
                        "locator_resolved": inspection.locator_resolved,
                        "evidence_state": "current" if inspection.active else "invalidated",
                    }
                )
                candidates.append((metadata, str(record.ordinal)))
        return _fit_reference_budget(
            key="citations", candidates=candidates, has_more=len(records) > resolved_limit
        )

    def change_page(
        self,
        asset_id: str,
        revision: int,
        *,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> ReferencePage:
        """按所选修订读回已保存的差异及依据，不重算或替换提交时的记录。"""
        _require_read_revision(revision)
        resolved_limit = resolve_index_limit(limit)
        after = 0
        if cursor is not None:
            if (
                len(cursor) > 19
                or not cursor.isascii()
                or not cursor.isdigit()
                or not 1 <= int(cursor) < 2**63
            ):
                raise InvalidInputError("差异续查令牌必须是有效的正整数 ordinal。")
            after = int(cursor)
        with self._storage.open() as connection:
            repository = KnowledgeRepository(connection.raw)
            repository.get_index_item(asset_id, revision)
            selected = AssetRepository(connection.raw).get_revision(asset_id, revision)
            records = repository.list_candidate_changes(
                asset_id, revision, limit=resolved_limit + 1, after_ordinal=after
            )
        candidates: list[tuple[dict[str, object], str]] = [
            (
                {
                    "ordinal": record.ordinal,
                    "kind": record.change_kind.value,
                    "anchor": record.anchor,
                    "replacement": record.replacement,
                    "basis": record.basis,
                    "recorded_at": record.recorded_at,
                    "formal_base_revision": selected.formal_base_revision,
                    "base_revision": selected.base_revision,
                },
                str(record.ordinal),
            )
            for record in records[:resolved_limit]
        ]
        return _fit_reference_budget(
            key="changes", candidates=candidates, has_more=len(records) > resolved_limit
        )

    def affected_by_source(self, *, source_id: str, source_version: int) -> tuple[IndexEntry, ...]:
        """列出引用了某来源版本的知识修订（含待审与已停用）。"""
        if not source_id.strip():
            raise InvalidInputError("source_id 不能为空。")
        if isinstance(source_version, bool) or not isinstance(source_version, int):
            raise InvalidInputError("source_version 必须是整数。")
        if source_version <= 0:
            raise InvalidInputError("source_version 必须是正整数。")
        with self._storage.open() as connection:
            records = KnowledgeRepository(connection.raw).list_affected_by_source(
                source_id=source_id, source_version=source_version
            )
            records = tuple(
                _source_checked_record(connection.raw, self._storage, record) for record in records
            )
        return tuple(_index_entry(record) for record in records)

    def source_upstreams(
        self, *, source_id: str, source_version: int
    ) -> tuple[dict[str, object], ...]:
        """读取一份材料声明（或被声明）的上游关系，供汇编材料追溯用。

        与 ``sources`` 的区别：``sources`` 按**知识修订**列出其引用的材料，而汇编材料
        常常本身只是一个来源版本（未成为知识条目）。本方法直接按来源版本回答两个方向：
        它派生于哪些上游、以及哪些材料把它当作上游——后者是「上游更正后要重核哪些
        派生内容」的入口。
        """
        if not source_id.strip():
            raise InvalidInputError("source_id 不能为空。")
        if isinstance(source_version, bool) or not isinstance(source_version, int):
            raise InvalidInputError("source_version 必须是整数。")
        if source_version <= 0:
            raise InvalidInputError("source_version 必须是正整数。")
        with self._storage.open() as connection:
            repository = SourceRepository(connection.raw)
            # 材料必须存在：给未知来源返回空关系会把它伪装成「没有上游」，而不是「不存在」。
            repository.get_source(source_id, source_version)
            upstream = repository.list_upstream_links(
                source_id=source_id, source_version=source_version
            )
            downstream = repository.list_downstream_links(
                parent_source_id=source_id, parent_source_version=source_version
            )
            items: list[dict[str, object]] = []
            for link in upstream:
                inspection = inspect_source(
                    connection=connection.raw,
                    storage=self._storage,
                    link=SourceLinkRecord(link.parent_source_id, link.parent_source_version),
                )
                items.append(
                    {
                        "direction": "upstream",
                        "source": {
                            "source_id": link.parent_source_id,
                            "source_version": link.parent_source_version,
                        },
                        "note": link.note,
                        "recorded_at": link.recorded_at,
                        "evidence_state": "active" if inspection.active else "invalidated",
                        "upstream_state": inspection.upstream_state,
                        "display_name": inspection.source.display_name,
                    }
                )
            for link in downstream:
                # 下游材料自身的有效性必须真的查出来，不能硬编码为有效：把「没查过」
                # 显示成一个具体状态，会让人以为当初判断过（Python 规范第 3 节）。
                child = inspect_source(
                    connection=connection.raw,
                    storage=self._storage,
                    link=SourceLinkRecord(link.source_id, link.source_version),
                )
                items.append(
                    {
                        "direction": "downstream",
                        "source": {
                            "source_id": link.source_id,
                            "source_version": link.source_version,
                        },
                        "note": link.note,
                        "recorded_at": link.recorded_at,
                        "evidence_state": "active" if child.active else "invalidated",
                        "upstream_state": child.upstream_state,
                        "display_name": child.source.display_name,
                    }
                )
        return tuple(items)

    def link_upstream(
        self,
        *,
        context: WriteContext,
        key: IdempotencyKey,
        source_id: str,
        source_version: int,
        parents: tuple[SourceUpstreamInput, ...],
        now: str | None = None,
    ) -> WriteOutcome:
        """为汇编材料等多来源派生内容登记多个已声明上游（v17）。

        只写关系表：正文、修订、发布状态与验证状态都不变，因此「先登记材料、核对完
        逐项来源再补关系」不会制造第二份正文，也不会把核对结论写进被追溯的原文。
        """
        if not source_id.strip():
            raise InvalidInputError("source_id 不能为空。")
        return WriteCoordinator(self._storage).link_upstream(
            context=context,
            key=key,
            source_id=source_id,
            source_version=source_version,
            parents=parents,
            now=now,
        )

    def set_source_state(
        self,
        *,
        context: WriteContext,
        key: IdempotencyKey,
        source_id: str,
        source_version: int,
        invalidated: bool,
        reason: str,
        now: str | None = None,
    ) -> WriteOutcome:
        """把一个来源版本标为失效或恢复有效。

        **不删除任何修订、正文或历史定位**：回查仍要能回到当时的依据。改变的是
        「它能否继续作为当前有效依据」——检索、简介与正文读取都会随 ``evidence_state``
        反映出来（验收 V08、V11）。

        恢复（``invalidated=False``）同样留痕：一次误判的撤回也需要可回退，且要说清
        是依据什么恢复的。
        """
        if not source_id.strip():
            raise InvalidInputError("source_id 不能为空。")
        if isinstance(source_version, bool) or not isinstance(source_version, int):
            raise InvalidInputError("source_version 必须是整数。")
        if source_version <= 0:
            raise InvalidInputError("source_version 必须是正整数。")
        if not reason.strip():
            # 撤回依据是判断的一部分：没有它，之后无法区分「材料被证伪」与「操作失误」。
            raise InvalidInputError("来源失效或恢复必须给出依据（reason）。")
        context.require(Capability.WRITE)
        target = SourceState.INVALIDATED if invalidated else SourceState.ACTIVE

        def _mutate(connection: sqlite3.Connection, timestamp: str) -> MutationResult:
            repository = KnowledgeRepository(connection)
            # 来源必须真实存在：给一个不存在的来源打标记会产出一条永远无人引用的状态行。
            SourceRepository(connection).get_source(source_id, source_version)
            repository.set_source_state(
                SourceStateRecord(
                    source_id=source_id,
                    source_version=source_version,
                    state=target,
                    reason=reason,
                    changed_at=timestamp,
                    subject_id=context.subject_id,
                )
            )
            # 受影响资产逐个留痕：主事件的主体是来源，而 ``history --asset-id`` 只读
            # REVISION／ASSET 两类事件。不给每个受影响资产补一条事件，这次撤回就会在
            # 该资产的历史里**完全消失**——正是「只查一类会让关键变更消失」的同一种失败
            # （验收 V08、V11：受影响资产可追溯）。按资产去重，同一资产只留一条。
            affected_assets = sorted(
                {
                    item.asset_id
                    for item in repository.list_affected_by_source(
                        source_id=source_id, source_version=source_version
                    )
                }
            )
            return MutationResult(
                entity_id=source_id,
                revision=source_version,
                subject_kind=SubjectKind.SOURCE,
                detail=f"source_state={target.value}",
                extra_events=tuple(
                    AdditionalAuditEvent(
                        action=INVALIDATE_SOURCE_ACTION if invalidated else RESTORE_SOURCE_ACTION,
                        subject_kind=SubjectKind.ASSET,
                        subject_id=asset_id,
                        subject_version=None,
                        detail=f"source={source_id} v{source_version} state={target.value}",
                    )
                    for asset_id in affected_assets
                ),
            )

        return WriteCoordinator(self._storage).apply_mutation(
            context=context,
            key=key,
            action=INVALIDATE_SOURCE_ACTION if invalidated else RESTORE_SOURCE_ACTION,
            payload=WritePayload(
                target_kind="source",
                target_id=source_id,
                expected_revision=source_version,
                fields=(("state", target.value), ("reason", reason)),
            ),
            mutate=_mutate,
            now=now,
        )

    def pending(self, *, limit: int = 20) -> tuple[IndexEntry, ...]:
        """列出待裁定的候选修订（按最近变化排序）。"""
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise InvalidInputError("limit 必须是正整数。")
        with self._storage.open() as connection:
            records = KnowledgeRepository(connection.raw).list_pending(limit=limit)
            records = tuple(
                _source_checked_record(connection.raw, self._storage, record) for record in records
            )
        return tuple(_index_entry(record) for record in records)

    def history(
        self, *, asset_id: str, limit: int = 20, after: int | None = None
    ) -> tuple[dict[str, object], ...]:
        """按单调序号读取某资产的完整审计历史（有界）。

        同时读取 ``REVISION`` 与 ``ASSET`` 两类事件：修订、裁定留痕记为前者，停用／
        恢复记为后者，但它们的 ``subject_id`` 都是同一个 ``asset_id``。只查一类会让
        「停用」这类关键状态变更在历史里消失（详见仓储层的说明）。
        """
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise InvalidInputError("limit 必须是正整数。")
        cursor = None if after is None else HistoryCursor(sequence=after)
        with self._storage.open() as connection:
            page = AuditRepository(connection.raw).read_subject_history_page(
                subject_kinds=(SubjectKind.REVISION, SubjectKind.ASSET),
                subject_id=asset_id,
                limit=limit,
                after=cursor,
            )
        return tuple(
            {
                "sequence": event.sequence,
                "occurred_at": event.occurred_at,
                "action": event.action,
                "revision": event.subject_version,
                "detail": event.detail,
            }
            for event in page.events
        )

    # ---- 写入：提交与更正 -------------------------------------------------

    def submit(
        self,
        *,
        context: WriteContext,
        key: IdempotencyKey,
        asset_id: str,
        partition: KnowledgePartition,
        origin: KnowledgeOrigin,
        metadata: KnowledgeMetadata,
        body: str,
        source_display_name: str,
        source_origin_uri: str | None = None,
        expected_revision: int | None = None,
        expected_formal_revision: int | None = None,
        supersedes_revision: int | None = None,
        statement_type: StatementType = StatementType.FACT,
        assertion_basis: AssertionBasis = AssertionBasis.UNKNOWN,
        verification_scope: str | None = None,
        changes: Sequence[CandidateChange] = (),
        evidence_roles: tuple[EvidenceRoleRecordInput, ...] = (),
        citations: tuple[EvidenceCitationInput, ...] = (),
        now: str | None = None,
    ) -> SubmitResult:
        """提交一条知识：登记来源 + 写入修订（元信息同事务），据规则决定是否待审。

        「是否需要审核」由 ``requires_review`` 推导：新推断与更正**即使调用方持有
        REVIEW 能力也必须待审**。能力只决定能否裁定，不决定能否跳过审核。

        已有正式全文的正文更新必须给出完整差异。写协调器在幂等复用之后、同一写事务
        内核对全文、正式基础和来源；不能省略差异清单绕过核对。

        ``assertion_basis`` 是 ``independent`` 且 ``verification_scope`` 为空时会被拒绝：
        「独立验证通过」必须说明验证范围，否则它与「自测通过」在记录上无从区分
        （验收 V07、V15）。
        """
        if not body.strip():
            raise InvalidInputError("正文不能为空。")
        if not source_display_name.strip():
            raise InvalidInputError("来源名称不能为空。")
        if assertion_basis is AssertionBasis.INDEPENDENT and not (verification_scope or "").strip():
            raise InvalidInputError(
                "声明独立验证（independent）时必须给出 verification_scope，"
                "说明验证覆盖的范围／环境。"
            )
        if verification_scope is not None and not verification_scope.strip():
            raise InvalidInputError("verification_scope 不能为空串；未提供时省略该参数。")
        context.require(Capability.WRITE)
        if supersedes_revision is not None and expected_revision is None:
            raise InvalidInputError("更正必须给出目标条目的 expected_revision。")

        pending = requires_review(
            origin=origin,
            supersedes_revision=supersedes_revision,
            has_content_revision=any(
                change.kind in {CandidateChangeKind.MODIFIED, CandidateChangeKind.REMOVED}
                for change in changes
            ),
        )
        # 直接发布（忠实且无冲突）需要 ``INGEST``；待审写入不需要发布能力。
        # 具体的能力检查由 ``publish_asset_revision`` 统一执行，避免同一规则两处维护。
        published_state = PublishedState.PENDING_REVIEW if pending else PublishedState.PUBLISHED

        with self._storage.open() as connection:
            existing = KnowledgeRepository(connection.raw).find_entry(asset_id)
        if existing is not None and existing.partition is not partition:
            raise InvalidInputError(
                f"条目 {asset_id} 已属于 {existing.partition.value} 分区，不能改为 "
                f"{partition.value}。"
            )

        writer = WriteCoordinator(self._storage)
        # 既有种类不匹配时必须在登记来源之前失败：否则一次注定被拒的提交会先留下
        # 来源、来源审计与来源幂等记录。权威校验仍在写事务内（见写协调器）。
        writer.require_matching_asset_kind(asset_id=asset_id, requested_kind=AssetKind.KNOWLEDGE)
        source_outcome = writer.register_source(
            context=context,
            key=IdempotencyKey(context.subject_id, REGISTER_SOURCE_ACTION, f"{key.scope}-source"),
            source_id=f"knowledge-source-{asset_id}",
            display_name=source_display_name,
            payload=body.encode("utf-8"),
            origin_uri=source_origin_uri,
            now=now,
        )
        outcome = writer.publish_asset_revision(
            context=context,
            key=IdempotencyKey(context.subject_id, PUBLISH_ASSET_ACTION, f"{key.scope}-revision"),
            asset_id=asset_id,
            kind=AssetKind.KNOWLEDGE,
            statement=body,
            source_id=f"knowledge-source-{asset_id}",
            source_version=source_outcome.revision,
            expected_revision=expected_revision,
            expected_formal_revision=expected_formal_revision,
            published_state=published_state,
            verification_state=VerificationState.UNVERIFIED,
            statement_type=statement_type,
            scope=partition.value,
            knowledge_metadata=metadata,
            partition=partition,
            assertion_basis=assertion_basis,
            verification_scope=verification_scope,
            candidate_changes=tuple(changes),
            evidence_roles=evidence_roles,
            citations=citations,
            now=now,
        )
        duplicates = self._duplicate_candidates(
            partition=partition, summary=metadata.summary, exclude_asset_id=asset_id
        )
        return SubmitResult(
            outcome=outcome,
            asset_id=asset_id,
            revision=outcome.revision,
            partition=partition.value,
            requires_review=pending,
            duplicate_candidates=duplicates,
        )

    # ---- 写入：裁定与停用 -------------------------------------------------

    def review(
        self,
        *,
        context: WriteContext,
        key: IdempotencyKey,
        asset_id: str,
        revision: int,
        decision: ReviewDecision,
        reason: str,
        now: str | None = None,
    ) -> SubmitResult:
        """裁定一个待审修订：批准则另写正式修订，驳回则只留裁定痕迹。

        **批准不改动待审修订本身**，而是把它的内容作为新修订写入并置为 current。
        因此整个过程中原正式版本始终是 current（除非新修订提交成功），发布中断不会
        让条目失去正式版本；待审修订作为证据也仍然可回查。

        两处刻意的顺序与位置（Codex 复核 S2／S3）：

        - **不在这里拒绝「已有裁定」**。同键同载荷的成功裁定必须先走幂等复用，否则
          原样重发会得到「已有裁定记录」错误而不是 ``reused``，重试语义就断了。
          「未裁定」的权威校验放在**写事务内**。
        - 那个校验之所以必须在事务内：事务外查询与写入之间有窗口，两个并发裁定可以
          各自读到「未裁定」后都提交，同一修订同时留下批准与驳回。事务内复核 +
          ``ux_knowledge_review_one_decision`` 唯一索引才能挡住（见迁移 v12）。
        """
        if not reason.strip():
            raise InvalidInputError("裁定必须给出依据。")
        context.require(Capability.REVIEW)
        # 事务外只读一次，用于构造载荷并给出「修订不存在／非待审」的快速失败；
        # 「是否已被裁定」不在这里判断，留给事务内。
        with self._storage.open() as connection:
            repository = KnowledgeRepository(connection.raw)
            record = repository.get_index_item(asset_id, revision)
            state = repository.find_revision_with_state(asset_id, revision)
            statement = ""
            title = ""
            summary = ""
            tags: tuple[str, ...] = ()
            changes: tuple[CandidateChange, ...] = ()
            evidence_roles: tuple[EvidenceRoleRecordInput, ...] = ()
            citations: tuple[EvidenceCitationInput, ...] = ()
            summary_refresh: SummaryRefreshInput | None = None
            formal_base: int | None = None
            if decision is ReviewDecision.APPROVED:
                candidate = AssetRepository(connection.raw).get_revision(asset_id, revision)
                statement = candidate.statement
                formal_base = candidate.formal_base_revision
                title, summary = repository.get_revision_metadata(asset_id, revision)
                tags = repository.revision_tags(asset_id, revision)
                changes = tuple(
                    CandidateChange(item.change_kind, item.anchor, item.replacement, item.basis)
                    for item in repository.list_candidate_changes(asset_id, revision)
                )
                evidence_roles = tuple(
                    EvidenceRoleRecordInput(
                        item.source_id, item.source_version, item.role, item.note
                    )
                    for item in repository.list_revision_source_roles(asset_id, revision)
                )
                citations = tuple(
                    item.to_input()
                    for item in repository.list_revision_citations(asset_id, revision)
                )
                summary_record = SummaryRepository(connection.raw).find_revision(asset_id, revision)
                if summary_record is not None:
                    summary_refresh = summary_record.to_input()
        if state is None:
            raise InvalidInputError(f"修订不存在：{asset_id} r{revision}")
        published_state, _decided = state
        if published_state != PublishedState.PENDING_REVIEW.value:
            raise InvalidInputError(f"修订 {asset_id} r{revision} 不是待审状态，无需裁定。")

        writer = WriteCoordinator(self._storage)
        if decision is ReviewDecision.APPROVED:
            # 裁定留痕通过 review_decision 与正式修订**同一事务**提交。写成两次事务会
            # 在中断时留下「修订已发布、裁定无留痕」，且被裁定的待审修订会因为不再是
            # 最大修订而从待审列表消失，既不能批准也不能驳回（见 ReviewDecisionRecordInput）。
            #
            # 基础修订用**当前最新修订**而不是被裁定的候选号：候选可以是较早的待审
            # 提案（同时存在 r2、r3 时批准 r2），而版本竞争只关心「当前最新修订之后
            # 没有并发写入」。拿候选号当基础会让较早候选永远无法批准（Codex R1）。
            outcome = writer.publish_asset_revision(
                context=context,
                key=IdempotencyKey(context.subject_id, PUBLISH_ASSET_ACTION, key.scope),
                asset_id=asset_id,
                kind=AssetKind.KNOWLEDGE,
                statement=statement,
                source_id=record.source_id,
                source_version=record.source_version,
                expected_revision=_latest_revision(self._storage, asset_id),
                expected_formal_revision=formal_base,
                # 指纹用被裁定的候选号而不是派生出来的最新修订号，否则同键重试会因为
                # 基础修订已在首次调用中推进而被判成「同键异载荷」（Codex S2）。
                fingerprint_expected_revision=revision,
                published_state=PublishedState.PUBLISHED,
                verification_state=record.verification_state,
                statement_type=StatementType(record.statement_type),
                scope=record.scope,
                knowledge_metadata=KnowledgeMetadata(title=title, summary=summary, tags=tags),
                partition=KnowledgePartition(record.partition.value),
                assertion_basis=record.assertion_basis,
                verification_scope=record.verification_scope,
                candidate_changes=changes,
                evidence_roles=evidence_roles,
                citations=citations,
                summary_refresh=summary_refresh,
                review_decision=ReviewDecisionRecordInput(
                    reviewed_revision=revision,
                    decision=decision,
                    reason=reason,
                    subject_id=context.subject_id,
                    audit_action=REVIEW_APPROVE_ACTION,
                ),
                now=now,
            )
        else:
            # 驳回不产生正式修订：裁定留痕单独提交，此时不存在「修订与留痕不同步」
            # 的风险，因为本次动作只写留痕、不改动任何修订。
            outcome = writer.apply_mutation(
                context=context,
                key=IdempotencyKey(context.subject_id, REVIEW_REJECT_ACTION, key.scope),
                action=REVIEW_REJECT_ACTION,
                payload=WritePayload(
                    target_kind="knowledge_revision",
                    target_id=asset_id,
                    expected_revision=revision,
                    fields=(("decision", decision.value), ("reason", reason)),
                ),
                mutate=lambda connection, timestamp: _reject_revision(
                    connection=connection,
                    asset_id=asset_id,
                    revision=revision,
                    reason=reason,
                    subject_id=context.subject_id,
                    timestamp=timestamp,
                ),
                now=now,
            )
        return SubmitResult(
            outcome=outcome,
            asset_id=asset_id,
            revision=outcome.revision,
            partition=record.partition.value,
            requires_review=False,
            duplicate_candidates=(),
        )

    def set_state(
        self,
        *,
        context: WriteContext,
        key: IdempotencyKey,
        asset_id: str,
        retired: bool,
        now: str | None = None,
    ) -> WriteOutcome:
        """停用或恢复一个条目（对当前状态的比对设置）。

        停用只改生命周期状态，**不删除任何修订或正文**：简介与索引立即不再引用它，
        但历史仍可回查，也可随时恢复。

        幂等载荷只含**请求本身**（目标状态），不含执行时读到的 ``previous_state``。
        把随每次执行变化的当前状态放进指纹会造成两个相反的错误：同一请求的原样重试
        被误判为「同键异载荷」而报冲突，而「停用→恢复→再停用」又会与第一次停用算出
        同一个指纹、被当成重试而**静默跳过**（表现为返回成功但状态没变）。
        请求级 idempotency key 由入口提供；省略时入口为每次调用生成新键，因此「再次
        停用」是新操作而不是上一次的重试（docs/EXTENSION_CONTRACTS.md 第 2 节）。
        """
        context.require(Capability.WRITE)
        target = KnowledgeState.RETIRED if retired else KnowledgeState.ACTIVE
        action = RETIRE_ACTION if retired else RESTORE_ACTION
        # 状态变更同样走唯一写入闭环：它改变检索结果，属正式变更而不是展示偏好。
        return WriteCoordinator(self._storage).apply_mutation(
            context=context,
            key=key,
            action=action,
            payload=WritePayload(
                target_kind="knowledge_entry",
                target_id=asset_id,
                expected_revision=None,
                fields=(("state", target.value),),
            ),
            mutate=lambda connection, timestamp: _apply_state(
                connection=connection, asset_id=asset_id, target=target, timestamp=timestamp
            ),
            now=now,
        )

    # ---- 内部 -------------------------------------------------------------

    def _duplicate_candidates(
        self,
        *,
        partition: KnowledgePartition,
        summary: str,
        exclude_asset_id: str,
    ) -> tuple[dict[str, object], ...]:
        """提交后回显同分区的相近正式条目，供调用方决定是否合并来源。

        排除刚写入的条目自身，否则新条目必然命中自己并占掉一个候选位。
        """
        with self._storage.open() as connection:
            records = KnowledgeRepository(connection.raw).find_duplicate_candidates(
                partition=partition,
                summary=summary,
                limit=DEDUP_CANDIDATE_LIMIT,
                exclude_asset_id=exclude_asset_id,
            )
        return tuple(
            {
                "asset_id": record.asset_id,
                "revision": record.revision,
                "title": record.title,
                "summary": record.summary,
            }
            for record in records
        )


def _require_read_revision(revision: int) -> None:
    if isinstance(revision, bool) or not isinstance(revision, int) or revision <= 0:
        raise InvalidInputError("revision 必须是正整数。")


def _source_checked_record(
    connection: sqlite3.Connection, storage: StorageService, record: KnowledgeRevisionRecord
) -> KnowledgeRevisionRecord:
    return replace(
        record,
        has_invalidated_source=record.has_invalidated_source
        or revision_has_invalidated_source(
            connection=connection,
            storage=storage,
            asset_id=record.asset_id,
            revision=record.revision,
        ),
    )


def _read_index_records(
    *,
    repository: KnowledgeRepository,
    connection: sqlite3.Connection,
    storage: StorageService,
    partition: KnowledgePartition | None,
    include_pending: bool,
    include_retired: bool,
    include_invalidated: bool,
    limit: int,
    cursor: _Cursor | None,
    query: str | None,
    tag: str | None,
) -> tuple[tuple[KnowledgeRevisionRecord, ...], bool]:
    """过滤失效依据后继续读取键集页，不让无效条目挡住后面的有效结果。"""
    selected: list[KnowledgeRevisionRecord] = []
    current_cursor = cursor
    while len(selected) <= limit:
        records, next_cursor = repository.list_index(
            partition=partition,
            include_pending=include_pending,
            include_retired=include_retired,
            include_invalidated=include_invalidated,
            limit=INDEX_MAX_LIMIT,
            cursor=current_cursor,
            query=query,
            tag=tag,
        )
        for record in records:
            checked = _source_checked_record(connection, storage, record)
            if include_invalidated or not checked.has_invalidated_source:
                selected.append(checked)
                if len(selected) > limit:
                    break
        if len(selected) > limit or next_cursor is None:
            break
        current_cursor = next_cursor
    return tuple(selected[:limit]), len(selected) > limit


def _source_metadata(inspection: SourceInspection) -> dict[str, object]:
    source = inspection.source
    return {
        "source": {"source_id": source.source_id, "source_version": source.source_version},
        "display_name": source.display_name,
        "origin_uri": source.origin_uri,
        "occurred_at": source.occurred_at,
        "occurred_at_known": source.occurred_at_known,
        "mentioned_at": source.mentioned_at,
        "imported_at": source.imported_at,
        "source_locator": inspection.text.locator if inspection.text is not None else None,
        "locator_resolved": inspection.locator_resolved,
        "source_state": inspection.state.value,
        "source_sensitivity": source.sensitivity.value,
        "has_restricted_source": inspection.has_restricted_source,
        "source_state_reason": inspection.state_reason,
        "evidence_state": "active" if inspection.active else "invalidated",
        "derived_from": (
            {
                "source_id": source.derived_from_source_id,
                "source_version": source.derived_from_source_version,
            }
            if source.derived_from_source_id is not None
            or source.derived_from_source_version is not None
            else None
        ),
        "known_upstream": [
            {"source_id": link.source_id, "source_version": link.source_version}
            for link in inspection.upstream[:INDEX_MAX_LIMIT]
        ],
        "upstream_truncated": len(inspection.upstream) > INDEX_MAX_LIMIT,
        "upstream_state": inspection.upstream_state,
    }


def _source_cursor_to_token(link: SourceLinkRecord) -> str:
    encoded = json.dumps([link.source_id, link.source_version], ensure_ascii=False).encode("utf-8")
    return base64.urlsafe_b64encode(encoded).decode("ascii")


def _source_cursor_from_token(token: str) -> SourceLinkRecord:
    try:
        payload: object = json.loads(
            base64.b64decode(token.encode("ascii"), altchars=b"-_", validate=True)
        )
    except (UnicodeError, binascii.Error, json.JSONDecodeError) as exc:
        raise InvalidInputError("来源续查令牌无法解析。") from exc
    if not isinstance(payload, list) or len(payload) != 2:
        raise InvalidInputError("来源续查令牌结构无效。")
    source_id, source_version = payload
    if (
        not isinstance(source_id, str)
        or not source_id.strip()
        or isinstance(source_version, bool)
        or not isinstance(source_version, int)
        or source_version <= 0
    ):
        raise InvalidInputError("来源续查令牌字段无效。")
    return SourceLinkRecord(source_id, source_version)


def _fit_reference_budget(
    *,
    key: str,
    candidates: list[tuple[dict[str, object], str]],
    has_more: bool,
) -> ReferencePage:
    def build(
        kept: list[tuple[dict[str, object], str]], *, more: bool, truncated: bool
    ) -> ReferencePage:
        next_cursor = kept[-1][1] if more and kept else None
        bytes_used = 0
        for _ in range(4):
            page = ReferencePage(
                tuple(item for item, _ in kept), next_cursor, truncated, bytes_used
            )
            size = len(
                serialize_response(
                    {"contract_version": CONTRACT_VERSION, key: page.to_json()}
                ).encode("utf-8")
            )
            if size == bytes_used:
                return page
            bytes_used = size
        return ReferencePage(tuple(item for item, _ in kept), next_cursor, truncated, bytes_used)

    kept: list[tuple[dict[str, object], str]] = []
    for candidate in candidates:
        trial = [*kept, candidate]
        more = has_more or len(trial) < len(candidates)
        page = build(trial, more=more, truncated=False)
        if page.bytes_used > INDEX_MAX_BYTES:
            if kept:
                return build(kept, more=True, truncated=True)
            return build(trial, more=more, truncated=True)
        kept = trial
    return build(kept, more=has_more, truncated=False)


def _index_entry(record: KnowledgeRevisionRecord) -> IndexEntry:
    return IndexEntry(
        asset_id=record.asset_id,
        revision=record.revision,
        title=record.title,
        summary=record.summary,
        partition=record.partition.value,
        tags=record.tags,
        source_id=record.source_id,
        source_version=record.source_version,
        published_state=record.published_state.value,
        verification_state=record.verification_state.value,
        statement_type=record.statement_type,
        state=record.entry_state.value,
        created_at=record.created_at,
        is_current=record.is_current,
        assertion_basis=record.assertion_basis.value,
        verification_scope=record.verification_scope,
        has_invalidated_source=record.has_invalidated_source,
    )


def _apply_state(
    *,
    connection: sqlite3.Connection,
    asset_id: str,
    target: KnowledgeState,
    timestamp: str,
) -> MutationResult:
    """停用／恢复：只改生命周期状态，引用指向变更时点的最新修订。

    引用的修订号取「当前最新修订」而不是 0：幂等复用时要能由 ``result_reference``
    还原出一个有意义的修订号，而 0 不是合法修订（``Revision`` 从 1 开始）。
    """
    knowledge = KnowledgeRepository(connection)
    knowledge.set_entry_state(asset_id, state=target, updated_at=timestamp)
    latest = AssetRepository(connection).latest_revision(asset_id)
    return MutationResult(
        entity_id=asset_id,
        revision=1 if latest is None else latest,
        subject_kind=SubjectKind.ASSET,
        detail=f"state={target.value}",
    )


def _latest_revision(storage: StorageService, asset_id: str) -> int | None:
    """该资产当前的最大修订号；资产不存在时返回 ``None``。

    审核批准用它作为版本竞争的基础：候选修订可能是较早的待审提案，而「有没有并发
    写入」只取决于当前最新修订，不取决于被批准的是哪一号候选。
    """
    with storage.open() as connection:
        return AssetRepository(connection.raw).latest_revision(asset_id)


def _current_published_revision(storage: StorageService, asset_id: str) -> int | None:
    """该资产当前**正式**（is_current 且 published）的修订号。

    组装候选的基准必须是它，而不是最新修订：最新修订可能是尚未裁定的待审提案，
    以它作基准会让差异化清单相对一个还没生效的版本，核对结果随之失去意义。
    """
    with storage.open() as connection:
        rows = connection.raw.execute(
            "SELECT revision FROM asset_revision WHERE asset_id = ? AND is_current = 1 "
            "AND published_state = 'published'",
            (asset_id,),
        ).fetchall()
    if not rows:
        return None
    if len(rows) > 1:  # pragma: no cover - 由唯一索引 ux_asset_revision_one_current 保证
        raise StorageFailedError(f"asset {asset_id} has more than one current published revision")
    return int(rows[0][0])


def _reject_revision(
    *,
    connection: sqlite3.Connection,
    asset_id: str,
    revision: int,
    reason: str,
    subject_id: str,
    timestamp: str,
) -> MutationResult:
    """驳回：只写裁定留痕，不改动任何修订。

    本条路径不涉及「修订与留痕不同步」的风险——驳回不产生正式修订，因此只有留痕
    需要落库。批准走的是 ``ReviewDecisionRecordInput`` 的单事务路径。

    这里仍在**事务内**复核「是否已有裁定」：驳回与批准可能并发到达同一修订，而
    事务外查询看不到对方尚未提交的写入。唯一索引是最终防线，此处的显式复核让常规
    竞争得到可读的错误而不是底层约束报错。
    """
    if KnowledgeRepository(connection).list_review_decisions(asset_id, revision):
        raise InvalidInputError(f"修订 {asset_id} r{revision} 已有裁定记录。")
    KnowledgeRepository(connection).add_review_decision(
        KnowledgeReviewDecisionRecord(
            decision_id=uuid4().hex,
            asset_id=asset_id,
            revision=revision,
            decision=ReviewDecision.REJECTED,
            reason=reason,
            decided_at=timestamp,
            subject_id=subject_id,
        )
    )
    return MutationResult(
        entity_id=asset_id,
        revision=revision,
        subject_kind=SubjectKind.REVISION,
        detail="decision=rejected",
    )


def _build_profile(
    *,
    sections: list[dict[str, object]],
    truncated: bool,
) -> tuple[Profile, int]:
    """构造**最终**简介响应并返回 ``(profile, 实际字节数)``。

    与索引预算同理：``bytes_used`` 自己也是被序列化字段，用固定占位会在真实值位数不同
    时产生偏差。这里迭代到不动点，使声明值与真实响应一致。
    """
    bytes_used = 0
    profile = Profile(
        sections=tuple(sections),
        bytes_used=0,
        budget_bytes=PROFILE_MAX_BYTES,
        truncated=truncated,
    )
    size = 0
    for _ in range(4):
        profile = Profile(
            sections=tuple(sections),
            bytes_used=bytes_used,
            budget_bytes=PROFILE_MAX_BYTES,
            truncated=truncated,
        )
        size = len(
            serialize_response(
                {"contract_version": CONTRACT_VERSION, "profile": profile.to_json()}
            ).encode("utf-8")
        )
        if size == bytes_used:
            break
        bytes_used = size
    return profile, size


def _fit_profile_budget(
    *,
    candidates: list[tuple[KnowledgePartition, dict[str, object]]],
    partitions: tuple[KnowledgePartition, ...],
) -> Profile:
    """在**整份简介响应**不超预算的前提下按分区顺序尽量多收录条目。

    必须按最终序列化结果计量（Codex 复验 P2）：原先累加的是**紧凑单项 JSON**，漏掉
    了分区包装、条目数组、``bytes_used``／``budget_bytes`` 与分隔符等开销，于是声明
    3996 字节而真实响应 4260 字节。这里复用与索引预算同一套做法——构造最终对象、
    迭代到不动点、直接返回该对象，使调用方无法再拼一个可能超预算的响应。

    每个分区都保留一个 ``items`` 数组（即使是空的）：分区结构本身是契约的一部分，
    调用方据 ``partition`` 字段分辨来源，缺一个分区会让「该分区为空」与「该分区未请求」
    无法区分。至少收录 1 条：单条本身就超预算时返回它并置 ``truncated``，使调用方看到
    「这条太长」而不是「什么都没有」。
    """
    kept: list[tuple[KnowledgePartition, dict[str, object]]] = []
    for item in candidates:
        trial = [*kept, item]
        sections = _sections_for(trial, partitions)
        _, size = _build_profile(sections=sections, truncated=False)
        if size > PROFILE_MAX_BYTES and kept:
            kept_sections = _sections_for(kept, partitions)
            profile, _ = _build_profile(sections=kept_sections, truncated=True)
            return profile
        if size > PROFILE_MAX_BYTES:
            trial_sections = _sections_for(trial, partitions)
            profile, _ = _build_profile(sections=trial_sections, truncated=True)
            return profile
        kept = trial
    profile, _ = _build_profile(sections=_sections_for(kept, partitions), truncated=False)
    return profile


def _sections_for(
    items: list[tuple[KnowledgePartition, dict[str, object]]],
    partitions: tuple[KnowledgePartition, ...],
) -> list[dict[str, object]]:
    """把扁平条目列表按分区整理成响应结构（保持请求顺序，含空分区）。"""
    grouped: dict[str, list[dict[str, object]]] = {p.value: [] for p in partitions}
    for partition, payload in items:
        grouped[partition.value].append(payload)
    return [{"partition": p.value, "items": grouped[p.value]} for p in partitions]


def serialize_response(payload: dict[str, object]) -> str:
    """把对外响应序列化为**单行 JSON 文本**；这是计量与输出的唯一编码方式。

    必须只有一处实现：若计量用一种分隔符、输出用另一种，声明上限就与真实响应不符
    （Codex 复核 R3 的成因之一）。CLI 打印与预算计量都调用本函数。
    """
    return json.dumps({"ok": True, **payload}, ensure_ascii=False)


def _build_index_page(
    *,
    items: list[IndexEntry],
    next_cursor: str | None,
    truncated: bool,
) -> tuple[IndexPage, int]:
    """构造**最终**索引响应并返回 ``(page, 实际字节数)``。

    必须构造最终形态再测量，不能用占位值估算：``bytes_used`` 自己也是被序列化的字段，
    它的位数会随条目数变化；用固定占位（例如 ``INDEX_MAX_BYTES``）会在真实值位数不同
    时产生几到十几字节的偏差，声明上限于是仍可能被突破——这正是 R3 的残留成因
    （实测 8208 > 8192）。

    这里迭代到不动点：按当前体积写回 ``bytes_used`` 再测一次。位数变化只可能让体积在
    相邻两次之间跳动一次，因此少数几轮必然收敛。
    """
    bytes_used = 0
    page = IndexPage(
        items=tuple(items),
        next_cursor=next_cursor,
        truncated=truncated,
        bytes_used=0,
        budget_bytes=INDEX_MAX_BYTES,
    )
    size = 0
    for _ in range(4):
        page = IndexPage(
            items=tuple(items),
            next_cursor=next_cursor,
            truncated=truncated,
            bytes_used=bytes_used,
            budget_bytes=INDEX_MAX_BYTES,
        )
        size = len(
            serialize_response(
                {"contract_version": CONTRACT_VERSION, "index": page.to_json()}
            ).encode("utf-8")
        )
        if size == bytes_used:
            break
        bytes_used = size
    return page, size


def _fit_index_budget(*, candidates: list[IndexEntry], has_next_page: bool) -> IndexPage:
    """在**整份响应**不超预算的前提下尽量多保留条目，返回最终响应对象。

    返回构造好的 :class:`IndexPage` 而不是「条目 + 字节数」，使调用方不可能在返回前
    再自行拼一个可能超预算的对象——预算与输出必须出自同一处（Codex 复核 R3）。

    每次都按**最终序列化结果**测量（含真实的续查令牌与真实的 ``bytes_used`` 位数），
    而不是累加单项大小或用占位值，只有这样才能保证「声明上限」真的成立。

    至少保留 1 条：否则单条本身就超预算时，调用方会拿到空列表却仍被告知「有更多」，
    那既没有可用信息也说不清为何为空——保留 1 条并置 ``truncated``，让调用方看到
    「这条太长了」而不是「什么都没有」。
    """

    def cursor_for(kept: list[IndexEntry], *, more: bool) -> str | None:
        """本页的续查令牌；基于本页最后一条，与最终返回的令牌完全一致。"""
        if not more or not kept:
            return None
        return _Cursor(created_at=kept[-1].created_at, asset_id=kept[-1].asset_id).to_token()

    kept: list[IndexEntry] = []
    for entry in candidates:
        trial = [*kept, entry]
        more = has_next_page or len(trial) < len(candidates)
        _, size = _build_index_page(
            items=trial, next_cursor=cursor_for(trial, more=more), truncated=False
        )
        if size > INDEX_MAX_BYTES and kept:
            page, _ = _build_index_page(
                items=kept, next_cursor=cursor_for(kept, more=True), truncated=True
            )
            return page
        if size > INDEX_MAX_BYTES:
            # 单条超预算：仍返回它并标记截断，使调用方能读到内容并知道不完整。
            page, _ = _build_index_page(
                items=trial, next_cursor=cursor_for(trial, more=True), truncated=True
            )
            return page
        kept = trial
    page, _ = _build_index_page(
        items=kept, next_cursor=cursor_for(kept, more=has_next_page), truncated=False
    )
    return page
