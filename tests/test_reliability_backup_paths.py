"""可靠性回归：备份创建期原文核对（S03）与数据目录路径分类（S02）。

只使用合成资料与临时磁盘目录，不读取私人资料、不联网、不调用模型。

- S03：源原文被同长度改写（内容地址不符）或快照记录的字节数不符时，
  ``create_backup`` 必须**在创建阶段**失败并清理本次新建的目标，而不是先报成功、
  等到恢复才拒绝。断言真实磁盘上的副作用（目标是否留下半个备份、源数据是否被
  改动），不锁死私有调用顺序。
- S02：``store init --data-dir`` 指向已存在的普通文件时，真实 CLI 子进程必须给出
  输入错误退出码 2（而不是裸 ``FileExistsError`` 加退出码 1），且不覆盖原文件；
  权限/磁盘类真实存储失败仍归为存储故障退出码 3，并保留异常原因。
"""

from __future__ import annotations

import contextlib
import io
import os
import sqlite3
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from experience_core.adapters.files.source_reader import (
    CodexMemorySourceReader,
    TextFileSourceReader,
)
from experience_core.application.backup import (
    BACKUP_DATABASE_NAME,
    BACKUP_MANIFEST_NAME,
    BackupService,
)
from experience_core.application.imports_service import ImportService
from experience_core.application.storage import (
    DATABASE_FILE_NAME,
    StoragePaths,
    StorageService,
)
from experience_core.cli import main
from experience_core.domain.imports import SourceSelection
from experience_core.domain.writes import Capability, WriteContext
from experience_core.errors import ErrorCode, StorageFailedError
from experience_core.exitcodes import EXIT_INVALID_INPUT, EXIT_OK, EXIT_STORAGE_FAILED
from tests.support.temp_dirs import temp_work_dir

_NOW = "2026-11-06T00:00:00+00:00"
_SUBJECT = "local-user"
_MODULE = ["-m", "experience_core.cli"]

# 子进程只保留运行所需环境；清掉项目自己的配置变量，避免开发机环境影响结论。
_ENV_PREFIXES = ("EXPERIENCE_CORE_",)


def _subprocess_env() -> dict[str, str]:
    return {name: value for name, value in os.environ.items() if not name.startswith(_ENV_PREFIXES)}


def _run_cli_in_subprocess(*argv: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    """通过真实子进程运行 CLI，返回退出码与原始输出。"""
    return subprocess.run(
        [sys.executable, *_MODULE, *argv],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        cwd=str(cwd),
        env=_subprocess_env(),
    )


def _run_cli_in_process(argv: list[str]) -> tuple[int, str, str]:
    """进程内运行入口，用于注入真实 OSError 边界（权限/磁盘故障不可稳定复现）。"""
    out, err = io.StringIO(), io.StringIO()
    with (
        mock.patch.dict(os.environ, {}, clear=True),
        contextlib.redirect_stdout(out),
        contextlib.redirect_stderr(err),
    ):
        code = main(argv)
    return code, out.getvalue(), err.getvalue()


class StoreInitPathClassificationTest(unittest.TestCase):
    """S02：``store init`` 必须区分「路径类型错误」与「真实存储故障」。"""

    def test_store_init_on_existing_file_is_invalid_input(self) -> None:
        with temp_work_dir() as base:
            occupied = base / "数据 目录"
            original = "不要覆盖这份内容\n".encode()
            occupied.write_bytes(original)

            result = _run_cli_in_subprocess("store", "init", "--data-dir", str(occupied), cwd=base)

            self.assertEqual(
                result.returncode,
                EXIT_INVALID_INPUT,
                f"期望输入错误退出码 2，实际 {result.returncode}；stderr={result.stderr!r}",
            )
            # 未分类异常会带 traceback，这正是不允许的旧行为。
            self.assertNotIn("Traceback", result.stderr)
            self.assertIn("错误：", result.stderr)
            self.assertEqual(result.stdout, "")
            self.assertTrue(occupied.is_file(), "原文件必须仍存在且仍是普通文件")
            self.assertEqual(occupied.read_bytes(), original, "原文件内容不得被覆盖")

    def test_store_init_normal_path_with_chinese_and_space(self) -> None:
        with temp_work_dir() as base:
            data_dir = base / "中文 数据 目录"
            first = _run_cli_in_subprocess("store", "init", "--data-dir", str(data_dir), cwd=base)
            self.assertEqual(first.returncode, EXIT_OK, first.stderr)
            self.assertIn("已初始化存储", first.stdout)
            self.assertTrue((data_dir / DATABASE_FILE_NAME).is_file())

            second = _run_cli_in_subprocess("store", "init", "--data-dir", str(data_dir), cwd=base)
            self.assertEqual(second.returncode, EXIT_OK, second.stderr)
            self.assertIn("本次应用迁移：0 个", second.stdout)

    def test_initialize_maps_permission_error_to_storage_failure(self) -> None:
        with temp_work_dir() as base:
            service = StorageService(StoragePaths(data_dir=base / "denied"))
            denied = PermissionError(13, "Permission denied")
            with mock.patch.object(Path, "mkdir", side_effect=denied):
                with self.assertRaises(StorageFailedError) as raised:
                    service.initialize()
        self.assertEqual(raised.exception.code, ErrorCode.STORAGE_FAILED)
        # 保留原因：调用方和日志要能看到底层失败，而不是一句笼统的「打不开」。
        self.assertIn("Permission denied", raised.exception.message)
        self.assertIs(raised.exception.__cause__, denied)

    def test_cli_keeps_storage_failure_exit_code_and_reason(self) -> None:
        # 权限/磁盘故障不是改参数能解决的输入问题：必须走存储故障码 3，且保留原因。
        with temp_work_dir() as base:
            service_argv = [
                "store",
                "init",
                "--data-dir",
                str(base / "磁盘 已满"),
            ]
            no_space = OSError(28, "No space left on device")
            with mock.patch.object(Path, "mkdir", side_effect=no_space):
                code, stdout, stderr = _run_cli_in_process(service_argv)
        self.assertEqual(code, EXIT_STORAGE_FAILED, stderr)
        self.assertEqual(stdout, "")
        self.assertIn("错误：", stderr)
        self.assertIn("No space left on device", stderr)
        self.assertNotIn("Traceback", stderr)


class _BackupReliabilityCase(unittest.TestCase):
    """提供含普通与受限原文的合成数据目录。"""

    def setUp(self) -> None:
        self._work = temp_work_dir()
        self.work_dir = self._work.__enter__()
        self.source_dir = self.work_dir / "数据 源"
        self.service = StorageService(StoragePaths(data_dir=self.source_dir))
        self.service.initialize(now=_NOW)
        self._seed_source_material()

    def tearDown(self) -> None:
        self._work.__exit__(None, None, None)

    def _seed_source_material(self) -> None:
        """导入一份普通材料与一份凭据材料，得到两类原文引用。"""
        material = self.work_dir / "合成 材料"
        material.mkdir()
        (material / "普通 材料.md").write_bytes("合成普通正文：记住这条。\n".encode())
        (material / "凭据 材料.md").write_bytes(b"api_key = sk-abcdef1234567890\n")
        selection = SourceSelection(roots=(str(material),))
        importer = ImportService(
            self.service,
            readers=(TextFileSourceReader(selection), CodexMemorySourceReader(selection)),
        )
        context = WriteContext(
            subject_id=_SUBJECT,
            capabilities=frozenset({Capability.WRITE}),
            trace_id="reliability-backup",
        )
        summary = importer.scan(selection, context=context)
        importer.run(summary.batch_id or "", context=context)

    # ---- 数据访问 ----

    def normal_locators(self) -> list[str]:
        with self.service.open() as connection:
            return [
                str(row["locator"])
                for row in connection.raw.execute(
                    "SELECT locator FROM source_text ORDER BY locator"
                )
            ]

    def restricted_locators(self) -> list[str]:
        with self.service.open() as connection:
            return [
                str(row["locator_stored"])
                for row in connection.raw.execute(
                    "SELECT locator_stored FROM restricted_source ORDER BY locator_stored"
                )
            ]

    def text_path(self, locator: str) -> Path:
        address = locator.replace("\\", "/").rsplit("/", 1)[-1]
        return self.service.text_store().path_for(address)

    def text_snapshot(self) -> dict[Path, bytes]:
        root = self.source_dir / "text"
        return {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}

    def require_two_kinds(self) -> tuple[str, str]:
        normal = self.normal_locators()
        restricted = self.restricted_locators()
        self.assertTrue(normal, "前置条件不成立：合成材料未产生普通原文引用")
        self.assertTrue(restricted, "前置条件不成立：合成材料未产生受限原文引用")
        return normal[0], restricted[0]


class BackupTargetFailuresTest(_BackupReliabilityCase):
    def test_cli_classifies_target_under_a_file(self) -> None:
        backup_dir = self.work_dir / "有效 备份"
        BackupService(self.service).create_backup(backup_dir)
        occupied = self.work_dir / "已有 文件"
        original = "保留原有字节\n".encode()
        occupied.write_bytes(original)
        target = occupied / "目标 子目录"

        for args in (["backup"], ["restore", "--from", str(backup_dir)]):
            with self.subTest(command=args[0]):
                result = _run_cli_in_subprocess(
                    "store",
                    *args,
                    "--data-dir",
                    str(self.source_dir),
                    "--to",
                    str(target),
                    cwd=self.work_dir,
                )
                self.assertEqual(result.returncode, EXIT_INVALID_INPUT, result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertEqual(occupied.read_bytes(), original)

    def test_target_creation_permission_error_is_a_storage_failure(self) -> None:
        backup_dir = self.work_dir / "有效 备份"
        BackupService(self.service).create_backup(backup_dir)
        target = self.work_dir / "禁止 创建"
        denied = PermissionError(13, "Permission denied")
        for args in (["backup"], ["restore", "--from", str(backup_dir)]):
            with (
                self.subTest(command=args[0]),
                mock.patch.object(Path, "mkdir", side_effect=denied),
            ):
                code, _, stderr = _run_cli_in_process(
                    ["store", *args, "--data-dir", str(self.source_dir), "--to", str(target)]
                )
                self.assertEqual(code, EXIT_STORAGE_FAILED, stderr)
                self.assertIn("Permission denied", stderr)
                self.assertFalse(target.exists())

    def test_cleanup_warning_preserves_original_backup_failure(self) -> None:
        normal, _ = self.require_two_kinds()
        path = self.text_path(normal)
        path.write_bytes(b"Z" * len(path.read_bytes()))
        for existing in (False, True):
            with self.subTest(existing=existing):
                target = self.work_dir / ("预建 目标" if existing else "新建 目标")
                if existing:
                    target.mkdir()
                with (
                    mock.patch.object(
                        os, "unlink", side_effect=PermissionError(13, "cleanup denied")
                    ),
                    self.assertLogs(
                        "experience_core.application.backup", level="WARNING"
                    ) as warning,
                    self.assertRaises(StorageFailedError) as raised,
                ):
                    BackupService(self.service).create_backup(target)
                self.assertIn("content address", raised.exception.message)
                self.assertIn(str(target), warning.output[0])
                self.assertIn("cleanup denied", warning.output[0])


class BackupCreationIntegrityTest(_BackupReliabilityCase):
    """S03：创建阶段就要发现自己无法恢复的备份。"""

    def test_backup_rejects_same_length_corruption_of_normal_text(self) -> None:
        normal, _ = self.require_two_kinds()
        path = self.text_path(normal)
        original = path.read_bytes()
        damaged = b"Z" * len(original)
        self.assertNotEqual(damaged, original, "前置条件：损坏内容必须与原文不同")
        path.write_bytes(damaged)

        before = self.text_snapshot()
        target = self.work_dir / "备份 目标"
        with self.assertRaises(StorageFailedError) as raised:
            BackupService(self.service).create_backup(target)

        self.assertEqual(raised.exception.code, ErrorCode.STORAGE_FAILED)
        self.assertIn("content address", raised.exception.message)
        # 失败的目标必须是本次新建的、且已被清理，不能留下「看起来完成」的备份。
        self.assertFalse(target.exists(), "失败后不应留下本次新建的备份目录")
        # 源数据（由本用例造成的损坏内容与其余原文）保持原样，未被备份流程改动。
        self.assertEqual(self.text_snapshot(), before)
        self.service.verify_consistency()

    def test_backup_rejects_recorded_size_mismatch(self) -> None:
        self.require_two_kinds()
        connection = sqlite3.connect(str(self.service.paths.database_path), isolation_level=None)
        try:
            connection.execute("UPDATE source_text SET byte_size = byte_size + 1")
        finally:
            connection.close()

        target = self.work_dir / "备份 长度不符"
        with self.assertRaises(StorageFailedError) as raised:
            BackupService(self.service).create_backup(target)

        # 内容地址仍匹配，只有快照记录的应有长度不对；长度必须独立核对。
        self.assertIn("size mismatch", raised.exception.message)
        self.assertFalse(target.exists())

    def test_backup_rejects_same_length_corruption_of_restricted_text(self) -> None:
        _, restricted = self.require_two_kinds()
        path = self.text_path(restricted)
        original = path.read_bytes()
        damaged = b"Q" * len(original)
        self.assertNotEqual(damaged, original)
        path.write_bytes(damaged)

        before = self.text_snapshot()
        target = self.work_dir / "备份 受限"
        with self.assertRaises(StorageFailedError) as raised:
            BackupService(self.service).create_backup(target)

        self.assertEqual(raised.exception.code, ErrorCode.STORAGE_FAILED)
        self.assertIn("content address", raised.exception.message)
        self.assertFalse(target.exists())
        self.assertEqual(self.text_snapshot(), before)
        self.service.verify_consistency()

    def test_backup_failure_keeps_preexisting_empty_target(self) -> None:
        normal, _ = self.require_two_kinds()
        path = self.text_path(normal)
        path.write_bytes(b"Y" * len(path.read_bytes()))

        target = self.work_dir / "既有 空目录"
        target.mkdir()
        with self.assertRaises(StorageFailedError):
            BackupService(self.service).create_backup(target)

        # 「失败只清理本次新建的目标」：既有空目录本身属于用户，不能被失败路径删掉。
        self.assertTrue(target.is_dir(), "失败不应删除先前已存在的空目标目录")
        self.assertEqual(list(target.iterdir()), [])

    def test_backup_rejects_truncated_original_text(self) -> None:
        # 截断同时破坏内容地址与长度；普通与受限原文都必须被拒绝，而不是先报成功。
        normal, restricted = self.require_two_kinds()
        for locator in (normal, restricted):
            path = self.text_path(locator)
            payload = path.read_bytes()
            path.write_bytes(payload[: len(payload) // 2])
        before = self.text_snapshot()

        target = self.work_dir / "备份 截断"
        with self.assertRaises(StorageFailedError) as raised:
            BackupService(self.service).create_backup(target)

        self.assertIn("content address", raised.exception.message)
        self.assertFalse(target.exists())
        self.assertEqual(self.text_snapshot(), before)
        self.service.verify_consistency()

    def test_backup_rejects_restricted_recorded_size_mismatch(self) -> None:
        # 受限原文的应有长度是独立字段：内容地址匹配时仍必须拒绝错误长度。
        self.require_two_kinds()
        connection = sqlite3.connect(str(self.service.paths.database_path), isolation_level=None)
        try:
            connection.execute("UPDATE restricted_source SET byte_size = byte_size + 1")
        finally:
            connection.close()

        target = self.work_dir / "备份 受限长度不符"
        with self.assertRaises(StorageFailedError) as raised:
            BackupService(self.service).create_backup(target)

        self.assertIn("size mismatch", raised.exception.message)
        self.assertFalse(target.exists())


class BackupRestoreRoundTripTest(_BackupReliabilityCase):
    """正常备份与恢复行为不能被 S03 的加固改变。"""

    def test_normal_and_restricted_text_round_trip(self) -> None:
        normal, restricted = self.require_two_kinds()
        backup_dir = self.work_dir / "备份 往返"
        manifest = BackupService(self.service).create_backup(backup_dir)
        self.assertGreaterEqual(manifest.text_files, 2, "普通与受限原文都应计入备份")
        self.assertTrue((backup_dir / BACKUP_DATABASE_NAME).is_file())
        self.assertTrue((backup_dir / BACKUP_MANIFEST_NAME).is_file())

        restored_dir = self.work_dir / "恢复 目录"
        report = BackupService(self.service).restore_backup(backup_dir, restored_dir)
        self.assertTrue(report.is_consistent)
        restored = StorageService(StoragePaths(data_dir=restored_dir))
        restored.verify_consistency()
        store = restored.text_store()
        for locator in (normal, restricted):
            with self.subTest(locator=locator):
                self.assertEqual(store.read_bytes(locator), self.text_path(locator).read_bytes())

    def test_failed_backup_does_not_touch_an_existing_good_backup(self) -> None:
        self.require_two_kinds()
        good_backup = self.work_dir / "第一份 备份"
        BackupService(self.service).create_backup(good_backup)
        good_files = {path: path.read_bytes() for path in good_backup.rglob("*") if path.is_file()}

        normal = self.normal_locators()[0]
        path = self.text_path(normal)
        path.write_bytes(b"W" * len(path.read_bytes()))
        with self.assertRaises(StorageFailedError):
            BackupService(self.service).create_backup(self.work_dir / "第二份 备份")

        # 既有备份是恢复点，失败的新备份不得动它。
        self.assertEqual(
            {path: path.read_bytes() for path in good_backup.rglob("*") if path.is_file()},
            good_files,
        )


class RestoreFailureCleanupTest(_BackupReliabilityCase):
    """恢复失败时同样只清理本次写入的内容，不删除既有空目标目录。"""

    def test_restore_failure_keeps_preexisting_empty_target(self) -> None:
        self.require_two_kinds()
        backup_dir = self.work_dir / "备份 值篡改"
        BackupService(self.service).create_backup(backup_dir)
        # 改值不改行数：恢复会走到值级核对才失败，此时目标目录已创建。
        connection = sqlite3.connect(str(backup_dir / BACKUP_DATABASE_NAME), isolation_level=None)
        try:
            connection.execute("UPDATE source SET display_name = '被篡改的显示名'")
        finally:
            connection.close()

        target = self.work_dir / "既有 恢复空目录"
        target.mkdir()
        with self.assertRaises(StorageFailedError):
            BackupService(self.service).restore_backup(backup_dir, target)

        self.assertTrue(target.is_dir(), "恢复失败不应删除先前已存在的空目标目录")
        self.assertEqual(list(target.iterdir()), [])


if __name__ == "__main__":  # pragma: no cover - 直接运行本模块时的入口
    unittest.main()
