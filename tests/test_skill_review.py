"""技能裁定的合成磁盘库回归：分页、幂等、回滚和竞争。"""

from __future__ import annotations

import sqlite3
import unittest
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from threading import Barrier
from unittest import mock

from experience_core.adapters.sqlite.connection import transaction
from experience_core.adapters.sqlite.knowledge import KnowledgeRepository
from experience_core.adapters.sqlite.repository import AssetRepository, AuditRepository
from experience_core.application.catalog import CatalogService, SkillDetail
from experience_core.application.knowledge import serialize_response
from experience_core.application.storage import StoragePaths, StorageService
from experience_core.application.writes import (
    PUBLISH_ASSET_ACTION,
    REVIEW_ASSET_ACTION,
    WriteCoordinator,
    WriteOutcome,
)
from experience_core.domain.knowledge import (
    CONTRACT_VERSION,
    ReviewDecision,
    ReviewDecisionRecordInput,
)
from experience_core.domain.storage import (
    AssetKind,
    PublishedState,
    StatementType,
    VerificationState,
)
from experience_core.domain.writes import Capability, IdempotencyKey, WriteContext, WriteStatus
from experience_core.errors import (
    ExperienceCoreError,
    IdempotencyConflictError,
    InvalidInputError,
    PermissionDeniedError,
    RevisionConflictError,
    StorageFailedError,
)
from tests.support.temp_dirs import temp_work_dir


class SkillReviewTest(unittest.TestCase):
    def setUp(self) -> None:
        self.work = temp_work_dir()
        self.path = self.work.__enter__()
        self.storage = StorageService(StoragePaths(self.path / "合成技能库"))
        self.storage.initialize()
        self.context = WriteContext(
            "local-user", frozenset({Capability.READ, Capability.WRITE}), "skill-test"
        )
        self.reviewer = replace(
            self.context,
            capabilities=frozenset({Capability.READ, Capability.WRITE, Capability.REVIEW}),
        )
        self.catalog = CatalogService(self.storage, self.context)

    def tearDown(self) -> None:
        self.work.__exit__(None, None, None)

    def save(self, asset_id: str = "skill-synthetic", *, expected: int | None = None) -> int:
        return self.catalog.save_skill(
            "合成技能",
            f"合成正文 {expected}",
            ("合成",),
            asset_id=asset_id,
            expected_revision=expected,
            request_id=f"save-{asset_id}-{expected}",
        ).revision

    def review(
        self,
        revision: int,
        *,
        asset_id: str = "skill-synthetic",
        decision: ReviewDecision = ReviewDecision.APPROVED,
        request_id: str = "review-synthetic",
        reason: str = "合成材料核验通过。",
    ) -> WriteOutcome:
        return self.catalog.review_skill(
            asset_id,
            revision,
            review_context=self.reviewer,
            request_id=request_id,
            decision=decision,
            reason=reason,
        )

    def snapshot(self) -> tuple[int, int, int, int]:
        # 每次重新打开磁盘库，检查事务退出后的持久状态。
        with self.storage.open() as connection:
            return (
                int(connection.raw.execute("SELECT count(*) FROM asset_revision").fetchone()[0]),
                KnowledgeRepository(connection.raw).count_review_decisions(),
                AuditRepository(connection.raw).count_events(),
                AuditRepository(connection.raw).count_idempotency_records(),
            )

    def test_all_candidates_survive_pagination_and_review_of_earlier_revision(self) -> None:
        first = self.save()
        second = self.save(expected=first)
        with mock.patch(
            "experience_core.application.writes.utc_now", return_value="2026-09-26T00:00:00+00:00"
        ):
            for number in range(3):
                self.save(f"skill-page-{number}")
        found: list[tuple[str, int]] = []
        cursor = None
        while True:
            page = self.catalog.pending_skills(limit=1, cursor=cursor)
            found.extend((item.asset_id, item.revision) for item in page.items)
            cursor = page.next_cursor
            if cursor is None:
                break
        self.assertEqual(len(found), 5)
        self.assertEqual(len(set(found)), 5)
        self.assertIn(("skill-synthetic", first), found)
        self.assertIn(("skill-synthetic", second), found)
        approved = self.review(first)
        self.assertEqual(approved.revision, 3)
        self.assertIn(
            second,
            [
                item.revision
                for item in self.catalog.pending_skills().items
                if item.asset_id == "skill-synthetic"
            ],
        )
        self.review(second, decision=ReviewDecision.REJECTED, request_id="reject-older")
        with self.storage.open() as connection:
            current = AssetRepository(connection.raw).get_current_revision("skill-synthetic")
        self.assertEqual(current.revision, approved.revision)
        self.assertEqual(current.statement, "合成正文 None")
        self.assertEqual(
            self.catalog.read_skill("skill-synthetic", first).revision.published_state,
            PublishedState.PENDING_REVIEW,
        )

    def test_old_candidate_cannot_replace_published_repair(self) -> None:
        original = self.save()
        repaired = self.save(expected=original)
        published = self.review(repaired, request_id="publish-repair")
        before = self.snapshot()

        with self.assertRaises(RevisionConflictError):
            self.review(original, request_id="late-original-approval")

        self.assertEqual(self.snapshot(), before)
        with self.storage.open() as connection:
            current = AssetRepository(connection.raw).get_current_revision("skill-synthetic")
        self.assertEqual(current.revision, published.revision)
        self.assertEqual(
            current.statement,
            self.catalog.read_skill("skill-synthetic", repaired).revision.statement,
        )
        repeated = self.review(repaired, request_id="publish-repair")
        self.assertEqual(repeated.status, WriteStatus.REUSED)
        self.assertEqual(self.snapshot(), before)

    def test_candidates_keep_their_formal_base_until_review(self) -> None:
        initial = self.review(self.save())
        first = self.save(expected=initial.revision)
        second = self.save(expected=first)
        for revision in (first, second):
            self.assertEqual(
                self.catalog.read_skill("skill-synthetic", revision).revision.formal_base_revision,
                initial.revision,
            )
        published = self.review(first, request_id="publish-first-update")
        before = self.snapshot()
        with self.assertRaises(RevisionConflictError):
            self.review(second, request_id="publish-stale-second-update")
        self.assertEqual(self.snapshot(), before)
        refreshed = self.save(expected=published.revision)
        self.assertEqual(
            self.catalog.read_skill("skill-synthetic", refreshed).revision.formal_base_revision,
            published.revision,
        )
        self.review(refreshed, request_id="publish-refreshed-update")

    def test_old_approval_retry_does_not_restore_its_formal_revision(self) -> None:
        original = self.save()
        first = self.review(original, request_id="original-approved")
        repaired = self.save(expected=first.revision)
        fixed = self.review(repaired, request_id="repair-approved")
        before = self.snapshot()
        repeated = self.review(original, request_id="original-approved")
        self.assertEqual(repeated.status, WriteStatus.REUSED)
        self.assertEqual(repeated.revision, first.revision)
        self.assertEqual(self.snapshot(), before)
        with self.storage.open() as connection:
            current = AssetRepository(connection.raw).get_current_revision("skill-synthetic")
        self.assertEqual(current.revision, fixed.revision)

    def test_pending_budget_measures_full_response_and_resumes_without_loss(self) -> None:
        for number in range(10):
            self.catalog.save_skill(
                "题" * 200,
                "正文不得进入索引",
                tuple(str(tag) + "签" * 38 for tag in range(12)),
                asset_id=f"skill-budget-{number}",
                request_id=f"budget-{number}",
            )
        found: list[str] = []
        cursor = None
        pages = 0
        while True:
            page = self.catalog.pending_skills(limit=100, cursor=cursor)
            encoded = serialize_response(
                {"ok": True, "contract_version": CONTRACT_VERSION, "pending": page.to_dict()}
            )
            self.assertEqual(page.bytes_used, len(encoded.encode("utf-8")))
            self.assertLessEqual(page.bytes_used, 8192)
            self.assertNotIn("正文不得进入索引", encoded)
            self.assertTrue(page.items)
            found.extend(item.asset_id for item in page.items)
            pages += 1
            cursor = page.next_cursor
            self.assertEqual(page.truncated, cursor is not None)
            if cursor is None:
                break
        self.assertGreater(pages, 1)
        self.assertEqual(len(found), 10)
        self.assertEqual(len(set(found)), 10)

    def test_approval_copies_metadata_source_scope_and_verification(self) -> None:
        revision = self.save()
        detail = self.catalog.read_skill("skill-synthetic", revision)
        candidate = WriteCoordinator(self.storage).publish_asset_revision(
            context=self.context,
            key=IdempotencyKey(self.context.subject_id, PUBLISH_ASSET_ACTION, "scoped-draft"),
            asset_id="skill-synthetic",
            kind=AssetKind.SKILL,
            statement=detail.revision.statement,
            source_id=detail.revision.source_id,
            source_version=detail.revision.source_version,
            expected_revision=revision,
            scope="合成环境范围",
            statement_type=StatementType.IDEA,
            verification_state=VerificationState.VERIFIED,
            skill_metadata=detail.metadata,
        )
        approved = self.review(candidate.revision)
        published = self.catalog.read_skill("skill-synthetic", approved.revision)
        self.assertEqual(published.metadata, detail.metadata)
        self.assertEqual(published.revision.scope, "合成环境范围")
        self.assertEqual(published.revision.statement_type, StatementType.IDEA)
        self.assertEqual(published.revision.verification_state, VerificationState.VERIFIED)
        self.assertEqual(published.revision.source_id, detail.revision.source_id)
        self.assertEqual(published.revision.source_version, detail.revision.source_version)

    def test_approval_and_rejection_retries_reuse_and_changed_payload_conflicts(self) -> None:
        for decision in ReviewDecision:
            with self.subTest(decision=decision):
                asset_id = "skill-retry-" + decision.value
                revision = self.save(asset_id)
                request_id = "retry-" + decision.value
                first = self.review(
                    revision, asset_id=asset_id, decision=decision, request_id=request_id
                )
                before = self.snapshot()
                repeated = self.review(
                    revision, asset_id=asset_id, decision=decision, request_id=request_id
                )
                self.assertEqual(repeated.status, WriteStatus.REUSED)
                self.assertEqual(repeated.reference, first.reference)
                self.assertEqual(before, self.snapshot())
                with self.assertRaises(IdempotencyConflictError):
                    self.review(
                        revision,
                        asset_id=asset_id,
                        decision=decision,
                        request_id=request_id,
                        reason="修改了裁定依据",
                    )
                opposite = (
                    ReviewDecision.REJECTED
                    if decision is ReviewDecision.APPROVED
                    else ReviewDecision.APPROVED
                )
                with self.assertRaises(IdempotencyConflictError):
                    self.review(
                        revision, asset_id=asset_id, decision=opposite, request_id=request_id
                    )
                with self.assertRaises(InvalidInputError):
                    self.review(
                        revision,
                        asset_id=asset_id,
                        decision=opposite,
                        request_id=request_id + "-different",
                    )
                self.assertEqual(before, self.snapshot())

    def test_failures_roll_back_review_revision_audit_and_idempotency(self) -> None:
        failure_points = (
            (KnowledgeRepository, "add_review_decision"),
            (AuditRepository, "add_event"),
            (AuditRepository, "add_idempotency_record"),
        )
        for decision in ReviewDecision:
            for target, method in failure_points:
                with self.subTest(decision=decision, failure=method):
                    asset_id = f"skill-failure-{decision.value}-{method.replace('_', '-')}"
                    first = self.save(asset_id)
                    current = self.review(first, asset_id=asset_id, request_id="base-" + asset_id)
                    candidate = self.save(asset_id, expected=current.revision)
                    before = self.snapshot()
                    with mock.patch.object(
                        target, method, side_effect=StorageFailedError("合成失败")
                    ):
                        with self.assertRaises(StorageFailedError):
                            self.review(
                                candidate,
                                asset_id=asset_id,
                                decision=decision,
                                request_id="failure-" + asset_id,
                            )
                    self.assertEqual(before, self.snapshot())
                    self.assertIn(
                        (asset_id, candidate),
                        [
                            (item.asset_id, item.revision)
                            for item in self.catalog.pending_skills().items
                        ],
                    )
                    with self.storage.open() as connection:
                        kept = AssetRepository(connection.raw).get_current_revision(asset_id)
                    self.assertEqual(kept.revision, current.revision)
                    result = self.review(
                        candidate,
                        asset_id=asset_id,
                        decision=decision,
                        request_id="failure-" + asset_id,
                    )
                    self.assertEqual(result.status, WriteStatus.APPLIED)

    def test_concurrent_opposite_decisions_commit_only_one(self) -> None:
        revision = self.save()
        barrier = Barrier(2)

        class SynchronizedCatalog(CatalogService):
            def read_skill(self, asset_id: str, revision: int) -> SkillDetail:
                result = super().read_skill(asset_id, revision)
                barrier.wait(timeout=5)
                return result

        def review(decision: ReviewDecision) -> WriteOutcome | ExperienceCoreError:
            catalog = SynchronizedCatalog(self.storage, self.context)
            try:
                return catalog.review_skill(
                    "skill-synthetic",
                    revision,
                    review_context=self.reviewer,
                    request_id="concurrent-" + decision.value,
                    decision=decision,
                    reason="并发合成裁定",
                )
            except ExperienceCoreError as exc:
                return exc

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(review, tuple(ReviewDecision)))
        self.assertEqual(sum(isinstance(result, WriteOutcome) for result in results), 1)
        self.assertEqual(sum(isinstance(result, InvalidInputError) for result in results), 1)
        self.assertEqual(self.snapshot()[1], 1)

    def test_same_request_concurrent_opposite_decisions_on_different_candidates_conflict(
        self,
    ) -> None:
        for same_asset in (True, False):
            with self.subTest(same_asset=same_asset):
                first_asset = f"skill-shared-request-{same_asset}"
                first_revision = self.save(first_asset)
                second_asset = first_asset if same_asset else first_asset + "-other"
                second_revision = self.save(
                    second_asset, expected=first_revision if same_asset else None
                )
                before_decisions = self.snapshot()[1]
                barrier = Barrier(2)

                @contextmanager
                def synchronized_transaction(
                    connection: sqlite3.Connection, *, gate: Barrier = barrier
                ) -> Iterator[sqlite3.Connection]:
                    # 让两次请求完成所有事务外读取后再竞争真正的 SQLite 写事务。
                    gate.wait(timeout=5)
                    with transaction(connection) as active:
                        yield active

                def review(
                    candidate: tuple[str, int, ReviewDecision],
                    request_scope: str = f"shared-request-{same_asset}",
                ) -> WriteOutcome | ExperienceCoreError:
                    asset_id, revision, decision = candidate
                    try:
                        return self.review(
                            revision,
                            asset_id=asset_id,
                            decision=decision,
                            request_id=request_scope,
                        )
                    except ExperienceCoreError as exc:
                        return exc

                with (
                    mock.patch(
                        "experience_core.application.writes.transaction",
                        synchronized_transaction,
                    ),
                    ThreadPoolExecutor(max_workers=2) as executor,
                ):
                    results = list(
                        executor.map(
                            review,
                            (
                                (first_asset, first_revision, ReviewDecision.APPROVED),
                                (second_asset, second_revision, ReviewDecision.REJECTED),
                            ),
                        )
                    )
                self.assertEqual(sum(isinstance(result, WriteOutcome) for result in results), 1)
                self.assertEqual(
                    sum(isinstance(result, IdempotencyConflictError) for result in results), 1
                )
                self.assertEqual(self.snapshot()[1], before_decisions + 1)

    def test_history_pages_include_decision_evidence_without_body(self) -> None:
        first = self.save()
        published = self.review(first, reason="批准合成依据")
        second = self.save(expected=published.revision)
        self.review(
            second,
            decision=ReviewDecision.REJECTED,
            request_id="history-reject",
            reason="驳回合成依据",
        )
        events: list[dict[str, object]] = []
        after = None
        while True:
            page = self.catalog.skill_history("skill-synthetic", limit=1, after=after)
            self.assertNotIn("合成正文", serialize_response(page.to_dict()))
            events.extend(page.events)
            after = page.next_after
            if after is None:
                break
        self.assertEqual(len({event["sequence"] for event in events}), len(events))
        decisions = [event["decision"] for event in events if "decision" in event]
        self.assertEqual(len(decisions), 2)
        for decision in decisions:
            self.assertIsInstance(decision, dict)
            if not isinstance(decision, dict):
                self.fail("裁定记录必须具名")
            self.assertEqual(decision["subject_id"], "local-user")
            self.assertTrue(decision["decided_at"])
        self.assertIn("批准合成依据", serialize_response({"events": events}))
        self.assertIn("驳回合成依据", serialize_response({"events": events}))

    def test_shared_review_action_requires_review_capability_and_decision(self) -> None:
        revision = self.save()
        detail = self.catalog.read_skill("skill-synthetic", revision)
        decision = ReviewDecisionRecordInput(
            reviewed_revision=revision,
            decision=ReviewDecision.APPROVED,
            reason="合成审核",
            subject_id=self.context.subject_id,
            audit_action="skill.review.approve",
        )
        ingest_only = replace(
            self.context, capabilities=self.context.capabilities | {Capability.INGEST}
        )

        def publish(context: WriteContext, review: ReviewDecisionRecordInput | None) -> None:
            WriteCoordinator(self.storage).publish_asset_revision(
                context=context,
                key=IdempotencyKey(context.subject_id, REVIEW_ASSET_ACTION, "shared-action"),
                asset_id="skill-synthetic",
                kind=AssetKind.SKILL,
                statement=detail.revision.statement,
                source_id=detail.revision.source_id,
                source_version=detail.revision.source_version,
                expected_revision=revision,
                published_state=PublishedState.PUBLISHED,
                skill_metadata=detail.metadata,
                review_decision=review,
            )

        before = self.snapshot()
        with self.assertRaises(PermissionDeniedError):
            publish(ingest_only, decision)
        with self.assertRaises(InvalidInputError):
            publish(self.reviewer, None)
        self.assertEqual(before, self.snapshot())

    def test_review_requires_write_and_review_even_on_retry(self) -> None:
        revision = self.save()
        self.review(revision)
        for capabilities in (
            frozenset({Capability.READ, Capability.WRITE}),
            frozenset({Capability.READ, Capability.REVIEW}),
        ):
            for decision in ReviewDecision:
                with self.subTest(capabilities=capabilities, decision=decision):
                    with self.assertRaises(PermissionDeniedError):
                        self.catalog.review_skill(
                            "skill-synthetic",
                            revision,
                            review_context=replace(self.reviewer, capabilities=capabilities),
                            request_id="review-synthetic",
                            decision=decision,
                            reason="合成依据",
                        )

    def test_invalid_inputs_fail_without_changes(self) -> None:
        revision = self.save()
        before = self.snapshot()
        for invalid in (0, -1, True):
            with self.subTest(revision=invalid):
                with self.assertRaises(InvalidInputError):
                    self.catalog.read_skill("skill-synthetic", invalid)
                with self.assertRaises(InvalidInputError):
                    self.catalog.pending_skills(limit=invalid)
                with self.assertRaises(InvalidInputError):
                    self.catalog.skill_history("skill-synthetic", after=invalid)
        for cursor in ("invalid", "[]", '["now", "asset", true]'):
            with self.assertRaises(InvalidInputError):
                self.catalog.pending_skills(cursor=cursor)
        for reason in ("", "   "):
            with self.assertRaises(InvalidInputError):
                self.review(revision, reason=reason)
        for request in ("", " trailing "):
            with self.assertRaises(InvalidInputError):
                self.review(revision, request_id=request)
        with self.assertRaises(InvalidInputError):
            self.catalog.pending_skills(limit=101)
        with self.assertRaises(InvalidInputError):
            self.catalog.skill_history("missing")
        with self.assertRaises(InvalidInputError):
            self.catalog.read_skill("missing", revision)
        self.assertEqual(before, self.snapshot())

    def test_legacy_publish_facade_records_review_and_reuses(self) -> None:
        revision = self.save()
        first = self.catalog.publish_skill(
            "skill-synthetic", revision, review_context=self.reviewer, request_id="desktop"
        )
        repeated = self.catalog.publish_skill(
            "skill-synthetic", revision, review_context=self.reviewer, request_id="desktop"
        )
        self.assertEqual(first.reference, repeated.reference)
        self.assertEqual(repeated.status, WriteStatus.REUSED)
        self.assertEqual(self.catalog.pending_skills().items, ())
        self.assertIn(
            "用户在桌面确认发布",
            serialize_response(self.catalog.skill_history("skill-synthetic").to_dict()),
        )

    def test_non_skill_and_published_revisions_cannot_be_reviewed(self) -> None:
        revision = self.save()
        detail = self.catalog.read_skill("skill-synthetic", revision)
        WriteCoordinator(self.storage).publish_asset_revision(
            context=self.context,
            key=IdempotencyKey(self.context.subject_id, PUBLISH_ASSET_ACTION, "knowledge-fixture"),
            asset_id="knowledge-synthetic",
            kind=AssetKind.KNOWLEDGE,
            statement="合成知识内容",
            source_id=detail.revision.source_id,
            source_version=detail.revision.source_version,
            expected_revision=None,
        )
        published = self.review(revision)
        before = self.snapshot()
        for decision in ReviewDecision:
            with self.assertRaises(InvalidInputError):
                self.review(
                    1,
                    asset_id="knowledge-synthetic",
                    decision=decision,
                    request_id="wrong-kind-" + decision.value,
                )
            with self.assertRaises(InvalidInputError):
                self.review(
                    published.revision, decision=decision, request_id="published-" + decision.value
                )
        with self.assertRaises(InvalidInputError):
            self.catalog.read_skill("knowledge-synthetic", 1)
        with self.assertRaises(InvalidInputError):
            self.catalog.skill_history("knowledge-synthetic")
        self.assertNotIn(
            "knowledge-synthetic", [item.asset_id for item in self.catalog.pending_skills().items]
        )
        self.assertEqual(before, self.snapshot())


if __name__ == "__main__":
    unittest.main()
