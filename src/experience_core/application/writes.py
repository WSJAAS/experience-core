"""写入闭环：身份/版本校验、幂等判定、原子更新与可读取历史。

要求来自 [任务计划](../../docs/TASK_PLAN.md) §3 与
[工程规范 §3](../../docs/CODING_STANDARDS.md)（数据不变量）：

- 当前状态、修订快照与对应审计事件**同一事务**提交或回滚。
- 相同主体、操作、幂等键与有效载荷只产生一次变更；同键不同载荷明确冲突。
- 修改校验基础修订；并发失配保留既有内容并报告冲突，不静默覆盖。
- 审计事件写入失败则整体回滚，不得声称已完整留痕。

判定顺序是刻意的：先权限、再幂等、后版本。权限失败不能因为「幂等命中」而被
跳过，否则撤权后重放旧请求仍会返回成功
（docs/EXTENSION_CONTRACTS.md 第 2 节：重试仍重新检查当前权限）。
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import uuid4

from experience_core.adapters.files.text_store import StoredText, compute_fingerprint
from experience_core.adapters.sqlite.catalog import CatalogRepository
from experience_core.adapters.sqlite.connection import transaction
from experience_core.adapters.sqlite.knowledge import (
    CandidateChangeRecord,
    KnowledgeEntryRecord,
    KnowledgeRepository,
    KnowledgeReviewDecisionRecord,
    RevisionCitationRecord,
    RevisionSourceRoleRecord,
)
from experience_core.adapters.sqlite.repository import (
    AssetRepository,
    AssetRevisionRecord,
    AuditEventRecord,
    AuditRepository,
    IdempotencyRecord,
    SourceLinkRecord,
    SourceRecord,
    SourceRepository,
    SourceTextRecord,
    SourceUpstreamRecord,
)
from experience_core.adapters.sqlite.summary import SummaryRepository
from experience_core.application.knowledge_sources import (
    require_active_sources,
    require_valid_citations,
)
from experience_core.application.storage import StorageService
from experience_core.application.summary_inputs import validate_summary_refresh
from experience_core.domain.candidates import CandidateChange, assemble_candidate
from experience_core.domain.catalog import SkillMetadata
from experience_core.domain.evidence import (
    MAX_CITATIONS,
    EvidenceCitationInput,
    SourceUpstreamInput,
    is_unresolved_upstream_note,
    remap_citations,
)
from experience_core.domain.knowledge import (
    EvidenceRoleRecordInput,
    KnowledgeMetadata,
    KnowledgePartition,
    KnowledgeState,
    ReviewDecisionRecordInput,
)
from experience_core.domain.storage import (
    AssertionBasis,
    AssetKind,
    CandidateChangeKind,
    EvidenceRole,
    PublishedState,
    Sensitivity,
    StatementType,
    SubjectKind,
    VerificationState,
)
from experience_core.domain.summary import SUMMARY_REFRESH_ACTION, SummaryRefreshInput
from experience_core.domain.writes import (
    Capability,
    IdempotencyKey,
    WriteContext,
    WritePayload,
    WriteStatus,
)
from experience_core.errors import (
    IdempotencyConflictError,
    InvalidInputError,
    PermissionDeniedError,
    RevisionConflictError,
    StorageFailedError,
)

REGISTER_SOURCE_ACTION: str = "source.register"
PUBLISH_ASSET_ACTION: str = "asset.publish"
REVIEW_ASSET_ACTION: str = "asset.review"
# 只整理元信息（标签／标题／摘要）的修订。与 asset.publish 分开，使审计里能区分
# 「内容被改写」和「只是整理标签」——两者对下游读者的意义完全不同。
RETAG_ASSET_ACTION: str = "asset.retag"
# 为汇编材料登记多个已声明上游（v17）。它是一次独立变更：只动关系表，不改任何正文。
LINK_UPSTREAM_ACTION: str = "source.link_upstream"


def utc_now() -> str:
    """当前 UTC 时间（ISO 8601，带时区）。"""
    return datetime.now(UTC).isoformat()


@dataclass(frozen=True, slots=True)
class AdditionalAuditEvent:
    """与主变更**同一事务**写入的附加审计事件。

    有些变更在业务上是一次动作，但需要在审计里留下不止一条事件。典型例子：审核
    批准既是「发布了一个新修订」（``asset.publish``），也是「对某个待审修订作了
    裁定」（``knowledge.review.approve``）。若把两者拆成两次事务，中断就会留下
    「修订已发布、裁定无留痕」的状态，而重试又会命中幂等而永不补齐——那正是
    「管了但查不到」的失败模式。因此允许一次变更附带多个事件，全部同事务提交。
    """

    action: str
    subject_kind: SubjectKind
    subject_id: str
    subject_version: int | None
    detail: str | None = None


@dataclass(frozen=True, slots=True)
class MutationResult:
    """一次变更的结果引用，供审计事件与幂等记录共用。

    ``extra_events`` 为需要一并留痕的附加事件，与主事件同事务写入（见
    ``AdditionalAuditEvent``）；默认为空，普通变更不受影响。
    """

    entity_id: str
    revision: int
    subject_kind: SubjectKind
    detail: str | None
    extra_events: tuple[AdditionalAuditEvent, ...] = ()


@dataclass(frozen=True, slots=True)
class WriteOutcome:
    """一次写命令的具名结果。

    ``status`` 区分「本次真的写入」与「复用幂等结果」；``revision`` 与
    ``reference`` 指向本次结果所在的具体版本，供调用方继续引用。
    ``event_id`` 在复用时为 ``None``——复用不产生新事件。
    """

    status: WriteStatus
    action: str
    reference: str
    revision: int
    event_id: str | None
    trace_id: str


class WriteCoordinator:
    """在存储之上实现可重试、可追溯的写命令。

    只依赖 ``StorageService`` 提供的连接与路径，不自行打开数据库文件。
    """

    def __init__(self, service: StorageService) -> None:
        self._service = service

    @property
    def service(self) -> StorageService:
        """暴露底层存储服务，供调用方读取历史或原文。"""
        return self._service

    def require_matching_asset_kind(self, *, asset_id: str, requested_kind: AssetKind) -> None:
        """在登记来源等前置副作用之前快速确认既有资产种类。

        这是公开用例的早失败，避免一次注定被拒的跨种类提交先写下来源、来源审计与
        来源幂等记录。它不是权威保护：真正写入仍在 ``_store_asset_revision`` 的同一
        事务内复核种类，因此预检与写入之间的竞争不能绕过校验。
        """
        with self._service.open() as connection:
            _require_matching_asset_kind(
                connection=connection.raw,
                asset_id=asset_id,
                requested_kind=requested_kind,
            )

    def register_source(
        self,
        *,
        context: WriteContext,
        key: IdempotencyKey,
        source_id: str,
        display_name: str,
        payload: bytes,
        sensitivity: Sensitivity = Sensitivity.NORMAL,
        origin_uri: str | None = None,
        occurred_at: str | None = None,
        mentioned_at: str | None = None,
        encoding: str = "utf-8",
        derived_from_source_id: str | None = None,
        derived_from_source_version: int | None = None,
        now: str | None = None,
    ) -> WriteOutcome:
        """登记一份源材料，带权限、幂等与版本校验。

        原文先落盘（内容寻址、可安全重试），再在单个事务内写源、原文定位、
        审计事件与幂等记录。同键同载荷重试复用既有结果而不重复写入；**正文不同
        即视为不同载荷**并报冲突——同键换正文属于异载荷，不能静默丢弃新正文
        （V01、docs/EXTENSION_CONTRACTS.md 第 2 节）。
        """
        context.require(Capability.WRITE)
        _require_same_subject(context, key)
        _require_matching_action(key, REGISTER_SOURCE_ACTION)

        # 输入校验放在落盘之前：非法输入不应在磁盘上留下任何残留。
        if not source_id.strip():
            raise InvalidInputError("source_id must not be empty")
        if not display_name.strip():
            raise InvalidInputError("display_name must not be empty")
        normalized_occurred_at = _validate_source_timestamp(
            occurred_at, field="occurred_at", allow_blank=True
        )
        normalized_mentioned_at = _validate_source_timestamp(mentioned_at, field="mentioned_at")
        if (derived_from_source_id is None) != (derived_from_source_version is None):
            raise InvalidInputError("已知上游的来源 ID 与修订必须成对提供。")
        if derived_from_source_id is not None and not derived_from_source_id.strip():
            raise InvalidInputError("已知上游的来源 ID 不能为空。")
        if derived_from_source_version is not None and (
            isinstance(derived_from_source_version, bool)
            or not isinstance(derived_from_source_version, int)
            or derived_from_source_version <= 0
        ):
            raise InvalidInputError("已知上游的修订必须是正整数。")

        # 指纹可独立计算，不必等落盘结果——这样就能在写盘**之前**完成幂等判定，
        # 避免为一次注定冲突（同键换正文）或注定复用（同键同正文）的请求写下
        # 永不引用的孤儿文件。
        write_payload = WritePayload(
            target_kind="source",
            target_id=source_id,
            expected_revision=None,
            fields=(
                ("display_name", display_name),
                ("sensitivity", sensitivity.value),
                # 可选字段直接传值：None 由 WritePayload 编码为 JSON null，与任何
                # 字符串都不碰撞。不要改成 `or ""` 或字符串哨兵——前者让 None 与
                # 空串折叠，后者让「未提供」与某个真实取值碰撞。
                ("origin_uri", origin_uri),
                ("occurred_at", normalized_occurred_at),
                ("encoding", encoding),
                # 正文指纹必须参与幂等判定：否则「同键换正文」会被当成重试
                # 而复用旧结果，新正文被静默丢弃。
                ("content_fingerprint", compute_fingerprint(payload)),
            )
            + (
                ()
                if normalized_mentioned_at is None
                else (("mentioned_at", normalized_mentioned_at),)
            )
            + (
                ()
                if derived_from_source_id is None
                else (
                    ("derived_from_source_id", derived_from_source_id),
                    ("derived_from_source_version", str(derived_from_source_version)),
                )
            ),
        )

        return self._execute(
            context=context,
            key=key,
            action=REGISTER_SOURCE_ACTION,
            payload=write_payload,
            now=now,
            prepare=lambda: self._service.text_store().store_bytes(payload),
            mutate=lambda connection, timestamp, stored: self._store_source(
                connection=connection,
                source_id=source_id,
                display_name=display_name,
                stored=stored,
                sensitivity=sensitivity,
                origin_uri=origin_uri,
                occurred_at=normalized_occurred_at,
                mentioned_at=normalized_mentioned_at,
                encoding=encoding,
                derived_from_source_id=derived_from_source_id,
                derived_from_source_version=derived_from_source_version,
                timestamp=timestamp,
            ),
        )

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
        """为一份派生材料登记多个已核实上游（v17）。

        为什么要独立于 ``register_source``：汇编材料登记时往往还不知道（或还没核对完）
        它到底用了哪几条原记录，而先登记再补关系是常态；把它绑进 ``register_source``
        会让关系核对的补登记变成「换正文重登记」，反而制造副本。

        事务内逐项复核：父来源必须存在且有效，不能指向自身，重复登记同一父项直接拒绝
        （而不是静默覆盖 ``note``）——逐项核对结论被后来的空 note 覆盖，等于把证据状态
        悄悄降级。关系与审计事件同事务提交，失败整体回滚，不留半套关系。
        """
        context.require(Capability.WRITE)
        _require_same_subject(context, key)
        _require_matching_action(key, LINK_UPSTREAM_ACTION)
        if not parents:
            raise InvalidInputError("至少登记一个上游来源。")
        if isinstance(source_version, bool) or not isinstance(source_version, int):
            raise InvalidInputError("source_version 必须是整数。")
        if source_version <= 0:
            raise InvalidInputError("source_version 必须是正整数。")
        seen: set[tuple[str, int]] = set()
        for parent in parents:
            key_pair = (parent.parent_source_id, parent.parent_source_version)
            if key_pair == (source_id, source_version):
                raise InvalidInputError("派生材料不能把自身登记为自己的上游。")
            if key_pair in seen:
                raise InvalidInputError("同一次登记里出现重复的上游来源版本。")
            seen.add(key_pair)

        write_payload = WritePayload(
            target_kind="source_upstream",
            target_id=source_id,
            expected_revision=source_version,
            fields=(("source_version", str(source_version)),)
            + tuple(
                (f"parent:{parent.parent_source_id}:{parent.parent_source_version}", parent.note)
                for parent in sorted(
                    parents, key=lambda item: (item.parent_source_id, item.parent_source_version)
                )
            ),
        )

        def mutate(
            connection: sqlite3.Connection, timestamp: str, stored: StoredText | None
        ) -> MutationResult:
            sources = SourceRepository(connection)
            existing = {
                (item.parent_source_id, item.parent_source_version): item
                for item in sources.list_upstream_links(
                    source_id=source_id, source_version=source_version, include_unresolved=True
                )
            }
            for parent in parents:
                previous = existing.get((parent.parent_source_id, parent.parent_source_version))
                if previous is not None:
                    if is_unresolved_upstream_note(previous.note):
                        raise InvalidInputError(
                            f"该材料已有 {parent.parent_source_id} v{parent.parent_source_version} "
                            "的历史 unresolved 登记，请复核原记录。"
                        )
                    raise InvalidInputError(
                        f"上游 {parent.parent_source_id} v{parent.parent_source_version} "
                        "已为该材料登记。"
                    )
            # 复核材料本身与每个父来源都有效且原文可解析；无效上游不写进关系表。
            child_link = SourceLinkRecord(source_id, source_version)
            inspections = require_active_sources(
                connection=connection,
                storage=self._service,
                source_links=(child_link,)
                + tuple(
                    SourceLinkRecord(parent.parent_source_id, parent.parent_source_version)
                    for parent in parents
                ),
            )
            if any(child_link in parent.upstream for parent in inspections[1:]):
                raise InvalidInputError("登记的上游已经依赖该材料，新增关系会形成循环。")
            sources.save_upstream_links(
                source_id=source_id,
                source_version=source_version,
                links=tuple(
                    SourceUpstreamRecord(
                        source_id=source_id,
                        source_version=source_version,
                        parent_source_id=parent.parent_source_id,
                        parent_source_version=parent.parent_source_version,
                        note=parent.note,
                        recorded_at=timestamp,
                    )
                    for parent in parents
                ),
            )
            return MutationResult(
                entity_id=source_id,
                revision=source_version,
                subject_kind=SubjectKind.SOURCE,
                detail=f"upstreams={len(parents)}",
            )

        return self._execute(
            context=context,
            key=key,
            action=LINK_UPSTREAM_ACTION,
            payload=write_payload,
            now=now,
            prepare=None,
            mutate=mutate,
        )

    def publish_asset_revision(
        self,
        *,
        context: WriteContext,
        key: IdempotencyKey,
        asset_id: str,
        kind: AssetKind,
        statement: str,
        source_id: str,
        source_version: int,
        expected_revision: int | None,
        scope: str | None = None,
        published_state: PublishedState = PublishedState.PENDING_REVIEW,
        verification_state: VerificationState = VerificationState.UNVERIFIED,
        statement_type: StatementType = StatementType.FACT,
        skill_metadata: SkillMetadata | None = None,
        knowledge_metadata: KnowledgeMetadata | None = None,
        partition: KnowledgePartition | None = None,
        review_decision: ReviewDecisionRecordInput | None = None,
        fingerprint_expected_revision: int | None = None,
        assertion_basis: AssertionBasis = AssertionBasis.UNKNOWN,
        verification_scope: str | None = None,
        candidate_changes: tuple[CandidateChange, ...] = (),
        evidence_roles: tuple[EvidenceRoleRecordInput, ...] = (),
        expected_formal_revision: int | None = None,
        citations: tuple[EvidenceCitationInput, ...] = (),
        summary_refresh: SummaryRefreshInput | None = None,
        metadata_only: bool = False,
        allow_blocking_candidates: bool = False,
        now: str | None = None,
    ) -> WriteOutcome:
        """写入一个资产修订，并校验基础修订号。

        ``expected_revision`` 为 ``None`` 表示「该资产尚未存在」；非 ``None`` 时必须
        与当前修订一致，否则报版本冲突并保留既有内容（不覆盖）。

        直接发布（``published_state`` 为 ``published``）需要额外的发布能力：
        写入权限不等于发布权限，Worker 或导入路径不得自授发布权
        （docs/EXTENSION_CONTRACTS.md 第 2 节、docs/CODING_STANDARDS.md 第 3 节）。

        ``knowledge_metadata`` 与 ``partition`` 供共享知识使用：它们的写入发生在
        **同一个事务**内与修订一起提交。这不是便利性设计——元信息缺失会让该修订在
        索引查询里 JOIN 不到而不可见，若分两次事务提交，就会出现「修订已提交、
        幂等已记录、但索引里查不到」的静默不一致，且重试会因幂等复用而永不修复。

        ``review_decision`` 供「审核批准」使用：裁定留痕与正式修订**同一事务**。
        拆成两次事务时，中断会留下「修订已发布、裁定无留痕」的状态，被裁定的那个
        待审修订还会因为不再是最大修订而从待审列表消失，既不能批准也不能驳回。

        ``fingerprint_expected_revision`` 用于把**派生出来的**基础修订排除出幂等指纹。
        审核批准的基础修订是「当前最新修订」，它会因本次写入本身而改变：首次调用算出
        3、重试时已变成 4，于是同一请求的两次调用指纹不同，重试被误判成「同键异载荷」
        而报冲突。把它换成稳定的请求标识（被裁定的那个修订号），重试才会正确复用。
        用 ``None`` 表示沿用 ``expected_revision``（调用方显式给出的基础修订本就是
        请求语义的一部分，必须参与指纹）。

        ``candidate_changes`` 与 ``evidence_roles`` 同样在**本事务内**写入，理由与
        ``knowledge_metadata`` 完全一致：差异清单是「这次改了什么、为什么改」的唯一
        库内记录，若与修订分两次事务提交，中断会留下「正文已换、差异无迹」的候选，
        而重试又会因幂等复用而永不补齐。角色行同理——它必须依附于同一次写入产生的
        来源关联。
        """
        context.require(Capability.WRITE)
        if (
            knowledge_metadata is not None
            and review_decision is None
            and summary_refresh is None
            and any(
                change.kind in {CandidateChangeKind.MODIFIED, CandidateChangeKind.REMOVED}
                for change in candidate_changes
            )
        ):
            # 删除和替代属于结论修订，调用方自述 faithful 也不能直接发布。
            published_state = PublishedState.PENDING_REVIEW
        if published_state is PublishedState.PUBLISHED:
            # 直接发布需要发布权限。两种情形都允许：
            # - REVIEW：人工裁定一个提案；
            # - INGEST：按已批准规则把忠实且无冲突的知识自动入库。
            # 二者都不包含对方：INGEST 不能裁定待审提案，REVIEW 不表示可自动入库。
            if not (context.has(Capability.REVIEW) or context.has(Capability.INGEST)):
                raise PermissionDeniedError(
                    "context lacks the required capability: review or ingest"
                )
        _require_same_subject(context, key)
        # 批准和驳回同属一次裁定请求，必须能共享幂等动作；否则同键相反裁定
        # 可在不同候选上分别提交。原发布调用继续沿用 asset.publish。
        expected_action = (
            REVIEW_ASSET_ACTION
            if review_decision is not None and key.action == REVIEW_ASSET_ACTION
            else PUBLISH_ASSET_ACTION
        )
        if summary_refresh is not None and review_decision is None:
            expected_action = SUMMARY_REFRESH_ACTION
        if metadata_only and review_decision is None and summary_refresh is None:
            expected_action = RETAG_ASSET_ACTION
        if expected_action == REVIEW_ASSET_ACTION:
            context.require(Capability.REVIEW)
        _require_matching_action(key, expected_action)
        if skill_metadata is not None and kind is not AssetKind.SKILL:
            raise InvalidInputError("skill metadata requires a skill asset")
        if (knowledge_metadata is None) != (partition is None):
            raise InvalidInputError("knowledge metadata and partition must be supplied together")
        if knowledge_metadata is not None and kind is not AssetKind.KNOWLEDGE:
            raise InvalidInputError("knowledge metadata requires a knowledge asset")
        if (
            candidate_changes
            or evidence_roles
            or citations
            or expected_formal_revision is not None
            or summary_refresh is not None
        ):
            # 差异与角色都是**知识修订**的概念；技能走自己的元信息结构。允许它们
            # 出现在非知识资产上会让这两张表出现没有归属的行。
            if knowledge_metadata is None:
                raise InvalidInputError(
                    "candidate changes and evidence roles require knowledge metadata"
                )
        if expected_formal_revision is not None and (
            isinstance(expected_formal_revision, bool)
            or not isinstance(expected_formal_revision, int)
            or expected_formal_revision <= 0
        ):
            raise InvalidInputError("expected_formal_revision 必须是正整数。")
        if candidate_changes:
            # 差异清单只在基础修订存在时才有意义：它描述的是「相对某个正式版改了什么」。
            # 没有基础修订就没有可比对象，写入会产出一份无从核对的自述。
            # 证据角色不受此限——首次写入（r1）同样要说明它的来源是什么材料。
            if expected_revision is None:
                raise InvalidInputError(
                    "candidate changes require expected_revision（差异必须基于一个正式修订）"
                )

        # 审计主事件的动作：只整理标签的修订必须记成 asset.retag，否则审计里分不清
        # 「内容被改写」与「只是整理标签」。其余情形保持原有语义——摘要刷新记
        # asset.summary.refresh；**裁定路径的主事件仍是 asset.publish**（它另有
        # knowledge.review.* 附加事件承载裁定语义），不能改掉，否则既有历史回执
        # 与新写入的动作名会不一致。
        audit_action = PUBLISH_ASSET_ACTION
        if summary_refresh is not None and review_decision is None:
            audit_action = SUMMARY_REFRESH_ACTION
        elif review_decision is None and expected_action == RETAG_ASSET_ACTION:
            audit_action = RETAG_ASSET_ACTION
        return self._execute(
            context=context,
            key=key,
            action=audit_action,
            payload=WritePayload(
                target_kind="asset",
                target_id=asset_id,
                # 指纹用稳定值：派生基础修订会随本次写入改变，不能进指纹（见方法说明）。
                expected_revision=(
                    expected_revision
                    if fingerprint_expected_revision is None
                    else fingerprint_expected_revision
                ),
                fields=(
                    ("kind", kind.value),
                    ("statement", statement),
                    ("scope", scope),
                    ("source_id", source_id),
                    ("source_version", str(source_version)),
                    ("published_state", published_state.value),
                    ("verification_state", verification_state.value),
                    ("statement_type", statement_type.value),
                )
                + (
                    ()
                    if skill_metadata is None
                    else (
                        (
                            "skill_metadata",
                            json.dumps(
                                {"title": skill_metadata.title, "tags": skill_metadata.tags},
                                ensure_ascii=False,
                                sort_keys=True,
                            ),
                        ),
                    )
                )
                + (
                    ()
                    if knowledge_metadata is None or partition is None
                    else (
                        (
                            "knowledge_metadata",
                            json.dumps(
                                {
                                    "partition": partition.value,
                                    "title": knowledge_metadata.title,
                                    "summary": knowledge_metadata.summary,
                                    "tags": knowledge_metadata.tags,
                                },
                                ensure_ascii=False,
                                sort_keys=True,
                            ),
                        ),
                    )
                )
                + (
                    ()
                    if review_decision is None
                    else (
                        (
                            "review_decision",
                            json.dumps(
                                {
                                    "reviewed_revision": review_decision.reviewed_revision,
                                    "decision": review_decision.decision.value,
                                    "reason": review_decision.reason,
                                    "subject_id": review_decision.subject_id,
                                },
                                ensure_ascii=False,
                                sort_keys=True,
                            ),
                        ),
                    )
                )
                + (
                    ("assertion_basis", assertion_basis.value),
                    # 可选范围直接传值：None 编码为 JSON null，与空串不碰撞。
                    ("verification_scope", verification_scope),
                )
                + (
                    ()
                    if expected_formal_revision is None
                    else (("expected_formal_revision", str(expected_formal_revision)),)
                )
                + (
                    ()
                    if not citations
                    else (
                        (
                            "citations",
                            json.dumps(
                                [citation.to_json() for citation in citations],
                                ensure_ascii=False,
                                sort_keys=True,
                            ),
                        ),
                    )
                )
                + (
                    ()
                    if not candidate_changes
                    else (
                        (
                            "candidate_changes",
                            json.dumps(
                                [
                                    {
                                        "kind": change.kind.value,
                                        "anchor": change.anchor,
                                        "replacement": change.replacement,
                                        "basis": change.basis,
                                    }
                                    for change in candidate_changes
                                ],
                                ensure_ascii=False,
                                sort_keys=True,
                            ),
                        ),
                    )
                )
                + (
                    ()
                    if summary_refresh is None
                    else (
                        (
                            "summary_refresh",
                            json.dumps(
                                summary_refresh.to_json(), ensure_ascii=False, sort_keys=True
                            ),
                        ),
                    )
                )
                + (
                    ()
                    if not evidence_roles
                    else (
                        (
                            "evidence_roles",
                            json.dumps(
                                [
                                    {
                                        "source_id": role.source_id,
                                        "source_version": role.source_version,
                                        "role": role.role.value,
                                        "note": role.note,
                                    }
                                    for role in evidence_roles
                                ],
                                ensure_ascii=False,
                                sort_keys=True,
                            ),
                        ),
                    )
                ),
            ),
            now=now,
            mutate=lambda connection, timestamp, _stored: self._store_asset_revision(
                connection=connection,
                asset_id=asset_id,
                kind=kind,
                statement=statement,
                source_id=source_id,
                source_version=source_version,
                expected_revision=expected_revision,
                scope=scope,
                published_state=published_state,
                verification_state=verification_state,
                statement_type=statement_type,
                skill_metadata=skill_metadata,
                knowledge_metadata=knowledge_metadata,
                partition=partition,
                review_decision=review_decision,
                assertion_basis=assertion_basis,
                verification_scope=verification_scope,
                candidate_changes=candidate_changes,
                evidence_roles=evidence_roles,
                expected_formal_revision=expected_formal_revision,
                citations=citations,
                summary_refresh=summary_refresh,
                timestamp=timestamp,
                metadata_only=metadata_only,
                allow_blocking_candidates=allow_blocking_candidates,
            ),
        )

    def apply_mutation(
        self,
        *,
        context: WriteContext,
        key: IdempotencyKey,
        action: str,
        payload: WritePayload,
        mutate: Callable[[sqlite3.Connection, str], MutationResult],
        now: str | None = None,
    ) -> WriteOutcome:
        """在唯一写入闭环内执行一次幂等、留痕的状态变更。

        这是给「改变正式状态但不新增修订」的动作（例如停用条目、记录审核裁定）
        准备的公开入口。它复用同一套权限、幂等与审计语义，因此这些动作不会成为
        绕过写入闭环的第二条路径——``StorageService`` 本身刻意不提供写入口。

        ``mutate`` 在事务内被调用，收到的 ``timestamp`` 与审计事件、幂等记录使用
        同一时刻。实现必须**只**经仓储修改数据，不得在此发起网络或模型调用。
        """

        def _mutate(
            connection: sqlite3.Connection, timestamp: str, _stored: StoredText | None
        ) -> MutationResult:
            return mutate(connection, timestamp)

        return self._execute(
            context=context,
            key=key,
            action=action,
            payload=payload,
            now=now,
            mutate=_mutate,
        )

    def _execute(
        self,
        *,
        context: WriteContext,
        key: IdempotencyKey,
        action: str,
        payload: WritePayload,
        now: str | None,
        mutate: Callable[[sqlite3.Connection, str, StoredText | None], MutationResult],
        prepare: Callable[[], StoredText] | None = None,
    ) -> WriteOutcome:
        """执行一次可重试写命令：权限（调用方已校验）→ 幂等 → 变更。

        ``prepare`` 在需要真正写入时才落盘原文（如登记源材料的正文）。顺序是刻意的：
        先做一次**事务外只读预检**，同键同载荷直接复用、同键异载荷直接冲突，两者都
        不必写盘——否则一次注定失败的请求会在磁盘上留下永不引用的孤儿文件。
        事务内的判定仍是权威结论，预检只是省掉无谓的写入。
        """
        fingerprint = payload.fingerprint()
        timestamp = now or utc_now()

        if prepare is not None:
            preflight = self._preflight(
                key=key, action=action, fingerprint=fingerprint, context=context
            )
            if preflight is not None:
                return preflight
            stored: StoredText | None = prepare()
        else:
            stored = None

        # 幂等判定与变更、事件、幂等记录同处一个事务：并发同键请求由
        # BEGIN IMMEDIATE 的写锁串行化，不会各自看到「无记录」后都去写入。
        with self._service.open() as connection, transaction(connection.raw):
            audit = AuditRepository(connection.raw)
            existing = audit.get_idempotency_record(
                subject_id=key.subject_id, action=key.action, scope=key.scope
            )
            if existing is not None:
                if existing.request_fingerprint != fingerprint:
                    raise IdempotencyConflictError(
                        "idempotency key was already used with a different payload: "
                        f"{key.action}/{key.scope}"
                    )
                revision = parse_reference_revision(existing.result_reference)
                return WriteOutcome(
                    status=WriteStatus.REUSED,
                    action=action,
                    reference=existing.result_reference,
                    revision=revision,
                    event_id=None,
                    trace_id=context.trace_id,
                )

            result = mutate(connection.raw, timestamp, stored)
            reference = f"{result.entity_id}:r{result.revision}"
            event_id = uuid4().hex
            audit.add_event(
                AuditEventRecord(
                    event_id=event_id,
                    occurred_at=timestamp,
                    action=action,
                    subject_kind=result.subject_kind,
                    subject_id=result.entity_id,
                    subject_version=result.revision,
                    detail=result.detail,
                )
            )
            # 附加事件与主变更同事务：写不进去就整体回滚，不留下「变更生效但留痕缺失」
            # 的中间态（见 AdditionalAuditEvent 的说明）。
            for extra in result.extra_events:
                audit.add_event(
                    AuditEventRecord(
                        event_id=uuid4().hex,
                        occurred_at=timestamp,
                        action=extra.action,
                        subject_kind=extra.subject_kind,
                        subject_id=extra.subject_id,
                        subject_version=extra.subject_version,
                        detail=extra.detail,
                    )
                )
            audit.add_idempotency_record(
                IdempotencyRecord(
                    subject_id=key.subject_id,
                    action=key.action,
                    scope=key.scope,
                    request_fingerprint=fingerprint,
                    result_reference=reference,
                    recorded_at=timestamp,
                )
            )

        return WriteOutcome(
            status=WriteStatus.APPLIED,
            action=action,
            reference=reference,
            revision=result.revision,
            event_id=event_id,
            trace_id=context.trace_id,
        )

    def _preflight(
        self,
        *,
        key: IdempotencyKey,
        action: str,
        fingerprint: str,
        context: WriteContext,
    ) -> WriteOutcome | None:
        """事务外的只读幂等预检；用于避免为注定冲突/复用的请求写盘。

        返回非 ``None`` 表示已有结论（复用），无需继续；返回 ``None`` 表示尚未
        处理过，调用方应继续落盘并进入事务。冲突在这里直接抛出。
        这只是优化：权威判定仍在事务内完成，因此并发下的正确性不依赖它。
        """
        with self._service.open() as connection:
            existing = AuditRepository(connection.raw).get_idempotency_record(
                subject_id=key.subject_id, action=key.action, scope=key.scope
            )
        if existing is None:
            return None
        if existing.request_fingerprint != fingerprint:
            raise IdempotencyConflictError(
                "idempotency key was already used with a different payload: "
                f"{key.action}/{key.scope}"
            )
        return WriteOutcome(
            status=WriteStatus.REUSED,
            action=action,
            reference=existing.result_reference,
            revision=parse_reference_revision(existing.result_reference),
            event_id=None,
            trace_id=context.trace_id,
        )

    def _store_source(
        self,
        *,
        connection: sqlite3.Connection,
        source_id: str,
        display_name: str,
        stored: StoredText | None,
        sensitivity: Sensitivity,
        origin_uri: str | None,
        occurred_at: str | None,
        mentioned_at: str | None,
        encoding: str,
        derived_from_source_id: str | None,
        derived_from_source_version: int | None,
        timestamp: str,
    ) -> MutationResult:
        """在既有事务内写入源版本与原文定位；原文字节已在事务外落盘。

        输入校验在调用方（落盘之前）完成，这里不再重复，避免同一规则两处维护。
        ``stored`` 为 ``None`` 说明事务内命中复用并已提前返回，不应走到这里。
        """
        if stored is None:  # pragma: no cover - 事务内复用会先返回
            raise StorageFailedError("source registration reached mutation without stored text")
        sources = SourceRepository(connection)
        if derived_from_source_id is not None and derived_from_source_version is not None:
            require_active_sources(
                connection=connection,
                storage=self._service,
                source_links=(
                    SourceLinkRecord(derived_from_source_id, derived_from_source_version),
                ),
            )
        latest = sources.latest_source_version(source_id)
        version = 1 if latest is None else latest + 1
        sources.add_source(
            SourceRecord(
                source_id=source_id,
                source_version=version,
                content_fingerprint=stored.content_fingerprint,
                display_name=display_name,
                origin_uri=origin_uri,
                sensitivity=sensitivity,
                imported_at=timestamp,
                occurred_at=occurred_at,
                occurred_at_known=occurred_at is not None,
                mentioned_at=mentioned_at,
                derived_from_source_id=derived_from_source_id,
                derived_from_source_version=derived_from_source_version,
            )
        )
        sources.add_source_text(
            SourceTextRecord(
                source_id=source_id,
                source_version=version,
                locator=stored.locator,
                byte_size=stored.byte_size,
                encoding=encoding,
                stored_at=timestamp,
            )
        )
        return MutationResult(
            entity_id=source_id,
            revision=version,
            subject_kind=SubjectKind.SOURCE,
            detail=f"bytes={stored.byte_size}",
        )

    def _store_asset_revision(
        self,
        *,
        connection: sqlite3.Connection,
        asset_id: str,
        kind: AssetKind,
        statement: str,
        source_id: str,
        source_version: int,
        expected_revision: int | None,
        scope: str | None,
        published_state: PublishedState,
        verification_state: VerificationState,
        statement_type: StatementType,
        skill_metadata: SkillMetadata | None,
        knowledge_metadata: KnowledgeMetadata | None,
        partition: KnowledgePartition | None,
        review_decision: ReviewDecisionRecordInput | None,
        assertion_basis: AssertionBasis,
        verification_scope: str | None,
        candidate_changes: tuple[CandidateChange, ...],
        evidence_roles: tuple[EvidenceRoleRecordInput, ...],
        expected_formal_revision: int | None,
        citations: tuple[EvidenceCitationInput, ...],
        summary_refresh: SummaryRefreshInput | None,
        timestamp: str,
        metadata_only: bool = False,
        allow_blocking_candidates: bool = False,
    ) -> MutationResult:
        """在既有事务内写入一个资产修订，并校验基础修订。"""
        if not statement.strip():
            raise InvalidInputError("statement must not be empty")

        # 在同一写事务内先确认既有身份种类。种类决定后续元信息属于哪张表；若只按
        # 请求种类写入，就会在同一个 asset_id 下形成技能元信息与知识元信息并存的
        # 混合资产，而 asset 行仍保留旧种类，查询方看到「身份说 A、内容说 B」。
        _require_matching_asset_kind(connection=connection, asset_id=asset_id, requested_kind=kind)

        assets = AssetRepository(connection)
        if summary_refresh is not None:
            if validate_summary_refresh(
                connection=connection,
                storage=self._service,
                summary_id=asset_id,
                statement=statement,
                citations=citations,
                refresh=summary_refresh,
                reviewing=review_decision is not None,
            ):
                published_state = PublishedState.PENDING_REVIEW
        elif SummaryRepository(connection).find_definition(asset_id) is not None:
            raise InvalidInputError("已配置的摘要须通过摘要刷新或既有候选审核更新。")
        if review_decision is not None:
            # 「该待审修订尚未被裁定」必须在**本事务内**复核：事务外查询与写入之间的
            # 窗口足以让两个并发裁定各自读到「未裁定」后都提交，同一修订同时留下批准
            # 与驳回。唯一索引 ux_knowledge_review_one_decision 是最后一道防线，这里
            # 先给出可读的冲突，使常规竞争不会表现成底层约束错误。
            existing = KnowledgeRepository(connection).list_review_decisions(
                asset_id, review_decision.reviewed_revision
            )
            if existing:
                raise InvalidInputError(
                    f"修订 {asset_id} r{review_decision.reviewed_revision} 已有裁定记录。"
                )
        revision = _next_revision(
            assets=assets,
            asset_id=asset_id,
            expected_revision=expected_revision,
        )
        formal_base: int | None = None
        inheritance_revision: int | None = None
        inherited_links: tuple[SourceLinkRecord, ...] = ()
        effective_citations = citations
        formal = None
        if knowledge_metadata is not None or kind is AssetKind.SKILL:
            formal = assets.find_current_published_revision(asset_id)
            formal_base = None if formal is None else formal.revision
            if expected_formal_revision is not None and expected_formal_revision != formal_base:
                raise RevisionConflictError(
                    f"正式基础不符：期望 r{expected_formal_revision}，当前为 {formal_base}。"
                )
            if metadata_only and review_decision is None and summary_refresh is None:
                # 只整理标签的写入会把正式修订前移。事务内先复核「是否会因此让别人的
                # 待审提案永久无法批准」——整理与候选裁定本无冲突，静默没收提案不是
                # 可接受的副作用。放在本事务内且位于幂等判定之后，保证原样重发仍走
                # reused，而并发写入无法绕过这道检查。
                blocking = KnowledgeRepository(connection).list_blocking_candidates(
                    asset_id=asset_id, formal_base_revision=formal_base or 0
                )
                if blocking and not allow_blocking_candidates:
                    numbers = "、".join(f"r{value}" for value in blocking)
                    raise InvalidInputError(
                        f"条目 {asset_id} 有基于当前正式修订 r{formal_base} 的待审候选"
                        f"（{numbers}）。整理会把正式修订前移，使这些候选无法再批准"
                        "（只剩驳回）。请先裁定这些候选，或确认承担该后果后加"
                        " --allow-blocking-candidates。"
                    )
            if review_decision is not None:
                # 校验提交时的正式基础，不能在审核时用最新修订替旧候选重新定基。
                # 旧技能未登记基础时，仅允许在尚无正式版的情况下首次发布。
                candidate = assets.get_revision(asset_id, review_decision.reviewed_revision)
                if candidate.formal_base_revision != formal_base:
                    raise RevisionConflictError(
                        "候选的正式基础已变化或未登记；请重读正式全文后组装并重新提交。"
                    )
        if knowledge_metadata is not None:
            if review_decision is not None:
                inheritance_revision = review_decision.reviewed_revision
            else:
                inheritance_revision = formal_base if summary_refresh is None else None
            if formal is not None and (statement != formal.statement or candidate_changes):
                # 权威检查在写事务里，省略清单和事务外通过均不能绕过。
                assemble_candidate(
                    base_revision=formal.revision,
                    base_body=formal.statement,
                    candidate_body=statement,
                    changes=candidate_changes,
                )
            elif formal is None and candidate_changes:
                raise InvalidInputError("没有正式全文时不能声明相对正式版的差异。")
            if inheritance_revision is not None:
                inherited_links = assets.list_revision_sources(asset_id, inheritance_revision)
                if review_decision is None and formal is not None:
                    old_citations = tuple(
                        item.to_input()
                        for item in KnowledgeRepository(connection).list_revision_citations(
                            asset_id, formal.revision
                        )
                    )
                    effective_citations = _updated_citations(
                        base_body=formal.statement,
                        candidate_body=statement,
                        previous=old_citations,
                        explicit=citations,
                    )
                    inherited_links = _retained_evidence_links(
                        inherited=inherited_links,
                        previous_citations=old_citations,
                        current_citations=effective_citations,
                        replaces_full_body=_replaces_full_body(
                            formal.statement, statement, candidate_changes
                        ),
                    )
            for role in evidence_roles:
                if role.source_id == f"knowledge-source-{asset_id}" and (
                    role.role is not EvidenceRole.SELF_ARCHIVE
                ):
                    raise InvalidInputError("正文自身的存档只能登记为 self_archive。")
            links = tuple(
                SourceLinkRecord(source_key[0], source_key[1])
                for source_key in sorted(
                    {(source_id, source_version)}
                    | {(link.source_id, link.source_version) for link in inherited_links}
                    | {(role.source_id, role.source_version) for role in evidence_roles}
                    | {(item.source_id, item.source_version) for item in effective_citations}
                )
            )
            require_active_sources(connection=connection, storage=self._service, source_links=links)
            require_valid_citations(
                connection=connection,
                storage=self._service,
                body=statement,
                citations=effective_citations,
            )
        if revision == 1:
            assets.add_asset(asset_id, kind=kind, created_at=timestamp)

        if knowledge_metadata is not None and partition is not None:
            # 条目分区与修订**同一个事务**：asset_revision 有指向 asset 的外键，
            # 而分区表同样引用 asset，因此条目必须先于修订插入。
            knowledge = KnowledgeRepository(connection)
            if knowledge.find_entry(asset_id) is None:
                knowledge.add_entry(
                    KnowledgeEntryRecord(
                        asset_id=asset_id,
                        partition=partition,
                        state=KnowledgeState.ACTIVE,
                        created_at=timestamp,
                        updated_at=timestamp,
                    )
                )

        assets.add_revision(
            AssetRevisionRecord(
                asset_id=asset_id,
                revision=revision,
                statement=statement,
                scope=scope,
                published_state=published_state,
                verification_state=verification_state,
                source_id=source_id,
                source_version=source_version,
                base_revision=None if revision == 1 else revision - 1,
                # 只有**已发布**修订才主张 current：待审修订是提案，不是正式当前版本。
                # 否则仅有写权限的调用方提交一个待审提案，就会把已发布的当前版本
                # 静默降级，正式内容在检索中消失（规范 §3：待审与正式分开处理）。
                is_current=published_state is PublishedState.PUBLISHED,
                created_at=timestamp,
                statement_type=statement_type,
                assertion_basis=assertion_basis,
                verification_scope=verification_scope,
                formal_base_revision=formal_base,
            )
        )
        if skill_metadata is not None:
            CatalogRepository(connection).save_skill_metadata(asset_id, revision, skill_metadata)
        if knowledge_metadata is not None:
            if partition is None:  # pragma: no cover - 调用方已保证成对出现
                raise InvalidInputError("knowledge metadata requires a partition")
            KnowledgeRepository(connection).save_revision_metadata(
                asset_id, revision, knowledge_metadata
            )
            KnowledgeRepository(connection).touch_entry(asset_id, updated_at=timestamp)
        if candidate_changes:
            # 差异清单与修订同事务（见 publish_asset_revision 的说明）。
            # 序号由**本处**按清单顺序分配（从 1 开始），使回读顺序与调用方给出的
            # 顺序一致，而不是依赖插入先后或 rowid。
            KnowledgeRepository(connection).save_candidate_changes(
                tuple(
                    CandidateChangeRecord(
                        asset_id=asset_id,
                        revision=revision,
                        ordinal=ordinal,
                        change_kind=change.kind,
                        anchor=change.anchor,
                        replacement=change.replacement,
                        basis=change.basis,
                        recorded_at=timestamp,
                    )
                    for ordinal, change in enumerate(candidate_changes, start=1)
                )
            )
        if knowledge_metadata is not None:
            knowledge = KnowledgeRepository(connection)
            knowledge.copy_asset_revision_sources(asset_id=asset_id, revision=revision, links=links)
        if knowledge_metadata is not None and inheritance_revision is not None:
            _inherit_evidence_links(
                connection=connection,
                asset_id=asset_id,
                revision=revision,
                inherited_revision=inheritance_revision,
                inherited_links=inherited_links,
                timestamp=timestamp,
            )
        for role in evidence_roles:
            # 角色行引用 (asset_id, revision, source_id, source_version)：add_revision 已把
            # 主来源登记进 asset_revision_source，因此主来源一定能定角色；其他来源必须
            # 事先关联，否则外键拒绝——这正是「不能凭空造出一条引用」的落点。
            _upsert_evidence_role(
                connection=connection,
                asset_id=asset_id,
                revision=revision,
                role=role,
                timestamp=timestamp,
            )
        if knowledge_metadata is not None and source_id == f"knowledge-source-{asset_id}":
            _upsert_evidence_role(
                connection=connection,
                asset_id=asset_id,
                revision=revision,
                role=EvidenceRoleRecordInput(
                    source_id=source_id,
                    source_version=source_version,
                    role=EvidenceRole.SELF_ARCHIVE,
                    note="本条目正文自身的存档",
                ),
                timestamp=timestamp,
            )
        if effective_citations:
            KnowledgeRepository(connection).save_revision_citations(
                tuple(
                    RevisionCitationRecord(
                        asset_id=asset_id,
                        revision=revision,
                        ordinal=ordinal,
                        source_id=citation.source_id,
                        source_version=citation.source_version,
                        statement_start=citation.statement_start,
                        statement_end=citation.statement_end,
                        source_start=citation.source_start,
                        source_end=citation.source_end,
                    )
                    for ordinal, citation in enumerate(effective_citations, start=1)
                )
            )
        extra_events: tuple[AdditionalAuditEvent, ...] = ()
        if summary_refresh is not None:
            SummaryRepository(connection).save_revision(
                summary_id=asset_id,
                revision=revision,
                refresh=summary_refresh,
                completed_at=timestamp,
            )
        if review_decision is not None:
            # 裁定留痕写入**本事务**：它必须与新正式修订同生共死。
            KnowledgeRepository(connection).add_review_decision(
                KnowledgeReviewDecisionRecord(
                    decision_id=uuid4().hex,
                    asset_id=asset_id,
                    revision=review_decision.reviewed_revision,
                    decision=review_decision.decision,
                    reason=review_decision.reason,
                    decided_at=timestamp,
                    subject_id=review_decision.subject_id,
                )
            )
            extra_events = (
                AdditionalAuditEvent(
                    action=review_decision.audit_action,
                    subject_kind=SubjectKind.REVISION,
                    subject_id=asset_id,
                    subject_version=review_decision.reviewed_revision,
                    detail=f"decision={review_decision.decision.value}",
                ),
            )
        return MutationResult(
            entity_id=asset_id,
            revision=revision,
            subject_kind=SubjectKind.REVISION,
            detail=f"published_state={published_state.value}",
            extra_events=extra_events,
        )


def _inherit_evidence_links(
    *,
    connection: sqlite3.Connection,
    asset_id: str,
    revision: int,
    inherited_revision: int,
    inherited_links: tuple[SourceLinkRecord, ...],
    timestamp: str,
) -> None:
    """从正式基础或被批准候选继承仍需的来源，保留其确切角色。"""
    knowledge = KnowledgeRepository(connection)
    if not inherited_links:
        return
    knowledge.copy_asset_revision_sources(
        asset_id=asset_id, revision=revision, links=inherited_links
    )
    for link in inherited_links:
        previous_role = knowledge.find_revision_source_role(
            asset_id, inherited_revision, link.source_id, link.source_version
        )
        if previous_role is None:
            # 未登记过的角色继续保持未知，不能以「继承」补成已判断的 supporting。
            continue
        knowledge.save_revision_source_role(
            RevisionSourceRoleRecord(
                asset_id=asset_id,
                revision=revision,
                source_id=link.source_id,
                source_version=link.source_version,
                role=(
                    EvidenceRole.SELF_ARCHIVE
                    if link.source_id == f"knowledge-source-{asset_id}"
                    else previous_role.role
                ),
                note=previous_role.note,
                recorded_at=timestamp,
            )
        )


def _updated_citations(
    *,
    base_body: str,
    candidate_body: str,
    previous: tuple[EvidenceCitationInput, ...],
    explicit: tuple[EvidenceCitationInput, ...],
) -> tuple[EvidenceCitationInput, ...]:
    """未改结论精确重定位；调用方为相同结论明确给出的依据替代旧引用。"""
    if base_body == candidate_body:
        # 正文未动时原坐标仍确切；替换第一处依据不会影响文字相同的第二处。
        inherited = previous
    else:
        explicit_positions: dict[str, set[tuple[int, int]]] = {}
        previous_positions: dict[str, set[tuple[int, int]]] = {}
        for item in explicit:
            text = candidate_body[item.statement_start : item.statement_end]
            explicit_positions.setdefault(text, set()).add(
                (item.statement_start, item.statement_end)
            )
        for item in previous:
            text = base_body[item.statement_start : item.statement_end]
            previous_positions.setdefault(text, set()).add(
                (item.statement_start, item.statement_end)
            )
        inherited = remap_citations(
            base_body=base_body,
            candidate_body=candidate_body,
            citations=tuple(
                item
                for item in previous
                if len(
                    explicit_positions.get(
                        base_body[item.statement_start : item.statement_end], set()
                    )
                )
                < len(previous_positions[base_body[item.statement_start : item.statement_end]])
            ),
        )
    explicit_ranges = {(item.statement_start, item.statement_end) for item in explicit}
    merged = tuple(
        dict.fromkeys(
            (
                *(
                    item
                    for item in inherited
                    if (item.statement_start, item.statement_end) not in explicit_ranges
                ),
                *explicit,
            )
        )
    )
    if len(merged) > MAX_CITATIONS:
        raise InvalidInputError(f"一次修订最多 {MAX_CITATIONS} 项引用。")
    return merged


def _retained_evidence_links(
    *,
    inherited: tuple[SourceLinkRecord, ...],
    previous_citations: tuple[EvidenceCitationInput, ...],
    current_citations: tuple[EvidenceCitationInput, ...],
    replaces_full_body: bool,
) -> tuple[SourceLinkRecord, ...]:
    """删改后的旧依据不挂到新结论；未知细分的依据只有整文重建时才移除。"""
    previously_cited = {(item.source_id, item.source_version) for item in previous_citations}
    currently_cited = {(item.source_id, item.source_version) for item in current_citations}
    return tuple(
        link
        for link in inherited
        if (link.source_id, link.source_version) in currently_cited
        or (
            (link.source_id, link.source_version) not in previously_cited and not replaces_full_body
        )
    )


def _replaces_full_body(
    base_body: str, candidate_body: str, changes: tuple[CandidateChange, ...]
) -> bool:
    """只认显式整文替换的完整差异，不能由「没有引用」推定旧依据不再需要。"""
    for change in changes:
        if (
            change.kind is CandidateChangeKind.MODIFIED
            and change.anchor.strip() == base_body.strip()
            and change.replacement.strip() == candidate_body.strip()
        ):
            return True
    removed = any(
        change.kind is CandidateChangeKind.REMOVED and change.anchor.strip() == base_body.strip()
        for change in changes
    )
    added = any(
        change.kind is CandidateChangeKind.ADDED
        and change.replacement.strip() == candidate_body.strip()
        for change in changes
    )
    return removed and added


def _upsert_evidence_role(
    *,
    connection: sqlite3.Connection,
    asset_id: str,
    revision: int,
    role: EvidenceRoleRecordInput,
    timestamp: str,
) -> None:
    """写入调用方显式登记的证据角色，覆盖继承来的默认角色。

    显式声明比继承更强：继承只是「上一版用了这份材料」，显式角色是「这份材料在这条
    修订里扮演什么角色」。因此这里用替换语义而不是拒绝冲突。
    """
    knowledge = KnowledgeRepository(connection)
    knowledge.replace_revision_source_role(
        RevisionSourceRoleRecord(
            asset_id=asset_id,
            revision=revision,
            source_id=role.source_id,
            source_version=role.source_version,
            role=role.role,
            note=role.note,
            recorded_at=timestamp,
        )
    )


def _require_matching_asset_kind(
    *, connection: sqlite3.Connection, asset_id: str, requested_kind: AssetKind
) -> None:
    """已存在资产的种类不可被新的修订请求改变。

    种类决定后续元信息属于哪张表（技能元信息或知识分区/修订元信息）。若允许修订
    改种类，同一个 ``asset_id`` 下会写出两类互不兼容的记录，而 ``asset`` 行仍保留
    旧种类，查询方看到「身份说 A、内容说 B」的静默不一致。校验在写事务内、任何
    正式写入之前完成；资产尚不存在时直接通过，由调用方按首次写入处理。
    """
    row = connection.execute("SELECT kind FROM asset WHERE asset_id = ?", (asset_id,)).fetchone()
    if row is None:
        return
    raw: object = row[0]
    if not isinstance(raw, str):
        raise StorageFailedError(f"asset {asset_id} has an unrecognized kind: {raw!r}")
    try:
        existing = AssetKind(raw)
    except ValueError as exc:
        raise StorageFailedError(f"asset {asset_id} has an unrecognized kind: {raw!r}") from exc
    if existing is not requested_kind:
        raise InvalidInputError(
            f"asset kind mismatch for {asset_id}: "
            f"existing={existing.value}, requested={requested_kind.value}"
        )


def _require_same_subject(context: WriteContext, key: IdempotencyKey) -> None:
    """幂等键的主体必须是本次调用的主体。

    否则 A 可以用 B 的键占用结果，使 B 的合法重试被误判为异载荷冲突。
    """
    if key.subject_id != context.subject_id:
        raise InvalidInputError("idempotency key subject does not match the trusted subject")


def _require_matching_action(key: IdempotencyKey, expected: str) -> None:
    """幂等键的操作必须与用例实际执行的操作一致。

    允许调用方自报操作会让「同一逻辑操作」失去约束：不同操作可以用同一 scope
    各写一次，审计里却只出现用例的固定动作。
    """
    if key.action != expected:
        raise InvalidInputError(f"idempotency key action must be {expected!r}, got {key.action!r}")


def _validate_source_timestamp(
    value: str | None, *, field: str, allow_blank: bool = False
) -> str | None:
    """已知来源时间须带时区；新字段空白报错，旧发生时间保留空白未知规则。"""
    if value is None:
        return None
    if not isinstance(value, str):
        raise InvalidInputError(f"{field} must be an ISO-8601 timestamp")
    if not value.strip():
        if allow_blank:
            return None
        raise InvalidInputError(f"{field} must not be blank; use null for unknown time")
    if value != value.strip():
        raise InvalidInputError(f"{field} must not have surrounding whitespace")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise InvalidInputError(f"{field} must be an ISO-8601 timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise InvalidInputError(f"{field} must include a timezone offset")
    return value


def _next_revision(
    *,
    assets: AssetRepository,
    asset_id: str,
    expected_revision: int | None,
) -> int:
    """按基础修订号决定本次应写入的修订号。

    冲突时抛 ``RevisionConflictError``；调用方事务回滚，既有内容不被覆盖。
    """
    current = assets.latest_revision(asset_id)
    if expected_revision is None:
        if current is not None:
            raise RevisionConflictError(
                f"asset already exists at revision {current}; expected_revision was omitted"
            )
        return 1
    if current is None:
        raise RevisionConflictError(
            f"asset does not exist; expected_revision was {expected_revision}"
        )
    if current != expected_revision:
        raise RevisionConflictError(
            f"base revision mismatch for {asset_id}: "
            f"expected {expected_revision} but current is {current}"
        )
    return current + 1


def parse_reference_revision(reference: str) -> int:
    """从 ``entity:rN`` 形式的引用中取回修订号。"""
    entity, separator, revision_text = reference.rpartition(":r")
    if not separator or not entity:
        raise StorageFailedError(f"stored result reference is malformed: {reference}")
    try:
        return int(revision_text)
    except ValueError as exc:
        raise StorageFailedError(f"stored result reference is malformed: {reference}") from exc
