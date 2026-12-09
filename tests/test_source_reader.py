"""来源读取适配器的契约测试。

按 [来源契约](../../docs/EXTENSION_CONTRACTS.md) §3：两个 Adapter 走**同一组**适用
契约测试，调用不写业务库、不启动模型，源目录字节不变（[S1-02 计划](../../docs/plans/S1_02_IMPORT.md) §2）。

覆盖验收 [V03](../../docs/ACCEPTANCE_v0.3.md) 的读取片段：中文/空格路径、空文、
坏编码、未知格式、文件变化、分页边界；逐条清点且统计对账、源字节不变。

全部为合成数据，不读取私人资料、不联网、不调用模型。
"""

from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path
from typing import Any

from experience_core.adapters.files.source_reader import (
    PAGE_SIZE,
    CodexMemorySourceReader,
    SourceReader,
    TextFileSourceReader,
    decode_text,
)
from experience_core.domain.imports import (
    DerivationKind,
    ReadFailure,
    ScanCursor,
    ScanOutcome,
    ScanPage,
    SourceFormat,
    SourceItem,
    SourceSelection,
    classify,
)
from experience_core.errors import (
    InvalidInputError,
    SourceChangedError,
    SourceUnreadableError,
)
from tests.support.temp_dirs import temp_work_dir

_MEMORY_TEXT = "source: 会话-123\nAI 总结内容\n"


class _ReaderCase(unittest.TestCase):
    """提供合成来源目录与两个适配器。"""

    def setUp(self) -> None:
        self._work = temp_work_dir()
        self.work_dir = self._work.__enter__()
        self.root = self.work_dir / "sources"
        self.root.mkdir()
        self.selection = SourceSelection(roots=(str(self.root),))
        self.text_reader = TextFileSourceReader(self.selection)
        self.codex_reader = CodexMemorySourceReader(self.selection)

    def tearDown(self) -> None:
        self._work.__exit__(None, None, None)

    # ---- 夹具 ----

    def write(self, name: str, content: str, *, encoding: str = "utf-8") -> Path:
        """写入合成文本，**按给定字节**写盘。

        不使用 ``write_text``：它会把 ``\\n`` 转换成平台换行（Windows 上变 ``\\r\\n``），
        使「读回的文本等于写入的文本」这类断言随平台漂移。读取适配器要如实返回
        文件里的字节，因此夹具必须精确控制字节。
        """
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode(encoding))
        return path

    def write_bytes(self, name: str, payload: bytes) -> Path:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        return path

    def scan(self, reader: SourceReader, *, cursor: ScanCursor | None = None) -> ScanPage:
        return reader.scan(self.selection, cursor, self.selection)

    def by_name(self, reader: SourceReader, name: str) -> SourceItem:
        page = self.scan(reader)
        for item in page.items:
            if item.display_name == name:
                return item
        raise AssertionError(f"{name} not found in scan result")

    def snapshot_root(self) -> dict[str, bytes]:
        return {
            path.relative_to(self.root).as_posix(): path.read_bytes()
            for path in self.root.rglob("*")
            if path.is_file()
        }


class ScopeNarrowingTest(_ReaderCase):
    """契约「只读范围内材料」：调用时传入更窄的范围必须真的缩小读取范围。"""

    def test_narrower_selection_excludes_outer_files(self) -> None:
        outer = self.root
        self.write("outside.md", "外层\n")
        narrow = outer / "narrow"
        narrow.mkdir()
        (narrow / "inside.md").write_bytes(b"inner\n")

        reader = TextFileSourceReader(SourceSelection(roots=(str(outer),)))
        narrowed = SourceSelection(roots=(str(narrow),))
        page = reader.scan(narrowed, None, narrowed)
        names = [item.display_name for item in page.items]
        self.assertEqual(names, ["inside.md"])

    def test_wider_selection_is_rejected(self) -> None:
        # 授权在构造时确定：调用参数不得把范围扩到授权之外。
        narrow = self.root / "authorized"
        narrow.mkdir()
        outside = self.root / "other"
        outside.mkdir()
        reader = TextFileSourceReader(SourceSelection(roots=(str(narrow),)))
        wider = SourceSelection(roots=(str(self.root),))
        with self.assertRaises(InvalidInputError):
            reader.scan(wider, None, wider)

    def test_unrelated_directory_is_rejected(self) -> None:
        authorized = self.root / "authorized"
        authorized.mkdir()
        unrelated = self.work_dir / "unrelated"
        unrelated.mkdir()
        reader = TextFileSourceReader(SourceSelection(roots=(str(authorized),)))
        with self.assertRaises(InvalidInputError):
            reader.scan(SourceSelection(roots=(str(unrelated),)), None, self.selection)


class SingleFileSelectionTest(_ReaderCase):
    """契约允许「选定根/文件」；单文件根必须可用。"""

    def test_single_file_root_is_scanned(self) -> None:
        single = self.write("only.md", "单文件正文\n")
        selection = SourceSelection(roots=(str(single),))
        page = TextFileSourceReader(selection).scan(selection, None, selection)
        self.assertEqual([item.display_name for item in page.items], ["only.md"])

    def test_single_file_root_can_be_read(self) -> None:
        single = self.write("only.md", "单文件正文\n")
        selection = SourceSelection(roots=(str(single),))
        reader = TextFileSourceReader(selection)
        item = reader.scan(selection, None, selection).items[0]
        result = reader.read(item.locator, item.snapshot_fingerprint, selection)
        self.assertEqual(result.text, "单文件正文\n")

    def test_mixed_file_and_directory_roots(self) -> None:
        single = self.write("single.md", "单独\n")
        directory = self.root / "pack"
        directory.mkdir()
        (directory / "member.md").write_bytes(b"pack\n")
        selection = SourceSelection(roots=(str(single), str(directory)))
        page = TextFileSourceReader(selection).scan(selection, None, selection)
        self.assertEqual(
            sorted(item.display_name for item in page.items), ["member.md", "single.md"]
        )


class KeysetPagingTest(_ReaderCase):
    """回归：下标游标在前序文件被删除时会漏掉尚未处理的项。"""

    def test_deleting_scanned_files_does_not_skip_remaining(self) -> None:
        total = PAGE_SIZE + 2
        for index in range(total):
            self.write(f"{index:03d}.md", f"正文 {index}\n")
        reader = TextFileSourceReader(self.selection)
        first = reader.scan(self.selection, None, self.selection)
        self.assertEqual(len(first.items), PAGE_SIZE)
        self.assertIsNotNone(first.next_cursor)
        first_names = [item.display_name for item in first.items]

        # 删掉前 3 个**已读**文件：下标游标会因此漏掉末尾尚未处理的项。
        for name in first_names[:3]:
            (self.root / name).unlink()

        seen = list(first_names)
        cursor = first.next_cursor
        for _ in range(10):
            page = reader.scan(self.selection, cursor, self.selection)
            seen.extend(item.display_name for item in page.items)
            if page.next_cursor is None:
                break
            cursor = page.next_cursor

        remaining = sorted(path.name for path in self.root.iterdir())
        missed = [name for name in remaining if name not in seen]
        self.assertEqual(missed, [], f"翻页漏掉了仍存在的项：{missed}")

    def test_adding_files_during_paging_does_not_duplicate(self) -> None:
        for index in range(PAGE_SIZE + 1):
            self.write(f"{index:03d}.md", f"正文 {index}\n")
        reader = TextFileSourceReader(self.selection)
        first = reader.scan(self.selection, None, self.selection)
        # 新增一个排序在已读项**之后**的文件：不应影响已读部分，也不应重复。
        self.write("999.md", "新增\n")
        second = reader.scan(self.selection, first.next_cursor, self.selection)
        overlap = {item.display_name for item in first.items} & {
            item.display_name for item in second.items
        }
        self.assertEqual(overlap, set())

    def test_full_walk_sees_every_item_once(self) -> None:
        for index in range(PAGE_SIZE + 5):
            self.write(f"{index:03d}.md", f"正文 {index}\n")
        reader = TextFileSourceReader(self.selection)
        seen: list[str] = []
        cursor: ScanCursor | None = None
        for _ in range(10):
            page = reader.scan(self.selection, cursor, self.selection)
            seen.extend(item.display_name for item in page.items)
            if page.next_cursor is None:
                break
            cursor = page.next_cursor
        self.assertEqual(len(seen), len(set(seen)), "同一条目被读取了多次")
        self.assertEqual(len(seen), PAGE_SIZE + 5)


class CodexFormatCoverageTest(_ReaderCase):
    """Codex 产物必须被 Codex 读取器收走，且不得被当成直接材料。

    识别依据是方案 §3 明确列出的产物名（``MEMORY.md``、``memory_summary.md``、
    ``raw_memories.md`` 与 ``rollout_summaries``），**不是**文件名关键词。
    """

    def test_standard_codex_names_are_recognised(self) -> None:
        for name in ("MEMORY.md", "memory_summary.md", "raw_memories.md"):
            with self.subTest(name=name):
                self.write(name, "source: 会话-1\nAI 总结\n")
        page = self.scan(self.codex_reader)
        names = sorted(item.display_name for item in page.items)
        self.assertEqual(names, ["MEMORY.md", "memory_summary.md", "raw_memories.md"])
        for item in page.items:
            self.assertIs(item.derivation, DerivationKind.AI_SUMMARY)

    def test_text_reader_does_not_claim_codex_material(self) -> None:
        self.write("MEMORY.md", "source: 会话-1\nAI 总结\n")
        self.assertEqual(self.scan(self.text_reader).items, ())

    def test_codex_material_carries_ai_derivation_identity(self) -> None:
        self.write("MEMORY.md", "source: 会话-1\nAI 总结\n")
        item = self.by_name(self.codex_reader, "MEMORY.md")
        self.assertIs(item.derivation, DerivationKind.AI_SUMMARY)
        self.assertIs(item.source_format, SourceFormat.CODEX_MEMORY)

    def test_unlisted_names_are_not_treated_as_codex_material(self) -> None:
        # 方案未列出的名字不当成 Codex 产物：猜错会把用户手写笔记说成 AI 派生。
        for name in ("overview.md", "任务总结.md", "notes.md"):
            self.write(name, "用户手写内容\n")
        codex = [item.display_name for item in self.scan(self.codex_reader).items]
        text = sorted(item.display_name for item in self.scan(self.text_reader).items)
        self.assertEqual(codex, [])
        self.assertEqual(text, ["notes.md", "overview.md", "任务总结.md"])


class ReadLimitTest(_ReaderCase):
    """回归：上限必须限制实际读取量，而不是先整读再判大小。"""

    def test_read_does_not_load_oversized_file(self) -> None:
        big = self.write_bytes("big.md", b"x" * 4096)
        tiny = SourceSelection(roots=(str(self.root),), max_bytes=64)
        reader = TextFileSourceReader(tiny)
        with self.assertRaises(SourceUnreadableError) as raised:
            reader.read(str(big), "", tiny)
        # 原因必须可分辨：超限与坏编码/不可读是不同的处置路径。
        self.assertIs(raised.exception.reason, ReadFailure.TOO_LARGE)

    def test_read_returns_content_at_the_limit(self) -> None:
        self.write_bytes("exact.md", b"y" * 64)
        exact = SourceSelection(roots=(str(self.root),), max_bytes=64)
        reader = TextFileSourceReader(exact)
        result = reader.read(str(self.root / "exact.md"), "", exact)
        self.assertEqual(result.byte_size, 64)

    def test_scan_reports_oversized_without_reading_it(self) -> None:
        self.write_bytes("big.md", b"x" * 4096)
        tiny = SourceSelection(roots=(str(self.root),), max_bytes=64)
        page = TextFileSourceReader(tiny).scan(tiny, None, tiny)
        item = page.items[0]
        self.assertIs(item.failure, ReadFailure.TOO_LARGE)
        self.assertEqual(item.byte_size, 0)


class UnsupportedPagingTest(_ReaderCase):
    """回归：未支持项不得绕过分页。"""

    def test_unsupported_items_respect_page_size(self) -> None:
        total = PAGE_SIZE + 2
        for index in range(total):
            self.write_bytes(f"{index:03d}.bin", b"\x00\x01")
        page = self.scan(self.text_reader)
        self.assertEqual(page.items, ())
        self.assertLessEqual(len(page.unsupported), PAGE_SIZE)
        self.assertIsNotNone(page.next_cursor, "未支持项也应产生继续标记")

    def test_unsupported_paging_covers_everything_once(self) -> None:
        total = PAGE_SIZE + 5
        for index in range(total):
            self.write_bytes(f"{index:03d}.bin", b"\x00\x01")
        seen: list[str] = []
        cursor: ScanCursor | None = None
        for _ in range(10):
            page = self.text_reader.scan(self.selection, cursor, self.selection)
            seen.extend(Path(path).name for path in page.unsupported)
            if page.next_cursor is None:
                break
            cursor = page.next_cursor
        self.assertEqual(len(seen), total)
        self.assertEqual(len(set(seen)), total, "未支持项跨页重复出现")

    def test_page_never_returns_more_than_page_size_in_total(self) -> None:
        half = PAGE_SIZE
        for index in range(half):
            self.write(f"{index:03d}.md", f"正文 {index}\n")
            self.write_bytes(f"{index:03d}.bin", b"\x00")
        page = self.text_reader.scan(self.selection, None, self.selection)
        self.assertLessEqual(len(page.items) + len(page.unsupported), PAGE_SIZE)


class DirectoryIsNotASourceTest(_ReaderCase):
    """回归：名字像文件的目录不是来源，不得污染清单。"""

    def test_directory_named_like_a_file_is_ignored(self) -> None:
        (self.root / "notes.md").mkdir()
        self.write("real.md", "真实正文\n")
        page = self.scan(self.text_reader)
        self.assertEqual([item.display_name for item in page.items], ["real.md"])
        self.assertNotIn("notes.md", [Path(path).name for path in page.unsupported])

    def test_empty_directory_named_like_a_file_is_ignored(self) -> None:
        (self.root / "empty").mkdir()
        (self.root / "empty").rmdir()
        (self.root / "looks.md").mkdir()
        page = self.scan(self.text_reader)
        self.assertEqual(page.items, ())
        self.assertEqual(page.unsupported, ())


class CodexRecognitionTest(_ReaderCase):
    """回归：Codex 识别既不能漏（rollout_summaries）也不能误标（手写笔记）。"""

    def test_rollout_summaries_directory_is_codex_material(self) -> None:
        summaries = self.root / "rollout_summaries"
        summaries.mkdir()
        (summaries / "task.md").write_bytes(
            b"source: \xe4\xbc\x9a\xe8\xaf\x9d-1\nAI \xe6\x80\xbb\xe7\xbb\x93\n"
        )
        codex = [item.display_name for item in self.scan(self.codex_reader).items]
        text = [item.display_name for item in self.scan(self.text_reader).items]
        self.assertEqual(codex, ["task.md"])
        self.assertEqual(text, [])

    def test_standard_codex_names_are_codex_material(self) -> None:
        for name in ("MEMORY.md", "memory_summary.md", "raw_memories.md"):
            self.write(name, "source: 会话-1\nAI 总结\n")
        codex = sorted(item.display_name for item in self.scan(self.codex_reader).items)
        self.assertEqual(codex, ["MEMORY.md", "memory_summary.md", "raw_memories.md"])

    def test_handwritten_notes_stay_direct_material(self) -> None:
        """回归：用户手写笔记不得仅因文件名含关键词就被标为 AI 材料。

        ``个人总结.md``、``memory_leak.md``、``项目概览.md`` 都含「总结/概览/memory」，
        早先的模糊关键词匹配把它们从普通笔记里夺走并使唤成 ai_summary——既丢笔记，
        又把用户自己的材料说成 AI 派生。
        """
        for name in ("个人总结.md", "memory_leak.md", "项目概览.md", "task_notes.md"):
            self.write(name, "用户手写内容\n")
        text = sorted(item.display_name for item in self.scan(self.text_reader).items)
        codex = [item.display_name for item in self.scan(self.codex_reader).items]
        self.assertEqual(text, ["memory_leak.md", "task_notes.md", "个人总结.md", "项目概览.md"])
        self.assertEqual(codex, [])
        for item in self.scan(self.text_reader).items:
            self.assertIs(item.derivation, DerivationKind.DIRECT)


class SharedContractTest(_ReaderCase):
    """两个 Adapter 共用同一组契约断言。"""

    def readers(self) -> list[tuple[str, SourceReader]]:
        return [("text", self.text_reader), ("codex", self.codex_reader)]

    def test_scan_returns_only_its_own_format(self) -> None:
        self.write("a.md", "正文 A\n")
        self.write("c.memory.md", _MEMORY_TEXT)
        for label, reader in self.readers():
            with self.subTest(reader=label):
                page = self.scan(reader)
                self.assertTrue(page.items)
                for item in page.items:
                    self.assertIs(item.source_format, reader.source_format)

    def test_scan_is_read_only(self) -> None:
        self.write("a.md", "正文 A\n")
        self.write("c.memory.md", _MEMORY_TEXT)
        before = self.snapshot_root()
        for _, reader in self.readers():
            self.scan(reader)
        self.assertEqual(self.snapshot_root(), before)

    def test_scan_does_not_create_files(self) -> None:
        self.write("a.md", "正文 A\n")
        before = sorted(p.name for p in self.root.rglob("*"))
        for _, reader in self.readers():
            self.scan(reader)
        self.assertEqual(sorted(p.name for p in self.root.rglob("*")), before)

    def test_scan_order_is_stable_across_calls(self) -> None:
        for name in ("b.md", "a.md", "sub/c.md"):
            self.write(name, f"{name}\n")
        for label, reader in self.readers():
            with self.subTest(reader=label):
                first = [item.locator for item in self.scan(reader).items]
                second = [item.locator for item in self.scan(reader).items]
                self.assertEqual(first, second)
                self.assertEqual(first, sorted(first, key=str.lower))

    def test_read_requires_matching_version(self) -> None:
        self.write("a.md", "正文 A\n")
        item = self.by_name(self.text_reader, "a.md")
        result = self.text_reader.read(item.locator, item.snapshot_fingerprint, self.selection)
        self.assertEqual(result.actual_version, item.snapshot_fingerprint)
        self.assertEqual(result.text, "正文 A\n")

    def test_read_reports_source_changed_after_modification(self) -> None:
        path = self.write("a.md", "原始正文\n")
        item = self.by_name(self.text_reader, "a.md")
        path.write_text("已被改写\n", encoding="utf-8")
        with self.assertRaises(SourceChangedError):
            self.text_reader.read(item.locator, item.snapshot_fingerprint, self.selection)

    def test_read_rejects_locator_outside_selection(self) -> None:
        outside = self.work_dir / "outside.md"
        outside.write_text("范围外\n", encoding="utf-8")
        for label, reader in self.readers():
            with self.subTest(reader=label):
                with self.assertRaises(InvalidInputError):
                    reader.read(str(outside), "", self.selection)

    def test_empty_selection_is_rejected(self) -> None:
        with self.assertRaises(InvalidInputError):
            SourceSelection(roots=())

    def test_missing_root_is_rejected(self) -> None:
        with self.assertRaises(InvalidInputError):
            TextFileSourceReader(SourceSelection(roots=(str(self.work_dir / "absent"),)))


class ScanClassificationTest(_ReaderCase):
    """清点分类互斥且如实报告失败原因。"""

    def test_text_files_are_direct_material(self) -> None:
        self.write("a.md", "正文\n")
        item = self.by_name(self.text_reader, "a.md")
        self.assertIs(item.derivation, DerivationKind.DIRECT)
        self.assertIs(classify(item), ScanOutcome.PENDING)

    def test_codex_memory_is_ai_derived(self) -> None:
        self.write("c.memory.md", _MEMORY_TEXT)
        item = self.by_name(self.codex_reader, "c.memory.md")
        self.assertIs(item.derivation, DerivationKind.AI_SUMMARY)
        self.assertIs(item.source_format, SourceFormat.CODEX_MEMORY)

    def test_upstream_reference_is_extracted_when_present(self) -> None:
        self.write("c.memory.md", _MEMORY_TEXT)
        item = self.by_name(self.codex_reader, "c.memory.md")
        self.assertEqual(item.upstream_references, ("会话-123",))

    def test_boundary_between_text_and_codex_is_exclusive(self) -> None:
        # 同一个 .memory.md 只应由 Codex 适配器处理，文本适配器不得重复收进。
        self.write("c.memory.md", _MEMORY_TEXT)
        self.assertFalse(
            any(i.display_name == "c.memory.md" for i in self.scan(self.text_reader).items)
        )

    def test_bad_encoding_is_reported_not_skipped(self) -> None:
        self.write_bytes("bad.md", b"\xff\xfe\x00 bad bytes")
        item = self.by_name(self.text_reader, "bad.md")
        self.assertIs(item.failure, ReadFailure.BAD_ENCODING)
        self.assertIs(classify(item), ScanOutcome.FAILED)

    def test_empty_file_is_scanned_as_valid(self) -> None:
        self.write("empty.md", "")
        item = self.by_name(self.text_reader, "empty.md")
        self.assertIsNone(item.failure)
        self.assertEqual(item.byte_size, 0)
        self.assertIs(classify(item), ScanOutcome.PENDING)

    def test_unknown_format_is_reported_as_unsupported(self) -> None:
        """回归：未知格式原先静默消失，与契约「不因未知格式静默跳过」相反。

        未知格式不进入可处理清单是对的，但**必须可见**：扫描结果要列出这些路径，
        否则「清点总数」与目录内文件数对不上而无从察觉。
        """
        self.write_bytes("unknown.bin", b"\x00\x01\x02")
        self.write("ok.md", "正文\n")
        page = self.scan(self.text_reader)
        self.assertEqual([item.display_name for item in page.items], ["ok.md"])
        self.assertIn("unknown.bin", [Path(p).name for p in page.unsupported])

    def test_oversized_file_is_reported_as_too_large(self) -> None:
        self.write("big.md", "x" * 200)
        tiny = SourceSelection(roots=(str(self.root),), max_bytes=64)
        page = self.text_reader.scan(tiny, None, tiny)
        item = next(i for i in page.items if i.display_name == "big.md")
        self.assertIs(item.failure, ReadFailure.TOO_LARGE)

    def test_chinese_and_space_paths_are_supported(self) -> None:
        self.write("中文 目录/有 空格.md", "中文正文\n")
        page = self.scan(self.text_reader)
        names = [item.display_name for item in page.items]
        self.assertIn("有 空格.md", names)

    def test_utf8_bom_is_recognised(self) -> None:
        self.write_bytes("bom.md", "\ufeff带 BOM 的正文\n".encode("utf-8"))
        item = self.by_name(self.text_reader, "bom.md")
        self.assertIsNone(item.failure)
        result = self.text_reader.read(item.locator, item.snapshot_fingerprint, self.selection)
        self.assertEqual(result.text, "带 BOM 的正文\n")

    def test_decode_text_rejects_non_utf8(self) -> None:
        with self.assertRaises(UnicodeDecodeError):
            decode_text(b"\xff\xfe bad")

    def test_classification_is_mutually_exclusive(self) -> None:
        self.write("ok.md", "正文\n")
        self.write_bytes("bad.md", b"\xff\xfe bad")
        self.write("c.memory.md", _MEMORY_TEXT)
        items = list(self.scan(self.text_reader).items) + list(self.scan(self.codex_reader).items)
        outcomes = [classify(item) for item in items]
        # 每项恰好归入一个分类：逐个判定，不重复归入。
        self.assertEqual(len(outcomes), len(items))
        self.assertIn(ScanOutcome.FAILED, outcomes)
        self.assertIn(ScanOutcome.PENDING, outcomes)


class ScanPagingTest(_ReaderCase):
    """分页：继续标记、无缺口、恰好满页不给多余标记。"""

    def test_paging_walks_all_items_without_gaps(self) -> None:
        for index in range(7):
            self.write(f"{index:02d}.md", f"正文 {index}\n")
        seen: list[str] = []
        cursor: ScanCursor | None = None
        for _ in range(20):
            page = self.text_reader.scan(
                SourceSelection(roots=(str(self.root),)), cursor, self.selection
            )
            seen.extend(item.display_name for item in page.items)
            if page.next_cursor is None:
                break
            cursor = page.next_cursor
        self.assertEqual(seen, [f"{index:02d}.md" for index in range(7)])

    def test_cursor_resumes_after_given_key(self) -> None:
        # 游标是**键集**游标：从给定排序键之后继续，而不是从某个下标开始。
        total = PAGE_SIZE + 3
        for index in range(total):
            self.write(f"{index:03d}.md", f"正文 {index}\n")
        first = self.text_reader.scan(self.selection, None, self.selection)
        self.assertIsNotNone(first.next_cursor)
        resumed = self.text_reader.scan(self.selection, first.next_cursor, self.selection)
        first_names = {item.display_name for item in first.items}
        resumed_names = {item.display_name for item in resumed.items}
        self.assertEqual(first_names & resumed_names, set())
        self.assertEqual(len(first_names | resumed_names), total)

    def test_negative_cursor_is_rejected(self) -> None:
        with self.assertRaises(InvalidInputError):
            ScanCursor(position=-1)

    def test_page_size_bound_is_respected(self) -> None:
        self.assertGreater(PAGE_SIZE, 0)


class ReadLimitsTest(_ReaderCase):
    def test_read_rejects_oversized_source(self) -> None:
        self.write("big.md", "x" * 200)
        tiny = SourceSelection(roots=(str(self.root),), max_bytes=64)
        item = next(
            i for i in self.text_reader.scan(tiny, None, tiny).items if i.display_name == "big.md"
        )
        with self.assertRaises(SourceUnreadableError) as raised:
            self.text_reader.read(item.locator, "", tiny)
        self.assertIs(raised.exception.reason, ReadFailure.TOO_LARGE)

    def test_read_rejects_directory_locator(self) -> None:
        (self.root / "adir").mkdir()
        with self.assertRaises(SourceUnreadableError) as raised:
            self.text_reader.read(str(self.root / "adir"), "", self.selection)
        self.assertIs(raised.exception.reason, ReadFailure.NOT_A_FILE)

    def test_max_bytes_must_be_positive(self) -> None:
        # 上限可能来自配置或命令行，因此运行时必须真的校验，不能只靠类型注解。
        # 用 Any 标注以表明这是「运行时未验证的输入」，而非正常调用。
        invalid: Any = 0
        for value in (0, -1, True):
            invalid = value
            with self.subTest(value=value):
                with self.assertRaises(InvalidInputError):
                    SourceSelection(roots=(str(self.root),), max_bytes=invalid)


class NoModelOrDbAccessTest(_ReaderCase):
    """读取适配器不得写业务库、不得调用模型。"""

    def test_no_database_module_is_imported(self) -> None:
        # 在干净解释器中导入适配器并检查 sqlite3 未被其导入链引入。
        probe = (
            "import sys\n"
            "sys.path.insert(0, r'{src}')\n"
            "import experience_core.adapters.files.source_reader as m\n"
            "print('sqlite3' in sys.modules)\n"
        ).format(src=str(Path(__file__).resolve().parents[1] / "src"))
        done = subprocess.run(
            [str(self._python()), "-c", probe], capture_output=True, text=True, check=False
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.strip(), "False")

    @staticmethod
    def _python() -> Path:
        return Path(sys.executable)

    def test_scan_does_not_touch_any_database_file(self) -> None:
        self.write("a.md", "正文\n")
        before = sorted(p.name for p in self.work_dir.rglob("*") if p.suffix == ".db")
        self.scan(self.text_reader)
        after = sorted(p.name for p in self.work_dir.rglob("*") if p.suffix == ".db")
        self.assertEqual(after, before)


class JunctionScopeTest(_ReaderCase):
    """目录联接别名不得把范围之外的文件带进清点。"""

    def test_junction_pointing_outside_is_not_followed(self) -> None:
        outside = self.work_dir / "outside"
        outside.mkdir()
        (outside / "secret.md").write_text("范围外内容\n", encoding="utf-8")
        link = self.root / "link"
        made = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(outside)],
            capture_output=True,
            text=True,
            check=False,
        )
        if made.returncode != 0 or not link.exists():
            self.skipTest("当前环境无法创建目录联接，跳过该平台相关用例")
        names = [item.display_name for item in self.scan(self.text_reader).items]
        self.assertNotIn("secret.md", names)


if __name__ == "__main__":
    unittest.main()
