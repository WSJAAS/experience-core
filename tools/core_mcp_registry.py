"""读取人机核心集中维护的本机 stdio MCP 登记表。"""

import math
import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from tools.core_mcp_transport import default_environment


@dataclass(frozen=True)
class LocalServer:
    description: str
    command: list[str]
    cwd: str | None
    env: dict[str, str] | None
    allowed_tools: frozenset[str] | None
    keywords: dict[str, str] = field(default_factory=dict)
    startup_timeout_sec: float = 120.0
    tool_timeout_sec: float = 120.0


def _text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise ValueError(f"{field} 需要非空文本。")
    return value


def _strings(value: object, field: str) -> list[str]:
    if not isinstance(value, list) or not all(
        isinstance(item, str) and "\x00" not in item for item in value
    ):
        raise ValueError(f"{field} 需要字符串数组。")
    return list(value)


def _env_key(key: str) -> str:
    return key.upper() if os.name == "nt" else key


def _environment(fields: dict[str, object], server: str) -> dict[str, str] | None:
    if "env" not in fields and "env_vars" not in fields:
        return None
    value = fields.get("env", {})
    if not isinstance(value, dict):
        raise ValueError(f"{server}.env 需要环境变量表。")
    env = default_environment()
    for key in _strings(fields.get("env_vars", []), f"{server}.env_vars"):
        if not key or "=" in key:
            raise ValueError(f"{server}.env_vars 中的变量名无效。")
        if key in os.environ:
            env[_env_key(key)] = os.environ[key]
    for key, item in value.items():
        if not key or "=" in key or "\x00" in key or not isinstance(item, str) or "\x00" in item:
            raise ValueError(f"{server}.env 的变量名或变量值无效。")
        env[_env_key(key)] = item
    return env


def _seconds(value: object, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (float, int)):
        raise ValueError(f"{field} 需要正数秒。")
    if value <= 0 or not math.isfinite(value):
        raise ValueError(f"{field} 需要有限的正数秒。")
    return float(value)


def load_registry(path: Path, *, backends: Path | None = None) -> dict[str, LocalServer]:
    """从 UTF-8 TOML 读取服务配置，路径以登记表位置为基准，不启动服务。

    省略 allowed_tools 表示允许该服务的全部原生工具，显式空数组表示不开放工具。
    配置或字段错误抛出 ValueError，登记文件读取失败保留 OSError。
    """
    with path.open("rb") as source:
        contents = tomllib.load(source)
    servers: object = contents.get("servers")
    if set(contents) != {"servers"} or not isinstance(servers, dict):
        raise ValueError("本机 MCP 登记表需要 [servers]。")
    registry: dict[str, LocalServer] = {}
    shared: dict[str, object] = {}
    if backends is not None:
        with backends.open("rb") as source:
            catalog = tomllib.load(source)
        if set(catalog) != {"servers"} or not isinstance(catalog["servers"], dict):
            raise ValueError("共用启动配置需要 [servers]。")
        shared = catalog["servers"]
    for name, fields in servers.items():
        # 保留双下划线作为对外工具名的服务分隔符。
        if not re.fullmatch(r"[A-Za-z0-9-]+(?:_[A-Za-z0-9-]+)*", name):
            raise ValueError("MCP 服务名需要英文、数字、连字符或词间单下划线。")
        base = path.parent
        if isinstance(fields, dict) and "backend" in fields:
            ref = fields["backend"]
            original = shared.get(ref) if isinstance(ref, str) else None
            if not isinstance(original, dict) or fields.keys() - {
                "backend",
                "description",
                "allowed_tools",
                "keywords",
                "startup_timeout_sec",
                "tool_timeout_sec",
            }:
                raise ValueError(f"servers.{name} 的共用启动配置无效。")
            assert backends is not None
            base = backends.parent
            fields = {**original, **{k: v for k, v in fields.items() if k != "backend"}}
        if not isinstance(fields, dict) or fields.keys() - {
            "command",
            "args",
            "description",
            "cwd",
            "env",
            "allowed_tools",
            "keywords",
            "inherit_cwd",
            "env_vars",
            "startup_timeout_sec",
            "tool_timeout_sec",
        }:
            raise ValueError(f"servers.{name} 包含无效配置字段。")
        description = _text(fields.get("description"), f"{name}.description")
        executable = _text(fields.get("command"), f"{name}.command")
        args = _strings(fields.get("args", []), f"{name}.args")
        inherit_cwd = fields.get("inherit_cwd", False)
        if not isinstance(inherit_cwd, bool) or (inherit_cwd and "cwd" in fields):
            raise ValueError(f"{name}.inherit_cwd 与 cwd 不能同时指定工作目录。")
        cwd = (
            None if inherit_cwd else (base / _text(fields.get("cwd", "."), f"{name}.cwd")).resolve()
        )
        if "/" in executable or "\\" in executable:
            executable = str((cwd / executable).resolve()) if cwd is not None else executable
        allowed = None
        if "allowed_tools" in fields:
            allowed = frozenset(
                _text(tool, f"{name}.allowed_tools")
                for tool in _strings(fields["allowed_tools"], f"{name}.allowed_tools")
            )
        env = _environment(fields, name)
        keywords = fields.get("keywords", {})
        if not isinstance(keywords, dict):
            raise ValueError(f"{name}.keywords 需要按工具名登记搜索词。")
        aliases = {tool: _text(words, f"{name}.keywords") for tool, words in keywords.items()}
        registry[name] = LocalServer(
            description,
            [executable, *args],
            str(cwd) if cwd is not None else None,
            env,
            allowed,
            aliases,
            _seconds(fields.get("startup_timeout_sec", 120.0), f"{name}.startup_timeout_sec"),
            _seconds(fields.get("tool_timeout_sec", 120.0), f"{name}.tool_timeout_sec"),
        )
    return registry
