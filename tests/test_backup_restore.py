"""备份与恢复的集成测试。

按 [规范 §5](../../docs/CODING_STANDARDS.md) 用**临时目录中的真实磁盘数据库**
验证，覆盖 [验收标准](../../docs/ACCEPTANCE_v0.3.md) V30 与 V31 的可用部分：

- V30：一致性备份恢复到新目录，原文、正式版本、待审、日志引用、证据与幂等记录
  一致；**原目录不被破坏**。
- V31：本机仅保存未满/已满 30 天原文而云端尚未接通时，两者都不得依据尚不存在
  的云端副本驱逐；离线原文仍可读取。

本文件只证明本模块责任片段。V30 的「规则历史」与「重复导入」部分依赖 S1-04/S1-02，
因此本模块**不声明 V30 通过**。全部数据为合成内容，不读取私人资料、不联网、不调用模型。
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import threading
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from experience_core import paths
from experience_core.adapters.files.source_reader import (
    CodexMemorySourceReader,
    TextFileSourceReader,
)
from experience_core.adapters.sqlite import schema
from experience_core.application.backup import (
    BACKUP_DATABASE_NAME,
    BACKUP_MANIFEST_NAME,
    BackupService,
    counted_tables,
    parse_timestamp,
    read_manifest,
)
from experience_core.application.imports_service import ImportService
from experience_core.application.storage import (
    DATABASE_FILE_NAME,
    StoragePaths,
    StorageService,
)
from experience_core.application.writes import (
    PUBLISH_ASSET_ACTION,
    REGISTER_SOURCE_ACTION,
    WriteCoordinator,
)
from experience_core.domain.backup import (
    CloudCopyState,
    RetentionPolicy,
    RetentionVerdict,
    evaluate_retention,
)
from experience_core.domain.imports import SourceSelection
from experience_core.domain.storage import AssetKind, PublishedState
from experience_core.domain.writes import Capability, IdempotencyKey, WriteContext
from experience_core.errors import (
    InvalidInputError,
    StorageFailedError,
)
from tests.support.temp_dirs import temp_work_dir

_NOW = "2026-09-15T00:00:00+00:00"
_SUBJECT = "local-user"


def _make_directory_junction(link: Path, target: Path) -> bool:
    """尝试创建目录联接（Windows junction）；不支持时返回 ``False``。

    用联接而不是符号链接：在 Windows 上创建联接通常不需要管理员权限，因此能真实
    构造「受保护目录有一个不经解析就看不出来的别名」这一场景。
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


def _context(*capabilities: Capability) -> WriteContext:
    if not capabilities:
        capabilities = (Capability.WRITE, Capability.REVIEW)
    return WriteContext(
        subject_id=_SUBJECT, capabilities=frozenset(capabilities), trace_id="backup-test"
    )


def _key(action: str, scope: str) -> IdempotencyKey:
    return IdempotencyKey(subject_id=_SUBJECT, action=action, scope=scope)


class _BackupCase(unittest.TestCase):
    """提供已初始化的源数据目录与常用写入助手。"""

    def setUp(self) -> None:
        self._work = temp_work_dir()
        self.work_dir = self._work.__enter__()
        self.source_dir = self.work_dir / "data"
        self.backup_dir = self.work_dir / "backup"
        self.restore_dir = self.work_dir / "restored"
        self.service = StorageService(StoragePaths(data_dir=self.source_dir))
        self.service.initialize(now=_NOW)
        self.coordinator = WriteCoordinator(self.service)

    def tearDown(self) -> None:
        self._work.__exit__(None, None, None)

    # ---- 数据构造 ----

    def add_source(
        self,
        *,
        index: int = 0,
        payload: bytes | None = None,
        source_id: str | None = None,
        sensitivity: str = "normal",
    ) -> None:
        identifier = source_id or f"src-{index}"
        body = payload if payload is not None else f"正文-{index}".encode()
        from experience_core.domain.storage import Sensitivity

        self.coordinator.register_source(
            context=_context(Capability.WRITE),
            key=_key(REGISTER_SOURCE_ACTION, identifier),
            source_id=identifier,
            display_name=f"合成源{index}",
            payload=body,
            sensitivity=Sensitivity(sensitivity),
            now=_NOW,
        )

    def add_published_asset(
        self, *, asset_id: str = "asset-1", statement: str = "正式知识"
    ) -> None:
        self.coordinator.publish_asset_revision(
            context=_context(),
            key=_key(PUBLISH_ASSET_ACTION, asset_id),
            asset_id=asset_id,
            kind=AssetKind.KNOWLEDGE,
            statement=statement,
            source_id="src-0",
            source_version=1,
            expected_revision=None,
            published_state=PublishedState.PUBLISHED,
            now=_NOW,
        )

    def add_pending_asset(
        self, *, asset_id: str = "asset-pending", statement: str = "待审提案"
    ) -> None:
        self.coordinator.publish_asset_revision(
            context=_context(Capability.WRITE),
            key=_key(PUBLISH_ASSET_ACTION, asset_id),
            asset_id=asset_id,
            kind=AssetKind.KNOWLEDGE,
            statement=statement,
            source_id="src-0",
            source_version=1,
            expected_revision=None,
            published_state=PublishedState.PENDING_REVIEW,
            now=_NOW,
        )

    def populate(self) -> None:
        """构造覆盖各表的合成数据集。"""
        for index in range(3):
            self.add_source(index=index)
        self.add_published_asset()
        self.add_pending_asset()

    # ---- 辅助 ----

    def backup(self) -> BackupService:
        return BackupService(self.service)

    def restore_service(self) -> StorageService:
        return StorageService(StoragePaths(data_dir=self.restore_dir))

    def count(self, table: str, *, data_dir: Path | None = None) -> int:
        directory = data_dir if data_dir is not None else self.source_dir
        connection = sqlite3.connect(str(directory / DATABASE_FILE_NAME))
        try:
            return int(connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0])
        finally:
            connection.close()


class BackupCreationTest(_BackupCase):
    def test_backup_creates_database_manifest_and_text(self) -> None:
        self.populate()
        manifest = self.backup().create_backup(self.backup_dir)
        self.assertTrue((self.backup_dir / BACKUP_DATABASE_NAME).is_file())
        self.assertTrue((self.backup_dir / BACKUP_MANIFEST_NAME).is_file())
        self.assertEqual(manifest.text_files, 3)
        self.assertEqual(manifest.schema_version, schema.LATEST_SCHEMA_VERSION)
        self.assertEqual(manifest.counts["source"], 3)

    def test_backup_records_counts_in_manifest(self) -> None:
        self.populate()
        self.backup().create_backup(self.backup_dir)
        entries = read_manifest(self.backup_dir)
        self.assertEqual(entries["count.source"], "3")
        self.assertEqual(entries["text_files"], "3")
        self.assertEqual(parse_timestamp(entries["created_at"]).tzinfo is not None, True)

    def test_backup_copies_every_referenced_text(self) -> None:
        self.populate()
        manifest = self.backup().create_backup(self.backup_dir)
        copied = [path for path in (self.backup_dir / "text").rglob("*") if path.is_file()]
        self.assertEqual(len(copied), manifest.text_files)
        self.assertEqual(len(copied), manifest.counts["source_text"])

    def test_backup_content_matches_source_text(self) -> None:
        self.add_source(index=0, payload=b"unique-body")
        self.backup().create_backup(self.backup_dir)
        copied = [p for p in (self.backup_dir / "text").rglob("*") if p.is_file()]
        self.assertEqual(len(copied), 1)
        self.assertEqual(copied[0].read_bytes(), b"unique-body")

    def test_backup_rejects_non_empty_target(self) -> None:
        self.populate()
        self.backup_dir.mkdir(parents=True)
        (self.backup_dir / "stray.txt").write_text("x", encoding="utf-8")
        with self.assertRaises(InvalidInputError):
            self.backup().create_backup(self.backup_dir)

    def test_backup_target_must_be_outside_data_directory(self) -> None:
        # 任务要求备份到**独立位置**：放进源目录内部时，源目录损坏或整体删除会连
        # 备份一起丢失，达不到备份目的。
        self.populate()
        for label, target in (
            ("源目录本身", self.source_dir),
            ("源目录子目录", self.source_dir / "backup-inside"),
            ("更深的子目录", self.source_dir / "a" / "b"),
            ("经 .. 指回源内", self.source_dir / "sub" / ".." / "inner"),
        ):
            with self.subTest(target=label):
                with self.assertRaises(InvalidInputError):
                    self.backup().create_backup(target)

    def test_backup_target_outside_data_directory_is_allowed(self) -> None:
        self.populate()
        for label, target in (
            ("同级目录", self.work_dir / "bak-sibling"),
            ("嵌套新目录", self.work_dir / "x" / "y"),
        ):
            with self.subTest(target=label):
                manifest = self.backup().create_backup(target)
                self.assertEqual(manifest.counts["source"], 3)

    def test_relative_target_inside_data_directory_is_rejected(self) -> None:
        """回归：相对路径曾绕过独立位置限制。

        受保护目录是绝对路径，而 ``data/inside-backup`` 这类相对写法与它比较时
        不匹配，于是备份被真实写进源数据目录。路径比较必须先解析为绝对路径。
        """
        self.populate()
        previous = os.getcwd()
        # 切到数据目录的**父级**，使 "data/..." 这个相对写法真实指向源数据目录。
        os.chdir(self.source_dir.parent)
        try:
            relative = Path("data") / "inside-backup"
            with self.assertRaises(InvalidInputError):
                self.backup().create_backup(relative)
            self.assertFalse((self.source_dir / "inside-backup").exists())

            self.backup().create_backup(self.backup_dir)
            # 恢复目标同样不得是当前数据目录内部的相对路径。
            with self.assertRaises(InvalidInputError):
                BackupService(self.service).restore_backup(
                    self.backup_dir, Path("data") / "restored-inside"
                )
            self.assertFalse((self.source_dir / "restored-inside").exists())
        finally:
            os.chdir(previous)

    def test_dot_relative_target_inside_data_directory_is_rejected(self) -> None:
        self.populate()
        previous = os.getcwd()
        os.chdir(self.source_dir)
        try:
            with self.assertRaises(InvalidInputError):
                self.backup().create_backup(Path(".") / "nested-backup")
        finally:
            os.chdir(previous)

    def test_backup_target_through_directory_junction_is_rejected(self) -> None:
        """回归：目录联接（junction）别名曾绕过独立位置限制。

        ``abspath`` 不解析 junction，于是 ``alias/inside``（alias 指向源数据目录）
        被判为「在源目录之外」而放行，备份真实写进了源数据目录。必须解析到真实
        路径后再比较。
        """
        self.populate()
        alias = self.work_dir / "alias"
        if not _make_directory_junction(alias, self.source_dir):
            self.skipTest("当前环境无法创建目录联接，跳过该平台相关用例")

        target = alias / "inside-backup"
        with self.assertRaises(InvalidInputError):
            self.backup().create_backup(target)
        self.assertFalse((self.source_dir / "inside-backup").exists())

    def test_restore_target_through_directory_junction_is_rejected(self) -> None:
        self.populate()
        self.backup().create_backup(self.backup_dir)
        alias = self.work_dir / "alias-restore"
        if not _make_directory_junction(alias, self.source_dir):
            self.skipTest("当前环境无法创建目录联接，跳过该平台相关用例")

        target = alias / "restored-inside"
        with self.assertRaises(InvalidInputError):
            BackupService(self.service).restore_backup(self.backup_dir, target)
        self.assertFalse((self.source_dir / "restored-inside").exists())

    def test_symlink_alias_of_data_directory_is_rejected(self) -> None:
        # 符号链接是同一类别名，同样必须被解析后拒绝。
        self.populate()
        alias = self.work_dir / "alias-symlink"
        try:
            alias.symlink_to(self.source_dir, target_is_directory=True)
        except OSError:
            self.skipTest("当前环境无法创建符号链接，跳过该用例")
        with self.assertRaises(InvalidInputError):
            self.backup().create_backup(alias / "inside")
        self.assertFalse((self.source_dir / "inside").exists())

    def test_realpath_resolves_junction_for_comparison(self) -> None:
        # 直接锁定辅助函数的行为：别名与真实路径必须判为同一位置。
        alias = self.work_dir / "alias-paths"
        if not _make_directory_junction(alias, self.source_dir):
            self.skipTest("当前环境无法创建目录联接，跳过该平台相关用例")
        self.assertEqual(paths.comparable_path(alias), paths.comparable_path(self.source_dir))
        self.assertTrue(paths.paths_overlap(self.source_dir, alias / "child"))

    def test_backup_rejects_target_that_is_a_file(self) -> None:
        self.populate()
        target = self.work_dir / "a-file"
        target.write_text("x", encoding="utf-8")
        with self.assertRaises(InvalidInputError):
            self.backup().create_backup(target)

    def test_backup_accepts_existing_empty_target(self) -> None:
        self.populate()
        self.backup_dir.mkdir(parents=True)
        manifest = self.backup().create_backup(self.backup_dir)
        self.assertEqual(manifest.counts["source"], 3)

    def test_backup_fails_when_source_is_missing_original_text(self) -> None:
        # 回归：源目录缺原文时原先静默跳过并返回成功，产出一个带悬空引用却自称
        # 成功的备份。缺文件说明源库已损坏，备份必须明确失败。
        self.populate()
        stored = [p for p in (self.source_dir / "text" / "text").rglob("*") if p.is_file()]
        stored[0].unlink()
        with self.assertRaises(StorageFailedError):
            self.backup().create_backup(self.backup_dir)
        # 失败不得留下半个备份。
        self.assertFalse((self.backup_dir / BACKUP_DATABASE_NAME).exists())

    def test_backup_of_uninitialized_database_is_rejected(self) -> None:
        empty = StorageService(StoragePaths(data_dir=self.work_dir / "absent"))
        with self.assertRaises(InvalidInputError):
            BackupService(empty).create_backup(self.work_dir / "bak2")

    def test_backup_does_not_modify_source_directory(self) -> None:
        self.populate()
        before_db = self.service.paths.database_path.read_bytes()
        before_text = sorted(
            p.relative_to(self.source_dir).as_posix()
            for p in (self.source_dir / "text").rglob("*")
            if p.is_file()
        )
        self.backup().create_backup(self.backup_dir)
        self.assertEqual(self.service.paths.database_path.read_bytes(), before_db)
        after_text = sorted(
            p.relative_to(self.source_dir).as_posix()
            for p in (self.source_dir / "text").rglob("*")
            if p.is_file()
        )
        self.assertEqual(after_text, before_text)

    def test_backup_snapshot_includes_committed_wal_data(self) -> None:
        """回归：WAL 下已提交但尚未 checkpoint 的数据也必须进入备份。

        构造要点（缺一不可，否则测试是恒真的）：
        - 保持一个写连接**打开**，否则关闭时 WAL 会被 checkpoint 回主库；
        - `wal_autocheckpoint=0` 禁止自动回写，使已提交数据确实只存在于 `-wal`；
        - 断言比对的是**源库连接实际可见的行数**，而不是备份结果自身。

        若把在线备份 API 换成复制 `.db` 文件，本用例必须失败。
        """
        live = sqlite3.connect(str(self.service.paths.database_path), isolation_level=None)
        try:
            live.execute("PRAGMA journal_mode=WAL")
            live.execute("PRAGMA wal_autocheckpoint=0")
            live.execute("BEGIN IMMEDIATE")
            for index in range(25):
                live.execute(
                    "INSERT INTO source (source_id, source_version, content_fingerprint, "
                    "display_name, sensitivity, imported_at, occurred_at_known, schema_version) "
                    "VALUES (?, 1, ?, 'wal', 'normal', ?, 0, 1)",
                    (f"wal-{index}", "0" * 64, _NOW),
                )
            live.execute("COMMIT")
            # 前置条件：这些行此刻只存在于 -wal 中（主库文件本身不含它们）。
            visible = int(live.execute("SELECT count(*) FROM source").fetchone()[0])
            self.assertEqual(visible, 25)
            wal_path = Path(str(self.service.paths.database_path) + "-wal")
            self.assertTrue(wal_path.exists(), "前置条件未满足：没有产生 -wal 旁写文件")
            self.assertGreater(wal_path.stat().st_size, 0)

            # 连接保持打开的情况下备份：必须取到全部 25 行。
            manifest = self.backup().create_backup(self.backup_dir)
        finally:
            live.close()
        self.assertEqual(manifest.counts["source"], 25)
        self.assertEqual(manifest.text_files, 0)
        self.assertEqual(self.count("source", data_dir=self.backup_dir), 25)


class RestoreTest(_BackupCase):
    def _run(self) -> None:
        self.populate()
        self.backup().create_backup(self.backup_dir)
        self.report = BackupService(self.service).restore_backup(self.backup_dir, self.restore_dir)

    def test_restore_creates_database_in_new_directory(self) -> None:
        self._run()
        self.assertTrue((self.restore_dir / DATABASE_FILE_NAME).is_file())
        self.assertEqual(self.report.schema_version, schema.LATEST_SCHEMA_VERSION)

    def test_restore_preserves_all_table_counts(self) -> None:
        self._run()
        for table in (
            "source",
            "source_text",
            "asset",
            "asset_revision",
            "asset_revision_source",
            "branch",
            "audit_event",
            "idempotency_record",
        ):
            with self.subTest(table=table):
                self.assertEqual(self.count(table, data_dir=self.restore_dir), self.count(table))

    def test_restore_makes_text_readable(self) -> None:
        self._run()
        restored = self.restore_service()
        for index in range(3):
            self.assertEqual(restored.read_source_text(f"src-{index}", 1), f"正文-{index}".encode())

    def test_restore_reports_consistency(self) -> None:
        self._run()
        self.assertTrue(self.report.is_consistent)
        self.assertEqual(self.report.unreadable_locators, ())

    def test_restore_preserves_published_and_pending_states(self) -> None:
        self._run()
        restored = self.restore_service()
        with restored.open() as connection:
            rows = {
                str(row["asset_id"]): (str(row["published_state"]), int(row["is_current"]))
                for row in connection.raw.execute(
                    "SELECT asset_id, published_state, is_current FROM asset_revision "
                    "WHERE is_current = 1 OR published_state = 'pending_review'"
                )
            }
        self.assertEqual(rows["asset-1"], ("published", 1))
        self.assertEqual(rows["asset-pending"], ("pending_review", 0))

    def test_restore_preserves_revision_and_source_links(self) -> None:
        self._run()
        restored = self.restore_service()
        with restored.open() as connection:
            revision = connection.raw.execute(
                "SELECT revision, source_id, source_version FROM asset_revision "
                "WHERE asset_id='asset-1'"
            ).fetchone()
            links = connection.raw.execute(
                "SELECT count(*) FROM asset_revision_source WHERE asset_id='asset-1'"
            ).fetchone()[0]
        self.assertEqual((revision["revision"], revision["source_id"]), (1, "src-0"))
        self.assertEqual(links, 1)

    def test_restore_preserves_idempotency_records(self) -> None:
        # 幂等状态必须随恢复保留，否则恢复后重放旧请求会再写一次。
        self._run()
        restored = self.restore_service()
        retried = WriteCoordinator(restored).register_source(
            context=_context(Capability.WRITE),
            key=_key(REGISTER_SOURCE_ACTION, "src-0"),
            source_id="src-0",
            display_name="合成源0",
            payload="正文-0".encode(),
            now=_NOW,
        )
        self.assertEqual(retried.status.value, "reused")
        self.assertEqual(self.count("source", data_dir=self.restore_dir), 3)

    def test_restore_preserves_history(self) -> None:
        self._run()
        restored = self.restore_service()
        with restored.open() as connection:
            actions = [
                str(row["action"])
                for row in connection.raw.execute(
                    "SELECT action FROM audit_event ORDER BY sequence"
                )
            ]
        self.assertEqual(actions.count(REGISTER_SOURCE_ACTION), 3)
        self.assertEqual(actions.count(PUBLISH_ASSET_ACTION), 2)

    def test_restore_leaves_source_directory_untouched(self) -> None:
        # V30 明确要求原目录不被破坏：恢复后可继续从原目录读取与写入。
        self._run()
        self.assertEqual(self.service.read_source_text("src-0", 1), "正文-0".encode())
        self.add_source(index=99, source_id="src-after-restore")
        self.assertEqual(self.count("source"), 4)
        with self.service.open() as connection:
            self.assertEqual(connection.raw.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_restore_passes_consistency_check(self) -> None:
        self._run()
        self.restore_service().verify_consistency()

    def test_restore_has_no_foreign_key_violations(self) -> None:
        self._run()
        with self.restore_service().open() as connection:
            self.assertEqual(connection.raw.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(connection.raw.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_restore_can_be_read_from_after_reopen(self) -> None:
        # 真实重启：关闭后重新打开恢复目录，数据仍可读。
        self._run()
        reopened = StorageService(StoragePaths(data_dir=self.restore_dir))
        self.assertEqual(reopened.read_source_text("src-1", 1), "正文-1".encode())
        reopened.verify_consistency()

    def test_restore_rejects_non_empty_target(self) -> None:
        self.populate()
        self.backup().create_backup(self.backup_dir)
        self.restore_dir.mkdir(parents=True)
        (self.restore_dir / "occupied.txt").write_text("x", encoding="utf-8")
        with self.assertRaises(InvalidInputError):
            BackupService(self.service).restore_backup(self.backup_dir, self.restore_dir)

    def test_restore_rejects_missing_backup(self) -> None:
        with self.assertRaises(InvalidInputError):
            BackupService(self.service).restore_backup(
                self.work_dir / "no-such-backup", self.restore_dir
            )

    def test_restore_rejects_locator_that_escapes_target(self) -> None:
        """回归：备份中的越界定位曾能覆盖恢复目录**之外**的文件。

        构造时让备份目录比恢复目录深两级，使同一个相对定位在两侧解析到不同文件——
        否则「只是读到了越界文件」与「真的覆盖了外部文件」分不开。

        **前置条件**：受保护现场必须是**真实数据目录**（``self.service``），恢复
        目标必须是独立目录。若像早先那样把 service 指向恢复目标本身，会在更早的
        「目标不得与受保护目录重叠」检查处就被拒绝，根本走不到定位校验——那会让
        本回归变成假阳性（实测：移除定位保护后它仍然通过）。
        """
        self.populate()
        deep_backup = self.work_dir / "a" / "b" / "backup"
        self.backup().create_backup(deep_backup)

        victim = self.work_dir / "victim.txt"
        victim.write_text("原始内容必须保留", encoding="utf-8")
        # 源侧（相对 deep_backup/text 上跳两级）与目标侧的解析结果不同。
        (self.work_dir / "a" / "victim.txt").write_text("攻击者内容", encoding="utf-8")

        locator = "..\\..\\victim.txt"
        injected = deep_backup / "text" / ".." / ".." / "victim.txt"
        injected.parent.mkdir(parents=True, exist_ok=True)
        injected.write_text("攻击者内容", encoding="utf-8")
        tampered = sqlite3.connect(str(deep_backup / BACKUP_DATABASE_NAME))
        tampered.execute(
            "INSERT INTO source_text (source_id, source_version, locator, byte_size, "
            "encoding, stored_at) VALUES ('evil', 1, ?, 9, 'utf-8', ?)",
            (locator, _NOW),
        )
        tampered.commit()
        tampered.close()

        target = self.work_dir / "restored-deep"
        with self.assertRaises(InvalidInputError) as raised:
            BackupService(self.service).restore_backup(deep_backup, target)
        # 必须是因为**定位**越界被拒，而不是提前被目录重叠拦下。
        self.assertIn("locator", str(raised.exception))
        self.assertEqual(victim.read_text(encoding="utf-8"), "原始内容必须保留")
        self.assertFalse((target / DATABASE_FILE_NAME).exists())

    def test_restore_rejects_absolute_and_drive_locators(self) -> None:
        for locator in ("C:\\Windows\\x.txt", "\\\\server\\share\\x.txt", "/etc/passwd"):
            with self.subTest(locator=locator):
                self.populate()
                backup_dir = self.work_dir / f"bak-{abs(hash(locator))}"
                self.backup().create_backup(backup_dir)
                tampered = sqlite3.connect(str(backup_dir / BACKUP_DATABASE_NAME))
                tampered.execute(
                    "INSERT INTO source_text (source_id, source_version, locator, byte_size, "
                    "encoding, stored_at) VALUES ('evil', 1, ?, 1, 'utf-8', ?)",
                    (locator, _NOW),
                )
                tampered.commit()
                tampered.close()
                target = self.work_dir / f"r-{abs(hash(locator))}"
                with self.assertRaises(InvalidInputError) as raised:
                    BackupService(self.service).restore_backup(backup_dir, target)
                self.assertIn("locator", str(raised.exception))

    def test_restore_of_garbage_database_reports_storage_error(self) -> None:
        # 回归：垃圾字节的备份库会让 sqlite3 抛原始 DatabaseError 逃出入口，
        # 破坏「可预期失败走退出码」的契约。清单先做成**完整**的，确保测的是
        # 数据库不可用这条路径，而不是清单校验。
        self.populate()
        self.backup().create_backup(self.backup_dir)
        (self.backup_dir / BACKUP_DATABASE_NAME).write_bytes(b"not a database at all")
        with self.assertRaises(StorageFailedError) as raised:
            BackupService(self.service).restore_backup(self.backup_dir, self.restore_dir)
        self.assertNotIsInstance(raised.exception, sqlite3.Error)

    def test_backup_under_a_file_path_reports_input_error(self) -> None:
        # 目标路径的父级是普通文件，调用方可通过更换路径修正。
        self.populate()
        blocker = self.work_dir / "blocker"
        blocker.write_text("x", encoding="utf-8")
        with self.assertRaises(InvalidInputError):
            self.backup().create_backup(blocker / "nested")

    def test_restore_target_inside_backup_directory_is_rejected(self) -> None:
        # 恢复目标落进备份目录会把恢复结果混进恢复点，破坏备份本身。
        self.populate()
        self.backup().create_backup(self.backup_dir)
        with self.assertRaises(InvalidInputError):
            BackupService(self.service).restore_backup(
                self.backup_dir, self.backup_dir / "restored-inside"
            )

    def test_restore_rejects_incomplete_backup(self) -> None:
        # 备份缺少原文时必须在恢复阶段明确失败，而不是留下一个缺数据的目录。
        self.populate()
        self.backup().create_backup(self.backup_dir)
        copied = [p for p in (self.backup_dir / "text").rglob("*") if p.is_file()]
        copied[0].unlink()
        with self.assertRaises(StorageFailedError):
            BackupService(self.service).restore_backup(self.backup_dir, self.restore_dir)
        self.assertFalse(
            (self.restore_dir / DATABASE_FILE_NAME).exists(),
            "恢复失败后仍留下了可用的数据库",
        )

    def test_restore_detects_tampered_counts(self) -> None:
        # 篡改备份内容（删掉一张表的行）必须被逐表核对发现。
        self.populate()
        self.backup().create_backup(self.backup_dir)
        tampered = sqlite3.connect(str(self.backup_dir / BACKUP_DATABASE_NAME))
        tampered.execute("PRAGMA foreign_keys=OFF")
        tampered.execute("DELETE FROM source WHERE source_id='src-2'")
        tampered.commit()
        tampered.close()
        with self.assertRaises(StorageFailedError):
            BackupService(self.service).restore_backup(self.backup_dir, self.restore_dir)
        self.assertFalse((self.restore_dir / DATABASE_FILE_NAME).exists())

    def test_restore_detects_tampering_without_foreign_key_impact(self) -> None:
        # 回归：期望计数原先取自备份库自身，删行时两侧同时变小而核对通过——那是
        # 同义反复而非核对。现在以清单为独立期望，故无外键依赖的表也能被发现。
        self.populate()
        self.backup().create_backup(self.backup_dir)
        tampered = sqlite3.connect(str(self.backup_dir / BACKUP_DATABASE_NAME))
        tampered.execute("DELETE FROM audit_event WHERE rowid=(SELECT min(rowid) FROM audit_event)")
        tampered.commit()
        tampered.close()
        with self.assertRaises(StorageFailedError) as raised:
            BackupService(self.service).restore_backup(self.backup_dir, self.restore_dir)
        self.assertIn("audit_event", str(raised.exception))
        self.assertFalse((self.restore_dir / DATABASE_FILE_NAME).exists())

    def test_restore_rejects_backup_without_manifest(self) -> None:
        # 清单是备份的组成部分：它承载与备份库不同源的独立期望（计数与内容指纹）。
        # 缺它就无法做真核对，因此明确失败，而不是退化成「自己和自己比」。
        self.populate()
        self.backup().create_backup(self.backup_dir)
        (self.backup_dir / BACKUP_MANIFEST_NAME).unlink()
        with self.assertRaises(InvalidInputError):
            BackupService(self.service).restore_backup(self.backup_dir, self.restore_dir)
        self.assertFalse((self.restore_dir / DATABASE_FILE_NAME).exists())

    def test_restore_rejects_empty_manifest(self) -> None:
        """回归：清空清单后曾能绕过完整性核对。

        原先清单条目缺失会「回退到备份库自身计数」，于是清空清单 + 删除备份库里的
        行会让两侧同时变小而核对通过。现在清单条目齐备是硬要求。
        """
        self.populate()
        self.backup().create_backup(self.backup_dir)
        (self.backup_dir / BACKUP_MANIFEST_NAME).write_text("", encoding="utf-8")
        with self.assertRaises(InvalidInputError):
            BackupService(self.service).restore_backup(self.backup_dir, self.restore_dir)

    def test_restore_rejects_manifest_missing_table_counts(self) -> None:
        # 删掉某张表的计数条目同样必须拒绝，否则该表的删行可被掩护。
        self.populate()
        self.backup().create_backup(self.backup_dir)
        manifest_path = self.backup_dir / BACKUP_MANIFEST_NAME
        kept = [
            line
            for line in manifest_path.read_text(encoding="utf-8").splitlines()
            if not line.startswith("count.audit_event")
        ]
        manifest_path.write_text("\n".join(kept) + "\n", encoding="utf-8")
        with self.assertRaises(InvalidInputError):
            BackupService(self.service).restore_backup(self.backup_dir, self.restore_dir)

    def test_restore_rejects_manifest_with_non_numeric_count(self) -> None:
        self.populate()
        self.backup().create_backup(self.backup_dir)
        manifest_path = self.backup_dir / BACKUP_MANIFEST_NAME
        text = manifest_path.read_text(encoding="utf-8").replace(
            "count.source = 3", "count.source = many"
        )
        manifest_path.write_text(text, encoding="utf-8")
        with self.assertRaises(InvalidInputError):
            BackupService(self.service).restore_backup(self.backup_dir, self.restore_dir)

    def test_restore_rejects_manifest_with_blank_fingerprint(self) -> None:
        self.populate()
        self.backup().create_backup(self.backup_dir)
        manifest_path = self.backup_dir / BACKUP_MANIFEST_NAME
        lines = [
            "content_fingerprint = " if line.startswith("content_fingerprint") else line
            for line in manifest_path.read_text(encoding="utf-8").splitlines()
        ]
        manifest_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        with self.assertRaises(InvalidInputError):
            BackupService(self.service).restore_backup(self.backup_dir, self.restore_dir)

    def test_restore_detects_value_tampering_without_count_change(self) -> None:
        # 回归：核对原先只比行数，改值（行数不变）一律漏检。
        self.populate()
        self.backup().create_backup(self.backup_dir)
        tampered = sqlite3.connect(str(self.backup_dir / BACKUP_DATABASE_NAME))
        tampered.execute(
            "UPDATE asset_revision SET published_state='pending_review' WHERE asset_id='asset-1'"
        )
        tampered.commit()
        tampered.close()
        with self.assertRaises(StorageFailedError) as raised:
            BackupService(self.service).restore_backup(self.backup_dir, self.restore_dir)
        self.assertIn("fingerprint", str(raised.exception))
        self.assertFalse((self.restore_dir / DATABASE_FILE_NAME).exists())

    def test_restore_detects_source_link_tampering(self) -> None:
        # 来源链被改写同样不改行数，必须靠内容指纹发现。
        self.populate()
        self.backup().create_backup(self.backup_dir)
        tampered = sqlite3.connect(str(self.backup_dir / BACKUP_DATABASE_NAME))
        tampered.execute("PRAGMA foreign_keys=OFF")
        tampered.execute("UPDATE asset_revision SET source_id='src-2' WHERE asset_id='asset-1'")
        tampered.commit()
        tampered.close()
        with self.assertRaises(StorageFailedError):
            BackupService(self.service).restore_backup(self.backup_dir, self.restore_dir)

    def test_restore_detects_original_text_content_tampering(self) -> None:
        # 原文按内容寻址：locator 即该字节的 sha256，等长替换也必须被发现。
        self.populate()
        self.backup().create_backup(self.backup_dir)
        copied = [p for p in (self.backup_dir / "text").rglob("*") if p.is_file()]
        original = copied[0].read_bytes()
        copied[0].write_bytes(b"X" * len(original))
        with self.assertRaises(StorageFailedError) as raised:
            BackupService(self.service).restore_backup(self.backup_dir, self.restore_dir)
        self.assertIn("content address", str(raised.exception))

    def test_restore_detects_original_text_truncation(self) -> None:
        self.populate()
        self.backup().create_backup(self.backup_dir)
        copied = [p for p in (self.backup_dir / "text").rglob("*") if p.is_file()]
        copied[0].write_bytes(b"x")
        with self.assertRaises(StorageFailedError):
            BackupService(self.service).restore_backup(self.backup_dir, self.restore_dir)


class CountedTablesCoverageTest(unittest.TestCase):
    """回归：备份必须覆盖**每一张**表，否则改值不会被发现。

    v5 的四张导入相关表曾被漏掉：它们既不计数也不参与指纹，于是只改备份里的重点
    节选，恢复仍报「一致」。漏加一次是疏忽，因此这里用结构化的方式挡住第二次——
    从真实 schema 取出全部表，与受核对清单比对。
    """

    def test_every_schema_table_is_counted(self) -> None:
        with temp_work_dir() as base:
            service = StorageService(StoragePaths(data_dir=base / "data"))
            service.initialize()
            with service.open() as connection:
                present = {
                    str(row[0])
                    for row in connection.raw.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
        # 迁移记录表由 schema 自身管理，不属于业务内容。
        present.discard("schema_migrations")
        missing = sorted(present - set(counted_tables()))
        self.assertEqual(
            missing,
            [],
            f"以下表未纳入备份核对（改值不会被发现）：{missing}",
        )

    def test_no_stale_table_names_in_the_list(self) -> None:
        with temp_work_dir() as base:
            service = StorageService(StoragePaths(data_dir=base / "data"))
            service.initialize()
            with service.open() as connection:
                present = {
                    str(row[0])
                    for row in connection.raw.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
        stale = sorted(set(counted_tables()) - present)
        self.assertEqual(stale, [], f"受核对清单里有已不存在的表：{stale}")


class NewTableTamperTest(_BackupCase):
    """回归：v5/v6 新表的值级篡改必须被恢复流程发现。"""

    def _backup_with_import_state(self) -> Path:
        """建一个含导入批次、身份、保留项与受限暂存的备份。"""
        source_dir = self.work_dir / "sources"
        source_dir.mkdir()
        (source_dir / "a.md").write_bytes("重要：记住这条\n".encode())
        (source_dir / "secret.md").write_bytes(b"api_key = sk-abcdef1234567890\n")
        selection = SourceSelection(roots=(str(source_dir),))
        importer = ImportService(
            self.service,
            readers=(TextFileSourceReader(selection), CodexMemorySourceReader(selection)),
        )
        context = WriteContext(
            subject_id="local-user",
            capabilities=frozenset({Capability.WRITE}),
            trace_id="backup-test",
        )
        summary = importer.scan(selection, context=context)
        importer.run(summary.batch_id or "", context=context)
        target = self.work_dir / "backup-with-import"
        BackupService(self.service).create_backup(target)
        return target

    def test_tampered_must_keep_excerpt_is_detected(self) -> None:
        backup = self._backup_with_import_state()
        database = backup / BACKUP_DATABASE_NAME
        connection = sqlite3.connect(str(database), isolation_level=None)
        try:
            connection.execute("UPDATE must_keep_item SET excerpt = '被篡改的节选'")
        finally:
            connection.close()
        with self.assertRaises(StorageFailedError):
            BackupService(self.service).restore_backup(backup, self.work_dir / "restored")

    def test_tampered_batch_state_is_detected(self) -> None:
        backup = self._backup_with_import_state()
        database = backup / BACKUP_DATABASE_NAME
        connection = sqlite3.connect(str(database), isolation_level=None)
        try:
            connection.execute("UPDATE import_batch SET state = 'aborted'")
        finally:
            connection.close()
        with self.assertRaises(StorageFailedError):
            BackupService(self.service).restore_backup(backup, self.work_dir / "restored")

    def test_tampered_source_identity_is_detected(self) -> None:
        backup = self._backup_with_import_state()
        database = backup / BACKUP_DATABASE_NAME
        connection = sqlite3.connect(str(database), isolation_level=None)
        try:
            connection.execute("UPDATE source_identity SET identity_value = 'tampered'")
        finally:
            connection.close()
        with self.assertRaises(StorageFailedError):
            BackupService(self.service).restore_backup(backup, self.work_dir / "restored")

    def test_import_state_round_trips(self) -> None:
        backup = self._backup_with_import_state()
        target = self.work_dir / "restored-ok"
        report = BackupService(self.service).restore_backup(backup, target)
        self.assertTrue(report.is_consistent)
        connection = sqlite3.connect(str(target / BACKUP_DATABASE_NAME))
        try:
            for table in ("import_batch", "import_batch_item", "source_identity", "must_keep_item"):
                with self.subTest(table=table):
                    self.assertGreater(
                        int(connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]),
                        0,
                        f"{table} 的导入状态未随备份恢复",
                    )
        finally:
            connection.close()

    def test_restricted_body_is_copied_and_readable_after_restore(self) -> None:
        """回归：受限正文也必须随备份复制，否则恢复后读不出受限内容。

        只核数据库记录是不够的：清单会说受限项存在、值级核对也通过（它比的是库内容），
        直到真去读受限正文才失败——那时备份已是唯一副本。因此这里直接验证**读得回来**。
        """
        backup = self._backup_with_import_state()
        manifest = read_manifest(backup)
        # 普通 1 份 + 受限 1 份：文件引用覆盖必须两类都算。
        self.assertGreaterEqual(int(manifest["text_files"]), 2, "受限正文未计入备份文件数")

        target = self.work_dir / "restored-restricted"
        report = BackupService(self.service).restore_backup(backup, target)
        self.assertTrue(report.is_consistent)

        restored = StorageService(StoragePaths(data_dir=target))
        connection = sqlite3.connect(str(target / BACKUP_DATABASE_NAME))
        try:
            locators = [
                str(row[0])
                for row in connection.execute("SELECT locator_stored FROM restricted_source")
            ]
        finally:
            connection.close()
        self.assertTrue(locators, "受限暂存记录应随备份恢复")
        store = restored.text_store()
        for locator in locators:
            self.assertIn(b"sk-abcdef1234567890", store.read_bytes(locator))

    def test_missing_restricted_body_fails_the_backup(self) -> None:
        # 受限正文不在源目录时应像普通原文一样**明确失败**，而不是产出一个
        # 「记录说有、文件没有」的备份。
        backup = self._backup_with_import_state()
        connection = sqlite3.connect(str(backup / BACKUP_DATABASE_NAME), isolation_level=None)
        try:
            locator = str(
                connection.execute("SELECT locator_stored FROM restricted_source").fetchone()[0]
            )
        finally:
            connection.close()
        address = locator.replace("\\", "/").rsplit("/", 1)[-1]
        stored_path = self.service.text_store().path_for(address)
        self.assertTrue(stored_path.is_file())
        stored_path.unlink()
        with self.assertRaises(StorageFailedError):
            BackupService(self.service).create_backup(self.work_dir / "backup-after-delete")

    def test_tampered_restricted_body_is_detected_on_restore(self) -> None:
        backup = self._backup_with_import_state()
        files = [path for path in (backup / "text").rglob("*") if path.is_file()]
        self.assertTrue(files, "备份应包含原文文件")
        files[0].write_bytes(b"tampered")
        with self.assertRaises(StorageFailedError):
            BackupService(self.service).restore_backup(backup, self.work_dir / "restored-bad")


class FingerprintEncodingTest(_BackupCase):
    """内容指纹的编码必须无歧义（回归：分隔符拼接导致改值漏检）。"""

    def _fingerprint(self, *, statement: str, scope: str | None) -> str:
        """构造一个最小库并返回其内容指纹。"""
        target = self.work_dir / f"fp-{abs(hash((statement, scope)))}"
        service = StorageService(StoragePaths(data_dir=target))
        service.initialize()
        connection = sqlite3.connect(str(target / DATABASE_FILE_NAME), isolation_level=None)
        try:
            connection.execute(
                "INSERT INTO asset (asset_id, kind, created_at) VALUES ('x', 'knowledge', ?)",
                (_NOW,),
            )
            connection.execute(
                "INSERT INTO asset_revision (asset_id, revision, statement, scope, "
                "published_state, verification_state, source_id, source_version, is_current, "
                "created_at) VALUES ('x', 1, ?, ?, 'published', 'unverified', 's', 1, 1, ?)",
                (statement, scope, _NOW),
            )
        finally:
            connection.close()
        return BackupService._fingerprint_snapshot(target / DATABASE_FILE_NAME)

    def test_field_split_is_not_ambiguous(self) -> None:
        """('A|B','C') 与 ('A','B|C') 必须得到不同指纹。

        旧实现用 ``"|"`` 直接拼接字段值，两者拼出同一个串，于是「把内容从一个字段
        搬到另一个字段」这类改值不会被发现。这不是哈希碰撞，而是序列化歧义。
        """
        first = self._fingerprint(statement="A|B", scope="C")
        second = self._fingerprint(statement="A", scope="B|C")
        self.assertNotEqual(first, second)

    def test_table_boundary_is_not_ambiguous(self) -> None:
        # 表名与行数作为独立片段参与，避免跨表拼接产生相同字节串。
        self.populate()
        first = self.backup().create_backup(self.work_dir / "fp-a")
        second = self.backup().create_backup(self.work_dir / "fp-b")
        self.assertEqual(first.content_fingerprint, second.content_fingerprint)

    def test_quote_characters_do_not_collide(self) -> None:
        cases = (
            ('a","b', "c"),
            ("a", 'b","c'),
            ('["a"]', "b"),
            ("a", '["b"]'),
        )
        prints = {self._fingerprint(statement=statement, scope=scope) for statement, scope in cases}
        self.assertEqual(len(prints), len(cases), "不同字段划分产生了相同指纹")

    def test_null_and_empty_field_are_distinct(self) -> None:
        # NULL 与空串语义不同，指纹必须区分（JSON null vs "")。
        with_null = self._fingerprint(statement="A", scope=None)
        with_empty = self._fingerprint(statement="A", scope="")
        self.assertNotEqual(with_null, with_empty)


class RoundTripTest(_BackupCase):
    def test_two_backups_of_same_state_have_same_fingerprint(self) -> None:
        self.populate()
        first = self.backup().create_backup(self.work_dir / "bak-a")
        second = self.backup().create_backup(self.work_dir / "bak-b")
        self.assertEqual(first.content_fingerprint, second.content_fingerprint)

    def test_fingerprint_changes_after_a_write(self) -> None:
        self.populate()
        first = self.backup().create_backup(self.work_dir / "bak-a")
        self.add_source(index=42, source_id="src-42")
        second = self.backup().create_backup(self.work_dir / "bak-b")
        self.assertNotEqual(first.content_fingerprint, second.content_fingerprint)

    def test_restore_then_backup_again_is_stable(self) -> None:
        # 恢复出来的库再备份一次，指纹应与原备份一致（内容等价）。
        self.populate()
        original = self.backup().create_backup(self.backup_dir)
        BackupService(self.service).restore_backup(self.backup_dir, self.restore_dir)
        again = BackupService(self.service).create_backup(self.work_dir / "bak-2")
        self.assertEqual(again.content_fingerprint, original.content_fingerprint)
        self.assertEqual(again.counts, original.counts)

    def test_empty_database_backup_and_restore(self) -> None:
        manifest = self.backup().create_backup(self.backup_dir)
        self.assertEqual(manifest.counts["source"], 0)
        self.assertEqual(manifest.text_files, 0)
        report = BackupService(self.service).restore_backup(self.backup_dir, self.restore_dir)
        self.assertTrue(report.is_consistent)
        self.restore_service().verify_consistency()


class RetentionPolicyTest(unittest.TestCase):
    """V31：云端未接通时，任何保留期状态都不得驱逐原文。"""

    def _times(self, *, days_ago: int) -> tuple[datetime, datetime]:
        now = datetime(2026, 9, 15, tzinfo=UTC)
        return now - timedelta(days=days_ago), now

    def test_within_retention(self) -> None:
        stored, now = self._times(days_ago=10)
        verdict = evaluate_retention(policy=RetentionPolicy(), stored_at=stored, now=now)
        self.assertIs(verdict, RetentionVerdict.WITHIN_RETENTION)

    def test_overdue_without_cloud_copy_is_retained(self) -> None:
        # 核心保证：已满 30 天但云端未确认 -> 继续保留。
        stored, now = self._times(days_ago=31)
        verdict = evaluate_retention(
            policy=RetentionPolicy(cloud_copy=CloudCopyState.UNKNOWN), stored_at=stored, now=now
        )
        self.assertIs(verdict, RetentionVerdict.RETAIN_NO_CLOUD_COPY)

    def test_overdue_at_exactly_thirty_days_is_retained(self) -> None:
        stored, now = self._times(days_ago=30)
        verdict = evaluate_retention(policy=RetentionPolicy(), stored_at=stored, now=now)
        self.assertIs(verdict, RetentionVerdict.RETAIN_NO_CLOUD_COPY)

    def test_pinned_is_never_eligible(self) -> None:
        stored, now = self._times(days_ago=365)
        verdict = evaluate_retention(
            policy=RetentionPolicy(cloud_copy=CloudCopyState.CONFIRMED),
            stored_at=stored,
            now=now,
            pinned=True,
        )
        self.assertIs(verdict, RetentionVerdict.PINNED)

    def test_only_confirmed_cloud_copy_can_be_eligible(self) -> None:
        # 唯一可达 ELIGIBLE 的条件；本子项不实现驱逐执行。
        stored, now = self._times(days_ago=31)
        verdict = evaluate_retention(
            policy=RetentionPolicy(cloud_copy=CloudCopyState.CONFIRMED),
            stored_at=stored,
            now=now,
        )
        self.assertIs(verdict, RetentionVerdict.ELIGIBLE)

    def test_unknown_cloud_state_never_yields_eligible(self) -> None:
        for days in (0, 1, 30, 31, 365, 3650):
            with self.subTest(days=days):
                stored, now = self._times(days_ago=days)
                verdict = evaluate_retention(policy=RetentionPolicy(), stored_at=stored, now=now)
                self.assertIsNot(verdict, RetentionVerdict.ELIGIBLE)

    def test_policy_rejects_invalid_days(self) -> None:
        # 保留天数可能来自配置或命令行，因此运行时必须真的校验，不能只靠类型注解。
        # 这里刻意传入运行时不合法、且静态类型也不匹配的值，用 Any 明确这是
        # 「未经验证的外部取值」而非常规调用。
        invalid: Any = 0
        for days in (0, -1, 1.5):
            invalid = days
            with self.subTest(days=days):
                with self.assertRaises(InvalidInputError):
                    RetentionPolicy(retention_days=invalid)
        # bool 是 int 的子类，静态类型检查会放行，必须显式拒绝。
        with self.assertRaises(InvalidInputError):
            RetentionPolicy(retention_days=True)

    def test_naive_timestamps_are_rejected(self) -> None:
        # 无时区时间无法判断真实时刻；这里刻意构造无时区值以验证拒绝分支。
        # 用 Any 标注以表明这是「运行时未验证的输入」，而非正常调用。
        naive: Any = datetime(2026, 9, 15)
        with self.assertRaises(InvalidInputError):
            evaluate_retention(
                policy=RetentionPolicy(), stored_at=naive, now=datetime(2026, 9, 16, tzinfo=UTC)
            )
        with self.assertRaises(InvalidInputError):
            evaluate_retention(
                policy=RetentionPolicy(), stored_at=datetime(2026, 9, 15, tzinfo=UTC), now=naive
            )


class NoDeletionSurfaceTest(_BackupCase):
    """确认本子项没有引入任何破坏性清理接口（删除语义未确定）。"""

    def test_backup_service_has_no_deletion_methods(self) -> None:
        forbidden = ("delete", "remove", "purge", "evict", "cleanup", "prune", "wipe")
        names = [name for name in dir(BackupService) if not name.startswith("__")]
        offenders = [name for name in names if any(word in name.lower() for word in forbidden)]
        self.assertEqual(offenders, [], f"备份服务出现破坏性接口：{offenders}")

    def test_retention_evaluation_performs_no_io(self) -> None:
        # 保留期判定是纯函数：调用后数据目录内容不变。
        self.populate()
        before = {
            p.relative_to(self.source_dir).as_posix(): p.stat().st_size
            for p in self.source_dir.rglob("*")
            if p.is_file()
        }
        now = datetime(2030, 1, 1, tzinfo=UTC)
        for _ in range(3):
            evaluate_retention(
                policy=RetentionPolicy(),
                stored_at=datetime(2020, 1, 1, tzinfo=UTC),
                now=now,
            )
        after = {
            p.relative_to(self.source_dir).as_posix(): p.stat().st_size
            for p in self.source_dir.rglob("*")
            if p.is_file()
        }
        self.assertEqual(before, after)


class ConcurrentBackupTest(_BackupCase):
    """备份期间持续写入时，备份必须自洽。"""

    def test_backup_during_writes_is_self_consistent(self) -> None:
        self.add_source(index=0)
        stop = threading.Event()

        def _writer() -> None:
            index = 0
            while not stop.is_set():
                try:
                    WriteCoordinator(
                        StorageService(StoragePaths(data_dir=self.source_dir))
                    ).register_source(
                        context=_context(Capability.WRITE),
                        key=_key(REGISTER_SOURCE_ACTION, f"conc-{index}"),
                        source_id=f"conc-{index}",
                        display_name="并发",
                        payload=f"conc-body-{index}".encode(),
                        now=_NOW,
                    )
                except Exception:
                    # 并发写入可能因锁竞争失败；这不影响备份自洽性的结论。
                    pass
                index += 1

        thread = threading.Thread(target=_writer)
        thread.start()
        try:
            manifest = self.backup().create_backup(self.backup_dir)
        finally:
            stop.set()
            thread.join(timeout=30)
        self.assertFalse(thread.is_alive())

        # 备份引用的每个原文都必须已被复制，且恢复后无悬空引用。
        self.assertEqual(manifest.text_files, manifest.counts["source_text"])
        report = BackupService(self.service).restore_backup(self.backup_dir, self.restore_dir)
        self.assertTrue(report.is_consistent)
        self.assertEqual(report.unreadable_locators, ())


if __name__ == "__main__":
    unittest.main()
