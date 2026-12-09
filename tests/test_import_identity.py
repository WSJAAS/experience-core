"""来源身份与敏感分流的测试。

覆盖 [V01](../../docs/ACCEPTANCE_v0.3.md) 的身份片段、[V02](../../docs/ACCEPTANCE_v0.3.md)
的派生关系，以及 [V04](../../docs/ACCEPTANCE_v0.3.md) 的敏感分流：

- 同源同版本重复导入复用身份；不同经历同文**保留**为不同经历。
- Codex 各层总结标为 AI 派生，未取得上游时保持未解析，不虚增独立证据。
- 疑似凭据分流受限，普通清单不返回受限正文，日志不复制正文。

全部为合成数据，不读取私人资料、不联网、不调用模型。
"""

from __future__ import annotations

import unittest
from typing import Any

from experience_core.application.imports import (
    KnownExperience,
    decide_identity,
)
from experience_core.domain.identity import (
    DeclaredIdentity,
    ExperienceRole,
    IdentityDecision,
    MarkerOrigin,
    MustKeepItem,
    SnapshotVersion,
    find_must_keep_items,
    role_for_derivation,
)
from experience_core.domain.screening import (
    DETECTION_LIMITS,
    ScreeningReason,
    screen_text,
)
from experience_core.errors import InvalidInputError

_FP_A = "a" * 64
_FP_B = "b" * 64


class _FakeLookup:
    """内存查找；只实现判定所需的只读查询。"""

    def __init__(
        self,
        *,
        identifiers: dict[str, str] | None = None,
        locators: dict[str, KnownExperience] | None = None,
        fingerprints: tuple[KnownExperience, ...] = (),
    ) -> None:
        self._identifiers = identifiers or {}
        self._locators = locators or {}
        self._fingerprints = fingerprints

    def by_declared_identifier(self, identifier: str) -> str | None:
        return self._identifiers.get(identifier)

    def by_locator(self, locator: str) -> KnownExperience | None:
        return self._locators.get(locator)

    def by_fingerprint(self, content_fingerprint: str) -> tuple[KnownExperience, ...]:
        return tuple(
            item for item in self._fingerprints if item.content_fingerprint == content_fingerprint
        )


def _snapshot(
    *, locator: str = "a.md", fingerprint: str = _FP_A, size: int = 10
) -> SnapshotVersion:
    return SnapshotVersion(locator=locator, content_fingerprint=fingerprint, byte_size=size)


class DeclaredIdentityTest(unittest.TestCase):
    def test_known_identifier_links_to_existing_experience(self) -> None:
        verdict = decide_identity(
            declared=DeclaredIdentity("会话-1"),
            snapshot=_snapshot(),
            lookup=_FakeLookup(identifiers={"会话-1": "exp-1"}),
            is_ai_derived=False,
        )
        self.assertIs(verdict.decision, IdentityDecision.LINK_EXISTING)
        self.assertEqual(verdict.experience_id, "exp-1")

    def test_unknown_identifier_creates_new_experience(self) -> None:
        verdict = decide_identity(
            declared=DeclaredIdentity("会话-9"),
            snapshot=_snapshot(),
            lookup=_FakeLookup(),
            is_ai_derived=False,
        )
        self.assertIs(verdict.decision, IdentityDecision.NEW_EXPERIENCE)
        self.assertIsNone(verdict.experience_id)

    def test_known_upstream_links_derived_material(self) -> None:
        upstream = KnownExperience("exp-2", _FP_B, "parent.md", 1)
        verdict = decide_identity(
            declared=DeclaredIdentity(None, ("parent.md",)),
            snapshot=_snapshot(locator="summary.memory.md"),
            lookup=_FakeLookup(locators={"parent.md": upstream}),
            is_ai_derived=True,
        )
        self.assertIs(verdict.decision, IdentityDecision.LINK_EXISTING)
        self.assertEqual(verdict.experience_id, "exp-2")
        self.assertIs(verdict.role, ExperienceRole.SUMMARY)

    def test_blank_identifier_is_rejected(self) -> None:
        with self.assertRaises(InvalidInputError):
            DeclaredIdentity("   ")


class SameSourceVersionTest(unittest.TestCase):
    """同源同版本重复导入必须复用身份，而不是新建经历。"""

    def test_same_locator_and_content_reuses_experience(self) -> None:
        existing = KnownExperience("exp-1", _FP_A, "a.md", 1)
        verdict = decide_identity(
            declared=DeclaredIdentity(None),
            snapshot=_snapshot(),
            lookup=_FakeLookup(locators={"a.md": existing}),
            is_ai_derived=False,
        )
        self.assertIs(verdict.decision, IdentityDecision.LINK_EXISTING)
        self.assertEqual(verdict.experience_id, "exp-1")

    def test_same_locator_changed_content_is_new_version_of_same_experience(self) -> None:
        existing = KnownExperience("exp-1", _FP_A, "a.md", 1)
        verdict = decide_identity(
            declared=DeclaredIdentity(None),
            snapshot=_snapshot(fingerprint=_FP_B),
            lookup=_FakeLookup(locators={"a.md": existing}),
            is_ai_derived=False,
        )
        self.assertIs(verdict.decision, IdentityDecision.LINK_EXISTING)
        self.assertEqual(verdict.experience_id, "exp-1")
        self.assertIn("new version", verdict.basis)

    def test_changed_file_does_not_become_a_new_experience(self) -> None:
        # 聚合文件局部变化不得把所有条目都变成新经历。
        existing = KnownExperience("exp-agg", _FP_A, "aggregate.md", 3)
        verdict = decide_identity(
            declared=DeclaredIdentity(None),
            snapshot=_snapshot(locator="aggregate.md", fingerprint=_FP_B),
            lookup=_FakeLookup(locators={"aggregate.md": existing}),
            is_ai_derived=False,
        )
        self.assertIs(verdict.decision, IdentityDecision.LINK_EXISTING)
        self.assertEqual(verdict.experience_id, "exp-agg")


class IdenticalTextDifferentExperienceTest(unittest.TestCase):
    """不同经历同文必须保留，不能因正文相同而合并。"""

    def test_identical_content_at_other_locator_needs_review(self) -> None:
        other = KnownExperience("exp-other", _FP_A, "elsewhere.md", 1)
        verdict = decide_identity(
            declared=DeclaredIdentity(None),
            snapshot=_snapshot(locator="b.md", fingerprint=_FP_A),
            lookup=_FakeLookup(fingerprints=(other,)),
            is_ai_derived=False,
        )
        self.assertIs(verdict.decision, IdentityDecision.NEEDS_REVIEW)
        self.assertIsNone(verdict.experience_id, "不确定时不得替调用方选定经历")
        self.assertIn("exp-other", verdict.review_reason or "")

    def test_review_verdict_requires_a_reason(self) -> None:
        with self.assertRaises(InvalidInputError):
            from experience_core.application.imports import IdentityVerdict

            IdentityVerdict(
                decision=IdentityDecision.NEEDS_REVIEW,
                role=ExperienceRole.PRIMARY,
                experience_id=None,
                basis="x",
                review_reason=None,
            )

    def test_review_verdict_must_not_double_as_merge(self) -> None:
        # 既报「待裁定」又给 experience_id 会让调用方误以为可以合并。
        from experience_core.application.imports import IdentityVerdict

        with self.assertRaises(InvalidInputError):
            IdentityVerdict(
                decision=IdentityDecision.NEEDS_REVIEW,
                role=ExperienceRole.PRIMARY,
                experience_id="exp-1",
                basis="x",
                review_reason="y",
            )

    def test_identical_content_never_silently_merges(self) -> None:
        # 即使存在多个同文来源，也不得任选其一合并。
        items = tuple(
            KnownExperience(f"exp-{index}", _FP_A, f"other{index}.md", 1) for index in range(3)
        )
        verdict = decide_identity(
            declared=DeclaredIdentity(None),
            snapshot=_snapshot(locator="new.md"),
            lookup=_FakeLookup(fingerprints=items),
            is_ai_derived=False,
        )
        self.assertIs(verdict.decision, IdentityDecision.NEEDS_REVIEW)
        self.assertIsNone(verdict.experience_id)


class DerivationRoleTest(unittest.TestCase):
    """Codex 各层总结都是 AI 派生；未取得上游时保持未解析。"""

    def test_direct_material_is_primary(self) -> None:
        self.assertIs(
            role_for_derivation(is_ai_derived=False, has_upstream=False), ExperienceRole.PRIMARY
        )

    def test_ai_summary_with_upstream(self) -> None:
        self.assertIs(
            role_for_derivation(is_ai_derived=True, has_upstream=True), ExperienceRole.SUMMARY
        )

    def test_ai_derived_without_upstream_is_unresolved(self) -> None:
        self.assertIs(
            role_for_derivation(is_ai_derived=True, has_upstream=False),
            ExperienceRole.UNRESOLVED,
        )

    def test_ai_derived_without_upstream_gets_unresolved_role(self) -> None:
        verdict = decide_identity(
            declared=DeclaredIdentity(None),
            snapshot=_snapshot(locator="orphan.memory.md"),
            lookup=_FakeLookup(),
            is_ai_derived=True,
        )
        self.assertIs(verdict.role, ExperienceRole.UNRESOLVED)
        self.assertIs(verdict.decision, IdentityDecision.NEW_EXPERIENCE)

    def test_upstream_reference_is_used_before_path_matching(self) -> None:
        # 上游引用是比路径更强的依据；两者冲突时以上游为准。
        upstream = KnownExperience("exp-up", _FP_B, "parent.md", 1)
        path_match = KnownExperience("exp-path", _FP_A, "a.md", 1)
        verdict = decide_identity(
            declared=DeclaredIdentity(None, ("parent.md",)),
            snapshot=_snapshot(),
            lookup=_FakeLookup(
                locators={"parent.md": upstream, "a.md": path_match},
            ),
            is_ai_derived=True,
        )
        self.assertEqual(verdict.experience_id, "exp-up")


class UnresolvedUpstreamTest(unittest.TestCase):
    """回归：写了上游却解析不到时，不得当成已关联总结。"""

    def test_unresolved_upstream_needs_review_and_stays_unresolved(self) -> None:
        verdict = decide_identity(
            declared=DeclaredIdentity(None, ("missing.md",)),
            snapshot=_snapshot(locator="summary.memory.md"),
            lookup=_FakeLookup(),
            is_ai_derived=True,
        )
        self.assertIs(verdict.decision, IdentityDecision.NEEDS_REVIEW)
        self.assertIs(verdict.role, ExperienceRole.UNRESOLVED)
        self.assertIsNone(verdict.experience_id)
        self.assertIn("missing.md", verdict.review_reason or "")

    def test_partially_resolved_upstream_needs_review(self) -> None:
        known = KnownExperience("exp-1", _FP_B, "known.md", 1)
        verdict = decide_identity(
            declared=DeclaredIdentity(None, ("known.md", "missing.md")),
            snapshot=_snapshot(locator="summary.memory.md"),
            lookup=_FakeLookup(locators={"known.md": known}),
            is_ai_derived=True,
        )
        self.assertIs(verdict.decision, IdentityDecision.NEEDS_REVIEW)
        self.assertIsNone(verdict.experience_id)
        self.assertIn("missing.md", verdict.review_reason or "")

    def test_fully_resolved_upstream_links_and_is_summary(self) -> None:
        known = KnownExperience("exp-1", _FP_B, "known.md", 1)
        verdict = decide_identity(
            declared=DeclaredIdentity(None, ("known.md",)),
            snapshot=_snapshot(locator="summary.memory.md"),
            lookup=_FakeLookup(locators={"known.md": known}),
            is_ai_derived=True,
        )
        self.assertIs(verdict.decision, IdentityDecision.LINK_EXISTING)
        self.assertIs(verdict.role, ExperienceRole.SUMMARY)


class ConflictingUpstreamTest(unittest.TestCase):
    """回归：多上游分属不同经历时必须报冲突，不得任选第一项。"""

    def _lookup(self) -> _FakeLookup:
        return _FakeLookup(
            locators={
                "a.md": KnownExperience("exp-A", _FP_A, "a.md", 1),
                "b.md": KnownExperience("exp-B", _FP_B, "b.md", 1),
            }
        )

    def test_conflicting_upstreams_need_review(self) -> None:
        verdict = decide_identity(
            declared=DeclaredIdentity(None, ("a.md", "b.md")),
            snapshot=_snapshot(locator="summary.memory.md"),
            lookup=self._lookup(),
            is_ai_derived=True,
        )
        self.assertIs(verdict.decision, IdentityDecision.NEEDS_REVIEW)
        self.assertIsNone(verdict.experience_id)
        self.assertIn("exp-A", verdict.review_reason or "")
        self.assertIn("exp-B", verdict.review_reason or "")

    def test_upstream_order_does_not_change_the_outcome(self) -> None:
        # 同一份材料换个引用书写顺序，结论必须一致（这正是原缺陷所在）。
        first = decide_identity(
            declared=DeclaredIdentity(None, ("a.md", "b.md")),
            snapshot=_snapshot(locator="summary.memory.md"),
            lookup=self._lookup(),
            is_ai_derived=True,
        )
        second = decide_identity(
            declared=DeclaredIdentity(None, ("b.md", "a.md")),
            snapshot=_snapshot(locator="summary.memory.md"),
            lookup=self._lookup(),
            is_ai_derived=True,
        )
        self.assertIs(first.decision, second.decision)
        self.assertEqual(first.experience_id, second.experience_id)
        self.assertEqual(first.role, second.role)

    def test_repeated_reference_to_same_experience_is_not_a_conflict(self) -> None:
        # 同一经历的多个层次引用不算冲突，应正常关联。
        lookup = _FakeLookup(
            locators={
                "a.md": KnownExperience("exp-A", _FP_A, "a.md", 1),
                "a-copy.md": KnownExperience("exp-A", _FP_B, "a-copy.md", 2),
            }
        )
        verdict = decide_identity(
            declared=DeclaredIdentity(None, ("a.md", "a-copy.md")),
            snapshot=_snapshot(locator="summary.memory.md"),
            lookup=lookup,
            is_ai_derived=True,
        )
        self.assertIs(verdict.decision, IdentityDecision.LINK_EXISTING)
        self.assertEqual(verdict.experience_id, "exp-A")


class MustKeepMarkerTest(unittest.TestCase):
    """回归：常见标记说法必须能识别。"""

    def test_common_phrasings_are_recognised(self) -> None:
        for text in ("请记住：项目使用 Python。", "记住：用 Python", "要记住这一点", "重要：备份"):
            with self.subTest(text=text):
                items = find_must_keep_items(
                    text, source_id="s1", source_version=1, origin=MarkerOrigin.USER_DIRECT
                )
                self.assertTrue(items, f"未识别标记：{text}")

    def test_offset_points_at_the_marker(self) -> None:
        text = "请记住：项目使用 Python。"
        items = find_must_keep_items(
            text, source_id="s1", source_version=1, origin=MarkerOrigin.USER_DIRECT
        )
        self.assertEqual(text[items[0].char_offset : items[0].char_offset + 2], "记住")


class MustKeepTest(unittest.TestCase):
    def test_marker_is_located_with_char_offset(self) -> None:
        text = "前言。重要：记得备份密钥到凭据库。后记。"
        items = find_must_keep_items(
            text, source_id="s1", source_version=1, origin=MarkerOrigin.USER_DIRECT
        )
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].char_offset, text.index("重要"))
        self.assertIn("重要", items[0].excerpt)

    def test_ai_relayed_marker_keeps_its_origin(self) -> None:
        # AI 派生材料里的标记是转述，不得冒充用户直接标记。
        items = find_must_keep_items(
            "AI 总结：用户说「记住这个」",
            source_id="s1",
            source_version=1,
            origin=MarkerOrigin.AI_RELAYED,
        )
        self.assertTrue(items)
        self.assertIs(items[0].origin, MarkerOrigin.AI_RELAYED)

    def test_no_marker_yields_no_items(self) -> None:
        items = find_must_keep_items(
            "普通正文，没有任何标记。",
            source_id="s1",
            source_version=1,
            origin=MarkerOrigin.USER_DIRECT,
        )
        self.assertEqual(items, ())

    def test_same_offset_is_not_counted_twice(self) -> None:
        text = "记住这个"
        items = find_must_keep_items(
            text, source_id="s1", source_version=1, origin=MarkerOrigin.USER_DIRECT
        )
        offsets = [item.char_offset for item in items]
        self.assertEqual(len(offsets), len(set(offsets)))

    def test_item_requires_positive_source_version(self) -> None:
        for version in (0, -1):
            with self.subTest(version=version):
                with self.assertRaises(InvalidInputError):
                    MustKeepItem(
                        source_id="s1",
                        source_version=version,
                        marker="重要",
                        excerpt="x",
                        char_offset=0,
                        origin=MarkerOrigin.USER_DIRECT,
                    )

    def test_source_version_must_be_recorded(self) -> None:
        items = find_must_keep_items(
            "重要", source_id="s1", source_version=7, origin=MarkerOrigin.USER_DIRECT
        )
        self.assertEqual(items[0].source_version, 7)


class ScreeningTest(unittest.TestCase):
    """V04：疑似凭据分流受限，且不宣称零漏检。"""

    def test_private_key_block_is_restricted(self) -> None:
        result = screen_text("-----BEGIN RSA PRIVATE KEY-----\nMIIE...")
        self.assertTrue(result.restricted)
        self.assertIn(ScreeningReason.PRIVATE_KEY_BLOCK, result.reasons)

    def test_api_key_assignment_is_restricted(self) -> None:
        result = screen_text("api_key = sk-abcdef1234567890")
        self.assertTrue(result.restricted)
        self.assertIn(ScreeningReason.API_KEY_ASSIGNMENT, result.reasons)

    def test_connection_string_is_restricted(self) -> None:
        result = screen_text("postgres://user:hunter2@db.internal/app")
        self.assertTrue(result.restricted)
        self.assertIn(ScreeningReason.CONNECTION_STRING, result.reasons)

    def test_ordinary_text_is_not_restricted(self) -> None:
        result = screen_text("这是一段普通正文，讨论如何组织笔记。")
        self.assertFalse(result.restricted)
        self.assertEqual(result.reasons, ())

    def test_detail_does_not_echo_matched_text(self) -> None:
        # 受限正文不得被复制进清单或日志：details 只说明命中了哪类规则。
        secret = "sk-abcdef1234567890"
        result = screen_text(f"api_key = {secret}")
        self.assertTrue(result.restricted)
        self.assertNotIn(secret, result.detail)
        self.assertNotIn(secret, str(result.reasons))

    def test_restricted_result_must_record_a_reason(self) -> None:
        from experience_core.domain.screening import ScreeningResult

        with self.assertRaises(InvalidInputError):
            ScreeningResult(restricted=True, reasons=())

    def test_non_restricted_result_must_not_carry_reasons(self) -> None:
        from experience_core.domain.screening import ScreeningResult

        with self.assertRaises(InvalidInputError):
            ScreeningResult(restricted=False, reasons=(ScreeningReason.PRIVATE_KEY_BLOCK,))

    def test_detection_limits_are_stated(self) -> None:
        self.assertIn("不构成零漏检保证", DETECTION_LIMITS)

    def test_heuristic_does_not_claim_completeness(self) -> None:
        # 刻意声明边界：形似凭据但未命中规则的内容不会受限。
        result = screen_text("这是一个普通示例：把密钥写进凭据库，不要写在配置里。")
        self.assertFalse(result.restricted)

    def test_non_text_input_is_rejected(self) -> None:
        # 输入可能来自外部；用 Any 标注表明这是「运行时未验证的输入」。
        not_text: Any = b"bytes"
        with self.assertRaises(InvalidInputError):
            screen_text(not_text)


if __name__ == "__main__":
    unittest.main()
