"""跨桌面测试复用的最小环境隔离。

Python 3.14.7 + Tcl/Tk 9.0.4 在清空整个进程环境后，会在 update、tkraise 等
Tcl 操作中触发 access violation。桌面测试只需移除自身会读取的模型变量，
保留 Windows/Tk 所需的其余进程环境。
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from unittest import mock

_DESKTOP_ENVIRONMENT_KEYS = ("DEEPSEEK_API_KEY", "DEEPSEEK_MODEL")


@contextmanager
def isolated_desktop_environment() -> Iterator[None]:
    """移除桌面实际读取的模型环境变量，其余进程环境保留并在退出时恢复。"""
    with mock.patch.dict(os.environ):
        for key in _DESKTOP_ENVIRONMENT_KEYS:
            os.environ.pop(key, None)
        yield
