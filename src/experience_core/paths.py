"""跨层复用的路径比较辅助。

单独成模块是因为原文存储与备份恢复都需要判断「两个目录是否互相包含」，而
直接使用 ``Path.relative_to`` / ``is_relative_to`` 在 Windows 上不可靠：``resolve()``
会**间歇性**返回扩展长度形式 ``\\\\?\\C:\\...``（取决于调用瞬间目录是否已存在），
该形式与普通形式比较时恒为假。因此统一在这里把两侧路径规范化后按前缀比较。

本模块只做纯字符串运算，不访问文件系统，也不依赖任何项目内部类型。
"""

from __future__ import annotations

import os
from pathlib import Path, PurePosixPath, PureWindowsPath

from experience_core.errors import InvalidInputError

# Windows 扩展长度路径前缀；``\\?\UNC\`` 是网络路径的对应形式。
EXTENDED_PREFIX = "\\\\?\\"
EXTENDED_UNC_PREFIX = "\\\\?\\UNC\\"


def comparable_path(path: Path) -> str:
    """把路径转成可稳定比较的字符串形式。

    两步都不能省：

    1. **绝对化**：相对路径按当前工作目录解析，否则 ``data/inside`` 这类相对写法
       与绝对根比较时永远不匹配，会让「必须独立位置」之类的校验被绕过。
    2. **解析符号链接与目录联接**：Windows 的 junction（以及符号链接）是**别名**，
       ``os.path.abspath`` 不解析它，于是 ``alias/inside``（alias 指向受保护目录）
       会被判为「在受保护目录之外」而放行——保护形同虚设。``os.path.realpath``
       会展开这类别名。

    随后剥掉扩展长度前缀，并统一大小写与分隔符，使同一目录的不同写法得到同一结果
    （Windows 路径大小写不敏感）。``realpath`` 对**尚不存在**的路径同样可用，因此
    备份目标在创建前也能被比较。
    """
    text = os.path.realpath(str(path))
    if text.startswith(EXTENDED_UNC_PREFIX):
        text = "\\\\" + text[len(EXTENDED_UNC_PREFIX) :]
    elif text.startswith(EXTENDED_PREFIX):
        text = text[len(EXTENDED_PREFIX) :]
    return os.path.normcase(os.path.normpath(text))


def paths_within(root: Path, target: Path) -> bool:
    """判断 ``target`` 是否等于 ``root`` 或位于其下。"""
    root_text = comparable_path(root)
    target_text = comparable_path(target)
    if target_text == root_text:
        return True
    return target_text.startswith(root_text.rstrip("\\/") + os.sep)


def paths_overlap(first: Path, second: Path) -> bool:
    """判断两个路径是否互相包含（任一方位于另一方之内，或两者相同）。

    用于「备份必须放在独立位置」这类检查：只要有一侧包含另一侧，就不是独立位置。
    """
    return paths_within(first, second) or paths_within(second, first)


def require_relative_locator(locator: str, *, field_name: str = "locator") -> PurePosixPath:
    """校验一个定位字符串是**相对**路径，且不包含任何向上跳出的成分。

    定位可能来自持久化记录或外部备份，因此按不可信输入处理：绝对路径、盘符、
    UNC 前缀与任何 ``..`` 成分都拒绝。返回规范化的纯路径（不做文件系统访问），
    供调用方安全地拼接。

    只做词法校验是不够的符号链接/联接防护的替代，但它是拼接前必须通过的第一道
    关卡：``..`` 会让 ``root / locator`` 直接指向 root 之外。
    """
    if not locator or not locator.strip():
        raise InvalidInputError(f"{field_name} must not be empty")
    if locator != locator.strip():
        raise InvalidInputError(f"{field_name} must not have surrounding whitespace")
    # NUL 字节会让底层路径 API 行为不可预期，直接拒绝。
    if "\x00" in locator:
        raise InvalidInputError(f"{field_name} must not contain NUL bytes")

    normalised = locator.replace("\\", "/")
    if PurePosixPath(normalised).is_absolute() or PureWindowsPath(locator).is_absolute():
        raise InvalidInputError(f"{field_name} must be a relative path: {locator}")
    # 盘符形式（``C:foo``）在 Windows 上是「该盘当前目录」，同样不是安全相对路径。
    if PureWindowsPath(locator).drive:
        raise InvalidInputError(f"{field_name} must not contain a drive: {locator}")

    parts = [part for part in normalised.split("/") if part not in ("", ".")]
    if any(part == ".." for part in parts):
        raise InvalidInputError(f"{field_name} must not traverse upwards: {locator}")
    if not parts:
        raise InvalidInputError(f"{field_name} must not be empty: {locator}")
    return PurePosixPath(*parts)


def join_within(root: Path, locator: str, *, field_name: str = "locator") -> Path:
    """把已校验的相对定位安全地拼到 ``root`` 下，并再次确认仍在 root 之内。

    两道保障：先做词法校验（拒绝绝对路径与 ``..``），再在拼接后按规范化路径
    比较包含关系。任一条不满足即报输入错误，绝不让写操作落到 root 之外。
    """
    relative = require_relative_locator(locator, field_name=field_name)
    candidate = root.joinpath(*relative.parts)
    if not paths_within(root, candidate):
        raise InvalidInputError(f"{field_name} escapes {root}: {locator}")
    return candidate
