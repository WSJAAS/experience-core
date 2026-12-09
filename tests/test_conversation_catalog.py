"""连续对话、明确提醒和复用资产库的集成回归；仅用合成模型结果。"""

from __future__ import annotations

import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone

from experience_core.adapters.sqlite.repository import AssetRepository, SourceRepository
from experience_core.application.backup import BackupService
from experience_core.application.catalog import CatalogService
from experience_core.application.schedule import ScheduleService
from experience_core.application.storage import StoragePaths, StorageService
from experience_core.domain.conversation import ConversationRequest, Extraction, ScheduleChange
from experience_core.domain.schedule import (
    EntryKind,
    EntryState,
    ReminderState,
    ScheduleDraft,
    instant,
)
from experience_core.domain.writes import Capability, WriteContext
from experience_core.errors import InvalidInputError, PermissionDeniedError, RevisionConflictError
from tests.support.temp_dirs import temp_work_dir

NOW = datetime(2026, 9, 17, 15, 58, tzinfo=timezone(timedelta(hours=8)))


class ConversationCatalogTest(unittest.TestCase):
    def setUp(self) -> None:
        self.work = temp_work_dir()
        self.path = self.work.__enter__()
        self.storage = StorageService(StoragePaths(self.path / "data"))
        self.storage.initialize()
        self.context = WriteContext(
            "local-user", frozenset({Capability.READ, Capability.WRITE}), "test"
        )
        self.service = ScheduleService(self.storage, self.context)
        self.catalog = CatalogService(self.storage, self.context)
        self.reviewer = replace(
            self.context,
            capabilities=frozenset({Capability.READ, Capability.WRITE, Capability.REVIEW}),
        )

    def tearDown(self) -> None:
        self.work.__exit__(None, None, None)

    def test_clarification_and_followup_preserve_context_and_identity(self) -> None:
        self.service.submit("明天下午三点开会", "turn-1", now=NOW)
        self.service.converse(
            "turn-1", lambda request: Extraction((), "test", reply="会议大约多长时间？")
        )
        self.service.submit("半小时", "turn-2", now=NOW + timedelta(minutes=1))
        captured: list[ConversationRequest] = []

        def create(request: ConversationRequest) -> Extraction:
            captured.append(request)
            return Extraction(
                (ScheduleDraft("开会", minutes=30, fixed_start="2026-09-18T15:00:00+08:00"),),
                "test",
            )

        self.service.converse("turn-2", create)
        item = self.service.entries()[0]
        self.assertIn(("assistant", "会议大约多长时间？"), captured[0].messages)
        self.assertEqual(len(self.service.entries()), 1)
        self.service.submit("改到后天同一时间", "turn-3", now=NOW + timedelta(minutes=2))

        def change(request: ConversationRequest) -> Extraction:
            self.assertEqual(request.selected_entry_id, item.entry_id)
            return Extraction(
                (),
                "test",
                changes=(
                    ScheduleChange(
                        item.entry_id,
                        item.revision,
                        "update",
                        (("fixed_start", "2026-09-19T15:00:00+08:00"),),
                    ),
                ),
            )

        self.service.converse("turn-3", change, selected_entry_id=item.entry_id)
        updated = self.service.entries()[0]
        self.assertEqual(updated.entry_id, item.entry_id)
        self.assertEqual(len(self.service.entries()), 1)
        self.assertEqual(instant(updated.planned_start or ""), datetime(2026, 9, 19, 7, tzinfo=UTC))
        self.assertIn("2026-09-19", self.service.read_input("turn-3").reply)

    def test_relative_date_is_anchored_to_reception_before_midnight(self) -> None:
        captured_at = datetime(2026, 9, 17, 23, 59, tzinfo=timezone(timedelta(hours=8)))
        self.service.submit("明天下午提醒", "midnight", now=captured_at)
        seen: list[ConversationRequest] = []

        def respond(request: ConversationRequest) -> Extraction:
            seen.append(request)
            return Extraction((), "test", reply="下午几点？")

        self.service.converse("midnight", respond)
        self.assertEqual(seen[0].received_at, captured_at.isoformat())

    def test_explicit_reminder_does_not_need_duration_or_fire_early(self) -> None:
        self.service.submit("三点提醒回电话", "reminder", now=NOW)
        target = NOW + timedelta(days=1)
        self.service.process(
            "reminder",
            lambda _: Extraction(
                (ScheduleDraft("回电话", kind=EntryKind.REMINDER, remind_at=target.isoformat()),),
                "test",
            ),
            now=NOW,
        )
        notifications: list[str] = []
        self.service.poll_reminders(
            lambda entry: notifications.append(entry.entry_id), now=target - timedelta(minutes=5)
        )
        self.assertEqual(notifications, [])
        self.service.poll_reminders(lambda entry: notifications.append(entry.entry_id), now=target)
        self.assertEqual(len(notifications), 1)
        self.assertIsNone(self.service.entries()[0].draft.minutes)
        self.assertEqual(self.service.entries()[0].reminder, ReminderState.SENT)

    def test_explicit_start_with_unknown_duration_keeps_its_reminder(self) -> None:
        start = NOW + timedelta(days=1)
        self.service.submit("明天此时开会", "unknown-duration", now=NOW)
        self.service.process(
            "unknown-duration",
            lambda _: Extraction((ScheduleDraft("开会", fixed_start=start.isoformat()),), "test"),
            now=NOW,
        )
        self.assertEqual(instant(self.service.entries()[0].planned_start or ""), start)
        delivered: list[str] = []
        self.service.poll_reminders(
            lambda entry: delivered.append(entry.entry_id), now=start - timedelta(minutes=5)
        )
        self.assertEqual(len(delivered), 1)

    def test_unseen_change_is_refused_without_creating_duplicate(self) -> None:
        self.service.submit("完成那个", "bad-target", now=NOW)
        with self.assertRaises(InvalidInputError):
            self.service.converse(
                "bad-target",
                lambda request: Extraction(
                    (), "test", changes=(ScheduleChange("invented", 1, "complete"),)
                ),
            )
        self.assertEqual(self.service.entries(), ())
        self.assertEqual(self.service.read_input("bad-target").status, "failed")

    def test_concurrent_change_refuses_stale_ai_result(self) -> None:
        self.service.submit("合成任务", "first", now=NOW)
        self.service.process(
            "first", lambda _: Extraction((ScheduleDraft("task", minutes=10),), "test"), now=NOW
        )
        item = self.service.entries()[0]
        self.service.submit("改时间", "second", now=NOW)

        def delayed(request: ConversationRequest) -> Extraction:
            self.service.act(item.entry_id, item.revision, "done", "human", now=NOW)
            return Extraction(
                (),
                "test",
                changes=(
                    ScheduleChange(item.entry_id, item.revision, "update", (("minutes", 20),)),
                ),
            )

        with self.assertRaises(RevisionConflictError):
            self.service.converse("second", delayed)
        self.assertEqual(self.service.entries()[0].state, EntryState.DONE)

    def test_memo_uses_existing_source_store_and_tags(self) -> None:
        self.service.submit("合成备忘原文", "memo", now=NOW)
        self.service.process(
            "memo",
            lambda _: Extraction(
                (ScheduleDraft("备忘", kind=EntryKind.MEMO, tags=("Python", "项目")),), "test"
            ),
            now=NOW,
        )
        memos = self.catalog.memos(tag="python")
        self.assertEqual(len(memos), 1)
        self.assertEqual(
            self.catalog.read_memo(memos[0].source_id, memos[0].version), "合成备忘原文"
        )
        with self.storage.open() as connection:
            record = SourceRepository(connection.raw).get_source_text("memo-memo", 1)
        self.assertTrue(record.locator.replace("\\", "/").startswith("memos/"))

    def test_skill_save_review_and_pending_edit_keep_published_revision(self) -> None:
        result = self.catalog.save_skill(
            "测试方法", "先复现，再修复。", ("Python", "测试"), request_id="skill-one"
        )
        asset_id = "skill-skill-one"
        rows = self.catalog.skills(tag="python")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].revision, result.revision)
        self.assertIsNone(rows[0].current_revision)
        with self.assertRaises(PermissionDeniedError):
            self.catalog.publish_skill(
                asset_id, 1, review_context=self.context, request_id="denied"
            )
        published = self.catalog.publish_skill(
            asset_id, 1, review_context=self.reviewer, request_id="approved"
        )
        self.catalog.save_skill(
            "测试方法",
            "新的待审方法。",
            ("测试",),
            asset_id=asset_id,
            expected_revision=published.revision,
            request_id="edit",
        )
        with self.storage.open() as connection:
            current = AssetRepository(connection.raw).get_current_revision(asset_id)
            stored = SourceRepository(connection.raw).get_source_text("skill-source-" + asset_id, 1)
        self.assertEqual(current.statement, "先复现，再修复。")
        self.assertTrue(stored.locator.replace("\\", "/").startswith("skills/"))
        latest = self.catalog.skills()[0]
        self.assertEqual(latest.published_state.value, "pending_review")
        self.assertEqual(latest.current_revision, published.revision)

    def test_repeat_skill_request_is_reused(self) -> None:
        first = self.catalog.save_skill("方法", "正文", ("项目",), request_id="repeat")
        second = self.catalog.save_skill("方法", "正文", ("项目",), request_id="repeat")
        self.assertEqual(first.reference, second.reference)
        self.assertEqual(second.status.value, "reused")
        self.assertEqual(len(self.catalog.skills()), 1)

    def test_catalog_round_trip_restores_separate_content_and_relationships(self) -> None:
        self.catalog.save_skill("保存方法", "这是技能正文。", ("归档",), request_id="backup-skill")
        self.service.submit("这是备忘原文。", "backup-memo", now=NOW)
        self.service.process(
            "backup-memo",
            lambda _: Extraction(
                (ScheduleDraft("备忘", kind=EntryKind.MEMO, tags=("归档",)),), "test"
            ),
            now=NOW,
        )
        backup = BackupService(self.storage)
        manifest = backup.create_backup(self.path / "backup")
        self.assertEqual(manifest.text_files, 2)
        backup.restore_backup(self.path / "backup", self.path / "restored")
        restored_storage = StorageService(StoragePaths(self.path / "restored"))
        restored = CatalogService(restored_storage, self.context)
        self.assertEqual(restored.tags(), self.catalog.tags())
        self.assertEqual(restored.skills(), self.catalog.skills())
        self.assertEqual(restored.memos(), self.catalog.memos())
        memo = restored.memos()[0]
        self.assertEqual(restored.read_memo(memo.source_id, memo.version), "这是备忘原文。")
        detail = restored.read_skill("skill-backup-skill", 1)
        self.assertEqual(
            restored_storage.read_source_text(
                detail.revision.source_id, detail.revision.source_version
            ),
            "这是技能正文。".encode(),
        )

    def test_conversation_context_does_not_include_other_conversation(self) -> None:
        self.service.submit("另一段合成对话", "private-thread", now=NOW, conversation_id="other")
        self.service.process(
            "private-thread", lambda _: Extraction((), "test", reply="另一段回复"), now=NOW
        )
        self.service.submit("当前对话", "current", now=NOW)
        with self.storage.open() as connection:
            from experience_core.adapters.sqlite.schedule import ScheduleRepository

            self.assertEqual(ScheduleRepository(connection.raw).conversation("current"), ())
