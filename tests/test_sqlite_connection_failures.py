"""用合成磁盘库验证 SQLite 连接故障的分类、诊断与资源关闭。"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing
from pathlib import Path

from experience_core.adapters.sqlite.connection import connect_database
from experience_core.application.storage import StoragePaths, StorageService
from experience_core.errors import ErrorCode, StorageFailedError
from tests.support.temp_dirs import temp_work_dir


def _seed_database(path: Path, *, wal: bool = True) -> None:
    with closing(sqlite3.connect(path, isolation_level=None)) as connection:
        connection.execute("PRAGMA journal_mode=WAL" if wal else "PRAGMA journal_mode=DELETE")
        connection.execute("CREATE TABLE synthetic (value TEXT NOT NULL)")
        connection.execute("INSERT INTO synthetic VALUES ('kept')")


class SqliteConnectionFailureTest(unittest.TestCase):
    def test_directory_database_path_reports_open_failure_with_sqlite_cause(self) -> None:
        with temp_work_dir() as directory:
            path = directory / "directory.db"
            path.mkdir()
            with self.assertRaises(StorageFailedError) as caught:
                connect_database(path, busy_timeout_ms=0)
            self.assertEqual(caught.exception.code, ErrorCode.STORAGE_FAILED)
            self.assertIn("打开 SQLite 连接失败", str(caught.exception))
            self.assertIn("SQLITE_CANTOPEN", str(caught.exception))
            self.assertIn("unable to open database file", str(caught.exception))
            cause = caught.exception.__cause__
            self.assertIsInstance(cause, sqlite3.OperationalError)
            assert isinstance(cause, sqlite3.OperationalError)
            self.assertEqual(cause.sqlite_errorcode & 0xFF, sqlite3.SQLITE_CANTOPEN)
            self.assertTrue(path.is_dir())
            self.assertEqual(list(path.iterdir()), [])

    def test_unopenable_wal_file_reports_configuration_failure_and_preserves_database(self) -> None:
        with temp_work_dir() as directory:
            path = directory / "synthetic.db"
            _seed_database(path)
            blocker = path.with_name(path.name + "-wal")
            blocker.mkdir()
            before = path.read_bytes()

            with self.assertRaises(StorageFailedError) as caught:
                connect_database(path, busy_timeout_ms=0)
            self.assertEqual(caught.exception.code, ErrorCode.STORAGE_FAILED)
            self.assertIn("配置 SQLite 连接失败", str(caught.exception))
            self.assertIn("SQLITE_CANTOPEN", str(caught.exception))
            self.assertIn("unable to open database file", str(caught.exception))
            self.assertNotIn("not a usable SQLite database", str(caught.exception))
            cause = caught.exception.__cause__
            self.assertIsInstance(cause, sqlite3.OperationalError)
            assert isinstance(cause, sqlite3.OperationalError)
            self.assertEqual(cause.sqlite_errorcode & 0xFF, sqlite3.SQLITE_CANTOPEN)
            self.assertEqual(path.read_bytes(), before)

            # Windows 不允许移动仍由 SQLite 持有的数据库；保留异常引用时也须已关闭连接。
            moved = directory / "reopened.db"
            path.rename(moved)
            blocker.rmdir()
            with closing(connect_database(moved, busy_timeout_ms=0)) as reopened:
                self.assertEqual(
                    reopened.execute("SELECT value FROM synthetic").fetchone()[0], "kept"
                )

    def test_locked_database_reports_configuration_failure_instead_of_damage(self) -> None:
        with temp_work_dir() as directory:
            path = directory / "locked.db"
            _seed_database(path, wal=False)
            with closing(sqlite3.connect(path, isolation_level=None)) as blocker:
                blocker.execute("BEGIN EXCLUSIVE")
                try:
                    with self.assertRaises(StorageFailedError) as caught:
                        connect_database(path, busy_timeout_ms=0)
                    self.assertEqual(caught.exception.code, ErrorCode.STORAGE_FAILED)
                    self.assertIn("配置 SQLite 连接失败", str(caught.exception))
                    self.assertIn("SQLITE_BUSY (5)", str(caught.exception))
                    self.assertIn("database is locked", str(caught.exception))
                    self.assertNotIn("not a usable SQLite database", str(caught.exception))
                    cause = caught.exception.__cause__
                    self.assertIsInstance(cause, sqlite3.OperationalError)
                    assert isinstance(cause, sqlite3.OperationalError)
                    self.assertEqual(cause.sqlite_errorcode, sqlite3.SQLITE_BUSY)
                finally:
                    blocker.execute("ROLLBACK")
            with closing(connect_database(path, busy_timeout_ms=0)) as reopened:
                self.assertEqual(
                    reopened.execute("SELECT value FROM synthetic").fetchone()[0], "kept"
                )

    def test_non_sqlite_file_preserves_its_bytes_and_reports_original_diagnosis(self) -> None:
        with temp_work_dir() as directory:
            path = directory / "invalid.db"
            original = b"synthetic non-sqlite bytes are not a database"
            path.write_bytes(original)
            with self.assertRaises(StorageFailedError) as caught:
                connect_database(path, busy_timeout_ms=0)
            self.assertEqual(caught.exception.code, ErrorCode.STORAGE_FAILED)
            self.assertIn("SQLITE_NOTADB (26)", str(caught.exception))
            self.assertIn("file is not a database", str(caught.exception))
            cause = caught.exception.__cause__
            self.assertIsInstance(cause, sqlite3.DatabaseError)
            assert isinstance(cause, sqlite3.DatabaseError)
            self.assertEqual(cause.sqlite_errorcode, sqlite3.SQLITE_NOTADB)
            self.assertEqual(path.read_bytes(), original)
            path.rename(directory / "preserved-invalid.db")

    def test_profile_cli_keeps_storage_failure_exit_and_sqlite_configuration_diagnosis(
        self,
    ) -> None:
        with temp_work_dir() as directory:
            paths = StoragePaths(directory / "synthetic-profile")
            StorageService(paths).initialize(now="2026-10-04T00:00:00+00:00")
            blocker = paths.database_path.with_name(paths.database_path.name + "-wal")
            blocker.mkdir()
            argv = [
                sys.executable,
                "-m",
                "experience_core.cli",
                "knowledge",
                "profile",
                "--data-dir",
                str(paths.data_dir),
                "--json",
            ]
            failed = subprocess.run(
                argv, capture_output=True, text=True, encoding="utf-8", check=False, timeout=15
            )
            self.assertEqual(failed.returncode, 3, failed.stderr)
            payload = json.loads(failed.stdout)
            assert isinstance(payload, dict)
            self.assertFalse(payload["ok"])
            error = payload["error"]
            assert isinstance(error, dict)
            self.assertEqual(error["code"], "STORAGE_FAILED")
            self.assertIn("配置 SQLite 连接失败", str(error["message"]))
            self.assertIn("SQLITE_CANTOPEN", str(error["message"]))
            self.assertIn("unable to open database file", str(error["message"]))
            self.assertNotIn("run 'store init'", str(error["message"]))
            self.assertNotIn("Traceback", failed.stderr)

            blocker.rmdir()
            recovered = subprocess.run(
                argv, capture_output=True, text=True, encoding="utf-8", check=False, timeout=15
            )
            self.assertEqual(recovered.returncode, 0, recovered.stderr)
            recovered_payload = json.loads(recovered.stdout)
            assert isinstance(recovered_payload, dict)
            self.assertTrue(recovered_payload["ok"])
