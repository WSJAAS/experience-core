"""记忆四：DSH 主题标签整理、旧条目发现与正文回退、总结来源追溯的组合回归。

只用独立合成材料与临时库；不读取正式数据根，不调用模型。
每个用例先让「旧行为」可复现，再断言修复后的结果，避免用例在没有缺陷时也通过。
"""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from experience_core.adapters.sqlite.connection import transaction
from experience_core.application.backup import BackupService
from experience_core.application.storage import StoragePaths, StorageService
from experience_core.cli import main
from tests.support.temp_dirs import temp_work_dir


def _object(value: object) -> dict[str, object]:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise AssertionError("CLI 应返回 JSON 对象")
    return {key: item for key, item in value.items()}


def _array(value: object) -> list[object]:
    if not isinstance(value, list):
        raise AssertionError("CLI 应返回 JSON 数组")
    return list(value)


def _text(value: object) -> str:
    if not isinstance(value, str):
        raise AssertionError("字段应为文字")
    return value


def _integer(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise AssertionError("字段应为整数")
    return value


class KnowledgeTopologyCliTest(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = temp_work_dir()
        self.work_dir: Path = self._temp.__enter__()
        self.data_dir = self.work_dir / "拓扑合成库"
        StorageService(StoragePaths(self.data_dir)).initialize()

    def tearDown(self) -> None:
        self._temp.__exit__(None, None, None)

    def call(self, *arguments: str) -> tuple[int, dict[str, object]]:
        output = io.StringIO()
        error = io.StringIO()
        with (
            redirect_stdout(output),
            redirect_stderr(error),
            mock.patch.dict(os.environ, {}, clear=True),
        ):
            status = main(["knowledge", *arguments, "--data-dir", str(self.data_dir), "--json"])
        return status, _object(json.loads(output.getvalue()))

    def succeed(self, *arguments: str) -> dict[str, object]:
        status, payload = self.call(*arguments)
        self.assertEqual(status, 0, payload)
        self.assertIs(payload["ok"], True)
        return payload

    def strip_evidence_roles(self, asset_id: str) -> None:
        """把条目退回「旧条目」形态：只有正文与来源关联，没有角色、没有逐项引用。

        真实旧修订就是这种形态（v13 之前登记，从未补造角色或引用）。这里直接删掉
        ``submit`` 自动登记的 ``self_archive`` 角色，使夹具与它一致——否则用例会
        在「其实有 self_archive 角色」的库上通过，测不到回退分支。
        """
        storage = StorageService(StoragePaths(self.data_dir))
        with storage.open() as connection, transaction(connection.raw):
            connection.raw.execute(
                "DELETE FROM knowledge_revision_source_role WHERE asset_id=?", (asset_id,)
            )
            connection.raw.execute(
                "DELETE FROM knowledge_revision_citation WHERE asset_id=?", (asset_id,)
            )

    def submit(
        self,
        asset_id: str,
        body: str,
        *,
        tags: tuple[str, ...] = (),
        partition: str = "general",
        with_citation: bool = True,
        title: str | None = None,
        summary: str | None = None,
    ) -> int:
        """登记一条合成知识；返回正式修订号。"""
        body_file = self.work_dir / f"{asset_id}.md"
        body_file.write_text(body, encoding="utf-8")
        source_id = f"original-{asset_id}"
        arguments = [
            "submit",
            "--asset-id",
            asset_id,
            "--partition",
            partition,
            "--origin",
            "faithful",
            "--title",
            f"合成主题条目 {asset_id}" if title is None else title,
            "--summary",
            f"主题整理用合成条目 {asset_id}" if summary is None else summary,
            "--source-name",
            "正文存档",
            "--body-file",
            str(body_file),
        ]
        for tag in tags:
            arguments += ["--tag", tag]
        if with_citation:
            self.succeed(
                "register-source",
                "--source-id",
                source_id,
                "--source-name",
                "合成原记录材料",
                "--source-file",
                str(body_file),
            )
            citations = self.work_dir / f"{asset_id}-citations.json"
            citations.write_text(
                json.dumps(
                    [
                        {
                            "source_id": source_id,
                            "source_version": 1,
                            "statement_start": 0,
                            "statement_end": len(body),
                            "source_start": 0,
                            "source_end": len(body),
                        }
                    ]
                ),
                encoding="utf-8",
            )
            arguments += [
                "--evidence-role",
                f"{source_id}:1:primary",
                "--citations-file",
                str(citations),
                "--assertion-basis",
                "author",
            ]
        result = self.succeed(*arguments)
        revision = _integer(_object(result["submit"])["revision"])
        if not with_citation:
            self.strip_evidence_roles(asset_id)
        return revision

    def formal_revision(self, asset_id: str) -> int:
        formal = _object(_object(self.succeed("formal-text", "--asset-id", asset_id))["formal"])
        return _integer(formal["revision"])

    def latest_revision(self, asset_id: str) -> int:
        formal = _object(_object(self.succeed("formal-text", "--asset-id", asset_id))["formal"])
        return _integer(formal["latest_revision"])

    # ---- 第一步：主题标签整理 -------------------------------------------

    def test_topic_lookup_unions_keyword_and_tag_results(self) -> None:
        """按关键词与按标签查同一主题必须取并集，缺任一侧都能找到。"""
        # 关键词取「协议垫片」、标签取「dsh」，两者互不包含，才能分别测到单侧漏检。
        self.submit(
            "topic-both",
            "DSH 插件主题：拼接标签已拆分为独立标签。",
            tags=("dsh", "项目:dsh-插件"),
            title="协议垫片与 dsh 主题条目",
            summary="同时满足关键词与标签的条目",
        )
        # 只在标题／摘要命中关键词、没有 dsh 标签的条目：只按标签找会漏掉它。
        self.submit(
            "topic-keyword-only",
            "插件主题正文：该条目未打主题标签。",
            tags=("排障",),
            title="协议垫片整理记录",
            summary="只有关键词命中，没有主题标签",
        )
        # 只有 dsh 标签命中、关键词完全不出现在元信息里的条目：只按关键词找会漏掉它。
        self.submit(
            "topic-tag-only",
            "插件生态条目：正文与标题都不含检索词。",
            tags=("dsh", "记忆类型:project"),
        )

        by_tag = _object(self.succeed("search-index", "--tag", "dsh", "--limit", "20")["index"])
        tag_ids = {_text(_object(item)["asset_id"]) for item in _array(by_tag["items"])}
        self.assertEqual(tag_ids, {"topic-both", "topic-tag-only"})

        by_keyword = _object(
            self.succeed("search-index", "--query", "协议垫片", "--limit", "20")["index"]
        )
        keyword_ids = {_text(_object(item)["asset_id"]) for item in _array(by_keyword["items"])}
        self.assertEqual(keyword_ids, {"topic-both", "topic-keyword-only"})

        # 并集：两侧都取，去重后三条齐全。任一单侧查询都会漏掉一条。
        union = self.succeed(
            "search-index",
            "--query",
            "协议垫片",
            "--tag",
            "dsh",
            "--limit",
            "20",
        )
        union_ids = {
            _text(_object(item)["asset_id"]) for item in _array(_object(union["index"])["items"])
        }
        self.assertEqual(union_ids, {"topic-both", "topic-keyword-only", "topic-tag-only"})

    def test_exact_asset_id_is_locatable_from_index_query(self) -> None:
        """按确切 ID 回查旧条目必须能找到：ID 缺失于元信息时不能报「不存在」。"""
        self.submit("legacy-record-20260926", "旧条目正文：只记录了与 ID 无关的事实。")
        page = _object(
            self.succeed("search-index", "--query", "legacy-record-20260926", "--limit", "5")[
                "index"
            ]
        )
        ids = [_text(_object(item)["asset_id"]) for item in _array(page["items"])]
        self.assertEqual(ids, ["legacy-record-20260926"])

    def test_retag_keeps_one_body_and_preserves_evidence(self) -> None:
        """整理标签不得另建正文副本，且角色与逐项引用原样保留、历史可回查。"""
        revision = self.submit(
            "topic-retag",
            "拼接标签条目：正文只有这一份，整理后不得产生副本。",
            tags=("dsh opencode gemini 协议垫片 项目:dsh-插件",),
        )
        before = _object(
            self.succeed("read-body", "--asset-id", "topic-retag", "--revision", str(revision))[
                "body"
            ]
        )
        sources_before = _object(
            self.succeed("sources", "--asset-id", "topic-retag", "--revision", str(revision))[
                "sources"
            ]
        )
        citations_before = _object(
            self.succeed("citations", "--asset-id", "topic-retag", "--revision", str(revision))[
                "citations"
            ]
        )
        self.assertEqual(len(_array(sources_before["items"])), 2)
        self.assertEqual(len(_array(citations_before["items"])), 1)

        formal = self.formal_revision("topic-retag")
        latest = self.latest_revision("topic-retag")
        retagged = _object(
            self.succeed(
                "retag",
                "--asset-id",
                "topic-retag",
                "--tag",
                "dsh",
                "--tag",
                "项目:dsh-插件",
                "--tag",
                "协议垫片",
                "--expected-revision",
                str(latest),
                "--expected-formal-revision",
                str(formal),
            )["retag"]
        )
        new_revision = _integer(retagged["revision"])
        self.assertGreater(new_revision, revision)

        after = _object(
            self.succeed("read-body", "--asset-id", "topic-retag", "--revision", str(new_revision))[
                "body"
            ]
        )
        self.assertEqual(after["body"], before["body"], "正文必须逐字相同")
        self.assertEqual(after["source"], before["source"], "不得为同一正文另建来源版本")

        sources_after = _object(
            self.succeed("sources", "--asset-id", "topic-retag", "--revision", str(new_revision))[
                "sources"
            ]
        )
        citations_after = _object(
            self.succeed("citations", "--asset-id", "topic-retag", "--revision", str(new_revision))[
                "citations"
            ]
        )
        self.assertEqual(len(_array(sources_after["items"])), len(_array(sources_before["items"])))
        self.assertEqual(len(_array(citations_after["items"])), 1)
        roles_after = {_text(_object(item)["role"]) for item in _array(sources_after["items"])}
        self.assertIn("primary", roles_after)

        # 新标签生效、旧修订的历史标签仍可回查。
        by_tag = _object(self.succeed("search-index", "--tag", "dsh", "--limit", "10")["index"])
        self.assertIn(
            "topic-retag", {_text(_object(i)["asset_id"]) for i in _array(by_tag["items"])}
        )
        history = _array(self.succeed("history", "--asset-id", "topic-retag")["history"])
        self.assertGreaterEqual(len(history), 2)

    def test_retag_refuses_to_strand_pending_candidates(self) -> None:
        """整理不得静默让基于当前正式修订的待审候选永久无法批准。

        实测缺陷 D3：整理把正式修订推到新编号后，候选批准报
        「正式基础不符」而只剩驳回一途。整理标签与候选裁定无业务冲突，因此默认拒绝。
        """
        revision = self.submit("topic-strand", "待审候选保护用例正文。", tags=("旧",))
        # 造一个基于当前正式修订的待审候选（必须声明真实差异，否则不构成更新）。
        candidate_body = "待审候选保护用例正文，并新增一句候选结论。"
        candidate_file = self.work_dir / "candidate.md"
        candidate_file.write_text(candidate_body, encoding="utf-8")
        changes_file = self.work_dir / "candidate-changes.json"
        changes_file.write_text(
            json.dumps(
                [
                    {
                        "kind": "modified",
                        "anchor": "待审候选保护用例正文。",
                        "replacement": candidate_body,
                        "basis": "合成候选的明确补充",
                    }
                ],
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        self.succeed(
            "submit",
            "--asset-id",
            "topic-strand",
            "--partition",
            "general",
            "--origin",
            "inference",
            "--title",
            "候选标题",
            "--summary",
            "候选摘要",
            "--source-name",
            "候选存档",
            "--body-file",
            str(candidate_file),
            "--changes-file",
            str(changes_file),
            "--expected-revision",
            str(revision),
            "--expected-formal-revision",
            str(revision),
        )
        pending = [
            _object(item)
            for item in _array(self.succeed("list-pending", "--limit", "20")["pending"])
        ]
        candidate_revision = _integer(
            next(item["revision"] for item in pending if _text(item["asset_id"]) == "topic-strand")
        )

        # 默认拒绝：不得静默把候选变成不可批准。
        status, payload = self.call(
            "retag",
            "--asset-id",
            "topic-strand",
            "--tag",
            "新",
            "--expected-revision",
            str(candidate_revision),
            "--expected-formal-revision",
            str(revision),
        )
        self.assertEqual(status, 2, payload)
        message = _text(_object(payload["error"])["message"])
        self.assertIn(f"r{candidate_revision}", message)
        self.assertIn("--allow-blocking-candidates", message)

        # 显式承担后果时才允许，且候选确实变成不可批准（如实反映，不粉饰）。
        forced = _object(
            self.succeed(
                "retag",
                "--asset-id",
                "topic-strand",
                "--tag",
                "新",
                "--expected-revision",
                str(candidate_revision),
                "--expected-formal-revision",
                str(revision),
                "--allow-blocking-candidates",
            )["retag"]
        )
        self.assertGreater(_integer(forced["revision"]), candidate_revision)
        blocked_status, blocked = self.call(
            "review",
            "--asset-id",
            "topic-strand",
            "--revision",
            str(candidate_revision),
            "--decision",
            "approved",
            "--reason",
            "整理后尝试批准",
        )
        self.assertEqual(blocked_status, 5, blocked)
        self.assertEqual(_object(blocked["error"])["code"], "REVISION_CONFLICT")

    def test_invalidated_evidence_stays_out_of_default_results(self) -> None:
        """依据已失效不进默认有效结果，也不被改报成「无可引用摘录」。

        项目书第 5 节第二步第 1 条把回退限定为「存在**有效**正式候选」，第 4 条要求
        依据失效保持各自语义。因此这类条目既不出现在 evidence，也不出现在 found；
        它的影响面由 affected 与按修订 read-body 承担。
        """
        body = "依据失效对照正文：用于确认不回退到默认结果。"
        self.submit("invalid-compare", body, with_citation=False)
        # with_citation=False 时条目自身来源是 knowledge-source-<id>；撤回它即依据失效。
        self.succeed(
            "invalidate-source",
            "--source-id",
            "knowledge-source-invalid-compare",
            "--source-version",
            "1",
            "--reason",
            "合成撤回",
        )
        page = _object(
            self.succeed("recall", "--query", "依据失效对照正文", "--asset-id", "invalid-compare")[
                "recall"
            ]
        )
        self.assertEqual(_array(_object(page["context"])["evidence"]), [])
        self.assertEqual(_array(page["found"]), [], "失效条目不得混入发现清单")
        self.assertEqual(page["status"], "unknown")
        # 但按确切修订仍可历史回查。
        history = _object(
            self.succeed("read-body", "--asset-id", "invalid-compare", "--revision", "1")["body"]
        )
        self.assertEqual(_text(history["evidence_state"]), "invalidated")
        self.assertIn("依据失效对照正文", _text(history["body"]))

    def test_downstream_relation_reports_real_state(self) -> None:
        """下游关系的有效性必须真查，不能硬编码为有效。"""
        self.submit("down-leaf", "下游状态用例的叶子记录。")
        material = self.work_dir / "down-mid.md"
        material.write_text("# 中层材料\n\n引用叶子。\n", encoding="utf-8")
        self.succeed(
            "register-source",
            "--source-id",
            "down-mid",
            "--source-name",
            "中层材料",
            "--source-file",
            str(material),
        )
        payload = self.work_dir / "down-up.json"
        payload.write_text(
            json.dumps([{"source_id": "knowledge-source-down-leaf", "source_version": 1}]),
            encoding="utf-8",
        )
        self.succeed(
            "link-upstream",
            "--source-id",
            "down-mid",
            "--source-version",
            "1",
            "--upstream-file",
            str(payload),
        )
        # 从叶子看下游：中层材料的上游（即叶子）被撤回后，其 upstream_state 应随之为
        # invalidated，而不是恒为 not_recorded。
        leaf_view = _object(
            self.succeed(
                "source-upstreams",
                "--source-id",
                "knowledge-source-down-leaf",
                "--source-version",
                "1",
            )["source_upstreams"]
        )
        downstream = [
            _object(item)
            for item in _array(leaf_view["items"])
            if _text(_object(item)["direction"]) == "downstream"
        ]
        self.assertEqual(len(downstream), 1)
        self.assertEqual(_text(downstream[0]["evidence_state"]), "active")

        self.succeed(
            "invalidate-source",
            "--source-id",
            "knowledge-source-down-leaf",
            "--source-version",
            "1",
            "--reason",
            "合成撤回叶子",
        )
        leaf_view2 = _object(
            self.succeed(
                "source-upstreams",
                "--source-id",
                "knowledge-source-down-leaf",
                "--source-version",
                "1",
            )["source_upstreams"]
        )
        downstream2 = [
            _object(item)
            for item in _array(leaf_view2["items"])
            if _text(_object(item)["direction"]) == "downstream"
        ]
        self.assertEqual(_text(downstream2[0]["evidence_state"]), "invalidated")

    def test_index_query_does_not_rank_by_id_prefix_noise(self) -> None:
        """`asset_id` 只按整体相等参与关键词匹配，不按子串罗列同前缀条目。

        实测缺陷 D4：`--query dsh` 命中全部 `dsh-*` 条目并挤掉真正的内容命中，
        把关键词检索退化成「按 ID 前缀罗列」。
        """
        self.submit("dsh-alpha", "无关正文甲。", title="甲条目", summary="甲摘要")
        self.submit("dsh-beta", "无关正文乙。", title="乙条目", summary="乙摘要")
        self.submit("dsh-gamma", "无关正文丙。", title="丙条目", summary="丙摘要")
        # 只有这条真正在元信息里含关键词。
        self.submit(
            "content-hit",
            "含关键词的正文。",
            title="主题检索说明",
            summary="本条摘要提到 dsh 这个关键词",
        )

        page = _object(self.succeed("search-index", "--query", "dsh", "--limit", "20")["index"])
        ids = [_text(_object(item)["asset_id"]) for item in _array(page["items"])]
        self.assertEqual(ids, ["content-hit"], "不得按 ID 前缀罗列同前缀条目")

        # 但按确切 ID 仍必须能定位（这是回退功能的前提）。
        exact = _object(
            self.succeed("search-index", "--query", "dsh-alpha", "--limit", "5")["index"]
        )
        self.assertEqual(
            [_text(_object(item)["asset_id"]) for item in _array(exact["items"])], ["dsh-alpha"]
        )

    def test_retag_retry_returns_reused(self) -> None:
        """同键同载荷重发必须复用结果，而不是先撞上「最新修订已前移」。

        实测缺陷 D5：版本校验原先发生在幂等判定之前，原样重试得到
        REVISION_CONFLICT，重试语义与 submit 不一致。
        """
        revision = self.submit("retry-topic", "幂等重试用例正文。", tags=("旧",))
        arguments = (
            "retag",
            "--asset-id",
            "retry-topic",
            "--tag",
            "新",
            "--expected-revision",
            str(revision),
            "--expected-formal-revision",
            str(revision),
            "--idempotency-key",
            "retry-key-1",
        )
        first = _object(self.succeed(*arguments)["retag"])
        self.assertEqual(_text(first["status"]), "applied")
        second = _object(self.succeed(*arguments)["retag"])
        self.assertEqual(_text(second["status"]), "reused")
        self.assertEqual(_integer(second["revision"]), _integer(first["revision"]))

    def test_retag_records_its_own_audit_action(self) -> None:
        """标签整理必须留自己的审计动作，不能记成 asset.publish。"""
        revision = self.submit("topic-audit", "标签整理审计用例。", tags=("旧标签",))
        history_before = _array(self.succeed("history", "--asset-id", "topic-audit")["history"])
        publish_actions = [_text(_object(event)["action"]) for event in history_before]
        self.assertEqual(publish_actions, ["asset.publish"])

        self.succeed(
            "retag",
            "--asset-id",
            "topic-audit",
            "--tag",
            "新标签",
            "--expected-revision",
            str(revision),
            "--expected-formal-revision",
            str(revision),
        )
        history_after = _array(self.succeed("history", "--asset-id", "topic-audit")["history"])
        actions = [_text(_object(event)["action"]) for event in history_after]
        self.assertIn("asset.retag", actions)
        # 原发布事件仍在，历史没有被改写。
        self.assertIn("asset.publish", actions)

    def test_retag_rejects_stale_expected_revision(self) -> None:
        """版本竞争：基于旧修订的整理必须报冲突，不能覆盖刚发生的变更。"""
        revision = self.submit("topic-conflict", "版本竞争合成条目。", tags=("dsh",))
        status, payload = self.call(
            "retag",
            "--asset-id",
            "topic-conflict",
            "--tag",
            "dsh",
            "--expected-revision",
            str(revision + 5),
            "--expected-formal-revision",
            str(revision),
        )
        self.assertEqual(status, 5)
        self.assertEqual(_object(payload["error"])["code"], "REVISION_CONFLICT")

    # ---- 第二步：旧条目发现与正文回退 -----------------------------------

    def test_legacy_entry_without_citation_is_distinguished_from_absence(self) -> None:
        """「有条目但无可用摘录」必须与「没有条目」区分，并给出按修订读取的下一步。"""
        self.submit(
            "legacy-plain", "旧条目正文：未登记任何来源角色与逐项引用。", with_citation=False
        )

        page = _object(
            self.succeed("recall", "--query", "旧条目正文", "--asset-id", "legacy-plain")["recall"]
        )
        self.assertEqual(page["status"], "found_without_excerpt")
        self.assertEqual(page["unknown_reason"], "no_quotable_excerpt")
        found = _array(page["found"])
        self.assertEqual(len(found), 1)
        entry = _object(found[0])
        self.assertEqual(_text(entry["asset_id"]), "legacy-plain")
        self.assertEqual(_text(entry["reason"]), "no_citation_recorded")
        self.assertIs(entry["excerpt_available"], False)
        self.assertEqual(_text(entry["next_step"]), "read-body")
        # 回执标记不能丢：仍有正文，可按确切 ID 与修订读到。
        self.assertEqual(_array(_object(page["context"])["evidence"]), [])

        body = _object(
            self.succeed(
                "read-body",
                "--asset-id",
                _text(entry["asset_id"]),
                "--revision",
                str(_integer(entry["revision"])),
            )["body"]
        )
        self.assertIn("旧条目正文", _text(body["body"]))

        # 对照：真的没有条目时仍是 unknown/no_match，不能混为同一种结果。
        absent = _object(
            self.succeed("recall", "--query", "旧条目正文", "--asset-id", "no-such-asset")["recall"]
        )
        self.assertEqual(absent["status"], "unknown")
        self.assertEqual(absent["unknown_reason"], "no_match")
        self.assertEqual(_array(absent["found"]), [])

    def test_legacy_entry_remains_a_duplicate_candidate(self) -> None:
        """缺引用登记的旧条目仍必须能作为查重候选被发现。"""
        body = "合成候选正文：备份间隔为 45 分钟，不删除历史记录。"
        self.submit("legacy-dup", body, with_citation=False)
        text_file = self.work_dir / "待比对.md"
        text_file.write_text(body, encoding="utf-8")
        page = _object(
            self.succeed(
                "match-duplicates",
                "--text-file",
                str(text_file),
                "--partition",
                "general",
            )["duplicates"]
        )
        ids = {
            _text(_object(item)["asset_id"])
            for item in _array(_object(page["context"])["evidence"])
        }
        self.assertIn("legacy-dup", ids)

    def test_found_without_excerpt_respects_status_and_scope(self) -> None:
        """回退不绕过状态与范围限制：待审与范围外条目不得进入发现清单。"""
        self.submit("scoped-a", "范围与状态合成正文：条目 A。", with_citation=False)
        self.submit("scoped-b", "范围与状态合成正文：条目 B。", with_citation=False)

        # 范围限定到 A 时不得报出 B。
        scoped = _object(
            self.succeed("recall", "--query", "范围与状态合成正文", "--asset-id", "scoped-a")[
                "recall"
            ]
        )
        self.assertEqual(_text(scoped["status"]), "found_without_excerpt")
        self.assertEqual(
            {_text(_object(item)["asset_id"]) for item in _array(scoped["found"])}, {"scoped-a"}
        )

        # 条目已停用后不属于默认有效结果。
        self.succeed("retire", "--asset-id", "scoped-a")
        retired = _object(
            self.succeed("recall", "--query", "范围与状态合成正文", "--asset-id", "scoped-a")[
                "recall"
            ]
        )
        self.assertEqual(retired["status"], "unknown")
        self.assertEqual(_array(retired["found"]), [])

    def test_found_does_not_drop_an_oversized_sole_excerpt(self) -> None:
        """单条摘录本身超预算时，加入 found 不得把这条摘录丢掉。

        实测缺陷 D1'（第二轮审核发现的回归）：原第二阶段用 ``kept`` 重建，而该分支下
        ``kept`` 为空，于是带上 found 后 items 从 1 变 0、status 退化为
        ``found_without_excerpt``。契约要求单条超预算时**仍返回该条**并显式标记。
        """
        # 单行超长正文：该条摘录自身就超过 8 KiB，走「单条 oversized」分支。
        self.submit("oversized-sole", "主题" + ("巨" * 6000), with_citation=True)
        without_found = _object(self.succeed("recall", "--query", "主题", "--limit", "5")["recall"])
        baseline = _object(without_found["context"])["evidence"]
        self.assertEqual(len(_array(baseline)), 1, "单条超预算时仍必须返回该条")
        self.assertIs(without_found["oversized_item"], True)
        self.assertEqual(without_found["status"], "matched")

        for index in range(3):
            self.submit(f"sole-fnd-{index}", f"主题正文：无引用条目 {index}。", with_citation=False)
        with_found = _object(self.succeed("recall", "--query", "主题", "--limit", "5")["recall"])
        self.assertEqual(
            len(_array(_object(with_found["context"])["evidence"])),
            1,
            "加入 found 后不得丢弃那条超预算摘录",
        )
        self.assertEqual(with_found["status"], "matched")
        self.assertIs(with_found["oversized_item"], True)
        # 该条已占满预算，`found` 只能为空并显式标记。
        self.assertEqual(_array(with_found["found"]), [])
        self.assertIs(with_found["found_truncated"], True)

    def test_excerpt_set_is_invariant_across_oversized_and_normal_sizes(self) -> None:
        """不变量「摘录集合不因 found 改变」在**正常与单条超预算两种分支**都成立。

        第一轮与第二轮各漏过一处相邻组合，因此两种尺寸都纳入断言。注意必须让同一次
        查询真的产生 ``found`` 条目（否则第二阶段根本不执行，重建缺陷测不到），并且
        逐条比对可引用摘录集合与状态。
        """
        for label, filler in (("normal", 200), ("oversized", 6000)):
            with self.subTest(size=label):
                asset_id = f"inv-{label}"
                found_ids = [f"inv-{label}-fnd-{index}" for index in range(3)]
                # 基线：范围只含目标本身，必然没有 found。
                self.submit(asset_id, "主题" + ("填" * filler), with_citation=True)
                baseline = _object(
                    self.succeed(
                        "recall", "--query", "主题", "--asset-id", asset_id, "--limit", "5"
                    )["recall"]
                )
                self.assertEqual(_array(baseline["found"]), [])

                for found_id in found_ids:
                    self.submit(found_id, "主题正文：无引用条目。", with_citation=False)
                scope: list[str] = []
                for identifier in (asset_id, *found_ids):
                    scope += ["--asset-id", identifier]
                after = _object(
                    self.succeed("recall", "--query", "主题", *scope, "--limit", "5")["recall"]
                )
                if baseline["oversized_item"] is False:
                    # 只有还有余量时才会有 found 条目；单条超预算时预算已被该条占满。
                    self.assertGreater(
                        len(_array(after["found"])), 0, f"{label}：该组合必须真的产生 found 条目"
                    )
                else:
                    self.assertIs(
                        after["found_truncated"], True, f"{label}：found 放不下时必须显式标记"
                    )
                baseline_ids = [
                    _text(_object(item)["asset_id"])
                    for item in _array(_object(baseline["context"])["evidence"])
                ]
                after_ids = [
                    _text(_object(item)["asset_id"])
                    for item in _array(_object(after["context"])["evidence"])
                ]
                self.assertEqual(
                    after_ids, baseline_ids, f"{label}：可引用摘录集合不得因 found 改变"
                )
                self.assertEqual(
                    _text(after["status"]), _text(baseline["status"]), f"{label}：状态不得退化"
                )
                self.assertEqual(
                    after["oversized_item"],
                    baseline["oversized_item"],
                    f"{label}：超长标记不得改变",
                )
                if baseline["oversized_item"] is False:
                    # 单条本身超预算是契约明确豁免的例外（仍返回该条并标记），
                    # 其余情形必须守住预算。
                    self.assertLessEqual(
                        _integer(after["bytes_used"]), _integer(after["budget_bytes"])
                    )

    def test_found_entries_share_the_payload_budget(self) -> None:
        """发现清单装进既有 8 KiB 预算的**剩余**余量，不得越界。"""
        for index in range(6):
            self.submit(
                f"budget-entry-{index}",
                f"预算合成正文第 {index} 条：未登记引用，用于核对发现清单预算。",
                with_citation=False,
            )
        page = _object(self.succeed("recall", "--query", "预算合成正文")["recall"])
        self.assertLessEqual(_integer(page["bytes_used"]), _integer(page["budget_bytes"]))
        self.assertLessEqual(
            _integer(page["context_bytes"]), _integer(page["context_budget_bytes"])
        )
        if len(_array(page["found"])) < 6:
            self.assertIs(page["found_truncated"], True, "被预算裁减时必须标记不完整")

    def test_found_never_displaces_quotable_excerpts(self) -> None:
        """新增发现清单不得挤掉可引用摘录（项目书第 5 节第二步第 1 条）。

        回归不变量：同一查询在加入 ``found`` 前后，返回的**可引用摘录集合**不变。
        这是实测缺陷 D2 的成因——原先先装 found，导致摘录从 5 条降到 2 条。
        """
        long_body = "主题合成正文：" + ("主题填充内容" * 300)
        for index in range(5):
            self.submit(f"quota-exc-{index}", long_body, with_citation=True)

        without_found = _object(self.succeed("recall", "--query", "主题", "--limit", "5")["recall"])
        self.assertEqual(len(_array(without_found["found"])), 0)
        baseline_ids = [
            _text(_object(item)["asset_id"])
            for item in _array(_object(without_found["context"])["evidence"])
        ]
        self.assertTrue(baseline_ids, "基线应有可引用摘录")

        # 加入大量「有条目但无摘录」条目：它们只能占用剩余预算。
        for index in range(12):
            self.submit(
                f"quota-fnd-{index}",
                f"主题合成正文：无引用条目 {index}。",
                with_citation=False,
            )
        with_found = _object(self.succeed("recall", "--query", "主题", "--limit", "5")["recall"])
        self.assertTrue(len(_array(with_found["found"])) > 0, "应报出发现清单")
        found_ids = [
            _text(_object(item)["asset_id"])
            for item in _array(_object(with_found["context"])["evidence"])
        ]
        self.assertEqual(found_ids, baseline_ids, "可引用摘录集合必须不因 found 而改变")
        self.assertLessEqual(
            _integer(with_found["bytes_used"]), _integer(with_found["budget_bytes"])
        )
        self.assertLessEqual(
            _integer(with_found["context_bytes"]), _integer(with_found["context_budget_bytes"])
        )

    def test_oversized_item_not_falsely_reported_by_found(self) -> None:
        """单条摘录本身远未超预算时，不得因 found 放不下而误报 oversized_item。

        这是实测缺陷 D1 的成因：原实现把 found 与命中一起返回且不再裁减，于是
        ``oversized_item`` 被置真（而该条 quote 只有约 1.2 K 字符），调用方会据此
        以为「这条太长」，实际是发现清单撑爆了预算。
        """
        self.submit("small-exc", "主题短正文：只有这一条可引用摘录。", with_citation=True)
        for index in range(40):
            self.submit(
                f"over-fnd-{index}",
                f"主题正文：无引用条目 {index}，用于撑满发现清单。",
                with_citation=False,
            )
        page = _object(self.succeed("recall", "--query", "主题", "--limit", "5")["recall"])
        self.assertEqual(len(_array(_object(page["context"])["evidence"])), 1)
        self.assertLessEqual(_integer(page["bytes_used"]), _integer(page["budget_bytes"]))
        self.assertIs(page["oversized_item"], False, "小摘录不得因 found 被误报为超长")
        self.assertGreater(len(_array(page["found"])), 0)
        self.assertIs(page["found_truncated"], True, "found 放不下时必须显式标记")

    def test_self_referencing_upstream_is_unresolved(self) -> None:
        """材料把自己登记为上游必须判为无法解析，不能静默算作有效（自环）。"""
        self.submit("record-self", "自引用合成材料的上游记录。")
        material_file = self.work_dir / "self-loop.md"
        material_file.write_text("# 自环合成材料\n\n把自己列为上游。\n", encoding="utf-8")
        self.succeed(
            "register-source",
            "--source-id",
            "compiled-self-loop",
            "--source-name",
            "自环合成材料",
            "--source-file",
            str(material_file),
        )
        # 直接用 SQL 造出原生自环（CLI 会拒绝，故绕过它来测读取侧判定）。
        storage = StorageService(StoragePaths(self.data_dir))
        with storage.open() as connection, transaction(connection.raw):
            connection.raw.execute(
                "INSERT INTO source_upstream (source_id,source_version,parent_source_id,"
                "parent_source_version,note,recorded_at) VALUES (?,?,?,?,?,?)",
                (
                    "compiled-self-loop",
                    1,
                    "compiled-self-loop",
                    1,
                    "自环",
                    "2026-10-16T00:00:00+00:00",
                ),
            )
        relations = _object(
            self.succeed(
                "source-upstreams",
                "--source-id",
                "compiled-self-loop",
                "--source-version",
                "1",
            )["source_upstreams"]
        )
        upstream = [
            _object(item)
            for item in _array(relations["items"])
            if _text(_object(item)["direction"]) == "upstream"
        ]
        self.assertEqual(len(upstream), 1)
        self.assertEqual(_text(upstream[0]["upstream_state"]), "unresolved")

    def test_invalidation_propagates_across_multiple_hops(self) -> None:
        """失效必须沿 leaf→mid→top 多跳传播，不能只对直接依赖成立。"""
        self.submit("hop-leaf", "多跳链的叶子记录。")
        mid_file = self.work_dir / "mid.md"
        mid_file.write_text("# 中层汇编\n\n引用叶子记录。\n", encoding="utf-8")
        self.succeed(
            "register-source",
            "--source-id",
            "hop-mid",
            "--source-name",
            "中层汇编",
            "--source-file",
            str(mid_file),
        )
        top_file = self.work_dir / "top.md"
        top_file.write_text("# 顶层总结材料\n\n引用中层汇编。\n", encoding="utf-8")
        self.succeed(
            "register-source",
            "--source-id",
            "hop-top",
            "--source-name",
            "顶层总结材料",
            "--source-file",
            str(top_file),
        )

        def link(source_id: str, parent_id: str, parent_version: int) -> None:
            payload = self.work_dir / f"{source_id}-up.json"
            payload.write_text(
                json.dumps([{"source_id": parent_id, "source_version": parent_version}]),
                encoding="utf-8",
            )
            self.succeed(
                "link-upstream",
                "--source-id",
                source_id,
                "--source-version",
                "1",
                "--upstream-file",
                str(payload),
            )

        link("hop-mid", "knowledge-source-hop-leaf", 1)
        link("hop-top", "hop-mid", 1)

        def top_state() -> str:
            relations = _object(
                self.succeed("source-upstreams", "--source-id", "hop-top", "--source-version", "1")[
                    "source_upstreams"
                ]
            )
            items = [
                _object(item)
                for item in _array(relations["items"])
                if _text(_object(item)["direction"]) == "upstream"
            ]
            return _text(items[0]["upstream_state"])

        self.assertEqual(top_state(), "resolved")
        self.succeed(
            "invalidate-source",
            "--source-id",
            "knowledge-source-hop-leaf",
            "--source-version",
            "1",
            "--reason",
            "合成撤回叶子记录",
        )
        self.assertEqual(top_state(), "invalidated", "两跳之外的失效必须传播到顶层")

    # ---- 第三步：总结到原记录的来源追溯 ---------------------------------

    def link_sources(
        self, child: str, *parents: dict[str, object]
    ) -> tuple[int, dict[str, object]]:
        payload = self.work_dir / "selected-upstreams.json"
        payload.write_text(json.dumps(parents, ensure_ascii=False), encoding="utf-8")
        return self.call(
            "link-upstream",
            "--source-id",
            child,
            "--source-version",
            "1",
            "--upstream-file",
            str(payload),
        )

    def direct_upstreams(self, child: str) -> dict[str, dict[str, object]]:
        page = _object(
            self.succeed("source-upstreams", "--source-id", child, "--source-version", "1")[
                "source_upstreams"
            ]
        )
        items = [_object(item) for item in _array(page["items"])]
        return {
            _text(_object(item["source"])["source_id"]): item
            for item in items
            if item["direction"] == "upstream"
        }

    def test_upstream_status_and_legacy_note_markers(self) -> None:
        self.submit("child", "派生材料依据原记录。")
        self.submit("parent", "待核对原记录。")
        child = "original-child"
        parent = {"source_id": "original-parent", "source_version": 1}
        for invalid in (
            {"note": "unresolved"},
            {"note": "  UnReSoLvEd: 尚未核实"},
            {"note": "UNRESOLVED：未找到原件"},
            {"note": "unresolved 本轮无依据"},
            {"status": "unresolved"},
            {"status": "partial", "note": "unresolved：待核对"},
            {"status": "verified", "note": "partial：只有部分源文"},
            {"status": "unknown"},
            {"status": None},
        ):
            with self.subTest(invalid=invalid):
                code, result = self.link_sources(child, {**parent, **invalid})
                self.assertEqual(code, 2, result)
                self.assertEqual(_object(result["error"])["code"], "INVALID_INPUT")
                self.assertEqual(self.direct_upstreams(child), {})
        code, result = self.link_sources(child, {**parent, "status": "partial", "note": "部分原句"})
        self.assertEqual(code, 0, result)
        self.assertEqual(
            self.direct_upstreams(child)["original-parent"]["note"], "partial：部分原句"
        )

    def test_rejects_cycles_across_declared_and_derived_edges_as_a_batch(self) -> None:
        for scenario, hops, derived in (("two", 1, False), ("three", 2, False), ("mixed", 1, True)):
            with self.subTest(scenario=scenario):
                nodes = [f"{scenario}-{index}" for index in range(hops + 1)]
                extra = f"{scenario}-extra"
                body = self.work_dir / "graph.md"
                body.write_text("合成拓扑材料。", encoding="utf-8")
                for node in (extra, *reversed(nodes)):
                    args = (
                        ["--derived-from-source-id", nodes[1], "--derived-from-source-version", "1"]
                        if derived and node == nodes[0]
                        else []
                    )
                    self.succeed(
                        "register-source",
                        "--source-id",
                        node,
                        "--source-name",
                        node,
                        "--source-file",
                        str(body),
                        *args,
                    )
                if not derived:
                    for child, parent in zip(nodes[:-1], nodes[1:], strict=True):
                        code, result = self.link_sources(
                            child, {"source_id": parent, "source_version": 1}
                        )
                        self.assertEqual(code, 0, result)
                code, result = self.link_sources(
                    nodes[-1],
                    {"source_id": extra, "source_version": 1},
                    {"source_id": nodes[0], "source_version": 1},
                )
                self.assertEqual(code, 2, result)
                self.assertEqual(_object(result["error"])["code"], "INVALID_INPUT")
                self.assertEqual(self.direct_upstreams(nodes[-1]), {})
                if not derived:
                    for child, parent in zip(nodes[:-1], nodes[1:], strict=True):
                        self.assertEqual(
                            self.direct_upstreams(child)[parent]["evidence_state"], "active"
                        )

    def test_accepts_diamond_with_shared_upstream(self) -> None:
        for name in ("top", "left", "right", "leaf"):
            self.submit(name, f"共享上游的合成材料 {name}。")
        for child, parents in (
            ("left", ("leaf",)),
            ("right", ("leaf",)),
            ("top", ("left", "right")),
        ):
            code, result = self.link_sources(
                f"original-{child}",
                *({"source_id": f"original-{parent}", "source_version": 1} for parent in parents),
            )
            self.assertEqual(code, 0, result)
        top = self.direct_upstreams("original-top")
        self.assertEqual(set(top), {"original-left", "original-right"})
        self.assertTrue(all(item["evidence_state"] == "active" for item in top.values()))

    def test_rechecking_existing_unresolved_row_preserves_its_history(self) -> None:
        self.submit("child", "汇编材料。")
        self.submit("parent", "线索材料。")
        storage = StorageService(StoragePaths(self.data_dir))
        old_note = "unresolved：首次核对未找到依据"
        with storage.open() as connection, transaction(connection.raw):
            connection.raw.execute(
                "INSERT INTO source_upstream "
                "(source_id,source_version,parent_source_id,parent_source_version,note,recorded_at)"
                " VALUES (?,?,?,?,?,?)",
                ("original-child", 1, "original-parent", 1, old_note, "2026-10-16T00:00:00Z"),
            )
        code, result = self.link_sources(
            "original-child",
            {"source_id": "original-parent", "source_version": 1, "status": "verified"},
        )
        self.assertEqual(code, 2, result)
        error = _object(result["error"])
        self.assertEqual(error["code"], "INVALID_INPUT")
        self.assertIn("unresolved", _text(error["message"]))
        with storage.open() as connection:
            self.assertEqual(
                connection.raw.execute("SELECT note FROM source_upstream").fetchone()[0], old_note
            )

    def test_declared_upstreams_make_summary_to_record_traceable(self) -> None:
        """逐项登记上游后，可从总结查到确切依据，也能反向发现受影响总结。"""
        self.submit("record-a", "原记录 A：优先级为 BelowNormal，实测 P99 为 10.02 ms。")
        self.submit("record-b", "原记录 B：x64 与 Win32 各通过 100 次订阅/停用循环。")
        # 原记录 C 存在，但汇编材料没有收录它的内容。
        self.submit("record-c", "原记录 C：候选报告未采纳，未批准实施。")
        compiled_body = (
            "# 合成汇编材料\n\n"
            "## 一、优先级\n\n维护链使用操作系统文件锁，服务优先级为 BelowNormal。\n\n"
            "## 二、生命周期\n\n补齐焦点退订后 x64 与 Win32 各通过 100 次循环。\n"
        )
        compiled_file = self.work_dir / "compiled.md"
        compiled_file.write_text(compiled_body, encoding="utf-8")
        self.succeed(
            "register-source",
            "--source-id",
            "compiled-material",
            "--source-name",
            "合成汇编材料",
            "--source-file",
            str(compiled_file),
        )
        upstream_file = self.work_dir / "upstreams.json"
        rejected, error = self.link_sources(
            "compiled-material",
            {"source_id": "knowledge-source-record-a", "source_version": 1},
            {
                "source_id": "knowledge-source-record-c",
                "source_version": 1,
                "note": "unresolved：汇编材料未收录该记录内容",
            },
        )
        self.assertEqual(rejected, 2, error)
        self.assertEqual(_object(error["error"])["code"], "INVALID_INPUT")
        self.assertEqual(self.direct_upstreams("compiled-material"), {})
        upstream_file.write_text(
            json.dumps(
                [
                    {
                        "source_id": "knowledge-source-record-a",
                        "source_version": 1,
                        "note": "verified：优先级与 P99 逐项一致",
                    },
                    {
                        "source_id": "knowledge-source-record-b",
                        "source_version": 1,
                        "status": "verified",
                    },
                ],
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        self.succeed(
            "link-upstream",
            "--source-id",
            "compiled-material",
            "--source-version",
            "1",
            "--upstream-file",
            str(upstream_file),
        )

        relations = _object(
            self.succeed(
                "source-upstreams",
                "--source-id",
                "compiled-material",
                "--source-version",
                "1",
            )["source_upstreams"]
        )
        items = [_object(item) for item in _array(relations["items"])]
        self.assertTrue(all(_text(item["direction"]) == "upstream" for item in items))
        known = {_text(_object(item["source"])["source_id"]) for item in items}
        self.assertEqual(
            known,
            {"knowledge-source-record-a", "knowledge-source-record-b"},
        )
        notes = {_text(_object(item["source"])["source_id"]): _text(item["note"]) for item in items}
        self.assertEqual(notes["knowledge-source-record-b"], "verified")
        initial_states = {
            _text(_object(item["source"])["source_id"]): _text(item["evidence_state"])
            for item in items
        }
        self.assertEqual(initial_states["knowledge-source-record-a"], "active")

        # 反向：从原记录侧也能发现引用它的汇编材料。
        reverse = _object(
            self.succeed(
                "source-upstreams",
                "--source-id",
                "knowledge-source-record-b",
                "--source-version",
                "1",
            )["source_upstreams"]
        )
        downstream = [
            _object(item)
            for item in _array(reverse["items"])
            if _text(_object(item)["direction"]) == "downstream"
        ]
        self.assertEqual(
            {_text(_object(item["source"])["source_id"]) for item in downstream},
            {"compiled-material"},
        )

        # 逐项登记后先建立「总结 → 汇编材料 → 原记录」两层依赖，再撤回上游。
        summary_body = "合成阶段总结：汇总汇编材料中的两条结论。"
        summary_file = self.work_dir / "stage-summary.md"
        summary_file.write_text(summary_body, encoding="utf-8")
        citations = self.work_dir / "stage-summary-citations.json"
        citations.write_text(
            json.dumps(
                [
                    {
                        "source_id": "compiled-material",
                        "source_version": 1,
                        "statement_start": 0,
                        "statement_end": len(summary_body),
                        "source_start": 0,
                        "source_end": 10,
                    }
                ],
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        self.succeed(
            "submit",
            "--asset-id",
            "stage-summary",
            "--partition",
            "general",
            "--origin",
            "faithful",
            "--title",
            "合成阶段总结",
            "--summary",
            "引用汇编材料的合成总结",
            "--source-name",
            "正文存档",
            "--body-file",
            str(summary_file),
            "--evidence-role",
            "compiled-material:1:summary",
            "--citations-file",
            str(citations),
        )

        self.succeed(
            "invalidate-source",
            "--source-id",
            "knowledge-source-record-c",
            "--source-version",
            "1",
            "--reason",
            "撤回未收录的 C",
        )
        unaffected = self.succeed(
            "affected", "--source-id", "knowledge-source-record-c", "--source-version", "1"
        )
        self.assertNotIn(
            "stage-summary", [_object(item)["asset_id"] for item in _array(unaffected["affected"])]
        )
        recalled = _object(self.succeed("recall", "--query", "合成阶段总结")["recall"])
        self.assertEqual(recalled["status"], "matched")
        self.assertIn(
            "stage-summary",
            [
                _object(item)["asset_id"]
                for item in _array(_object(recalled["context"])["evidence"])
            ],
        )
        compiled = _object(
            self.succeed(
                "source-upstreams",
                "--source-id",
                "knowledge-source-record-a",
                "--source-version",
                "1",
            )["source_upstreams"]
        )
        self.assertIn(
            ("compiled-material", "active"),
            [
                (_object(_object(item)["source"])["source_id"], _object(item)["evidence_state"])
                for item in _array(compiled["items"])
                if _object(item)["direction"] == "downstream"
            ],
        )

        # 上游撤回后，受影响内容必须可发现：汇编材料本身只是来源版本（未成为知识
        # 条目），因此用关系反查来发现它，并标为不再有效。
        self.succeed(
            "invalidate-source",
            "--source-id",
            "knowledge-source-record-b",
            "--source-version",
            "1",
            "--reason",
            "合成撤回原记录 B",
        )
        withdrawn = _object(
            self.succeed(
                "source-upstreams",
                "--source-id",
                "compiled-material",
                "--source-version",
                "1",
            )["source_upstreams"]
        )
        states: dict[str, str] = {}
        for raw in _array(withdrawn["items"]):
            entry = _object(raw)
            if _text(entry["direction"]) != "upstream":
                continue
            states[_text(_object(entry["source"])["source_id"])] = _text(entry["evidence_state"])
        self.assertEqual(states["knowledge-source-record-b"], "invalidated")
        # 无关上游不受影响，撤回不能泛化成「全部失效」。
        self.assertEqual(states["knowledge-source-record-a"], "active")

        # 依赖该汇编材料的**知识条目**也必须被反向发现：这条链路要穿过
        # asset_revision_source → source_upstream 两层，只沿单链传播会漏掉它。
        affected = _array(
            self.succeed(
                "affected",
                "--source-id",
                "knowledge-source-record-b",
                "--source-version",
                "1",
            )["affected"]
        )
        affected_ids = {_text(_object(item)["asset_id"]) for item in affected}
        self.assertIn("stage-summary", affected_ids, "依赖汇编材料的知识条目必须受影响")

    def test_unrelated_source_change_does_not_touch_this_material(self) -> None:
        """无关条目的变化不影响本材料：受影响集合必须精确，不能全库泛化。"""
        self.submit("record-a", "原记录 A：优先级为 BelowNormal。")
        compiled_file = self.work_dir / "compiled.md"
        compiled_file.write_text("# 合成汇编单条\n\n只有一条上游。\n", encoding="utf-8")
        self.succeed(
            "register-source",
            "--source-id",
            "compiled-single",
            "--source-name",
            "合成汇编单条",
            "--source-file",
            str(compiled_file),
        )
        upstream_file = self.work_dir / "single-upstream.json"
        upstream_file.write_text(
            json.dumps([{"source_id": "knowledge-source-record-a", "source_version": 1}]),
            encoding="utf-8",
        )
        self.succeed(
            "link-upstream",
            "--source-id",
            "compiled-single",
            "--source-version",
            "1",
            "--upstream-file",
            str(upstream_file),
        )
        unrelated = _array(
            self.succeed(
                "affected",
                "--source-id",
                "knowledge-source-some-other-record",
                "--source-version",
                "1",
            )["affected"]
        )
        self.assertEqual(unrelated, [])

    def test_upstream_registration_rejects_self_and_duplicates(self) -> None:
        """自引用与重复登记都拒绝：关系表不能被写成恒真或覆盖既有核对结论。"""
        self.submit("record-a", "原记录 A：合成内容。")
        self_file = self.work_dir / "self.json"
        self_file.write_text(
            json.dumps([{"source_id": "knowledge-source-record-a", "source_version": 1}]),
            encoding="utf-8",
        )
        self_file_ok = self.work_dir / "compiled.json"
        self_file_ok.write_text("# 合成材料\n\n正文。\n", encoding="utf-8")
        self.succeed(
            "register-source",
            "--source-id",
            "compiled-x",
            "--source-name",
            "合成材料 X",
            "--source-file",
            str(self_file_ok),
        )
        # 自引用：派生材料不能是自己的上游。
        self_ref = self.work_dir / "selfref.json"
        self_ref.write_text(
            json.dumps([{"source_id": "compiled-x", "source_version": 1}]), encoding="utf-8"
        )
        status, payload = self.call(
            "link-upstream",
            "--source-id",
            "compiled-x",
            "--source-version",
            "1",
            "--upstream-file",
            str(self_ref),
        )
        self.assertEqual(status, 2)
        self.assertEqual(_object(payload["error"])["code"], "INVALID_INPUT")

        good = self.work_dir / "good.json"
        good.write_text(
            json.dumps(
                [
                    {
                        "source_id": "knowledge-source-record-a",
                        "source_version": 1,
                        "note": "首次核对",
                    }
                ]
            ),
            encoding="utf-8",
        )
        self.succeed(
            "link-upstream",
            "--source-id",
            "compiled-x",
            "--source-version",
            "1",
            "--upstream-file",
            str(good),
        )
        # 重复登记：不得静默覆盖首次核对结论。
        repeat = self.work_dir / "repeat.json"
        repeat.write_text(
            json.dumps([{"source_id": "knowledge-source-record-a", "source_version": 1}]),
            encoding="utf-8",
        )
        status, payload = self.call(
            "link-upstream",
            "--source-id",
            "compiled-x",
            "--source-version",
            "1",
            "--upstream-file",
            str(repeat),
        )
        self.assertEqual(status, 2)
        self.assertEqual(_object(payload["error"])["code"], "INVALID_INPUT")

    def test_upstream_invalidation_reaches_the_downstream_material(self) -> None:
        """上游撤回后，引用它的派生材料不再被当作当前有效依据。"""
        self.submit("record-a", "原记录 A：合成内容，供撤回用例使用。")
        material_file = self.work_dir / "compiled.md"
        material_file.write_text("# 合成汇编\n\n上游撤回用例。\n", encoding="utf-8")
        self.succeed(
            "register-source",
            "--source-id",
            "compiled-withdraw",
            "--source-name",
            "合成汇编撤回用例",
            "--source-file",
            str(material_file),
        )
        upstream_file = self.work_dir / "withdraw-upstream.json"
        upstream_file.write_text(
            json.dumps([{"source_id": "knowledge-source-record-a", "source_version": 1}]),
            encoding="utf-8",
        )
        self.succeed(
            "link-upstream",
            "--source-id",
            "compiled-withdraw",
            "--source-version",
            "1",
            "--upstream-file",
            str(upstream_file),
        )

        def relation_state() -> str:
            relations = _object(
                self.succeed(
                    "source-upstreams",
                    "--source-id",
                    "compiled-withdraw",
                    "--source-version",
                    "1",
                )["source_upstreams"]
            )
            upstream = [
                _object(item)
                for item in _array(relations["items"])
                if _text(_object(item)["direction"]) == "upstream"
            ]
            return _text(upstream[0]["evidence_state"])

        self.assertEqual(relation_state(), "active")

        self.succeed(
            "invalidate-source",
            "--source-id",
            "knowledge-source-record-a",
            "--source-version",
            "1",
            "--reason",
            "合成撤回原记录 A",
        )
        self.assertEqual(relation_state(), "invalidated")

    def test_upstream_registration_is_idempotent_under_retry(self) -> None:
        """同键同载荷重试复用结果且不重复写入关系行。"""
        self.submit("record-a", "原记录 A：幂等用例。")
        material_file = self.work_dir / "compiled.md"
        material_file.write_text("# 合成汇编\n\n幂等用例。\n", encoding="utf-8")
        self.succeed(
            "register-source",
            "--source-id",
            "compiled-idem",
            "--source-name",
            "合成汇编幂等用例",
            "--source-file",
            str(material_file),
        )
        upstream_file = self.work_dir / "idem-upstream.json"
        upstream_file.write_text(
            json.dumps([{"source_id": "knowledge-source-record-a", "source_version": 1}]),
            encoding="utf-8",
        )
        first = self.succeed(
            "link-upstream",
            "--source-id",
            "compiled-idem",
            "--source-version",
            "1",
            "--upstream-file",
            str(upstream_file),
            "--idempotency-key",
            "retry-key-1",
        )
        self.assertEqual(_text(first["status"]), "applied")
        second = self.succeed(
            "link-upstream",
            "--source-id",
            "compiled-idem",
            "--source-version",
            "1",
            "--upstream-file",
            str(upstream_file),
            "--idempotency-key",
            "retry-key-1",
        )
        self.assertEqual(_text(second["status"]), "reused")
        relations = _object(
            self.succeed(
                "source-upstreams", "--source-id", "compiled-idem", "--source-version", "1"
            )["source_upstreams"]
        )
        known = [
            item
            for item in _array(relations["items"])
            if _text(_object(item)["direction"]) == "upstream"
        ]
        self.assertEqual(len(known), 1, "重试不得重复登记关系行")

    def test_upstream_relations_survive_backup_and_restore(self) -> None:
        """备份恢复保留新增关系，不重复写入且计数一致。"""
        self.submit("record-a", "原记录 A：恢复用例。")
        material_file = self.work_dir / "compiled.md"
        material_file.write_text("# 合成汇编\n\n恢复用例。\n", encoding="utf-8")
        self.succeed(
            "register-source",
            "--source-id",
            "compiled-restore",
            "--source-name",
            "合成汇编恢复用例",
            "--source-file",
            str(material_file),
        )
        upstream_file = self.work_dir / "restore-upstream.json"
        upstream_file.write_text(
            json.dumps(
                [{"source_id": "knowledge-source-record-a", "source_version": 1, "note": "已核对"}]
            ),
            encoding="utf-8",
        )
        self.succeed(
            "link-upstream",
            "--source-id",
            "compiled-restore",
            "--source-version",
            "1",
            "--upstream-file",
            str(upstream_file),
        )
        with tempfile.TemporaryDirectory() as scratch:
            backup_dir = Path(scratch) / "备份"
            restored_dir = Path(scratch) / "恢复"
            manifest = BackupService(StorageService(StoragePaths(self.data_dir))).create_backup(
                backup_dir
            )
            self.assertIn("source_upstream", manifest.counts)
            self.assertEqual(manifest.counts["source_upstream"], 1)

            report = BackupService(StorageService(StoragePaths(self.data_dir))).restore_backup(
                backup_dir, restored_dir
            )
            # 恢复必须核对新表：漏加计数表的篡改不会被发现。
            self.assertEqual(report.counts["source_upstream"], 1)
            self.assertTrue(report.is_consistent)

            self.data_dir = restored_dir
            relations = _object(
                self.succeed(
                    "source-upstreams",
                    "--source-id",
                    "compiled-restore",
                    "--source-version",
                    "1",
                )["source_upstreams"]
            )
            upstream = [
                _object(item)
                for item in _array(relations["items"])
                if _text(_object(item)["direction"]) == "upstream"
            ]
            self.assertEqual(len(upstream), 1)
            self.assertEqual(_text(upstream[0]["note"]), "已核对")
