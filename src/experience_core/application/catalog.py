"""技能管理复用已有源登记、资产修订、审核能力和备份，不另造资产库。"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from uuid import uuid4

from experience_core.adapters.sqlite.catalog import (
    CatalogRepository,
    MemoSummary,
    PendingSkillSummary,
    SkillPendingCursor,
    SkillSummary,
)
from experience_core.adapters.sqlite.knowledge import (
    KnowledgeRepository,
    KnowledgeReviewDecisionRecord,
)
from experience_core.adapters.sqlite.repository import (
    AssetRepository,
    AssetRevisionRecord,
    AuditRepository,
    HistoryCursor,
)
from experience_core.application.knowledge import serialize_response
from experience_core.application.storage import StorageService
from experience_core.application.writes import (
    PUBLISH_ASSET_ACTION,
    REGISTER_SOURCE_ACTION,
    REVIEW_ASSET_ACTION,
    MutationResult,
    WriteCoordinator,
    WriteOutcome,
)
from experience_core.domain.catalog import SkillMetadata
from experience_core.domain.knowledge import (
    CONTRACT_VERSION,
    ReviewDecision,
    ReviewDecisionRecordInput,
)
from experience_core.domain.screening import screen_text
from experience_core.domain.storage import AssetKind, PublishedState, SubjectKind
from experience_core.domain.writes import Capability, IdempotencyKey, WriteContext, WritePayload
from experience_core.errors import InvalidInputError

SKILL_PENDING_MAX_BYTES = 8192
SKILL_PAGE_MAX_ITEMS = 100
SKILL_REVIEW_APPROVE_ACTION = "skill.review.approve"
SKILL_REVIEW_REJECT_ACTION = "skill.review.reject"


@dataclass(frozen=True)
class SkillDetail:
    metadata: SkillMetadata
    revision: AssetRevisionRecord


@dataclass(frozen=True)
class SkillPendingPage:
    items: tuple[PendingSkillSummary, ...]
    next_cursor: str | None
    truncated: bool
    bytes_used: int
    budget_bytes: int = SKILL_PENDING_MAX_BYTES

    def to_dict(self) -> dict[str, object]:
        return {
            "items": [
                {
                    "asset_id": item.asset_id,
                    "revision": item.revision,
                    "title": item.title,
                    "tags": list(item.tags),
                    "published_state": item.published_state.value,
                    "current_revision": item.current_revision,
                    "created_at": item.created_at,
                    "verification_state": item.verification_state.value,
                    "source": {"source_id": item.source_id, "source_version": item.source_version},
                }
                for item in self.items
            ],
            "next_cursor": self.next_cursor,
            "truncated": self.truncated,
            "bytes_used": self.bytes_used,
            "budget_bytes": self.budget_bytes,
        }


@dataclass(frozen=True)
class SkillHistoryPage:
    events: tuple[dict[str, object], ...]
    next_after: int | None

    def to_dict(self) -> dict[str, object]:
        return {"events": list(self.events), "next_after": self.next_after}


class CatalogService:
    def __init__(self, storage: StorageService, context: WriteContext) -> None:
        self.storage = storage
        self.context = context

    def tags(self) -> tuple[str, ...]:
        self.context.require(Capability.READ)
        with self.storage.open() as connection:
            return CatalogRepository(connection.raw).tags()

    def skills(self, query: str = "", tag: str | None = None) -> tuple[SkillSummary, ...]:
        self.context.require(Capability.READ)
        with self.storage.open() as connection:
            return CatalogRepository(connection.raw).list_skills(query, tag)

    def pending_skills(self, *, limit: int = 20, cursor: str | None = None) -> SkillPendingPage:
        """只读待审元信息；以稳定续查标记保留受数量或字节预算截断的候选。"""
        self.context.require(Capability.READ)
        _validate_limit(limit)
        parsed_cursor = None if cursor is None else SkillPendingCursor.from_token(cursor)
        with self.storage.open() as connection:
            rows, has_more = CatalogRepository(connection.raw).list_pending_skills(
                limit=limit, cursor=parsed_cursor
            )
        # 元信息有界，但多条叠加仍可能超过预算；按最终 CLI 包装和编码计量。
        for count in range(len(rows), -1, -1):
            kept = rows[:count]
            truncated = has_more or count < len(rows)
            next_cursor = (
                SkillPendingCursor(
                    kept[-1].created_at, kept[-1].asset_id, kept[-1].revision
                ).to_token()
                if kept and truncated
                else None
            )
            page = _measure_pending_page(kept, next_cursor, truncated)
            if page.bytes_used <= SKILL_PENDING_MAX_BYTES:
                if rows and not kept:
                    raise InvalidInputError("单条技能元信息超过待审列表预算，请缩短名称或标签。")
                return page
        raise InvalidInputError("技能待审响应无法满足字节预算。")

    def skill_history(
        self, asset_id: str, *, limit: int = 20, after: int | None = None
    ) -> SkillHistoryPage:
        """按审计序号续查技能历史，裁定事件附带依据；不读取技能正文。"""
        self.context.require(Capability.READ)
        _validate_limit(limit)
        if after is not None:
            _validate_revision(after, field="after")
        _validate_asset_id(asset_id)
        with self.storage.open() as connection:
            _require_skill(connection.raw, asset_id)
            page = AuditRepository(connection.raw).read_subject_history_page(
                subject_kinds=(SubjectKind.REVISION, SubjectKind.ASSET),
                subject_id=asset_id,
                limit=limit,
                after=None if after is None else HistoryCursor(after),
            )
            events: list[dict[str, object]] = []
            for event in page.events:
                payload: dict[str, object] = {
                    "sequence": event.sequence,
                    "occurred_at": event.occurred_at,
                    "action": event.action,
                    "revision": event.subject_version,
                    "detail": event.detail,
                }
                if event.action in {SKILL_REVIEW_APPROVE_ACTION, SKILL_REVIEW_REJECT_ACTION}:
                    if event.subject_version is None:
                        raise InvalidInputError("技能裁定事件缺少修订号。")
                    decisions = KnowledgeRepository(connection.raw).list_review_decisions(
                        asset_id, event.subject_version
                    )
                    if decisions:
                        decision = decisions[0]
                        payload["decision"] = {
                            "decision": decision.decision.value,
                            "reason": decision.reason,
                            "subject_id": decision.subject_id,
                            "revision": decision.revision,
                            "decided_at": decision.decided_at,
                        }
                events.append(payload)
        return SkillHistoryPage(
            tuple(events), None if page.next_cursor is None else page.next_cursor.sequence
        )

    def memos(self, query: str = "", tag: str | None = None) -> tuple[MemoSummary, ...]:
        self.context.require(Capability.READ)
        with self.storage.open() as connection:
            return CatalogRepository(connection.raw).list_memos(query, tag)

    def read_memo(self, source_id: str, version: int) -> str:
        self.context.require(Capability.READ)
        return self.storage.read_source_text(source_id, version).decode("utf-8-sig")

    def read_skill(self, asset_id: str, revision: int) -> SkillDetail:
        self.context.require(Capability.READ)
        _validate_asset_id(asset_id)
        _validate_revision(revision)
        with self.storage.open() as connection:
            _require_skill(connection.raw, asset_id)
            record = AssetRepository(connection.raw).get_revision(asset_id, revision)
            row = connection.raw.execute(
                "SELECT title FROM skill_revision_metadata WHERE asset_id=? AND revision=?",
                (asset_id, revision),
            ).fetchone()
            metadata = SkillMetadata(
                asset_id if row is None else str(row["title"]),
                CatalogRepository(connection.raw).skill_tags(asset_id, revision),
            )
        return SkillDetail(metadata, record)

    def save_skill(
        self,
        title: str,
        body: str,
        tags: tuple[str, ...],
        *,
        asset_id: str | None = None,
        expected_revision: int | None = None,
        request_id: str | None = None,
    ) -> WriteOutcome:
        self.context.require(Capability.WRITE)
        metadata = SkillMetadata(title, tags)
        if not body.strip() or len(body) > 100000:
            raise InvalidInputError("技能正文须为 1—100000 字。")
        if screen_text(body).restricted:
            raise InvalidInputError("正文疑似含真实凭据，请移除秘密后保存技能。")
        request = request_id or uuid4().hex
        target = asset_id or "skill-" + request
        writer = WriteCoordinator(StorageService(self.storage.paths, text_collection="skills"))
        # 同 KnowledgeService.submit：先拒绝跨种类复用，再登记来源，避免留下
        # 注定无主的来源与审计/幂等记录；事务内校验仍是权威保护。
        writer.require_matching_asset_kind(asset_id=target, requested_kind=AssetKind.SKILL)
        source = writer.register_source(
            context=self.context,
            key=IdempotencyKey(
                self.context.subject_id, REGISTER_SOURCE_ACTION, request + "-source"
            ),
            source_id="skill-source-" + target,
            display_name=metadata.title,
            payload=body.encode("utf-8"),
            origin_uri="skill:" + target,
        )
        return writer.publish_asset_revision(
            context=self.context,
            key=IdempotencyKey(
                self.context.subject_id, PUBLISH_ASSET_ACTION, request + "-revision"
            ),
            asset_id=target,
            kind=AssetKind.SKILL,
            statement=body,
            source_id="skill-source-" + target,
            source_version=source.revision,
            expected_revision=expected_revision,
            skill_metadata=metadata,
        )

    def publish_skill(
        self,
        asset_id: str,
        revision: int,
        *,
        review_context: WriteContext,
        request_id: str,
    ) -> WriteOutcome:
        """兼容原桌面确认入口，所有发布均经过统一裁定用例。"""
        return self.review_skill(
            asset_id,
            revision,
            review_context=review_context,
            request_id=request_id,
            decision=ReviewDecision.APPROVED,
            reason="用户在桌面确认发布此技能修订。",
        )

    def review_skill(
        self,
        asset_id: str,
        revision: int,
        *,
        review_context: WriteContext,
        request_id: str,
        decision: ReviewDecision,
        reason: str,
    ) -> WriteOutcome:
        """裁定确切技能候选；批准、驳回均可重试，正式变更与留痕同事务。"""
        review_context.require(Capability.WRITE)
        review_context.require(Capability.REVIEW)
        if not isinstance(decision, ReviewDecision):
            raise InvalidInputError("技能裁定必须为 approved 或 rejected。")
        if not isinstance(reason, str) or not reason.strip():
            raise InvalidInputError("裁定必须给出依据。")
        if (
            not isinstance(request_id, str)
            or not request_id.strip()
            or request_id != request_id.strip()
        ):
            raise InvalidInputError("request_id 必须是非空且无首尾空白的文字。")
        scope = "skill-review:" + request_id
        # 两种决定在同一幂等动作下竞争；权威判定由写协调器的事务串行化。
        key = IdempotencyKey(review_context.subject_id, REVIEW_ASSET_ACTION, scope)
        detail = self.read_skill(asset_id, revision)
        record = detail.revision
        if record.published_state is not PublishedState.PENDING_REVIEW:
            raise InvalidInputError("所选修订不是待审技能。")
        with self.storage.open() as connection:
            latest_revision = AssetRepository(connection.raw).latest_revision(asset_id)
        writer = WriteCoordinator(self.storage)
        if decision is ReviewDecision.REJECTED:
            return writer.apply_mutation(
                context=review_context,
                key=key,
                action=SKILL_REVIEW_REJECT_ACTION,
                payload=WritePayload(
                    target_kind="skill_revision",
                    target_id=asset_id,
                    expected_revision=revision,
                    fields=(("decision", decision.value), ("reason", reason)),
                ),
                mutate=lambda connection, timestamp: _reject_skill(
                    connection, asset_id, revision, reason, review_context.subject_id, timestamp
                ),
            )
        return writer.publish_asset_revision(
            context=review_context,
            key=key,
            asset_id=asset_id,
            kind=AssetKind.SKILL,
            statement=record.statement,
            source_id=record.source_id,
            source_version=record.source_version,
            expected_revision=latest_revision,
            fingerprint_expected_revision=revision,
            scope=record.scope,
            published_state=PublishedState.PUBLISHED,
            verification_state=record.verification_state,
            statement_type=record.statement_type,
            skill_metadata=detail.metadata,
            review_decision=ReviewDecisionRecordInput(
                reviewed_revision=revision,
                decision=decision,
                reason=reason,
                subject_id=review_context.subject_id,
                audit_action=SKILL_REVIEW_APPROVE_ACTION,
            ),
        )


def _validate_revision(revision: int, *, field: str = "revision") -> None:
    if isinstance(revision, bool) or not isinstance(revision, int) or revision <= 0:
        raise InvalidInputError(f"{field} 必须是正整数。")


def _validate_asset_id(asset_id: str) -> None:
    if not isinstance(asset_id, str) or not asset_id.strip():
        raise InvalidInputError("asset_id 必须是非空文字。")


def _validate_limit(limit: int) -> None:
    _validate_revision(limit, field="limit")
    if limit > SKILL_PAGE_MAX_ITEMS:
        raise InvalidInputError(f"limit 不能超过 {SKILL_PAGE_MAX_ITEMS}。")


def _require_skill(connection: sqlite3.Connection, asset_id: str) -> None:
    row = connection.execute("SELECT kind FROM asset WHERE asset_id=?", (asset_id,)).fetchone()
    if row is None or str(row["kind"]) != AssetKind.SKILL.value:
        raise InvalidInputError("所选记录不是技能。")


def _measure_pending_page(
    items: tuple[PendingSkillSummary, ...], next_cursor: str | None, truncated: bool
) -> SkillPendingPage:
    bytes_used = 0
    while True:
        page = SkillPendingPage(items, next_cursor, truncated, bytes_used)
        measured = len(
            serialize_response(
                {"ok": True, "contract_version": CONTRACT_VERSION, "pending": page.to_dict()}
            ).encode("utf-8")
        )
        if measured == bytes_used:
            return page
        bytes_used = measured


def _reject_skill(
    connection: sqlite3.Connection,
    asset_id: str,
    revision: int,
    reason: str,
    subject_id: str,
    timestamp: str,
) -> MutationResult:
    repository = KnowledgeRepository(connection)
    if repository.list_review_decisions(asset_id, revision):
        raise InvalidInputError(f"修订 {asset_id} r{revision} 已有裁定记录。")
    repository.add_review_decision(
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
    return MutationResult(asset_id, revision, SubjectKind.REVISION, "decision=rejected")
