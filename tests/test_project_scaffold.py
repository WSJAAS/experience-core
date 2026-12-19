"""工程初始化的可复现性检查。

对应规范：正式初始化使用 ``src/experience_core/`` 与 ``tests/``；开发工具固定版本；
依赖可复现由锁定文件与 Python 版本约束保证；正式测试不为空
（docs/CODING_STANDARDS.md 第 1、5 节）。

这些检查读取仓库中的真实文件，因此能发现“配置存在但与代码不一致”的情况。
``pyproject.toml`` 是外部输入：这里用小访问器在运行时收窄结构，而不是用
``# type: ignore`` 掩盖未知类型（docs/CODING_STANDARDS.md 第 2 节要求外部
JSON/文件在入口做运行时校验；docs/PYTHON_STYLE.md 第 3 节要求用 ``object``
接收未知值再收窄）。
"""

from __future__ import annotations

import tomllib
import unittest
from importlib.metadata import PackageNotFoundError, distribution, version
from pathlib import Path
from typing import Any

import experience_core

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
_PYPROJECT = _PROJECT_ROOT / "pyproject.toml"
_LOCK_FILE = _PROJECT_ROOT / "uv.lock"
_PYTHON_VERSION_FILE = _PROJECT_ROOT / ".python-version"

# 与 pyproject.toml 中的固定版本一致；改动这里必须同时改动依赖声明。
_EXPECTED_DEV_PINS = {"ruff": "0.16.7", "mypy": "1.19.1"}


def _load_pyproject() -> dict[str, Any]:
    """读取 pyproject.toml；返回结构由下面的访问器逐层校验。"""
    with _PYPROJECT.open("rb") as stream:
        data: dict[str, Any] = tomllib.load(stream)
    return data


def _table(raw: object, *keys: str) -> dict[str, Any]:
    """按路径取出配置表，缺失或类型不符时报出可读的失败。

    测试里用 ``self.fail`` 不便于复用，因此这里抛 ``AssertionError``：
    未通过校验的取值本身就是测试失败，且比 ``KeyError`` 更易定位。
    """
    current: object = raw
    walked: list[str] = []
    for key in keys:
        walked.append(key)
        if not isinstance(current, dict) or key not in current:
            raise AssertionError(f"pyproject.toml 缺少配置项：{'.'.join(walked)}")
        current = current[key]
    if not isinstance(current, dict):
        raise AssertionError(f"pyproject.toml 的 {'.'.join(walked)} 必须是表")
    return current


def _value(raw: object, *keys: str) -> object:
    """按路径取出单个配置值，缺失时报错。"""
    current: object = raw
    walked: list[str] = []
    for key in keys:
        walked.append(key)
        if not isinstance(current, dict) or key not in current:
            raise AssertionError(f"pyproject.toml 缺少配置项：{'.'.join(walked)}")
        current = current[key]
    return current


def _string_list(raw: object, *keys: str) -> list[str]:
    """取出字符串列表配置项；结构或元素类型不符时直接失败。

    不使用 ``assert`` 收窄：外部输入的校验要走明确分支
    （docs/PYTHON_STYLE.md 第 4 节）。
    """
    value = _value(raw, *keys)
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise AssertionError(f"pyproject.toml 的 {'.'.join(keys)} 必须是字符串列表")
    return [item for item in value if isinstance(item, str)]


def _locked_packages() -> dict[str, str]:
    """从 uv.lock 读取 ``包名 -> 版本``。"""
    with _LOCK_FILE.open("rb") as stream:
        data: dict[str, Any] = tomllib.load(stream)
    raw_packages = data.get("package")
    if not isinstance(raw_packages, list):
        raise AssertionError("uv.lock 缺少 [[package]] 条目")
    packages: dict[str, str] = {}
    for entry in raw_packages:
        if not isinstance(entry, dict):
            continue
        name, pkg_version = entry.get("name"), entry.get("version")
        if isinstance(name, str) and isinstance(pkg_version, str):
            packages[name] = pkg_version
    return packages


def _locked_dependency_names() -> dict[str, set[str]]:
    """从 uv.lock 读取每个包的直接依赖名，用于求构建依赖闭包。"""
    with _LOCK_FILE.open("rb") as stream:
        data: dict[str, Any] = tomllib.load(stream)
    graph: dict[str, set[str]] = {}
    for entry in data.get("package", []):
        if not isinstance(entry, dict):
            continue
        name = entry.get("name")
        if not isinstance(name, str):
            continue
        deps = entry.get("dependencies")
        names: set[str] = set()
        if isinstance(deps, list):
            for dep in deps:
                if isinstance(dep, dict) and isinstance(dep.get("name"), str):
                    names.add(str(dep["name"]))
        graph[name] = names
    return graph


def _dependency_closure(graph: dict[str, set[str]], root: str) -> set[str]:
    """求 ``root`` 的传递依赖集合（不含 root 自身）。"""
    seen: set[str] = set()
    pending = list(graph.get(root, set()))
    while pending:
        name = pending.pop()
        if name in seen:
            continue
        seen.add(name)
        pending.extend(graph.get(name, set()) - seen)
    seen.discard(root)
    return seen


class ProjectLayoutTest(unittest.TestCase):
    def test_pyproject_exists_and_declares_required_python(self) -> None:
        self.assertEqual(_value(_load_pyproject(), "project", "requires-python"), ">=3.12")

    def test_source_layout_matches_declared_package(self) -> None:
        package_dir = _PROJECT_ROOT / "src" / "experience_core"
        self.assertTrue(package_dir.is_dir())
        self.assertTrue((package_dir / "__init__.py").is_file())
        self.assertTrue((_PROJECT_ROOT / "tests").is_dir())

    def test_package_metadata_name_matches_project(self) -> None:
        self.assertEqual(_value(_load_pyproject(), "project", "name"), "experience-core")

    def test_distribution_carries_only_gpl_version_three(self) -> None:
        package = distribution("experience-core")
        self.assertEqual(package.metadata["License-Expression"], "GPL-3.0-only")
        self.assertEqual(package.metadata.get_all("License-File"), ["LICENSE"])
        self.assertEqual(
            package.read_text("licenses/LICENSE"),
            (_PROJECT_ROOT / "LICENSE").read_text(encoding="utf-8"),
        )

    def test_version_constant_matches_installed_metadata(self) -> None:
        # 已安装环境中两者必须一致，防止发布元数据与代码版本漂移。
        try:
            installed = version("experience-core")
        except PackageNotFoundError:  # pragma: no cover - 未安装源码时跳过
            self.skipTest("experience-core 尚未安装，跳过元数据一致性检查")
        self.assertEqual(experience_core.__version__, installed)


class DependencyReproducibilityTest(unittest.TestCase):
    def test_lock_file_exists(self) -> None:
        self.assertTrue(_LOCK_FILE.is_file(), "缺少 uv.lock，依赖不可复现")

    def test_python_version_file_pins_baseline(self) -> None:
        self.assertTrue(_PYTHON_VERSION_FILE.is_file())
        self.assertEqual(_PYTHON_VERSION_FILE.read_text(encoding="utf-8").strip(), "3.12")

    def test_setup_script_rejects_lockfile_mismatch(self) -> None:
        # 回归：原先默认使用 --frozen，pyproject 与 uv.lock 失配时会静默沿用旧解析，
        # 使新增依赖看似已生效。默认流程必须拒绝这种失配。
        setup_script = (_PROJECT_ROOT / "scripts" / "setup-env.ps1").read_text(encoding="utf-8")
        self.assertIn("--locked", setup_script)
        self.assertNotIn("'--frozen'", setup_script)

    def test_dev_tool_versions_are_pinned_to_expected_values(self) -> None:
        raw_pins = _string_list(_load_pyproject(), "dependency-groups", "dev")
        pins: dict[str, str] = {}
        for entry in raw_pins:
            name, _, pinned = entry.partition("==")
            self.assertTrue(pinned, f"开发工具未固定版本：{entry}")
            pins[name] = pinned
        self.assertEqual(pins, _EXPECTED_DEV_PINS)

    def test_only_one_tool_per_purpose(self) -> None:
        # 同一用途只保留一种方案：格式/lint 用 Ruff，类型用 mypy，测试用 unittest。
        joined = " ".join(_string_list(_load_pyproject(), "dependency-groups", "dev"))
        for competitor in ("black", "flake8", "isort", "pylint", "pytest"):
            self.assertNotIn(competitor, joined)

    def test_runtime_dependencies_are_empty_for_this_module(self) -> None:
        # S1-01.1 只交付工程底座；引入运行依赖需要具体用途。
        self.assertEqual(_value(_load_pyproject(), "project", "dependencies"), [])


class BuildBackendPinningTest(unittest.TestCase):
    def test_build_backend_is_pinned_to_exact_version(self) -> None:
        # 回归：构建依赖原先只写 ``hatchling``，干净环境会随时间解析到不同版本，
        # 无法保证完全复现。
        requires = _string_list(_load_pyproject(), "build-system", "requires")
        self.assertTrue(requires, "build-system.requires 不能为空")
        for entry in requires:
            self.assertIn("==", f"构建依赖未固定版本：{entry}")

    def test_pinned_build_dependencies_are_recorded_in_lock_file(self) -> None:
        # 仅固定版本还不够：uv.lock 不记录 [build-system].requires，因此构建后端
        # 必须同时出现在依赖组里，才能真正进入锁文件。
        requires = _string_list(_load_pyproject(), "build-system", "requires")
        lock_text = _LOCK_FILE.read_text(encoding="utf-8")
        for entry in requires:
            name = entry.partition("==")[0]
            with self.subTest(dependency=name):
                self.assertIn(f'name = "{name}"', lock_text)

    def test_build_group_pins_same_versions_as_build_system(self) -> None:
        # 两处声明必须一致，否则锁文件里的版本与实际构建使用版本会分叉。
        requires = set(_string_list(_load_pyproject(), "build-system", "requires"))
        build_group = set(_string_list(_load_pyproject(), "dependency-groups", "build"))
        self.assertEqual(build_group, requires)

    def test_build_group_is_not_a_runtime_or_dev_dependency(self) -> None:
        # 构建后端不应进入运行环境；它只用于锁定与构建。
        dev = _string_list(_load_pyproject(), "dependency-groups", "dev")
        joined = " ".join(dev)
        self.assertNotIn("hatchling", joined)
        self.assertEqual(_value(_load_pyproject(), "project", "dependencies"), [])


class BuildConstraintTest(unittest.TestCase):
    """隔离构建必须使用锁定的构建后端及其传递依赖。

    回归：仅固定 hatchling 时，隔离构建会重新解析它的传递依赖
    （packaging、pathspec、pluggy、tomlkit、trove-classifiers），
    这些包仍可能随时间漂移，导致“锁定”并未真正生效。
    """

    def _constraints(self) -> list[str]:
        return _string_list(_load_pyproject(), "tool", "uv", "build-constraint-dependencies")

    def test_build_constraints_are_declared_and_pinned(self) -> None:
        constraints = self._constraints()
        self.assertTrue(constraints, "缺少 tool.uv.build-constraint-dependencies")
        for entry in constraints:
            self.assertIn("==", f"构建约束未固定版本：{entry}")

    def test_build_constraints_cover_locked_build_closure(self) -> None:
        # 约束必须覆盖 uv.lock 中构建后端的全部传递依赖，否则该依赖在隔离构建中
        # 仍会被独立解析。这里从锁文件读取 hatchling 的真实依赖闭包做核对。
        constraints = {e.partition("==")[0]: e.partition("==")[2] for e in self._constraints()}
        packages = _locked_packages()
        build_root = _value(_load_pyproject(), "build-system", "build-backend")
        root_name = str(build_root).split(".", 1)[0]
        self.assertIn(root_name, packages)
        self.assertIn(root_name, constraints, f"构建后端 {root_name} 未纳入约束")

        closure = _dependency_closure(_locked_dependency_names(), root_name)
        missing = sorted(name for name in closure if name not in constraints)
        self.assertEqual(missing, [], f"以下构建依赖未纳入约束，仍会在构建时漂移：{missing}")

    def test_build_constraints_match_locked_versions(self) -> None:
        # 约束版本与锁文件版本必须一致，否则约束会把构建指向与锁不同的版本。
        packages = _locked_packages()
        mismatched: dict[str, tuple[str, str]] = {}
        for entry in self._constraints():
            name, _, pinned = entry.partition("==")
            if name in packages and packages[name] != pinned:
                mismatched[name] = (pinned, packages[name])
        self.assertEqual(mismatched, {}, f"约束与锁文件版本不一致（约束, 锁文件）：{mismatched}")

    def test_build_constraints_are_recorded_in_lock_manifest(self) -> None:
        # 约束应写进 uv.lock 的 [manifest]，随锁定文件一起复现。
        lock_text = _LOCK_FILE.read_text(encoding="utf-8")
        self.assertIn("build-constraints", lock_text)
        for entry in self._constraints():
            name, _, pinned = entry.partition("==")
            with self.subTest(constraint=name):
                self.assertIn(f'name = "{name}"', lock_text)
                self.assertIn(f'specifier = "=={pinned}"', lock_text)


class StaticCheckConfigurationTest(unittest.TestCase):
    def test_ruff_targets_python_312_and_declared_line_length(self) -> None:
        ruff = _table(_load_pyproject(), "tool", "ruff")
        self.assertEqual(_value(ruff, "target-version"), "py312")
        self.assertEqual(_value(ruff, "line-length"), 100)

    def test_mypy_runs_in_strict_mode_for_declared_python(self) -> None:
        mypy = _table(_load_pyproject(), "tool", "mypy")
        self.assertTrue(_value(mypy, "strict"))
        self.assertEqual(_value(mypy, "python_version"), "3.12")

    def test_mypy_and_ruff_cover_source_and_tests(self) -> None:
        data = _load_pyproject()
        self.assertEqual(_string_list(data, "tool", "ruff", "src"), ["src", "tests"])
        self.assertEqual(_string_list(data, "tool", "mypy", "files"), ["src", "tests"])

    def test_formatter_enforces_lf_and_four_space_indent(self) -> None:
        formatter = _table(_load_pyproject(), "tool", "ruff", "format")
        self.assertEqual(_value(formatter, "line-ending"), "lf")
        self.assertEqual(_value(formatter, "indent-style"), "space")

    def test_editorconfig_matches_python_formatting_baseline(self) -> None:
        editorconfig = (_PROJECT_ROOT / ".editorconfig").read_text(encoding="utf-8")
        self.assertIn("end_of_line = lf", editorconfig)
        self.assertIn("indent_size = 4", editorconfig)
        self.assertIn("charset = utf-8", editorconfig)


if __name__ == "__main__":
    unittest.main()
