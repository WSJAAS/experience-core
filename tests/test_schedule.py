"""日程窗口背后的真实磁盘用例；只用合成输入，不调用模型。"""

from __future__ import annotations

import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest import mock

from experience_core.adapters.sqlite.schedule import ScheduleRepository
from experience_core.application.backup import BackupService
from experience_core.application.schedule import ScheduleService
from experience_core.application.storage import StoragePaths, StorageService
from experience_core.domain.conversation import Extraction, ScheduleChange
from experience_core.domain.schedule import (
    EntryState,
    ReminderState,
    ScheduleDraft,
    ScheduleEntry,
    instant,
    parse_draft,
    plan_entries,
    reminder_outcome,
)
from experience_core.domain.writes import Capability, WriteContext
from experience_core.errors import (
    IdempotencyConflictError,
    InvalidInputError,
    RevisionConflictError,
)
from tests.support.temp_dirs import temp_work_dir

NOW = datetime(2026, 9, 17, 2, 0, tzinfo=UTC)


class PlanningTest(unittest.TestCase):
    def entry(self, name: str, **kwargs: object) -> ScheduleEntry:
        return ScheduleEntry(
            name,
            "input",
            parse_draft({"title": name, "kind": "task", "minutes": 30, **kwargs}),
            NOW.isoformat(),
        )

    def test_priority_and_fixed_slots_do_not_overlap(self) -> None:
        fixed = self.entry("fixed", fixed_start=(NOW + timedelta(minutes=20)).isoformat())
        high = self.entry("high", priority=3)
        low = self.entry("low", priority=1)
        planned = {e.entry_id: e for e in plan_entries((low, fixed, high), NOW)}
        self.assertEqual(planned["fixed"].planned_start, fixed.draft.fixed_start)
        self.assertEqual(instant(planned["high"].planned_start or ""), NOW + timedelta(minutes=50))
        self.assertEqual(instant(planned["low"].planned_start or ""), NOW + timedelta(minutes=80))

    def test_unknown_duration_and_memo_remain_unscheduled(self) -> None:
        result = plan_entries(
            (self.entry("unknown", minutes=None), self.entry("memo", kind="memo")), NOW
        )
        self.assertTrue(all(e.planned_start is None for e in result))
        self.assertIsNone(result[0].draft.minutes)
        self.assertIn("未知", result[0].reason)

    def test_deadline_cannot_fit_is_visible(self) -> None:
        item = self.entry("short-deadline", deadline=(NOW + timedelta(minutes=10)).isoformat())
        planned = plan_entries((item,), NOW)[0]
        self.assertIsNone(planned.planned_start)
        self.assertIn("排不下", planned.reason)

    def test_reminders_distinguish_due_missed_and_completed(self) -> None:
        item = replace(self.entry("task"), planned_start=(NOW + timedelta(minutes=5)).isoformat())
        self.assertEqual(reminder_outcome(item, NOW), ReminderState.SENT)
        self.assertEqual(reminder_outcome(item, NOW + timedelta(seconds=61)), ReminderState.MISSED)
        self.assertIsNone(reminder_outcome(replace(item, state=EntryState.DONE), NOW))
        self.assertIsNone(reminder_outcome(replace(item, reminder=ReminderState.SENT), NOW))

    def test_bad_data_is_rejected(self) -> None:
        for value in (True, 0, -1, 1441, "30"):
            with self.subTest(minutes=value), self.assertRaises(InvalidInputError):
                self.entry("bad", minutes=value)
        with self.assertRaises(InvalidInputError):
            self.entry("naive", fixed_start="2026-09-17T10:00:00")


class ServiceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.work = temp_work_dir()
        self.path = self.work.__enter__()
        self.storage = StorageService(StoragePaths(self.path / "data"))
        self.storage.initialize()
        self.context = WriteContext(
            "local-user", frozenset({Capability.READ, Capability.WRITE}), "test"
        )
        self.service = ScheduleService(self.storage, self.context)

    def tearDown(self) -> None:
        self.work.__exit__(None, None, None)

    def add(self, input_id: str = "input-1", draft: ScheduleDraft | None = None) -> ScheduleEntry:
        self.service.submit("合成待办", input_id, now=NOW)
        selected = draft or ScheduleDraft("合成待办", minutes=30)
        self.service.process(input_id, lambda _: Extraction((selected,), "test-model"), now=NOW)
        return next(e for e in self.service.entries() if e.input_id == input_id)

    def test_submit_process_reopen_preserves_source_and_estimate(self) -> None:
        item = self.add(draft=ScheduleDraft("计划", minutes=25, estimated=True))
        other = ScheduleService(StorageService(self.storage.paths), self.context)
        self.assertEqual(other.entries(), (item,))
        self.assertEqual(other.read_input(item.input_id).text, "合成待办")
        self.assertTrue(other.entries()[0].draft.estimated)
        self.assertIsNotNone(other.entries()[0].planned_start)
        self.assertIsNone(other.inbox()[0].prompt_tokens)

    def test_repeat_input_and_completed_processing_do_not_duplicate(self) -> None:
        item = self.add()
        called: list[str] = []
        self.service.submit("合成待办", "input-1", now=NOW)

        def record(text: str) -> Extraction:
            called.append(text)
            return Extraction((), "test")

        self.service.process("input-1", record, now=NOW)
        self.assertEqual(called, [])
        self.assertEqual(self.service.entries(), (item,))
        with self.assertRaises(IdempotencyConflictError):
            self.service.submit("不同内容", "input-1", now=NOW)

    def test_plain_conversation_does_not_silently_replan(self) -> None:
        before = self.add()
        later = NOW + timedelta(minutes=2)
        self.service.submit("合成查询：有哪些安排", "question", now=later)
        self.service.process(
            "question", lambda _: Extraction((), "fake", reply="已有一项安排。"), now=later
        )
        self.assertEqual(self.service.entries(), (before,))

    def test_task_reminder_only_update_does_not_move_its_schedule(self) -> None:
        before = self.add()
        later = NOW + timedelta(minutes=2)
        reminder = (later + timedelta(minutes=15)).isoformat()
        self.service.submit("合成修改：只改提醒时刻", "reminder-change", now=later)
        change = ScheduleChange(
            before.entry_id, before.revision, "update", (("remind_at", reminder),)
        )
        self.service.process(
            "reminder-change", lambda _: Extraction((), "fake", changes=(change,)), now=later
        )
        after = self.service.entries()[0]
        self.assertEqual(after.planned_start, before.planned_start)
        self.assertEqual(after.draft.remind_at, reminder)

    def test_failed_model_preserves_input_and_plan(self) -> None:
        original = self.add()
        self.service.submit("第二条输入", "input-2", now=NOW)

        def fail(text: str) -> Extraction:
            raise InvalidInputError("synthetic failure")

        with self.assertRaises(InvalidInputError):
            self.service.process("input-2", fail, now=NOW)
        self.assertEqual(self.service.entries(), (original,))
        self.assertEqual(self.service.read_input("input-2").status, "failed")
        self.assertEqual(self.service.read_input("input-2").text, "第二条输入")

    def test_sensitive_input_is_not_sent(self) -> None:
        self.service.submit("api_key = synthetic-not-a-real-key", "restricted", now=NOW)
        with self.assertRaises(InvalidInputError):
            self.service.process("restricted", lambda _: self.fail("must not call"), now=NOW)
        self.assertEqual(self.service.read_input("restricted").status, "restricted")

    def test_complete_is_idempotent_and_cancels_reminder(self) -> None:
        item = self.add()
        self.service.act(item.entry_id, item.revision, "done", "done-request", now=NOW)
        after = self.service.entries()
        self.service.act(item.entry_id, item.revision, "done", "done-request", now=NOW)
        self.assertEqual(self.service.entries(), after)
        notifications: list[ScheduleEntry] = []
        self.service.poll_reminders(notifications.append, now=NOW + timedelta(minutes=1))
        self.assertEqual(notifications, [])
        self.assertEqual(after[0].state, EntryState.DONE)
        with self.assertRaises(RevisionConflictError):
            self.service.act(item.entry_id, item.revision, "cancel", "new-request", now=NOW)

    def test_postpone_uses_existing_start_and_removes_old_reminder(self) -> None:
        item = self.add()
        before = instant(item.planned_start or "")
        self.service.act(item.entry_id, item.revision, "postpone", "postpone", now=NOW)
        after = self.service.entries()[0]
        self.assertGreaterEqual(instant(after.planned_start or ""), before + timedelta(minutes=15))
        notifications: list[ScheduleEntry] = []
        self.service.poll_reminders(notifications.append, now=before - timedelta(minutes=5))
        self.assertEqual(notifications, [])

    def test_reminder_is_triggered_once_across_reopen(self) -> None:
        item = self.add()
        due = instant(item.planned_start or "") - timedelta(minutes=5)
        notifications: list[ScheduleEntry] = []
        self.service.poll_reminders(notifications.append, now=due)
        other = ScheduleService(StorageService(self.storage.paths), self.context)
        other.poll_reminders(notifications.append, now=due + timedelta(seconds=1))
        self.assertEqual(len(notifications), 1)
        self.assertEqual(other.entries()[0].reminder, ReminderState.SENT)
        self.assertEqual(other.entries()[0].state, EntryState.OPEN)

    def test_late_reminder_is_recorded_without_notification(self) -> None:
        item = self.add()
        notifications: list[ScheduleEntry] = []
        self.service.poll_reminders(notifications.append, now=instant(item.planned_start or ""))
        self.assertEqual(notifications, [])
        self.assertEqual(self.service.entries()[0].reminder, ReminderState.MISSED)
        self.assertEqual(self.service.entries()[0].state, EntryState.OPEN)

    def test_failed_notification_is_visible_without_repeated_popup(self) -> None:
        item = self.add()
        due = instant(item.planned_start or "") - timedelta(minutes=5)

        def fail(entry: ScheduleEntry) -> None:
            raise RuntimeError("synthetic notification failure")

        with self.assertRaises(RuntimeError):
            self.service.poll_reminders(fail, now=due)
        self.service.poll_reminders(fail, now=due)
        self.assertIn("failed", "\n".join(self.service.logs()))

    def test_audit_failure_rolls_back_processing(self) -> None:
        self.service.submit("合成待办", "input-1", now=NOW)
        original = ScheduleRepository.event

        def fail_apply(
            repo: ScheduleRepository,
            request_id: str,
            action: str,
            request: str,
            detail: str,
            now: str,
        ) -> None:
            if action == "processing_applied":
                raise RuntimeError("synthetic disk failure")
            original(repo, request_id, action, request, detail, now)

        with (
            mock.patch.object(ScheduleRepository, "event", fail_apply),
            self.assertRaises(RuntimeError),
        ):
            self.service.process(
                "input-1",
                lambda _: Extraction((ScheduleDraft("task", minutes=10),), "test"),
                now=NOW,
            )
        self.assertEqual(self.service.entries(), ())
        self.assertEqual(self.service.read_input("input-1").status, "failed")

    def test_scheduler_backup_restore_round_trip(self) -> None:
        item = self.add()
        self.service.act(item.entry_id, item.revision, "postpone", "postpone", now=NOW)
        before = self.service.entries()
        manifest = BackupService(self.storage).create_backup(self.path / "backup")
        self.assertEqual(manifest.counts["schedule_entry"], 1)
        BackupService(self.storage).restore_backup(self.path / "backup", self.path / "restored")
        restored = ScheduleService(
            StorageService(StoragePaths(self.path / "restored")), self.context
        )
        self.assertEqual(restored.entries(), before)
        self.assertEqual(restored.inbox(), self.service.inbox())
        self.assertEqual(restored.logs(), self.service.logs())

    def test_interrupted_processing_is_not_retried_on_startup(self) -> None:
        self.service.submit("合成待办", "input-1", now=NOW)
        with self.storage.open() as connection:
            ScheduleRepository(connection.raw).set_input("input-1", "running")
        self.service.recover()
        self.assertEqual(self.service.read_input("input-1").status, "failed")
        self.assertEqual(self.service.read_input("input-1").error, "INTERRUPTED_RESULT_UNKNOWN")
