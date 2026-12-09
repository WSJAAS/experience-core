"""有效配置的加载、校验与优先级测试。

对应规范：优先级为显式参数 → 环境变量 → 配置文件 → 默认值；配置在入口加载并校验，
业务模块接收具名配置对象；输出有效配置时脱敏
（docs/CODING_STANDARDS.md 第 4 节：配置依次取显式参数、环境变量、配置文件、默认值）。
"""

from __future__ import annotations

import unittest
from pathlib import Path

from experience_core.application.config import (
    DEFAULT_DATA_DIR_NAME,
    ENV_CONFIG_FILE,
    ENV_DATA_DIR,
    ENV_LOG_LEVEL,
    AppConfig,
    LogLevel,
    load_config,
)
from experience_core.errors import InvalidInputError
from tests.support.temp_dirs import temp_work_dir

_ONE_SECTION_CONFIG = """
[data]
dir = "from-file-data"
"""


class ConfigDefaultTest(unittest.TestCase):
    def test_defaults_when_no_source_provided(self) -> None:
        with temp_work_dir() as base:
            config = load_config(environ={}, base_dir=base)
            self.assertEqual(config.data_dir, base / DEFAULT_DATA_DIR_NAME)
            self.assertEqual(config.log_level, LogLevel.INFO)

    def test_data_dir_is_absolute(self) -> None:
        with temp_work_dir() as base:
            config = load_config(environ={}, base_dir=base)
            self.assertTrue(config.data_dir.is_absolute())

    def test_default_data_dir_does_not_depend_on_process_cwd(self) -> None:
        # 默认值相对 base_dir 解析，而不是读取全局 cwd。
        with temp_work_dir() as base:
            config = load_config(environ={}, base_dir=base)
            self.assertEqual(config.data_dir.parent, base)


class ConfigPrecedenceTest(unittest.TestCase):
    def test_env_overrides_default(self) -> None:
        with temp_work_dir() as base:
            env_dir = base / "env-data"
            config = load_config(environ={ENV_DATA_DIR: str(env_dir)}, base_dir=base)
            self.assertEqual(config.data_dir, env_dir)

    def test_config_file_overrides_default(self) -> None:
        with temp_work_dir() as base:
            (base / "experience-core.toml").write_text(_ONE_SECTION_CONFIG, encoding="utf-8")
            config = load_config(environ={}, base_dir=base)
            self.assertEqual(config.data_dir, base / "from-file-data")

    def test_env_overrides_config_file(self) -> None:
        with temp_work_dir() as base:
            (base / "experience-core.toml").write_text(_ONE_SECTION_CONFIG, encoding="utf-8")
            env_dir = base / "env-wins"
            config = load_config(environ={ENV_DATA_DIR: str(env_dir)}, base_dir=base)
            self.assertEqual(config.data_dir, env_dir)

    def test_explicit_argument_overrides_everything(self) -> None:
        with temp_work_dir() as base:
            (base / "experience-core.toml").write_text(_ONE_SECTION_CONFIG, encoding="utf-8")
            explicit = base / "explicit-wins"
            config = load_config(
                data_dir=explicit,
                environ={ENV_DATA_DIR: str(base / "env-loses")},
                base_dir=base,
            )
            self.assertEqual(config.data_dir, explicit)

    def test_relative_config_file_path_resolves_against_base_dir(self) -> None:
        with temp_work_dir() as base:
            config_dir = base / "conf"
            config_dir.mkdir()
            (config_dir / "custom.toml").write_text(_ONE_SECTION_CONFIG, encoding="utf-8")
            config = load_config(environ={}, base_dir=base, config_file=Path("conf/custom.toml"))
            self.assertEqual(config.data_dir, base / "from-file-data")


class ConfigFileHandlingTest(unittest.TestCase):
    def test_missing_default_config_file_is_not_an_error(self) -> None:
        with temp_work_dir() as base:
            config = load_config(environ={}, base_dir=base)
            self.assertEqual(config.data_dir, base / DEFAULT_DATA_DIR_NAME)

    def test_explicitly_missing_config_file_is_an_error(self) -> None:
        with temp_work_dir() as base:
            with self.assertRaises(InvalidInputError):
                load_config(environ={}, base_dir=base, config_file=Path("nope.toml"))

    def test_env_pointed_missing_config_file_is_an_error(self) -> None:
        # 环境变量指向的配置文件不存在时必须报错，不能静默回退。
        with temp_work_dir() as base:
            with self.assertRaises(InvalidInputError):
                load_config(environ={ENV_CONFIG_FILE: "gone.toml"}, base_dir=base)

    def test_invalid_toml_is_rejected(self) -> None:
        with temp_work_dir() as base:
            (base / "experience-core.toml").write_text("[data\ndir = ", encoding="utf-8")
            with self.assertRaises(InvalidInputError):
                load_config(environ={}, base_dir=base)

    def test_non_utf8_config_file_is_rejected_as_input_error(self) -> None:
        # 回归：UTF-16（例如记事本另存）曾以未处理的 UnicodeDecodeError 逃出，
        # 使入口返回退出码 1，而不是输入错误的 2。
        with temp_work_dir() as base:
            (base / "experience-core.toml").write_bytes("[data]\ndir = 'x'\n".encode("utf-16"))
            with self.assertRaises(InvalidInputError):
                load_config(environ={}, base_dir=base)

    def test_utf8_bom_config_file_is_rejected_as_input_error(self) -> None:
        with temp_work_dir() as base:
            (base / "experience-core.toml").write_bytes(b"\xef\xbb\xbf[data]\ndir = 'x'\n")
            with self.assertRaises(InvalidInputError):
                load_config(environ={}, base_dir=base)

    def test_unknown_section_is_rejected(self) -> None:
        with temp_work_dir() as base:
            (base / "experience-core.toml").write_text("[unknown]\nx = 1\n", encoding="utf-8")
            with self.assertRaises(InvalidInputError):
                load_config(environ={}, base_dir=base)

    def test_unknown_key_is_rejected(self) -> None:
        with temp_work_dir() as base:
            (base / "experience-core.toml").write_text("[data]\nunknown = 1\n", encoding="utf-8")
            with self.assertRaises(InvalidInputError):
                load_config(environ={}, base_dir=base)

    def test_non_string_data_dir_is_rejected(self) -> None:
        with temp_work_dir() as base:
            (base / "experience-core.toml").write_text("[data]\ndir = 5\n", encoding="utf-8")
            with self.assertRaises(InvalidInputError):
                load_config(environ={}, base_dir=base)


class ConfigValidationTest(unittest.TestCase):
    def test_empty_env_data_dir_is_rejected(self) -> None:
        # 空取值按“出现过”处理并报错，不能被默认值静默覆盖。
        with temp_work_dir() as base:
            with self.assertRaises(InvalidInputError):
                load_config(environ={ENV_DATA_DIR: "   "}, base_dir=base)

    def test_log_level_is_case_insensitive(self) -> None:
        with temp_work_dir() as base:
            config = load_config(environ={ENV_LOG_LEVEL: "debug"}, base_dir=base)
            self.assertEqual(config.log_level, LogLevel.DEBUG)

    def test_unknown_log_level_is_rejected(self) -> None:
        with temp_work_dir() as base:
            with self.assertRaises(InvalidInputError):
                load_config(environ={ENV_LOG_LEVEL: "LOUD"}, base_dir=base)

    def test_log_level_from_config_file(self) -> None:
        with temp_work_dir() as base:
            (base / "experience-core.toml").write_text(
                '[logging]\nlevel = "WARNING"\n', encoding="utf-8"
            )
            config = load_config(environ={}, base_dir=base)
            self.assertEqual(config.log_level, LogLevel.WARNING)


class ConfigLoadingIsSideEffectFreeTest(unittest.TestCase):
    def test_loading_config_does_not_create_data_dir(self) -> None:
        # 加载配置只校验不落盘；目录创建属于显式的后续步骤。
        with temp_work_dir() as base:
            config = load_config(environ={}, base_dir=base)
            self.assertFalse(config.data_dir.exists())


class ConfigDisplayTest(unittest.TestCase):
    def test_display_items_are_stable_and_ordered(self) -> None:
        config = AppConfig(data_dir=Path("C:/example/data"), log_level=LogLevel.INFO)
        self.assertEqual(
            config.display_items(),
            (("data_dir", str(Path("C:/example/data"))), ("log_level", "INFO")),
        )

    def test_display_items_exclude_non_whitelisted_fields(self) -> None:
        # 白名单之外不得自动外泄；将来加入凭据引用字段时默认不展示。
        config = AppConfig(data_dir=Path("C:/example/data"), log_level=LogLevel.INFO)
        names = {name for name, _ in config.display_items()}
        self.assertEqual(names, {"data_dir", "log_level"})


if __name__ == "__main__":
    unittest.main()
