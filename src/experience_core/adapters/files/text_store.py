"""原文文件存储：安全落盘、内容寻址与可定位引用。

设计依据本模块实验结论（docs/research/S1_01_2_STORAGE_CANDIDATE.md §2.7）：

- 先写暂存文件并 ``fsync``，再用 ``os.replace`` 原子换入目标位置；读者不会看到
  半写文件，失败只留下可回收的暂存。
- 路径先 ``resolve()`` 再做目录包含校验，防止越界写入
  （docs/CODING_STANDARDS.md 第 2 节：写入前验证最终路径与允许范围）。
- 内容寻址：定位由内容指纹决定，因此同一内容重复导入得到同一路径，天然幂等。

本子项**不提供删除或清理**：删除语义尚未确定，规范禁止在语义确定前提供破坏性
清理。暂存残留需人工处理，本模块不自动清除。
"""

from __future__ import annotations

import os
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from experience_core import paths
from experience_core.domain.storage import require_content_fingerprint
from experience_core.errors import InvalidInputError, StorageFailedError
from experience_core.validation import compute_fingerprint as _compute_fingerprint

# 指纹前两位作为分片目录，避免单目录堆积过多文件。
_SHARD_LENGTH: Final = 2
_STAGING_DIR_NAME: Final = "_staging"
_TEXT_DIR_NAME: Final = "text"

# 单次写入的字节上限，防止误把巨大文件读入内存后落盘。
MAX_TEXT_BYTES: Final = 64 * 1024 * 1024

# 并发发布同一内容地址时的重试次数与退避（见 _publish_staged）。
_REPLACE_ATTEMPTS: Final = 12
_REPLACE_BACKOFF_SECONDS: Final = 0.02


@dataclass(frozen=True, slots=True)
class StoredText:
    """已落盘原文的定位结果。"""

    locator: str
    content_fingerprint: str
    byte_size: int


# 指纹算法是纯计算，且 domain 也要用（条目身份）。真正的实现放在
# ``experience_core.validation``，这里只做**转出**，保留原有导入路径不变。
compute_fingerprint = _compute_fingerprint


def _publish_staged(temporary: Path, target: Path, payload: bytes) -> None:
    """把已落盘的暂存文件原子地发布到内容地址 ``target``。

    内容寻址下「同内容发布到同一目标」是幂等操作，但 Windows 上两个线程同时
    ``os.replace`` 到同一目标会间歇性失败（目标句柄被另一线程短暂持有，
    报 ``PermissionError``）。因此这里：

    1. 失败后先看目标是否已被并发写者以**相同内容**建立——若是则本次视为完成，
       删除自己的暂存文件即可（这正是内容寻址的语义，不是错误）；
    2. 否则有限次重试，覆盖短暂的共享冲突；
    3. 仍失败则把底层 ``OSError`` 抛给调用方，由其转成存储错误。

    注意先删除自己的暂存文件再返回：否则会留下永久残留。
    """
    last_error: OSError | None = None
    for attempt in range(_REPLACE_ATTEMPTS):
        try:
            os.replace(temporary, target)
            return
        except OSError as exc:
            last_error = exc
            # 并发写者可能已经放好同一内容；内容寻址下等价于本次成功。
            if _target_has_content(target, payload):
                _discard(temporary)
                return
            if attempt + 1 < _REPLACE_ATTEMPTS:
                time.sleep(_REPLACE_BACKOFF_SECONDS * (attempt + 1))

    # 最后一次机会：重试期间并发写者可能刚好完成。
    if _target_has_content(target, payload):
        _discard(temporary)
        return
    # 真正失败：os.replace 是原子的，失败时目标未被改动，暂存字节已无用；
    # 清理后抛出，避免在授权目录内留下无主残留。
    _discard(temporary)
    if last_error is not None:
        raise last_error
    raise StorageFailedError(f"failed to publish stored text: {target}")  # pragma: no cover


def _target_has_content(target: Path, payload: bytes) -> bool:
    """目标是否存在且内容与期望一致（并发写者已完成同一内容的判定）。"""
    try:
        return target.is_file() and target.read_bytes() == payload
    except OSError:
        # 目标正被替换时可能读不到；交由重试逻辑处理。
        return False


def _discard(path: Path) -> None:
    """删除暂存文件；失败不掩盖主流程（残留可按定位清理）。"""
    try:
        path.unlink(missing_ok=True)
    except OSError:  # pragma: no cover - 清理失败不作为写入失败
        pass


def _require_within(root: Path, target: Path) -> Path:
    """确认 ``target`` 解析后仍在 ``root`` 之内。

    使用 ``resolve()``：它会展开符号链接与 Windows 目录联接（junction）。
    仅比较字面路径会漏掉「``_staging`` 是指向外部目录的联接」这类情况，
    使写入实际落在授权目录之外（docs/CODING_STANDARDS.md 第 2 节：写入前验证
    最终路径与允许范围）。

    比较前必须把两侧都规范化为同一形式：Windows 上 ``resolve()`` 会间歇地返回
    扩展长度形式 ``\\\\?\\C:\\...``（取决于调用时目录是否已被创建），而该前缀与
    普通形式比较时 ``is_relative_to`` 恒为假——于是合法路径会被误判为越界并拒绝。
    该问题只在并发创建子目录时出现，因此用比较函数统一剥掉前缀再比。
    """
    resolved_root = root.resolve()
    resolved_target = target.resolve()
    if not _is_within(resolved_root, resolved_target):
        raise InvalidInputError(f"path escapes the authorized text root: {target}")
    return resolved_target


def _is_within(root: Path, target: Path) -> bool:
    """判断 ``target`` 是否等于 ``root`` 或位于其下（按规范化后的路径比较）。"""
    return paths.paths_within(root, target)


def _locator_for(root: Path, target: Path) -> str:
    """由受控目录与目标路径推导用于持久化的定位字符串。

    不能直接 ``target.relative_to(root.resolve())``：两侧可能分别处于普通形式与
    Windows 扩展长度形式（``\\\\?\\C:\\...``），此时 ``relative_to`` 会抛
    ``ValueError``——这正是 ``_is_within`` 要规避的同一问题。这里改为按规范化
    文本做前缀裁剪，与包含校验使用同一套比较口径，因此**不会**因路径形式不同而
    失败，也不会逃出未分类异常。
    """
    root_text = paths.comparable_path(root)
    target_text = paths.comparable_path(target)
    prefix = root_text.rstrip("\\/") + os.sep
    if target_text == root_text:
        raise StorageFailedError(f"target path is the text root itself: {target}")
    if not target_text.startswith(prefix):
        raise StorageFailedError(f"cannot derive a locator outside the text root: {target}")
    return target_text[len(prefix) :]


class TextStore:
    """受控目录内的原文存储。

    目录布局：``<root>/text/<ab>/<fingerprint>``，其中 ``ab`` 是指纹前两位。
    另设 ``<root>/_staging`` 存放写入过程中的暂存文件。
    """

    def __init__(self, root: Path, *, collection: str = "text") -> None:
        if collection not in {"text", "memos", "skills"}:
            raise InvalidInputError("unknown text collection")
        self._root = Path(root)
        self._collection = collection

    @property
    def root(self) -> Path:
        return self._root

    def _text_root(self) -> Path:
        return self._root / self._collection

    def _staging_dir(self) -> Path:
        return self._root / _STAGING_DIR_NAME

    def path_for(self, content_fingerprint: str) -> Path:
        """由内容指纹推导目标路径，并校验其位于授权目录内。"""
        fingerprint = require_content_fingerprint(content_fingerprint)
        candidate = self._text_root() / fingerprint[:_SHARD_LENGTH] / fingerprint
        return _require_within(self._root, candidate)

    def store_bytes(self, payload: bytes, *, content_fingerprint: str | None = None) -> StoredText:
        """把原文写入受控目录，返回可定位引用。

        ``content_fingerprint`` 可由调用方给出（例如适配器已计算过）；给出时必须与
        实际内容一致，否则报错而不是接受一个错误的定位。
        """
        if len(payload) > MAX_TEXT_BYTES:
            raise InvalidInputError(f"text exceeds the {MAX_TEXT_BYTES} byte limit")

        actual = compute_fingerprint(payload)
        if content_fingerprint is not None:
            expected = require_content_fingerprint(content_fingerprint)
            if expected != actual:
                raise InvalidInputError(
                    "provided content_fingerprint does not match the payload being stored"
                )

        target = self.path_for(actual)
        if target.is_file():
            # 内容寻址：同内容已存在即复用。但必须核对**内容**而不是仅比大小：
            # 仅比字节数会把「同尺寸但内容不同」的损坏文件当成命中，把损坏当成功返回。
            existing = self._read_existing(target)
            if existing == payload:
                return StoredText(_locator_for(self._root, target), actual, len(payload))
            raise StorageFailedError(
                f"stored text at {target} does not match its content address; refusing to reuse"
            )

        # 暂存目录也必须做包含校验：若它是指向外部目录的联接，写入会落到授权目录之外。
        # 写入使用解析后的路径，避免经由联接跳转。
        staging = _require_within(self._root, self._staging_dir())
        staging.mkdir(parents=True, exist_ok=True)
        staging = _require_within(self._root, staging)
        temporary = staging / f"{uuid.uuid4().hex}.part"

        target_parent = _require_within(self._root, target.parent)
        target_parent.mkdir(parents=True, exist_ok=True)

        try:
            with open(temporary, "wb") as handle:
                handle.write(payload)
                handle.flush()
                # 先落盘再换入：替换成功后内容已经是持久的。
                os.fsync(handle.fileno())
            _publish_staged(temporary, target, payload)
        except OSError as exc:
            raise StorageFailedError(f"failed to store original text: {target}") from exc

        return StoredText(_locator_for(self._root, target), actual, len(payload))

    def _read_existing(self, target: Path) -> bytes:
        """读取已存在的目标文件内容；读取失败按存储错误报告。"""
        try:
            return target.read_bytes()
        except OSError as exc:
            raise StorageFailedError(f"failed to verify existing stored text: {target}") from exc

    def read_bytes(self, locator: str) -> bytes:
        """按定位读取原文；越界或缺文件都明确报错。"""
        if not locator:
            raise InvalidInputError("locator must not be empty")
        target = _require_within(self._root, self._root / locator)
        if not target.is_file():
            raise StorageFailedError(f"original text is missing at locator: {locator}")
        try:
            return target.read_bytes()
        except OSError as exc:
            raise StorageFailedError(f"failed to read original text: {locator}") from exc

    def exists(self, locator: str) -> bool:
        """判断定位对应文件是否存在（不抛越界以外的错误）。"""
        if not locator:
            return False
        try:
            target = _require_within(self._root, self._root / locator)
        except InvalidInputError:
            return False
        return target.is_file()
