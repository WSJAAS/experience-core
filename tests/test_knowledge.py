"""共享知识库的端到端行为测试（仅用合成资料）。

覆盖任务书 §节点二 表里的每一项完成依据，并按功能分组：

- 分区：personal／general 各自独立检索，跨分区不会被默认结果混淆。
- 简介：由正式 personal／general 条目有界聚合，带 ID／修订依据，停用或待审不入简介。
- 索引优先：默认最多 5 条、响应**不含正文字段**、体积受预算约束、可稳定续查。
- 提交与查重：忠实无冲突自动入库；新推断／更正待审；同内容重提幂等、换内容重报冲突。
- 修订与维护：裁定批准另写正式修订、驳回保留待审证据、停用后检索与简介不再引用、
  发布中断不丢失原正式版本。
- 重启与恢复：重新打开库后状态一致；备份恢复后一致。

调用的是真实入口（``cli.main``）与真实应用用例，不是替身。
"""

from __future__ import annotations

import io
import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from experience_core.adapters.sqlite import schema
from experience_core.application.knowledge import (
    KnowledgeService,
    Profile,
    SubmitResult,
    serialize_response,
)
from experience_core.application.storage import StoragePaths, StorageService
from experience_core.cli import main
from experience_core.domain.candidates import CandidateChange
from experience_core.domain.knowledge import (
    CONTRACT_VERSION,
    INDEX_DEFAULT_LIMIT,
    INDEX_MAX_BYTES,
    PROFILE_MAX_BYTES,
    KnowledgeMetadata,
    KnowledgeOrigin,
    KnowledgePartition,
    ReviewDecision,
)
from experience_core.domain.storage import CandidateChangeKind, StatementType
from experience_core.domain.writes import Capability, IdempotencyKey, WriteContext
from experience_core.errors import (
    IdempotencyConflictError,
    InvalidInputError,
    PermissionDeniedError,
    RevisionConflictError,
)
from experience_core.exitcodes import EXIT_OK
from tests.support.temp_dirs import temp_work_dir

_NOW = "2026-09-21T00:00:00+00:00"


class _CliRun:
    def __init__(self, exit_code: int, stdout: str, stderr: str) -> None:
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr

    def json(self) -> dict[str, object]:
        """解析单行 JSON 输出；输出不是单个 JSON 对象时测试直接失败。"""
        lines = [line for line in self.stdout.splitlines() if line.strip()]
        if len(lines) != 1:
            raise AssertionError(f"期望单行 JSON，实际得到 {len(lines)} 行：{self.stdout!r}")
        parsed = json.loads(lines[0])
        if not isinstance(parsed, dict):
            raise AssertionError(f"期望 JSON 对象，实际得到 {type(parsed).__name__}")
        return parsed


def run_cli(argv: list[str]) -> _CliRun:
    """在隔离的 stdout/stderr 上运行真实入口，返回退出码与输出。

    ``argparse`` 在参数非法时抛 ``SystemExit``（而不是返回退出码），因此这里把它
    收成退出码——否则解析阶段的失败会让用例以异常告终，测不到「JSON 模式下仍有
    结构化错误」这一契约（Codex C1）。
    """
    out, err = io.StringIO(), io.StringIO()
    try:
        with (
            redirect_stdout(out),
            redirect_stderr(err),
            mock.patch.dict(os.environ, {}, clear=True),
        ):
            code = main(argv)
    except SystemExit as exc:
        code = int(exc.code) if isinstance(exc.code, int) else 2
    return _CliRun(code, out.getvalue(), err.getvalue())


def as_object(value: object) -> dict[str, object]:
    """把 JSON 取出的值收窄为对象；类型不符时测试直接失败。

    必要的一层：JSON 解析结果是 ``object``，若直接在断言里索引，写错字段名只会得到
    难以定位的 TypeError，而不是可读的失败信息。
    """
    if not isinstance(value, dict):
        raise AssertionError(f"期望 JSON 对象，实际得到 {type(value).__name__}")
    return value


def as_list(value: object) -> list[object]:
    """把 JSON 取出的值收窄为列表。"""
    if not isinstance(value, list):
        raise AssertionError(f"期望 JSON 数组，实际得到 {type(value).__name__}")
    return value


def as_text(value: object) -> str:
    """把 JSON 取出的值收窄为字符串。"""
    if not isinstance(value, str):
        raise AssertionError(f"期望 JSON 字符串，实际得到 {type(value).__name__}")
    return value


def as_int(value: object) -> int:
    """把 JSON 取出的值收窄为整数（``bool`` 不算整数）。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise AssertionError(f"期望 JSON 整数，实际得到 {type(value).__name__}")
    return value


def profile_items(profile: Profile, partition: str) -> list[dict[str, object]]:
    """从简介里取出指定分区的条目，逐项收窄为对象。"""
    for section in as_list(profile.to_json()["sections"]):
        raw = as_object(section)
        if raw["partition"] == partition:
            return [as_object(item) for item in as_list(raw["items"])]
    raise AssertionError(f"简介里没有分区 {partition}")


def replacement_changes(before: str, after: str) -> tuple[CandidateChange, ...]:
    """旧回归夹具明确声明全文更正；不从运行中读取的内容自动补造差异。"""
    return (CandidateChange(CandidateChangeKind.MODIFIED, before, after, "合成资料明确更正全文"),)


class _KnowledgeCase(unittest.TestCase):
    """共同基类：每个用例一个独立合成库。"""

    def setUp(self) -> None:
        self._temp = temp_work_dir()
        self.work_dir = self._temp.__enter__()
        self.data_dir = self.work_dir / "data"
        self.service = StorageService(StoragePaths(data_dir=self.data_dir))
        self.service.initialize(now=_NOW)
        self.knowledge = KnowledgeService(self.service)

    def tearDown(self) -> None:
        self._temp.__exit__(None, None, None)

    # ---- 便捷构造 ---------------------------------------------------------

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
        partition: KnowledgePartition = KnowledgePartition.PERSONAL,
        origin: KnowledgeOrigin = KnowledgeOrigin.FAITHFUL,
        title: str = "合成标题",
        summary: str = "合成摘要",
        body: str = "合成正文",
        tags: tuple[str, ...] = ("合成",),
        expected_revision: int | None = None,
        supersedes_revision: int | None = None,
        scope: str | None = None,
        statement_type: StatementType = StatementType.FACT,
        changes: tuple[CandidateChange, ...] = (),
        capabilities: tuple[Capability, ...] = (Capability.WRITE, Capability.INGEST),
    ) -> SubmitResult:
        """按给定参数提交一条合成知识。"""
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
            metadata=KnowledgeMetadata(title=title, summary=summary, tags=tags),
            body=body,
            source_display_name=f"合成来源 {title}",
            expected_revision=expected_revision,
            supersedes_revision=supersedes_revision,
            statement_type=statement_type,
            changes=changes,
            now=_NOW,
        )

    def cli(self, *argv: str) -> _CliRun:
        return run_cli([*argv, "--data-dir", str(self.data_dir), "--json"])


class PartitionTest(_KnowledgeCase):
    """分区是显式字段，两区独立检索。"""

    def test_partitions_are_isolated(self) -> None:
        self.submit(
            asset_id="k-personal-1",
            partition=KnowledgePartition.PERSONAL,
            title="个人偏好",
            summary="偏好上午开会",
        )
        self.submit(
            asset_id="k-general-1",
            partition=KnowledgePartition.GENERAL,
            title="通用技巧",
            summary="用 git switch 新建分支",
        )
        personal = self.knowledge.search_index(partition=KnowledgePartition.PERSONAL)
        general = self.knowledge.search_index(partition=KnowledgePartition.GENERAL)
        self.assertEqual([item.asset_id for item in personal.items], ["k-personal-1"])
        self.assertEqual([item.asset_id for item in general.items], ["k-general-1"])

    def test_unscoped_search_returns_both_partitions(self) -> None:
        self.submit(asset_id="k-personal-1", partition=KnowledgePartition.PERSONAL)
        self.submit(asset_id="k-general-1", partition=KnowledgePartition.GENERAL)
        page = self.knowledge.search_index()
        self.assertEqual(
            sorted(item.asset_id for item in page.items), ["k-general-1", "k-personal-1"]
        )

    def test_partition_cannot_be_changed_after_creation(self) -> None:
        self.submit(asset_id="k-1", partition=KnowledgePartition.PERSONAL)
        with self.assertRaises(InvalidInputError):
            self.submit(
                asset_id="k-1",
                partition=KnowledgePartition.GENERAL,
                expected_revision=1,
                scope="move-partition",
            )

    def test_partition_is_independent_of_tags(self) -> None:
        # 标签只辅助查找：写错标签不应改变条目所属分区。
        self.submit(
            asset_id="k-1",
            partition=KnowledgePartition.PERSONAL,
            tags=("general",),
        )
        page = self.knowledge.search_index(partition=KnowledgePartition.PERSONAL)
        self.assertEqual([item.asset_id for item in page.items], ["k-1"])
        general = self.knowledge.search_index(partition=KnowledgePartition.GENERAL)
        self.assertEqual(general.items, ())


class ProfileTest(_KnowledgeCase):
    """简介由正式条目有界聚合，保留依据。"""

    def test_profile_defaults_to_personal_only(self) -> None:
        # 回归（Codex R2）：简介是每轮对话的个人背景，默认不得混入 general。
        self.submit(
            asset_id="k-personal-1",
            partition=KnowledgePartition.PERSONAL,
            title="个人标题",
            summary="个人摘要",
        )
        self.submit(
            asset_id="k-general-1",
            partition=KnowledgePartition.GENERAL,
            title="通用标题",
            summary="通用摘要",
        )
        profile = self.knowledge.profile()
        by_partition = {
            as_text(section["partition"]): as_list(section["items"])
            for section in (as_object(raw) for raw in as_list(profile.to_json()["sections"]))
        }
        self.assertEqual(set(by_partition), {"personal"})
        personal_items = by_partition["personal"]
        self.assertEqual(len(personal_items), 1)
        first = as_object(personal_items[0])
        # 简介项必须能回查具体依据：ID 与修订号都在。
        self.assertEqual(first["asset_id"], "k-personal-1")
        self.assertEqual(first["revision"], 1)

    def test_profile_keeps_verification_and_statement_type(self) -> None:
        # 回归（Codex R2）：未验证标记与陈述类型必须随简介保留，否则模型会把未验证
        # 的推断当成确定事实。
        self.submit(
            asset_id="k-unverified",
            partition=KnowledgePartition.PERSONAL,
            origin=KnowledgeOrigin.FAITHFUL,
            statement_type=StatementType.PREFERENCE,
            title="偏好标题",
            summary="偏好摘要",
        )
        profile = self.knowledge.profile()
        first = profile_items(profile, "personal")[0]
        self.assertEqual(first["verification_state"], "unverified")
        self.assertEqual(first["statement_type"], "preference")

    def test_profile_can_include_general_when_explicitly_requested(self) -> None:
        # 显式请求仍然能拿到两区：默认范围收窄不等于能力被删除。
        self.submit(asset_id="k-personal-1", partition=KnowledgePartition.PERSONAL)
        self.submit(asset_id="k-general-1", partition=KnowledgePartition.GENERAL)
        profile = self.knowledge.profile(partitions=tuple(KnowledgePartition))
        by_partition = {
            as_text(as_object(raw)["partition"]): as_list(as_object(raw)["items"])
            for raw in as_list(profile.to_json()["sections"])
        }
        self.assertEqual(set(by_partition), {"personal", "general"})
        self.assertEqual(len(by_partition["general"]), 1)

    def test_profile_response_never_exceeds_the_declared_budget(self) -> None:
        # 回归（Codex 复验 P2）：简介预算原按**紧凑单项 JSON** 累计，漏掉分区包装、
        # 条目数组与 bytes_used 等开销，于是声明 3996 而真实响应 4260。摘要给足
        # 长度，使这一页确实触到预算边界，否则断言会退化为恒真。
        for index in range(12):
            self.submit(
                asset_id=f"p{index:03d}",
                title=f"p{index:03d}",
                summary="A" * 490,
                tags=(),
            )
        profile = self.knowledge.profile()
        response = serialize_response(
            {"contract_version": CONTRACT_VERSION, "profile": profile.to_json()}
        )
        actual = len(response.encode("utf-8"))
        self.assertLessEqual(
            actual,
            PROFILE_MAX_BYTES,
            f"实际响应 {actual} 字节，超过声明的 {PROFILE_MAX_BYTES}",
        )
        self.assertTrue(profile.truncated, "本用例需要确实触发预算截断")
        # 声明值应与真实值一致（同一套序列化），偏差只来自提取顺序。
        self.assertEqual(actual, profile.bytes_used)

    def test_profile_eight_kib_budget_keeps_long_unicode_item(self) -> None:
        # 用户将简介预算调为 8 KiB：原先超过 4 KiB 的合法单条应完整返回。
        title = "📅" * 200
        summary = "📝" * 500
        tags = tuple(chr(0x1F600 + index) * 40 for index in range(12))
        self.submit(asset_id="k-huge", title=title, summary=summary, tags=tags)
        profile = self.knowledge.profile()
        personal = profile_items(profile, "personal")
        self.assertEqual(len(personal), 1)
        self.assertEqual(personal[0]["asset_id"], "k-huge")
        self.assertEqual(personal[0]["title"], title)
        self.assertEqual(personal[0]["summary"], summary)
        self.assertEqual(set(as_list(personal[0]["tags"])), set(tags))
        response = serialize_response(
            {"contract_version": CONTRACT_VERSION, "profile": profile.to_json()}
        )
        actual = len(response.encode("utf-8"))
        self.assertEqual(profile.budget_bytes, 8192)
        self.assertGreater(actual, 4096)
        self.assertLessEqual(actual, 8192)
        self.assertEqual(profile.bytes_used, actual)
        self.assertFalse(profile.truncated)

    def test_profile_budget_reports_used_bytes_for_empty_library(self) -> None:
        # 空库也要如实给出体积：包装字段本身占字节，不能报 0。
        profile = self.knowledge.profile()
        response = serialize_response(
            {"contract_version": CONTRACT_VERSION, "profile": profile.to_json()}
        )
        self.assertEqual(len(response.encode("utf-8")), profile.bytes_used)
        self.assertGreater(profile.bytes_used, 0)
        self.assertFalse(profile.truncated)

    def test_profile_keeps_every_requested_partition_section(self) -> None:
        # 分区结构是契约的一部分：请求了 general 就必须有该分区（哪怕为空），
        # 否则调用方无法区分「该分区为空」与「该分区未请求」。
        self.submit(asset_id="k-personal-only", partition=KnowledgePartition.PERSONAL)
        profile = self.knowledge.profile(partitions=tuple(KnowledgePartition))
        sections = as_list(profile.to_json()["sections"])
        self.assertEqual(
            [as_text(as_object(raw)["partition"]) for raw in sections],
            ["personal", "general"],
        )
        general = as_object(sections[1])
        self.assertEqual(as_list(general["items"]), [])

    def test_profile_excludes_pending_and_retired(self) -> None:
        self.submit(asset_id="k-active", origin=KnowledgeOrigin.FAITHFUL, title="正式条目")
        self.submit(
            asset_id="k-pending",
            origin=KnowledgeOrigin.INFERENCE,
            title="待审推断",
            scope="pending-1",
        )
        self.submit(asset_id="k-retired", title="将被停用")

        profile = self.knowledge.profile()
        personal = profile_items(profile, "personal")
        self.assertEqual([item["asset_id"] for item in personal], ["k-active", "k-retired"])

        self.knowledge.set_state(
            context=self.context(Capability.WRITE),
            key=IdempotencyKey("local-user", "knowledge.retire", "retire-k-retired"),
            asset_id="k-retired",
            retired=True,
            now=_NOW,
        )
        profile_after = self.knowledge.profile()
        # 待审与停用都不再出现。
        self.assertEqual(
            [item["asset_id"] for item in profile_items(profile_after, "personal")],
            ["k-active"],
        )

    def test_profile_is_bounded(self) -> None:
        # 每条摘要给足以撑破预算的长度，验证「有界聚合」而不是「条目数恰好很少」。
        for index in range(30):
            self.submit(
                asset_id=f"k-many-{index:02d}",
                title=f"标题{index:02d}",
                summary=f"摘要{index:02d}" + "内容" * 120,
                body=f"正文{index:02d}",
                tags=("合成",),
            )
        profile = self.knowledge.profile()
        self.assertLessEqual(profile.bytes_used, PROFILE_MAX_BYTES)
        self.assertTrue(profile.truncated)
        rendered = json.dumps(profile.to_json(), ensure_ascii=False)
        self.assertNotIn("正文", rendered)


class IndexBudgetTest(_KnowledgeCase):
    """索引优先：默认 5 条、不含正文、体积有界、可续查。"""

    def _seed(self, count: int) -> None:
        for index in range(count):
            self.submit(
                asset_id=f"k-idx-{index:02d}",
                title=f"标题{index:02d}",
                summary=f"摘要{index:02d}",
                body=f"这是第 {index} 条的完整正文，索引里不应出现。" * 5,
            )

    def test_default_limit_is_five(self) -> None:
        self._seed(8)
        page = self.knowledge.search_index()
        self.assertEqual(len(page.items), INDEX_DEFAULT_LIMIT)
        self.assertEqual(INDEX_DEFAULT_LIMIT, 5)

    def test_index_never_contains_body_text(self) -> None:
        self._seed(3)
        page = self.knowledge.search_index()
        rendered = json.dumps(page.to_json(), ensure_ascii=False)
        # 正文的特征串不得出现在索引响应里——这是「不夹带全文」的直接证据。
        self.assertNotIn("完整正文，索引里不应出现", rendered)
        for item in page.items:
            self.assertNotIn("body", item.to_json())

    def test_index_response_is_within_budget(self) -> None:
        self._seed(20)
        page = self.knowledge.search_index(limit=50)
        self.assertLessEqual(page.bytes_used, INDEX_MAX_BYTES)

    def test_actual_serialized_response_never_exceeds_the_declared_budget(self) -> None:
        # 回归（Codex R3）：预算必须按**整份真实响应**计量。原先只累加紧凑单项 JSON，
        # 漏掉包装字段与续查令牌，导致声明 8192 而实际 8284。
        # 摘要给足长度，使这一页确实触到预算边界，否则断言会退化为恒真。
        for index in range(10):
            self.submit(
                asset_id=f"k-budget-{index:02d}",
                title=f"标题{index:02d}",
                summary="摘要" * 160,
                body=f"正文{index:02d}",
            )
        page = self.knowledge.search_index(limit=50)
        response = serialize_response(
            {"contract_version": CONTRACT_VERSION, "index": page.to_json()}
        )
        actual = len(response.encode("utf-8"))
        self.assertLessEqual(
            actual, INDEX_MAX_BYTES, f"实际响应 {actual} 字节，超过声明的 {INDEX_MAX_BYTES}"
        )
        # 声明值也应与真实值一致（同一套序列化），偏差只来自 byte_used 位数上界。
        self.assertLessEqual(actual - page.bytes_used, 3)

    def test_budget_truncation_still_allows_continuation(self) -> None:
        # 因预算被截断时，游标必须指回最后一个真正返回的条目，使被挡下的条目仍能被续到。
        for index in range(10):
            self.submit(
                asset_id=f"k-cont-{index:02d}",
                title=f"标题{index:02d}",
                summary="摘要" * 160,
                body=f"正文{index:02d}",
            )
        first = self.knowledge.search_index(limit=50)
        self.assertTrue(first.truncated, "本用例需要确实触发预算截断")
        self.assertIsNotNone(first.next_cursor)
        second = self.knowledge.search_index(limit=50, cursor=first.next_cursor)
        first_ids = {item.asset_id for item in first.items}
        second_ids = {item.asset_id for item in second.items}
        self.assertFalse(first_ids & second_ids, "续查不得重复返回")
        self.assertTrue(second_ids - first_ids, "续查应能拿到被预算挡下的条目")

    def test_cursor_pages_through_without_loss_or_duplication(self) -> None:
        self._seed(8)
        seen: list[str] = []
        cursor: str | None = None
        for _ in range(10):
            page = self.knowledge.search_index(limit=3, cursor=cursor)
            seen.extend(item.asset_id for item in page.items)
            cursor = page.next_cursor
            if cursor is None:
                break
        self.assertEqual(len(seen), len(set(seen)), f"续查出现重复：{seen}")
        self.assertEqual(set(seen), {f"k-idx-{index:02d}" for index in range(8)})

    def test_index_query_is_literal_substring(self) -> None:
        self._seed(3)
        hit = self.knowledge.search_index(query="摘要01")
        self.assertEqual([item.asset_id for item in hit.items], ["k-idx-01"])
        # 不存在的词返回空结果，是成功结果而不是错误。
        miss = self.knowledge.search_index(query="绝不存在的词")
        self.assertEqual(miss.items, ())

    def test_tag_filter(self) -> None:
        self.submit(asset_id="k-tagged", tags=("接口",))
        self.submit(asset_id="k-untagged", tags=("其他",), title="另一条")
        page = self.knowledge.search_index(tag="接口")
        self.assertEqual([item.asset_id for item in page.items], ["k-tagged"])

    def test_limit_above_maximum_is_rejected_not_silently_clamped(self) -> None:
        with self.assertRaises(InvalidInputError):
            self.knowledge.search_index(limit=999)

    def test_read_body_returns_selected_revision_only(self) -> None:
        self.submit(asset_id="k-body", body="第一版正文")
        result = self.knowledge.read_body("k-body", 1)
        self.assertEqual(result.body, "第一版正文")
        self.assertEqual(result.revision, 1)
        self.assertEqual(result.state, "active")


class SubmitRulesTest(_KnowledgeCase):
    """是否需要审核由规则推导，不接受载荷自报。"""

    def test_faithful_submission_is_published_directly(self) -> None:
        result = self.submit(asset_id="k-faithful", origin=KnowledgeOrigin.FAITHFUL)
        self.assertFalse(result.requires_review)
        page = self.knowledge.search_index()
        self.assertEqual([item.asset_id for item in page.items], ["k-faithful"])
        self.assertEqual(page.items[0].published_state, "published")

    def test_inference_submission_requires_review(self) -> None:
        result = self.submit(asset_id="k-inference", origin=KnowledgeOrigin.INFERENCE)
        self.assertTrue(result.requires_review)
        # 待审默认不出现在索引里。
        self.assertEqual(self.knowledge.search_index().items, ())
        pending = self.knowledge.pending()
        self.assertEqual([item.asset_id for item in pending], ["k-inference"])

    def test_correction_requires_review_even_with_review_capability(self) -> None:
        self.submit(asset_id="k-correct", body="原始内容")
        result = self.submit(
            asset_id="k-correct",
            origin=KnowledgeOrigin.CORRECTION,
            body="更正后的内容",
            title="更正",
            changes=replacement_changes("原始内容", "更正后的内容"),
            expected_revision=1,
            supersedes_revision=1,
            scope="correction-1",
            capabilities=(Capability.WRITE, Capability.INGEST, Capability.REVIEW),
        )
        # 即使持有 REVIEW 能力，更正也必须是待审提案。
        self.assertTrue(result.requires_review)

    def test_pending_revision_does_not_hide_published_content(self) -> None:
        # 这是「待审不能挤掉正式版」的核心回归：先有一条正式内容，再提交一条待审修订，
        # 默认索引里仍必须能看到原正式内容。
        self.submit(asset_id="k-both", body="正式版本内容")
        self.submit(
            asset_id="k-both",
            origin=KnowledgeOrigin.CORRECTION,
            body="候选更正内容",
            title="候选更正",
            changes=replacement_changes("正式版本内容", "候选更正内容"),
            expected_revision=1,
            supersedes_revision=1,
            scope="correction-k-both",
        )
        page = self.knowledge.search_index()
        self.assertEqual([item.asset_id for item in page.items], ["k-both"])
        self.assertEqual(page.items[0].revision, 1)
        self.assertEqual(page.items[0].published_state, "published")
        body = self.knowledge.read_body("k-both", page.items[0].revision)
        self.assertEqual(body.body, "正式版本内容")

    def test_stale_expected_revision_conflicts_and_keeps_existing(self) -> None:
        self.submit(asset_id="k-conflict", body="第一版")
        with self.assertRaises(RevisionConflictError):
            self.submit(
                asset_id="k-conflict",
                origin=KnowledgeOrigin.CORRECTION,
                body="基于错误基础版本的更正",
                expected_revision=99,
                supersedes_revision=99,
                scope="stale",
            )
        # 冲突后既有正式内容与索引都不受影响。
        page = self.knowledge.search_index()
        self.assertEqual([item.asset_id for item in page.items], ["k-conflict"])
        self.assertEqual(page.items[0].revision, 1)

    def test_same_content_resubmission_reuses_result(self) -> None:
        first = self.submit(asset_id="k-idem", body="同样的正文", scope="same")
        second = self.submit(asset_id="k-idem", body="同样的正文", scope="same")
        self.assertEqual(first.revision, second.revision)
        self.assertEqual(second.outcome.status.value, "reused")
        with self.service.open() as connection:
            count = connection.raw.execute("SELECT count(*) FROM asset_revision").fetchone()[0]
        self.assertEqual(count, 1, "同内容重提不应产生第二个修订")

    def test_different_body_with_same_key_conflicts(self) -> None:
        self.submit(asset_id="k-idem2", body="原始正文", scope="fixed-key")
        with self.assertRaises(IdempotencyConflictError):
            self.submit(asset_id="k-idem2", body="被换掉的正文", scope="fixed-key")

    def test_submit_without_write_capability_is_denied(self) -> None:
        with self.assertRaises(PermissionDeniedError):
            self.submit(asset_id="k-denied", capabilities=(Capability.READ,))

    def test_duplicate_candidates_are_reported(self) -> None:
        self.submit(asset_id="k-orig", summary="重复转述的同样摘要")
        result = self.submit(
            asset_id="k-dup",
            summary="重复转述的同样摘要",
            title="另一标题",
            scope="dup",
        )
        self.assertEqual([item["asset_id"] for item in result.duplicate_candidates], ["k-orig"])


class ReviewTest(_KnowledgeCase):
    """裁定：批准产生正式修订，驳回保留待审证据。"""

    def _pending_correction(self) -> None:
        self.submit(asset_id="k-rev", body="原始正式内容", title="原始标题")
        self.submit(
            asset_id="k-rev",
            origin=KnowledgeOrigin.CORRECTION,
            body="更正后的内容",
            title="更正标题",
            changes=replacement_changes("原始正式内容", "更正后的内容"),
            summary="更正摘要",
            expected_revision=1,
            supersedes_revision=1,
            scope="correction",
        )

    def test_approve_creates_new_published_revision_and_keeps_pending_evidence(self) -> None:
        self._pending_correction()
        result = self.knowledge.review(
            context=self.context(Capability.WRITE, Capability.REVIEW),
            key=IdempotencyKey("local-user", "knowledge.review", "approve-1"),
            asset_id="k-rev",
            revision=2,
            decision=ReviewDecision.APPROVED,
            reason="已核对来源材料",
            now=_NOW,
        )
        self.assertEqual(result.revision, 3)
        # 批准后索引指向新的正式修订，并且只出现一条。
        page = self.knowledge.search_index()
        self.assertEqual(len(page.items), 1)
        self.assertEqual(page.items[0].revision, 3)
        self.assertEqual(page.items[0].published_state, "published")
        body = self.knowledge.read_body("k-rev", 3)
        self.assertEqual(body.body, "更正后的内容")
        # 待审修订本身作为证据仍在，且旧正式修订也可回查。
        self.assertEqual(self.knowledge.read_body("k-rev", 2).published_state, "pending_review")
        self.assertEqual(self.knowledge.read_body("k-rev", 1).body, "原始正式内容")
        # 裁定后该候选不再出现在待审列表。
        self.assertEqual(self.knowledge.pending(), ())

    def test_reject_keeps_published_version_and_records_reason(self) -> None:
        self._pending_correction()
        self.knowledge.review(
            context=self.context(Capability.WRITE, Capability.REVIEW),
            key=IdempotencyKey("local-user", "knowledge.review", "reject-1"),
            asset_id="k-rev",
            revision=2,
            decision=ReviewDecision.REJECTED,
            reason="与来源不符",
            now=_NOW,
        )
        page = self.knowledge.search_index()
        self.assertEqual(page.items[0].revision, 1)
        self.assertEqual(self.knowledge.read_body("k-rev", 1).body, "原始正式内容")
        self.assertEqual(self.knowledge.pending(), ())
        with self.service.open() as connection:
            rows = connection.raw.execute(
                "SELECT decision, reason FROM knowledge_review_decision"
            ).fetchall()
        self.assertEqual(
            [(row["decision"], row["reason"]) for row in rows], [("rejected", "与来源不符")]
        )

    def test_review_requires_review_capability(self) -> None:
        self._pending_correction()
        with self.assertRaises(PermissionDeniedError):
            self.knowledge.review(
                context=self.context(Capability.WRITE, Capability.INGEST),
                key=IdempotencyKey("local-user", "knowledge.review", "denied"),
                asset_id="k-rev",
                revision=2,
                decision=ReviewDecision.APPROVED,
                reason="尝试越权",
                now=_NOW,
            )

    def test_second_decision_on_same_revision_is_rejected(self) -> None:
        self._pending_correction()
        self.knowledge.review(
            context=self.context(Capability.WRITE, Capability.REVIEW),
            key=IdempotencyKey("local-user", "knowledge.review", "first"),
            asset_id="k-rev",
            revision=2,
            decision=ReviewDecision.REJECTED,
            reason="第一次裁定",
            now=_NOW,
        )
        with self.assertRaises(InvalidInputError):
            self.knowledge.review(
                context=self.context(Capability.WRITE, Capability.REVIEW),
                key=IdempotencyKey("local-user", "knowledge.review", "second"),
                asset_id="k-rev",
                revision=2,
                decision=ReviewDecision.APPROVED,
                reason="第二次裁定",
                now=_NOW,
            )

    def test_review_blank_reason_is_rejected(self) -> None:
        self._pending_correction()
        with self.assertRaises(InvalidInputError):
            self.knowledge.review(
                context=self.context(Capability.WRITE, Capability.REVIEW),
                key=IdempotencyKey("local-user", "knowledge.review", "blank"),
                asset_id="k-rev",
                revision=2,
                decision=ReviewDecision.APPROVED,
                reason="   ",
                now=_NOW,
            )

    def test_successful_approval_is_reusable_with_the_same_key(self) -> None:
        # 回归（Codex S2）：成功批准后，同键原样重发必须复用结果，而不是报
        # 「已有裁定记录」。资格校验若发生在幂等查询之前，重试语义就断了。
        self._pending_correction()
        key = IdempotencyKey("local-user", "knowledge.review", "retry-key")
        first = self.knowledge.review(
            context=self.context(Capability.WRITE, Capability.REVIEW),
            key=key,
            asset_id="k-rev",
            revision=2,
            decision=ReviewDecision.APPROVED,
            reason="批准",
            now=_NOW,
        )
        second = self.knowledge.review(
            context=self.context(Capability.WRITE, Capability.REVIEW),
            key=key,
            asset_id="k-rev",
            revision=2,
            decision=ReviewDecision.APPROVED,
            reason="批准",
            now=_NOW,
        )
        self.assertEqual(first.outcome.status.value, "applied")
        self.assertEqual(second.outcome.status.value, "reused")
        self.assertEqual(second.revision, first.revision)
        # 复用不产生第二条正式修订。
        with self.service.open() as connection:
            published = connection.raw.execute(
                "SELECT count(*) FROM asset_revision "
                "WHERE asset_id = 'k-rev' AND published_state = 'published'"
            ).fetchone()[0]
        self.assertEqual(published, 2, "原正式版 + 批准产生的正式修订，共两条")

    def test_opposite_decisions_conflict_at_the_database(self) -> None:
        # 回归（Codex S3）：同一修订只能有一条裁定记录，这条不变量由唯一索引保证，
        # 而不只是靠事务外查询。这里直接踢数据库约束，证明它不是应用层「君子协定」。
        import sqlite3

        self._pending_correction()
        self.knowledge.review(
            context=self.context(Capability.WRITE, Capability.REVIEW),
            key=IdempotencyKey("local-user", "knowledge.review", "s3"),
            asset_id="k-rev",
            revision=2,
            decision=ReviewDecision.REJECTED,
            reason="先驳回",
            now=_NOW,
        )
        with self.service.open() as connection:
            indexes = {
                str(row[0])
                for row in connection.raw.execute(
                    "SELECT name FROM sqlite_master WHERE type='index'"
                )
            }
            self.assertIn("ux_knowledge_review_one_decision", indexes)
            with self.assertRaises(sqlite3.IntegrityError):
                connection.raw.execute(
                    "INSERT INTO knowledge_review_decision (decision_id, asset_id, revision, "
                    "decision, reason, decided_at, subject_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    ("dup", "k-rev", 2, "approved", "并发批准", _NOW, "local-user"),
                )

    def test_rejection_after_approval_is_rejected(self) -> None:
        # 同键之外的相反裁定也必须被拒，且不能改写既有裁定记录。
        self._pending_correction()
        self.knowledge.review(
            context=self.context(Capability.WRITE, Capability.REVIEW),
            key=IdempotencyKey("local-user", "knowledge.review", "a"),
            asset_id="k-rev",
            revision=2,
            decision=ReviewDecision.APPROVED,
            reason="批准",
            now=_NOW,
        )
        with self.assertRaises(InvalidInputError):
            self.knowledge.review(
                context=self.context(Capability.WRITE, Capability.REVIEW),
                key=IdempotencyKey("local-user", "knowledge.review", "b"),
                asset_id="k-rev",
                revision=2,
                decision=ReviewDecision.REJECTED,
                reason="改判驳回",
                now=_NOW,
            )
        with self.service.open() as connection:
            rows = connection.raw.execute(
                "SELECT decision FROM knowledge_review_decision "
                "WHERE asset_id = 'k-rev' AND revision = 2"
            ).fetchall()
        self.assertEqual([str(row[0]) for row in rows], ["approved"])


class EarlierPendingProposalTest(_KnowledgeCase):
    """回归（Codex R1）：较早的待审提案必须可见且可批准。"""

    def _two_proposals(self) -> None:
        self.submit(asset_id="k-multi", body="正式一")
        # 两个提案的全文基准均为正式一；版本竞争按最新候选分别使用 r1、r2。
        self.submit(
            asset_id="k-multi",
            origin=KnowledgeOrigin.INFERENCE,
            body="提案一",
            title="提案一",
            changes=replacement_changes("正式一", "提案一"),
            expected_revision=1,
            scope="p1",
        )
        self.submit(
            asset_id="k-multi",
            origin=KnowledgeOrigin.INFERENCE,
            body="提案二",
            title="提案二",
            changes=replacement_changes("正式一", "提案二"),
            expected_revision=2,
            scope="p2",
        )

    def test_all_undecided_proposals_are_listed(self) -> None:
        self._two_proposals()
        revisions = sorted(
            item.revision for item in self.knowledge.pending() if item.asset_id == "k-multi"
        )
        self.assertEqual(revisions, [2, 3], "两个未裁定提案都应可见，不能只显示最新的")

    def test_earlier_proposal_can_be_approved(self) -> None:
        self._two_proposals()
        result = self.knowledge.review(
            context=self.context(Capability.WRITE, Capability.REVIEW),
            key=IdempotencyKey("local-user", "knowledge.review", "approve-earlier"),
            asset_id="k-multi",
            revision=2,
            decision=ReviewDecision.APPROVED,
            reason="批准较早提案",
            now=_NOW,
        )
        self.assertEqual(self.knowledge.read_body("k-multi", result.revision).body, "提案一")
        # 另一个提案仍在待审，没有被这次批准吞掉。
        remaining = [
            item.revision for item in self.knowledge.pending() if item.asset_id == "k-multi"
        ]
        self.assertEqual(remaining, [3])

    def test_sequential_bases_are_enforced(self) -> None:
        # 以过时的基础提交必须冲突：第二个提案要用 r2 而不是 r1 作基础。
        self.submit(asset_id="k-seq", body="正式一")
        self.submit(
            asset_id="k-seq",
            origin=KnowledgeOrigin.INFERENCE,
            body="提案一",
            changes=replacement_changes("正式一", "提案一"),
            expected_revision=1,
            scope="s1",
        )
        with self.assertRaises(RevisionConflictError):
            self.submit(
                asset_id="k-seq",
                origin=KnowledgeOrigin.INFERENCE,
                body="提案二",
                expected_revision=1,
                scope="s2",
            )


class RetireTest(_KnowledgeCase):
    """停用后简介与检索不再引用，但历史可回查、可恢复。"""

    def test_retire_removes_from_index_and_profile_but_keeps_history(self) -> None:
        self.submit(asset_id="k-retire", title="待停用", summary="待停用摘要")
        self.knowledge.set_state(
            context=self.context(Capability.WRITE),
            key=IdempotencyKey("local-user", "knowledge.retire", "r1"),
            asset_id="k-retire",
            retired=True,
            now=_NOW,
        )
        self.assertEqual(self.knowledge.search_index().items, ())
        profile = self.knowledge.profile()
        self.assertEqual(profile_items(profile, "personal"), [])
        # 正文与历史仍可回查。
        body = self.knowledge.read_body("k-retire", 1)
        self.assertEqual(body.state, "retired")
        self.assertTrue(self.knowledge.history(asset_id="k-retire"))

    def test_include_retired_flag_still_finds_it(self) -> None:
        self.submit(asset_id="k-retire", title="待停用")
        self.knowledge.set_state(
            context=self.context(Capability.WRITE),
            key=IdempotencyKey("local-user", "knowledge.retire", "r1"),
            asset_id="k-retire",
            retired=True,
            now=_NOW,
        )
        page = self.knowledge.search_index(include_retired=True)
        self.assertEqual([item.asset_id for item in page.items], ["k-retire"])
        self.assertEqual(page.items[0].state, "retired")

    def test_restore_returns_it_to_index(self) -> None:
        self.submit(asset_id="k-restore", title="先停后恢复")
        for scope, retired in (("retire", True), ("restore", False)):
            self.knowledge.set_state(
                context=self.context(Capability.WRITE),
                key=IdempotencyKey("local-user", f"knowledge.{scope}", scope),
                asset_id="k-restore",
                retired=retired,
                now=_NOW,
            )
        page = self.knowledge.search_index()
        self.assertEqual([item.asset_id for item in page.items], ["k-restore"])
        self.assertEqual(page.items[0].state, "active")

    def test_retire_unknown_entry_is_rejected(self) -> None:
        with self.assertRaises(InvalidInputError):
            self.knowledge.set_state(
                context=self.context(Capability.WRITE),
                key=IdempotencyKey("local-user", "knowledge.retire", "missing"),
                asset_id="k-missing",
                retired=True,
                now=_NOW,
            )

    def test_retire_restore_retire_ends_retired(self) -> None:
        # 回归（Codex S1，P1）：「停用 → 恢复 → 再停用」必须真的再次停用。
        # 原先默认幂等范围固定为「操作＋条目」，第三次停用命中第一次的幂等记录被当成
        # 重试而静默跳过——返回成功但状态仍是启用，索引里仍查得到。
        self.submit(asset_id="k-cycle", title="循环停用")
        # 每次用不同键模拟「入口未提供 --idempotency-key 时的默认行为」：
        # CLI 的默认键含每次调用的唯一后缀，其效果与这里逐次换键一致。
        for index, retired in enumerate((True, False, True)):
            self.knowledge.set_state(
                context=self.context(Capability.WRITE),
                key=IdempotencyKey("local-user", "knowledge.retire", f"cycle-{index}"),
                asset_id="k-cycle",
                retired=retired,
                now=_NOW,
            )
        self.assertEqual(self.knowledge.search_index().items, (), "再次停用后不应出现在默认索引")
        retired_page = self.knowledge.search_index(include_retired=True)
        self.assertEqual([item.state for item in retired_page.items], ["retired"])
        self.assertEqual(self.knowledge.read_body("k-cycle", 1).state, "retired")

    def test_retire_with_same_explicit_key_is_reused(self) -> None:
        # 显式给出同一个键时，重复停用应当复用而不是重复写入（安全重试路径仍成立）。
        self.submit(asset_id="k-idem-state", title="幂等停用")
        key = IdempotencyKey("local-user", "knowledge.retire", "state-fixed")
        first = self.knowledge.set_state(
            context=self.context(Capability.WRITE),
            key=key,
            asset_id="k-idem-state",
            retired=True,
            now=_NOW,
        )
        second = self.knowledge.set_state(
            context=self.context(Capability.WRITE),
            key=key,
            asset_id="k-idem-state",
            retired=True,
            now=_NOW,
        )
        self.assertEqual(first.status.value, "applied")
        self.assertEqual(second.status.value, "reused")

    def test_history_includes_retire_event_not_only_revisions(self) -> None:
        # 回归：停用事件记为 ASSET 主体，修订事件记为 REVISION 主体，两者 subject_id
        # 相同。若历史只查 REVISION，停用就会查不到——「管了但查不到」比没有审计更糟。
        self.submit(asset_id="k-hist", title="历史标题")
        self.knowledge.set_state(
            context=self.context(Capability.WRITE),
            key=IdempotencyKey("local-user", "knowledge.retire", "hist-retire"),
            asset_id="k-hist",
            retired=True,
            now=_NOW,
        )
        actions = [event["action"] for event in self.knowledge.history(asset_id="k-hist")]
        self.assertIn("knowledge.retire", actions)
        self.assertIn("asset.publish", actions)


class PublishInterruptionTest(_KnowledgeCase):
    """发布中断不丢失原正式版本。

    任务书要求「重复提交和发布中断不丢失原正式版」。中断的注入点是审计事件写入：
    它与修订、幂等记录**同一事务**，因此让它抛错就能真实模拟「提交过程中途失败」，
    而不是靠伪造一个假的存储状态。若要核对的是「原正式版还在」，就必须在**已经有
    正式版**之后再触发中断，否则断言会退化为恒真。
    """

    def _approve_pending(self, asset_id: str) -> int:
        """把某条目当前的待审修订批准，返回新的正式修订号。

        幂等范围按「该条目被裁定的那个修订」派生，使同一用例里连续裁定不同修订时
        不会撞上同一个幂等键（同键异载荷会被正确地判为冲突）。
        """
        pending = [item for item in self.knowledge.pending() if item.asset_id == asset_id]
        self.assertTrue(pending, f"{asset_id} 没有待审修订可供裁定")
        revision = pending[0].revision
        result = self.knowledge.review(
            context=self.context(Capability.WRITE, Capability.REVIEW),
            key=IdempotencyKey("local-user", "knowledge.review", f"approve-{asset_id}-r{revision}"),
            asset_id=asset_id,
            revision=revision,
            decision=ReviewDecision.APPROVED,
            reason="中断测试用裁定",
            now=_NOW,
        )
        return result.revision

    def test_interrupted_publish_keeps_previous_published_revision(self) -> None:
        from experience_core.adapters.sqlite.repository import AuditRepository
        from experience_core.errors import StorageFailedError

        self.submit(asset_id="k-int", body="原始正式内容", title="原始标题")
        self.submit(
            asset_id="k-int",
            origin=KnowledgeOrigin.INFERENCE,
            body="候选内容",
            title="候选标题",
            changes=replacement_changes("原始正式内容", "候选内容"),
            expected_revision=1,
            scope="pending-1",
        )
        # 首次批准成功，得到 r3 作为「当前正式版」。
        published = self._approve_pending("k-int")
        self.assertGreater(published, 1)

        # 再提交一个待审修订，然后在批准它时注入审计失败。
        self.submit(
            asset_id="k-int",
            origin=KnowledgeOrigin.CORRECTION,
            body="第二次候选内容",
            title="第二次候选标题",
            changes=replacement_changes("候选内容", "第二次候选内容"),
            expected_revision=published,
            supersedes_revision=published,
            scope="pending-2",
        )
        candidate = [item for item in self.knowledge.pending() if item.asset_id == "k-int"][0]
        with (
            mock.patch.object(
                AuditRepository, "add_event", side_effect=StorageFailedError("synthetic")
            ),
            self.assertRaises(StorageFailedError),
        ):
            self.knowledge.review(
                context=self.context(Capability.WRITE, Capability.REVIEW),
                key=IdempotencyKey("local-user", "knowledge.review", "interrupted"),
                asset_id="k-int",
                revision=candidate.revision,
                decision=ReviewDecision.APPROVED,
                reason="这次会因为审计失败而中断",
                now=_NOW,
            )

        # 中断后：原正式版本仍是 current，索引只指向它，正文未变。
        page = self.knowledge.search_index()
        rows = [item for item in page.items if item.asset_id == "k-int"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].revision, published)
        self.assertEqual(rows[0].published_state, "published")
        self.assertTrue(rows[0].is_current)
        self.assertEqual(self.knowledge.read_body("k-int", published).body, "候选内容")

    def test_interrupted_review_leaves_no_decision_record(self) -> None:
        from experience_core.adapters.sqlite.repository import AuditRepository
        from experience_core.errors import StorageFailedError

        self.submit(asset_id="k-int2", body="原始内容")
        self.submit(
            asset_id="k-int2",
            origin=KnowledgeOrigin.INFERENCE,
            body="候选内容",
            changes=replacement_changes("原始内容", "候选内容"),
            expected_revision=1,
            scope="pending",
        )
        candidate = [item for item in self.knowledge.pending() if item.asset_id == "k-int2"][0]
        with (
            mock.patch.object(
                AuditRepository, "add_event", side_effect=StorageFailedError("synthetic")
            ),
            self.assertRaises(StorageFailedError),
        ):
            self.knowledge.review(
                context=self.context(Capability.WRITE, Capability.REVIEW),
                key=IdempotencyKey("local-user", "knowledge.review", "interrupted-2"),
                asset_id="k-int2",
                revision=candidate.revision,
                decision=ReviewDecision.APPROVED,
                reason="因审计失败中断",
                now=_NOW,
            )
        # 中断必须整体回滚：既没有留下裁定记录，待审修订也仍可被重新裁定。
        with self.service.open() as connection:
            decisions = connection.raw.execute(
                "SELECT count(*) FROM knowledge_review_decision"
            ).fetchone()[0]
        self.assertEqual(decisions, 0, "中断后不应留下裁定记录")
        self.assertTrue(
            [item for item in self.knowledge.pending() if item.asset_id == "k-int2"],
            "中断后待审修订应仍可被发现并重新裁定",
        )
        # 重新裁定应当成功，说明中断没有把该修订变成不可恢复的状态。
        self._approve_pending("k-int2")
        self.assertEqual(self.knowledge.pending(), ())

    def test_interrupted_first_publish_leaves_no_half_written_entry(self) -> None:
        from experience_core.adapters.sqlite.repository import AuditRepository
        from experience_core.errors import StorageFailedError

        with (
            mock.patch.object(
                AuditRepository, "add_event", side_effect=StorageFailedError("synthetic")
            ),
            self.assertRaises(StorageFailedError),
        ):
            self.submit(asset_id="k-int3", body="首次提交会中断")
        # 首次提交整体回滚：索引里没有条目，也没有半写的元信息或修订。
        self.assertEqual(self.knowledge.search_index().items, ())
        with self.service.open() as connection:
            revisions = connection.raw.execute(
                "SELECT count(*) FROM asset_revision WHERE asset_id = 'k-int3'"
            ).fetchone()[0]
            metadata = connection.raw.execute(
                "SELECT count(*) FROM knowledge_revision_metadata WHERE asset_id = 'k-int3'"
            ).fetchone()[0]
            entries = connection.raw.execute(
                "SELECT count(*) FROM knowledge_entry WHERE asset_id = 'k-int3'"
            ).fetchone()[0]
        self.assertEqual((revisions, metadata, entries), (0, 0, 0))

    def test_interrupted_approval_does_not_strand_the_candidate(self) -> None:
        """回归：批准必须与裁定留痕同事务，否则会留下不可达的孤儿修订。

        这条用例专门打在「第二次 add_event 才失败」上——即新正式修订已经写入、而裁定
        留痕写入失败。修复前该状态会让新修订成为 current、留痕缺失，且被裁定的待审
        修订因为不再是最大修订而从 ``list_pending`` 消失，既不能批准也不能驳回，重试
        又因幂等而永不补齐。修复后两者同一事务，中断必须整体回滚。
        """
        from experience_core.adapters.sqlite.repository import AuditRepository
        from experience_core.errors import StorageFailedError

        self.submit(asset_id="k-strand", body="正式一")
        self.submit(
            asset_id="k-strand",
            origin=KnowledgeOrigin.INFERENCE,
            body="候选一",
            changes=replacement_changes("正式一", "候选一"),
            expected_revision=1,
            scope="p1",
        )
        published = self._approve_pending("k-strand")
        self.submit(
            asset_id="k-strand",
            origin=KnowledgeOrigin.CORRECTION,
            body="候选二",
            changes=replacement_changes("候选一", "候选二"),
            expected_revision=published,
            supersedes_revision=published,
            scope="p2",
        )
        candidate = [item for item in self.knowledge.pending() if item.asset_id == "k-strand"][0]

        real_add_event = AuditRepository.add_event
        calls = {"n": 0}

        def flaky_add_event(repository: AuditRepository, record: object) -> None:
            """只让本事务的第二个事件失败：修订已写入，留痕写入失败。"""
            calls["n"] += 1
            if calls["n"] >= 2:
                raise StorageFailedError("synthetic: decision audit failed")
            real_add_event(repository, record)  # type: ignore[arg-type]

        with (
            mock.patch.object(AuditRepository, "add_event", flaky_add_event),
            self.assertRaises(StorageFailedError),
        ):
            self.knowledge.review(
                context=self.context(Capability.WRITE, Capability.REVIEW),
                key=IdempotencyKey("local-user", "knowledge.review", "strand"),
                asset_id="k-strand",
                revision=candidate.revision,
                decision=ReviewDecision.APPROVED,
                reason="这次会在留痕阶段中断",
                now=_NOW,
            )

        # 中断后：没有产生新正式修订，原正式版仍是 current。
        rows = [item for item in self.knowledge.search_index().items if item.asset_id == "k-strand"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].revision, published)
        # 被裁定的候选仍可被发现并重新裁定——这是修复前丢失的那一步。
        still_pending = [item for item in self.knowledge.pending() if item.asset_id == "k-strand"]
        self.assertEqual([item.revision for item in still_pending], [candidate.revision])
        # 重新裁定应当成功，且这次留痕与修订都在。
        recovered = self._approve_pending("k-strand")
        self.assertGreater(recovered, published)
        self.assertEqual(self.knowledge.pending(), ())
        self.assertEqual(self.knowledge.read_body("k-strand", recovered).body, "候选二")
        with self.service.open() as connection:
            decisions = connection.raw.execute(
                "SELECT count(*) FROM knowledge_review_decision WHERE asset_id = 'k-strand'"
            ).fetchone()[0]
        self.assertEqual(decisions, 2, "两次成功裁定各留一条痕；中断的那次不留痕")


class PersistenceTest(_KnowledgeCase):
    """重启与备份恢复后状态一致。"""

    def test_state_survives_reopen(self) -> None:
        self.submit(asset_id="k-persist", title="持久化标题", summary="持久化摘要")
        self.submit(
            asset_id="k-persist-pending",
            origin=KnowledgeOrigin.INFERENCE,
            title="待审标题",
            scope="pending-persist",
        )
        self.knowledge.set_state(
            context=self.context(Capability.WRITE),
            key=IdempotencyKey("local-user", "knowledge.retire", "persist-retire"),
            asset_id="k-persist",
            retired=True,
            now=_NOW,
        )
        # 重新打开一个新服务实例，模拟进程重启。
        reopened = KnowledgeService(StorageService(StoragePaths(data_dir=self.data_dir)))
        self.assertEqual(reopened.search_index().items, ())
        self.assertEqual([item.asset_id for item in reopened.pending()], ["k-persist-pending"])
        self.assertEqual(reopened.read_body("k-persist", 1).state, "retired")

    def test_fresh_schema_is_latest_and_consistent(self) -> None:
        # 全新初始化应完成当前全部迁移；固定旧版本夹具另行验证。
        self.service.verify_consistency()
        with self.service.open() as connection:
            self.assertEqual(
                schema.read_schema_version(connection.raw), schema.LATEST_SCHEMA_VERSION
            )

    def test_backup_and_restore_preserves_knowledge_state(self) -> None:
        from experience_core.application.backup import BackupService

        self.submit(asset_id="k-backup", title="备份标题", summary="备份摘要")
        self.submit(
            asset_id="k-backup-pending",
            origin=KnowledgeOrigin.INFERENCE,
            scope="backup-pending",
        )
        backup_dir = self.work_dir / "backup"
        BackupService(self.service).create_backup(backup_dir, now=_NOW)

        restore_dir = self.work_dir / "restored"
        BackupService(self.service).restore_backup(backup_dir, restore_dir)

        restored = KnowledgeService(StorageService(StoragePaths(data_dir=restore_dir)))
        self.assertEqual([item.asset_id for item in restored.search_index().items], ["k-backup"])
        self.assertEqual([item.asset_id for item in restored.pending()], ["k-backup-pending"])
        self.assertEqual(restored.read_body("k-backup", 1).title, "备份标题")


class CliContractTest(_KnowledgeCase):
    """CLI 契约：结构化输出、退出码、能力边界。"""

    def test_search_index_emits_single_json_object(self) -> None:
        self.submit(asset_id="k-cli", title="命令行标题", summary="命令行摘要")
        result = self.cli("knowledge", "search-index")
        self.assertEqual(result.exit_code, EXIT_OK)
        payload = result.json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["contract_version"], CONTRACT_VERSION)
        index = payload["index"]
        assert isinstance(index, dict)
        items = index["items"]
        assert isinstance(items, list)
        self.assertEqual(len(items), 1)
        self.assertNotIn("body", json.dumps(payload, ensure_ascii=False))

    def test_profile_command(self) -> None:
        self.submit(asset_id="k-cli-profile", title="简介标题", summary="简介摘要")
        payload = self.cli("knowledge", "profile").json()
        profile = payload["profile"]
        assert isinstance(profile, dict)
        sections = profile["sections"]
        assert isinstance(sections, list)
        # 默认只聚合 personal（Codex R2）：general 需显式 --partition 请求。
        self.assertEqual({section["partition"] for section in sections}, {"personal"})

    def test_read_body_command(self) -> None:
        self.submit(asset_id="k-cli-body", body="命令行正文内容")
        payload = self.cli(
            "knowledge", "read-body", "--asset-id", "k-cli-body", "--revision", "1"
        ).json()
        body = payload["body"]
        assert isinstance(body, dict)
        self.assertEqual(body["body"], "命令行正文内容")

    def test_submit_from_file_then_read_back(self) -> None:
        body_file = self.work_dir / "body.md"
        body_file.write_text("从文件读取的合成正文", encoding="utf-8")
        payload = self.cli(
            "knowledge",
            "submit",
            "--asset-id",
            "k-cli-submit",
            "--partition",
            "general",
            "--origin",
            "faithful",
            "--title",
            "文件提交标题",
            "--summary",
            "文件提交摘要",
            "--tag",
            "接口",
            "--source-name",
            "合成材料",
            "--body-file",
            str(body_file),
        ).json()
        submit = payload["submit"]
        assert isinstance(submit, dict)
        self.assertFalse(submit["requires_review"])
        self.assertEqual(submit["revision"], 1)
        read = self.cli(
            "knowledge", "read-body", "--asset-id", "k-cli-submit", "--revision", "1"
        ).json()
        body = read["body"]
        assert isinstance(body, dict)
        self.assertEqual(body["body"], "从文件读取的合成正文")
        self.assertEqual(body["partition"], "general")

    def test_inference_submit_reports_pending_and_is_hidden_from_index(self) -> None:
        body_file = self.work_dir / "body.md"
        body_file.write_text("推断出的合成内容", encoding="utf-8")
        payload = self.cli(
            "knowledge",
            "submit",
            "--asset-id",
            "k-cli-inference",
            "--partition",
            "personal",
            "--origin",
            "inference",
            "--title",
            "推断标题",
            "--summary",
            "推断摘要",
            "--source-name",
            "合成材料",
            "--body-file",
            str(body_file),
        ).json()
        submit = payload["submit"]
        assert isinstance(submit, dict)
        self.assertTrue(submit["requires_review"])
        index = self.cli("knowledge", "search-index").json()["index"]
        assert isinstance(index, dict)
        self.assertEqual(index["items"], [])
        pending = self.cli("knowledge", "list-pending").json()["pending"]
        assert isinstance(pending, list)
        self.assertEqual([item["asset_id"] for item in pending], ["k-cli-inference"])

    def test_review_approve_via_cli(self) -> None:
        body_file = self.work_dir / "body.md"
        body_file.write_text("候选内容", encoding="utf-8")
        self.cli(
            "knowledge",
            "submit",
            "--asset-id",
            "k-cli-review",
            "--partition",
            "personal",
            "--origin",
            "inference",
            "--title",
            "候选标题",
            "--summary",
            "候选摘要",
            "--source-name",
            "合成材料",
            "--body-file",
            str(body_file),
        )
        payload = self.cli(
            "knowledge",
            "review",
            "--asset-id",
            "k-cli-review",
            "--revision",
            "1",
            "--decision",
            "approved",
            "--reason",
            "已核对",
        ).json()
        review = payload["review"]
        assert isinstance(review, dict)
        self.assertEqual(review["revision"], 2)
        index = self.cli("knowledge", "search-index").json()["index"]
        assert isinstance(index, dict)
        items = index["items"]
        assert isinstance(items, list)
        self.assertEqual(items[0]["revision"], 2)
        self.assertEqual(items[0]["published_state"], "published")

    def test_retire_and_restore_via_cli(self) -> None:
        self.submit(asset_id="k-cli-retire")
        self.cli("knowledge", "retire", "--asset-id", "k-cli-retire")
        index = self.cli("knowledge", "search-index").json()["index"]
        assert isinstance(index, dict)
        self.assertEqual(index["items"], [])
        self.cli("knowledge", "restore", "--asset-id", "k-cli-retire")
        index_back = self.cli("knowledge", "search-index").json()["index"]
        assert isinstance(index_back, dict)
        self.assertEqual(len(index_back["items"]), 1)

    def test_cli_retire_restore_retire_actually_retires(self) -> None:
        # 回归（Codex S1，P1，实际 CLI 路径）：验证入口的默认幂等键不会把「再次停用」
        # 当成上一次的重试而静默跳过。
        self.submit(asset_id="k-cli-cycle", title="入口循环停用")
        retire = ("knowledge", "retire", "--asset-id", "k-cli-cycle")
        restore = ("knowledge", "restore", "--asset-id", "k-cli-cycle")
        first = self.cli(*retire)
        self.assertEqual(first.json()["status"], "applied")
        self.assertEqual(self.cli(*restore).json()["status"], "applied")
        again = self.cli(*retire)
        self.assertEqual(again.json()["status"], "applied", "再次停用必须真的执行")
        page = self.cli("knowledge", "search-index").json()["index"]
        assert isinstance(page, dict)
        self.assertEqual(page["items"], [], "再次停用后默认索引应为空")
        with_retired = self.cli("knowledge", "search-index", "--include-retired").json()["index"]
        assert isinstance(with_retired, dict)
        items = with_retired["items"]
        assert isinstance(items, list)
        self.assertEqual([item["state"] for item in items], ["retired"])

    def test_parser_error_is_structured_in_json_mode(self) -> None:
        # 回归（Codex C1）：argparse 在参数解析阶段失败时也必须给出结构化错误，
        # 不能只把 usage 写到 stderr 而让 stdout 为空——那会让调用方无法取得错误类型。
        result = self.cli("knowledge", "search-index", "--partition", "unknown")
        self.assertNotEqual(result.exit_code, EXIT_OK)
        payload = result.json()
        self.assertFalse(payload["ok"])
        error = as_object(payload["error"])
        self.assertEqual(error["code"], "INVALID_INPUT")
        self.assertTrue(as_text(error["message"]))

    def test_parser_error_for_missing_required_argument_is_structured(self) -> None:
        result = self.cli("knowledge", "read-body", "--asset-id", "k-any")
        self.assertNotEqual(result.exit_code, EXIT_OK)
        payload = result.json()
        self.assertFalse(payload["ok"])
        self.assertEqual(as_object(payload["error"])["code"], "INVALID_INPUT")

    def test_history_command(self) -> None:
        self.submit(asset_id="k-cli-history", body="历史正文")
        payload = self.cli("knowledge", "history", "--asset-id", "k-cli-history").json()
        history = payload["history"]
        assert isinstance(history, list)
        self.assertTrue(history)
        self.assertEqual(history[0]["revision"], 1)

    def test_error_is_structured_with_nonzero_exit_code(self) -> None:
        payload_result = self.cli(
            "knowledge", "read-body", "--asset-id", "k-absent", "--revision", "1"
        )
        self.assertNotEqual(payload_result.exit_code, EXIT_OK)
        payload = payload_result.json()
        self.assertFalse(payload["ok"])
        error = payload["error"]
        assert isinstance(error, dict)
        self.assertEqual(error["code"], "INVALID_INPUT")
        self.assertTrue(error["message"])

    def test_invalid_limit_is_rejected(self) -> None:
        result = self.cli("knowledge", "search-index", "--limit", "9999")
        self.assertNotEqual(result.exit_code, EXIT_OK)
        self.assertEqual(as_text(as_object(result.json()["error"])["code"]), "INVALID_INPUT")

    def test_history_does_not_expose_body(self) -> None:
        self.submit(asset_id="k-cli-hist2", body="历史里不应出现的正文特征串")
        payload = self.cli("knowledge", "history", "--asset-id", "k-cli-hist2").json()
        rendered = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn("历史里不应出现的正文特征串", rendered)

    def test_submit_rejects_missing_body_file(self) -> None:
        result = self.cli(
            "knowledge",
            "submit",
            "--asset-id",
            "k-missing-file",
            "--partition",
            "personal",
            "--origin",
            "faithful",
            "--title",
            "标题",
            "--summary",
            "摘要",
            "--source-name",
            "来源",
            "--body-file",
            str(self.work_dir / "absent.md"),
        )
        self.assertNotEqual(result.exit_code, EXIT_OK)
        self.assertEqual(as_text(as_object(result.json()["error"])["code"]), "INVALID_INPUT")


class DomainValidationTest(unittest.TestCase):
    """输入校验的边界（不依赖数据库）。"""

    def test_asset_id_rejects_cursor_separator(self) -> None:
        # 续查令牌用 '|' 分隔，ID 允许它会让令牌产生歧义。
        from experience_core.domain.knowledge import require_asset_id

        with self.assertRaises(InvalidInputError):
            require_asset_id("bad|id")

    def test_asset_id_rejects_non_ascii_leading_digit(self) -> None:
        from experience_core.domain.knowledge import require_asset_id

        with self.assertRaises(InvalidInputError):
            require_asset_id("-leading")
        with self.assertRaises(InvalidInputError):
            require_asset_id("中文ID")

    def test_metadata_requires_title_and_summary(self) -> None:
        with self.assertRaises(InvalidInputError):
            KnowledgeMetadata(title="   ", summary="摘要")
        with self.assertRaises(InvalidInputError):
            KnowledgeMetadata(title="标题", summary="   ")

    def test_truncate_text_keeps_utf8_boundary(self) -> None:
        from experience_core.domain.knowledge import truncate_text

        text, truncated = truncate_text("汉字" * 10, max_bytes=7)
        self.assertTrue(truncated)
        # 7 字节落在一个三字节汉字的中间，必须回退到完整字符边界，而不是留下半个字节。
        self.assertLessEqual(len(text.encode("utf-8")), 7)
        self.assertEqual(text, "汉字")
        # 恰好落在边界上时不回退。
        exact, exact_truncated = truncate_text("汉字" * 10, max_bytes=6)
        self.assertTrue(exact_truncated)
        self.assertEqual(exact, "汉字")

    def test_requires_review_rule(self) -> None:
        from experience_core.domain.knowledge import requires_review

        self.assertFalse(requires_review(origin=KnowledgeOrigin.FAITHFUL, supersedes_revision=None))
        self.assertTrue(requires_review(origin=KnowledgeOrigin.INFERENCE, supersedes_revision=None))
        self.assertTrue(
            requires_review(origin=KnowledgeOrigin.CORRECTION, supersedes_revision=None)
        )
        self.assertTrue(requires_review(origin=KnowledgeOrigin.FAITHFUL, supersedes_revision=3))

    def test_statement_type_is_recorded(self) -> None:
        with temp_work_dir() as work_dir:
            data_dir = Path(work_dir) / "data"
            service = StorageService(StoragePaths(data_dir=data_dir))
            service.initialize(now=_NOW)
            knowledge = KnowledgeService(service)
            knowledge.submit(
                context=WriteContext(
                    subject_id="local-user",
                    capabilities=frozenset({Capability.WRITE, Capability.INGEST}),
                    trace_id="t",
                ),
                key=IdempotencyKey("local-user", "knowledge.submit", "type"),
                asset_id="k-type",
                partition=KnowledgePartition.PERSONAL,
                origin=KnowledgeOrigin.FAITHFUL,
                metadata=KnowledgeMetadata(title="偏好", summary="偏好摘要"),
                body="偏好正文",
                source_display_name="合成来源",
                statement_type=StatementType.PREFERENCE,
                now=_NOW,
            )
            page = knowledge.search_index()
            self.assertEqual(page.items[0].statement_type, "preference")


if __name__ == "__main__":
    unittest.main()
