"""Experience Core：人类与不同 AI 共用的经验资产库。

本包按 domain / application / adapters 分层，由入口负责组装依赖。
导入本包不读取私人资料、不联网、不访问数据库。
"""

from __future__ import annotations

__all__ = ["__version__"]

# 与 pyproject.toml 的 [project].version 保持一致；安装后以分发元数据为准。
__version__ = "0.1.0.dev0"
