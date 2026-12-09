"""可靠写入保护回归：资产 kind 不可变与导入写权限前置。

覆盖两处已审查缺陷：

- Q01/R01：已存在资产的 kind 不能被新的修订请求改变。知识资产被技能提交复用、
  技能资产被知识提交复用（待审与正式状态）都必须被同一写事务拒绝，且拒绝前后
  资产、修订、待审、审计事件与幂等记录不变。
- S01：会持久化清单的 ``ImportService.scan`` 与 ``ImportService.run`` 必须在任何
  读写副作用前要求 ``WRITE``；空批次、无待处理项与已完成批次都不能靠后续来源
  登记的晚失败来兜底。

全部使用合成材料与临时磁盘库，不读取私人资料、不联网、不调用模型。
"""

from __future__ import annotations

import unittest
from dataclasses import replace
from pathlib import Path

from experience_core.adapters.files.source_reader import (
    CodexMemorySourceReader,
    TextFileSourceReader,
)
from experience_core.adapters.sqlite.repository import AssetRepository
from experience_core.application.catalog import CatalogService
from experience_core.application.imports_service import ImportRunReport, ImportService, ScanSummary
from experience_core.application.knowledge import KnowledgeService, SubmitResult
from experience_core.application.storage import StoragePaths, StorageService
from experience_core.application.writes import (
    PUBLISH_ASSET_ACTION,
    WriteCoordinator,
    WriteOutcome,
)
from experience_core.domain.imports import ImportBatchState, SourceSelection
from experience_core.domain.knowledge import (
    KnowledgeMetadata,
    KnowledgeOrigin,
    KnowledgePartition,
    ReviewDecision,
)
from experience_core.domain.storage import AssetKind, PublishedState
from experience_core.domain.writes import (
    Capability,
    IdempotencyKey,
    WriteContext,
    WriteStatus,
)
from experience_core.errors import InvalidInputError, PermissionDeniedError
from tests.support.temp_dirs import temp_work_dir

_SUBJECT = "local-user"
_NOW = "2026-11-06T00:00:00+00:00"


def _context(*capabilities: Capability) -> WriteContext:
    """构造受信写上下文；默认持有写与读能力。"""
    if not capabilities:
        capabilities = (Capability.WRITE, Capability.READ)
    return WriteContext(
        subject_id=_SUBJECT,
        capabilities=frozenset(capabilities),
        trace_id="reliability-test",
    )


class _WriteGuardCase(unittest.TestCase):
    """临时磁盘库、真实知识/技能服务与写入协调器。"""

    def setUp(self) -> None:
        self._work = temp_work_dir()
        self.work_dir = self._work.__enter__()
        self.storage = StorageService(StoragePaths(data_dir=self.work_dir / "data"))
        self.storage.initialize(now=_NOW)
        self.writer_context = _context(Capability.WRITE, Capability.READ, Capability.INGEST)
        self.knowledge = KnowledgeService(self.storage)
        self.catalog = CatalogService(self.storage, self.writer_context)
        self.coordinator = WriteCoordinator(self.storage)

    def tearDown(self) -> None:
        self._work.__exit__(None, None, None)

    # ---- 夹具：真实公开服务 ----

    def submit_knowledge(
        self,
        *,
        asset_id: str,
        body: str,
        scope: str,
        expected_revision: int | None = None,
        expected_formal_revision: int | None = None,
        origin: KnowledgeOrigin = KnowledgeOrigin.FAITHFUL,
        title: str = "合成知识",
        summary: str = "合成摘要",
        source_display_name: str = "合成知识来源",
        source_origin_uri: str | None = None,
        context: WriteContext | None = None,
    ) -> SubmitResult:
        return self.knowledge.submit(
            context=context or self.writer_context,
            key=IdempotencyKey(_SUBJECT, "knowledge.submit", scope),
            asset_id=asset_id,
            partition=KnowledgePartition.PERSONAL,
            origin=origin,
            metadata=KnowledgeMetadata(title=title, summary=summary, tags=("合成",)),
            body=body,
            source_display_name=source_display_name,
            source_origin_uri=source_origin_uri,
            expected_revision=expected_revision,
            expected_formal_revision=expected_formal_revision,
            now=_NOW,
        )

    def save_skill(
        self,
        *,
        asset_id: str,
        body: str,
        request_id: str,
        expected_revision: int | None = None,
        title: str = "合成技能",
        context: WriteContext | None = None,
    ) -> WriteOutcome:
        return CatalogService(self.storage, context or self.writer_context).save_skill(
            title,
            body,
            ("合成",),
            asset_id=asset_id,
            expected_revision=expected_revision,
            request_id=request_id,
        )

    # ---- 断言辅助 ----

    def snapshot(self) -> tuple[tuple[tuple[object, ...], ...], ...]:
        """资产、来源、修订、审计、幂等及两类元信息的完整持久状态。"""
        queries = (
            "SELECT asset_id, kind FROM asset ORDER BY asset_id",
            "SELECT source_id, source_version, display_name, content_fingerprint, "
            "origin_uri FROM source ORDER BY source_id, source_version",
            "SELECT source_id, source_version, locator, byte_size, encoding FROM source_text "
            "ORDER BY source_id, source_version",
            "SELECT asset_id, revision, statement, published_state, is_current, "
            "source_id, source_version, base_revision, formal_base_revision "
            "FROM asset_revision ORDER BY asset_id, revision",
            "SELECT sequence, action, subject_kind, subject_id, subject_version, detail "
            "FROM audit_event ORDER BY sequence",
            "SELECT subject_id, action, scope, request_fingerprint, result_reference "
            "FROM idempotency_record ORDER BY subject_id, action, scope",
            "SELECT asset_id, revision, title FROM skill_revision_metadata "
            "ORDER BY asset_id, revision",
            "SELECT asset_id, partition, state FROM knowledge_entry ORDER BY asset_id",
            "SELECT asset_id, revision, title, summary FROM knowledge_revision_metadata "
            "ORDER BY asset_id, revision",
        )
        with self.storage.open() as connection:
            return tuple(
                tuple(tuple(row) for row in connection.raw.execute(sql)) for sql in queries
            )

    def asset_kind(self, asset_id: str) -> str:
        with self.storage.open() as connection:
            row = connection.raw.execute(
                "SELECT kind FROM asset WHERE asset_id = ?", (asset_id,)
            ).fetchone()
        if row is None:
            raise AssertionError(f"asset not found: {asset_id}")
        return str(row[0])

    def latest_revision(self, asset_id: str) -> int | None:
        with self.storage.open() as connection:
            return AssetRepository(connection.raw).latest_revision(asset_id)


class AssetKindGuardTest(_WriteGuardCase):
    """Q01/R01：既有资产 kind 是身份的一部分，不能被修订请求改写。"""

    def test_skill_submission_cannot_reuse_a_knowledge_asset_id(self) -> None:
        knowledge_id = "shared-knowledge-id"
        self.submit_knowledge(
            asset_id=knowledge_id,
            body="知识正文",
            scope="seed-knowledge-for-skill-misuse",
        )
        self.assertEqual(self.asset_kind(knowledge_id), AssetKind.KNOWLEDGE.value)
        self.assertEqual(self.latest_revision(knowledge_id), 1)

        request_id = "skill-into-knowledge"
        title = "合成技能"
        body = "技能正文"
        before = self.snapshot()

        with self.assertRaises(InvalidInputError) as caught:
            self.save_skill(
                asset_id=knowledge_id,
                body=body,
                request_id=request_id,
                expected_revision=1,
                title=title,
            )

        self.assertIn("asset kind mismatch", str(caught.exception))
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.asset_kind(knowledge_id), AssetKind.KNOWLEDGE.value)
        self.assertEqual(self.latest_revision(knowledge_id), 1)

    def test_knowledge_submission_cannot_reuse_a_pending_skill_asset_id(self) -> None:
        skill_id = "shared-pending-skill"
        saved = self.save_skill(
            asset_id=skill_id,
            body="技能正文",
            request_id="seed-pending-skill",
        )
        self.assertEqual(saved.revision, 1)
        self.assertEqual(self.asset_kind(skill_id), AssetKind.SKILL.value)

        scope = "knowledge-into-pending-skill"
        body = "知识正文"
        display_name = "合成知识来源"
        before = self.snapshot()

        with self.assertRaises(InvalidInputError) as caught:
            self.submit_knowledge(
                asset_id=skill_id,
                body=body,
                scope=scope,
                expected_revision=1,
                source_display_name=display_name,
            )

        self.assertIn("asset kind mismatch", str(caught.exception))
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.asset_kind(skill_id), AssetKind.SKILL.value)
        self.assertEqual(self.latest_revision(skill_id), 1)
        self.assertEqual(
            [(item.asset_id, item.revision) for item in self.catalog.pending_skills().items],
            [(skill_id, 1)],
            "被拒的知识提交不得移除待审技能候选",
        )

    def test_knowledge_submission_cannot_reuse_a_published_skill_asset_id(self) -> None:
        skill_id = "shared-published-skill"
        saved = self.save_skill(
            asset_id=skill_id,
            body="技能正文",
            request_id="seed-published-skill",
        )
        reviewer = replace(
            self.writer_context,
            capabilities=frozenset({Capability.WRITE, Capability.READ, Capability.REVIEW}),
        )
        approved = self.catalog.review_skill(
            skill_id,
            saved.revision,
            review_context=reviewer,
            request_id="approve-published-skill",
            decision=ReviewDecision.APPROVED,
            reason="合成材料核验通过。",
        )
        self.assertEqual(approved.revision, 2)
        self.assertEqual(self.latest_revision(skill_id), 2)
        self.assertEqual(self.catalog.pending_skills().items, ())

        scope = "knowledge-into-published-skill"
        body = "知识正文"
        display_name = "合成知识来源"
        before = self.snapshot()

        with self.assertRaises(InvalidInputError) as caught:
            self.submit_knowledge(
                asset_id=skill_id,
                body=body,
                scope=scope,
                expected_revision=2,
                expected_formal_revision=2,
                source_display_name=display_name,
            )

        self.assertIn("asset kind mismatch", str(caught.exception))
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.asset_kind(skill_id), AssetKind.SKILL.value)
        self.assertEqual(self.latest_revision(skill_id), 2)
        with self.storage.open() as connection:
            current = AssetRepository(connection.raw).find_current_published_revision(skill_id)
        if current is None:
            raise AssertionError("published skill lost its current revision")
        self.assertEqual(current.revision, 2)
        self.assertEqual(current.statement, "技能正文")

    def test_write_coordinator_refuses_knowledge_revision_on_a_skill_asset(self) -> None:
        """绕过服务层形状校验，直接确认写内核的事务内 kind 保护。"""
        skill_id = "kernel-skill"
        saved = self.save_skill(
            asset_id=skill_id,
            body="技能正文",
            request_id="seed-kernel-skill",
        )
        with self.storage.open() as connection:
            record = AssetRepository(connection.raw).get_revision(skill_id, saved.revision)
        before = self.snapshot()

        with self.assertRaises(InvalidInputError) as caught:
            self.coordinator.publish_asset_revision(
                context=self.writer_context,
                key=IdempotencyKey(_SUBJECT, PUBLISH_ASSET_ACTION, "kernel-kind-mismatch"),
                asset_id=skill_id,
                kind=AssetKind.KNOWLEDGE,
                statement="知识正文",
                source_id=record.source_id,
                source_version=record.source_version,
                expected_revision=saved.revision,
                published_state=PublishedState.PUBLISHED,
            )

        self.assertIn("asset kind mismatch", str(caught.exception))
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.asset_kind(skill_id), AssetKind.SKILL.value)
        self.assertEqual(self.latest_revision(skill_id), saved.revision)

    def test_same_kind_skill_revision_and_idempotent_replay_still_work(self) -> None:
        skill_id = "legal-skill"
        first = self.save_skill(
            asset_id=skill_id,
            body="技能正文",
            request_id="legal-skill-1",
        )
        self.assertIs(first.status, WriteStatus.APPLIED)
        self.assertEqual(first.revision, 1)
        before = self.snapshot()

        replay = self.save_skill(
            asset_id=skill_id,
            body="技能正文",
            request_id="legal-skill-1",
        )
        self.assertIs(replay.status, WriteStatus.REUSED)
        self.assertEqual(replay.revision, 1)
        self.assertEqual(self.snapshot(), before)

        second = self.save_skill(
            asset_id=skill_id,
            body="技能正文第二版",
            request_id="legal-skill-2",
            expected_revision=1,
        )
        self.assertIs(second.status, WriteStatus.APPLIED)
        self.assertEqual(second.revision, 2)
        self.assertEqual(self.asset_kind(skill_id), AssetKind.SKILL.value)
        self.assertEqual(self.latest_revision(skill_id), 2)

    def test_same_kind_knowledge_revision_and_idempotent_replay_still_work(self) -> None:
        knowledge_id = "legal-knowledge"
        first = self.submit_knowledge(
            asset_id=knowledge_id,
            body="知识正文",
            scope="legal-knowledge-1",
        )
        self.assertIs(first.outcome.status, WriteStatus.APPLIED)
        self.assertEqual(first.outcome.revision, 1)
        before = self.snapshot()

        replay = self.submit_knowledge(
            asset_id=knowledge_id,
            body="知识正文",
            scope="legal-knowledge-1",
        )
        self.assertIs(replay.outcome.status, WriteStatus.REUSED)
        self.assertEqual(replay.outcome.revision, 1)
        self.assertEqual(self.snapshot(), before)

        second = self.submit_knowledge(
            asset_id=knowledge_id,
            body="知识正文",
            scope="legal-knowledge-2",
            expected_revision=1,
            expected_formal_revision=1,
            title="合成知识第二版",
        )
        self.assertIs(second.outcome.status, WriteStatus.APPLIED)
        self.assertEqual(second.outcome.revision, 2)
        self.assertEqual(self.asset_kind(knowledge_id), AssetKind.KNOWLEDGE.value)
        self.assertEqual(self.latest_revision(knowledge_id), 2)


class ImportWriteCapabilityTest(_WriteGuardCase):
    """S01：会持久化清单的导入入口必须在任何读写副作用前要求 WRITE。"""

    def setUp(self) -> None:
        super().setUp()
        self.root = self.work_dir / "sources"
        self.root.mkdir()
        self.selection = SourceSelection(roots=(str(self.root),))
        self.importer = ImportService(
            self.storage,
            readers=(
                TextFileSourceReader(self.selection),
                CodexMemorySourceReader(self.selection),
            ),
        )

    def write(self, name: str, content: str | bytes) -> Path:
        path = self.root / name
        payload = content.encode("utf-8") if isinstance(content, str) else content
        path.write_bytes(payload)
        return path

    def scan(self, context: WriteContext | None = None) -> ScanSummary:
        return self.importer.scan(self.selection, context=context or _context())

    def run_batch(self, batch_id: str, context: WriteContext | None = None) -> ImportRunReport:
        return self.importer.run(batch_id, context=context or _context())

    def import_snapshot(self) -> tuple[tuple[tuple[object, ...], ...], ...]:
        """批次、清单项、来源、受限暂存、审计与幂等记录的完整持久状态。"""
        queries = (
            "SELECT batch_id, state, subject_id, scanned_total FROM import_batch ORDER BY batch_id",
            "SELECT batch_id, item_index, locator, outcome, detail, failure, "
            "registered_source_id, registered_source_version FROM import_batch_item "
            "ORDER BY batch_id, item_index",
            "SELECT source_id, source_version, display_name FROM source "
            "ORDER BY source_id, source_version",
            "SELECT source_id, source_version, locator FROM source_text "
            "ORDER BY source_id, source_version",
            "SELECT restricted_id, batch_id, locator, released FROM restricted_source "
            "ORDER BY restricted_id, batch_id",
            "SELECT sequence, action, subject_kind, subject_id, subject_version "
            "FROM audit_event ORDER BY sequence",
            "SELECT subject_id, action, scope, result_reference FROM idempotency_record "
            "ORDER BY subject_id, action, scope",
        )
        with self.storage.open() as connection:
            return tuple(
                tuple(tuple(row) for row in connection.raw.execute(sql)) for sql in queries
            )

    def test_scan_requires_write_before_persisting(self) -> None:
        self.write("a.md", "合成正文\n")
        before = self.import_snapshot()

        with self.assertRaises(PermissionDeniedError):
            self.scan(_context(Capability.READ))

        self.assertEqual(self.import_snapshot(), before)
        self.assertEqual(self.import_snapshot()[0], (), "无 WRITE 时不得创建批次")

    def test_run_requires_write_before_completing_an_empty_batch(self) -> None:
        summary = self.scan(_context(Capability.WRITE))
        batch_id = summary.batch_id or ""
        self.assertEqual(summary.total, 0)
        self.assertTrue(batch_id)
        self.assertIs(self.importer.batch_state(batch_id), ImportBatchState.RUNNING)
        before = self.import_snapshot()

        with self.assertRaises(PermissionDeniedError):
            self.run_batch(batch_id, _context(Capability.READ))

        self.assertEqual(self.import_snapshot(), before)
        self.assertIs(
            self.importer.batch_state(batch_id),
            ImportBatchState.RUNNING,
            "无 WRITE 时不得把空批次标为完成",
        )

    def test_run_requires_write_before_completing_a_batch_with_no_pending_work(self) -> None:
        self.write("bad.md", b"\xff\xfe bad")
        summary = self.scan(_context(Capability.WRITE))
        batch_id = summary.batch_id or ""
        self.assertEqual(summary.failed, 1)
        self.assertIs(self.importer.batch_state(batch_id), ImportBatchState.RUNNING)
        before = self.import_snapshot()

        with self.assertRaises(PermissionDeniedError):
            self.run_batch(batch_id, _context(Capability.READ))

        self.assertEqual(self.import_snapshot(), before)
        self.assertIs(
            self.importer.batch_state(batch_id),
            ImportBatchState.RUNNING,
            "没有待处理项也不是跳过写权限的理由",
        )

    def test_run_requires_write_even_when_the_batch_is_already_completed(self) -> None:
        self.write("a.md", "合成正文\n")
        summary = self.scan(_context(Capability.WRITE))
        batch_id = summary.batch_id or ""
        self.run_batch(batch_id, _context(Capability.WRITE))
        self.assertIs(self.importer.batch_state(batch_id), ImportBatchState.COMPLETED)
        before = self.import_snapshot()

        with self.assertRaises(PermissionDeniedError):
            self.run_batch(batch_id, _context(Capability.READ))

        self.assertEqual(self.import_snapshot(), before)

    def test_scan_with_write_still_persists_the_batch(self) -> None:
        self.write("a.md", "合成正文\n")
        summary = self.scan(_context(Capability.WRITE))
        self.assertEqual(summary.total, 1)
        with self.storage.open() as connection:
            batch_count = connection.raw.execute("SELECT count(*) FROM import_batch").fetchone()
        if batch_count is None:
            raise AssertionError("batch count query returned no row")
        self.assertEqual(int(batch_count[0]), 1)


if __name__ == "__main__":
    unittest.main()
