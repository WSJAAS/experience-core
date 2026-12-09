"""来源读取适配器：文本文件与 Codex 派生记忆。

实现 [来源契约](../../docs/EXTENSION_CONTRACTS.md) §3 的 SourceReader 最小接口：

- ``scan(selection, cursor, limits)``：只读用户选定范围，返回有序来源描述与清点问题。
- ``read(locator, expected_version, limits)``：读取已清点定位，内容变化时报
  ``SOURCE_CHANGED``，不把旧定位与新正文搭配。

两个 Adapter 共用同一个 Interface 与同一套文件系统机制，只在**格式范围**与
**派生语义**上不同：``TextFileSourceReader`` 处理用户自己的 Markdown/TXT（直接
材料），``CodexMemorySourceReader`` 处理 Codex 各层总结（AI 派生材料）。这样避免
调用方按序组合一组小接口，也避免两个适配器各自复制一份遍历与编码逻辑。

三条硬约束：

- **只读**：适配器不写业务库、不创建知识、不调用模型；源目录字节保持不变。
- **不越界**：只读选定根之内，按解析后实际位置判断（目录联接会被展开），不自动
  扩展到 Codex 凭据、内部数据库或完整会话日志。
- **如实报告**：坏编码、不可读、过大、未知格式分别可见，都不静默跳过。

编码策略（初版）：严格 UTF-8，显式识别 UTF-8 BOM；不做多编码猜测——猜错会把乱码
当正文写进库，比明确失败更糟。
"""

from __future__ import annotations

import codecs
import os
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Protocol

from experience_core import paths
from experience_core.adapters.files.text_store import compute_fingerprint
from experience_core.domain.imports import (
    DerivationKind,
    IdentityBasis,
    ReadFailure,
    ScanCursor,
    ScanPage,
    SourceFormat,
    SourceItem,
    SourceSelection,
)
from experience_core.errors import (
    InvalidInputError,
    SourceChangedError,
    SourceUnreadableError,
)

# 单页清点上限；分页避免一次列出超大目录。
PAGE_SIZE: Final = 200

# 已支持的纯文本扩展名；未列出的必须报告为不支持，不静默跳过。
TEXT_SUFFIXES: Final = frozenset({".md", ".markdown", ".txt"})
# Codex 派生记忆的扩展名（可出现在任何 .md 上）。
CODEX_MEMORY_SUFFIX: Final = ".memory.md"

# 方案 §3 明确列出的 Codex 产物文件名（归一化后比较）。
# 刻意用**精确清单**而不是关键词匹配：后者会把用户手写的「个人总结.md」
# 「memory_leak.md」误标为 AI 材料，同时漏掉文件名里没有关键词的
# ``rollout_summaries/task.md``。
_CODEX_FILE_NAMES: Final = frozenset(
    {
        "memory.md",
        "memory_summary.md",
        "raw_memories.md",
        "raw_memory.md",
        "memories.md",
    }
)
# Codex 任务总结所在目录：其下的内容一律按 AI 派生处理。
_CODEX_ROLLOUT_DIR: Final = "rollout_summaries"

_BOM: Final = codecs.BOM_UTF8

# Codex 汇总层常见的文件名标记，用于提取可核对的上游关系线索。
_UPSTREAM_MARKERS: Final = ("upstream", "来源", "source:", "parent:", "会话", "conversation")


@dataclass(frozen=True, slots=True)
class ReadResult:
    """一次读取的结果：字节、文本与**实际**版本。

    ``actual_version`` 是读取那一刻的内容指纹；调用方必须把它与清点时的预期版本
    比对，不能假定两者相同。
    """

    locator: str
    payload: bytes
    text: str
    encoding: str
    actual_version: str
    byte_size: int


class SourceReader(Protocol):
    """读取适配器的最小接口；两个具体实现见本模块末尾。"""

    @property
    def source_format(self) -> SourceFormat: ...

    def scan(
        self,
        selection: SourceSelection,
        cursor: ScanCursor | None,
        limits: SourceSelection,
    ) -> ScanPage: ...

    def read(self, locator: str, expected_version: str, limits: SourceSelection) -> ReadResult: ...


def decode_text(payload: bytes) -> str:
    """按严格 UTF-8 解码，显式识别 BOM。

    坏字节**不**静默忽略或替换：抛出 ``UnicodeDecodeError`` 由调用方归类为
    ``BAD_ENCODING``。
    """
    if payload.startswith(_BOM):
        payload = payload[len(_BOM) :]
    return payload.decode("utf-8", errors="strict")


def _modified_at(path: Path) -> str:
    """文件修改时间（UTC，带时区）。"""
    return datetime.fromtimestamp(path.stat().st_mtime, tz=UTC).isoformat()


def _is_codex_material(path: Path) -> bool:
    """判断是否为 Codex 派生记忆材料。

    判定依据来自方案 §3 明确列出的 Codex 产物：

    > MEMORY.md、memory_summary.md、raw_memories.md 和 rollout_summaries 都按
    > AI 派生材料处理

    因此用**精确文件名清单**加 **rollout_summaries 目录位置**判定，而不是模糊匹配
    文件名关键词。模糊匹配两头都会错：

    - **漏**：``rollout_summaries/task.md`` 目录位置明确是 Codex 产物，文件名里却
      没有可匹配的关键词。
    - **误标**：用户手写的 ``个人总结.md``、``memory_leak.md``、``项目概览.md``
      只因含「总结/概览/memory」就被当成 AI 材料，从普通笔记里消失，反过来把
      用户自己的材料说成 AI 派生。

    ``.memory.md`` 后缀作为兼容形式一并接受（早先版本的约定）。
    """
    lowered = path.name.lower()
    if lowered.endswith(".memory.md"):
        return True
    if lowered in _CODEX_FILE_NAMES:
        return True
    # rollout_summaries 下的内容都是 Codex 任务总结，与文件名无关。
    return any(part.lower() == _CODEX_ROLLOUT_DIR for part in path.parts)


def _classify_path(path: Path) -> SourceFormat | None:
    """判定一份文件的来源格式；不受支持时返回 ``None``。

    需要**完整路径**而不只是文件名：Codex 的任务总结在
    ``rollout_summaries/`` 目录下，文件名本身不带任何可识别标记。
    """
    if _is_codex_material(path):
        return SourceFormat.CODEX_MEMORY
    if path.suffix.lower() in TEXT_SUFFIXES:
        return SourceFormat.TEXT
    return None


def _classify_suffix(name: str) -> SourceFormat | None:
    """按文件名判定格式；供只有名字的调用方使用（不含目录线索）。"""
    return _classify_path(Path(name))


def is_supported_source(name: str) -> bool:
    """该文件名是否属于已支持的来源格式。

    供清点**如实报告**未知格式使用：不受支持不等于不存在，必须可见
    （[来源契约](../../docs/EXTENSION_CONTRACTS.md) §3「不因未知格式静默跳过」）。
    """
    return _classify_suffix(name) is not None


def _extract_upstream_references(text: str) -> tuple[str, ...]:
    """从文本中提取可核对的上游引用线索。

    只做**文本线索**提取，不推断身份：行内出现标记时取其后的非空值。没有线索时
    返回空元组，表示「未取得上游」——调用方据此标为未解析，而不是伪造上游。
    """
    found: list[str] = []
    for line in text.splitlines():
        lowered = line.lower()
        for marker in _UPSTREAM_MARKERS:
            if marker in lowered:
                _, _, tail = line.partition(":")
                value = tail.strip()
                if value and value not in found:
                    found.append(value)
                break
    return tuple(found)


class _FileSystemReader:
    """两个 Adapter 共用的文件系统机制：范围解析、遍历、编码与版本复核。

    子类只需声明自己的格式范围与派生语义。
    """

    #: 该适配器处理的格式；由子类给出。
    _format: SourceFormat = SourceFormat.TEXT
    #: 该适配器产出材料的派生层次。
    _derivation: DerivationKind = DerivationKind.DIRECT

    def __init__(self, selection: SourceSelection) -> None:
        if not selection.roots:
            raise InvalidInputError("selection must contain at least one root")
        self._selection = selection
        self._roots = self._resolve_roots(selection.roots)

    @property
    def source_format(self) -> SourceFormat:
        return self._format

    @property
    def roots(self) -> tuple[Path, ...]:
        return self._roots

    @staticmethod
    def _resolve_roots(roots: Iterable[str]) -> tuple[Path, ...]:
        """把选定的根解析为绝对路径；不存在的根明确报错而不是静默跳过。"""
        resolved: list[Path] = []
        for root in roots:
            path = Path(root)
            if not path.exists():
                raise InvalidInputError(f"selection root does not exist: {root}")
            resolved.append(Path(os.path.realpath(str(path))))
        return tuple(resolved)

    def _accepts(self, path: Path) -> bool:
        """该适配器是否处理这个文件；子类可加自己的过滤条件。

        用**完整路径**判定：Codex 任务总结的识别依赖它所在的
        ``rollout_summaries/`` 目录，只看文件名会漏掉。
        """
        return _classify_path(path) is self._format

    @staticmethod
    def _files_under(root: Path) -> Iterator[Path]:
        """展开一个根，**只产出文件**。

        目录本身不是来源：``rglob("*")`` 会连目录一起产出，而名字像文件的目录
        （``notes.md/``）随后会被当成「不可读的来源」污染清单。这里统一过滤，
        所有调用方都不会看到目录。

        单文件根也受支持——契约允许「选定根/文件」。
        """
        if root.is_file():
            yield root
            return
        for path in root.rglob("*"):
            if path.is_file():
                yield path

    @staticmethod
    def _within(roots: tuple[Path, ...], candidate: Path) -> bool:
        """候选路径是否位于给定根之内（文件根本身也算命中）。"""
        return any(paths.paths_within(root, candidate) for root in roots)

    def _within_roots(self, candidate: Path) -> bool:
        """候选路径是否位于构造时授权的根之内。"""
        return self._within(self._roots, candidate)

    def scan(
        self,
        selection: SourceSelection | None = None,
        cursor: ScanCursor | None = None,
        limits: SourceSelection | None = None,
    ) -> ScanPage:
        """分页清点；返回有序条目与继续标记。

        ``selection`` 指定本次读取范围：传入更窄的范围会**确实缩小**读取范围
        （契约「只读范围内材料」）。未传时用构造时的授权范围。``limits`` 只用于
        取读取上限。

        **分页覆盖范围内全部文件**，包括格式不受支持的：把它们单独整批附在每页上会
        绕过页大小上限（一个含大量 .bin 的目录会被一次性全部返回）。因此这里把
        「受支持」与「不受支持」放进同一个按键排序的流里统一分页——每页的
        ``items`` 与 ``unsupported`` 合计不超过 ``PAGE_SIZE``，且跨页求和不重不漏。

        游标是**键集游标**（上一项已消费的稳定排序键），不是下标：翻页期间前序
        文件被删除或新增都不会导致漏项或重复。
        """
        limits_source = limits or selection or self._selection
        scope = self._scope_roots(selection)
        entries = self._iter_entries(scope)
        start_key = cursor.key if cursor is not None else None
        last_key: str | None = None
        items: list[SourceItem] = []
        unsupported: list[str] = []
        consumed = 0
        for key, path, supported in entries:
            if start_key is not None and key <= start_key:
                continue
            if consumed >= PAGE_SIZE:
                # 游标携带**稳定排序键**（与比较时同一口径），而不是原始路径：
                # 两者不一致会让下一页的「key <= start_key」判断失效。
                return ScanPage(
                    items=tuple(items),
                    next_cursor=ScanCursor(position=0, key=last_key or key),
                    unsupported=tuple(unsupported),
                )
            if supported:
                items.append(self._describe(path, limits_source.max_bytes))
            else:
                unsupported.append(str(path))
            consumed += 1
            last_key = key
        return ScanPage(items=tuple(items), next_cursor=None, unsupported=tuple(unsupported))

    def _iter_entries(self, roots: tuple[Path, ...]) -> list[tuple[str, Path, bool]]:
        """范围内全部文件的 ``(排序键, 路径, 是否受本适配器支持)``，按键稳定排序。

        条目级过滤（不支持的也保留）是刻意的：清点必须能对账，未知格式既要可见
        又要受分页约束。
        """
        seen: set[str] = set()
        entries: list[tuple[str, Path, bool]] = []
        for root in roots:
            for path in self._files_under(root):
                resolved = Path(os.path.realpath(str(path)))
                if not self._within(roots, resolved):
                    # 目录联接指向范围之外：跳过而不是跟随。
                    continue
                key = paths.comparable_path(resolved)
                if key in seen:
                    continue
                seen.add(key)
                entries.append((key, resolved, self._accepts(resolved)))
        entries.sort(key=lambda entry: entry[0])
        return entries

    def unsupported_paths(self, roots: tuple[Path, ...] | None = None) -> tuple[str, ...]:
        """列出范围内**存在但格式不受支持**的文件。

        契约要求「不因未知格式静默跳过」：清点必须让这些文件可见，否则「清点总数」
        与「目录内文件数」对不上而无从察觉。调用方据此把它们计入排除项。

        整批列出用于人工核查；分页遍历时请用 ``scan`` 的 ``unsupported`` 字段，
        后者受页大小约束。
        """
        scope = roots if roots is not None else self._roots
        return tuple(str(path) for _, path, supported in self._iter_entries(scope) if not supported)

    def _scope_roots(self, selection: SourceSelection | None) -> tuple[Path, ...]:
        """解析本次调用的读取范围，并确认它不超出构造时的授权范围。

        缩小范围允许；扩大范围（或提供无关目录）拒绝——授权在构造时确定，调用方
        不能借调用参数把读取范围扩到授权之外。
        """
        if selection is None:
            return self._roots
        requested = self._resolve_roots(selection.roots)
        for root in requested:
            if not any(paths.paths_within(allowed, root) for allowed in self._roots):
                raise InvalidInputError(f"selection root is outside the authorized scope: {root}")
        return requested

    def _describe(self, path: Path, max_bytes: int) -> SourceItem:
        """描述一个候选文件；失败如实记录，不中断整次清点。"""
        display_name = path.name
        try:
            stat = path.stat()
        except OSError:
            return self._failed(path, display_name, ReadFailure.UNREADABLE)
        if stat.st_size > max_bytes:
            return self._failed(path, display_name, ReadFailure.TOO_LARGE)
        try:
            payload = path.read_bytes()
        except OSError:
            return self._failed(path, display_name, ReadFailure.UNREADABLE)
        try:
            text = decode_text(payload)
        except UnicodeDecodeError:
            return self._failed(path, display_name, ReadFailure.BAD_ENCODING)

        upstream = (
            _extract_upstream_references(text)
            if self._derivation is not DerivationKind.DIRECT
            else ()
        )
        return SourceItem(
            locator=str(path),
            display_name=display_name,
            source_format=self._format,
            derivation=self._derivation,
            identity_basis=IdentityBasis.PATH_ONLY,
            snapshot_fingerprint=compute_fingerprint(payload),
            byte_size=len(payload),
            modified_at=_modified_at(path),
            upstream_references=upstream,
        )

    def _failed(self, path: Path, display_name: str, failure: ReadFailure) -> SourceItem:
        return SourceItem(
            locator=str(path),
            display_name=display_name,
            source_format=self._format,
            derivation=self._derivation,
            identity_basis=IdentityBasis.UNKNOWN,
            snapshot_fingerprint="",
            byte_size=0,
            modified_at="",
            failure=failure,
        )

    def read(
        self, locator: str, expected_version: str, limits: SourceSelection | None = None
    ) -> ReadResult:
        """读取一个已清点定位；内容与预期版本不符时报 ``SOURCE_CHANGED``。

        绝不把旧定位与新正文搭配返回：版本不符时抛错，由调用方重新清点。

        **先按文件大小判上限再读**：先整读再判大小意味着一个超大文件仍会被完整读入
        内存，上限就失去意义（[来源契约](../../docs/EXTENSION_CONTRACTS.md) §3
        「对输入和输出实行体积限制」）。
        """
        effective = limits or self._selection
        resolved = Path(os.path.realpath(str(Path(locator))))
        if not self._within_roots(resolved):
            raise InvalidInputError(f"locator is outside the selected roots: {locator}")
        if not resolved.is_file():
            # 目录、失效联接等不是文件：分类为 NOT_A_FILE 而不是笼统的读取失败。
            raise SourceUnreadableError(
                f"locator is not a readable file: {locator}",
                reason=ReadFailure.NOT_A_FILE,
            )

        try:
            size = resolved.stat().st_size
        except OSError as exc:
            raise SourceUnreadableError(
                f"source is not readable: {locator}", reason=ReadFailure.UNREADABLE
            ) from exc
        if size > effective.max_bytes:
            raise SourceUnreadableError(
                f"source exceeds the {effective.max_bytes} byte limit: {locator}",
                reason=ReadFailure.TOO_LARGE,
            )

        try:
            # 读取上限略大于已判定的大小：确认它在 stat 与 read 之间没有增长。
            with resolved.open("rb") as handle:
                payload = handle.read(effective.max_bytes + 1)
        except OSError as exc:
            raise SourceUnreadableError(
                f"source is not readable: {locator}", reason=ReadFailure.UNREADABLE
            ) from exc
        if len(payload) > effective.max_bytes:
            # 文件在 stat 之后被追加：同样按超限处理，不返回超量内容。
            raise SourceUnreadableError(
                f"source exceeds the {effective.max_bytes} byte limit: {locator}",
                reason=ReadFailure.TOO_LARGE,
            )
        actual_version = compute_fingerprint(payload)
        if expected_version and actual_version != expected_version:
            raise SourceChangedError(f"source content changed since it was scanned: {locator}")
        try:
            text = decode_text(payload)
        except UnicodeDecodeError as exc:
            # 坏编码要作为**独立的**原因报告，不能混进笼统的读取失败：调用方据此
            # 决定是转人工处理编码，还是重新清点或放弃。
            raise SourceUnreadableError(
                f"source is not valid UTF-8: {locator}", reason=ReadFailure.BAD_ENCODING
            ) from exc
        return ReadResult(
            locator=str(resolved),
            payload=payload,
            text=text,
            encoding="utf-8",
            actual_version=actual_version,
            byte_size=len(payload),
        )


class TextFileSourceReader(_FileSystemReader):
    """读取用户自己的 Markdown/TXT：直接材料，不假定任何 AI 派生关系。"""

    _format = SourceFormat.TEXT
    _derivation = DerivationKind.DIRECT


class CodexMemorySourceReader(_FileSystemReader):
    """读取 Codex 派生记忆（各层总结与任务总结）。

    一律标为 **AI 派生**：Codex 的 MEMORY、概览、raw_memories 与任务总结都是模型
    产物，不增加独立证据（验收 V02）。上游对话未取得时，身份依据保持未解析，
    不拿文件名冒充完整会话。
    """

    _format = SourceFormat.CODEX_MEMORY
    _derivation = DerivationKind.AI_SUMMARY
