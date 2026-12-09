"""domain 层依赖边界的静态与运行时检查。

对应规范：``domain`` 不依赖网络、模型 SDK、界面或数据库实现，并以导入依赖检查
和离线导入测试落实（docs/CODING_STANDARDS.md 第 2 节、第 5 节）。

静态检查解析 domain 源文件的语法树并解析导入，只断言“允许出现什么”，不需要安装
任何被禁止的依赖。运行时检查在新解释器中屏蔽网络与文件写入后真实导入 domain 的
每个模块，证明导入期既不联网也不写文件。

导入解析必须同时避免两类错误，两者都会让这项检查失去意义：
漏报（把实现层依赖当成合法）与误报（把合法的包内相对导入当成违规）。
因此这里按 Python 的相对导入语义，用模块所属包还原目标模块的完整路径，
并把 ``from PKG import NAME`` 中确实是项目子模块的 ``NAME`` 一并计入。
"""

from __future__ import annotations

import ast
import subprocess
import sys
import textwrap
import unittest
from collections.abc import Iterator
from pathlib import Path

import experience_core
import experience_core.domain

_PACKAGE_DIR = Path(experience_core.__file__).parent
_DOMAIN_DIR = Path(experience_core.domain.__file__).parent
_ADAPTERS_DIR = _PACKAGE_DIR / "adapters"

# domain 允许直接导入的白名单之外，唯一允许的第三方依赖集合。
_ALLOWED_THIRD_PARTY: frozenset[str] = frozenset()
_PROJECT_ROOT = "experience_core"
_DOMAIN_NAME = "domain"
# 包顶层中不承载实现、无副作用且不反向依赖 domain 的共用模块。
_ALLOWED_PACKAGE_MODULES: frozenset[str] = frozenset({"errors", "validation"})
# 运行时探针额外拦截的项目实现层（覆盖动态导入路径）。
_IMPLEMENTATION_LAYERS: frozenset[str] = frozenset({"adapters", "application", "cli"})

# 在新解释器中执行的探针：先让网络、文件写入与实现层导入不可用，再导入 domain 的
# 每个模块。必须逐一导入子模块：只导入 experience_core.domain 仅执行 __init__.py，
# 无法发现子模块在导入期联网、写文件或依赖实现层。
_PROBE_SOURCE = """
import builtins
import importlib
import io
import os
import pathlib
import socket
import sys


def _blocked(*args, **kwargs):
    raise AssertionError("network access attempted during import")


socket.socket = _blocked
socket.create_connection = _blocked
socket.getaddrinfo = _blocked

# 静态 AST 检查看不到 importlib.import_module / __import__；这里在导入期用
# meta_path 拦截禁止模块与项目实现层，使动态导入路径同样失败。
_BANNED_MODULES = {
    "asyncio",
    "ftplib",
    "http",
    "requests",
    "socket",
    "sqlite3",
    "ssl",
    "smtplib",
    "subprocess",
    "telnetlib",
    "urllib",
}
_BANNED_PREFIXES = (
    "experience_core.adapters",
    "experience_core.application",
    "experience_core.cli",
)


class _BannedModuleBlocker:
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split(".")[0] in _BANNED_MODULES:
            raise AssertionError("banned module imported at import time: " + fullname)
        for prefix in _BANNED_PREFIXES:
            if fullname == prefix or fullname.startswith(prefix + "."):
                raise AssertionError("implementation layer imported by domain: " + fullname)
        return None


sys.meta_path.insert(0, _BannedModuleBlocker())

_writes = []
_real_open = builtins.open
_real_io_open = io.open
_real_mkdir = os.mkdir
_real_makedirs = os.makedirs
_real_path_open = pathlib.Path.open
_real_write_text = pathlib.Path.write_text
_real_write_bytes = pathlib.Path.write_bytes
_real_touch = pathlib.Path.touch


def _is_write_mode(mode):
    return any(flag in mode for flag in ("w", "a", "x", "+"))


def _guarded_open(file, mode="r", *args, **kwargs):
    if _is_write_mode(mode):
        _writes.append("open:" + str(file))
    return _real_open(file, mode, *args, **kwargs)


def _guarded_io_open(file, mode="r", *args, **kwargs):
    if _is_write_mode(mode):
        _writes.append("io.open:" + str(file))
    return _real_io_open(file, mode, *args, **kwargs)


def _guarded_mkdir(path, *args, **kwargs):
    _writes.append("mkdir:" + str(path))
    return _real_mkdir(path, *args, **kwargs)


def _guarded_makedirs(name, *args, **kwargs):
    _writes.append("makedirs:" + str(name))
    return _real_makedirs(name, *args, **kwargs)


def _guarded_path_open(self, mode="r", *args, **kwargs):
    if _is_write_mode(mode):
        _writes.append("Path.open:" + str(self))
    return _real_path_open(self, mode, *args, **kwargs)


def _guarded_write_text(self, *args, **kwargs):
    _writes.append("write_text:" + str(self))
    return _real_write_text(self, *args, **kwargs)


def _guarded_write_bytes(self, *args, **kwargs):
    _writes.append("write_bytes:" + str(self))
    return _real_write_bytes(self, *args, **kwargs)


def _guarded_touch(self, *args, **kwargs):
    _writes.append("touch:" + str(self))
    return _real_touch(self, *args, **kwargs)


builtins.open = _guarded_open
io.open = _guarded_io_open
os.mkdir = _guarded_mkdir
os.makedirs = _guarded_makedirs
pathlib.Path.open = _guarded_path_open
pathlib.Path.write_text = _guarded_write_text
pathlib.Path.write_bytes = _guarded_write_bytes
pathlib.Path.touch = _guarded_touch

package = importlib.import_module("experience_core.domain")
_modules = ["experience_core.domain"]
for _info in sorted(pathlib.Path(package.__file__).parent.rglob("*.py")):
    if _info.name == "__init__.py":
        continue
    _modules.append("experience_core.domain." + _info.stem)
for _name in sorted(set(_modules)):
    importlib.import_module(_name)

builtins.open = _real_open
io.open = _real_io_open
os.mkdir = _real_mkdir
os.makedirs = _real_makedirs
pathlib.Path.open = _real_path_open
pathlib.Path.write_text = _real_write_text
pathlib.Path.write_bytes = _real_write_bytes
pathlib.Path.touch = _real_touch

if _writes:
    print("WROTE:" + ",".join(_writes), file=sys.stderr)
    raise SystemExit(3)
print("OK imported=" + str(len(set(_modules))))
"""


def _iter_domain_sources() -> Iterator[Path]:
    yield from sorted(_DOMAIN_DIR.rglob("*.py"))


def _iter_adapters_sources() -> Iterator[Path]:
    yield from sorted(_ADAPTERS_DIR.rglob("*.py"))


def _known_project_modules() -> frozenset[str]:
    """列出 ``experience_core`` 下真实存在的模块与包的完整点分名。"""
    known: set[str] = set()
    for path in sorted(_PACKAGE_DIR.rglob("*.py")):
        parts = list(path.relative_to(_PACKAGE_DIR.parent).with_suffix("").parts)
        if parts and parts[-1] == "__init__":
            parts.pop()
        if parts:
            known.add(".".join(parts))
    return frozenset(known)


def _package_attributes() -> frozenset[str]:
    """列出 ``experience_core/__init__.py`` 顶层绑定的名字。

    ``from PKG import NAME`` 的语义是先取 PKG 的属性，取不到才当作子模块导入。
    因此只有 ``NAME`` 不在这个集合里时，``PKG.NAME`` 才是模块路径。这样既能识别
    ``from experience_core import __version__``（属性），也能识别
    ``from experience_core import adapters``（子模块，即使该模块尚未创建）。
    """
    init_path = _PACKAGE_DIR / "__init__.py"
    tree = ast.parse(init_path.read_text(encoding="utf-8"), filename=str(init_path))
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    names.add(target.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.asname or alias.name.split(".", 1)[0])
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                names.add(alias.asname or alias.name)
    return frozenset(names)


_KNOWN_PROJECT_MODULES = _known_project_modules()
_PACKAGE_ATTRIBUTES = _package_attributes()


def _package_of(path: Path) -> str:
    """由源文件路径推出其所属包名（相对导入解析的基准）。"""
    parts = list(path.resolve().relative_to(_PACKAGE_DIR.parent).with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts.pop()
    elif parts:
        parts.pop()
    return ".".join(parts)


def _resolve_relative(node: ast.ImportFrom, package: str) -> str:
    """按 Python 语义把相对导入还原为绝对模块名。"""
    parts = package.split(".") if package else []
    up = node.level - 1
    if up > 0:
        parts = parts[:-up] if up <= len(parts) else []
    base = ".".join(parts)
    if node.module:
        base = f"{base}.{node.module}" if base else node.module
    return base


def resolve_imports(source: str, package: str) -> set[str]:
    """解析源码中出现的绝对模块路径。

    除 ``import a.b`` 与 ``from a.b import x`` 外，还按 Python 的
    ``from PKG import NAME`` 语义判定：``NAME`` 不是 PKG 的属性时视为子模块导入，
    从而覆盖 ``from experience_core import application`` 这类写法，也不会把
    ``from experience_core import __version__`` 误判成模块。
    """
    names: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = _resolve_relative(node, package) if node.level > 0 else (node.module or "")
            if base:
                names.add(base)
            if base == _PROJECT_ROOT:
                for alias in node.names:
                    if alias.name == "*" or alias.name in _PACKAGE_ATTRIBUTES:
                        continue
                    names.add(f"{base}.{alias.name}")
    return names


def _is_allowed_project_module(module: str) -> bool:
    """判断项目内的模块路径是否属于 domain 可依赖的范围。"""
    if module == _PROJECT_ROOT:
        return True
    for allowed in (_DOMAIN_NAME, *_ALLOWED_PACKAGE_MODULES):
        prefix = f"{_PROJECT_ROOT}.{allowed}"
        if module == prefix or module.startswith(f"{prefix}."):
            return True
    return False


def forbidden_project_imports(source: str, package: str) -> set[str]:
    """找出 domain 对实现层（适配器、用例编排、入口）的项目内导入。

    ``domain`` 表达领域不变量，不得依赖数据库、界面或适配器实现
    （docs/CODING_STANDARDS.md 第 2 节）。
    """
    return {
        module
        for module in resolve_imports(source, package)
        if module.startswith(f"{_PROJECT_ROOT}.") and not _is_allowed_project_module(module)
    }


def _forbidden_in_file(path: Path) -> set[str]:
    return forbidden_project_imports(path.read_text(encoding="utf-8"), _package_of(path))


def _forbidden_for_adapters(source: str, package: str) -> set[str]:
    """找出 adapters 对 application／cli 的项目内导入（反向依赖）。

    与 ``forbidden_project_imports`` 的区别在于目标集合：adapters 允许依赖
    ``domain``、``errors``、``validation`` 等跨层共用的顶层模块，只禁止依赖用例
    编排层与入口。``_IMPLEMENTATION_LAYERS`` 是这条边界的唯一定义处。
    """
    prefix = f"{_PROJECT_ROOT}."
    return {
        module
        for module in resolve_imports(source, package)
        if module.startswith(prefix)
        and module.split(".")[1] in (_IMPLEMENTATION_LAYERS - {"adapters"})
    }


def _top_level_names(source: str, package: str) -> set[str]:
    """源码中出现的顶层模块名（用于第三方与标准库检查）。

    必须传入文件所属包：相对导入只有结合包层级才能还原为 ``experience_core.*``，
    否则 ``from .versioning import Revision`` 会被还原成裸名 ``versioning``，
    进而被误判成外部依赖（该项为独立验收发现的回归）。
    """
    return {name.split(".", 1)[0] for name in resolve_imports(source, package)}


class ImportResolutionContractTest(unittest.TestCase):
    """验证导入解析本身：漏报与误报都会让边界检查失去意义。"""

    def test_catches_from_package_import_submodule(self) -> None:
        # ``from experience_core import application`` 曾因只取顶层名而漏报。
        found = forbidden_project_imports(
            "from experience_core import application\n", "experience_core.domain"
        )
        self.assertEqual(found, {"experience_core.application"})

    def test_catches_relative_package_import_of_implementation_layer(self) -> None:
        # ``from .. import application`` 在 experience_core.domain 内指向 application。
        found = forbidden_project_imports("from .. import application\n", "experience_core.domain")
        self.assertEqual(found, {"experience_core.application"})

    def test_catches_direct_import_of_implementation_layer(self) -> None:
        for source in (
            "import experience_core.adapters\n",
            "from experience_core.adapters import sqlite_store\n",
            "from experience_core.cli import main\n",
        ):
            with self.subTest(source=source):
                self.assertTrue(forbidden_project_imports(source, "experience_core.domain"))

    def test_allows_legal_relative_import_inside_domain_subpackage(self) -> None:
        # 曾误报：``..versioning`` 在 domain.sub 内指向 domain.versioning，是合法的。
        found = forbidden_project_imports(
            "from ..versioning import Revision\n",
            "experience_core.domain.sub",
        )
        self.assertEqual(found, set())

    def test_allows_single_level_relative_import_of_sibling(self) -> None:
        found = forbidden_project_imports(
            "from .versioning import Revision\n",
            f"{_PROJECT_ROOT}.{_DOMAIN_NAME}",
        )
        self.assertEqual(found, set())

    def test_allows_shared_top_level_helpers(self) -> None:
        for source in (
            "from experience_core.validation import require_positive_int\n",
            "from experience_core.errors import InvalidInputError\n",
            "from experience_core import errors\n",
        ):
            with self.subTest(source=source):
                self.assertEqual(forbidden_project_imports(source, "experience_core.domain"), set())

    def test_does_not_treat_package_attribute_as_submodule(self) -> None:
        # ``from experience_core import __version__`` 取的是包内对象，不是模块路径。
        found = forbidden_project_imports(
            "from experience_core import __version__\n", "experience_core.domain"
        )
        self.assertEqual(found, set())

    def test_ignores_third_party_and_stdlib(self) -> None:
        found = forbidden_project_imports(
            "import json\nfrom dataclasses import dataclass\n", "experience_core.domain"
        )
        self.assertEqual(found, set())

    def test_relative_import_is_not_treated_as_external_module(self) -> None:
        # 回归：顶层名解析曾以空包名还原相对导入，把 ``from .versioning import ...``
        # 变成裸名 ``versioning``，继而被第三方依赖检查误判为外部模块。
        names = _top_level_names("from .versioning import Revision\n", "experience_core.domain")
        self.assertEqual(names, {_PROJECT_ROOT})

    def test_relative_import_from_subpackage_resolves_to_project(self) -> None:
        names = _top_level_names("from ..validation import x\n", "experience_core.domain.sub")
        self.assertEqual(names, {_PROJECT_ROOT})

    def test_relative_import_never_yields_bare_sibling_name(self) -> None:
        # 裸名会绕过“项目内/标准库”判定；任何相对导入都必须归一到项目根。
        for source, package in (
            ("from .versioning import Revision\n", "experience_core.domain"),
            ("from ..validation import x\n", "experience_core.domain.sub"),
            ("from . import versioning\n", "experience_core.domain"),
        ):
            with self.subTest(source=source):
                self.assertNotIn("versioning", _top_level_names(source, package))
                self.assertNotIn("validation", _top_level_names(source, package))


class DomainSourceBoundaryTest(unittest.TestCase):
    def test_domain_package_contains_sources(self) -> None:
        # 防止路径写错导致下面的断言在空集合上恒真。
        self.assertTrue(list(_iter_domain_sources()))

    def test_adapters_package_contains_sources(self) -> None:
        # 同上：适配器侧也必须有源码，否则下面的反向依赖检查会空跑。
        self.assertTrue(list(_iter_adapters_sources()))

    def test_project_modules_are_discovered(self) -> None:
        # 解析依赖模块清单；清单为空会让“子模块”判定全部失效。
        self.assertIn("experience_core.application", _KNOWN_PROJECT_MODULES)
        self.assertIn("experience_core.domain", _KNOWN_PROJECT_MODULES)

    def test_domain_imports_only_stdlib_and_project_code(self) -> None:
        stdlib = set(sys.stdlib_module_names)
        forbidden: dict[str, set[str]] = {}
        for path in _iter_domain_sources():
            source = path.read_text(encoding="utf-8")
            for name in _top_level_names(source, _package_of(path)):
                if name == _PROJECT_ROOT or name in stdlib:
                    continue
                if name in _ALLOWED_THIRD_PARTY:
                    continue
                forbidden.setdefault(name, set()).add(path.name)
        self.assertEqual(forbidden, {}, f"domain 层出现未允许的导入：{forbidden}")

    def test_domain_does_not_import_storage_or_network_modules(self) -> None:
        # 显式列出最需要防住的几类实现依赖，失败信息比通用白名单更直观。
        banned = {"socket", "http", "urllib", "sqlite3", "ssl", "subprocess"}
        for path in _iter_domain_sources():
            source = path.read_text(encoding="utf-8")
            found = _top_level_names(source, _package_of(path)) & banned
            self.assertEqual(found, set(), f"{path.name} 导入了禁止模块：{sorted(found)}")

    def test_domain_does_not_import_implementation_layers(self) -> None:
        offenders: dict[str, set[str]] = {}
        for path in _iter_domain_sources():
            found = _forbidden_in_file(path)
            if found:
                offenders[path.name] = found
        self.assertEqual(offenders, {}, f"domain 依赖了实现层：{offenders}")


class AdapterLayerBoundaryTest(unittest.TestCase):
    """adapters 只许依赖 domain 与共用顶层模块，不得反向依赖用例层。

    这条边界此前没有任何检查，因此 ``adapters/deepseek.py`` 曾长期
    ``from experience_core.application.schedule import Extraction``：适配器为了
    自己的返回类型去依赖用例层，既让「适配器由组装入口注入」失效，也与
    ``application → adapters`` 构成跨层环。把 ``Extraction`` 移入 ``domain`` 后
    修复；本测试固定该结论，防止再退化。
    """

    def test_adapters_do_not_import_application_layer(self) -> None:
        offenders: dict[str, set[str]] = {}
        for path in _iter_adapters_sources():
            found = _forbidden_for_adapters(path.read_text(encoding="utf-8"), _package_of(path))
            if found:
                offenders[str(path.relative_to(_PACKAGE_DIR.parent))] = found
        self.assertEqual(
            offenders,
            {},
            f"adapters 反向依赖了 application（应把共用类型下沉到 domain）：{offenders}",
        )

    def test_layer_names_are_covered(self) -> None:
        # 反向依赖检查必须真的覆盖实现层名字，否则集合为空时恒真。
        self.assertEqual(_IMPLEMENTATION_LAYERS, frozenset({"adapters", "application", "cli"}))
        self.assertTrue(_forbidden_for_adapters("from experience_core.application import x\n", ""))


class DomainOfflineImportTest(unittest.TestCase):
    def _run_probe(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-c", textwrap.dedent(_PROBE_SOURCE)],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )

    def test_domain_imports_offline_in_fresh_interpreter(self) -> None:
        """新解释器导入 domain 的全部子模块：不联网、不写文件、不依赖实现层。"""
        completed = self._run_probe()
        self.assertEqual(
            completed.returncode,
            0,
            f"离线导入 domain 失败：stdout={completed.stdout!r} stderr={completed.stderr!r}",
        )
        self.assertTrue(
            completed.stdout.strip().startswith("OK"),
            f"探针未成功完成：{completed.stdout!r}",
        )

    def test_probe_covers_every_domain_module(self) -> None:
        # 防止“导入 0 个模块也算通过”：探针必须覆盖全部 domain 源文件。
        completed = self._run_probe()
        self.assertEqual(completed.returncode, 0, completed.stderr)
        imported = int(completed.stdout.strip().split("imported=")[1])
        self.assertEqual(imported, len(list(_iter_domain_sources())))


if __name__ == "__main__":
    unittest.main()
