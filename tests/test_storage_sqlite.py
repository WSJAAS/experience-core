"""SQLite 存储底座的集成测试。

按规范 §5 要求，可靠性用**临时目录中的真实磁盘数据库**验证，并在需要时关闭
连接后重开以证明重启与持久性；内存数据库不足以证明这些性质
（docs/CODING_STANDARDS.md 第 5 节）。

全部数据为合成内容，不读取私人资料、不联网、不调用模型。
"""

from __future__ import annotations

import dataclasses
import os
import shutil
import sqlite3
import subprocess
import threading
import unittest
from pathlib import Path
from unittest import mock

from experience_core.adapters.files.text_store import (
    StoredText,
    TextStore,
    _is_within,
    _locator_for,
    _publish_staged,
    compute_fingerprint,
)
from experience_core.adapters.sqlite import schema
from experience_core.adapters.sqlite.connection import (
    connect_database,
    ensure_supported_sqlite,
    sqlite_library_version,
    transaction,
)
from experience_core.adapters.sqlite.knowledge import (
    KnowledgeEntryRecord,
    KnowledgeRepository,
    KnowledgeReviewDecisionRecord,
)
from experience_core.adapters.sqlite.repository import (
    AssetRepository,
    AssetRevisionRecord,
    AuditRepository,
    IdempotencyRecord,
    SourceRecord,
    SourceRepository,
)
from experience_core.application.storage import StoragePaths, StorageService
from experience_core.application.writes import (
    REGISTER_SOURCE_ACTION,
    WriteCoordinator,
    WriteOutcome,
)
from experience_core.domain.knowledge import (
    KnowledgePartition,
    KnowledgeState,
    ReviewDecision,
)
from experience_core.domain.storage import (
    AssetKind,
    BranchState,
    PublishedState,
    Sensitivity,
    StatementType,
    SubjectKind,
    VerificationState,
)
from experience_core.domain.writes import Capability, IdempotencyKey, WriteContext
from experience_core.errors import ExperienceCoreError, InvalidInputError, StorageFailedError
from tests.support.temp_dirs import temp_work_dir

_NOW = "2026-09-15T00:00:00+00:00"


def _make_directory_junction(link: Path, target: Path) -> bool:
    """尝试创建目录联接（Windows junction）；不支持时返回 ``False``。

    用联接而不是符号链接：在 Windows 上创建联接通常不需要管理员权限，因而能真实
    构造「暂存目录指向授权目录之外」这一场景。
    """
    if os.name != "nt":  # pragma: no cover - 仅在非 Windows 上走此分支
        try:
            link.symlink_to(target, target_is_directory=True)
        except OSError:
            return False
        return link.exists()
    completed = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True,
        text=True,
        check=False,
    )
    return completed.returncode == 0 and link.exists()


class _DiskCase(unittest.TestCase):
    """在临时目录中提供真实数据目录。"""

    def setUp(self) -> None:
        self._work = temp_work_dir()
        self.work_dir = self._work.__enter__()
        self.paths = StoragePaths(data_dir=self.work_dir / "data")

    def tearDown(self) -> None:
        self._work.__exit__(None, None, None)

    def service(self) -> StorageService:
        return StorageService(self.paths)

    def register_source(
        self,
        *,
        source_id: str = "src-1",
        display_name: str = "合成",
        payload: bytes = b"x",
        sensitivity: Sensitivity = Sensitivity.NORMAL,
        origin_uri: str | None = None,
        occurred_at: str | None = None,
        scope: str | None = None,
        now: str | None = _NOW,
    ) -> WriteOutcome:
        """通过真实写入闭环登记一个源版本。

        本套件验证存储层行为，但登记动作本身只能走唯一写路径
        （``WriteCoordinator``）：应用层的第二个不受权限与幂等约束的写入口
        已按规范移除。

        默认 scope 由内容指纹决定：不同正文是不同的请求，应各自被接受；同一
        正文重复调用才命中幂等（同键同载荷复用）。需要显式测幂等时应传入
        固定 ``scope``。
        """
        fingerprint = compute_fingerprint(payload)
        return WriteCoordinator(self.service()).register_source(
            context=WriteContext(
                subject_id="test-subject",
                capabilities=frozenset({Capability.WRITE}),
                trace_id="test-trace",
            ),
            key=IdempotencyKey(
                subject_id="test-subject",
                action=REGISTER_SOURCE_ACTION,
                scope=scope or f"{source_id}:{fingerprint}",
            ),
            source_id=source_id,
            display_name=display_name,
            payload=payload,
            sensitivity=sensitivity,
            origin_uri=origin_uri,
            occurred_at=occurred_at,
            now=now,
        )


class SqliteCapabilityTest(_DiskCase):
    def test_sqlite_supports_strict_tables(self) -> None:
        ensure_supported_sqlite()
        self.assertGreaterEqual(sqlite_library_version(), (3, 37, 0))

    def test_foreign_keys_enabled_on_every_new_connection(self) -> None:
        # 外键是连接级设置；工厂必须在每次连接时开启，否则约束静默失效。
        self.service().initialize(now=_NOW)
        for _ in range(3):
            with connect_database(self.paths.database_path) as connection:
                self.assertEqual(
                    connection.execute("PRAGMA foreign_keys").fetchone()[0],
                    1,
                )

    def test_pragmas_cannot_be_applied_inside_transaction(self) -> None:
        # 实验证明事务内设置外键会静默无效，因此显式拒绝这种调用顺序。
        self.service().initialize(now=_NOW)
        connection = connect_database(self.paths.database_path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            with self.assertRaises(StorageFailedError):
                connection.execute("PRAGMA foreign_keys=OFF")
                from experience_core.adapters.sqlite.connection import _apply_connection_pragmas

                _apply_connection_pragmas(connection, busy_timeout_ms=100)
        finally:
            connection.execute("ROLLBACK")
            connection.close()

    def test_journal_mode_is_wal_and_persists(self) -> None:
        self.service().initialize(now=_NOW)
        with connect_database(self.paths.database_path) as connection:
            self.assertEqual(connection.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        with connect_database(self.paths.database_path) as reopened:
            self.assertEqual(reopened.execute("PRAGMA journal_mode").fetchone()[0], "wal")

    def test_non_sqlite_file_reports_storage_error_not_raw_database_error(self) -> None:
        # 回归：非 SQLite 文件在 pragma 阶段抛原始 sqlite3.DatabaseError，会以未处理
        # 异常逃出入口。这里要求转换成项目自己的存储错误。
        self.paths.data_dir.mkdir(parents=True, exist_ok=True)
        self.paths.database_path.write_bytes(b"this is not a sqlite database at all")
        with self.assertRaises(StorageFailedError):
            self.service().open()

    def test_corrupt_database_is_not_silently_treated_as_empty(self) -> None:
        self.paths.data_dir.mkdir(parents=True, exist_ok=True)
        self.paths.database_path.write_bytes(b"garbage-bytes-not-a-database")
        with self.assertRaises(StorageFailedError):
            self.service().initialize(now=_NOW)


class MigrationTest(_DiskCase):
    def test_initialize_creates_schema_at_latest_version(self) -> None:
        applied = self.service().initialize(now=_NOW)
        self.assertEqual(applied, len(schema.MIGRATIONS))
        with self.service().open() as connection:
            self.assertEqual(
                schema.read_schema_version(connection.raw), schema.LATEST_SCHEMA_VERSION
            )

    def test_initialize_is_idempotent(self) -> None:
        service = self.service()
        first = service.initialize(now=_NOW)
        second = service.initialize(now=_NOW)
        self.assertGreater(first, 0)
        self.assertEqual(second, 0)

    def test_migrations_are_recorded_with_name_and_checksum(self) -> None:
        self.service().initialize(now=_NOW)
        with self.service().open() as connection:
            applied = schema.read_applied_migrations(connection.raw)
        self.assertEqual(set(applied), {m.version for m in schema.MIGRATIONS})
        for migration in schema.MIGRATIONS:
            name, checksum = applied[migration.version]
            self.assertEqual(name, migration.name)
            self.assertEqual(checksum, migration.checksum())

    def test_failed_migration_rolls_back_completely(self) -> None:
        # 迁移的原子性是本机制的核心承诺：中途失败不得留下半套表或半版本号。
        service = self.service()
        service.initialize(now=_NOW)
        broken = schema.Migration(
            version=99,
            name="broken",
            statements=(
                "CREATE TABLE good_table (x INTEGER NOT NULL) STRICT",
                "CREATE TABLE good_table (x INTEGER NOT NULL) STRICT",  # 重复建表 -> 失败
            ),
        )
        with self.service().open() as connection:
            with self.assertRaises(sqlite3.OperationalError):
                with transaction(connection.raw):
                    for statement in broken.statements:
                        connection.raw.execute(statement)
                    connection.raw.execute("PRAGMA user_version=99")
        with self.service().open() as connection:
            tables = {
                str(row[0])
                for row in connection.raw.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            self.assertNotIn("good_table", tables)
            self.assertEqual(
                schema.read_schema_version(connection.raw), schema.LATEST_SCHEMA_VERSION
            )

    def test_user_version_rolls_back_with_transaction(self) -> None:
        # 支撑上一项：user_version 参与事务，因此可随迁移回滚。
        self.service().initialize(now=_NOW)
        with self.service().open() as connection:
            connection.raw.execute("BEGIN IMMEDIATE")
            connection.raw.execute("PRAGMA user_version=42")
            self.assertEqual(schema.read_schema_version(connection.raw), 42)
            connection.raw.execute("ROLLBACK")
            self.assertEqual(
                schema.read_schema_version(connection.raw), schema.LATEST_SCHEMA_VERSION
            )

    def test_version_mismatch_is_detected(self) -> None:
        self.service().initialize(now=_NOW)
        with self.service().open() as connection:
            connection.raw.execute("PRAGMA user_version=999")
        # 不一致必须显式报错，而不是猜测修复；重复调用不会因为「已建表」就放行。
        with self.service().open() as connection, self.assertRaises(StorageFailedError):
            schema.migrate(connection.raw, applied_at=_NOW)
        with self.assertRaises(StorageFailedError):
            self.service().initialize(now=_NOW)

    def test_checksum_change_of_applied_migration_is_detected(self) -> None:
        self.service().initialize(now=_NOW)
        with self.service().open() as connection:
            connection.raw.execute(
                "UPDATE schema_migrations SET checksum = 'deadbeef' WHERE version=1"
            )
        with self.service().open() as connection, self.assertRaises(StorageFailedError):
            schema.migrate(connection.raw, applied_at=_NOW)

    def test_unknown_target_version_is_rejected(self) -> None:
        self.service().initialize(now=_NOW)
        with self.service().open() as connection, self.assertRaises(StorageFailedError):
            schema.migrate(
                connection.raw, applied_at=_NOW, target_version=schema.LATEST_SCHEMA_VERSION + 1
            )

    def test_duplicate_review_decisions_block_the_unique_index_migration(self) -> None:
        """回归（Codex 复验 P2-1）：含旧并发裁定的 v11 库升级必须**分类失败**。

        更早的版本允许同一修订留下两条相反裁定；直接建唯一索引会抛裸
        ``sqlite3.IntegrityError``（traceback、退出码 1），而不是可预期的
        ``STORAGE_FAILED``／3。要求：报出冲突位置、保留全部证据、库停在 v11。
        """
        import sqlite3

        data_dir = self.work_dir / "legacy"
        data_dir.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(data_dir / "experience_core.db")
        connection.row_factory = sqlite3.Row
        try:
            schema.migrate(connection, applied_at=_NOW, target_version=11)
            with transaction(connection):
                SourceRepository(connection).add_source(
                    SourceRecord(
                        source_id="s-legacy",
                        source_version=1,
                        content_fingerprint=compute_fingerprint(b"synthetic"),
                        display_name="合成来源",
                        origin_uri=None,
                        sensitivity=Sensitivity.NORMAL,
                        imported_at=_NOW,
                        occurred_at=None,
                        occurred_at_known=False,
                    )
                )
                AssetRepository(connection).add_asset(
                    "k-legacy", kind=AssetKind.KNOWLEDGE, created_at=_NOW
                )
                # 用**裸 SQL** 按 v11 的列集写入，而不是走当前的 AssetRepository：
                # 仓储现在总是写 v13 才引入的 assertion_basis 等列，直接调用它会报
                # 「no such column」。这里要复现的是「旧版本写下的库」，因此列集必须
                # 与当时一致——那正是升级路径要面对的输入。
                connection.execute(
                    "INSERT INTO asset_revision (asset_id, revision, statement, scope, "
                    "published_state, verification_state, source_id, source_version, "
                    "base_revision, is_current, created_at, schema_version, statement_type) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        "k-legacy",
                        1,
                        "合成正文",
                        "personal",
                        "pending_review",
                        "unverified",
                        "s-legacy",
                        1,
                        None,
                        0,
                        _NOW,
                        1,
                        "fact",
                    ),
                )
                connection.execute(
                    "INSERT INTO asset_revision_source (asset_id, revision, source_id, "
                    "source_version) VALUES (?, ?, ?, ?)",
                    ("k-legacy", 1, "s-legacy", 1),
                )
                knowledge = KnowledgeRepository(connection)
                knowledge.add_entry(
                    KnowledgeEntryRecord(
                        asset_id="k-legacy",
                        partition=KnowledgePartition.PERSONAL,
                        state=KnowledgeState.ACTIVE,
                        created_at=_NOW,
                        updated_at=_NOW,
                    )
                )
                # 旧版本能留下的状态：同一修订两条相反裁定。
                for index, decision in enumerate(
                    (ReviewDecision.APPROVED, ReviewDecision.REJECTED)
                ):
                    knowledge.add_review_decision(
                        KnowledgeReviewDecisionRecord(
                            decision_id=f"legacy-{index}",
                            asset_id="k-legacy",
                            revision=1,
                            decision=decision,
                            reason="旧并发留下的相反裁定",
                            decided_at=_NOW,
                            subject_id="local-user",
                        )
                    )
        finally:
            connection.close()

        # 升级必须失败，且失败类型可预期（不是裸 sqlite3 异常）。
        service = StorageService(StoragePaths(data_dir=data_dir))
        with self.assertRaises(StorageFailedError) as caught:
            service.initialize(now=_NOW)
        message = str(caught.exception)
        self.assertIn("k-legacy", message, "错误信息应指出冲突所在条目")
        self.assertIn("r1", message, "错误信息应指出冲突所在修订")

        # 库必须停在 v11，唯一索引未创建，两条证据都还在（不自动删除任何一条）。
        connection = sqlite3.connect(data_dir / "experience_core.db")
        connection.row_factory = sqlite3.Row
        try:
            self.assertEqual(schema.read_schema_version(connection), 11)
            indexes = {
                str(row[0])
                for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'index'")
            }
            self.assertNotIn("ux_knowledge_review_one_decision", indexes)
            kept = connection.execute(
                "SELECT decision FROM knowledge_review_decision "
                "WHERE asset_id = 'k-legacy' AND revision = 1 ORDER BY decision DESC"
            ).fetchall()
            self.assertEqual([str(row[0]) for row in kept], ["rejected", "approved"])
        finally:
            connection.close()

    def test_migration_precheck_is_not_part_of_checksum(self) -> None:
        """给既有迁移补预检不得改变校验和，否则已应用的库会被误判为「内容被改写」。"""
        version_12 = next(item for item in schema.MIGRATIONS if item.version == 12)
        self.assertIsNotNone(version_12.precheck)
        replaced = dataclasses.replace(version_12, precheck=None)
        self.assertEqual(replaced.checksum(), version_12.checksum())

    def test_clean_library_still_upgrades_to_latest(self) -> None:
        """没有历史冲突的库必须照常升级——预检不能把正常升级一起挡住。"""
        data_dir = self.work_dir / "clean"
        data_dir.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(data_dir / "experience_core.db")
        try:
            schema.migrate(connection, applied_at=_NOW, target_version=11)
        finally:
            connection.close()
        applied = StorageService(StoragePaths(data_dir=data_dir)).initialize(now=_NOW)
        self.assertEqual(applied, schema.LATEST_SCHEMA_VERSION - 11, "应用 v11 之后的全部迁移")
        with StorageService(StoragePaths(data_dir=data_dir)).open() as opened:
            self.assertEqual(schema.read_schema_version(opened.raw), schema.LATEST_SCHEMA_VERSION)

    def test_enum_values_in_ddl_match_domain_enums(self) -> None:
        # 把 DDL 的真实 CHECK 子句解析出来与领域枚举比对。断言左边的取值来自
        # 迁移语句文本，而不是从同一个枚举生成，因此能真正发现 DDL 写错或漏写。
        from_ddl = schema.enum_values_from_ddl()
        expected_columns = schema.expected_enum_columns()
        self.assertTrue(expected_columns, "未声明任何需要核对枚举的列")
        for column, enum_type in expected_columns.items():
            with self.subTest(column=column):
                self.assertIn(column, from_ddl, f"DDL 中找不到 {column} 的 CHECK 取值")
                self.assertEqual(from_ddl[column], tuple(member.value for member in enum_type))

    def test_ddl_enum_check_is_not_vacuous(self) -> None:
        # 防止解析退化为恒真：解析器必须能在真实 DDL 中找到全部列的取值。
        from_ddl = schema.enum_values_from_ddl()
        self.assertGreaterEqual(len(from_ddl), 5)
        self.assertEqual(
            from_ddl["asset_revision.statement_type"], ("fact", "idea", "decision", "preference")
        )

    def test_required_objects_are_all_present_after_migration(self) -> None:
        self.service().initialize(now=_NOW)
        with self.service().open() as connection:
            expected = schema.required_objects()
            tables = {
                str(row[0])
                for row in connection.raw.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            self.assertEqual(sorted(set(expected) - tables), [])
            for table, columns in expected.items():
                present = {
                    str(row[1]) for row in connection.raw.execute(f"PRAGMA table_info({table})")
                }
                self.assertEqual(sorted(set(columns) - present), [], f"{table} 缺列")

    def test_structure_drift_is_detected(self) -> None:
        # 回归：校验和只保护迁移文本，无法发现有人直接 DROP 表或列。
        self.service().initialize(now=_NOW)
        with self.service().open() as connection:
            connection.raw.execute("DROP TABLE source_text")
        with self.service().open() as connection, self.assertRaises(StorageFailedError):
            schema.verify_consistency(connection.raw)

    def test_dropped_column_drift_is_detected(self) -> None:
        self.service().initialize(now=_NOW)
        with self.service().open() as connection:
            connection.raw.execute("ALTER TABLE branch DROP COLUMN reason")
        with self.service().open() as connection, self.assertRaises(StorageFailedError):
            schema.verify_consistency(connection.raw)

    def test_verify_consistency_passes_on_healthy_database(self) -> None:
        self.service().initialize(now=_NOW)
        with self.service().open() as connection:
            schema.verify_consistency(connection.raw)

    def test_audit_sequence_is_not_null(self) -> None:
        # 回归：v3 用 ADD COLUMN 加的 sequence 可空，一行 NULL 就让历史不可读。
        self.service().initialize(now=_NOW)
        with self.service().open() as connection:
            with self.assertRaises(sqlite3.IntegrityError):
                connection.raw.execute(
                    "INSERT INTO audit_event (event_id, occurred_at, action, subject_kind, "
                    "subject_id, sequence) VALUES ('n1', ?, 'x', 'source', 's', NULL)",
                    (_NOW,),
                )

    def test_audit_sequence_must_be_positive(self) -> None:
        self.service().initialize(now=_NOW)
        with self.service().open() as connection:
            with self.assertRaises(sqlite3.IntegrityError):
                connection.raw.execute(
                    "INSERT INTO audit_event (event_id, occurred_at, action, subject_kind, "
                    "subject_id, sequence) VALUES ('z1', ?, 'x', 'source', 's', 0)",
                    (_NOW,),
                )

    def test_dropped_index_is_detected(self) -> None:
        # 回归：verify_consistency 原先只查表与列，索引被删掉检测不到，
        # 而唯一索引承载「每资产至多一个 current」「序号唯一」等不变量。
        service = self.service()
        service.initialize(now=_NOW)
        with service.open() as connection:
            connection.raw.execute("DROP INDEX ux_asset_revision_one_current")
        with service.open() as connection, self.assertRaises(StorageFailedError):
            schema.verify_consistency(connection.raw)

    def test_required_indexes_respect_deleted_indexes(self) -> None:
        # v4 重建审计表时移除了旧的 idx_audit_subject，不应再被列为必需。
        names = schema.required_indexes()
        self.assertIn("ux_audit_event_sequence", names)
        self.assertNotIn("idx_audit_subject", names)

    def test_upgrade_renumbers_legacy_null_sequences_deterministically(self) -> None:
        # 回归：v4 重编号按 (sequence, rowid) 排序，而 SQLite 升序把 NULL 排在最前，
        # 遗留的空序号行会无视 rowid 跳到最前。现改为先按「是否为空」再按 rowid。
        service = self.service()
        service.paths.data_dir.mkdir(parents=True)
        with service._open_for_create() as connection:
            schema.migrate(connection.raw, applied_at=_NOW, target_version=3)
        with service.open() as connection:
            for event_id, sequence in (("a", 5), ("b", None), ("c", 2), ("d", None)):
                connection.raw.execute("BEGIN IMMEDIATE")
                connection.raw.execute(
                    "INSERT INTO audit_event (event_id, occurred_at, action, subject_kind, "
                    "subject_id, sequence) VALUES (?, ?, 'legacy', 'source', 'src-1', ?)",
                    (event_id, _NOW, sequence),
                )
                connection.raw.execute("COMMIT")
        service.initialize(now=_NOW)
        with service.open() as connection:
            rows = connection.raw.execute(
                "SELECT event_id, sequence FROM audit_event ORDER BY sequence"
            ).fetchall()
        ordered = [(row["event_id"], row["sequence"]) for row in rows]
        # 序号连续且从 1 开始；非空序号按原相对次序在前，空序号按插入顺序补在后。
        self.assertEqual([sequence for _, sequence in ordered], [1, 2, 3, 4])
        self.assertEqual([event for event, _ in ordered], ["c", "a", "b", "d"])
        service.verify_consistency()

    def test_all_null_sequences_keep_insertion_order(self) -> None:
        service = self.service()
        service.paths.data_dir.mkdir(parents=True)
        with service._open_for_create() as connection:
            schema.migrate(connection.raw, applied_at=_NOW, target_version=3)
        with service.open() as connection:
            for event_id in ("p", "q", "r"):
                connection.raw.execute("BEGIN IMMEDIATE")
                connection.raw.execute(
                    "INSERT INTO audit_event (event_id, occurred_at, action, subject_kind, "
                    "subject_id) VALUES (?, ?, 'legacy', 'source', 'src-1')",
                    (event_id, _NOW),
                )
                connection.raw.execute("COMMIT")
        service.initialize(now=_NOW)
        with service.open() as connection:
            events = [
                str(row["event_id"])
                for row in connection.raw.execute(
                    "SELECT event_id FROM audit_event ORDER BY sequence"
                )
            ]
        self.assertEqual(events, ["p", "q", "r"])

    def test_upgrade_from_v2_renumbers_and_enforces_sequence(self) -> None:
        # 从带数据的 v2 库升级：序号按插入顺序回填，且升级后列不可为空。
        service = self.service()
        service.paths.data_dir.mkdir(parents=True)
        with service._open_for_create() as connection:
            schema.migrate(connection.raw, applied_at=_NOW, target_version=2)
            for index in (1, 2, 3):
                connection.raw.execute("BEGIN IMMEDIATE")
                connection.raw.execute(
                    "INSERT INTO audit_event (event_id, occurred_at, action, subject_kind, "
                    "subject_id, subject_version) VALUES (?, ?, 'legacy', 'source', 'src-1', ?)",
                    (f"legacy-{index}", _NOW, index),
                )
                connection.raw.execute("COMMIT")
        # 从 v2 升到最新：应用数量随最新版本变化，因此按版本差断言而不是写死数字。
        self.assertEqual(
            service.initialize(now=_NOW),
            schema.LATEST_SCHEMA_VERSION - 2,
        )
        with service.open() as connection:
            self.assertEqual(
                schema.read_schema_version(connection.raw), schema.LATEST_SCHEMA_VERSION
            )
            rows = connection.raw.execute(
                "SELECT event_id, sequence FROM audit_event ORDER BY sequence"
            ).fetchall()
            self.assertEqual(
                [(row["event_id"], row["sequence"]) for row in rows],
                [("legacy-1", 1), ("legacy-2", 2), ("legacy-3", 3)],
            )
            with self.assertRaises(sqlite3.IntegrityError):
                connection.raw.execute(
                    "INSERT INTO audit_event (event_id, occurred_at, action, subject_kind, "
                    "subject_id, sequence) VALUES ('null-after-upgrade', ?, 'x', 'source', "
                    "'s', NULL)",
                    (_NOW,),
                )
        service.verify_consistency()

    def test_migrating_to_intermediate_version_succeeds(self) -> None:
        # 回归：迁移到 v1 后曾按最新版本（v2）结构校验，导致误报缺表。
        service = self.service()
        service.paths.data_dir.mkdir(parents=True)
        with service._open_for_create() as connection:
            applied = schema.migrate(connection.raw, applied_at=_NOW, target_version=1)
            self.assertEqual(schema.read_schema_version(connection.raw), 1)
        self.assertEqual(applied, 1)
        # 该库处于 v1：一致性校验必须按 v1 结构判定并通过。
        service.verify_consistency()

    def test_intermediate_version_then_upgrade_completes(self) -> None:
        service = self.service()
        service.paths.data_dir.mkdir(parents=True)
        with service._open_for_create() as connection:
            schema.migrate(connection.raw, applied_at=_NOW, target_version=1)
        # 再从 v1 升级到最新，应只补应用剩余版本。
        self.assertEqual(service.initialize(now=_NOW), schema.LATEST_SCHEMA_VERSION - 1)
        service.verify_consistency()

    def test_required_objects_respect_version_bound(self) -> None:
        at_v1 = schema.required_objects(version=1)
        at_latest = schema.required_objects(version=schema.LATEST_SCHEMA_VERSION)
        # v2 才引入的表不应出现在 v1 的预期结构中。
        self.assertNotIn("asset_revision_source", at_v1)
        self.assertIn("asset_revision_source", at_latest)
        self.assertNotIn("schema_version", at_v1["source"])
        self.assertIn("schema_version", at_latest["source"])

    def test_unknown_version_for_structure_derivation_is_rejected(self) -> None:
        with self.assertRaises(StorageFailedError):
            schema.required_objects(version=0)
        with self.assertRaises(StorageFailedError):
            schema.required_objects(version=schema.LATEST_SCHEMA_VERSION + 1)

    def test_gap_in_migration_history_is_detected(self) -> None:
        # 回归：删除中间的迁移记录、保留更高版本，曾因只比较最高版本而通过校验。
        service = self.service()
        service.initialize(now=_NOW)
        with service.open() as connection:
            connection.raw.execute("DELETE FROM schema_migrations WHERE version = 1")
        with service.open() as connection, self.assertRaises(StorageFailedError):
            schema.verify_consistency(connection.raw)

    def test_gap_detection_also_applies_to_migrate(self) -> None:
        service = self.service()
        service.initialize(now=_NOW)
        with service.open() as connection:
            connection.raw.execute("DELETE FROM schema_migrations WHERE version = 1")
        with service.open() as connection, self.assertRaises(StorageFailedError):
            schema.migrate(connection.raw, applied_at=_NOW)

    def test_service_level_verify_consistency_detects_drift(self) -> None:
        service = self.service()
        service.initialize(now=_NOW)
        with service.open() as connection:
            connection.raw.execute("PRAGMA user_version=999")
        with self.assertRaises(StorageFailedError):
            service.verify_consistency()


class KnowledgeSemanticsTest(_DiskCase):
    """v2 迁移补齐的记录级语义：类型、多来源、派生链与分支拟议内容。"""

    def setUp(self) -> None:
        super().setUp()
        self.service().initialize(now=_NOW)

    def test_record_level_schema_version_is_independent_of_content_revision(self) -> None:
        # Handoff §7：正式对象同时保留 schema_version 与内容 revision，二者独立。
        service = self.service()
        self.register_source(source_id="src-1", display_name="合成", payload=b"x", now=_NOW)
        with service.open() as connection:
            row = connection.raw.execute(
                "SELECT schema_version, source_version FROM source WHERE source_id='src-1'"
            ).fetchone()
        self.assertEqual(row["schema_version"], 1)
        self.assertEqual(row["source_version"], 1)
        # 追加新版本推进内容修订，但不改变记录级 schema 版本。
        self.register_source(source_id="src-1", display_name="合成", payload=b"y", now=_NOW)
        with service.open() as connection:
            row = connection.raw.execute(
                "SELECT schema_version, source_version FROM source "
                "WHERE source_id='src-1' AND source_version=2"
            ).fetchone()
        self.assertEqual(row["source_version"], 2)
        self.assertEqual(row["schema_version"], 1)

    def _add_revision(
        self,
        connection: sqlite3.Connection,
        *,
        revision: int = 1,
        source_id: str = "src-1",
        statement_type: StatementType = StatementType.FACT,
        is_current: bool = True,
    ) -> None:
        assets = AssetRepository(connection)
        assets.add_revision(
            AssetRevisionRecord(
                asset_id="asset-1",
                revision=revision,
                statement="陈述",
                scope=None,
                published_state=PublishedState.PUBLISHED,
                verification_state=VerificationState.UNVERIFIED,
                source_id=source_id,
                source_version=1,
                base_revision=None if revision == 1 else revision - 1,
                is_current=is_current,
                created_at=_NOW,
                statement_type=statement_type,
            )
        )

    def test_statement_type_is_stored(self) -> None:
        self.register_source(source_id="src-1", display_name="合成", payload=b"x", now=_NOW)
        with self.service().open() as connection, transaction(connection.raw):
            AssetRepository(connection.raw).add_asset(
                "asset-1", kind=AssetKind.KNOWLEDGE, created_at=_NOW
            )
            self._add_revision(connection.raw, statement_type=StatementType.IDEA)
            stored = AssetRepository(connection.raw).get_revision("asset-1", 1)
        self.assertEqual(stored.statement_type, StatementType.IDEA)

    def test_statement_type_rejects_unknown_value(self) -> None:
        self.register_source(source_id="src-1", display_name="合成", payload=b"x", now=_NOW)
        with self.service().open() as connection:
            connection.raw.execute(
                "INSERT INTO asset (asset_id, kind, created_at) VALUES ('a','knowledge',?)",
                (_NOW,),
            )
            with self.assertRaises(sqlite3.IntegrityError):
                connection.raw.execute(
                    "INSERT INTO asset_revision (asset_id, revision, statement, published_state, "
                    "verification_state, source_id, source_version, is_current, created_at, "
                    "statement_type) VALUES ('a',1,'s','published','unverified','src-1',1,1,?,"
                    "'bogus')",
                    (_NOW,),
                )

    def test_join_table_records_primary_source(self) -> None:
        self.register_source(source_id="src-1", display_name="合成", payload=b"x", now=_NOW)
        with self.service().open() as connection, transaction(connection.raw):
            AssetRepository(connection.raw).add_asset(
                "asset-1", kind=AssetKind.KNOWLEDGE, created_at=_NOW
            )
            self._add_revision(connection.raw)
            links = connection.raw.execute(
                "SELECT source_id, source_version FROM asset_revision_source "
                "WHERE asset_id='asset-1' AND revision=1"
            ).fetchall()
        self.assertEqual(
            [(row["source_id"], row["source_version"]) for row in links], [("src-1", 1)]
        )

    def test_join_table_allows_multiple_sources(self) -> None:
        # 一条知识可以引用多个来源；S1-04 的冲突判定需要该能力。
        service = self.service()
        self.register_source(source_id="src-1", display_name="甲", payload=b"1", now=_NOW)
        self.register_source(source_id="src-2", display_name="乙", payload=b"2", now=_NOW)
        with service.open() as connection, transaction(connection.raw):
            AssetRepository(connection.raw).add_asset(
                "asset-1", kind=AssetKind.KNOWLEDGE, created_at=_NOW
            )
            self._add_revision(connection.raw)
            connection.raw.execute(
                "INSERT INTO asset_revision_source "
                "(asset_id, revision, source_id, source_version) VALUES ('asset-1', 1, 'src-2', 1)"
            )
            count = connection.raw.execute(
                "SELECT count(*) FROM asset_revision_source WHERE asset_id='asset-1'"
            ).fetchone()[0]
        self.assertEqual(count, 2)

    def test_derived_source_lineage_is_stored(self) -> None:
        # 派生来源链：派生内容指向上游来源，避免把重复转述当作独立证据。
        service = self.service()
        self.register_source(source_id="src-1", display_name="原始", payload=b"raw", now=_NOW)
        with service.open() as connection, transaction(connection.raw):
            SourceRepository(connection.raw).add_source(
                SourceRecord(
                    source_id="src-2",
                    source_version=1,
                    content_fingerprint="0" * 64,
                    display_name="派生总结",
                    origin_uri=None,
                    sensitivity=Sensitivity.NORMAL,
                    imported_at=_NOW,
                    occurred_at=None,
                    occurred_at_known=False,
                    derived_from_source_id="src-1",
                    derived_from_source_version=1,
                )
            )
            stored = SourceRepository(connection.raw).get_source("src-2", 1)
        self.assertEqual(stored.derived_from_source_id, "src-1")
        self.assertEqual(stored.derived_from_source_version, 1)

    def test_branch_proposal_is_readable(self) -> None:
        service = self.service()
        self.register_source(source_id="src-1", display_name="合成", payload=b"x", now=_NOW)
        with service.open() as connection, transaction(connection.raw):
            assets = AssetRepository(connection.raw)
            assets.add_asset("asset-1", kind=AssetKind.KNOWLEDGE, created_at=_NOW)
            self._add_revision(connection.raw)
            assets.add_branch(
                "branch-1",
                asset_id="asset-1",
                base_revision=1,
                state=BranchState.OPEN,
                reason="疑似冲突",
                created_at=_NOW,
            )
            connection.raw.execute(
                "UPDATE branch SET proposed_statement=?, proposed_statement_type=? "
                "WHERE branch_id='branch-1'",
                ("修订后的陈述", "decision"),
            )
            statement, statement_type = assets.get_branch_proposal("branch-1")
        self.assertEqual(statement, "修订后的陈述")
        self.assertEqual(statement_type, "decision")


class SchemaConstraintTest(_DiskCase):
    """STRICT 与 CHECK 在真实数据库上确实拒绝非法数据。"""

    def setUp(self) -> None:
        super().setUp()
        self.service().initialize(now=_NOW)

    def _connection(self) -> sqlite3.Connection:
        return connect_database(self.paths.database_path)

    def test_strict_table_rejects_wrong_type(self) -> None:
        with self._connection() as connection:
            self.assertRaises(
                sqlite3.IntegrityError,
                connection.execute,
                "INSERT INTO source (source_id, source_version, content_fingerprint, "
                "display_name, sensitivity, imported_at, occurred_at_known) "
                "VALUES ('s', 'not-an-int', ?, 'n', 'normal', ?, 0)",
                ("0" * 64, _NOW),
            )

    def test_check_rejects_unknown_sensitivity(self) -> None:
        with self._connection() as connection:
            self.assertRaises(
                sqlite3.IntegrityError,
                connection.execute,
                "INSERT INTO source (source_id, source_version, content_fingerprint, "
                "display_name, sensitivity, imported_at, occurred_at_known) "
                "VALUES ('s', 1, ?, 'n', 'bogus', ?, 0)",
                ("0" * 64, _NOW),
            )

    def test_check_rejects_fingerprint_of_wrong_length(self) -> None:
        with self._connection() as connection:
            self.assertRaises(
                sqlite3.IntegrityError,
                connection.execute,
                "INSERT INTO source (source_id, source_version, content_fingerprint, "
                "display_name, sensitivity, imported_at, occurred_at_known) "
                "VALUES ('s', 1, 'short', 'n', 'normal', ?, 0)",
                (_NOW,),
            )

    def test_foreign_key_rejects_orphan_source_text(self) -> None:
        with self._connection() as connection:
            self.assertRaises(
                sqlite3.IntegrityError,
                connection.execute,
                "INSERT INTO source_text (source_id, source_version, locator, byte_size, "
                "encoding, stored_at) VALUES ('missing', 1, 'l', 1, 'utf-8', ?)",
                (_NOW,),
            )

    def test_foreign_key_rejects_orphan_revision_and_branch(self) -> None:
        with self._connection() as connection:
            self.assertRaises(
                sqlite3.IntegrityError,
                connection.execute,
                "INSERT INTO asset_revision (asset_id, revision, statement, published_state, "
                "verification_state, source_id, source_version, is_current, created_at) "
                "VALUES ('a', 1, 's', 'published', 'unverified', 'nosrc', 1, 1, ?)",
                (_NOW,),
            )
            self.assertRaises(
                sqlite3.IntegrityError,
                connection.execute,
                "INSERT INTO branch (branch_id, asset_id, base_revision, state, created_at) "
                "VALUES ('b', 'noasset', 1, 'open', ?)",
                (_NOW,),
            )

    def test_unique_key_rejects_duplicate_source_version(self) -> None:
        with self._connection() as connection:
            connection.execute(
                "INSERT INTO source (source_id, source_version, content_fingerprint, "
                "display_name, sensitivity, imported_at, occurred_at_known) "
                "VALUES ('s', 1, ?, 'n', 'normal', ?, 0)",
                ("0" * 64, _NOW),
            )
            self.assertRaises(
                sqlite3.IntegrityError,
                connection.execute,
                "INSERT INTO source (source_id, source_version, content_fingerprint, "
                "display_name, sensitivity, imported_at, occurred_at_known) "
                "VALUES ('s', 1, ?, 'n', 'normal', ?, 0)",
                ("0" * 64, _NOW),
            )


class SourceVersioningTest(_DiskCase):
    """同一源可追加多个版本——回归：初版 schema 误用 source_id 作主键。"""

    def setUp(self) -> None:
        super().setUp()
        self.service().initialize(now=_NOW)

    def test_same_source_accepts_multiple_versions(self) -> None:
        self.register_source(
            source_id="src-1", display_name="合成", payload="一".encode(), now=_NOW
        )
        second = self.register_source(
            source_id="src-1", display_name="合成", payload="二".encode(), now=_NOW
        )
        # 内容不同 = 不同请求，各自成为新版本（同键换正文会被判为异载荷冲突）。
        self.assertEqual(second.revision, 2)
        with self.service().open() as connection:
            self.assertEqual(SourceRepository(connection.raw).count_sources(), 2)

    def test_each_version_keeps_its_own_text(self) -> None:
        service = self.service()
        self.register_source(
            source_id="src-1", display_name="合成", payload="第一版".encode(), now=_NOW
        )
        self.register_source(
            source_id="src-1", display_name="合成", payload="第二版".encode(), now=_NOW
        )
        self.assertEqual(service.read_source_text("src-1", 1).decode(), "第一版")
        self.assertEqual(service.read_source_text("src-1", 2).decode(), "第二版")

    def test_identical_content_reuses_one_stored_file(self) -> None:
        service = self.service()
        self.register_source(
            source_id="src-a", display_name="合成", payload="相同正文".encode(), now=_NOW
        )
        self.register_source(
            source_id="src-b", display_name="合成", payload="相同正文".encode(), now=_NOW
        )
        # 内容相同 -> 同一存储文件；但来源身份仍各自独立（正文相同不等于同一经历）。
        fingerprint = compute_fingerprint("相同正文".encode())
        with service.open() as connection:
            locators = {
                str(row["locator"])
                for row in connection.raw.execute(
                    "SELECT locator FROM source_text ORDER BY source_id"
                )
            }
            self.assertEqual(SourceRepository(connection.raw).count_sources(), 2)
        self.assertEqual(len(locators), 1)
        self.assertEqual(service.text_store().path_for(fingerprint).name, fingerprint)

    def test_fingerprint_lookup_finds_each_source_independently(self) -> None:
        # 指纹只识别「内容相同」，不合并来源身份：两条记录都必须保留。
        service = self.service()
        self.register_source(
            source_id="src-a", display_name="合成", payload="同文".encode(), now=_NOW
        )
        self.register_source(
            source_id="src-b", display_name="合成", payload="同文".encode(), now=_NOW
        )
        fingerprint = compute_fingerprint("同文".encode())
        with service.open() as connection:
            found = SourceRepository(connection.raw).find_by_fingerprint(fingerprint)
        self.assertEqual(sorted(record.source_id for record in found), ["src-a", "src-b"])

    def test_fingerprint_lookup_returns_empty_for_unknown_content(self) -> None:
        service = self.service()
        self.register_source(source_id="src-a", display_name="合成", payload=b"x", now=_NOW)
        with service.open() as connection:
            found = SourceRepository(connection.raw).find_by_fingerprint("0" * 64)
        self.assertEqual(found, ())

    def test_source_registration_writes_audit_event(self) -> None:
        service = self.service()
        self.register_source(source_id="src-1", display_name="合成", payload=b"x", now=_NOW)
        with service.open() as connection:
            page = AuditRepository(connection.raw).read_history_page(
                subject_kind=SubjectKind.SOURCE, subject_id="src-1", limit=10
            )
        events = page.events
        self.assertEqual([event.action for event in events], ["source.register"])
        self.assertEqual(events[0].subject_version, 1)

    def test_registered_reference_is_resolvable(self) -> None:
        service = self.service()
        self.register_source(source_id="src-1", display_name="合成", payload=b"x", now=_NOW)
        self.assertEqual(service.unreadable_text_locators(), ())

    def test_missing_text_is_reported_not_hidden(self) -> None:
        service = self.service()
        self.register_source(source_id="src-1", display_name="合成", payload=b"x", now=_NOW)
        with service.open() as connection:
            locator = SourceRepository(connection.raw).get_source_text("src-1", 1).locator
        (service.text_store().root / locator).unlink()
        self.assertEqual(len(service.unreadable_text_locators()), 1)

    def test_uninitialized_data_dir_is_rejected(self) -> None:
        with temp_work_dir() as other:
            service = StorageService(StoragePaths(data_dir=other / "absent"))
            with self.assertRaises(InvalidInputError):
                service.open()

    def test_empty_source_id_is_rejected(self) -> None:
        with self.assertRaises(InvalidInputError):
            self.register_source(source_id="  ", display_name="x", payload=b"x")


class RevisionAndBranchTest(_DiskCase):
    def setUp(self) -> None:
        super().setUp()
        self.service().initialize(now=_NOW)
        self.register_source(source_id="src-1", display_name="合成", payload=b"x", now=_NOW)

    def _revision(
        self, revision: int, *, is_current: bool, base: int | None = None
    ) -> AssetRevisionRecord:
        return AssetRevisionRecord(
            asset_id="asset-1",
            revision=revision,
            statement=f"陈述 {revision}",
            scope=None,
            published_state=PublishedState.PUBLISHED,
            verification_state=VerificationState.UNVERIFIED,
            source_id="src-1",
            source_version=1,
            base_revision=base,
            is_current=is_current,
            created_at=_NOW,
        )

    def test_current_revision_is_unique_per_asset(self) -> None:
        with self.service().open() as connection, transaction(connection.raw):
            assets = AssetRepository(connection.raw)
            assets.add_asset("asset-1", kind=AssetKind.KNOWLEDGE, created_at=_NOW)
            assets.add_revision(self._revision(1, is_current=True))
            assets.add_revision(self._revision(2, is_current=True, base=1))
            current = connection.raw.execute(
                "SELECT count(*) FROM asset_revision WHERE asset_id='asset-1' AND is_current=1"
            ).fetchone()[0]
            self.assertEqual(current, 1)
            self.assertEqual(assets.get_current_revision("asset-1").revision, 2)
            self.assertEqual(assets.get_revision("asset-1", 1).is_current, False)

    def test_revision_keeps_published_and_verification_states_independent(self) -> None:
        with self.service().open() as connection, transaction(connection.raw):
            assets = AssetRepository(connection.raw)
            assets.add_asset("asset-1", kind=AssetKind.KNOWLEDGE, created_at=_NOW)
            assets.add_revision(
                AssetRevisionRecord(
                    asset_id="asset-1",
                    revision=1,
                    statement="未验证但已发布",
                    scope=None,
                    published_state=PublishedState.PUBLISHED,
                    verification_state=VerificationState.UNVERIFIED,
                    source_id="src-1",
                    source_version=1,
                    base_revision=None,
                    is_current=True,
                    created_at=_NOW,
                )
            )
            stored = assets.get_revision("asset-1", 1)
        self.assertEqual(stored.published_state, PublishedState.PUBLISHED)
        self.assertEqual(stored.verification_state, VerificationState.UNVERIFIED)

    def test_pending_review_revision_can_be_added(self) -> None:
        with self.service().open() as connection, transaction(connection.raw):
            assets = AssetRepository(connection.raw)
            assets.add_asset("asset-1", kind=AssetKind.KNOWLEDGE, created_at=_NOW)
            assets.add_revision(
                AssetRevisionRecord(
                    asset_id="asset-1",
                    revision=1,
                    statement="待审",
                    scope="项目 A",
                    published_state=PublishedState.PENDING_REVIEW,
                    verification_state=VerificationState.UNVERIFIED,
                    source_id="src-1",
                    source_version=1,
                    base_revision=None,
                    is_current=True,
                    created_at=_NOW,
                )
            )
            self.assertEqual(
                assets.get_revision("asset-1", 1).published_state,
                PublishedState.PENDING_REVIEW,
            )

    def test_branch_records_base_revision_and_state(self) -> None:
        with self.service().open() as connection, transaction(connection.raw):
            assets = AssetRepository(connection.raw)
            assets.add_asset("asset-1", kind=AssetKind.KNOWLEDGE, created_at=_NOW)
            assets.add_revision(self._revision(1, is_current=True))
            assets.add_branch(
                "branch-1",
                asset_id="asset-1",
                base_revision=1,
                state=BranchState.OPEN,
                reason="疑似冲突",
                created_at=_NOW,
            )
            asset_id, base, state, reason = assets.get_branch("branch-1")
        self.assertEqual((asset_id, base, state, reason), ("asset-1", 1, "open", "疑似冲突"))

    def test_branch_rejects_unknown_base_revision(self) -> None:
        with self.service().open() as connection, transaction(connection.raw):
            assets = AssetRepository(connection.raw)
            assets.add_asset("asset-1", kind=AssetKind.KNOWLEDGE, created_at=_NOW)
            with self.assertRaises(InvalidInputError):
                assets.add_branch(
                    "branch-x",
                    asset_id="asset-1",
                    base_revision=99,
                    state=BranchState.OPEN,
                    reason=None,
                    created_at=_NOW,
                )


class IdempotencyRecordTest(_DiskCase):
    def setUp(self) -> None:
        super().setUp()
        self.service().initialize(now=_NOW)

    def test_record_can_be_read_back(self) -> None:
        with self.service().open() as connection, transaction(connection.raw):
            audit = AuditRepository(connection.raw)
            audit.add_idempotency_record(
                IdempotencyRecord(
                    subject_id="user-1",
                    action="source.register",
                    scope="src-1",
                    request_fingerprint=compute_fingerprint(b"request"),
                    result_reference="src-1:v1",
                    recorded_at=_NOW,
                )
            )
            stored = audit.get_idempotency_record(
                subject_id="user-1", action="source.register", scope="src-1"
            )
        self.assertIsNotNone(stored)
        assert stored is not None  # 供类型检查器收窄；不是业务校验
        self.assertEqual(stored.result_reference, "src-1:v1")

    def test_missing_record_returns_none(self) -> None:
        with self.service().open() as connection:
            self.assertIsNone(
                AuditRepository(connection.raw).get_idempotency_record(
                    subject_id="nobody", action="none", scope="none"
                )
            )

    def test_duplicate_key_is_rejected(self) -> None:
        record = IdempotencyRecord(
            subject_id="user-1",
            action="a",
            scope="s",
            request_fingerprint=compute_fingerprint(b"r"),
            result_reference="ref",
            recorded_at=_NOW,
        )
        with self.service().open() as connection, transaction(connection.raw):
            AuditRepository(connection.raw).add_idempotency_record(record)
        with self.service().open() as connection, transaction(connection.raw):
            with self.assertRaises(InvalidInputError):
                AuditRepository(connection.raw).add_idempotency_record(record)


class TextStoreTest(_DiskCase):
    def setUp(self) -> None:
        super().setUp()
        self.store = TextStore(self.work_dir / "text-root")

    def test_store_and_read_roundtrip_utf8(self) -> None:
        payload = "中文内容 with ascii".encode()
        stored = self.store.store_bytes(payload)
        self.assertEqual(self.store.read_bytes(stored.locator), payload)

    def test_fingerprint_matches_content(self) -> None:
        payload = b"payload"
        stored = self.store.store_bytes(payload)
        self.assertEqual(stored.content_fingerprint, compute_fingerprint(payload))

    def test_mismatched_fingerprint_is_rejected(self) -> None:
        with self.assertRaises(InvalidInputError):
            self.store.store_bytes(b"abc", content_fingerprint="0" * 64)

    def test_identical_content_reuses_same_path(self) -> None:
        first = self.store.store_bytes(b"same")
        second = self.store.store_bytes(b"same")
        self.assertEqual(first.locator, second.locator)

    def test_corrupted_same_size_file_is_not_silently_reused(self) -> None:
        # 回归：复用判定原先只比字节数，会把同尺寸但内容不同的损坏文件当成命中，
        # 使 store_bytes 返回一个指向错误内容的 locator 却报告成功。
        payload = b"A" * 16
        stored = self.store.store_bytes(payload)
        target = self.store.path_for(stored.content_fingerprint)
        target.write_bytes(b"B" * 16)  # 同长度、不同内容
        with self.assertRaises(StorageFailedError):
            self.store.store_bytes(payload)

    def test_reuse_verifies_content_before_returning(self) -> None:
        # 内容一致时仍应正常复用。
        payload = b"consistent"
        first = self.store.store_bytes(payload)
        second = self.store.store_bytes(payload)
        self.assertEqual(first.locator, second.locator)
        self.assertEqual(self.store.read_bytes(second.locator), payload)

    def test_locator_escape_is_rejected(self) -> None:
        for locator in ("../outside.txt", "text/../../outside.txt"):
            with self.assertRaises(InvalidInputError):
                self.store.read_bytes(locator)

    def test_missing_locator_reports_storage_failure(self) -> None:
        with self.assertRaises(StorageFailedError):
            self.store.read_bytes("text/ab/" + "0" * 64)

    def test_oversized_payload_is_rejected(self) -> None:
        from experience_core.adapters.files.text_store import MAX_TEXT_BYTES

        with self.assertRaises(InvalidInputError):
            self.store.store_bytes(b"x" * (MAX_TEXT_BYTES + 1))

    def test_no_staging_leftovers_after_success(self) -> None:
        self.store.store_bytes(b"payload")
        staging = self.store.root / "_staging"
        leftovers = list(staging.glob("*.part")) if staging.exists() else []
        self.assertEqual(leftovers, [])

    def test_genuine_publish_failure_cleans_staging_and_raises(self) -> None:
        # 重试逻辑不得把真实失败吞掉，也不得在授权目录内留下无主残留。
        staging = self.store.root / "_staging"
        staging.mkdir(parents=True, exist_ok=True)
        temporary = staging / "probe.part"
        temporary.write_bytes(b"payload")
        # 目标是目录：os.replace 必然失败，且不存在「内容已就绪」的成功条件。
        target_directory = self.work_dir / "target-directory"
        target_directory.mkdir()
        with self.assertRaises(OSError):
            _publish_staged(temporary, target_directory, b"payload")
        self.assertFalse(temporary.exists(), "真实失败后仍残留暂存文件")

    def test_identical_content_already_present_is_treated_as_success(self) -> None:
        # 并发写者已放好同一内容时，本次替换失败等价于成功（内容寻址语义）。
        staging = self.store.root / "_staging"
        staging.mkdir(parents=True, exist_ok=True)
        temporary = staging / "probe2.part"
        temporary.write_bytes(b"payload")
        target = self.work_dir / "already-there"
        target.write_bytes(b"payload")
        with mock.patch("os.replace", side_effect=PermissionError(13, "simulated")):
            _publish_staged(temporary, target, b"payload")
        self.assertFalse(temporary.exists(), "成功路径未清理暂存文件")
        self.assertEqual(target.read_bytes(), b"payload")

    def test_concurrent_writers_publish_one_file_without_leftovers(self) -> None:
        # 回归：多个线程同时把**同一内容**发布到同一内容地址时，Windows 上
        # os.replace 会间歇性报 PermissionError（目标句柄被短暂持有），
        # 导致并发的同内容写入随机失败。内容寻址下这等价于同一次写入，
        # 因此必须容忍并发，而不是把合法写入报成存储故障。
        payload = "并发相同内容".encode()
        errors: list[BaseException] = []
        stored: list[StoredText] = []
        lock = threading.Lock()
        barrier = threading.Barrier(8)

        def _worker() -> None:
            barrier.wait()
            try:
                result = self.store.store_bytes(payload)
                with lock:
                    stored.append(result)
            except BaseException as exc:  # 记录后在主线程断言
                with lock:
                    errors.append(exc)

        threads = [threading.Thread(target=_worker) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
            self.assertFalse(thread.is_alive(), "并发写入未在超时内结束")

        self.assertEqual(errors, [])
        self.assertEqual(len(stored), 8)
        # 全部指向同一内容地址；磁盘上只有一个文件，且没有暂存残留。
        self.assertEqual(len({item.locator for item in stored}), 1)
        text_files = [path for path in (self.store.root / "text").rglob("*") if path.is_file()]
        self.assertEqual(len(text_files), 1)
        self.assertEqual(text_files[0].read_bytes(), payload)
        staging = self.store.root / "_staging"
        leftovers = list(staging.glob("*.part")) if staging.exists() else []
        self.assertEqual(leftovers, [])

    def test_path_containment_is_stable_across_path_forms(self) -> None:
        # 回归：Windows 上 resolve() 会间歇返回扩展长度形式 ``\\?\C:\...``，
        # 与普通形式比较时 is_relative_to 恒为假，导致合法路径被判为越界。
        # 该问题只在并发创建子目录时暴露，因此这里直接对比两种形式。
        root = self.store.root
        inside = root / "text" / "ab" / ("a" * 64)
        self.assertTrue(_is_within(root, inside))
        self.assertTrue(_is_within(root, root))
        self.assertFalse(_is_within(root, root.parent / "outside"))
        prefixed = Path("\\\\?\\" + str(inside))
        self.assertTrue(_is_within(root, prefixed))
        unc = Path("\\\\?\\UNC\\server\\share\\x")
        # 占位 UNC 只用于比较不同根，不进行真实网络访问。
        with mock.patch("experience_core.paths.os.path.realpath", side_effect=lambda value: value):
            self.assertFalse(_is_within(root, unc))

    def test_locator_derivation_is_stable_across_path_forms(self) -> None:
        # 回归：推导定位原先用 target.relative_to(root.resolve())，两种路径形式
        # 不一致时会抛原始 ValueError，以未分类异常逃出唯一写入路径。
        root = self.store.root
        root.mkdir(parents=True, exist_ok=True)
        target = root / "text" / "ab" / ("a" * 64)
        target.parent.mkdir(parents=True, exist_ok=True)
        expected = "text\\ab\\" + "a" * 64
        for label, base, tip in (
            ("both plain", root, target),
            ("extended root", Path("\\\\?\\" + str(root)), target),
            ("extended target", root, Path("\\\\?\\" + str(target))),
            ("both extended", Path("\\\\?\\" + str(root)), Path("\\\\?\\" + str(target))),
        ):
            with self.subTest(label=label):
                self.assertEqual(_locator_for(base, tip), expected)

    def test_locator_derivation_rejects_outside_and_root(self) -> None:
        root = self.store.root
        with self.assertRaises(StorageFailedError):
            _locator_for(root, root)
        with self.assertRaises(StorageFailedError):
            _locator_for(root, self.work_dir / "outside" / "x")

    def test_store_bytes_never_raises_uncategorized_errors(self) -> None:
        # 回归：store_bytes 曾在并发下抛原始 ValueError（未分类异常逃出入口）。
        errors: list[BaseException] = []
        lock = threading.Lock()
        barrier = threading.Barrier(6)

        def _worker(index: int) -> None:
            barrier.wait()
            try:
                self.store.store_bytes(f"payload-{index}".encode())
            except BaseException as exc:
                with lock:
                    errors.append(exc)

        threads = [threading.Thread(target=_worker, args=(index,)) for index in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
            self.assertFalse(thread.is_alive(), "并发写入未在超时内结束")
        # 任何异常都必须是项目自己的分类错误，不能是 ValueError/OSError 之类。
        for error in errors:
            self.assertIsInstance(error, ExperienceCoreError, f"未分类异常逃出: {error!r}")

    def test_staging_junction_cannot_write_outside_authorized_root(self) -> None:
        # 回归：_staging 若是指向外部目录的目录联接（junction），原文会实际写到
        # 授权目录之外。仅比较字面路径发现不了，必须用解析后的路径做包含校验。
        outside = self.work_dir / "OUTSIDE-JUNCTION-TARGET"
        outside.mkdir(parents=True, exist_ok=True)
        self.store.root.mkdir(parents=True, exist_ok=True)
        junction = self.store.root / "_staging"
        if junction.exists():
            shutil.rmtree(junction, ignore_errors=True)
        created = _make_directory_junction(junction, outside)
        if not created:
            self.skipTest("当前环境无法创建目录联接，跳过该平台相关用例")

        with self.assertRaises((InvalidInputError, StorageFailedError)):
            self.store.store_bytes(b"escaped-payload")
        # 授权目录外不得留下任何文件。
        leaked = [path for path in outside.rglob("*") if path.is_file()]
        self.assertEqual(leaked, [], f"写入越界到授权目录外：{leaked}")


class RestartPersistenceTest(_DiskCase):
    """关闭连接后重开：数据、schema 与引用都保持。"""

    def test_state_survives_reopen(self) -> None:
        service = self.service()
        service.initialize(now=_NOW)
        self.register_source(
            source_id="src-1", display_name="合成", payload="持久化".encode(), now=_NOW
        )

        # 重新构造服务与连接，模拟进程重启。
        reopened = StorageService(self.paths)
        self.assertEqual(reopened.read_source_text("src-1", 1).decode(), "持久化")
        with reopened.open() as connection:
            self.assertEqual(
                schema.read_schema_version(connection.raw), schema.LATEST_SCHEMA_VERSION
            )
            self.assertEqual(SourceRepository(connection.raw).count_sources(), 1)
            self.assertEqual(AuditRepository(connection.raw).count_events(), 1)
            self.assertEqual(connection.raw.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertEqual(reopened.unreadable_text_locators(), ())

    def test_database_file_can_be_copied_and_reopened(self) -> None:
        # 一致性读取的最简形式：文件级复制后仍可打开并读到同样数据。
        service = self.service()
        service.initialize(now=_NOW)
        self.register_source(source_id="src-1", display_name="合成", payload=b"copy me", now=_NOW)
        with service.open() as connection:
            connection.raw.execute("PRAGMA wal_checkpoint(FULL)")
        copy_dir = self.work_dir / "copy"
        copy_dir.mkdir()
        target = copy_dir / self.paths.database_path.name
        shutil.copy2(self.paths.database_path, target)
        with connect_database(target) as connection:
            self.assertEqual(SourceRepository(connection).count_sources(), 1)

    def test_sources_are_readable_through_repository_after_reopen(self) -> None:
        service = self.service()
        service.initialize(now=_NOW)
        self.register_source(
            source_id="src-1",
            display_name="合成示例",
            payload=b"x",
            sensitivity=Sensitivity.RESTRICTED,
            origin_uri="synthetic://example",
            occurred_at="2026-01-01T00:00:00+00:00",
            now=_NOW,
        )
        with StorageService(self.paths).open() as connection:
            record = SourceRepository(connection.raw).get_source("src-1", 1)
        self.assertEqual(record.display_name, "合成示例")
        self.assertEqual(record.sensitivity, Sensitivity.RESTRICTED)
        self.assertEqual(record.origin_uri, "synthetic://example")
        self.assertTrue(record.occurred_at_known)
        self.assertEqual(record.content_fingerprint, compute_fingerprint(b"x"))

    def test_source_with_unknown_occurred_at_keeps_it_unknown(self) -> None:
        service = self.service()
        service.initialize(now=_NOW)
        self.register_source(source_id="src-1", display_name="合成", payload=b"x", now=_NOW)
        with service.open() as connection:
            record = SourceRepository(connection.raw).get_source("src-1", 1)
        # 未知时间保持未知，不折算成某个默认时刻。
        self.assertIsNone(record.occurred_at)
        self.assertFalse(record.occurred_at_known)

    def test_transaction_rollback_leaves_no_partial_write(self) -> None:
        service = self.service()
        service.initialize(now=_NOW)
        with self.assertRaises(RuntimeError):
            with service.open() as connection, transaction(connection.raw):
                SourceRepository(connection.raw).add_source(
                    SourceRecord(
                        source_id="src-x",
                        source_version=1,
                        content_fingerprint="0" * 64,
                        display_name="回滚样例",
                        origin_uri=None,
                        sensitivity=Sensitivity.NORMAL,
                        imported_at=_NOW,
                        occurred_at=None,
                        occurred_at_known=False,
                    )
                )
                raise RuntimeError("simulated failure")
        with service.open() as connection:
            self.assertEqual(SourceRepository(connection.raw).count_sources(), 0)
            self.assertEqual(AuditRepository(connection.raw).count_events(), 0)

    def test_interrupted_registration_leaves_no_dangling_reference(self) -> None:
        # 真实故障注入：让 register_source 内部的审计写入失败，验证整条组合路径
        # 回滚且不留下悬空正式引用（原先的用例只手动调用 store_bytes，未覆盖该路径）。
        service = self.service()
        service.initialize(now=_NOW)
        with mock.patch.object(
            AuditRepository, "add_event", side_effect=RuntimeError("simulated audit failure")
        ):
            with self.assertRaises(RuntimeError):
                self.register_source(
                    source_id="src-1", display_name="合成", payload=b"payload", now=_NOW
                )
        # 事务整体回滚：源与事件都没有落库。
        with service.open() as connection:
            self.assertEqual(SourceRepository(connection.raw).count_sources(), 0)
            self.assertEqual(AuditRepository(connection.raw).count_events(), 0)
        # 没有正式引用指向原文，因此不存在悬空引用。
        self.assertEqual(service.unreadable_text_locators(), ())

    def test_failed_registration_leaves_only_unreferenced_orphan_file(self) -> None:
        # 原文已落盘但事务失败：留下的只是未被引用的文件，可被后续同内容导入复用。
        service = self.service()
        service.initialize(now=_NOW)
        with mock.patch.object(AuditRepository, "add_event", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self.register_source(
                    source_id="src-1", display_name="合成", payload=b"orphan", now=_NOW
                )
        store = service.text_store()
        fingerprint = compute_fingerprint(b"orphan")
        # 原文确实已在磁盘上（内容寻址路径已存在）。
        self.assertTrue(
            store.exists(store.path_for(fingerprint).relative_to(store.root).as_posix())
        )
        # 重新登记同一内容：复用已落盘文件并成功建立正式引用。
        registered = self.register_source(
            source_id="src-1", display_name="合成", payload=b"orphan", now=_NOW
        )
        self.assertEqual(registered.revision, 1)
        with service.open() as connection:
            record = SourceRepository(connection.raw).get_source("src-1", 1)
        self.assertEqual(record.content_fingerprint, fingerprint)
        self.assertEqual(service.read_source_text("src-1", 1), b"orphan")
        self.assertEqual(service.unreadable_text_locators(), ())

    def test_manual_orphan_text_is_reported_as_no_dangling_reference(self) -> None:
        # 直接落盘而不写引用：数据库里没有引用，因此不构成悬空正式引用。
        service = self.service()
        service.initialize(now=_NOW)
        store = service.text_store()
        stored = store.store_bytes(b"orphan-payload")
        self.assertTrue(store.exists(stored.locator))
        with service.open() as connection:
            self.assertEqual(SourceRepository(connection.raw).count_sources(), 0)
        self.assertEqual(service.unreadable_text_locators(), ())


if __name__ == "__main__":
    unittest.main()
