"""主控与卡片共用偏好，重开及备份不丢失。"""

from __future__ import annotations

import sqlite3
import unittest
from dataclasses import replace
from unittest import mock

from experience_core.adapters.sqlite import schema
from experience_core.adapters.sqlite.schedule import ScheduleRepository
from experience_core.application.backup import BackupService
from experience_core.application.desktop_preferences import (
    DesktopPreferences,
    DesktopPreferenceStore,
    ThemeMode,
    parse_preferences,
)
from experience_core.application.storage import StoragePaths, StorageService
from experience_core.domain.writes import Capability, WriteContext
from experience_core.errors import InvalidInputError
from tests.support.temp_dirs import temp_work_dir


class DesktopPreferenceTest(unittest.TestCase):
    def test_previous_schema_backup_can_be_restored_then_upgraded(self) -> None:
        with temp_work_dir() as path:
            storage = StorageService(StoragePaths(path / "old"))
            storage.paths.data_dir.mkdir()
            storage.paths.text_root.mkdir()
            with sqlite3.connect(storage.paths.database_path) as connection:
                schema.migrate(connection, target_version=9, applied_at="2030-01-01T00:00:00+00:00")
            manifest = BackupService(storage).create_backup(path / "backup-v9")
            self.assertEqual(manifest.schema_version, 9)
            self.assertNotIn("desktop_preference", manifest.counts)
            report = BackupService(storage).restore_backup(path / "backup-v9", path / "restored")
            self.assertEqual(report.schema_version, 9)
            restored = StorageService(StoragePaths(path / "restored"))
            # initialize 返回**应用的迁移数量**，而不是最终版本号。期望值按 v9 之后
            # 还剩几个版本推导，这样后续新增迁移不会让本用例变成过期断言。
            expected_migrations = schema.LATEST_SCHEMA_VERSION - 9
            self.assertEqual(restored.initialize(), expected_migrations)
            with restored.open() as connection:
                self.assertEqual(
                    schema.read_schema_version(connection.raw), schema.LATEST_SCHEMA_VERSION
                )

    def test_shared_preferences_persist_and_restore(self) -> None:
        with temp_work_dir() as path:
            storage = StorageService(StoragePaths(path / "data"))
            storage.initialize()
            context = WriteContext(
                "local-user", frozenset({Capability.READ, Capability.WRITE}), "preferences"
            )
            local = DesktopPreferenceStore(storage, context)
            control = DesktopPreferenceStore(storage, context)
            defaults = local.load()
            self.assertEqual(defaults.theme, ThemeMode.SYSTEM)
            self.assertFalse(defaults.schedule_pinned)
            self.assertFalse(defaults.dialogue_pinned)
            local.save(replace(defaults, schedule_pinned=True))
            control.save(replace(control.load(), input_rows=4, system_notification=True))
            self.assertTrue(local.load().schedule_pinned)
            self.assertFalse(local.load().dialogue_pinned)
            self.assertEqual(local.load().input_rows, 4)
            before = local.load()
            BackupService(storage).create_backup(path / "backup")
            BackupService(storage).restore_backup(path / "backup", path / "restored")
            restored = DesktopPreferenceStore(
                StorageService(StoragePaths(path / "restored")), context
            )
            self.assertEqual(restored.load(), before)

    def test_invalid_values_are_rejected(self) -> None:
        for raw in (
            '{"input_rows":true}',
            '{"theme":"unknown"}',
            '{"schedule_pinned":"false"}',
            '{"api_key":"must-not-be-saved"}',
            '{"reminder_card":false,"system_notification":false}',
        ):
            with self.subTest(raw=raw), self.assertRaises(InvalidInputError):
                parse_preferences(raw)

    def test_audit_failure_keeps_previous_preferences(self) -> None:
        with temp_work_dir() as path:
            storage = StorageService(StoragePaths(path / "data"))
            storage.initialize()
            context = WriteContext(
                "local-user", frozenset({Capability.READ, Capability.WRITE}), "preferences"
            )
            store = DesktopPreferenceStore(storage, context)
            with (
                mock.patch.object(
                    ScheduleRepository, "event", side_effect=RuntimeError("synthetic log failure")
                ),
                self.assertRaises(RuntimeError),
            ):
                store.save(replace(DesktopPreferences(), theme=ThemeMode.LIGHT))
            self.assertEqual(store.load(), DesktopPreferences())
