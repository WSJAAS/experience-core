"""交付一审核发现的发布保护回归；全部资料与数据库均为合成临时数据。"""

from __future__ import annotations

import unittest
from pathlib import Path

from experience_core.adapters.sqlite.knowledge import KnowledgeRepository
from experience_core.adapters.sqlite.repository import AssetRepository, SourceRepository
from experience_core.application.knowledge import KnowledgeService, SubmitResult
from experience_core.application.storage import StoragePaths, StorageService
from experience_core.application.writes import WriteCoordinator, WriteOutcome
from experience_core.domain.candidates import CandidateChange
from experience_core.domain.evidence import EvidenceCitationInput
from experience_core.domain.knowledge import (
    EvidenceRoleRecordInput,
    KnowledgeMetadata,
    KnowledgeOrigin,
    KnowledgePartition,
    ReviewDecision,
)
from experience_core.domain.storage import (
    AssertionBasis,
    CandidateChangeKind,
    EvidenceRole,
    StatementType,
)
from experience_core.domain.writes import Capability, IdempotencyKey, WriteContext
from experience_core.errors import (
    IdempotencyConflictError,
    InvalidInputError,
    RevisionConflictError,
    SourceChangedError,
)
from tests.support.temp_dirs import temp_work_dir

_BASE = "必须保留记录。\n适用范围：仅本机。"
_NOW = "2026-10-04T00:00:00+00:00"


def _added(text: str) -> tuple[CandidateChange, ...]:
    return (CandidateChange(CandidateChangeKind.ADDED, "", text, "合成材料中的新增结果"),)


class KnowledgePublicationGuardsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = temp_work_dir()
        self.work_dir: Path = self._temp.__enter__()
        self.storage = StorageService(StoragePaths(data_dir=self.work_dir / "data"))
        self.storage.initialize(now=_NOW)
        self.knowledge = KnowledgeService(self.storage)
        self.context = WriteContext(
            subject_id="local-user",
            capabilities=frozenset({Capability.WRITE, Capability.INGEST, Capability.REVIEW}),
            trace_id="publication-test",
        )

    def tearDown(self) -> None:
        self._temp.__exit__(None, None, None)

    def submit(
        self,
        body: str,
        *,
        label: str,
        origin: KnowledgeOrigin = KnowledgeOrigin.FAITHFUL,
        latest: int | None = None,
        formal: int | None = None,
        changes: tuple[CandidateChange, ...] = (),
        roles: tuple[EvidenceRoleRecordInput, ...] = (),
        citations: tuple[EvidenceCitationInput, ...] = (),
        assertion_basis: AssertionBasis = AssertionBasis.FIXER_SELFTEST,
        verification_scope: str = "本机合成检查",
        statement_type: StatementType = StatementType.FACT,
    ) -> SubmitResult:
        return self.knowledge.submit(
            context=self.context,
            key=IdempotencyKey("local-user", "knowledge.submit", label),
            asset_id="k-1",
            partition=KnowledgePartition.PERSONAL,
            origin=origin,
            metadata=KnowledgeMetadata(title=label, summary=label),
            body=body,
            source_display_name="合成材料",
            expected_revision=latest,
            expected_formal_revision=formal,
            changes=changes,
            evidence_roles=roles,
            citations=citations,
            assertion_basis=assertion_basis,
            verification_scope=verification_scope,
            statement_type=statement_type,
            now=_NOW,
        )

    def approve(self, revision: int) -> SubmitResult:
        return self.knowledge.review(
            context=self.context,
            key=IdempotencyKey("local-user", "knowledge.review", f"approve-{revision}"),
            asset_id="k-1",
            revision=revision,
            decision=ReviewDecision.APPROVED,
            reason="合成裁定依据",
            now=_NOW,
        )

    def invalidate(self, source_id: str, version: int) -> None:
        self.knowledge.set_source_state(
            context=self.context,
            key=IdempotencyKey(
                "local-user", "knowledge.source.invalidate", f"withdraw-{source_id}-{version}"
            ),
            source_id=source_id,
            source_version=version,
            invalidated=True,
            reason="合成来源已撤回",
            now=_NOW,
        )

    def source(self, source_id: str, body: str) -> None:
        WriteCoordinator(self.storage).register_source(
            context=self.context,
            key=IdempotencyKey("local-user", "source.register", source_id),
            source_id=source_id,
            display_name="实际收到的合成材料",
            payload=body.encode("utf-8"),
            now=_NOW,
        )

    def test_delta_without_changes_cannot_replace_existing_formal_body(self) -> None:
        self.submit(_BASE, label="initial")
        with self.assertRaises(InvalidInputError):
            self.submit("仅新增结果。", label="delta", latest=1)
        self.assertEqual(self.knowledge.formal_text("k-1"), (1, _BASE))
        with self.storage.open() as connection:
            self.assertEqual(AssetRepository(connection.raw).latest_revision("k-1"), 1)

    def test_formal_base_and_latest_candidate_are_separate(self) -> None:
        self.submit(_BASE, label="initial")
        self.submit(
            _BASE + "\n甲完成。",
            label="a",
            origin=KnowledgeOrigin.CORRECTION,
            latest=1,
            formal=1,
            changes=_added("甲完成。"),
        )
        snapshot = self.knowledge.formal_snapshot("k-1")
        self.assertEqual(
            (snapshot.revision, snapshot.latest_revision, snapshot.body), (1, 2, _BASE)
        )
        result = self.submit(
            _BASE + "\n乙完成。",
            label="b",
            origin=KnowledgeOrigin.CORRECTION,
            latest=2,
            formal=1,
            changes=_added("乙完成。"),
        )
        with self.storage.open() as connection:
            candidate = AssetRepository(connection.raw).get_revision("k-1", result.revision)
        self.assertEqual(candidate.formal_base_revision, 1)
        self.assertEqual(candidate.base_revision, 2)

    def test_second_candidate_of_old_formal_base_cannot_overwrite_new_formal(self) -> None:
        self.submit(_BASE, label="initial")
        for latest, text, label in [(1, "甲完成。", "a"), (2, "乙完成。", "b")]:
            self.submit(
                _BASE + "\n" + text,
                label=label,
                origin=KnowledgeOrigin.CORRECTION,
                latest=latest,
                formal=1,
                changes=_added(text),
            )
        self.approve(2)
        with self.assertRaises(RevisionConflictError):
            self.approve(3)
        self.assertEqual(self.knowledge.formal_text("k-1"), (4, _BASE + "\n甲完成。"))
        with self.storage.open() as connection:
            self.assertEqual(
                KnowledgeRepository(connection.raw).list_review_decisions("k-1", 3), ()
            )

    def test_explicit_stale_formal_base_conflicts_even_if_latest_matches(self) -> None:
        self.submit(_BASE, label="initial")
        self.submit(_BASE + "\n甲完成。", label="a", latest=1, changes=_added("甲完成。"))
        with self.assertRaises(RevisionConflictError):
            self.submit(
                _BASE + "\n甲完成。\n乙完成。",
                label="b",
                latest=2,
                formal=1,
                changes=_added("乙完成。"),
            )
        self.assertEqual(self.knowledge.formal_text("k-1")[0], 2)

    def test_approval_preserves_assertion_scope_type_and_changes(self) -> None:
        self.submit(_BASE, label="initial")
        changes = _added("甲完成。")
        self.submit(
            _BASE + "\n甲完成。",
            label="candidate",
            origin=KnowledgeOrigin.CORRECTION,
            latest=1,
            changes=changes,
            assertion_basis=AssertionBasis.FIXER_SELFTEST,
            verification_scope="Windows 合成三项检查",
            statement_type=StatementType.IDEA,
        )
        result = self.approve(2)
        body = self.knowledge.read_body("k-1", result.revision)
        self.assertEqual(body.assertion_basis, "fixer_selftest")
        self.assertEqual(body.verification_scope, "Windows 合成三项检查")
        with self.storage.open() as connection:
            revision = AssetRepository(connection.raw).get_revision("k-1", result.revision)
            saved = KnowledgeRepository(connection.raw).list_candidate_changes(
                "k-1", result.revision
            )
        self.assertEqual(revision.statement_type, StatementType.IDEA)
        self.assertEqual(
            [(item.anchor, item.replacement, item.basis) for item in saved],
            [(item.anchor, item.replacement, item.basis) for item in changes],
        )

    def test_approval_uses_selected_candidate_sources_and_preserves_roles(self) -> None:
        self.source("summary-a", "甲完成。")
        self.source("summary-b", "乙完成。")
        self.submit(_BASE, label="initial")
        for latest, text, label, source_id, role in [
            (1, "甲完成。", "a", "summary-a", EvidenceRole.SUMMARY),
            (2, "乙完成。", "b", "summary-b", EvidenceRole.UNRESOLVED),
        ]:
            self.submit(
                _BASE + "\n" + text,
                label=label,
                latest=latest,
                origin=KnowledgeOrigin.CORRECTION,
                changes=_added(text),
                roles=(EvidenceRoleRecordInput(source_id, 1, role, "合成来源角色"),),
            )
        result = self.approve(2)
        sources = self.knowledge.revision_sources("k-1", result.revision)
        source_roles: dict[tuple[str, int], str] = {}
        for item in sources:
            source = item["source"]
            assert isinstance(source, dict)
            source_id, version, role_value = (
                source["source_id"],
                source["source_version"],
                item["role"],
            )
            assert (
                isinstance(source_id, str)
                and isinstance(version, int)
                and isinstance(role_value, str)
            )
            source_roles[(source_id, version)] = role_value
        self.assertEqual(source_roles[("summary-a", 1)], "summary")
        self.assertNotIn(("summary-b", 1), source_roles)
        self.assertNotIn(("knowledge-source-k-1", 3), source_roles)
        self.assertEqual(source_roles[("knowledge-source-k-1", 2)], "self_archive")

    def test_approval_rejects_source_withdrawn_after_candidate_creation(self) -> None:
        self.submit(_BASE, label="initial")
        self.submit(
            _BASE + "\n甲完成。",
            label="candidate",
            latest=1,
            origin=KnowledgeOrigin.CORRECTION,
            changes=_added("甲完成。"),
        )
        self.invalidate("knowledge-source-k-1", 2)
        with self.assertRaises(SourceChangedError):
            self.approve(2)
        self.assertEqual(self.knowledge.formal_text("k-1"), (1, _BASE))

    def test_auto_publication_rechecks_inherited_support(self) -> None:
        self.submit(_BASE, label="initial")
        self.invalidate("knowledge-source-k-1", 1)
        with self.assertRaises(SourceChangedError):
            self.submit(_BASE + "\n甲完成。", label="a", latest=1, changes=_added("甲完成。"))
        self.assertEqual(self.knowledge.formal_text("k-1"), (1, _BASE))

    def test_missing_source_text_blocks_approval_and_preserves_formal(self) -> None:
        self.submit(_BASE, label="initial")
        self.submit(
            _BASE + "\n甲完成。",
            label="candidate",
            latest=1,
            origin=KnowledgeOrigin.CORRECTION,
            changes=_added("甲完成。"),
        )
        with self.storage.open() as connection:
            text = SourceRepository(connection.raw).get_source_text("knowledge-source-k-1", 2)
        (self.storage.paths.text_root / text.locator).unlink()
        with self.assertRaises(SourceChangedError):
            self.approve(2)
        self.assertEqual(self.knowledge.formal_text("k-1"), (1, _BASE))

    def test_successful_auto_update_retry_is_reused_after_formal_advances(self) -> None:
        self.submit(_BASE, label="initial")
        changes = _added("甲完成。")
        first = self.submit(_BASE + "\n甲完成。", label="a", latest=1, formal=1, changes=changes)
        second = self.submit(_BASE + "\n甲完成。", label="a", latest=1, formal=1, changes=changes)
        self.assertEqual(second.outcome.status.value, "reused")
        self.assertEqual((first.revision, second.revision), (2, 2))

    def test_approved_candidate_retry_is_reused_after_source_withdrawal(self) -> None:
        self.submit(_BASE, label="initial")
        self.submit(
            _BASE + "\n甲完成。",
            label="candidate",
            latest=1,
            origin=KnowledgeOrigin.CORRECTION,
            changes=_added("甲完成。"),
        )
        first = self.approve(2)
        self.invalidate("knowledge-source-k-1", 2)
        second = self.approve(2)
        self.assertEqual(second.outcome.status.value, "reused")
        self.assertEqual((first.revision, second.revision), (3, 3))

    def test_faithful_caller_cannot_auto_publish_modified_conclusion(self) -> None:
        self.submit(_BASE, label="initial")
        replacement = "必须保留记录。\n适用范围：所有设备。"
        result = self.submit(
            replacement,
            label="replacement",
            latest=1,
            changes=(CandidateChange(CandidateChangeKind.MODIFIED, _BASE, replacement, "新材料"),),
        )
        self.assertTrue(result.requires_review)
        self.assertEqual(self.knowledge.formal_text("k-1"), (1, _BASE))

    def test_withdrawn_legacy_support_can_be_replaced_with_new_actual_evidence(self) -> None:
        self.submit(_BASE, label="initial")
        self.invalidate("knowledge-source-k-1", 1)
        replacement = "更正结果：失败。\n适用范围：新的环境。"
        self.source("corrected-source", replacement)
        citation = EvidenceCitationInput(
            "corrected-source", 1, 0, len(replacement), 0, len(replacement)
        )
        result = self.submit(
            replacement,
            label="correction",
            origin=KnowledgeOrigin.CORRECTION,
            latest=1,
            formal=1,
            changes=(
                CandidateChange(CandidateChangeKind.MODIFIED, _BASE, replacement, "新的确切材料"),
            ),
            roles=(EvidenceRoleRecordInput("corrected-source", 1, EvidenceRole.PRIMARY),),
            citations=(citation,),
        )
        published = self.approve(result.revision)
        body = self.knowledge.read_body("k-1", published.revision)
        self.assertEqual(body.body, replacement)
        self.assertEqual(body.to_json()["evidence_state"], "current")
        with self.storage.open() as connection:
            links = AssetRepository(connection.raw).list_revision_sources("k-1", published.revision)
            old_links = AssetRepository(connection.raw).list_revision_sources("k-1", 1)
            citations = KnowledgeRepository(connection.raw).list_revision_citations(
                "k-1", published.revision
            )
        self.assertNotIn(
            ("knowledge-source-k-1", 1), [(link.source_id, link.source_version) for link in links]
        )
        self.assertIn(
            ("knowledge-source-k-1", 1),
            [(link.source_id, link.source_version) for link in old_links],
        )
        self.assertEqual(tuple(item.to_input() for item in citations), (citation,))

    def test_unchanged_claim_citation_relocates_and_remains_dependency(self) -> None:
        self.source("actual-source", _BASE)
        citation = EvidenceCitationInput("actual-source", 1, 0, len(_BASE), 0, len(_BASE))
        self.submit(_BASE, label="initial", citations=(citation,))
        prefix = "新增结果。\n"
        result = self.submit(
            prefix + _BASE, label="prepend", latest=1, changes=_added("新增结果。")
        )
        with self.storage.open() as connection:
            citations = KnowledgeRepository(connection.raw).list_revision_citations(
                "k-1", result.revision
            )
        self.assertEqual(citations[0].statement_start, len(prefix))
        self.assertEqual(citations[0].statement_end, len(prefix) + len(_BASE))
        self.invalidate("actual-source", 1)
        with self.assertRaises(SourceChangedError):
            self.submit(
                prefix + _BASE + "\n乙完成。",
                label="b",
                latest=result.revision,
                changes=_added("乙完成。"),
            )

    def test_self_archive_role_cannot_be_promoted_to_primary(self) -> None:
        with self.assertRaises(InvalidInputError):
            self.submit(
                _BASE,
                label="initial",
                roles=(EvidenceRoleRecordInput("knowledge-source-k-1", 1, EvidenceRole.PRIMARY),),
            )

    def test_metadata_only_update_preserves_full_body_without_fake_differences(self) -> None:
        self.submit(_BASE, label="initial")
        result = self.submit(_BASE, label="metadata", latest=1)
        self.assertEqual(self.knowledge.formal_text("k-1"), (result.revision, _BASE))

    def test_two_registered_summaries_keep_exact_common_upstream(self) -> None:
        self.source("original-material", "同一经历的原材料。")
        writer = WriteCoordinator(self.storage)
        for source_id in ("summary-a", "summary-b"):
            writer.register_source(
                context=self.context,
                key=IdempotencyKey("local-user", "source.register", source_id),
                source_id=source_id,
                display_name="AI 摘要",
                payload=b"synthetic summary",
                derived_from_source_id="original-material",
                derived_from_source_version=1,
                now=_NOW,
            )
        with self.storage.open() as connection:
            records = [
                SourceRepository(connection.raw).get_source(source_id, 1)
                for source_id in ("summary-a", "summary-b")
            ]
        self.assertEqual(
            [(item.derived_from_source_id, item.derived_from_source_version) for item in records],
            [("original-material", 1), ("original-material", 1)],
        )

    def test_known_upstream_requires_both_id_and_positive_revision(self) -> None:
        writer = WriteCoordinator(self.storage)
        for source_id, version in [("parent", None), (None, 1), ("parent", True), ("parent", 0)]:
            with (
                self.subTest(source_id=source_id, version=version),
                self.assertRaises(InvalidInputError),
            ):
                writer.register_source(
                    context=self.context,
                    key=IdempotencyKey("local-user", "source.register", "invalid-derived"),
                    source_id="child",
                    display_name="AI 摘要",
                    payload=b"summary",
                    derived_from_source_id=source_id,
                    derived_from_source_version=version,
                    now=_NOW,
                )

    def test_withdrawn_upstream_blocks_new_derived_source_registration(self) -> None:
        self.source("parent", "上游材料。")
        self.invalidate("parent", 1)
        with self.assertRaises(SourceChangedError):
            WriteCoordinator(self.storage).register_source(
                context=self.context,
                key=IdempotencyKey("local-user", "source.register", "child"),
                source_id="child",
                display_name="AI 摘要",
                payload=b"summary",
                derived_from_source_id="parent",
                derived_from_source_version=1,
                now=_NOW,
            )
        with self.storage.open() as connection:
            self.assertIsNone(SourceRepository(connection.raw).latest_source_version("child"))

    def test_upstream_is_part_of_registration_idempotency_payload(self) -> None:
        self.source("parent-a", "经历甲。")
        self.source("parent-b", "经历乙。")
        writer = WriteCoordinator(self.storage)

        def register(parent_id: str) -> WriteOutcome:
            return writer.register_source(
                context=self.context,
                key=IdempotencyKey("local-user", "source.register", "child"),
                source_id="child",
                display_name="AI 摘要",
                payload=b"same summary",
                derived_from_source_id=parent_id,
                derived_from_source_version=1,
                now=_NOW,
            )

        first = register("parent-a")
        second = register("parent-a")
        self.assertEqual((first.revision, second.revision), (1, 1))
        self.assertEqual(second.status.value, "reused")
        with self.assertRaises(IdempotencyConflictError):
            register("parent-b")

    def test_same_text_at_two_positions_keeps_unmodified_second_citation(self) -> None:
        body = "甲任务。耗时 30 分钟。乙任务。耗时 30 分钟。"
        claim = "耗时 30 分钟。"
        first, second = body.find(claim), body.rfind(claim)
        for source_id in ("origin-a", "origin-b", "origin-c"):
            self.source(source_id, claim)
        self.submit(
            body,
            label="initial",
            citations=(
                EvidenceCitationInput("origin-a", 1, first, first + len(claim), 0, len(claim)),
                EvidenceCitationInput("origin-b", 1, second, second + len(claim), 0, len(claim)),
            ),
        )
        result = self.submit(
            body,
            label="change-first-evidence",
            latest=1,
            citations=(
                EvidenceCitationInput("origin-c", 1, first, first + len(claim), 0, len(claim)),
            ),
        )
        with self.storage.open() as connection:
            rows = KnowledgeRepository(connection.raw).list_revision_citations(
                "k-1", result.revision
            )
        self.assertEqual(
            {(row.source_id, row.statement_start) for row in rows},
            {("origin-b", second), ("origin-c", first)},
        )


if __name__ == "__main__":
    unittest.main()
