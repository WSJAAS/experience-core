"""测试辅助：临时目录与工作目录切换。

标准库 ``tempfile.mkdtemp()`` 固定以 0700 创建目录。本项目的开发沙箱拒绝在任何
0700 目录内创建文件，且创建后再 ``os.chmod`` 同样被拒绝，因此 ``TemporaryDirectory``
在该环境下无法写入。这里显式以 0755 创建目录并自行清理，让测试继续使用真实文件
系统，而不是换用内存替身——内存替身无法证明落盘、重启和恢复行为
（docs/CODING_STANDARDS.md 第 5 节：数据库可靠性使用临时磁盘库）。
"""

from __future__ import annotations

import os
import shutil
import tempfile
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

# 新建目录的权限；0755 保证同一沙箱内的写入方都能创建文件。
_DIR_MODE = 0o755


def _default_base() -> Path:
    """返回可写的临时目录根。

    使用系统临时根而不写死个人盘符：在受限环境中它指向沙箱提供的可写目录。
    """
    return Path(tempfile.gettempdir())


@contextmanager
def temp_work_dir(*, base: Path | None = None) -> Iterator[Path]:
    """提供一个空的临时目录，退出时尽力清理。"""
    root = _default_base() if base is None else base
    root.mkdir(parents=True, exist_ok=True)
    work_dir = root / f"ec-test-{uuid.uuid4().hex[:12]}"
    os.mkdir(work_dir, _DIR_MODE)
    try:
        yield work_dir
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


@contextmanager
def change_cwd(target: Path) -> Iterator[Path]:
    """临时切换当前工作目录；无论是否抛异常都恢复原目录。"""
    previous = Path.cwd()
    os.chdir(target)
    try:
        yield target
    finally:
        os.chdir(previous)
