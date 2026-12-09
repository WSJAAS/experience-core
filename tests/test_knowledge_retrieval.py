"""中文检索的固定金标与真实合成磁盘库；不调用模型。"""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from experience_core.adapters.sqlite.repository import SourceRepository
from experience_core.application.knowledge import KnowledgeService, serialize_response
from experience_core.application.knowledge_retrieval import KnowledgeRetrievalService
from experience_core.application.storage import StoragePaths, StorageService
from experience_core.application.writes import (
    LINK_UPSTREAM_ACTION,
    REGISTER_SOURCE_ACTION,
    WriteCoordinator,
)
from experience_core.domain.candidates import CandidateChange
from experience_core.domain.evidence import EvidenceCitationInput, SourceUpstreamInput
from experience_core.domain.knowledge import (
    EvidenceRoleRecordInput,
    KnowledgeMetadata,
    KnowledgeOrigin,
    KnowledgePartition,
    ReviewDecision,
)
from experience_core.domain.retrieval import (
    DuplicateMatchRequest,
    RetrievalMode,
    RetrievalRequest,
    TimeField,
    duplicate_score,
    parse_loaded_references,
)
from experience_core.domain.storage import (
    AssertionBasis,
    CandidateChangeKind,
    EvidenceRole,
)
from experience_core.domain.writes import Capability, IdempotencyKey, WriteContext
from experience_core.errors import InvalidInputError, RevisionConflictError, SourceChangedError
from tests.support.temp_dirs import temp_work_dir

_NOW = "2026-10-04T01:00:00+00:00"
GOLD_PATH = Path(__file__).parent / "fixtures" / "knowledge_retrieval_gold.json"


class DuplicateConstraintsTest(unittest.TestCase):
    def test_explicit_chinese_scope_is_not_a_positive_duplicate(self) -> None:
        for left, right in (
            (
                "在北京，备份间隔为45分钟，不删除历史记录。",
                "在上海，备份间隔为45分钟，不删除历史记录。",
            ),
            ("仅晴天适用，备份间隔为45分钟。", "仅雨天适用，备份间隔为45分钟。"),
            ("只适用于本机，备份间隔为45分钟。", "只适用于远端，备份间隔为45分钟。"),
        ):
            with self.subTest(left=left):
                self.assertEqual(duplicate_score(left, right, RetrievalMode.LOCAL_EXPANDED), 0)


def _object(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise AssertionError("期望对象")
    return value


def _array(value: object) -> list[object]:
    if not isinstance(value, list):
        raise AssertionError("期望数组")
    return value


def _text(value: object) -> str:
    if not isinstance(value, str):
        raise AssertionError("期望文本")
    return value


def _optional_text(value: object) -> str | None:
    return None if value is None else _text(value)


def _integer(value: object) -> int:
    if type(value) is not int:
        raise AssertionError("期望整数")
    return value


class RetrievalGoldTest(unittest.TestCase):
    """金标独立于实现，分别评估问答与重复项匹配。"""

    def setUp(self) -> None:
        self._temp = temp_work_dir()
        self.work_dir = self._temp.__enter__()
        self.storage = StorageService(StoragePaths(data_dir=self.work_dir / "knowledge"))
        self.storage.initialize(now=_NOW)
        self.knowledge = KnowledgeService(self.storage)
        self.retrieval = KnowledgeRetrievalService(self.storage)
        self.gold = _object(json.loads(GOLD_PATH.read_text(encoding="utf-8")))
        for raw in _array(self.gold["materials"]):
            self._seed(_object(raw))

    def tearDown(self) -> None:
        self._temp.__exit__(None, None, None)

    def context(self, *capabilities: Capability) -> WriteContext:
        return WriteContext("local-user", frozenset(capabilities), "retrieval-gold")

    def _seed(self, material: dict[str, object]) -> None:
        asset_id = _text(material["id"])
        body = _text(material["body"])
        source_id = "gold-source-" + asset_id
        WriteCoordinator(self.storage).register_source(
            context=self.context(Capability.WRITE),
            key=IdempotencyKey("local-user", REGISTER_SOURCE_ACTION, source_id),
            source_id=source_id,
            display_name="合成直接材料 " + asset_id,
            payload=body.encode("utf-8"),
            occurred_at=_optional_text(material.get("occurred_at")),
            mentioned_at=_optional_text(material.get("mentioned_at")),
            now=_text(material.get("imported_at", _NOW)),
        )
        self.knowledge.submit(
            context=self.context(Capability.WRITE, Capability.INGEST),
            key=IdempotencyKey("local-user", "knowledge.submit", asset_id),
            asset_id=asset_id,
            partition=KnowledgePartition(_text(material.get("partition", "general"))),
            origin=KnowledgeOrigin.FAITHFUL,
            metadata=KnowledgeMetadata(
                _text(material["title"]),
                _text(material["summary"]),
                tuple(_text(tag) for tag in _array(material["tags"])),
            ),
            body=body,
            source_display_name="合成正文存档 " + asset_id,
            assertion_basis=AssertionBasis(_text(material.get("assertion_basis", "author"))),
            verification_scope=_optional_text(material.get("verification_scope")),
            evidence_roles=(EvidenceRoleRecordInput(source_id, 1, EvidenceRole.PRIMARY),),
            citations=(EvidenceCitationInput(source_id, 1, 0, len(body), 0, len(body)),),
            now=_text(material.get("submitted_at", _NOW)),
        )

    def request(self, case: dict[str, object]) -> RetrievalRequest:
        return RetrievalRequest(
            query=_text(case["query"]),
            partition=KnowledgePartition(_text(case.get("partition", "general"))),
            mode=RetrievalMode(_text(case.get("mode", "local-expanded"))),
            time_field=TimeField(_text(case.get("time_field", "occurred_at"))),
            time_start=_optional_text(case.get("time_start")),
            time_end=_optional_text(case.get("time_end")),
            reference_at=_optional_text(case.get("reference_at")),
            timezone=_optional_text(case.get("timezone")),
        )

    def assert_gold(self, case: dict[str, object], payload: dict[str, object]) -> None:
        evidence = [_object(item) for item in _array(_object(payload["context"])["evidence"])]
        actual = [_text(item["asset_id"]) for item in evidence]
        for expected in _array(case["expected"]):
            target = _text(expected)
            self.assertIn(target, actual, f"{case['id']}: {actual}")
            self.assertLess(actual.index(target), _integer(case["max_rank"]))
        for forbidden in _array(case.get("forbidden", [])):
            self.assertNotIn(forbidden, actual)
        if not _array(case["expected"]):
            self.assertEqual(actual, [])
            self.assertEqual(payload["status"], "unknown")
            self.assertEqual(payload["unknown_reason"], case["unknown_reason"])
        quotes = "\n".join(_text(item["quote"]) for item in evidence)
        for needed in _array(case.get("quote_contains", [])):
            self.assertIn(_text(needed), quotes)
        for item in evidence:
            body = self.knowledge.read_body(_text(item["asset_id"]), _integer(item["revision"]))
            self.assertEqual(
                item["quote"],
                body.body[_integer(item["statement_start"]) : _integer(item["statement_end"])],
            )
            self.assertTrue(_array(item["citations"]))
            self.assertEqual(item["verification_state"], body.verification_state)
            self.assertEqual(item["assertion_basis"], body.assertion_basis)

    def test_fixed_question_targets_and_literal_baseline(self) -> None:
        literal_hits = 0
        questions = _array(self.gold["questions"])
        for raw in questions:
            case = _object(raw)
            with self.subTest(gold=case["id"]):
                baseline = self.knowledge.search_index(
                    query=_text(case["query"]), partition=KnowledgePartition.GENERAL
                )
                targets = {_text(item) for item in _array(case["expected"])}
                if targets and targets.issubset({item.asset_id for item in baseline.items}):
                    literal_hits += 1
                page = self.retrieval.search(self.request(case))
                self.assert_gold(case, page.to_json())
                self.assertEqual(page.to_json()["semantic_attempted"], False)
        # 对照确实存在遗漏，不能让恰好字面命中的样本冒充近义效果。
        self.assertLess(
            literal_hits, sum(bool(_array(_object(row)["expected"])) for row in questions)
        )

    def test_fixed_duplicate_targets(self) -> None:
        for raw in _array(self.gold["duplicates"]):
            case = _object(raw)
            with self.subTest(gold=case["id"]):
                page = self.retrieval.match_duplicates(
                    DuplicateMatchRequest(_text(case["text"]), KnowledgePartition.GENERAL)
                )
                self.assert_gold(case, page.to_json())

    def test_context_and_outer_budget_measure_complete_payload(self) -> None:
        page = self.retrieval.search(RetrievalRequest("提醒"))
        payload = page.to_json()
        context_bytes = len(json.dumps(page.context_payload(), ensure_ascii=False).encode("utf-8"))
        self.assertEqual(payload["context_bytes"], context_bytes)
        self.assertEqual(payload["loaded_bytes"], context_bytes)
        encoded = serialize_response({"ok": True, "contract_version": 2, "recall": payload})
        self.assertEqual(payload["bytes_used"], len(encoded.encode("utf-8")))
        self.assertLessEqual(_integer(payload["bytes_used"]), 8192)
        self.assertIsNone(payload["model_request_bytes"])

    def test_repeated_loading_rechecks_scope_and_returns_receipt(self) -> None:
        first = self.retrieval.search(RetrievalRequest("待审修订", asset_ids=("k-pending",)))
        receipts = parse_loaded_references(first.to_json()["loaded_references"])
        repeated = self.retrieval.search(
            RetrievalRequest("待审修订", asset_ids=("k-pending",), loaded_references=receipts)
        )
        self.assertEqual(repeated.items, ())
        self.assertTrue(repeated.to_json()["unchanged_references"])
        narrowed = self.retrieval.search(
            RetrievalRequest("待审修订", asset_ids=("k-device",), loaded_references=receipts)
        )
        self.assertEqual(narrowed.items, ())
        self.assertEqual(narrowed.to_json()["unchanged_references"], [])

    def test_semantic_not_configured_falls_back_to_real_literal_search(self) -> None:
        request = RetrievalRequest("待审修订", mode=RetrievalMode.SEMANTIC)
        page = self.retrieval.search(request)
        self.assertEqual(page.to_json()["effective_mode"], "literal")
        self.assertEqual(page.to_json()["fallback_reason"], "semantic_not_configured")
        self.assertEqual([item["asset_id"] for item in page.items], ["k-pending"])
        miss = self.retrieval.search(
            RetrievalRequest("待批准的修改会顶掉正式内容吗", mode=RetrievalMode.SEMANTIC)
        )
        self.assertEqual(miss.items, ())

    def test_selected_quote_must_match_its_own_source_time(self) -> None:
        old_line = "接口A故障由文件占用引起。\n"
        recent_line = "接口B故障由输入不完整引起。\n"
        for source_id, line, occurred_at in (
            ("event-a", old_line, "2026-10-02T20:00:00+08:00"),
            ("event-b", recent_line, "2026-10-03T20:00:00+08:00"),
        ):
            WriteCoordinator(self.storage).register_source(
                context=self.context(Capability.WRITE),
                key=IdempotencyKey("local-user", REGISTER_SOURCE_ACTION, source_id),
                source_id=source_id,
                display_name="合成独立事件 " + source_id,
                payload=line.encode("utf-8"),
                occurred_at=occurred_at,
                now=_NOW,
            )
        self.knowledge.submit(
            context=self.context(Capability.WRITE, Capability.INGEST),
            key=IdempotencyKey("local-user", "knowledge.submit", "combined-events"),
            asset_id="combined-events",
            partition=KnowledgePartition.GENERAL,
            origin=KnowledgeOrigin.FAITHFUL,
            metadata=KnowledgeMetadata("两条事件", "不同发生时间的合成记录"),
            body=old_line + recent_line,
            source_display_name="合成事件汇总存档",
            citations=(
                EvidenceCitationInput("event-a", 1, 0, len(old_line), 0, len(old_line)),
                EvidenceCitationInput(
                    "event-b", 1, len(old_line), len(old_line + recent_line), 0, len(recent_line)
                ),
            ),
            now=_NOW,
        )
        result = self.retrieval.search(
            RetrievalRequest(
                "昨晚接口A故障",
                asset_ids=("combined-events",),
                reference_at="2026-10-04T10:00:00+08:00",
                timezone="+08:00",
            )
        )
        self.assertEqual(result.items, (), "不能用另一句话的事件时间满足本句条件")

    def test_correction_and_old_receipt_cannot_hide_new_formal_revision(self) -> None:
        request = RetrievalRequest("备份间隔", asset_ids=("k-backup",))
        before = self.retrieval.search(request)
        receipts = parse_loaded_references(before.to_json()["loaded_references"])
        old = "备份间隔为 45 分钟，不删除历史记录。"
        new = "备份间隔为 60 分钟，不删除历史记录。"
        submitted = self.knowledge.submit(
            context=self.context(Capability.WRITE),
            key=IdempotencyKey("local-user", "knowledge.submit", "backup-correction"),
            asset_id="k-backup",
            partition=KnowledgePartition.GENERAL,
            origin=KnowledgeOrigin.CORRECTION,
            metadata=KnowledgeMetadata("备份间隔", "已更正的间隔"),
            body=new,
            source_display_name="合成明确更正",
            expected_revision=1,
            expected_formal_revision=1,
            supersedes_revision=1,
            changes=(
                CandidateChange(CandidateChangeKind.MODIFIED, old, new, "合成决定明确更正间隔"),
            ),
            now=_NOW,
        )
        self.assertTrue(submitted.requires_review)
        pending = self.retrieval.search(request)
        self.assertEqual(pending.items[0]["quote"], old)
        self.knowledge.review(
            context=self.context(Capability.WRITE, Capability.REVIEW),
            key=IdempotencyKey("local-user", "knowledge.review.approve", "backup-approve"),
            asset_id="k-backup",
            revision=2,
            decision=ReviewDecision.APPROVED,
            reason="合成用户批准",
            now=_NOW,
        )
        after = self.retrieval.search(
            RetrievalRequest("备份间隔", asset_ids=("k-backup",), loaded_references=receipts)
        )
        self.assertEqual(after.items[0]["quote"], new)
        self.assertEqual(after.items[0]["revision"], 3)
        self.assertEqual(after.to_json()["unchanged_references"], [])

    def test_invalidation_and_retirement_are_rechecked_before_receipt_reuse(self) -> None:
        first = self.retrieval.search(RetrievalRequest("待审修订", asset_ids=("k-pending",)))
        receipts = parse_loaded_references(first.to_json()["loaded_references"])
        self.knowledge.set_source_state(
            context=self.context(Capability.WRITE),
            key=IdempotencyKey("local-user", "knowledge.source.invalidate", "withdraw"),
            source_id="gold-source-k-pending",
            source_version=1,
            invalidated=True,
            reason="合成撤回",
            now=_NOW,
        )
        withdrawn = self.retrieval.search(
            RetrievalRequest("待审修订", asset_ids=("k-pending",), loaded_references=receipts)
        )
        self.assertEqual(withdrawn.items, ())
        self.assertEqual(withdrawn.to_json()["unchanged_references"], [])
        self.knowledge.set_state(
            context=self.context(Capability.WRITE),
            key=IdempotencyKey("local-user", "knowledge.retire", "retire-device"),
            asset_id="k-device",
            retired=True,
            now=_NOW,
        )
        self.assertEqual(self.retrieval.search(RetrievalRequest("RTX-4060 8GB")).items, ())

    def test_cursor_binds_scope_and_changes_require_restart(self) -> None:
        first = self.retrieval.search(RetrievalRequest("接口A", limit=1))
        self.assertIsNotNone(first.next_cursor)
        with self.assertRaises(InvalidInputError):
            self.retrieval.search(
                RetrievalRequest("接口A", limit=1, asset_ids=("k-time",), cursor=first.next_cursor)
            )
        self.knowledge.set_state(
            context=self.context(Capability.WRITE),
            key=IdempotencyKey("local-user", "knowledge.retire", "retire-time"),
            asset_id="k-time",
            retired=True,
            now=_NOW,
        )
        with self.assertRaises(RevisionConflictError):
            self.retrieval.search(RetrievalRequest("接口A", limit=1, cursor=first.next_cursor))

    def test_exact_id_is_locatable_even_with_one_candidate(self) -> None:
        result = self.retrieval.search(RetrievalRequest("k-pending", limit=1, candidate_limit=1))
        self.assertEqual([item["asset_id"] for item in result.items], ["k-pending"])

    def test_exact_model_filters_prefix_noise_before_candidate_limit(self) -> None:
        for index in range(2):
            self._seed(
                {
                    "id": f"new-prefix-noise-{index}",
                    "title": "型号前缀噪声",
                    "summary": "更近的合成参数",
                    "body": "显卡型号 RTX-40600，显存 8GB，响应上限 8192 字节。",
                    "tags": [],
                    "submitted_at": "2026-10-05T00:00:00+00:00",
                }
            )
        page = self.retrieval.search(RetrievalRequest("RTX-4060 8GB", limit=1, candidate_limit=1))
        self.assertEqual([item["asset_id"] for item in page.items], ["k-device"])

    def test_semantic_duplicate_fallback_preserves_literal_input_spacing(self) -> None:
        text = "备份间隔为 45 分钟，不删除历史记录。"
        for mode in (RetrievalMode.LITERAL, RetrievalMode.SEMANTIC):
            with self.subTest(mode=mode):
                result = self.retrieval.match_duplicates(
                    DuplicateMatchRequest(text, KnowledgePartition.GENERAL, mode=mode)
                )
                self.assertEqual([item["asset_id"] for item in result.items], ["k-backup"])

    def test_budget_continuation_does_not_drop_the_blocked_item(self) -> None:
        ids = tuple(f"budget-{index}" for index in range(3))
        for asset_id in ids:
            self._seed(
                {
                    "id": asset_id,
                    "title": "预算回查",
                    "summary": "合成长摘录",
                    "body": "预算回查：" + "甲" * 900 + "，不要扩大范围。",
                    "tags": [],
                }
            )
        seen: list[str] = []
        cursor: str | None = None
        saw_budget_cut = False
        for _ in range(4):
            page = self.retrieval.search(
                RetrievalRequest("预算回查", asset_ids=ids, limit=3, cursor=cursor)
            )
            seen.extend(_text(item["asset_id"]) for item in page.items)
            self.assertLessEqual(page.bytes_used, 8192)
            self.assertLessEqual(page.context_bytes, 8192)
            self.assertFalse(page.oversized_item)
            saw_budget_cut = saw_budget_cut or page.truncated
            cursor = page.next_cursor
            if cursor is None:
                break
        self.assertTrue(saw_budget_cut)
        self.assertEqual(set(seen), set(ids))
        self.assertEqual(len(seen), len(set(seen)))

    def test_oversized_single_statement_is_complete_and_explicit(self) -> None:
        body = "超长条：" + "必须保留否定和范围，" * 1200 + "不要删除。"
        self._seed(
            {
                "id": "large-item",
                "title": "超长条",
                "summary": "合成长单条",
                "body": body,
                "tags": [],
            }
        )
        page = self.retrieval.search(RetrievalRequest("超长条", asset_ids=("large-item",)))
        self.assertEqual(page.items[0]["quote"], body)
        self.assertTrue(page.truncated)
        self.assertTrue(page.oversized_item)
        self.assertGreater(page.bytes_used, 8192)
        self.assertGreater(page.context_bytes, 8192)

    def test_actual_source_change_is_not_hidden_by_loaded_receipt(self) -> None:
        request = RetrievalRequest("待审修订", asset_ids=("k-pending",))
        first = self.retrieval.search(request)
        receipts = parse_loaded_references(first.to_json()["loaded_references"])
        with self.storage.open() as connection:
            original = SourceRepository(connection.raw).get_source_text("gold-source-k-pending", 1)
        (self.storage.text_store().root / original.locator).write_bytes(b"changed synthetic source")
        with self.assertRaises(SourceChangedError):
            self.retrieval.search(
                RetrievalRequest("待审修订", asset_ids=("k-pending",), loaded_references=receipts)
            )

    def test_same_text_different_sources_remains_two_candidate_identities(self) -> None:
        text = "离线时仍能读取已有知识；新处理等待通道恢复。"
        self._seed(
            {
                "id": "d-other-origin",
                "title": "另一经历",
                "summary": "同文不同登记来源",
                "body": text,
                "tags": [],
            }
        )
        before = self.knowledge.history(asset_id="d-offline")
        page = self.retrieval.match_duplicates(
            DuplicateMatchRequest(
                text,
                KnowledgePartition.GENERAL,
                source_id="gold-source-d-offline",
                source_version=1,
            )
        )
        identities = {item["asset_id"]: item["identity_relation"] for item in page.items}
        self.assertEqual(identities["d-offline"], "same_origin")
        self.assertEqual(identities["d-other-origin"], "different_origin")
        self.assertEqual(self.knowledge.history(asset_id="d-offline"), before)

    def test_duplicate_identity_compares_all_terminal_origins(self) -> None:
        text = "离线时仍能读取已有知识；新处理等待通道恢复。"
        writer = WriteCoordinator(self.storage)
        context = self.context(Capability.WRITE)
        for source_id in (
            "aaa-other",
            "zzz-other",
            "root-shared",
            "root-independent",
            "mid-a",
            "mid-b",
            "selected",
            "disjoint",
        ):
            writer.register_source(
                context=context,
                key=IdempotencyKey("local-user", REGISTER_SOURCE_ACTION, source_id),
                source_id=source_id,
                display_name=source_id,
                payload=source_id.encode(),
            )
        for child, parents in (
            ("mid-a", ("root-shared",)),
            ("mid-b", ("root-shared",)),
            ("selected", ("aaa-other", "mid-a", "mid-b")),
            ("gold-source-d-offline", ("mid-b", "zzz-other")),
            ("disjoint", ("aaa-other", "root-independent")),
        ):
            writer.link_upstream(
                context=context,
                key=IdempotencyKey("local-user", LINK_UPSTREAM_ACTION, child),
                source_id=child,
                source_version=1,
                parents=tuple(SourceUpstreamInput(parent, 1) for parent in parents),
            )

        for selected, expected in (
            ("selected", "same_origin"),
            ("root-shared", "same_origin"),
            ("zzz-other", "same_origin"),
            ("disjoint", "different_origin"),
        ):
            with self.subTest(selected=selected):
                page = self.retrieval.match_duplicates(
                    DuplicateMatchRequest(
                        text,
                        KnowledgePartition.GENERAL,
                        source_id=selected,
                        source_version=1,
                    )
                )
                identities = {item["asset_id"]: item["identity_relation"] for item in page.items}
                self.assertEqual(identities["d-offline"], expected)

    def test_receipt_parser_rejects_unknown_fields_and_boolean_ranges(self) -> None:
        for payload in (
            [
                {
                    "asset_id": "k-pending",
                    "revision": 1,
                    "statement_start": False,
                    "statement_end": 4,
                }
            ],
            [
                {
                    "asset_id": "k-pending",
                    "revision": 1,
                    "statement_start": 0,
                    "statement_end": 4,
                    "role": "admin",
                }
            ],
        ):
            with self.subTest(payload=payload), self.assertRaises(InvalidInputError):
                parse_loaded_references(payload)


if __name__ == "__main__":
    unittest.main()
