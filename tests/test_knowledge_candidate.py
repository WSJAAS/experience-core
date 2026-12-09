"""交付一「可靠的记忆更新与来源追溯」的行为测试（仅用合成资料）。

按 [共享记忆更新项目书](../../docs/plans/KNOWLEDGE_EVOLUTION.md) §2「完成依据」的六行组织，
每类都对应用户可观察的结果，而不是内部实现细节：

- 长期约束与只增补近期结果：完整候选保留长期约束；明确删除有差异和依据，历史仍可回查。
- 多份摘要／不同经历／同名主体：可追溯共同来源；不虚增独立证据，不误合并。
- 修复方自测而尚无独立验收：陈述主体与验证范围明确，不生成「独立验收通过」。
- 更正、新推断、待审未裁定、同时第二次修订：原正式版本保持；竞争明确。
- 来源更正、撤回或定位不可解析：受影响引用可发现；旧记录可追溯，不再作为当前证据。
- 中断、失败与同键重试，随后备份恢复：状态、历史、来源及幂等一致。

调用真实入口（``cli.main``）与真实应用用例，只用合成材料与临时库。
"""

from __future__ import annotations

import io
import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from experience_core.application.knowledge import KnowledgeService, SubmitResult
from experience_core.application.storage import StoragePaths, StorageService
from experience_core.application.writes import WriteCoordinator
from experience_core.cli import main
from experience_core.domain.candidates import (
    CandidateChange,
    collect_preservation_items,
    parse_changes_payload,
)
from experience_core.domain.evidence import EvidenceCitationInput
from experience_core.domain.knowledge import (
    EvidenceRoleRecordInput,
    KnowledgeMetadata,
    KnowledgeOrigin,
    KnowledgePartition,
)
from experience_core.domain.storage import (
    AssertionBasis,
    CandidateChangeKind,
    EvidenceRole,
    SourceState,
)
from experience_core.domain.writes import Capability, IdempotencyKey, WriteContext
from experience_core.errors import InvalidInputError, RevisionConflictError
from experience_core.exitcodes import EXIT_INVALID_INPUT, EXIT_OK, EXIT_STORAGE_FAILED
from tests.support.temp_dirs import temp_work_dir

_NOW = "2026-10-03T00:00:00+00:00"

# 合成材料：含必须保留项、否定、单位与适用范围，使「长期约束是否仍在」可核对。
_BASE_BODY = (
    "用户偏好走地铁二号线通勤。\n"
    "重要：必须保留原始记录，不要删除历史版本。\n"
    "单程大约 30 分钟。\n"
    "不要在下雨天骑共享单车。\n"
    "适用范围：仅限工作日。\n"
)


class _CliRun:
    def __init__(self, exit_code: int, stdout: str, stderr: str) -> None:
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr

    def json(self) -> dict[str, object]:
        payload = json.loads(self.stdout)
        assert isinstance(payload, dict)
        return payload


class _CandidateCase(unittest.TestCase):
    """共用夹具：一个已初始化临时库与真实 CLI 调用辅助。"""

    def setUp(self) -> None:
        self._temp = temp_work_dir()
        self.work_dir: Path = self._temp.__enter__()
        self.data_dir = self.work_dir / "knowledge"
        self.service = StorageService(StoragePaths(data_dir=self.data_dir))
        self.service.initialize(now=_NOW)
        self.knowledge = KnowledgeService(self.service)

    def tearDown(self) -> None:
        self._temp.__exit__(None, None, None)

    # ---- 辅助 -------------------------------------------------------------

    def context(self, *capabilities: Capability) -> WriteContext:
        return WriteContext(
            subject_id="local-user",
            capabilities=frozenset(capabilities),
            trace_id="test-trace",
        )

    def submit(
        self,
        *,
        asset_id: str,
        body: str,
        origin: KnowledgeOrigin = KnowledgeOrigin.FAITHFUL,
        title: str = "合成标题",
        summary: str = "合成摘要",
        partition: KnowledgePartition = KnowledgePartition.PERSONAL,
        expected_revision: int | None = None,
        supersedes_revision: int | None = None,
        assertion_basis: AssertionBasis = AssertionBasis.USER_DIRECT,
        verification_scope: str | None = "本机合成验证",
        changes: tuple[CandidateChange, ...] = (),
        evidence_roles: tuple[EvidenceRoleRecordInput, ...] = (),
        citations: tuple[EvidenceCitationInput, ...] = (),
        scope: str | None = None,
        source_name: str = "合成材料",
        capabilities: tuple[Capability, ...] = (Capability.WRITE, Capability.INGEST),
    ) -> SubmitResult:
        return self.knowledge.submit(
            context=self.context(*capabilities),
            key=IdempotencyKey(
                subject_id="local-user",
                action="knowledge.submit",
                scope=scope or f"submit-{asset_id}-{title}",
            ),
            asset_id=asset_id,
            partition=partition,
            origin=origin,
            metadata=KnowledgeMetadata(title=title, summary=summary, tags=("合成",)),
            body=body,
            source_display_name=source_name,
            expected_revision=expected_revision,
            supersedes_revision=supersedes_revision,
            assertion_basis=assertion_basis,
            verification_scope=verification_scope,
            changes=changes,
            evidence_roles=evidence_roles,
            citations=citations,
            now=_NOW,
        )

    def cli(self, *argv: str) -> _CliRun:
        out, err = io.StringIO(), io.StringIO()
        try:
            with (
                redirect_stdout(out),
                redirect_stderr(err),
                mock.patch.dict(os.environ, {}, clear=True),
            ):
                code = main([*argv, "--data-dir", str(self.data_dir), "--json"])
        except SystemExit as exc:
            code = int(exc.code) if isinstance(exc.code, int) else 2
        return _CliRun(code, out.getvalue(), err.getvalue())


class LongTermConstraintTest(_CandidateCase):
    """完成依据 1：正式正文含长期约束，本次只新增近期结果。

    完整候选保留长期约束；明确删除有差异和依据，历史仍可回查（V27、V28）。
    """

    def test_full_candidate_keeps_long_term_constraints(self) -> None:
        self.submit(asset_id="k-1", body=_BASE_BODY)
        candidate = _BASE_BODY + "补充：本周五提前到 08:10 出门。\n"
        assembly = self.knowledge.assemble(
            asset_id="k-1",
            candidate_body=candidate,
            changes=(
                CandidateChange(
                    kind=CandidateChangeKind.ADDED,
                    anchor="",
                    replacement="补充：本周五提前到 08:10 出门。",
                    basis="合成材料 B 的近期安排",
                ),
            ),
            expected_base_revision=1,
        )
        # 长期约束逐项仍在，且被显式列出供调用方核对。
        preserved = {item.text for item in assembly.preserved}
        self.assertIn("必须保留", preserved)
        self.assertIn("不要", preserved)
        self.assertIn("适用范围", preserved)
        self.assertEqual(assembly.changed, ())
        self.assertEqual(assembly.base_revision, 1)

    def test_increment_only_submission_is_rejected(self) -> None:
        # 「只提交增量的调用方必须先完成候选组装」：把增量当完整正文会被检出为
        # 大量未声明的删除，而不是静默丢掉正式版的其余内容。
        self.submit(asset_id="k-1", body=_BASE_BODY)
        with self.assertRaises(InvalidInputError) as caught:
            self.knowledge.assemble(
                asset_id="k-1",
                candidate_body="补充：本周五提前到 08:10 出门。\n",
                changes=(
                    CandidateChange(
                        kind=CandidateChangeKind.ADDED,
                        anchor="",
                        replacement="补充：本周五提前到 08:10 出门。",
                        basis="合成材料 B",
                    ),
                ),
                expected_base_revision=1,
            )
        self.assertIn("没有对应的删除／修改声明", str(caught.exception))

    def test_explicit_removal_with_basis_is_allowed_and_history_kept(self) -> None:
        self.submit(asset_id="k-1", body=_BASE_BODY)
        drop_line = "不要在下雨天骑共享单车。\n"
        candidate = _BASE_BODY.replace(drop_line, "")
        self.submit(
            asset_id="k-1",
            body=candidate,
            origin=KnowledgeOrigin.CORRECTION,
            expected_revision=1,
            supersedes_revision=1,
            changes=(
                CandidateChange(
                    kind=CandidateChangeKind.REMOVED,
                    anchor=drop_line.strip(),
                    replacement="",
                    basis="用户明确表示该限制已不再适用",
                ),
            ),
            scope="correction-1",
        )
        # 旧正式版仍可回查，新修订等待裁定。
        self.assertIn(drop_line.strip(), self.knowledge.read_body("k-1", 1).body)
        self.assertEqual(self.knowledge.read_body("k-1", 1).published_state, "published")
        pending = self.knowledge.pending()
        self.assertEqual([(item.asset_id, item.revision) for item in pending], [("k-1", 2)])

    def test_removal_without_basis_cannot_be_constructed(self) -> None:
        with self.assertRaises(InvalidInputError):
            CandidateChange(
                kind=CandidateChangeKind.REMOVED,
                anchor="某段内容",
                replacement="",
                basis="   ",
            )

    def test_silent_removal_of_must_keep_item_is_rejected(self) -> None:
        self.submit(asset_id="k-1", body=_BASE_BODY)
        # 未声明就删掉带「必须保留」的行：既是未声明的删除，也是长期约束丢失。
        candidate = _BASE_BODY.replace("重要：必须保留原始记录，不要删除历史版本。\n", "")
        with self.assertRaises(InvalidInputError):
            self.knowledge.assemble(
                asset_id="k-1",
                candidate_body=candidate,
                changes=(
                    CandidateChange(
                        kind=CandidateChangeKind.ADDED,
                        anchor="",
                        replacement="无关新增。",
                        basis="合成材料",
                    ),
                ),
                expected_base_revision=1,
            )

    def test_changes_must_match_the_bodies(self) -> None:
        # 声明了修改但正文没改：会让候选看起来经过核对，必须拒绝。
        self.submit(asset_id="k-1", body=_BASE_BODY)
        with self.assertRaises(InvalidInputError):
            self.knowledge.assemble(
                asset_id="k-1",
                candidate_body=_BASE_BODY + "新增一行。\n",
                changes=(
                    CandidateChange(
                        kind=CandidateChangeKind.MODIFIED,
                        anchor="单程大约 30 分钟。",
                        replacement="单程大约 45 分钟。",
                        basis="合成材料",
                    ),
                ),
                expected_base_revision=1,
            )

    def test_preservation_items_cover_markers_negation_units_and_scope(self) -> None:
        kinds = {item.kind.value for item in collect_preservation_items(_BASE_BODY)}
        self.assertEqual(kinds, {"must_keep", "negation", "unit", "scope"})


class EvidenceRoleTest(_CandidateCase):
    """完成依据 2：多份摘要、同文不同经历、同名主体（V01、V02、V13）。"""

    def test_explicit_self_archive_role_is_readable(self) -> None:
        self.submit(
            asset_id="k-1",
            body=_BASE_BODY,
            evidence_roles=(
                EvidenceRoleRecordInput(
                    source_id="knowledge-source-k-1",
                    source_version=1,
                    role=EvidenceRole.SELF_ARCHIVE,
                ),
            ),
        )
        rows = self.knowledge.revision_sources("k-1", 1)
        by_role = {row["role"]: row for row in rows}
        self.assertTrue(by_role["self_archive"]["role_recorded"])

    def test_unrecorded_role_is_not_presented_as_a_judgement(self) -> None:
        # 未登记角色按 supporting 回显但标 role_recorded=false，避免把「没判断」
        # 显示成「判断过」。正文自身的存档已可确定为 self_archive，未知的是外部材料角色。
        WriteCoordinator(self.service).register_source(
            context=self.context(Capability.WRITE, Capability.INGEST),
            key=IdempotencyKey("local-user", "source.register", "unclassified-material"),
            source_id="unclassified-material",
            display_name="未分类的合成材料",
            payload=_BASE_BODY.encode("utf-8"),
            now=_NOW,
        )
        self.submit(
            asset_id="k-1",
            body=_BASE_BODY,
            citations=(
                EvidenceCitationInput(
                    source_id="unclassified-material",
                    source_version=1,
                    statement_start=0,
                    statement_end=len(_BASE_BODY),
                    source_start=0,
                    source_end=len(_BASE_BODY),
                ),
            ),
        )
        rows = self.knowledge.revision_sources("k-1", 1)
        self.assertEqual(len(rows), 2)
        unclassified = next(row for row in rows if row["role"] == "supporting")
        self.assertFalse(unclassified["role_recorded"])
        self.assertEqual(
            unclassified["source"], {"source_id": "unclassified-material", "source_version": 1}
        )
        archive = next(row for row in rows if row["role"] == "self_archive")
        self.assertTrue(archive["role_recorded"])

    def test_role_for_missing_source_is_rejected(self) -> None:
        # 显式角色可关联已登记材料，但不能凭空声明不存在的源版本。
        with self.assertRaises(InvalidInputError):
            self.submit(
                asset_id="k-1",
                body=_BASE_BODY,
                evidence_roles=(
                    EvidenceRoleRecordInput(
                        source_id="knowledge-source-nonexistent",
                        source_version=1,
                        role=EvidenceRole.PRIMARY,
                    ),
                ),
            )


class AssertionBasisTest(_CandidateCase):
    """完成依据 3：修复方自测通过，尚无独立验收（V07、V15 的适用片段）。"""

    def test_fixer_selftest_is_distinguishable_from_independent(self) -> None:
        self.submit(
            asset_id="k-1",
            body=_BASE_BODY,
            assertion_basis=AssertionBasis.FIXER_SELFTEST,
            verification_scope="修复方在本机跑的 3 项合成检查",
        )
        entry = self.knowledge.read_body("k-1", 1)
        self.assertEqual(entry.assertion_basis, "fixer_selftest")
        self.assertEqual(entry.verification_state, "unverified")
        self.assertNotEqual(entry.assertion_basis, AssertionBasis.INDEPENDENT.value)

    def test_independent_claim_requires_a_scope(self) -> None:
        # 「独立验收通过」必须说明验证范围，否则与自测在记录上无从区分。
        with self.assertRaises(InvalidInputError) as caught:
            self.submit(
                asset_id="k-1",
                body=_BASE_BODY,
                assertion_basis=AssertionBasis.INDEPENDENT,
                verification_scope=None,
            )
        self.assertIn("verification_scope", str(caught.exception))

    def test_scope_travels_with_index_and_profile(self) -> None:
        self.submit(
            asset_id="k-1",
            body=_BASE_BODY,
            assertion_basis=AssertionBasis.FIXER_SELFTEST,
            verification_scope="合成自测范围",
        )
        item = self.knowledge.search_index().items[0]
        self.assertEqual(item.verification_scope, "合成自测范围")
        self.assertEqual(item.to_json()["assertion_basis"], "fixer_selftest")
        section = self.knowledge.profile().sections[0]
        items = section["items"]
        assert isinstance(items, list)
        profile_item = items[0]
        assert isinstance(profile_item, dict)
        self.assertEqual(profile_item["assertion_basis"], "fixer_selftest")
        self.assertEqual(profile_item["verification_scope"], "合成自测范围")


class ConcurrencyAndReviewTest(_CandidateCase):
    """完成依据 4：更正、新推断、待审未裁定、第二次修订（V06、V12、V23、V26）。"""

    def _prepare_pending(self) -> None:
        self.submit(asset_id="k-1", body=_BASE_BODY)
        self.submit(
            asset_id="k-1",
            body=_BASE_BODY + "首次推断：可能偏好早班车。\n",
            origin=KnowledgeOrigin.INFERENCE,
            expected_revision=1,
            changes=(
                CandidateChange(
                    kind=CandidateChangeKind.ADDED,
                    anchor="",
                    replacement="首次推断：可能偏好早班车。",
                    basis="合成材料的首次推断，等待用户裁定",
                ),
            ),
            scope="inference-1",
        )

    def test_second_revision_keeps_original_formal_version(self) -> None:
        self._prepare_pending()
        # 同时出现第二次修订（另一条待审提案）。
        self.submit(
            asset_id="k-1",
            body=_BASE_BODY + "第二次推断：也可能偏好晚班车。\n",
            origin=KnowledgeOrigin.INFERENCE,
            expected_revision=2,
            changes=(
                CandidateChange(
                    kind=CandidateChangeKind.ADDED,
                    anchor="",
                    replacement="第二次推断：也可能偏好晚班车。",
                    basis="另一份合成材料的待审推断",
                ),
            ),
            scope="inference-2",
        )
        # 正式版仍是 r1，且索引指向它而不是任何待审提案。
        formal = self.knowledge.read_body("k-1", 1)
        self.assertEqual(formal.published_state, "published")
        self.assertEqual(formal.body, _BASE_BODY)
        index_items = self.knowledge.search_index().items
        self.assertEqual(
            [(i.asset_id, i.revision, i.is_current) for i in index_items], [("k-1", 1, True)]
        )
        # 两个待审提案都能被发现并裁定（较早的提案不会不可达）。
        self.assertEqual(
            sorted((item.asset_id, item.revision) for item in self.knowledge.pending()),
            [("k-1", 2), ("k-1", 3)],
        )

    def test_stale_base_revision_conflicts_without_touching_formal_version(self) -> None:
        self.submit(asset_id="k-1", body=_BASE_BODY)
        with self.assertRaises(RevisionConflictError):
            self.knowledge.assemble(
                asset_id="k-1",
                candidate_body=_BASE_BODY + "新增。\n",
                changes=(
                    CandidateChange(
                        kind=CandidateChangeKind.ADDED,
                        anchor="",
                        replacement="新增。",
                        basis="合成",
                    ),
                ),
                expected_base_revision=99,
            )
        self.assertEqual(self.knowledge.read_body("k-1", 1).body, _BASE_BODY)

    def test_diff_base_is_formal_text_while_competition_base_is_latest(self) -> None:
        """存在待审提案时，差异基准仍是正式版，而版本竞争基于最新修订。

        项目书 §2 第 2 条：「正式内容修订与最新候选修订分别处理，已有待审候选不充当
        正式全文」。把两者混为一谈会让「在待审提案之后再做一次更正」永远无法提交：
        差异基准要求等于正式版 r1，而竞争要求等于最新修订 r2。
        """
        self.submit(asset_id="k-1", body=_BASE_BODY)
        self.submit(
            asset_id="k-1",
            body=_BASE_BODY + "先来一条推断。\n",
            origin=KnowledgeOrigin.INFERENCE,
            expected_revision=1,
            changes=(
                CandidateChange(
                    kind=CandidateChangeKind.ADDED,
                    anchor="",
                    replacement="先来一条推断。",
                    basis="合成推断，用于区分正式基础与最新候选",
                ),
            ),
            scope="inference-first",
        )
        # 差异相对正式版 r1（不是待审的 r2），竞争用 expected_revision=2。
        corrected = _BASE_BODY.replace("单程大约 30 分钟。", "单程大约 45 分钟。")
        result = self.submit(
            asset_id="k-1",
            body=corrected,
            origin=KnowledgeOrigin.CORRECTION,
            expected_revision=2,
            supersedes_revision=1,
            changes=(
                CandidateChange(
                    kind=CandidateChangeKind.MODIFIED,
                    anchor="单程大约 30 分钟。",
                    replacement="单程大约 45 分钟。",
                    basis="合成材料更正",
                ),
            ),
            scope="correction-after-pending",
        )
        self.assertTrue(result.requires_review)
        self.assertEqual(result.revision, 3)
        # 正式版依然是 r1，两个待审提案都可发现。
        self.assertEqual(self.knowledge.read_body("k-1", 1).body, _BASE_BODY)
        self.assertEqual(sorted(item.revision for item in self.knowledge.pending()), [2, 3])


class SourceInvalidationTest(_CandidateCase):
    """完成依据 5：来源更正、撤回或定位不可解析（V08、V11）。"""

    def _submit_with_source(self, *, asset_id: str = "k-1") -> str:
        self.submit(asset_id=asset_id, body=_BASE_BODY)
        return f"knowledge-source-{asset_id}"

    def test_invalidated_source_marks_index_and_body(self) -> None:
        source_id = self._submit_with_source()
        self.knowledge.set_source_state(
            context=self.context(Capability.WRITE),
            key=IdempotencyKey("local-user", "knowledge.source.invalidate", "inv-1"),
            source_id=source_id,
            source_version=1,
            invalidated=True,
            reason="合成材料 A 已被作者撤回",
            now=_NOW,
        )
        self.assertEqual(self.knowledge.search_index().items, ())
        item = self.knowledge.search_index(include_invalidated=True).items[0]
        self.assertEqual(item.evidence_state, "invalidated")
        self.assertTrue(item.to_json()["evidence_state"] == "invalidated")
        # 正文与历史仍可回查（不删除任何内容），但读取结果带上失效标记。
        body = self.knowledge.read_body("k-1", 1)
        self.assertEqual(body.to_json()["evidence_state"], "invalidated")
        self.assertEqual(body.body, _BASE_BODY)
        events = self.knowledge.history(asset_id="k-1")
        self.assertIn("knowledge.source.invalidate", [str(e["action"]) for e in events])

    def test_affected_revisions_are_discoverable(self) -> None:
        source_id = self._submit_with_source()
        self.submit(
            asset_id="k-1",
            body=_BASE_BODY + "推断补充。\n",
            origin=KnowledgeOrigin.INFERENCE,
            expected_revision=1,
            changes=(
                CandidateChange(
                    kind=CandidateChangeKind.ADDED,
                    anchor="",
                    replacement="推断补充。",
                    basis="合成新推断，仍依赖原正式材料",
                ),
            ),
            scope="inf-1",
        )
        affected = self.knowledge.affected_by_source(source_id=source_id, source_version=1)
        # 待审提案同样依赖该材料，必须一起列出（漏掉它会让「受影响引用可发现」不成立）。
        self.assertEqual(
            sorted((e.asset_id, e.revision) for e in affected), [("k-1", 1), ("k-1", 2)]
        )

    def test_invalidation_requires_a_reason_and_an_existing_source(self) -> None:
        source_id = self._submit_with_source()
        with self.assertRaises(InvalidInputError):
            self.knowledge.set_source_state(
                context=self.context(Capability.WRITE),
                key=IdempotencyKey("local-user", "knowledge.source.invalidate", "inv-x"),
                source_id=source_id,
                source_version=1,
                invalidated=True,
                reason="  ",
                now=_NOW,
            )
        with self.assertRaises(InvalidInputError):
            self.knowledge.set_source_state(
                context=self.context(Capability.WRITE),
                key=IdempotencyKey("local-user", "knowledge.source.invalidate", "inv-y"),
                source_id="knowledge-source-unknown",
                source_version=1,
                invalidated=True,
                reason="合成",
                now=_NOW,
            )

    def test_restore_makes_evidence_current_again(self) -> None:
        source_id = self._submit_with_source()
        for action, invalidated, scope in (
            ("knowledge.source.invalidate", True, "inv-2"),
            ("knowledge.source.restore", False, "res-2"),
        ):
            self.knowledge.set_source_state(
                context=self.context(Capability.WRITE),
                key=IdempotencyKey("local-user", action, scope),
                source_id=source_id,
                source_version=1,
                invalidated=invalidated,
                reason="合成流程验证",
                now=_NOW,
            )
        self.assertEqual(self.knowledge.search_index().items[0].evidence_state, "current")

    def test_profile_excludes_invalidated_evidence(self) -> None:
        source_id = self._submit_with_source()
        self.knowledge.set_source_state(
            context=self.context(Capability.WRITE),
            key=IdempotencyKey("local-user", "knowledge.source.invalidate", "inv-3"),
            source_id=source_id,
            source_version=1,
            invalidated=True,
            reason="合成撤回",
            now=_NOW,
        )
        section = self.knowledge.profile().sections[0]
        items = section["items"]
        assert isinstance(items, list)
        self.assertEqual(items, [])
        # 显式历史读取仍保留原正文和失效标记。
        body = self.knowledge.read_body("k-1", 1)
        self.assertEqual(body.body, _BASE_BODY)
        self.assertEqual(body.to_json()["evidence_state"], "invalidated")


class DurabilityTest(_CandidateCase):
    """完成依据 6：中断、失败与同键重试，随后备份恢复（V29、V30 的受影响部分）。"""

    def test_rejected_candidate_leaves_no_revision(self) -> None:
        self.submit(asset_id="k-1", body=_BASE_BODY)
        with self.assertRaises(InvalidInputError):
            self.submit(
                asset_id="k-1",
                body="只给增量。\n",
                origin=KnowledgeOrigin.CORRECTION,
                expected_revision=1,
                supersedes_revision=1,
                changes=(
                    CandidateChange(
                        kind=CandidateChangeKind.ADDED,
                        anchor="",
                        replacement="只给增量。",
                        basis="合成",
                    ),
                ),
                scope="bad-1",
            )
        # 正式版未变，也没有多出任何修订。
        self.assertEqual(self.knowledge.read_body("k-1", 1).body, _BASE_BODY)
        self.assertEqual(self.knowledge.pending(), ())

    def test_same_key_replay_is_reused_not_duplicated(self) -> None:
        changes = (
            CandidateChange(
                kind=CandidateChangeKind.ADDED,
                anchor="",
                replacement="补充：周五提前出门。",
                basis="合成材料 B",
            ),
        )
        candidate = _BASE_BODY + "补充：周五提前出门。\n"
        self.submit(asset_id="k-1", body=_BASE_BODY)
        first = self.submit(
            asset_id="k-1",
            body=candidate,
            origin=KnowledgeOrigin.INFERENCE,
            expected_revision=1,
            changes=changes,
            scope="replay-1",
        )
        second = self.submit(
            asset_id="k-1",
            body=candidate,
            origin=KnowledgeOrigin.INFERENCE,
            expected_revision=1,
            changes=changes,
            scope="replay-1",
        )
        self.assertEqual(first.revision, second.revision)
        self.assertEqual(second.outcome.status.value, "reused")
        self.assertEqual(len(self.knowledge.pending()), 1)

    def test_backup_restore_keeps_candidates_roles_and_source_state(self) -> None:
        from experience_core.application.backup import BackupService

        source_id = "knowledge-source-k-1"
        self.submit(
            asset_id="k-1",
            body=_BASE_BODY,
            evidence_roles=(
                EvidenceRoleRecordInput(
                    source_id=source_id,
                    source_version=1,
                    role=EvidenceRole.SELF_ARCHIVE,
                    note="本条目正文自身的存档",
                ),
            ),
        )
        self.submit(
            asset_id="k-1",
            body=_BASE_BODY + "补充：周五提前出门。\n",
            origin=KnowledgeOrigin.INFERENCE,
            expected_revision=1,
            changes=(
                CandidateChange(
                    kind=CandidateChangeKind.ADDED,
                    anchor="",
                    replacement="补充：周五提前出门。",
                    basis="合成材料 B",
                ),
            ),
            scope="backup-1",
        )
        self.knowledge.set_source_state(
            context=self.context(Capability.WRITE),
            key=IdempotencyKey("local-user", "knowledge.source.invalidate", "inv-backup"),
            source_id=source_id,
            source_version=1,
            invalidated=True,
            reason="合成撤回（备份验证）",
            now=_NOW,
        )
        backup_dir = self.work_dir / "backup"
        restore_dir = self.work_dir / "restored"
        BackupService(self.service).create_backup(backup_dir, now=_NOW)
        report = BackupService(self.service).restore_backup(backup_dir, restore_dir)
        self.assertTrue(report.is_consistent)

        restored = KnowledgeService(StorageService(StoragePaths(data_dir=restore_dir)))
        # 差异清单、证据角色与来源失效状态都在恢复后保持一致。
        self.assertEqual(restored.read_body("k-1", 1).body, _BASE_BODY)
        self.assertEqual(restored.search_index().items, ())
        self.assertEqual(
            restored.search_index(include_invalidated=True).items[0].evidence_state, "invalidated"
        )
        self.assertEqual([(p.asset_id, p.revision) for p in restored.pending()], [("k-1", 2)])
        with StorageService(StoragePaths(data_dir=restore_dir)).open() as connection:
            changes = connection.raw.execute(
                "SELECT change_kind, anchor, basis FROM knowledge_candidate_change "
                "WHERE asset_id = 'k-1' AND revision = 2"
            ).fetchall()
            roles = connection.raw.execute(
                "SELECT role, note FROM knowledge_revision_source_role "
                "WHERE asset_id = 'k-1' AND revision = 1"
            ).fetchall()
            states = connection.raw.execute("SELECT state, reason FROM source_state").fetchall()
        self.assertEqual([tuple(row) for row in changes], [("added", "", "合成材料 B")])
        self.assertEqual([tuple(row) for row in roles], [("self_archive", "本条目正文自身的存档")])
        self.assertEqual([tuple(row) for row in states], [("invalidated", "合成撤回（备份验证）")])


class CliContractTest(_CandidateCase):
    """新命令的对外契约：单行 JSON、退出码、参数校验、正文不进命令行。"""

    def _write(self, name: str, text: str) -> Path:
        path = self.work_dir / name
        path.write_text(text, encoding="utf-8")
        return path

    def test_full_flow_over_the_real_cli(self) -> None:
        body = self._write("r1.md", _BASE_BODY)
        submitted = self.cli(
            "knowledge",
            "submit",
            "--asset-id",
            "k-cli",
            "--partition",
            "personal",
            "--origin",
            "faithful",
            "--title",
            "通勤偏好",
            "--summary",
            "合成通勤偏好",
            "--source-name",
            "合成材料 A",
            "--assertion-basis",
            "user_direct",
            "--verification-scope",
            "本机合成验证",
            "--body-file",
            str(body),
        )
        self.assertEqual(submitted.exit_code, EXIT_OK, submitted.stderr)
        self.assertTrue(submitted.json()["ok"])

        formal = self.cli("knowledge", "formal-text", "--asset-id", "k-cli")
        self.assertEqual(formal.exit_code, EXIT_OK, formal.stderr)
        formal_payload = formal.json()["formal"]
        assert isinstance(formal_payload, dict)
        self.assertEqual(formal_payload["revision"], 1)

        candidate_body = self._write("r2.md", _BASE_BODY + "补充：周五提前出门。\n")
        changes = self._write(
            "changes.json",
            json.dumps(
                [
                    {
                        "kind": "added",
                        "anchor": "",
                        "replacement": "补充：周五提前出门。",
                        "basis": "合成材料 B",
                    }
                ],
                ensure_ascii=False,
            ),
        )
        assembled = self.cli(
            "knowledge",
            "assemble-candidate",
            "--asset-id",
            "k-cli",
            "--body-file",
            str(candidate_body),
            "--changes-file",
            str(changes),
            "--expected-revision",
            "1",
        )
        self.assertEqual(assembled.exit_code, EXIT_OK, assembled.stderr)
        candidate = assembled.json()["candidate"]
        assert isinstance(candidate, dict)
        self.assertEqual(candidate["base_revision"], 1)
        self.assertIn("preserved_items", candidate)

        sources = self.cli("knowledge", "sources", "--asset-id", "k-cli", "--revision", "1")
        self.assertEqual(sources.exit_code, EXIT_OK, sources.stderr)

        invalidated = self.cli(
            "knowledge",
            "invalidate-source",
            "--source-id",
            "knowledge-source-k-cli",
            "--source-version",
            "1",
            "--reason",
            "合成材料已撤回",
        )
        self.assertEqual(invalidated.exit_code, EXIT_OK, invalidated.stderr)
        self.assertEqual(invalidated.json()["status"], "applied")

        affected = self.cli(
            "knowledge",
            "affected",
            "--source-id",
            "knowledge-source-k-cli",
            "--source-version",
            "1",
        )
        self.assertEqual(affected.exit_code, EXIT_OK, affected.stderr)
        rows = affected.json()["affected"]
        assert isinstance(rows, list)
        self.assertEqual([row["evidence_state"] for row in rows], ["invalidated"])

    def test_increment_only_candidate_fails_with_structured_error(self) -> None:
        body = self._write("r1.md", _BASE_BODY)
        self.cli(
            "knowledge",
            "submit",
            "--asset-id",
            "k-cli",
            "--partition",
            "personal",
            "--origin",
            "faithful",
            "--title",
            "T",
            "--summary",
            "S",
            "--source-name",
            "合成",
            "--body-file",
            str(body),
        )
        increment = self._write("inc.md", "只有增量。\n")
        changes = self._write(
            "changes.json",
            json.dumps(
                [{"kind": "added", "anchor": "", "replacement": "只有增量。", "basis": "合成"}],
                ensure_ascii=False,
            ),
        )
        result = self.cli(
            "knowledge",
            "assemble-candidate",
            "--asset-id",
            "k-cli",
            "--body-file",
            str(increment),
            "--changes-file",
            str(changes),
        )
        self.assertEqual(result.exit_code, EXIT_INVALID_INPUT)
        payload = result.json()
        self.assertFalse(payload["ok"])
        error = payload["error"]
        assert isinstance(error, dict)
        self.assertEqual(error["code"], "INVALID_INPUT")

    def test_malformed_changes_file_is_rejected(self) -> None:
        body = self._write("r1.md", _BASE_BODY)
        self.cli(
            "knowledge",
            "submit",
            "--asset-id",
            "k-cli",
            "--partition",
            "personal",
            "--origin",
            "faithful",
            "--title",
            "T",
            "--summary",
            "S",
            "--source-name",
            "合成",
            "--body-file",
            str(body),
        )
        bad = self._write("bad.json", "not json")
        result = self.cli(
            "knowledge",
            "assemble-candidate",
            "--asset-id",
            "k-cli",
            "--body-file",
            str(body),
            "--changes-file",
            str(bad),
        )
        self.assertEqual(result.exit_code, EXIT_INVALID_INPUT)
        error = result.json()["error"]
        assert isinstance(error, dict)
        self.assertEqual(error["code"], "INVALID_INPUT")

    def test_unknown_change_field_is_rejected(self) -> None:
        # 拼错的键会让「以为声明了依据」变成「没有声明」，必须拒绝而不是忽略。
        with self.assertRaises(InvalidInputError):
            parse_changes_payload(
                [{"kind": "added", "anchor": "", "replacement": "x", "basis": "y", "extra": 1}]
            )


class VersionMismatchTest(_CandidateCase):
    """实际建立 v12 合成库，验证旧版本读取、备份恢复与显式升级。"""

    def setUp(self) -> None:
        from experience_core.adapters.sqlite import schema
        from experience_core.adapters.sqlite.connection import connect_database, transaction
        from experience_core.application.writes import REGISTER_SOURCE_ACTION, WriteCoordinator

        self._temp = temp_work_dir()
        self.work_dir = self._temp.__enter__()
        self.data_dir = self.work_dir / "knowledge"
        self.service = StorageService(StoragePaths(data_dir=self.data_dir))
        self.knowledge = KnowledgeService(self.service)
        legacy_connection = connect_database(self.service.paths.database_path)
        try:
            schema.migrate(legacy_connection, applied_at=_NOW, target_version=12)
        finally:
            legacy_connection.close()
        WriteCoordinator(self.service).register_source(
            context=self.context(Capability.WRITE),
            key=IdempotencyKey("local-user", REGISTER_SOURCE_ACTION, "legacy-source"),
            source_id="knowledge-source-k-1",
            display_name="v12 合成材料",
            payload=_BASE_BODY.encode("utf-8"),
            now=_NOW,
        )
        # 旧版本夹具按其真实列写入，不能用新版本仓储再手工删列伪装成旧库。
        with self.service.open() as connection:
            with transaction(connection.raw):
                connection.raw.execute(
                    "INSERT INTO asset (asset_id, kind, created_at) VALUES (?, ?, ?)",
                    ("k-1", "knowledge", _NOW),
                )
                connection.raw.execute(
                    "INSERT INTO asset_revision "
                    "(asset_id, revision, statement, published_state, verification_state, "
                    "source_id, source_version, is_current, created_at) "
                    "VALUES (?, 1, ?, 'published', 'unverified', ?, 1, 1, ?)",
                    ("k-1", _BASE_BODY, "knowledge-source-k-1", _NOW),
                )
                connection.raw.execute(
                    "INSERT INTO asset_revision_source VALUES (?, 1, ?, 1)",
                    ("k-1", "knowledge-source-k-1"),
                )
                connection.raw.execute(
                    "INSERT INTO knowledge_entry VALUES (?, 'personal', 'active', ?, ?)",
                    ("k-1", _NOW, _NOW),
                )
                connection.raw.execute(
                    "INSERT INTO knowledge_revision_metadata VALUES (?, 1, ?, ?)",
                    ("k-1", "旧知识标题", "旧知识摘要"),
                )

    def test_older_database_is_reported_as_classified_error(self) -> None:
        # 旧库读取必须以分类错误报出（不再是裸 sqlite3.OperationalError）。
        result = self.cli("knowledge", "profile")
        self.assertEqual(result.exit_code, EXIT_STORAGE_FAILED, result.stdout or result.stderr)
        payload = result.json()
        self.assertFalse(payload["ok"])
        error = payload["error"]
        assert isinstance(error, dict)
        self.assertEqual(error["code"], "STORAGE_FAILED")
        # 提示可执行动作，而不只是「出错了」。
        self.assertIn("store init", str(error["message"]))

    def test_migrated_database_reads_normally_again(self) -> None:
        # 按提示执行迁移后恢复正常读取，且既有内容仍在。
        self.service.initialize(now=_NOW)
        items = self.knowledge.search_index().items
        self.assertEqual([item.asset_id for item in items], ["k-1"])

    def test_restore_of_older_backup_still_works(self) -> None:
        """用新代码恢复旧备份必须成功：那份备份往往正是唯一的恢复点。"""
        from experience_core.application.backup import BackupService

        backup_dir = self.work_dir / "old-backup"
        manifest = BackupService(self.service).create_backup(backup_dir, now=_NOW)
        self.assertEqual(manifest.schema_version, 12)
        self.assertNotIn("knowledge_candidate_change", manifest.counts)
        restore_dir = self.work_dir / "restored-old"
        report = BackupService(self.service).restore_backup(backup_dir, restore_dir)
        self.assertTrue(report.is_consistent)
        self.assertEqual(report.schema_version, 12)
        self.assertEqual(report.content_fingerprint, manifest.content_fingerprint)
        # 恢复出来的库可读（不强制要求最新版本）。
        restored = StorageService(StoragePaths(data_dir=restore_dir))
        with restored.open() as connection:
            rows = connection.raw.execute("SELECT count(*) FROM asset").fetchone()
            self.assertEqual(int(rows[0]), 1)
        restored.initialize(now=_NOW)
        body = KnowledgeService(restored).read_body("k-1", 1)
        self.assertEqual(body.body, _BASE_BODY)
        self.assertEqual(body.assertion_basis, "unknown")
        self.assertIsNone(body.verification_scope)
        # 升级恢复目录不推进原始库或备份版本。
        with self.service.open() as connection:
            self.assertEqual(connection.raw.execute("PRAGMA user_version").fetchone()[0], 12)


class SourceStateRecordTest(_CandidateCase):
    """来源状态记录的默认语义：没有记录即视为 active。"""

    def test_absent_record_reads_as_active(self) -> None:
        self.submit(asset_id="k-1", body=_BASE_BODY)
        with self.service.open() as connection:
            from experience_core.adapters.sqlite.knowledge import KnowledgeRepository

            repository = KnowledgeRepository(connection.raw)
            self.assertIsNone(repository.get_source_state("knowledge-source-k-1", 1))
            self.assertEqual(repository.count_source_states(), 0)
        self.assertEqual(self.knowledge.search_index().items[0].evidence_state, "current")

    def test_state_enum_round_trip(self) -> None:
        self.assertEqual(SourceState.ACTIVE.value, "active")
        self.assertEqual(SourceState.INVALIDATED.value, "invalidated")


if __name__ == "__main__":
    unittest.main()
