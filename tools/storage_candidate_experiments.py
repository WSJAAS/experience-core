"""存储候选方案的合成实验脚本（S1-01.2 决策门槛证据）。

对应 [实验记录](../../docs/research/S1_01_2_STORAGE_CANDIDATE.md)：本脚本生成该记录
引用的全部观察结果，使候选方案的取舍可被重新执行核对，而不是只留下文本结论。

只使用合成数据与临时目录中的真实磁盘数据库；不联网、不读取私人资料、不调用模型。

临时目录复用 `tests/support/temp_dirs.py` 的创建方式：标准库 `tempfile.mkdtemp()`
固定以 0700 建目录，在本项目的开发沙箱内无法写入，因此显式以 0755 创建。

运行：
    & .\\.venv\\Scripts\\python.exe tools/storage_candidate_experiments.py
退出码 0 表示实验全部完成；1 表示出现未预期失败。
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import sys
import tempfile
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

# 本脚本不修改 sys.path，也不跨包导入测试夹具：规范要求显式绝对导入且不靠改动
# 导入路径解决包组织问题（docs/PYTHON_STYLE.md 第 2 节）。因此自带最小临时目录逻辑。
_DIRECTORY_MODE = 0o755


@contextmanager
def _scratch_directory() -> Iterator[Path]:
    """提供一个可写的临时工作目录。

    不使用 ``tempfile.mkdtemp()``：它固定以 0700 建目录，在受限开发沙箱内无法写入。
    本脚本独立运行，因此自行以 0755 创建，不依赖测试目录下的夹具。
    """
    root = Path(tempfile.gettempdir())
    root.mkdir(parents=True, exist_ok=True)
    work_dir = root / f"ec-candidate-{uuid.uuid4().hex[:12]}"
    os.mkdir(work_dir, _DIRECTORY_MODE)
    try:
        yield work_dir
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def _fresh_database(base: Path, name: str) -> Path:
    path = base / name
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(f"{path}{suffix}")
        if candidate.exists():
            candidate.unlink()
    return path


def experiment_foreign_keys(base: Path) -> None:
    """外键是连接级设置，且事务内设置无效。"""
    print("1. FK enforcement is PER-CONNECTION")
    path = _fresh_database(base, "fk.db")
    first = sqlite3.connect(path)
    first.execute("PRAGMA foreign_keys=ON")
    print("   conn with pragma:", first.execute("PRAGMA foreign_keys").fetchone()[0])
    second = sqlite3.connect(path)
    print("   conn WITHOUT pragma:", second.execute("PRAGMA foreign_keys").fetchone()[0])
    first.close()
    second.close()

    print("   inside an explicit txn (known no-op):")
    connection = sqlite3.connect(path, isolation_level=None)
    connection.execute("BEGIN IMMEDIATE")
    connection.execute("PRAGMA foreign_keys=ON")
    print("     inside txn ->", connection.execute("PRAGMA foreign_keys").fetchone()[0])
    connection.execute("ROLLBACK")
    connection.execute("PRAGMA foreign_keys=ON")
    print("     outside txn ->", connection.execute("PRAGMA foreign_keys").fetchone()[0])
    connection.close()


def experiment_default_isolation(base: Path) -> None:
    """默认隐式事务模式把 DDL 留在事务外。"""
    print("2. default isolation_level")
    path = _fresh_database(base, "iso.db")
    connection = sqlite3.connect(path)
    print("   isolation_level:", repr(connection.isolation_level))
    connection.execute("CREATE TABLE t(x)")
    print("   after DDL in_transaction:", connection.in_transaction, "(DDL is outside the txn)")
    connection.execute("INSERT INTO t VALUES (1)")
    print("   after INSERT in_transaction:", connection.in_transaction)
    connection.close()


def experiment_migration_atomicity(base: Path) -> None:
    """每个迁移版本在一个事务内，user_version 参与事务因而可回滚。"""
    print("3. migration atomicity and user_version rollback")
    path = _fresh_database(base, "mig.db")
    connection = sqlite3.connect(path, isolation_level=None)
    connection.execute("PRAGMA foreign_keys=ON")
    try:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("CREATE TABLE ok(x INTEGER NOT NULL) STRICT")
        connection.execute("CREATE TABLE ok(x INTEGER NOT NULL) STRICT")  # duplicate -> error
        connection.execute("COMMIT")
    except sqlite3.OperationalError as exc:
        print("   error:", exc)
        connection.execute("ROLLBACK")
    tables = connection.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    print("   tables after failed migration:", tables)
    print(
        "   user_version after rollback:", connection.execute("PRAGMA user_version").fetchone()[0]
    )

    connection.execute("BEGIN IMMEDIATE")
    connection.execute("CREATE TABLE t(x)")
    connection.execute("PRAGMA user_version=5")
    print("   inside txn user_version:", connection.execute("PRAGMA user_version").fetchone()[0])
    connection.execute("ROLLBACK")
    print(
        "   after rollback user_version:", connection.execute("PRAGMA user_version").fetchone()[0]
    )
    connection.close()


def experiment_foreign_key_rollback(base: Path) -> None:
    """外键违规可干净回滚。"""
    print("4. FK violation rolls back cleanly")
    path = _fresh_database(base, "fk2.db")
    connection = sqlite3.connect(path, isolation_level=None)
    connection.execute("PRAGMA foreign_keys=ON")
    connection.execute("CREATE TABLE parent(id INTEGER PRIMARY KEY) STRICT")
    connection.execute(
        "CREATE TABLE child(id INTEGER PRIMARY KEY, pid INTEGER NOT NULL "
        "REFERENCES parent(id)) STRICT"
    )
    try:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("INSERT INTO child(id,pid) VALUES (1, 999)")
        connection.execute("COMMIT")
    except sqlite3.IntegrityError as exc:
        print("   IntegrityError:", exc)
        connection.execute("ROLLBACK")
    print("   child rows:", connection.execute("SELECT count(*) FROM child").fetchone()[0])
    print("   foreign_key_check:", connection.execute("PRAGMA foreign_key_check").fetchall())
    connection.close()


def experiment_wal_and_locking(base: Path) -> None:
    """WAL 让读不阻塞写；并发写竞争表现为可预期的失败。

    写锁竞争必须在**写事务仍打开时**测量；提交后再测会得到错误结论。
    """
    print("5. WAL, concurrency and locking")
    path = _fresh_database(base, "wal.db")
    writer = sqlite3.connect(path, isolation_level=None, timeout=5.0)
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("CREATE TABLE t(x)")
    writer.execute("BEGIN IMMEDIATE")
    writer.execute("INSERT INTO t VALUES (1)")

    reader = sqlite3.connect(path, isolation_level=None, timeout=5.0)
    print("   reader mid-write-txn:", reader.execute("SELECT count(*) FROM t").fetchone()[0])
    reader.close()

    # 写事务仍然打开：第二个写者应被阻塞而不是拿到锁。
    second = sqlite3.connect(path, isolation_level=None, timeout=0.2)
    started = time.monotonic()
    try:
        second.execute("BEGIN IMMEDIATE")
        print("   second writer unexpectedly acquired the lock (unexpected)")
    except sqlite3.OperationalError as exc:
        print(f"   second writer blocked -> {exc} after {time.monotonic() - started:.2f}s")
    second.close()

    writer.execute("COMMIT")
    reader = sqlite3.connect(path, isolation_level=None, timeout=5.0)
    print("   reader after commit:", reader.execute("SELECT count(*) FROM t").fetchone()[0])
    reader.close()
    writer.close()


def experiment_strict_tables(base: Path) -> None:
    """STRICT 表在数据库层拒绝类型错误，并支持复合外键。"""
    print("6. STRICT tables, composite keys and null FKs")
    path = _fresh_database(base, "strict.db")
    connection = sqlite3.connect(path, isolation_level=None)
    connection.execute("PRAGMA foreign_keys=ON")
    connection.execute(
        "CREATE TABLE parent(a TEXT NOT NULL, b INTEGER NOT NULL, PRIMARY KEY (a, b)) STRICT"
    )
    connection.execute(
        "CREATE TABLE child(id TEXT PRIMARY KEY, a TEXT, b INTEGER, "
        "FOREIGN KEY (a, b) REFERENCES parent(a, b)) STRICT"
    )
    try:
        connection.execute("INSERT INTO child VALUES ('c1','x',1)")
        print("   orphan rejected: False (unexpected)")
    except sqlite3.IntegrityError as exc:
        print("   orphan rejected:", exc)
    connection.execute("INSERT INTO parent VALUES ('x',1)")
    connection.execute("INSERT INTO child VALUES ('c1','x',1)")
    print(
        "   valid child accepted:", connection.execute("SELECT count(*) FROM child").fetchone()[0]
    )
    connection.execute("INSERT INTO child VALUES ('c2', NULL, NULL)")
    print(
        "   null-FK row accepted:",
        connection.execute("SELECT count(*) FROM child WHERE a IS NULL").fetchone()[0],
    )
    try:
        connection.execute("INSERT INTO parent VALUES ('y','not-int')")
        print("   wrong type rejected: False (unexpected)")
    except sqlite3.IntegrityError as exc:
        print("   wrong type rejected:", exc)
    connection.close()


def experiment_text_store(base: Path) -> None:
    """原文落盘：原子替换与目录包含校验。"""
    print("7. original text: atomic replace and containment")
    root = base / "text-root"
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True)
    staging = root / "_staging"
    staging.mkdir()
    temporary = staging / "a.part"
    temporary.write_bytes(b"payload")
    destination = root / "ab" / "a.bin"
    destination.parent.mkdir(parents=True)

    os.replace(temporary, destination)
    print(
        "   atomic replace ok:",
        destination.read_bytes(),
        "staging consumed:",
        not temporary.exists(),
    )
    resolved_root = root.resolve()
    for candidate in ("ab/a.bin", "../escape.txt", "ab/../../escape.txt"):
        target = (resolved_root / candidate).resolve()
        print(f"   {candidate!r:22} inside_root={target.is_relative_to(resolved_root)}")


def main() -> int:
    print("SQLite storage candidate experiments (synthetic data only)")
    print("python", sys.version.split()[0], "sqlite", sqlite3.sqlite_version)
    with _scratch_directory() as base:
        experiment_foreign_keys(base)
        experiment_default_isolation(base)
        experiment_migration_atomicity(base)
        experiment_foreign_key_rollback(base)
        experiment_wal_and_locking(base)
        experiment_strict_tables(base)
        experiment_text_store(base)
    print("all experiments completed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
