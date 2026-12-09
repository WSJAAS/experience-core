"""来源发生、提及与入库时间独立保存；使用真实临时库核验升级和恢复。"""

from __future__ import annotations

import unittest
from pathlib import Path
from unittest import mock

from experience_core.adapters.sqlite import schema
from experience_core.adapters.sqlite.connection import connect_database
from experience_core.adapters.sqlite.repository import SourceRecord, SourceRepository
from experience_core.application.backup import BackupService
from experience_core.application.knowledge import KnowledgeService
from experience_core.application.storage import StoragePaths, StorageService
from experience_core.application.writes import WriteCoordinator, WriteOutcome
from experience_core.domain.knowledge import (
    EvidenceRoleRecordInput,
    KnowledgeMetadata,
    KnowledgeOrigin,
    KnowledgePartition,
)
from experience_core.domain.storage import EvidenceRole
from experience_core.domain.writes import Capability, IdempotencyKey, WriteContext, WriteStatus
from experience_core.errors import (
    AuditFailedError,
    IdempotencyConflictError,
    InvalidInputError,
    StorageFailedError,
)
from tests.support.temp_dirs import temp_work_dir

_OCCURRED = "2026-10-02T22:30:00+08:00"
_MENTIONED = "2026-10-03T08:30:00+08:00"
_IMPORTED = "2026-10-04T00:00:00+00:00"
_BODY = "材料中的事件记录：昨晚完成了一次合成测试。"


class KnowledgeSourceTimesTest(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = temp_work_dir()
        self.work_dir: Path = self._temp.__enter__()
        self.storage = StorageService(StoragePaths(data_dir=self.work_dir / "data"))
        self.storage.initialize(now=_IMPORTED)
        self.context = WriteContext(
            subject_id="local-user",
            capabilities=frozenset({Capability.WRITE, Capability.INGEST}),
            trace_id="source-times-test",
        )

    def tearDown(self) -> None:
        self._temp.__exit__(None, None, None)

    def register(
        self,
        *,
        storage: StorageService | None = None,
        label: str = "event",
        source_id: str = "source-event",
        occurred_at: str | None = None,
        mentioned_at: str | None = None,
        imported_at: str = _IMPORTED,
        derived_from_source_id: str | None = None,
        derived_from_source_version: int | None = None,
    ) -> WriteOutcome:
        return WriteCoordinator(storage or self.storage).register_source(
            context=self.context,
            key=IdempotencyKey("local-user", "source.register", label),
            source_id=source_id,
            display_name="选定的合成事件材料",
            payload=_BODY.encode("utf-8"),
            occurred_at=occurred_at,
            mentioned_at=mentioned_at,
            derived_from_source_id=derived_from_source_id,
            derived_from_source_version=derived_from_source_version,
            now=imported_at,
        )

    def read_source(
        self,
        *,
        storage: StorageService | None = None,
        source_id: str = "source-event",
        revision: int = 1,
    ) -> SourceRecord:
        with (storage or self.storage).open() as connection:
            return SourceRepository(connection.raw).get_source(source_id, revision)

    def row_counts(self) -> tuple[int, int, int]:
        with self.storage.open() as connection:
            return (
                int(connection.raw.execute("SELECT count(*) FROM source").fetchone()[0]),
                int(
                    connection.raw.execute("SELECT count(*) FROM idempotency_record").fetchone()[0]
                ),
                int(connection.raw.execute("SELECT count(*) FROM audit_event").fetchone()[0]),
            )

    def legacy_v14(self) -> StorageService:
        storage = StorageService(StoragePaths(data_dir=self.work_dir / "v14"))
        connection = connect_database(storage.paths.database_path)
        try:
            schema.migrate(connection, applied_at=_IMPORTED, target_version=14)
        finally:
            connection.close()
        self.register(storage=storage, label="legacy", occurred_at=_OCCURRED)
        return storage

    def test_three_times_are_independent_and_offsets_are_preserved(self) -> None:
        self.register(occurred_at=_OCCURRED, mentioned_at=_MENTIONED)
        record = self.read_source()
        self.assertEqual(record.occurred_at, _OCCURRED)
        self.assertTrue(record.occurred_at_known)
        self.assertEqual(record.mentioned_at, _MENTIONED)
        self.assertEqual(record.imported_at, _IMPORTED)
        self.assertEqual(len({record.occurred_at, record.mentioned_at, record.imported_at}), 3)

    def test_relative_text_does_not_make_unknown_times_known(self) -> None:
        self.register()
        record = self.read_source()
        self.assertIsNone(record.occurred_at)
        self.assertFalse(record.occurred_at_known)
        self.assertIsNone(record.mentioned_at)
        self.assertEqual(record.imported_at, _IMPORTED)

    def test_mention_does_not_fill_unknown_event_time(self) -> None:
        self.register(mentioned_at=_MENTIONED)
        record = self.read_source()
        self.assertIsNone(record.occurred_at)
        self.assertFalse(record.occurred_at_known)
        self.assertEqual(record.mentioned_at, _MENTIONED)

    def test_event_does_not_fill_unknown_mention_time(self) -> None:
        self.register(occurred_at=_OCCURRED)
        self.assertIsNone(self.read_source().mentioned_at)

    def test_derived_material_does_not_copy_upstream_event_or_mention_times(self) -> None:
        self.register(occurred_at=_OCCURRED, mentioned_at=_MENTIONED)
        self.register(
            label="derived",
            source_id="source-summary",
            derived_from_source_id="source-event",
            derived_from_source_version=1,
        )
        record = self.read_source(source_id="source-summary")
        self.assertIsNone(record.occurred_at)
        self.assertIsNone(record.mentioned_at)
        self.assertFalse(record.occurred_at_known)
        self.assertEqual(record.derived_from_source_id, "source-event")

    def test_invalid_mention_times_fail_before_text_or_database_writes(self) -> None:
        text_root = self.storage.text_store().root
        before = sorted(text_root.rglob("*"))
        for index, value in enumerate(
            (
                "",
                "   ",
                "2026-10-03",
                "2026-10-03T08:30:00",
                "昨晚",
                f" {_MENTIONED}",
            )
        ):
            with self.subTest(value=value), self.assertRaises(InvalidInputError):
                self.register(label=f"invalid-{index}", mentioned_at=value)
        self.assertEqual(self.row_counts(), (0, 0, 0))
        self.assertEqual(sorted(text_root.rglob("*")), before)

    def test_same_key_and_times_reuse_original_import_time(self) -> None:
        first = self.register(occurred_at=_OCCURRED, mentioned_at=_MENTIONED)
        repeated = self.register(
            occurred_at=_OCCURRED,
            mentioned_at=_MENTIONED,
            imported_at="2026-10-05T00:00:00+00:00",
        )
        self.assertEqual(first.status, WriteStatus.APPLIED)
        self.assertEqual(repeated.status, WriteStatus.REUSED)
        self.assertEqual(repeated.reference, first.reference)
        self.assertEqual(self.row_counts(), (1, 1, 1))
        self.assertEqual(self.read_source().imported_at, _IMPORTED)

    def test_same_key_changed_mention_is_a_conflict(self) -> None:
        self.register(mentioned_at=_MENTIONED)
        with self.assertRaises(IdempotencyConflictError):
            self.register(mentioned_at="2026-10-03T10:30:00+08:00")
        self.assertEqual(self.read_source().mentioned_at, _MENTIONED)
        self.assertEqual(self.row_counts(), (1, 1, 1))

    def test_new_source_revision_keeps_old_time_metadata(self) -> None:
        self.register(mentioned_at=_MENTIONED)
        self.register(label="event-new", mentioned_at="2026-10-03T10:30:00+08:00")
        self.assertEqual(self.read_source().mentioned_at, _MENTIONED)
        self.assertEqual(self.read_source(revision=2).mentioned_at, "2026-10-03T10:30:00+08:00")

    def test_audit_failure_rolls_back_time_and_source_revision(self) -> None:
        self.register(occurred_at=_OCCURRED, mentioned_at=_MENTIONED)
        with (
            mock.patch(
                "experience_core.application.writes.AuditRepository.add_event",
                side_effect=AuditFailedError("synthetic audit write failure"),
            ),
            self.assertRaises(AuditFailedError),
        ):
            self.register(label="event-new", mentioned_at="2026-10-03T10:30:00+08:00")
        self.assertEqual(self.row_counts(), (1, 1, 1))
        self.assertEqual(self.read_source().mentioned_at, _MENTIONED)

    def test_source_page_has_three_times_and_self_archive_keeps_unknowns(self) -> None:
        self.register(occurred_at=_OCCURRED, mentioned_at=_MENTIONED)
        knowledge = KnowledgeService(self.storage)
        knowledge.submit(
            context=self.context,
            key=IdempotencyKey("local-user", "knowledge.submit", "entry"),
            asset_id="k-event",
            partition=KnowledgePartition.GENERAL,
            origin=KnowledgeOrigin.FAITHFUL,
            metadata=KnowledgeMetadata(title="合成事件", summary="昨晚完成测试"),
            body=_BODY,
            source_display_name="正文自身存档",
            evidence_roles=(EvidenceRoleRecordInput("source-event", 1, EvidenceRole.PRIMARY),),
            now=_IMPORTED,
        )
        page = knowledge.source_page("k-event", 1)
        actual = next(item for item in page.items if item["role"] == "primary")
        archive = next(item for item in page.items if item["role"] == "self_archive")
        self.assertEqual(actual["occurred_at"], _OCCURRED)
        self.assertIs(actual["occurred_at_known"], True)
        self.assertEqual(actual["mentioned_at"], _MENTIONED)
        self.assertEqual(actual["imported_at"], _IMPORTED)
        self.assertIsNone(archive["occurred_at"])
        self.assertIs(archive["occurred_at_known"], False)
        self.assertIsNone(archive["mentioned_at"])
        self.assertEqual(archive["imported_at"], _IMPORTED)

    def test_backup_restore_preserves_all_three_times(self) -> None:
        self.register(occurred_at=_OCCURRED, mentioned_at=_MENTIONED)
        backup_dir = self.work_dir / "backup"
        restored_dir = self.work_dir / "restored"
        manifest = BackupService(self.storage).create_backup(backup_dir, now=_IMPORTED)
        report = BackupService(self.storage).restore_backup(backup_dir, restored_dir)
        self.assertTrue(report.is_consistent)
        self.assertEqual(report.content_fingerprint, manifest.content_fingerprint)
        restored = StorageService(StoragePaths(data_dir=restored_dir))
        self.assertEqual(self.read_source(storage=restored), self.read_source())

    def test_backup_changed_only_in_mention_time_is_rejected(self) -> None:
        self.register(mentioned_at=_MENTIONED)
        backup_dir = self.work_dir / "backup"
        BackupService(self.storage).create_backup(backup_dir, now=_IMPORTED)
        connection = connect_database(backup_dir / self.storage.paths.database_path.name)
        try:
            connection.execute(
                "UPDATE source SET mentioned_at=? WHERE source_id=?",
                ("2026-10-03T10:30:00+08:00", "source-event"),
            )
        finally:
            connection.close()
        with self.assertRaises(StorageFailedError):
            BackupService(self.storage).restore_backup(backup_dir, self.work_dir / "restored")

    def test_true_v14_upgrade_leaves_mention_unknown(self) -> None:
        legacy = self.legacy_v14()
        with legacy.open() as connection:
            columns = {str(row[1]) for row in connection.raw.execute("PRAGMA table_info(source)")}
            self.assertNotIn("mentioned_at", columns)
        self.assertIsNone(self.read_source(storage=legacy).mentioned_at)
        legacy.initialize(now=_IMPORTED)
        record = self.read_source(storage=legacy)
        self.assertEqual(record.occurred_at, _OCCURRED)
        self.assertTrue(record.occurred_at_known)
        self.assertEqual(record.imported_at, _IMPORTED)
        self.assertIsNone(record.mentioned_at)
        replay = self.register(storage=legacy, label="legacy", occurred_at=_OCCURRED)
        self.assertEqual(replay.status, WriteStatus.REUSED)

    def test_true_v14_backup_restores_before_explicit_upgrade(self) -> None:
        legacy = self.legacy_v14()
        backup_dir = self.work_dir / "v14-backup"
        restore_dir = self.work_dir / "v14-restored"
        manifest = BackupService(legacy).create_backup(backup_dir, now=_IMPORTED)
        self.assertEqual(manifest.schema_version, 14)
        report = BackupService(legacy).restore_backup(backup_dir, restore_dir)
        self.assertEqual(report.schema_version, 14)
        self.assertTrue(report.is_consistent)
        restored = StorageService(StoragePaths(data_dir=restore_dir))
        self.assertIsNone(self.read_source(storage=restored).mentioned_at)
        restored.initialize(now=_IMPORTED)
        self.assertEqual(self.read_source(storage=restored).occurred_at, _OCCURRED)
        self.assertIsNone(self.read_source(storage=restored).mentioned_at)
        with legacy.open() as connection:
            self.assertEqual(schema.read_schema_version(connection.raw), 14)


if __name__ == "__main__":
    unittest.main()
