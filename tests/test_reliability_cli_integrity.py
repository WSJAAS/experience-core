"""CLI 可靠性回归：正文换行保真与 knowledge/skill 共用存储预检。

只用临时磁盘库与合成文本，并通过真实子进程调用公开入口。测试分别覆盖：

- ``knowledge submit`` 必须按 UTF-8 原文保存 CRLF 与混合换行，读回不得归一化；
- 损坏结构、迁移版本矛盾必须在业务读写前以 ``STORAGE_FAILED`` 失败；
- 完整旧版本库不被强制升级，也不因不是最新版被预检误拒；
- 失败后不新增正式状态。
"""

from __future__ import annotations

import json
import subprocess
import sys
import unittest
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from experience_core.adapters.sqlite import schema
from experience_core.adapters.sqlite.connection import connect_database
from experience_core.application.storage import StoragePaths, StorageService
from tests.support.temp_dirs import temp_work_dir

_MODULE = ["-m", "experience_core.cli"]
_NOW = "2026-11-06T00:00:00+00:00"
_STATE_TABLES = (
    "source",
    "asset",
    "asset_revision",
    "knowledge_entry",
    "audit_event",
    "idempotency_record",
)


@dataclass(frozen=True)
class _Result:
    code: int
    stdout: str
    stderr: str

    def json(self) -> dict[str, object]:
        lines = [line for line in self.stdout.splitlines() if line.strip()]
        if len(lines) != 1:
            raise AssertionError(f"stdout 应恰有一行 JSON，实际为 {self.stdout!r}")
        parsed = json.loads(lines[0])
        if not isinstance(parsed, dict):
            raise AssertionError("stdout 必须返回 JSON 对象")
        return parsed


def _run(*argv: str) -> _Result:
    completed = subprocess.run(
        [sys.executable, *_MODULE, *argv],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    return _Result(completed.returncode, completed.stdout, completed.stderr)


class CliIntegrityTest(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = temp_work_dir()
        self.work_dir = self._temp.__enter__()
        self.data_dir = self.work_dir / "合成 磁盘库"
        self.storage = StorageService(StoragePaths(self.data_dir))
        initialized = _run("store", "init", "--data-dir", str(self.data_dir))
        self.assertEqual(initialized.code, 0, initialized.stderr)

    def tearDown(self) -> None:
        self._temp.__exit__(None, None, None)

    def run_knowledge(self, command: str, *arguments: str, data_dir: Path | None = None) -> _Result:
        return _run(
            "knowledge",
            command,
            "--data-dir",
            str(self.data_dir if data_dir is None else data_dir),
            "--json",
            *arguments,
        )

    def run_skill(self, command: str, *arguments: str, data_dir: Path | None = None) -> _Result:
        return _run(
            "skill",
            command,
            "--data-dir",
            str(self.data_dir if data_dir is None else data_dir),
            "--json",
            *arguments,
        )

    def submit_body(
        self, asset_id: str, body_file: Path, *, data_dir: Path | None = None
    ) -> _Result:
        return self.run_knowledge(
            "submit",
            "--asset-id",
            asset_id,
            "--partition",
            "personal",
            "--origin",
            "faithful",
            "--title",
            "合成标题",
            "--summary",
            "合成摘要",
            "--source-name",
            "合成材料",
            "--body-file",
            str(body_file),
            data_dir=data_dir,
        )

    def read_knowledge_body(self, asset_id: str, revision: int = 1) -> _Result:
        return self.run_knowledge(
            "read-body",
            "--asset-id",
            asset_id,
            "--revision",
            str(revision),
        )

    def assert_error(self, result: _Result, *, code: int, error_code: str) -> str:
        self.assertEqual(result.code, code, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        payload = result.json()
        self.assertFalse(payload["ok"])
        error = payload["error"]
        assert isinstance(error, dict)
        self.assertEqual(error["code"], error_code)
        message = error["message"]
        assert isinstance(message, str)
        return message

    def state_counts(self) -> tuple[int, ...]:
        with self.storage.open() as connection:
            counts: list[int] = []
            for table in _STATE_TABLES:
                row = connection.raw.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
                if row is None:
                    raise AssertionError(f"无法读取 {table} 计数")
                counts.append(int(row[0]))
            return tuple(counts)

    def create_old_database(self, *, target_version: int) -> Path:
        data_dir = self.work_dir / f"旧版 schema {target_version}"
        data_dir.mkdir(parents=True)
        database_path = StoragePaths(data_dir).database_path
        with closing(connect_database(database_path)) as connection:
            applied = schema.migrate(connection, applied_at=_NOW, target_version=target_version)
        self.assertGreater(applied, 0)
        return data_dir

    def test_knowledge_submit_preserves_crlf_and_mixed_line_endings(self) -> None:
        cases = {
            "crlf": "第一行：合成中文正文\r\n第二行：仍然使用 CRLF\r\n",
            "mixed": "开头使用 CRLF\r\n中间只有 LF\n末尾是单独 CR\r结束",
        }
        for name, expected in cases.items():
            with self.subTest(case=name):
                body_file = self.work_dir / f"{name}.md"
                body_file.write_bytes(expected.encode("utf-8"))
                asset_id = f"k-newline-{name}"
                submitted = self.submit_body(asset_id, body_file)
                self.assertEqual(submitted.code, 0, submitted.stdout + submitted.stderr)
                submit_payload = submitted.json()
                self.assertTrue(submit_payload["ok"])

                read = self.read_knowledge_body(asset_id)
                self.assertEqual(read.code, 0, read.stdout + read.stderr)
                body = read.json()["body"]
                assert isinstance(body, dict)
                self.assertEqual(body["body"], expected)

    def test_invalid_utf8_body_fails_explicitly_without_formal_state(self) -> None:
        before = self.state_counts()
        body_file = self.work_dir / "invalid.md"
        body_file.write_bytes(b"\xff\xfe\x00broken")
        result = self.submit_body("k-invalid-utf8", body_file)
        message = self.assert_error(result, code=2, error_code="INVALID_INPUT")
        self.assertIn("UTF-8", message)
        self.assertEqual(self.state_counts(), before)

    def test_healthy_database_is_usable_by_both_entrypoints(self) -> None:
        index = self.run_knowledge("search-index")
        self.assertEqual(index.code, 0, index.stdout + index.stderr)
        self.assertTrue(index.json()["ok"])
        pending = self.run_skill("list-pending")
        self.assertEqual(pending.code, 0, pending.stdout + pending.stderr)
        self.assertTrue(pending.json()["ok"])

    def test_unrelated_missing_table_fails_before_knowledge_and_skill_reads(self) -> None:
        with self.storage.open() as connection:
            connection.raw.execute("DROP TABLE source_text")

        for label, result in (
            ("knowledge", self.run_knowledge("search-index")),
            ("skill", self.run_skill("list-pending")),
        ):
            with self.subTest(entrypoint=label):
                message = self.assert_error(result, code=3, error_code="STORAGE_FAILED")
                self.assertIn("source_text", message)

    def test_missing_migration_history_fails_without_recreating_private_state(self) -> None:
        with self.storage.open() as connection:
            connection.raw.execute("DROP TABLE schema_migrations")

        result = self.run_knowledge("search-index")
        self.assert_error(result, code=3, error_code="STORAGE_FAILED")
        with self.storage.open() as connection:
            table = connection.raw.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_migrations'"
            ).fetchone()
        self.assertIsNone(table)

    def test_version_history_mismatch_fails_read_without_new_formal_state(self) -> None:
        with self.storage.open() as connection:
            connection.raw.execute("PRAGMA user_version=999")
        before = self.state_counts()

        read = self.run_knowledge("search-index")
        read_message = self.assert_error(read, code=3, error_code="STORAGE_FAILED")
        self.assertIn("user_version", read_message)
        self.assertIn("999", read_message)
        self.assertEqual(self.state_counts(), before)

    def test_version_history_mismatch_fails_write_without_new_formal_state(self) -> None:
        with self.storage.open() as connection:
            connection.raw.execute("PRAGMA user_version=999")
        before = self.state_counts()

        body_file = self.work_dir / "write-after-mismatch.md"
        body_file.write_bytes("不应写入的合成正文".encode())
        write = self.submit_body("k-blocked-write", body_file)
        write_message = self.assert_error(write, code=3, error_code="STORAGE_FAILED")
        self.assertIn("user_version", write_message)
        self.assertIn("999", write_message)
        self.assertEqual(self.state_counts(), before)

    def test_complete_older_schemas_are_readable_and_not_auto_upgraded(self) -> None:
        v12_data = self.create_old_database(target_version=12)
        pending = self.run_skill("list-pending", data_dir=v12_data)
        self.assertEqual(pending.code, 0, pending.stdout + pending.stderr)

        target_version = 15
        self.assertLess(target_version, schema.LATEST_SCHEMA_VERSION)
        v15_data = self.create_old_database(target_version=target_version)
        index = self.run_knowledge("search-index", data_dir=v15_data)
        self.assertEqual(index.code, 0, index.stdout + index.stderr)

        for data_dir, version in ((v12_data, 12), (v15_data, target_version)):
            with self.subTest(version=version):
                old_storage = StorageService(StoragePaths(data_dir))
                with old_storage.open() as connection:
                    version_row = connection.raw.execute("PRAGMA user_version").fetchone()
                if version_row is None:
                    raise AssertionError("无法读取旧库 user_version")
                self.assertEqual(int(version_row[0]), version)


if __name__ == "__main__":
    unittest.main()
