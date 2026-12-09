"""本地入口的行为测试。

对应规范：入口不在导入时读私人资料、联网或写数据库；可预期的输入/配置错误
转换为退出码 2，未知异常不被伪装成成功
（docs/CODING_STANDARDS.md 第 2 节、docs/PYTHON_STYLE.md 第 5 节）。
"""

from __future__ import annotations

import io
import os
import unittest
from collections.abc import Mapping
from contextlib import redirect_stderr, redirect_stdout
from typing import Any
from unittest import mock

from experience_core import __version__
from experience_core.adapters.sqlite.connection import transaction
from experience_core.adapters.sqlite.repository import (
    AuditEventRecord,
    AuditRepository,
)
from experience_core.application.config import ENV_DATA_DIR
from experience_core.application.storage import StoragePaths, StorageService
from experience_core.cli import EXIT_INVALID_INPUT, EXIT_OK, EXIT_STORAGE_FAILED, main
from experience_core.domain.storage import SubjectKind
from tests.support.temp_dirs import change_cwd, temp_work_dir

_NOW = "2026-09-15T00:00:00+00:00"


class _CliRun:
    """一次 CLI 调用的捕获结果。"""

    def __init__(self, exit_code: int, stdout: str, stderr: str) -> None:
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr


def run_cli(argv: list[str], *, env_overrides: Mapping[str, str] | None = None) -> _CliRun:
    """在隔离的 stdout/stderr 与受控环境变量上运行入口，返回退出码与输出。

    入口按设计读取真实 ``os.environ``，所以测试先清空环境，再只注入本用例显式声明
    的变量；否则结果会随开发机环境变化（docs/PYTHON_STYLE.md 第 5 节：测试不依赖环境）。
    """
    out, err = io.StringIO(), io.StringIO()
    environment = dict(env_overrides or {})
    with (
        mock.patch.dict(os.environ, environment, clear=True),
        redirect_stdout(out),
        redirect_stderr(err),
    ):
        code = main(argv)
    return _CliRun(code, out.getvalue(), err.getvalue())


class CliInfoTest(unittest.TestCase):
    def test_info_reports_version_and_config(self) -> None:
        with temp_work_dir() as base, change_cwd(base):
            result = run_cli(["info"])
        self.assertEqual(result.exit_code, EXIT_OK)
        self.assertIn(__version__, result.stdout)
        self.assertIn("有效配置：", result.stdout)

    def test_info_uses_default_data_dir_without_creating_it(self) -> None:
        with temp_work_dir() as base, change_cwd(base):
            result = run_cli(["info"])
            self.assertEqual(result.exit_code, EXIT_OK)
            self.assertFalse((base / "data").exists())

    def test_version_flag_exits_with_zero(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out), self.assertRaises(SystemExit) as raised:
            main(["--version"])
        self.assertEqual(raised.exception.code, 0)
        self.assertIn(__version__, out.getvalue())


class CliConfigShowTest(unittest.TestCase):
    def test_config_show_reports_explicit_data_dir(self) -> None:
        with temp_work_dir() as base, change_cwd(base):
            target = base / "explicit"
            result = run_cli(["config", "show", "--data-dir", str(target)])
        self.assertEqual(result.exit_code, EXIT_OK)
        self.assertIn(str(target), result.stdout)

    def test_config_show_prefers_flag_over_environment(self) -> None:
        with temp_work_dir() as base, change_cwd(base):
            target = base / "flag-wins"
            result = run_cli(
                ["config", "show", "--data-dir", str(target)],
                env_overrides={ENV_DATA_DIR: str(base / "env-loses")},
            )
        self.assertEqual(result.exit_code, EXIT_OK)
        self.assertIn(str(target), result.stdout)
        self.assertNotIn("env-loses", result.stdout)

    def test_environment_variable_used_when_no_flag_given(self) -> None:
        with temp_work_dir() as base, change_cwd(base):
            env_dir = base / "from-env"
            result = run_cli(["config", "show"], env_overrides={ENV_DATA_DIR: str(env_dir)})
        self.assertEqual(result.exit_code, EXIT_OK)
        self.assertIn(str(env_dir), result.stdout)


class CliFailureTest(unittest.TestCase):
    def test_missing_explicit_config_file_returns_input_error_code(self) -> None:
        with temp_work_dir() as base, change_cwd(base):
            result = run_cli(["config", "show", "--config-file", "nope.toml"])
        self.assertEqual(result.exit_code, EXIT_INVALID_INPUT)
        self.assertIn("错误：", result.stderr)
        self.assertEqual(result.stdout, "")

    def test_error_message_is_rendered_in_chinese_prefix(self) -> None:
        with temp_work_dir() as base, change_cwd(base):
            result = run_cli(["config", "show", "--config-file", "nope.toml"])
        # 展示层负责中文提示，业务分支仍依据错误码。
        self.assertTrue(result.stderr.startswith("错误："))

    def test_unexpected_error_is_not_swallowed(self) -> None:
        # 非 ExperienceCoreError 必须继续抛出，不能被转成退出码。
        with (
            mock.patch("experience_core.cli.load_config", side_effect=RuntimeError("boom")),
            self.assertRaises(RuntimeError),
        ):
            main(["info"])

    def test_missing_subcommand_exits_with_argparse_code(self) -> None:
        with self.assertRaises(SystemExit) as raised:
            main([])
        self.assertEqual(raised.exception.code, 2)

    def test_empty_data_dir_argument_is_rejected(self) -> None:
        # 回归：Path("") 会规范化为 "."，空参数曾静默变成当前目录并返回成功。
        with temp_work_dir() as base, change_cwd(base):
            with self.assertRaises(SystemExit) as raised:
                main(["config", "show", "--data-dir", ""])
        self.assertEqual(raised.exception.code, 2)

    def test_whitespace_data_dir_argument_is_rejected(self) -> None:
        with temp_work_dir() as base, change_cwd(base):
            with self.assertRaises(SystemExit) as raised:
                main(["config", "show", "--data-dir", "   "])
        self.assertEqual(raised.exception.code, 2)

    def test_empty_config_file_argument_is_rejected(self) -> None:
        with temp_work_dir() as base, change_cwd(base):
            with self.assertRaises(SystemExit) as raised:
                main(["config", "show", "--config-file", ""])
        self.assertEqual(raised.exception.code, 2)


class CliStoreTest(unittest.TestCase):
    """存储子命令通过真实入口操作真实磁盘数据库。"""

    def test_store_init_creates_database_and_reports_version(self) -> None:
        with temp_work_dir() as base, change_cwd(base):
            data_dir = base / "data"
            result = run_cli(["store", "init", "--data-dir", str(data_dir)])
            self.assertEqual(result.exit_code, EXIT_OK)
            self.assertTrue((data_dir / "experience_core.db").is_file())
            self.assertIn("schema 版本", result.stdout)

    def test_store_init_is_idempotent_through_cli(self) -> None:
        with temp_work_dir() as base, change_cwd(base):
            data_dir = base / "data"
            first = run_cli(["store", "init", "--data-dir", str(data_dir)])
            second = run_cli(["store", "init", "--data-dir", str(data_dir)])
        self.assertEqual(first.exit_code, EXIT_OK)
        self.assertEqual(second.exit_code, EXIT_OK)
        self.assertIn("本次应用迁移：0 个", second.stdout)

    def test_store_status_reports_counts_and_resolvable_text(self) -> None:
        with temp_work_dir() as base, change_cwd(base):
            data_dir = base / "data"
            run_cli(["store", "init", "--data-dir", str(data_dir)])
            result = run_cli(["store", "status", "--data-dir", str(data_dir)])
        self.assertEqual(result.exit_code, EXIT_OK)
        self.assertIn("源版本：0", result.stdout)
        self.assertIn("原文引用全部可解析", result.stdout)

    def test_store_status_on_missing_database_is_input_error(self) -> None:
        with temp_work_dir() as base, change_cwd(base):
            result = run_cli(["store", "status", "--data-dir", str(base / "absent")])
        self.assertEqual(result.exit_code, EXIT_INVALID_INPUT)
        self.assertIn("错误：", result.stderr)

    def test_store_rejects_empty_data_dir(self) -> None:
        with temp_work_dir() as base, change_cwd(base):
            with self.assertRaises(SystemExit) as raised:
                main(["store", "init", "--data-dir", ""])
        self.assertEqual(raised.exception.code, 2)

    def test_store_init_does_not_create_database_outside_data_dir(self) -> None:
        with temp_work_dir() as base, change_cwd(base):
            data_dir = base / "data"
            run_cli(["store", "init", "--data-dir", str(data_dir)])
            created = sorted(p.name for p in base.iterdir())
        self.assertEqual(created, ["data"])

    def test_store_status_on_corrupt_database_reports_storage_failure(self) -> None:
        # 回归：非 SQLite 文件曾抛出未处理的 sqlite3.DatabaseError（traceback + exit 1），
        # 违反「可预期失败走退出码」的契约。
        # 损坏数据不是「改参数就能解决」的输入问题，因此走存储故障码而不是 2。
        with temp_work_dir() as base, change_cwd(base):
            data_dir = base / "data"
            data_dir.mkdir()
            (data_dir / "experience_core.db").write_bytes(b"definitely not a database")
            result = run_cli(["store", "status", "--data-dir", str(data_dir)])
        self.assertEqual(result.exit_code, EXIT_STORAGE_FAILED)
        self.assertNotEqual(result.exit_code, EXIT_INVALID_INPUT)
        self.assertIn("错误：", result.stderr)

    def test_missing_database_reports_input_error_code(self) -> None:
        # 与上一条对照：库不存在属于输入/配置问题，退出码应可区分。
        with temp_work_dir() as base, change_cwd(base):
            result = run_cli(["store", "status", "--data-dir", str(base / "absent")])
        self.assertEqual(result.exit_code, EXIT_INVALID_INPUT)

    def test_backup_then_restore_round_trip_through_cli(self) -> None:
        with temp_work_dir() as base, change_cwd(base):
            data_dir = base / "data"
            backup_dir = base / "backup"
            restored = base / "restored"
            self.assertEqual(
                run_cli(["store", "init", "--data-dir", str(data_dir)]).exit_code, EXIT_OK
            )
            backed_up = run_cli(
                ["store", "backup", "--data-dir", str(data_dir), "--to", str(backup_dir)]
            )
            self.assertEqual(backed_up.exit_code, EXIT_OK)
            self.assertIn("已备份到", backed_up.stdout)

            result = run_cli(
                [
                    "store",
                    "restore",
                    "--data-dir",
                    str(data_dir),
                    "--from",
                    str(backup_dir),
                    "--to",
                    str(restored),
                ]
            )
            self.assertEqual(result.exit_code, EXIT_OK)
            self.assertIn("已恢复到", result.stdout)
            self.assertIn("原文引用全部可解析", result.stdout)
            # 断言要在临时目录仍存在时进行。
            self.assertTrue((restored / "experience_core.db").is_file())

    def test_restore_into_current_data_directory_is_rejected(self) -> None:
        # 恢复到当前数据目录内部等于就地覆盖正在使用的库，必须拒绝。
        with temp_work_dir() as base, change_cwd(base):
            data_dir = base / "data"
            backup_dir = base / "backup"
            run_cli(["store", "init", "--data-dir", str(data_dir)])
            run_cli(["store", "backup", "--data-dir", str(data_dir), "--to", str(backup_dir)])
            result = run_cli(
                [
                    "store",
                    "restore",
                    "--data-dir",
                    str(data_dir),
                    "--from",
                    str(backup_dir),
                    "--to",
                    str(data_dir / "inner"),
                ]
            )
        self.assertEqual(result.exit_code, EXIT_INVALID_INPUT)
        self.assertIn("错误：", result.stderr)

    def test_history_exposes_a_usable_continuation_marker(self) -> None:
        # 分页契约必须在真实入口可用：输出给出继续标记，且该标记能被回传读取。
        with temp_work_dir() as base, change_cwd(base):
            data_dir = base / "data"
            run_cli(["store", "init", "--data-dir", str(data_dir)])
            self._write_events(data_dir, count=3, subject_id="src-1")
            first = run_cli(
                [
                    "store",
                    "history",
                    "--data-dir",
                    str(data_dir),
                    "--kind",
                    "source",
                    "--subject-id",
                    "src-1",
                    "--limit",
                    "2",
                ]
            )
            self.assertEqual(first.exit_code, EXIT_OK)
            self.assertIn("--after", first.stdout)
            marker = first.stdout.split("--after", 1)[1].strip().rstrip("）")
            second = run_cli(
                [
                    "store",
                    "history",
                    "--data-dir",
                    str(data_dir),
                    "--kind",
                    "source",
                    "--subject-id",
                    "src-1",
                    "--limit",
                    "2",
                    "--after",
                    marker,
                ]
            )
        self.assertEqual(second.exit_code, EXIT_OK)
        # 第二页只剩最后一条（r3），且不再给出继续标记。
        self.assertIn("r3", second.stdout)
        self.assertNotIn("--after", second.stdout)

    def test_history_does_not_leak_original_text(self) -> None:
        with temp_work_dir() as base, change_cwd(base):
            data_dir = base / "data"
            run_cli(["store", "init", "--data-dir", str(data_dir)])
            self._write_events(data_dir, count=1, subject_id="src-1", detail="机密正文标记")
            result = run_cli(
                [
                    "store",
                    "history",
                    "--data-dir",
                    str(data_dir),
                    "--kind",
                    "source",
                    "--subject-id",
                    "src-1",
                ]
            )
        self.assertEqual(result.exit_code, EXIT_OK)
        self.assertIn("机密正文标记", result.stdout)  # detail 是审计摘要，非原文
        self.assertNotIn("原始文件内容", result.stdout)

    def test_import_scan_then_run_through_cli(self) -> None:
        """导入入口端到端：清点 → 登记 → 续跑，并核对对账与统计。"""
        with temp_work_dir() as base, change_cwd(base):
            data_dir = base / "data"
            sources = base / "sources"
            sources.mkdir()
            (sources / "a.md").write_bytes("普通笔记\n重要：记住这条\n".encode())
            (sources / "b.md").write_bytes("第二份\n".encode())
            (sources / "secret.md").write_bytes(b"api_key = sk-abcdef1234567890\n")
            (sources / "x.bin").write_bytes(b"\x00\x01")

            run_cli(["store", "init", "--data-dir", str(data_dir)])
            scanned = run_cli(
                ["import", "scan", "--data-dir", str(data_dir), "--root", str(sources)]
            )
            self.assertEqual(scanned.exit_code, EXIT_OK)
            self.assertIn("分类合计", scanned.stdout)
            self.assertIn("x.bin", scanned.stdout, "不支持的来源必须可见")
            batch_id = scanned.stdout.split("批次：", 1)[1].splitlines()[0].strip()

            first = run_cli(["import", "run", "--data-dir", str(data_dir), "--batch-id", batch_id])
            self.assertEqual(first.exit_code, EXIT_OK)
            self.assertIn("受限未登记 1", first.stdout)
            self.assertIn("模型调用 0", first.stdout)

            # 续跑：不重复写入。
            second = run_cli(["import", "run", "--data-dir", str(data_dir), "--batch-id", batch_id])
            self.assertEqual(second.exit_code, EXIT_OK)
            self.assertIn("新增 0", second.stdout)

            shown = run_cli(["import", "show", "--data-dir", str(data_dir), "--batch-id", batch_id])
            self.assertEqual(shown.exit_code, EXIT_OK)
            self.assertIn("分类合计", shown.stdout)

            service = StorageService(StoragePaths(data_dir=data_dir))
            with service.open() as connection:
                sources_count = connection.raw.execute("SELECT count(*) FROM source").fetchone()[0]
        # 受限项不登记，因此只有两份普通来源。
        self.assertEqual(sources_count, 2)

    def test_import_scan_requires_a_root(self) -> None:
        # argparse 在解析阶段就拒绝缺少必填参数，并以 SystemExit(2) 结束进程——
        # 这是 argparse 的标准行为，不会进入 _run，因此在这里按 SystemExit 断言。
        with temp_work_dir() as base, change_cwd(base):
            with self.assertRaises(SystemExit) as raised:
                run_cli(["import", "scan", "--data-dir", str(base / "data")])
        self.assertEqual(raised.exception.code, EXIT_INVALID_INPUT)

    def test_import_run_rejects_unknown_batch(self) -> None:
        with temp_work_dir() as base, change_cwd(base):
            data_dir = base / "data"
            run_cli(["store", "init", "--data-dir", str(data_dir)])
            result = run_cli(["import", "run", "--data-dir", str(data_dir), "--batch-id", "nope"])
        self.assertEqual(result.exit_code, EXIT_INVALID_INPUT)
        self.assertIn("错误：", result.stderr)

    def test_import_scan_does_not_create_sources(self) -> None:
        with temp_work_dir() as base, change_cwd(base):
            data_dir = base / "data"
            sources = base / "sources"
            sources.mkdir()
            (sources / "a.md").write_bytes("正文\n".encode())
            run_cli(["store", "init", "--data-dir", str(data_dir)])
            run_cli(["import", "scan", "--data-dir", str(data_dir), "--root", str(sources)])
            service = StorageService(StoragePaths(data_dir=data_dir))
            with service.open() as connection:
                count = connection.raw.execute("SELECT count(*) FROM source").fetchone()[0]
        self.assertEqual(count, 0, "清点不得写入来源")

    def test_import_restricted_lists_metadata_without_body(self) -> None:
        with temp_work_dir() as base, change_cwd(base):
            data_dir = base / "data"
            sources = base / "sources"
            sources.mkdir()
            (sources / "secret.md").write_bytes(b"api_key = sk-abcdef1234567890\n")
            run_cli(["store", "init", "--data-dir", str(data_dir)])
            scanned = run_cli(
                ["import", "scan", "--data-dir", str(data_dir), "--root", str(sources)]
            )
            batch_id = scanned.stdout.split("批次：", 1)[1].splitlines()[0].strip()
            run_cli(["import", "run", "--data-dir", str(data_dir), "--batch-id", batch_id])
            listed = run_cli(
                ["import", "restricted", "--data-dir", str(data_dir), "--batch-id", batch_id]
            )
        self.assertEqual(listed.exit_code, EXIT_OK)
        self.assertIn("受限中", listed.stdout)
        self.assertNotIn("sk-abcdef1234567890", listed.stdout, "清单不得回显受限正文")

    def test_import_decide_releases_a_misreport(self) -> None:
        with temp_work_dir() as base, change_cwd(base):
            data_dir = base / "data"
            sources = base / "sources"
            sources.mkdir()
            (sources / "secret.md").write_bytes(b"api_key = sk-abcdef1234567890\n")
            run_cli(["store", "init", "--data-dir", str(data_dir)])
            scanned = run_cli(
                ["import", "scan", "--data-dir", str(data_dir), "--root", str(sources)]
            )
            batch_id = scanned.stdout.split("批次：", 1)[1].splitlines()[0].strip()
            run_cli(["import", "run", "--data-dir", str(data_dir), "--batch-id", batch_id])
            listed = run_cli(
                ["import", "restricted", "--data-dir", str(data_dir), "--batch-id", batch_id]
            )
            line = next(row for row in listed.stdout.splitlines() if row.startswith("  rst-"))
            restricted_id = line.split()[0]

            decided = run_cli(
                [
                    "import",
                    "decide",
                    "--data-dir",
                    str(data_dir),
                    "--restricted-id",
                    restricted_id,
                    "--decision",
                    "release",
                    "--reason",
                    "确认是文档示例",
                ]
            )
            after = run_cli(
                ["import", "restricted", "--data-dir", str(data_dir), "--batch-id", batch_id]
            )
        self.assertEqual(decided.exit_code, EXIT_OK)
        self.assertIn("已解除误报", decided.stdout)
        self.assertIn("确认是文档示例", decided.stdout)
        self.assertIn("已解除", after.stdout)

    def test_import_decide_requires_a_reason(self) -> None:
        # --reason 为必填；argparse 在解析阶段拒绝，以 SystemExit(2) 结束。
        with temp_work_dir() as base, change_cwd(base):
            data_dir = base / "data"
            run_cli(["store", "init", "--data-dir", str(data_dir)])
            with self.assertRaises(SystemExit) as raised:
                run_cli(
                    [
                        "import",
                        "decide",
                        "--data-dir",
                        str(data_dir),
                        "--restricted-id",
                        "rst-x",
                        "--decision",
                        "release",
                    ]
                )
        self.assertEqual(raised.exception.code, EXIT_INVALID_INPUT)

    def test_import_restrict_source_marks_an_ordinary_source(self) -> None:
        with temp_work_dir() as base, change_cwd(base):
            data_dir = base / "data"
            sources = base / "sources"
            sources.mkdir()
            (sources / "ordinary.md").write_bytes("看起来普通的正文\n".encode())
            run_cli(["store", "init", "--data-dir", str(data_dir)])
            scanned = run_cli(
                ["import", "scan", "--data-dir", str(data_dir), "--root", str(sources)]
            )
            batch_id = scanned.stdout.split("批次：", 1)[1].splitlines()[0].strip()
            run_cli(["import", "run", "--data-dir", str(data_dir), "--batch-id", batch_id])

            service = StorageService(StoragePaths(data_dir=data_dir))
            with service.open() as connection:
                row = connection.raw.execute(
                    "SELECT source_id, source_version FROM source"
                ).fetchone()
            source_id, version = str(row["source_id"]), int(row["source_version"])

            result = run_cli(
                [
                    "import",
                    "restrict-source",
                    "--data-dir",
                    str(data_dir),
                    "--source-id",
                    source_id,
                    "--source-version",
                    str(version),
                    "--reason",
                    "内容涉及私人联系方式",
                ]
            )
        self.assertEqual(result.exit_code, EXIT_OK)
        self.assertIn("已设为受限", result.stdout)
        self.assertIn("内容涉及私人联系方式", result.stdout)

    def test_import_restrict_source_requires_a_reason(self) -> None:
        with temp_work_dir() as base, change_cwd(base):
            data_dir = base / "data"
            run_cli(["store", "init", "--data-dir", str(data_dir)])
            with self.assertRaises(SystemExit) as raised:
                run_cli(
                    [
                        "import",
                        "restrict-source",
                        "--data-dir",
                        str(data_dir),
                        "--source-id",
                        "src-x",
                        "--source-version",
                        "1",
                    ]
                )
        self.assertEqual(raised.exception.code, EXIT_INVALID_INPUT)

    def _write_events(
        self, data_dir: Any, *, count: int, subject_id: str, detail: str | None = None
    ) -> None:
        """直接写入审计事件，用于验证历史读取入口；不经过业务用例。"""
        service = StorageService(StoragePaths(data_dir=data_dir))
        with service.open() as connection, transaction(connection.raw):
            for index in range(1, count + 1):
                AuditRepository(connection.raw).add_event(
                    AuditEventRecord(
                        event_id=f"legacy-{index}",
                        occurred_at=_NOW,
                        action="legacy",
                        subject_kind=SubjectKind.SOURCE,
                        subject_id=subject_id,
                        subject_version=index,
                        detail=detail,
                    )
                )


if __name__ == "__main__":
    unittest.main()
