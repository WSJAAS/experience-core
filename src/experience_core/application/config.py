"""有效配置的加载与校验。

优先级固定为：显式参数 → 环境变量 → 配置文件 → 默认值
（docs/CODING_STANDARDS.md 第 4 节）。加载过程只读不写：本模块不创建数据目录、
不打开数据库、不联网，因此可以在入口校验配置而不产生副作用。

配置文件为 TOML，默认查找当前工作目录下的 ``experience-core.toml``：该文件不存在
视为“没有配置文件”，只有显式指定的配置文件缺失才报错，避免拼错路径被静默忽略。
"""

from __future__ import annotations

import os
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Final

from experience_core.errors import InvalidInputError

ENV_DATA_DIR: Final = "EXPERIENCE_CORE_DATA_DIR"
ENV_CONFIG_FILE: Final = "EXPERIENCE_CORE_CONFIG_FILE"
ENV_LOG_LEVEL: Final = "EXPERIENCE_CORE_LOG_LEVEL"

DEFAULT_CONFIG_FILE_NAME: Final = "experience-core.toml"

# 数据目录默认值刻意保持为当前工作目录下的相对路径：不写死个人盘符或用户目录，
# 使安装目录与可写数据分离，便于测试和各工作树各用独立目录。
DEFAULT_DATA_DIR_NAME: Final = "data"
DEFAULT_LOG_LEVEL: Final = "INFO"

_SECTION_DATA: Final = "data"
_SECTION_LOGGING: Final = "logging"
_ALLOWED_TOP_LEVEL: Final = frozenset({_SECTION_DATA, _SECTION_LOGGING})
_ALLOWED_KEYS: Final = {
    _SECTION_DATA: frozenset({"dir"}),
    _SECTION_LOGGING: frozenset({"level"}),
}


class LogLevel(StrEnum):
    """可用的日志级别；成员值即标准 ``logging`` 使用的名称。"""

    DEBUG = "DEBUG"
    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"


@dataclass(frozen=True, slots=True)
class AppConfig:
    """业务模块接收的具名配置对象。

    ``data_dir`` 为可写数据目录的绝对路径；是否已存在由调用方按需处理，
    加载配置本身不创建目录。
    """

    data_dir: Path
    log_level: LogLevel

    def display_items(self) -> tuple[tuple[str, str], ...]:
        """返回可以安全展示的配置项。

        采用白名单而非遍历字段：将来加入凭据引用等字段时，默认不外泄，
        必须显式决定展示形式（docs/CODING_STANDARDS.md 第 4 节：入口校验并脱敏展示）。
        """
        return (
            ("data_dir", str(self.data_dir)),
            ("log_level", self.log_level.value),
        )


@dataclass(frozen=True, slots=True)
class _FileSettings:
    """配置文件中出现过的原始取值；未出现的字段为 ``None``。"""

    data_dir: str | None = None
    log_level: str | None = None


def load_config(
    *,
    data_dir: Path | None = None,
    config_file: Path | None = None,
    environ: Mapping[str, str] | None = None,
    base_dir: Path | None = None,
) -> AppConfig:
    """按固定优先级组装有效配置。

    显式参数 ``data_dir`` / ``config_file`` 优先级最高；``environ`` 与 ``base_dir``
    可注入，使测试无需改动进程全局状态。配置文件中的相对路径相对 ``base_dir`` 解析。
    """
    env = os.environ if environ is None else environ
    work_dir = _as_absolute(Path.cwd() if base_dir is None else base_dir)

    resolved_config_file = _resolve_config_file(config_file, env, work_dir)
    file_settings = (
        _FileSettings() if resolved_config_file is None else _read_config_file(resolved_config_file)
    )

    raw_data_dir = _first_defined(
        None if data_dir is None else str(data_dir),
        env.get(ENV_DATA_DIR),
        file_settings.data_dir,
        str(work_dir / DEFAULT_DATA_DIR_NAME),
    )
    raw_log_level = _first_defined(
        env.get(ENV_LOG_LEVEL),
        file_settings.log_level,
        DEFAULT_LOG_LEVEL,
    )

    return AppConfig(
        data_dir=_resolve_path(raw_data_dir, base_dir=work_dir, field_name="data_dir"),
        log_level=_parse_log_level(raw_log_level),
    )


def _as_absolute(path: Path) -> Path:
    """把基准目录规范为绝对路径，保证输出的 data_dir 不依赖调用时的相对位置。"""
    return path if path.is_absolute() else path.absolute()


def _first_defined(*candidates: str | None) -> str:
    """返回第一个非 ``None`` 的取值。

    这里按“是否出现过”而不是“是否非空”判断：空的显式取值应当作为错误暴露，
    不能被下一个来源悄悄覆盖（保留未知与零的区别，docs/PYTHON_STYLE.md 第 4 节）。
    """
    for candidate in candidates:
        if candidate is not None:
            return candidate
    raise InvalidInputError("no configuration source produced a value")


def _resolve_config_file(
    config_file: Path | None,
    env: Mapping[str, str],
    work_dir: Path,
) -> Path | None:
    """确定要读取的配置文件；返回 ``None`` 表示本次没有配置文件。"""
    if config_file is not None:
        candidate = _resolve_path(str(config_file), base_dir=work_dir, field_name="config_file")
        if not candidate.is_file():
            raise InvalidInputError(f"config file not found: {candidate}")
        return candidate

    env_value = env.get(ENV_CONFIG_FILE)
    if env_value is not None:
        candidate = _resolve_path(env_value, base_dir=work_dir, field_name="config_file")
        if not candidate.is_file():
            raise InvalidInputError(f"config file not found: {candidate}")
        return candidate

    default_candidate = work_dir / DEFAULT_CONFIG_FILE_NAME
    return default_candidate if default_candidate.is_file() else None


def _read_config_file(path: Path) -> _FileSettings:
    """读取并校验配置文件；未知字段与错误类型都直接报错。"""
    try:
        with path.open("rb") as stream:
            raw = tomllib.load(stream)
    except tomllib.TOMLDecodeError as exc:
        raise InvalidInputError(f"config file is not valid TOML: {path}") from exc
    except UnicodeDecodeError as exc:
        # tomllib 在内部解码；非 UTF-8（例如 UTF-16）抛出 UnicodeDecodeError，
        # 它既不是 TOMLDecodeError 也不是 OSError，必须单独收窄，否则会以未处理
        # 异常逃出，破坏“输入错误返回退出码 2”的契约（docs/PYTHON_STYLE.md 第 5 节）。
        raise InvalidInputError(f"config file must be UTF-8 encoded: {path}") from exc
    except OSError as exc:
        raise InvalidInputError(f"config file cannot be read: {path}") from exc

    for key in raw:
        if key not in _ALLOWED_TOP_LEVEL:
            raise InvalidInputError(f"unknown config section: {key}")
    for section, allowed in _ALLOWED_KEYS.items():
        table = raw.get(section, {})
        if not isinstance(table, dict):
            raise InvalidInputError(f"config section {section} must be a table")
        for key in table:
            if key not in allowed:
                raise InvalidInputError(f"unknown config key: {section}.{key}")

    data_table = _section_table(raw, _SECTION_DATA)
    logging_table = _section_table(raw, _SECTION_LOGGING)
    return _FileSettings(
        data_dir=_optional_str(data_table.get("dir"), field_name="data.dir"),
        log_level=_optional_str(logging_table.get("level"), field_name="logging.level"),
    )


def _section_table(raw: Mapping[str, object], section: str) -> Mapping[str, object]:
    """取出配置段落，缺失时返回空表。"""
    table = raw.get(section)
    if table is None:
        return {}
    if not isinstance(table, dict):
        raise InvalidInputError(f"config section {section} must be a table")
    return table


def _optional_str(value: object, *, field_name: str) -> str | None:
    """配置文件取值必须是字符串；缺失为 ``None``。"""
    if value is None:
        return None
    if not isinstance(value, str):
        raise InvalidInputError(f"{field_name} must be a string")
    return value


def _resolve_path(raw: str, *, base_dir: Path, field_name: str) -> Path:
    """把配置中的路径解析为绝对路径；空白取值直接报错。"""
    if not raw.strip():
        raise InvalidInputError(f"{field_name} must not be empty")
    path = Path(raw).expanduser()
    return path if path.is_absolute() else base_dir / path


def _parse_log_level(raw: str) -> LogLevel:
    """把文本日志级别收窄为枚举；大小写不敏感，未知取值报错。"""
    try:
        return LogLevel(raw.strip().upper())
    except ValueError as exc:
        allowed = ", ".join(level.value for level in LogLevel)
        raise InvalidInputError(f"log_level must be one of: {allowed}") from exc
