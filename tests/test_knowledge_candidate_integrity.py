"""完整候选校验回归：声明必须覆盖真实变化，重复关键词不代表约束仍在。"""

from __future__ import annotations

import unittest

from experience_core.domain.candidates import CandidateChange, assemble_candidate
from experience_core.domain.storage import CandidateChangeKind
from experience_core.errors import InvalidInputError


class CandidateIntegrityTest(unittest.TestCase):
    def test_unreported_removal_inside_changed_sentence_is_rejected(self) -> None:
        base = (
            "通勤单程 30 分钟，适用范围为晴天，不要雨天骑车。\n"
            "备份间隔 30 分钟，不要删除历史记录，适用范围为 Windows。\n"
        )
        candidate = "通勤单程 45 分钟。\n备份间隔 30 分钟，不要删除历史记录，适用范围为 Windows。\n"
        # 仅声明耗时变化，不能同时删除适用天气和骑车限制。另一句里的重复词无关。
        with self.assertRaises(InvalidInputError):
            assemble_candidate(
                base_revision=1,
                base_body=base,
                candidate_body=candidate,
                changes=(
                    CandidateChange(
                        kind=CandidateChangeKind.MODIFIED,
                        anchor="30 分钟",
                        replacement="45 分钟",
                        basis="仅更正单程耗时",
                    ),
                ),
            )

    def test_explicit_full_sentence_change_records_affected_constraint_context(self) -> None:
        old_sentence = "通勤单程 30 分钟，适用范围为晴天，不要雨天骑车。"
        retained_sentence = "备份间隔 30 分钟，不要删除历史记录，适用范围为 Windows。"
        new_sentence = "通勤单程 45 分钟。"
        assembly = assemble_candidate(
            base_revision=1,
            base_body=old_sentence + "\n" + retained_sentence,
            candidate_body=new_sentence + "\n" + retained_sentence,
            changes=(
                CandidateChange(
                    kind=CandidateChangeKind.MODIFIED,
                    anchor=old_sentence,
                    replacement=new_sentence,
                    basis="用户明确更正耗时并撤销天气和骑车限制",
                ),
            ),
        )
        self.assertEqual({item.context for item in assembly.changed}, {old_sentence})
        self.assertEqual({item.context for item in assembly.preserved}, {retained_sentence})
        self.assertEqual({item.text for item in assembly.changed}, {"30 分钟", "适用范围", "不要"})
        self.assertEqual(assembly.changed[0].to_json()["context"], old_sentence)

    def test_added_sentence_may_appear_between_unchanged_sentences(self) -> None:
        assembly = assemble_candidate(
            base_revision=1,
            base_body="必须保留原始记录。\n不要删除历史版本。",
            candidate_body="必须保留原始记录。\n新增本周安排。\n不要删除历史版本。",
            changes=(
                CandidateChange(
                    kind=CandidateChangeKind.ADDED,
                    anchor="",
                    replacement="新增本周安排。",
                    basis="合成用户决定",
                ),
            ),
        )
        self.assertEqual(assembly.changed, ())
        self.assertEqual(len(assembly.preserved), 2)

    def test_adjacent_repeated_sentence_removal_counts_one_occurrence(self) -> None:
        repeated = "不要删除历史记录。"
        assembly = assemble_candidate(
            base_revision=1,
            base_body=repeated + repeated + "另一项仍有效。",
            candidate_body=repeated + "另一项仍有效。",
            changes=(
                CandidateChange(
                    kind=CandidateChangeKind.REMOVED,
                    anchor=repeated,
                    replacement="",
                    basis="去掉一份重复记录",
                ),
            ),
        )
        self.assertEqual(len(assembly.preserved), 1)
        self.assertEqual(len(assembly.changed), 1)

    def test_one_removal_declaration_cannot_remove_both_repeated_sentences(self) -> None:
        repeated = "不要删除历史记录。"
        with self.assertRaises(InvalidInputError):
            assemble_candidate(
                base_revision=1,
                base_body=repeated + repeated + "另一项仍有效。",
                candidate_body="另一项仍有效。",
                changes=(
                    CandidateChange(
                        kind=CandidateChangeKind.REMOVED,
                        anchor=repeated,
                        replacement="",
                        basis="只声明去掉一份重复记录",
                    ),
                ),
            )

    def test_repeated_anchor_with_different_context_requires_more_context(self) -> None:
        with self.assertRaises(InvalidInputError):
            assemble_candidate(
                base_revision=1,
                base_body="旧记录。\n第一处说明。\n旧记录。\n第二处说明。",
                candidate_body="新记录。\n第一处说明。\n旧记录。\n第二处说明。",
                changes=(
                    CandidateChange(
                        kind=CandidateChangeKind.MODIFIED,
                        anchor="旧记录。",
                        replacement="新记录。",
                        basis="更正第一处",
                    ),
                ),
            )

    def test_full_context_disambiguates_repeated_anchor(self) -> None:
        assembly = assemble_candidate(
            base_revision=1,
            base_body="旧记录。\n第一处说明。\n旧记录。\n第二处说明。",
            candidate_body="新记录。\n第一处说明。\n旧记录。\n第二处说明。",
            changes=(
                CandidateChange(
                    kind=CandidateChangeKind.MODIFIED,
                    anchor="旧记录。\n第一处说明。",
                    replacement="新记录。\n第一处说明。",
                    basis="更正第一处，其说明仍有效",
                ),
            ),
        )
        self.assertEqual(
            assembly.to_json()["counts"],
            {
                "added": 0,
                "modified": 1,
                "removed": 0,
                "retained": 0,
            },
        )

    def test_partial_added_sentence_does_not_declare_whole_sentence(self) -> None:
        with self.assertRaises(InvalidInputError):
            assemble_candidate(
                base_revision=1,
                base_body="旧记录仍有效。",
                candidate_body="旧记录仍有效。新决定有两个条件。",
                changes=(
                    CandidateChange(
                        kind=CandidateChangeKind.ADDED,
                        anchor="",
                        replacement="新决定",
                        basis="仅声明主题词",
                    ),
                ),
            )

    def test_one_addition_declaration_cannot_account_for_two_new_occurrences(self) -> None:
        with self.assertRaises(InvalidInputError):
            assemble_candidate(
                base_revision=1,
                base_body="原记录仍有效。",
                candidate_body="原记录仍有效。新增记录。新增记录。",
                changes=(
                    CandidateChange(
                        kind=CandidateChangeKind.ADDED,
                        anchor="",
                        replacement="新增记录。",
                        basis="仅声明一次新增",
                    ),
                ),
            )

    def test_retained_new_content_cannot_stand_in_for_addition(self) -> None:
        with self.assertRaises(InvalidInputError):
            assemble_candidate(
                base_revision=1,
                base_body="原记录仍有效。",
                candidate_body="原记录仍有效。新增记录。",
                changes=(
                    CandidateChange(
                        kind=CandidateChangeKind.RETAINED,
                        anchor="新增记录。",
                        replacement="",
                        basis="把新增误写为保留",
                    ),
                ),
            )

    def test_reordering_requires_an_explicit_change(self) -> None:
        with self.assertRaises(InvalidInputError):
            assemble_candidate(
                base_revision=1,
                base_body="先检查。再删除。",
                candidate_body="再删除。先检查。",
                changes=(
                    CandidateChange(
                        kind=CandidateChangeKind.RETAINED,
                        anchor="先检查。",
                        replacement="",
                        basis="不能以保留声明掩盖重排",
                    ),
                ),
            )

    def test_reordering_can_be_declared_as_a_full_paragraph_modification(self) -> None:
        assembly = assemble_candidate(
            base_revision=1,
            base_body="先检查。再删除。",
            candidate_body="再删除。先检查。",
            changes=(
                CandidateChange(
                    kind=CandidateChangeKind.MODIFIED,
                    anchor="先检查。再删除。",
                    replacement="再删除。先检查。",
                    basis="合成用户明确改变执行顺序",
                ),
            ),
        )
        self.assertEqual(assembly.body, "再删除。先检查。")


if __name__ == "__main__":
    unittest.main()
