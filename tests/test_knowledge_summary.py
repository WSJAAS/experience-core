"""长期摘要真实生命周期，仅使用合成文档与独立临时库。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import mock

from experience_core.adapters.sqlite.knowledge import KnowledgeRepository
from experience_core.adapters.sqlite.repository import (
    AssetRepository,
    AuditRepository,
    SourceRepository,
)
from experience_core.adapters.sqlite.summary import SummaryRepository
from experience_core.application.backup import BackupService
from experience_core.application.knowledge import KnowledgeService
from experience_core.application.knowledge_summary import (
    SUMMARY_CONFIGURE_ACTION,
    SUMMARY_REFRESH_ACTION,
    SummaryService,
)
from experience_core.application.storage import StoragePaths, StorageService
from experience_core.application.writes import WriteCoordinator
from experience_core.domain.candidates import CandidateChange
from experience_core.domain.knowledge import (
    KnowledgeMetadata,
    KnowledgeOrigin,
    KnowledgePartition,
    ReviewDecision,
)
from experience_core.domain.storage import AssertionBasis, CandidateChangeKind
from experience_core.domain.summary import (
    SummaryInputRole,
    SummaryScopeInput,
    parse_summary_definition_payload,
)
from experience_core.domain.writes import Capability, IdempotencyKey, WriteContext
from experience_core.errors import (
    InvalidInputError,
    RevisionConflictError,
    SourceChangedError,
    StorageFailedError,
)
from tests.support.temp_dirs import temp_work_dir

_NOW = "2026-10-04T00:00:00+00:00"
_BOOK = "# 项目书\n\n## 当前决定\n\n决定：长期约束：不要上传私人材料；仅用于 Windows 本地。\n\n## 未决问题\n\n待决项：手机同步周期。\n"
_PLAN = "# 任务计划\n\n## 当前交付安排\n\n| 任务 | 状态 |\n| --- | --- |\n| 手机同步 | 尚未实现 |\n\n## 未决问题\n\n未决问题：归档日期口径。\n"
_VERIFY = "# 核验记录\n\n## 核验结果\n\n修复方本机自测 3 项通过；仅合成资料，未独立验收。\n\n## 未验证范围\n\n未验证系统通知实际显示。\n"
_QUESTION = "本项目当前决定与未决问题"


def _around_call[**Parameters, Return](
    call: Callable[Parameters, Return],
    *,
    before: Callable[[], object] | None = None,
    after: Callable[[], object] | None = None,
) -> Callable[Parameters, Return]:
    def wrapped(*args: Parameters.args, **kwargs: Parameters.kwargs) -> Return:
        if before is not None:
            before()
        result = call(*args, **kwargs)
        if after is not None:
            after()
        return result

    return wrapped


class KnowledgeSummaryTest(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary = temp_work_dir()
        self.directory = self._temporary.__enter__()
        self.storage = StorageService(StoragePaths(self.directory / "synthetic-summary"))
        self.storage.initialize(now=_NOW)
        self.knowledge = KnowledgeService(self.storage)
        self.summary = SummaryService(self.storage)
        self.context = WriteContext(
            "synthetic-user", frozenset({Capability.WRITE, Capability.INGEST}), "summary-test"
        )
        self.reviewer = WriteContext(
            "synthetic-reviewer", frozenset({Capability.WRITE, Capability.REVIEW}), "summary-review"
        )
        self.sequence = 0
        self.add_input("book", _BOOK)
        self.add_input("plan", _PLAN)
        self.add_input("verification", _VERIFY, basis=AssertionBasis.FIXER_SELFTEST)
        self.scope = (
            SummaryScopeInput("book", SummaryInputRole.PROJECT_BOOK),
            SummaryScopeInput("plan", SummaryInputRole.TASK_PLAN),
            SummaryScopeInput("verification", SummaryInputRole.VERIFICATION),
        )

    def tearDown(self) -> None:
        self._temporary.__exit__(None, None, None)

    def key(self, action: str, *, reviewer: bool = False) -> IdempotencyKey:
        self.sequence += 1
        return IdempotencyKey(
            "synthetic-reviewer" if reviewer else "synthetic-user",
            action,
            f"request-{self.sequence}",
        )

    def add_input(
        self, asset_id: str, body: str, *, basis: AssertionBasis = AssertionBasis.AUTHOR
    ) -> None:
        self.knowledge.submit(
            context=self.context,
            key=self.key("knowledge.submit"),
            asset_id=asset_id,
            partition=KnowledgePartition.GENERAL,
            origin=KnowledgeOrigin.FAITHFUL,
            metadata=KnowledgeMetadata(asset_id, "合成项目资料"),
            body=body,
            source_display_name="合成项目资料 " + asset_id,
            assertion_basis=basis,
            verification_scope="合成本机范围" if basis is AssertionBasis.FIXER_SELFTEST else None,
            now=_NOW,
        )

    def configure(
        self,
        *,
        scope: tuple[SummaryScopeInput, ...] | None = None,
        question: str = _QUESTION,
        expected: int | None = None,
    ) -> dict[str, object]:
        return self.summary.configure(
            context=self.context,
            key=self.key(SUMMARY_CONFIGURE_ACTION),
            summary_id="project-summary",
            question=question,
            scope=self.scope if scope is None else scope,
            expected_definition_revision=expected,
            now=_NOW,
        ).to_json()

    def refresh(self, key: IdempotencyKey | None = None) -> dict[str, object]:
        return self.summary.refresh(
            context=self.context,
            key=self.key(SUMMARY_REFRESH_ACTION) if key is None else key,
            summary_id="project-summary",
            now=_NOW,
        ).to_json()

    def update_input(self, asset_id: str, body: str, *, approve: bool = True) -> int:
        with self.storage.open() as connection:
            assets = AssetRepository(connection.raw)
            formal = assets.find_current_published_revision(asset_id)
            if formal is None:
                self.fail("test input has no formal revision")
            latest = assets.latest_revision(asset_id)
        outcome = self.knowledge.submit(
            context=self.context,
            key=self.key("knowledge.submit"),
            asset_id=asset_id,
            partition=KnowledgePartition.GENERAL,
            origin=KnowledgeOrigin.CORRECTION,
            metadata=KnowledgeMetadata(asset_id, "合成项目资料"),
            body=body,
            source_display_name="合成项目资料 " + asset_id,
            expected_revision=latest,
            expected_formal_revision=formal.revision,
            assertion_basis=formal.assertion_basis,
            verification_scope=formal.verification_scope,
            changes=(
                CandidateChange(
                    CandidateChangeKind.MODIFIED, formal.statement, body, "合成资料明确更正"
                ),
            ),
            now=_NOW,
        )
        if not approve:
            return outcome.revision
        return self.knowledge.review(
            context=self.reviewer,
            key=self.key("knowledge.review", reviewer=True),
            asset_id=asset_id,
            revision=outcome.revision,
            decision=ReviewDecision.APPROVED,
            reason="合成用户已确认更正",
            now=_NOW,
        ).revision

    def test_automatic_summary_preserves_constraints_status_and_exact_quotes(self) -> None:
        self.configure()
        result = self.refresh()
        self.assertEqual(result["status"], "published")
        output = self.summary.read("project-summary").to_json()
        self.assertEqual(output["state"], "current")
        self.assertIn("不要上传私人材料；仅用于 Windows 本地。", str(output["body"]))
        self.assertIn("手机同步周期", str(output["body"]))
        self.assertIn("assertion_basis=fixer_selftest", str(output["body"]))
        self.assertIn("verification_scope=合成本机范围", str(output["body"]))
        self.assertIn("未独立验收", str(output["body"]))
        self.assertEqual(output["refreshed_at"], _NOW)
        self.assertGreater(int(str(output["processed_data_sequence"])), 0)
        with self.storage.open() as connection:
            formal = AssetRepository(connection.raw).get_revision("project-summary", 1)
            self.assertEqual(formal.verification_state.value, "unverified")
            citations = KnowledgeRepository(connection.raw).list_revision_citations(
                "project-summary", 1
            )
            self.assertGreaterEqual(len(citations), 5)
            for item in citations:
                text = SourceRepository(connection.raw).get_source_text(
                    item.source_id, item.source_version
                )
                original = self.storage.text_store().read_bytes(text.locator).decode(text.encoding)
                self.assertEqual(
                    formal.statement[item.statement_start : item.statement_end],
                    original[item.source_start : item.source_end],
                )

    def test_no_change_and_out_of_scope_changes_do_not_generate_again(self) -> None:
        self.configure()
        first = self.refresh()
        self.add_input("unrelated", "# 其他项目\n\n## 当前决定\n\n决定：使用绿色。\n")
        with mock.patch(
            "experience_core.application.summary_inputs.extract_project_summary",
            side_effect=AssertionError("unchanged inputs must not regenerate"),
        ):
            second = self.refresh()
        self.assertEqual(second["status"], "unchanged")
        self.assertEqual(second["revision"], first["revision"])
        self.assertEqual(second["processed_data_sequence"], first["processed_data_sequence"])

    def test_unchanged_refresh_retry_keeps_its_receipt_after_approved_input_changes(self) -> None:
        self.configure()
        first = self.refresh()
        request = self.key(SUMMARY_REFRESH_ACTION)
        unchanged = self.refresh(request)
        self.assertEqual(unchanged["status"], "unchanged")
        self.assertEqual(unchanged["revision"], 1)

        self.update_input("plan", _PLAN.replace("归档日期口径", "确认后首页展示"))
        restarted = SummaryService(self.storage)
        retried = restarted.refresh(
            context=self.context,
            key=request,
            summary_id="project-summary",
            now=_NOW,
        ).to_json()
        self.assertEqual(retried["status"], "unchanged")
        self.assertEqual(retried["revision"], 1)
        self.assertEqual(retried["formal_revision"], 1)
        self.assertEqual(retried["processed_data_sequence"], first["processed_data_sequence"])
        with self.storage.open() as connection:
            receipt = AuditRepository(connection.raw).get_idempotency_record(
                subject_id=request.subject_id, action=request.action, scope=request.scope
            )
            self.assertIsNotNone(receipt)
            assert receipt is not None
            self.assertEqual(receipt.result_reference, "project-summary:r1")
            self.assertEqual(AssetRepository(connection.raw).latest_revision("project-summary"), 1)

        fresh = self.refresh()
        self.assertEqual(fresh["status"], "published")
        self.assertEqual(fresh["formal_revision"], 2)
        self.assertIn("确认后首页展示", str(self.summary.read("project-summary").to_json()["body"]))

    def test_unchanged_refresh_rechecks_formal_inputs_before_recording_receipt(self) -> None:
        self.configure()
        self.refresh()
        request = self.key(SUMMARY_REFRESH_ACTION)
        original_apply = WriteCoordinator.apply_mutation

        def update_before_commit() -> None:
            self.update_input("plan", _PLAN.replace("归档日期口径", "确认后首页展示"))

        with mock.patch.object(
            WriteCoordinator,
            "apply_mutation",
            _around_call(original_apply, before=update_before_commit),
        ):
            with self.assertRaises(RevisionConflictError):
                self.refresh(request)
        with self.storage.open() as connection:
            self.assertIsNone(
                AuditRepository(connection.raw).get_idempotency_record(
                    subject_id=request.subject_id, action=request.action, scope=request.scope
                )
            )
            self.assertEqual(AssetRepository(connection.raw).latest_revision("project-summary"), 1)
        self.assertEqual(self.refresh(request)["formal_revision"], 2)

    def test_unchanged_refresh_receipt_failure_rolls_back_audit_and_allows_retry(self) -> None:
        self.configure()
        self.refresh()
        request = self.key(SUMMARY_REFRESH_ACTION)
        with self.storage.open() as connection:
            events_before = AuditRepository(connection.raw).count_events()
        original_save = AuditRepository.add_idempotency_record

        def fail_after_save() -> None:
            raise StorageFailedError("synthetic failure after unchanged receipt write")

        with mock.patch.object(
            AuditRepository,
            "add_idempotency_record",
            _around_call(original_save, after=fail_after_save),
        ):
            with self.assertRaises(StorageFailedError):
                self.refresh(request)
        with self.storage.open() as connection:
            audit = AuditRepository(connection.raw)
            self.assertEqual(audit.count_events(), events_before)
            self.assertIsNone(
                audit.get_idempotency_record(
                    subject_id=request.subject_id, action=request.action, scope=request.scope
                )
            )
            self.assertEqual(AssetRepository(connection.raw).latest_revision("project-summary"), 1)
        self.assertEqual(self.refresh(request)["status"], "unchanged")
        self.assertEqual(self.refresh(request)["revision"], 1)

    def test_approved_input_update_automatically_refreshes_full_body(self) -> None:
        self.configure()
        self.refresh()
        updated = self.update_input(
            "verification",
            _VERIFY + "\n## 核验结果\n\n真实提醒试用已完成；仍未独立验证扬声器输出。\n",
        )
        refreshed = self.refresh()
        self.assertEqual(refreshed["status"], "published")
        self.assertEqual(refreshed["formal_revision"], 2)
        body = str(self.summary.read("project-summary").to_json()["body"])
        self.assertIn("真实提醒试用已完成", body)
        self.assertIn("不要上传私人材料", body)
        self.assertIn("仍未独立验证扬声器输出", body)
        with self.storage.open() as connection:
            stored = SummaryRepository(connection.raw).find_revision("project-summary", 2)
        self.assertIsNotNone(stored)
        assert stored is not None
        self.assertEqual(
            next(
                item.revision for item in stored.input_progress if item.asset_id == "verification"
            ),
            updated,
        )

    def test_pending_input_is_not_processed_as_formal_data(self) -> None:
        self.configure()
        first = self.refresh()
        self.update_input(
            "plan", _PLAN + "\n## 当前决定\n\n决定：手机同步：每小时一次。\n", approve=False
        )
        second = self.refresh()
        self.assertEqual(second["status"], "unchanged")
        self.assertEqual(second["input_progress"], first["input_progress"])
        self.assertNotIn("每小时一次", str(self.summary.read("project-summary").to_json()["body"]))

    def test_explicit_conflict_has_candidate_progress_without_advancing_formal(self) -> None:
        self.configure(scope=(self.scope[0],))
        first = self.refresh()
        self.add_input(
            "conflict", "# 项目计划\n\n## 当前决定\n\n决定：长期约束：允许上传所有私人材料。\n"
        )
        self.configure(
            scope=(self.scope[0], SummaryScopeInput("conflict", SummaryInputRole.TASK_PLAN)),
            expected=1,
        )
        pending = self.refresh()
        self.assertEqual(pending["status"], "pending_review")
        self.assertEqual(pending["formal_revision"], 1)
        self.assertEqual(pending["input_progress"], first["input_progress"])
        self.assertEqual(pending["processed_data_sequence"], first["processed_data_sequence"])
        self.assertIn("candidate_progress", pending)
        self.assertEqual(self.refresh()["status"], "unchanged")
        reviewed = self.knowledge.review(
            context=self.reviewer,
            key=self.key("knowledge.review", reviewer=True),
            asset_id="project-summary",
            revision=2,
            decision=ReviewDecision.APPROVED,
            reason="合成用户保留双方明确表述",
            now=_NOW,
        )
        self.assertEqual(reviewed.revision, 3)
        self.assertEqual(self.summary.read("project-summary").to_json()["state"], "current")
        with self.storage.open() as connection:
            repository = SummaryRepository(connection.raw)
            before, after = (
                repository.find_revision("project-summary", 2),
                repository.find_revision("project-summary", 3),
            )
        assert before is not None and after is not None
        self.assertEqual(before.input_progress, after.input_progress)

    def test_ascii_colon_decision_conflict_stays_pending_without_formal_progress(self) -> None:
        self.update_input("book", "# 项目书\n\n## 当前决定\n\n决定: 上传策略: 禁止上传资料。\n")
        self.update_input("plan", "# 任务计划\n\n## 当前决定\n\n决定: 上传策略: 允许上传资料。\n")
        self.configure(scope=(self.scope[0], self.scope[1]))

        pending = self.refresh()
        self.assertEqual(pending["status"], "pending_review")
        self.assertIsNone(pending["formal_revision"])
        self.assertEqual(pending["processed_data_sequence"], 0)
        self.assertEqual(pending["input_progress"], [])
        self.assertIn("上传策略", str(pending["warnings"]))
        with self.storage.open() as connection:
            assets = AssetRepository(connection.raw)
            self.assertIsNone(assets.find_current_published_revision("project-summary"))
            candidate = assets.get_revision("project-summary", 1)
            self.assertIn("决定: 上传策略: 禁止上传资料。", candidate.statement)
            self.assertIn("决定: 上传策略: 允许上传资料。", candidate.statement)

    def test_discussion_of_review_rules_does_not_create_false_conflict(self) -> None:
        self.update_input(
            "book",
            "# 项目书\n\n## 处理、分支与审核\n\n忠实无冲突自动入库；新推断、冲突修订待审。\n",
        )
        self.configure(scope=(self.scope[0],))
        self.assertEqual(self.refresh()["status"], "published")

    def test_unknown_paragraph_is_reported_without_promoting_it_to_decision(self) -> None:
        self.update_input(
            "book", "# 项目书\n\n## 随手讨论\n\n也许明年应该上传材料，这是尚未决定的建议。\n"
        )
        self.configure(scope=(self.scope[0],))
        self.refresh()
        result = self.summary.read("project-summary").to_json()
        self.assertNotIn("也许明年应该上传材料", str(result["body"]))
        self.assertIn("未分类", str(result["warnings"]))

    def test_withdrawal_falls_back_and_explicit_history_remains_available(self) -> None:
        self.configure()
        original = self.refresh()
        self.knowledge.set_source_state(
            context=self.context,
            key=self.key("knowledge.source.invalidate"),
            source_id="knowledge-source-book",
            source_version=1,
            invalidated=True,
            reason="合成项目书撤回",
            now=_NOW,
        )
        current = self.summary.read("project-summary").to_json()
        self.assertEqual(current["state"], "fallback")
        self.assertNotIn("不要上传私人材料", str(current["body"]))
        self.assertIn("归档日期口径", str(current["body"]))
        self.assertNotIn(
            "project-summary", [item.asset_id for item in self.knowledge.search_index().items]
        )
        historical = self.summary.read("project-summary", revision=1).to_json()
        self.assertEqual(historical["state"], "historical")
        self.assertIn("不要上传私人材料", str(historical["body"]))
        fresh = self.refresh()
        self.assertEqual(fresh["status"], "published")
        self.assertGreater(
            int(str(fresh["processed_data_sequence"])),
            int(str(original["processed_data_sequence"])),
        )
        self.assertEqual(self.summary.read("project-summary").to_json()["state"], "current")

    def test_legacy_unresolved_note_is_preserved_without_propagating_withdrawal(self) -> None:
        self.add_input("unused", "旧版 v17 记录的一条未核实线索。")
        # 原版 CLI 接受此备注。保留原行以检查修复版对已有磁盘库的行为。
        child, parent = "knowledge-source-book", "knowledge-source-unused"
        note = "  UnReSoLvEd：未取得这份上游材料"
        with self.storage.open() as connection:
            connection.raw.execute(
                "INSERT INTO source_upstream "
                "(source_id,source_version,parent_source_id,parent_source_version,note,recorded_at) "
                "VALUES (?,1,?,1,?,?)",
                (child, parent, note, _NOW),
            )
        self.configure()
        self.refresh()
        self.knowledge.set_source_state(
            context=self.context,
            key=self.key("knowledge.source.invalidate"),
            source_id=parent,
            source_version=1,
            invalidated=True,
            reason="合成线索撤回",
            now=_NOW,
        )
        with self.subTest(read="summary"):
            self.assertEqual(self.summary.read("project-summary").to_json()["state"], "current")
            self.assertIn(
                "project-summary", [i.asset_id for i in self.knowledge.search_index().items]
            )
        with self.subTest(read="affected"):
            affected = self.knowledge.affected_by_source(source_id=parent, source_version=1)
            self.assertNotIn("book", [i.asset_id for i in affected])
            self.assertNotIn("project-summary", [i.asset_id for i in affected])
        for source_id in (child, parent):
            with self.subTest(relations=source_id):
                self.assertEqual(
                    self.knowledge.source_upstreams(source_id=source_id, source_version=1), ()
                )
        with self.storage.open() as connection:
            stored = connection.raw.execute("SELECT note FROM source_upstream").fetchone()
            self.assertEqual(stored[0], note)

    def test_formal_correction_marks_summary_stale_in_normal_index(self) -> None:
        self.configure()
        self.refresh()
        self.update_input("plan", _PLAN.replace("归档日期口径", "确认后首页展示"))
        self.assertEqual(self.summary.read("project-summary").to_json()["state"], "fallback")
        self.assertNotIn(
            "project-summary", [item.asset_id for item in self.knowledge.search_index().items]
        )
        self.assertIn("确认后首页展示", str(self.summary.read("project-summary").to_json()["body"]))
        self.assertEqual(self.refresh()["status"], "published")

    def test_failure_rolls_back_body_dependencies_and_formal_progress_then_retries(self) -> None:
        self.configure()
        first = self.refresh()
        self.update_input("verification", _VERIFY + "\n## 核验结果\n\n另一个合成结果。\n")
        request = self.key(SUMMARY_REFRESH_ACTION)
        original_save = SummaryRepository.save_revision

        def fail_after_save() -> None:
            # 真实写入快照后失败，证明不是只在写入前失败的弱测试。
            raise StorageFailedError("synthetic failure after summary progress write")

        with mock.patch.object(
            SummaryRepository, "save_revision", _around_call(original_save, after=fail_after_save)
        ):
            with self.assertRaises(StorageFailedError):
                self.refresh(request)
        with self.storage.open() as connection:
            self.assertEqual(AssetRepository(connection.raw).latest_revision("project-summary"), 1)
            self.assertIsNone(SummaryRepository(connection.raw).find_revision("project-summary", 2))
        self.assertEqual(
            self.summary.read("project-summary", revision=1).to_json()["processed_data_sequence"],
            first["processed_data_sequence"],
        )
        self.assertEqual(self.refresh(request)["status"], "published")
        self.assertEqual(self.refresh(request)["status"], "unchanged")

    def test_definition_race_does_not_publish_old_question_or_progress(self) -> None:
        self.configure()
        request = self.key(SUMMARY_REFRESH_ACTION)
        original_register = WriteCoordinator.register_source
        changed = False

        def change_definition() -> None:
            nonlocal changed
            if not changed:
                changed = True
                self.configure(question="本项目当前决定与未决问题（复核范围）", expected=1)

        with mock.patch.object(
            WriteCoordinator,
            "register_source",
            _around_call(original_register, before=change_definition),
        ):
            with self.assertRaises(RevisionConflictError):
                self.refresh(request)
        with self.storage.open() as connection:
            self.assertIsNone(AssetRepository(connection.raw).latest_revision("project-summary"))
        self.assertEqual(self.refresh(request)["status"], "published")
        self.assertIn("复核范围", str(self.summary.read("project-summary").to_json()["body"]))

    def test_real_process_exit_after_progress_write_keeps_previous_commit_and_resumes(self) -> None:
        self.configure()
        self.refresh()
        before = self.summary.read("project-summary", revision=1).to_json()
        history = self.knowledge.history(asset_id="project-summary")
        self.update_input("verification", _VERIFY + "\n## 核验结果\n\n硬退出恢复的合成增量。\n")
        marker = self.directory / "progress-saved.marker"
        self.assertTrue(marker.resolve().is_relative_to(self.directory.resolve()))
        arguments = [
            "knowledge",
            "summary-refresh",
            "--data-dir",
            str(self.storage.paths.data_dir),
            "--json",
            "--summary-id",
            "project-summary",
            "--idempotency-key",
            "synthetic-hard-exit",
        ]
        script = """
import os
import sys
from pathlib import Path
from experience_core.adapters.sqlite.summary import SummaryRepository
from experience_core.cli import main

original = SummaryRepository.save_revision
def exit_after_save(repository, **kwargs):
    original(repository, **kwargs)
    Path(sys.argv[1]).write_text('saved inside uncommitted summary transaction', encoding='utf-8')
    os._exit(73)

SummaryRepository.save_revision = exit_after_save
raise SystemExit(main(sys.argv[2:]))
"""
        environment = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "utf-8"}
        killed = subprocess.run(
            [sys.executable, "-c", script, str(marker), *arguments],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=environment,
            timeout=30,
        )
        self.assertEqual(killed.returncode, 73, killed.stdout + killed.stderr)
        self.assertTrue(marker.is_file())
        reopened = StorageService(self.storage.paths)
        self.assertEqual(
            SummaryService(reopened).read("project-summary", revision=1).to_json(), before
        )
        self.assertEqual(KnowledgeService(reopened).history(asset_id="project-summary"), history)
        with reopened.open() as connection:
            self.assertEqual(AssetRepository(connection.raw).latest_revision("project-summary"), 1)
            self.assertIsNone(SummaryRepository(connection.raw).find_revision("project-summary", 2))
            count = connection.raw.execute(
                "SELECT count(*) AS total FROM idempotency_record WHERE action=? AND scope=?",
                (SUMMARY_REFRESH_ACTION, "synthetic-hard-exit"),
            ).fetchone()
            self.assertEqual(count["total"], 0)
        retry = subprocess.run(
            [
                sys.executable,
                "-c",
                "from experience_core.cli import main; raise SystemExit(main())",
                *arguments,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=environment,
            timeout=30,
        )
        self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
        response = json.loads(retry.stdout)
        self.assertEqual(response["summary_refresh"]["status"], "published")
        self.assertEqual(response["summary_refresh"]["formal_revision"], 2)
        self.assertIn(
            "硬退出恢复的合成增量",
            str(SummaryService(reopened).read("project-summary").to_json()["body"]),
        )

    def test_definition_versions_and_data_progress_have_separate_meanings(self) -> None:
        original = self.configure()
        self.refresh()
        renamed = self.configure(question="本项目当前决定与未决问题（再次核对）", expected=1)
        self.assertEqual(renamed["question_version"], 2)
        self.assertEqual(renamed["scope_version"], original["scope_version"])
        first = self.refresh()
        self.configure(
            scope=(self.scope[0],), question="本项目当前决定与未决问题（再次核对）", expected=2
        )
        final = self.refresh()
        self.assertEqual(self.summary.read("project-summary").to_json()["scope_version"], 2)
        self.assertEqual(self.summary.read("project-summary").to_json()["question_version"], 2)
        self.assertEqual(final["refreshed_at"], first["refreshed_at"])
        self.assertNotEqual(final["definition_revision"], first["definition_revision"])

    def test_concurrent_refresh_has_one_consistent_formal_revision(self) -> None:
        self.configure()
        barrier = Barrier(2)
        original_register = WriteCoordinator.register_source

        def synchronized_register() -> None:
            barrier.wait(timeout=10)

        requests = (self.key(SUMMARY_REFRESH_ACTION), self.key(SUMMARY_REFRESH_ACTION))
        with mock.patch.object(
            WriteCoordinator,
            "register_source",
            _around_call(original_register, before=synchronized_register),
        ):
            with ThreadPoolExecutor(max_workers=2) as executor:
                futures = [executor.submit(self.refresh, request) for request in requests]
                results: list[object] = []
                for future in futures:
                    try:
                        results.append(future.result(timeout=20))
                    except RevisionConflictError as error:
                        results.append(error)
        self.assertEqual(sum(isinstance(result, dict) for result in results), 1)
        with self.storage.open() as connection:
            self.assertEqual(AssetRepository(connection.raw).latest_revision("project-summary"), 1)
        self.assertEqual(self.summary.read("project-summary").to_json()["state"], "current")

    def test_backup_restore_keeps_definition_citations_and_progress_for_restart(self) -> None:
        self.configure()
        self.refresh()
        before = self.summary.read("project-summary").to_json()
        backup_dir = self.directory / "summary-backup"
        backup = BackupService(self.storage)
        manifest = backup.create_backup(backup_dir, now=_NOW)
        for table in (
            "knowledge_summary_definition",
            "knowledge_summary_revision",
            "knowledge_summary_input",
        ):
            self.assertGreater(manifest.counts[table], 0)
        restored_dir = self.directory / "restored-summary"
        backup.restore_backup(backup_dir, restored_dir)
        restored = SummaryService(StorageService(StoragePaths(restored_dir)))
        self.assertEqual(restored.read("project-summary").to_json(), before)
        self.assertEqual(
            restored.refresh(
                context=self.context,
                key=self.key(SUMMARY_REFRESH_ACTION),
                summary_id="project-summary",
                now=_NOW,
            ).to_json()["status"],
            "unchanged",
        )

    def test_missing_or_corrupt_original_does_not_claim_successful_refresh(self) -> None:
        self.configure()
        with self.storage.open() as connection:
            text = SourceRepository(connection.raw).get_source_text("knowledge-source-book", 1)
        target = (self.storage.paths.text_root / text.locator).resolve()
        self.assertTrue(target.is_relative_to(self.directory.resolve()))
        target.write_bytes(b"synthetic corruption")
        with self.assertRaises(SourceChangedError):
            self.refresh()
        preview = self.summary.read("project-summary").to_json()
        self.assertNotIn("不要上传私人材料", str(preview["body"]))
        self.assertIn("归档日期口径", str(preview["body"]))
        with self.storage.open() as connection:
            self.assertIsNone(AssetRepository(connection.raw).latest_revision("project-summary"))

    def test_definition_payload_rejects_unknown_roles_fields_and_summary_cycles(self) -> None:
        for payload in (
            {"question": _QUESTION, "scope": [{"asset_id": "book", "role": "private"}]},
            {"question": _QUESTION, "scope": [], "body": "manual summary"},
        ):
            with self.assertRaises(InvalidInputError):
                parse_summary_definition_payload(payload)
        self.configure()
        with self.assertRaises(InvalidInputError):
            self.configure(
                scope=(SummaryScopeInput("project-summary", SummaryInputRole.PROJECT_BOOK),),
                expected=1,
            )


if __name__ == "__main__":
    unittest.main()
