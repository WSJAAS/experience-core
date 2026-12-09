"""聚合文件条目身份的测试。

覆盖 [来源契约](../../docs/EXTENSION_CONTRACTS.md) §3 的核心要求：

> 聚合文件变化可能改变片段位置。S1-02 必须区分文件快照版本与可追溯条目身份，
> 身份不确定时显式留待裁定，**不能用全文哈希直接生成新的独立经历**。

以及验收 [V01](../../docs/ACCEPTANCE_v0.3.md)、[V02](../../docs/ACCEPTANCE_v0.3.md)
的条目级片段。全部为合成数据。
"""

from __future__ import annotations

import unittest

from experience_core.domain.entries import (
    AggregateDiff,
    EntryBasis,
    EntrySnapshot,
    diff_entries,
    split_entries,
)
from experience_core.domain.identity import IdentityDecision
from experience_core.errors import InvalidInputError

_TWO_ENTRIES = """## 第一条
内容 A

## 第二条
内容 B
"""


class SplitEntriesTest(unittest.TestCase):
    def test_headings_become_entries(self) -> None:
        entries = split_entries(_TWO_ENTRIES)
        self.assertEqual([entry.title for entry in entries], ["第一条", "第二条"])

    def test_offsets_point_at_each_entry(self) -> None:
        entries = split_entries(_TWO_ENTRIES)
        for entry in entries:
            self.assertEqual(_TWO_ENTRIES[entry.char_offset : entry.char_offset + 2], "##")

    def test_entries_cover_the_whole_document(self) -> None:
        entries = split_entries(_TWO_ENTRIES)
        self.assertEqual(entries[0].char_offset, 0)
        total = sum(entry.byte_size for entry in entries)
        self.assertEqual(total, len(_TWO_ENTRIES.encode("utf-8")))

    def test_text_without_headings_is_one_entry(self) -> None:
        entries = split_entries("没有标题的正文\n")
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].title, "(no heading)")

    def test_declared_entry_id_is_used_as_key(self) -> None:
        text = "## 第一条\nentry-id: exp-42\n内容 A\n"
        entries = split_entries(text)
        self.assertEqual(entries[0].entry_key, "exp-42")
        self.assertIs(entries[0].basis, EntryBasis.DECLARED_ID)

    def test_content_fingerprint_is_the_default_key(self) -> None:
        entries = split_entries(_TWO_ENTRIES)
        for entry in entries:
            self.assertIs(entry.basis, EntryBasis.CONTENT)
            self.assertEqual(entry.entry_key, entry.content_fingerprint)

    def test_non_string_input_is_rejected(self) -> None:
        with self.assertRaises(InvalidInputError):
            split_entries(None)  # type: ignore[arg-type]


class ReorderTest(unittest.TestCase):
    """重排不得改变条目身份；这是「不能用全文哈希生成新经历」的核心检验。"""

    def test_swapping_entries_keeps_identity(self) -> None:
        previous = split_entries(_TWO_ENTRIES)
        reordered_text = """## 第二条
内容 B

## 第一条
内容 A
"""
        current = split_entries(reordered_text)
        diff = diff_entries(previous, current)
        # 两条都不是新增：它们的正文没变，只是位置换了。
        self.assertEqual(diff.added, ())
        self.assertEqual(len(diff.moved), 2)
        # 身份保持的条目数把「位置变了但身份没变」也算进去。
        self.assertEqual(diff.unchanged_count, 2)

    def test_reorder_does_not_create_new_experiences(self) -> None:
        previous = split_entries(_TWO_ENTRIES)
        current = split_entries("## 第二条\n内容 B\n\n## 第一条\n内容 A\n")
        diff = diff_entries(previous, current)
        decisions = {mapping.decision for mapping in diff.moved}
        self.assertEqual(decisions, {IdentityDecision.LINK_EXISTING})

    def test_offset_records_the_new_position(self) -> None:
        previous = split_entries(_TWO_ENTRIES)
        current = split_entries("## 第二条\n内容 B\n\n## 第一条\n内容 A\n")
        diff = diff_entries(previous, current)
        moved = next(m for m in diff.moved if m.title == "第二条")
        self.assertNotEqual(moved.char_offset, moved.previous_offset)


class LocalChangeTest(unittest.TestCase):
    """聚合文件局部变化只应影响被改动的条目。"""

    def test_editing_one_entry_keeps_the_other_identity(self) -> None:
        previous = split_entries(_TWO_ENTRIES)
        current = split_entries("## 第一条\n内容 A 改了\n\n## 第二条\n内容 B\n")
        diff = diff_entries(previous, current)
        # 未改动的条目身份必须保持。它可能因前一条变长而顺移，因此归入 moved 而非
        # stable——但这**不是新条目**，这正是「文件快照变了≠条目身份变了」。
        kept = [m.title for m in diff.stable] + [m.title for m in diff.moved]
        self.assertEqual(kept, ["第二条"])
        # 被编辑的那条**不得**判为新经历：内容指纹变了只说明它被改过，不能说明
        # 它是另一次经历。同标题的旧条目在场，身份因此不确定，按契约转待审。
        self.assertEqual([m.title for m in diff.added], [])
        self.assertEqual([m.title for m in diff.awaiting], ["第一条"])
        self.assertIs(diff.awaiting[0].decision, IdentityDecision.NEEDS_REVIEW)
        self.assertTrue(diff.awaiting[0].review_reason)

    def test_editing_the_only_entry_goes_to_review_not_new_experience(self) -> None:
        """评审 P1 的回归：无显式 ID 时改正文，同标题旧条目在场 -> 待审。"""
        previous = split_entries("## 环境\n项目使用 Python 3.11 运行。\n")
        current = split_entries("## 环境\n项目使用 Python 3.12 运行。\n")
        diff = diff_entries(previous, current)
        self.assertEqual(diff.added, ())
        self.assertEqual(len(diff.awaiting), 1)
        self.assertIs(diff.awaiting[0].decision, IdentityDecision.NEEDS_REVIEW)
        reason = diff.awaiting[0].review_reason or ""
        self.assertIn("same title", reason)

    def test_title_only_rename_goes_to_review_not_new_experience(self) -> None:
        """评审 P1 回归：**只改标题、正文不变**时不得判为新经历。

        身份键与内容指纹都把标题行算在内，所以改标题会让两者同时失效，看上去与
        「新增一条」完全一样。去掉标题的正文指纹是唯一能分辨它的结构证据。
        """
        previous = split_entries("## 环境\n采用 Python 3.12\n")
        current = split_entries("## 运行环境\n采用 Python 3.12\n")
        diff = diff_entries(previous, current)
        self.assertEqual(diff.added, (), "只改标题不得判为新经历")
        self.assertEqual(diff.stable, ())
        self.assertEqual(len(diff.awaiting), 1)
        self.assertIs(diff.awaiting[0].decision, IdentityDecision.NEEDS_REVIEW)
        self.assertEqual(diff.awaiting[0].title, "运行环境")
        self.assertIn("title changed", diff.awaiting[0].review_reason or "")
        # 只有一个候选时应给出旧偏移，便于回原文核对。
        self.assertEqual(diff.awaiting[0].previous_offset, 0)

    def test_title_rename_with_declared_id_still_links(self) -> None:
        """有显式 ID 时改名不是歧义：身份键就是那个 ID，应当照常关联。"""
        previous = split_entries("## 环境\nentry-id: exp-1\n采用 Python 3.12\n")
        current = split_entries("## 运行环境\nentry-id: exp-1\n采用 Python 3.12\n")
        diff = diff_entries(previous, current)
        self.assertEqual(diff.awaiting, ())
        self.assertEqual(diff.added, ())
        self.assertEqual(diff.unchanged_count, 1)

    def test_genuinely_new_entry_is_still_new_experience(self) -> None:
        """反向检验：新的标题、新的正文，两条线索都不命中，必须仍是新经历。

        这条防止「一律转待审」把新增条目也吞掉——那会让待审队列失去意义。
        """
        previous = split_entries("## 环境\n采用 Python 3.12\n")
        current = split_entries("## 环境\n采用 Python 3.12\n\n## 部署\n使用 Docker 发布\n")
        diff = diff_entries(previous, current)
        self.assertEqual([m.title for m in diff.added], ["部署"])
        self.assertIs(diff.added[0].decision, IdentityDecision.NEW_EXPERIENCE)
        self.assertEqual(diff.awaiting, ())

    def test_same_body_different_title_in_two_new_entries_is_ambiguous(self) -> None:
        """正文相同的两条同批出现时无法归属，两处都待审而非任选。"""
        previous = split_entries("## 甲\n共同正文\n")
        current = split_entries("## 乙\n共同正文\n\n## 丙\n共同正文\n")
        diff = diff_entries(previous, current)
        self.assertEqual(diff.added, ())
        self.assertEqual(len(diff.awaiting), 2)
        for mapping in diff.awaiting:
            self.assertIs(mapping.decision, IdentityDecision.NEEDS_REVIEW)
            # 两个候选无法区分，因此不给偏移（给哪一个都是猜）。
            self.assertIsNone(mapping.previous_offset)

    def test_one_new_entry_is_added_without_touching_others(self) -> None:
        previous = split_entries(_TWO_ENTRIES)
        current = split_entries(_TWO_ENTRIES + "\n## 第三条\n内容 C\n")
        diff = diff_entries(previous, current)
        self.assertEqual([m.title for m in diff.added], ["第三条"])
        self.assertEqual(diff.unchanged_count, 2)

    def test_wholesale_rewrite_does_not_reuse_identity(self) -> None:
        previous = split_entries("## 旧\n原来的内容\n")
        current = split_entries("## 新\n完全不同的内容\n")
        diff = diff_entries(previous, current)
        self.assertEqual(diff.unchanged_count, 0)
        self.assertEqual(len(diff.added), 1)

    def test_no_change_yields_all_stable(self) -> None:
        entries = split_entries(_TWO_ENTRIES)
        diff = diff_entries(entries, split_entries(_TWO_ENTRIES))
        self.assertEqual(diff.unchanged_count, 2)
        self.assertEqual(diff.added, ())
        self.assertEqual(diff.moved, ())

    def test_deleting_an_entry_is_not_reported_as_stable(self) -> None:
        previous = split_entries(_TWO_ENTRIES)
        current = split_entries("## 第一条\n内容 A\n")
        diff = diff_entries(previous, current)
        self.assertEqual(diff.unchanged_count, 1)
        self.assertEqual(diff.added, ())


class AmbiguousIdentityTest(unittest.TestCase):
    """条目身份本身不可靠时必须留待裁定，而不是任选一个。"""

    def test_duplicate_entry_keys_need_review(self) -> None:
        # 需要有**完全相同的条目**（含标题）才会让身份键重复——此时无法区分哪条对应
        # 哪条。标题也参与指纹，所以这里用两个一模一样的标题。
        duplicated = "## 同名\n同样的内容\n\n## 同名\n同样的内容\n"
        previous = split_entries(duplicated)
        self.assertEqual(len(previous), 2)
        self.assertEqual(previous[0].entry_key, previous[1].entry_key, "前置条件：键应重复")
        current = split_entries(duplicated + "\n## 丙\n新增\n")
        diff = diff_entries(previous, current)
        self.assertEqual(diff.stable, ())
        self.assertEqual(diff.added, ())
        self.assertTrue(diff.awaiting)
        for mapping in diff.awaiting:
            self.assertIs(mapping.decision, IdentityDecision.NEEDS_REVIEW)
            self.assertIn("ambiguous", mapping.review_reason or "")

    def test_same_body_with_different_titles_is_not_ambiguous(self) -> None:
        # 标题属于条目自身，因此正文相同但标题不同时身份仍可区分。
        duplicated = "## 甲\n同样的内容\n\n## 乙\n同样的内容\n"
        previous = split_entries(duplicated)
        self.assertNotEqual(previous[0].entry_key, previous[1].entry_key)
        current = split_entries(duplicated + "\n## 丙\n新增\n")
        diff = diff_entries(previous, current)
        self.assertEqual(diff.awaiting, ())
        self.assertEqual(diff.unchanged_count, 2)

    def test_distinct_declared_ids_resolve_identical_entries(self) -> None:
        # 完全相同的条目若各自声明了标识，歧义即被消除。
        text = "## 同名\nentry-id: a\n同样的内容\n\n## 同名\nentry-id: b\n同样的内容\n"
        previous = split_entries(text)
        self.assertNotEqual(previous[0].entry_key, previous[1].entry_key)
        current = split_entries(text + "\n## 丙\nentry-id: c\n新增\n")
        diff = diff_entries(previous, current)
        self.assertEqual(diff.awaiting, ())
        self.assertEqual(diff.unchanged_count, 2)
        self.assertEqual(len(diff.added), 1)

    def test_duplicate_keys_in_current_version_need_review(self) -> None:
        """评审 P1 回归：旧版一条，新版复制成两条 -> 必须待审，不得静默关联同一身份。

        早先只校验旧版本的重复键，于是「复制一条」会让两条都 LINK_EXISTING 且
        previous_offset 指向同一个旧偏移，awaiting 为空——等于把一次可疑复制
        静默当成两条都合法。
        """
        previous = split_entries("## 同名\nentry-id: a\n同样的内容\n")
        current = split_entries(
            "## 同名\nentry-id: a\n同样的内容\n\n## 同名\nentry-id: a\n同样的内容\n"
        )
        self.assertEqual(len(previous), 1)
        self.assertEqual(len(current), 2)
        self.assertEqual(current[0].entry_key, current[1].entry_key, "前置条件：键应重复")

        diff = diff_entries(previous, current)
        self.assertEqual(diff.stable, ())
        self.assertEqual(diff.moved, ())
        self.assertEqual(diff.added, ())
        self.assertEqual(len(diff.awaiting), 2)
        for mapping in diff.awaiting:
            self.assertIs(mapping.decision, IdentityDecision.NEEDS_REVIEW)
            self.assertIn("current version", mapping.review_reason or "")

    def test_duplicate_keys_in_both_versions_are_reported(self) -> None:
        """两侧都有重复键时，原因应同时点出两个版本，便于定位。"""
        duplicated = "## 同名\n同样的内容\n\n## 同名\n同样的内容\n"
        diff = diff_entries(split_entries(duplicated), split_entries(duplicated))
        self.assertEqual(len(diff.awaiting), 2)
        reason = diff.awaiting[0].review_reason or ""
        self.assertIn("previous version", reason)
        self.assertIn("current version", reason)


class PreambleTest(unittest.TestCase):
    """评审 P2：首个标题之前的内容必须被某个条目覆盖。"""

    def test_preamble_bytes_are_covered(self) -> None:
        document = "# 项目背景与重要说明\n这段是前言。\n\n## 小节\n后段内容\n"
        entries = split_entries(document)
        covered = sum(entry.byte_size for entry in entries)
        self.assertEqual(
            covered,
            len(document.encode("utf-8")),
            "条目未覆盖全文，前言被漏掉",
        )

    def test_preamble_becomes_its_own_entry_at_offset_zero(self) -> None:
        document = "项目背景与重要说明。\n\n## 小节\n后段内容\n"
        entries = split_entries(document)
        self.assertEqual(entries[0].char_offset, 0)
        self.assertEqual(entries[0].title, "(前言)")
        self.assertIn("项目背景", document[entries[0].char_offset : entries[0].char_offset + 40])

    def test_no_preamble_means_no_extra_entry(self) -> None:
        """文档以标题开头时不得凭空多出一条空前言。"""
        entries = split_entries("## 第一条\n内容 A\n")
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].title, "第一条")

    def test_leading_whitespace_only_is_not_a_preamble(self) -> None:
        entries = split_entries("\n\n## 第一条\n内容 A\n")
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].title, "第一条")

    def test_preamble_identity_survives_edit_of_later_entry(self) -> None:
        """前言的身份键不随后续条目的增删改而变。"""
        before = split_entries("前言内容。\n\n## 第一条\n内容 A\n")
        after = split_entries("前言内容。\n\n## 第一条\n内容 A 改了\n\n## 第二条\n内容 B\n")
        preamble_before = next(e for e in before if e.title == "(前言)")
        preamble_after = next(e for e in after if e.title == "(前言)")
        self.assertEqual(preamble_before.entry_key, preamble_after.entry_key)


class EntrySnapshotValidationTest(unittest.TestCase):
    @staticmethod
    def _snapshot(
        *,
        entry_key: str = "k",
        title: str = "t",
        content_fingerprint: str = "f",
        body_fingerprint: str = "b",
        char_offset: int = 0,
        byte_size: int = 0,
        basis: EntryBasis = EntryBasis.CONTENT,
    ) -> EntrySnapshot:
        return EntrySnapshot(
            entry_key=entry_key,
            title=title,
            content_fingerprint=content_fingerprint,
            body_fingerprint=body_fingerprint,
            char_offset=char_offset,
            byte_size=byte_size,
            basis=basis,
        )

    def test_blank_key_is_rejected(self) -> None:
        with self.assertRaises(InvalidInputError):
            self._snapshot(entry_key=" ")

    def test_blank_title_is_rejected(self) -> None:
        with self.assertRaises(InvalidInputError):
            self._snapshot(title="")

    def test_negative_offset_is_rejected(self) -> None:
        with self.assertRaises(InvalidInputError):
            self._snapshot(char_offset=-1)

    def test_needs_review_mapping_requires_reason(self) -> None:
        from experience_core.domain.entries import EntryMapping

        with self.assertRaises(InvalidInputError):
            EntryMapping(
                decision=IdentityDecision.NEEDS_REVIEW,
                entry_key="k",
                title="t",
                char_offset=0,
                review_reason=None,
            )

    def test_diff_totals_are_consistent(self) -> None:
        previous = split_entries(_TWO_ENTRIES)
        current = split_entries(_TWO_ENTRIES + "\n## 第三条\n内容 C\n")
        diff: AggregateDiff = diff_entries(previous, current)
        self.assertEqual(diff.total_entries, 3)


if __name__ == "__main__":
    unittest.main()
