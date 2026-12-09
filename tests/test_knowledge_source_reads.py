"""交付一来源读取闭环：仅使用临时磁盘库与合成材料。"""

from __future__ import annotations

import unittest
from unittest import mock

from experience_core.adapters.sqlite.repository import SourceRepository
from experience_core.application.knowledge import KnowledgeService, serialize_response
from experience_core.application.storage import StoragePaths, StorageService
from experience_core.application.writes import REGISTER_SOURCE_ACTION, WriteCoordinator
from experience_core.domain.candidates import CandidateChange
from experience_core.domain.evidence import (
    EvidenceCitationInput,
    parse_citations_payload,
    remap_citations,
)
from experience_core.domain.knowledge import (
    CONTRACT_VERSION,
    INDEX_MAX_BYTES,
    EvidenceRoleRecordInput,
    KnowledgeMetadata,
    KnowledgeOrigin,
    KnowledgePartition,
)
from experience_core.domain.storage import CandidateChangeKind, EvidenceRole, Sensitivity
from experience_core.domain.writes import Capability, IdempotencyKey, WriteContext
from experience_core.errors import InvalidInputError, SourceChangedError, SourceRestrictedError
from tests.support.temp_dirs import temp_work_dir

_NOW = "2026-10-03T00:00:00+00:00"


class SourceReadTest(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = temp_work_dir()
        self.directory = self._temp.__enter__()
        self.storage = StorageService(StoragePaths(self.directory / "synthetic-data"))
        self.storage.initialize(now=_NOW)
        self.knowledge = KnowledgeService(self.storage)
        self.context = WriteContext(
            "synthetic-user",
            frozenset((Capability.WRITE, Capability.INGEST)),
            "synthetic-sources",
        )

    def tearDown(self) -> None:
        self._temp.__exit__(None, None, None)

    def submit(
        self,
        asset_id: str,
        *,
        body: str | None = None,
        evidence_roles: tuple[EvidenceRoleRecordInput, ...] = (),
        citations: tuple[EvidenceCitationInput, ...] = (),
    ) -> None:
        self.knowledge.submit(
            context=self.context,
            key=IdempotencyKey("synthetic-user", "knowledge.submit", asset_id),
            asset_id=asset_id,
            partition=KnowledgePartition.PERSONAL,
            origin=KnowledgeOrigin.FAITHFUL,
            metadata=KnowledgeMetadata(asset_id, "合成摘要"),
            body="合成正文 " + asset_id if body is None else body,
            source_display_name="合成材料",
            evidence_roles=evidence_roles,
            citations=citations,
            now=_NOW,
        )

    def register_source(
        self,
        source_id: str,
        body: str,
        *,
        derived_from_source_id: str | None = None,
        derived_from_source_version: int | None = None,
        display_name: str | None = None,
        sensitivity: Sensitivity = Sensitivity.NORMAL,
    ) -> None:
        WriteCoordinator(self.storage).register_source(
            context=self.context,
            key=IdempotencyKey("synthetic-user", REGISTER_SOURCE_ACTION, source_id),
            source_id=source_id,
            display_name="合成材料 " + source_id if display_name is None else display_name,
            payload=body.encode("utf-8"),
            origin_uri="synthetic://" + source_id,
            derived_from_source_id=derived_from_source_id,
            derived_from_source_version=derived_from_source_version,
            now=_NOW,
            sensitivity=sensitivity,
        )

    def invalidate(self, asset_id: str) -> None:
        self.knowledge.set_source_state(
            context=self.context,
            key=IdempotencyKey("synthetic-user", "knowledge.source.invalidate", asset_id),
            source_id="knowledge-source-" + asset_id,
            source_version=1,
            invalidated=True,
            reason="合成来源撤回",
            now=_NOW,
        )

    def test_default_reads_exclude_withdrawn_sources(self) -> None:
        self.submit("k-withdrawn")
        self.invalidate("k-withdrawn")
        self.assertEqual(self.knowledge.search_index().items, ())
        self.assertEqual(self.knowledge.profile().sections[0]["items"], [])
        self.assertEqual(
            self.knowledge.read_body("k-withdrawn", 1).to_json()["evidence_state"],
            "invalidated",
        )

    def test_missing_source_text_is_not_current_evidence(self) -> None:
        self.submit("k-missing")
        with self.storage.open() as connection:
            record = SourceRepository(connection.raw).get_source_text(
                "knowledge-source-k-missing", 1
            )
        target = (self.storage.paths.text_root / record.locator).resolve()
        self.assertTrue(target.is_relative_to(self.directory.resolve()))
        target.unlink()
        self.assertEqual(self.knowledge.search_index().items, ())
        self.assertEqual(self.knowledge.profile().sections[0]["items"], [])
        self.assertEqual(
            self.knowledge.read_body("k-missing", 1).to_json()["evidence_state"],
            "invalidated",
        )

    def test_invalidated_history_requires_explicit_index_flag(self) -> None:
        self.submit("k-history")
        self.invalidate("k-history")
        page = self.knowledge.search_index(include_invalidated=True)
        self.assertEqual([item.asset_id for item in page.items], ["k-history"])
        self.assertEqual(page.items[0].evidence_state, "invalidated")
        source = self.knowledge.source_page("k-history", 1).items[0]
        self.assertEqual(source["evidence_state"], "invalidated")
        self.assertTrue(source["locator_resolved"])
        self.assertIsNotNone(source["source_locator"])

    def test_filtering_continues_after_an_entire_unresolvable_page(self) -> None:
        # 首批 50 项都无法定位，后面的有效项仍应填满本页并可稳定续查。
        for index in range(50):
            asset_id = f"k-a-{index:02d}"
            self.submit(asset_id)
            with self.storage.open() as connection:
                record = SourceRepository(connection.raw).get_source_text(
                    "knowledge-source-" + asset_id, 1
                )
            target = (self.storage.paths.text_root / record.locator).resolve()
            self.assertTrue(target.is_relative_to(self.directory.resolve()))
            target.unlink()
        self.submit("k-z-first")
        self.submit("k-z-second")
        first = self.knowledge.search_index(limit=1)
        self.assertEqual([item.asset_id for item in first.items], ["k-z-first"])
        self.assertIsNotNone(first.next_cursor)
        second = self.knowledge.search_index(limit=1, cursor=first.next_cursor)
        self.assertEqual([item.asset_id for item in second.items], ["k-z-second"])
        self.assertIsNone(second.next_cursor)
        items = self.knowledge.profile(max_items=1).sections[0]["items"]
        assert isinstance(items, list)
        self.assertEqual(
            [item["asset_id"] for item in items],
            ["k-z-first"],
        )

    def test_known_upstream_withdrawal_invalidates_derived_references(self) -> None:
        self.register_source("original-event", "合成原始经历。")
        for source_id in ("summary-one", "summary-two"):
            self.register_source(
                source_id,
                "同一次合成经历的总结 " + source_id,
                derived_from_source_id="original-event",
                derived_from_source_version=1,
            )
            self.submit(
                "k-" + source_id,
                evidence_roles=(EvidenceRoleRecordInput(source_id, 1, EvidenceRole.SUMMARY),),
            )
        source = next(
            item
            for item in self.knowledge.source_page("k-summary-one", 1).items
            if item["source"] == {"source_id": "summary-one", "source_version": 1}
        )
        self.assertEqual(source["upstream_state"], "resolved")
        self.assertEqual(
            source["known_upstream"], [{"source_id": "original-event", "source_version": 1}]
        )
        self.knowledge.set_source_state(
            context=self.context,
            key=IdempotencyKey("synthetic-user", "knowledge.source.invalidate", "upstream"),
            source_id="original-event",
            source_version=1,
            invalidated=True,
            reason="合成原始经历撤回",
            now=_NOW,
        )
        self.assertEqual(self.knowledge.search_index().items, ())
        affected = self.knowledge.affected_by_source(source_id="original-event", source_version=1)
        self.assertEqual({item.asset_id for item in affected}, {"k-summary-one", "k-summary-two"})
        self.assertTrue(all(item.evidence_state == "invalidated" for item in affected))
        self.assertIn(
            "knowledge.source.invalidate",
            [item["action"] for item in self.knowledge.history(asset_id="k-summary-one")],
        )

    def test_unresolved_summary_keeps_material_identity_without_inventing_upstream(self) -> None:
        self.register_source("unresolved-summary", "只取得合成总结，未取得对话。")
        self.submit(
            "k-unresolved",
            evidence_roles=(
                EvidenceRoleRecordInput("unresolved-summary", 1, EvidenceRole.UNRESOLVED),
            ),
        )
        source = next(
            item
            for item in self.knowledge.source_page("k-unresolved", 1).items
            if item["role"] == "unresolved"
        )
        self.assertEqual(source["upstream_state"], "unresolved")
        self.assertEqual(source["known_upstream"], [])
        self.assertEqual(source["evidence_state"], "active")
        self.assertEqual(len(self.knowledge.search_index().items), 1)

    def test_same_text_and_same_name_do_not_merge_distinct_experiences(self) -> None:
        for suffix in ("one", "two"):
            self.register_source("event-" + suffix, "同名主体的合成经历。", display_name="同名材料")
            self.register_source(
                "summary-" + suffix,
                "同名主体的同文总结。",
                derived_from_source_id="event-" + suffix,
                derived_from_source_version=1,
                display_name="同名总结",
            )
            self.submit(
                "k-distinct-" + suffix,
                body="同名主体的同文结论。",
                evidence_roles=(
                    EvidenceRoleRecordInput("summary-" + suffix, 1, EvidenceRole.SUMMARY),
                ),
            )
        self.knowledge.set_source_state(
            context=self.context,
            key=IdempotencyKey("synthetic-user", "knowledge.source.invalidate", "one-only"),
            source_id="event-one",
            source_version=1,
            invalidated=True,
            reason="只撤回经历一",
            now=_NOW,
        )
        self.assertEqual(
            [item.asset_id for item in self.knowledge.search_index().items], ["k-distinct-two"]
        )
        self.assertEqual(
            {
                item.asset_id
                for item in self.knowledge.affected_by_source(
                    source_id="event-one", source_version=1
                )
            },
            {"k-distinct-one"},
        )

    def test_default_index_does_not_load_original_text(self) -> None:
        self.submit("k-metadata-only")
        with mock.patch(
            "experience_core.adapters.files.text_store.TextStore.read_bytes",
            side_effect=AssertionError("索引与简介不能加载原文正文"),
        ):
            self.assertEqual(len(self.knowledge.search_index().items), 1)
            items = self.knowledge.profile().sections[0]["items"]
            assert isinstance(items, list)
            self.assertEqual(len(items), 1)

    def test_sources_have_stable_pages_and_measure_the_actual_json(self) -> None:
        roles: list[EvidenceRoleRecordInput] = []
        for index in range(6):
            source_id = f"extra-{index}"
            self.register_source(source_id, "合成材料 " + source_id)
            roles.append(EvidenceRoleRecordInput(source_id, 1, EvidenceRole.SUPPORTING))
        self.submit("k-many-sources", evidence_roles=tuple(roles))
        cursor = None
        source_ids: list[str] = []
        while True:
            page = self.knowledge.source_page("k-many-sources", 1, limit=2, cursor=cursor)
            actual = len(
                serialize_response(
                    {"contract_version": CONTRACT_VERSION, "sources": page.to_json()}
                ).encode("utf-8")
            )
            self.assertEqual(page.bytes_used, actual)
            self.assertLessEqual(actual, INDEX_MAX_BYTES)
            for item in page.items:
                source = item["source"]
                assert isinstance(source, dict)
                source_id = source["source_id"]
                assert isinstance(source_id, str)
                source_ids.append(source_id)
            if page.next_cursor is None:
                break
            cursor = page.next_cursor
        self.assertEqual(len(source_ids), 7)
        self.assertEqual(source_ids, sorted(set(source_ids)))

    def test_citation_ranges_use_unicode_characters_and_survive_readback(self) -> None:
        body = "每周整理。😀保留约束。"
        self.register_source("unicode-original", body + "原文附加说明。")
        first = EvidenceCitationInput("unicode-original", 1, 0, 5, 0, 5)
        second = EvidenceCitationInput("unicode-original", 1, 5, len(body), 5, len(body))
        self.submit("k-cited", body=body, citations=(first, second))
        page = self.knowledge.citation_page("k-cited", 1, limit=1)
        self.assertEqual(page.items[0]["statement_end"], 5)
        self.assertEqual(page.items[0]["source_id"], "unicode-original")
        self.assertEqual(page.items[0]["evidence_state"], "current")
        self.assertIsNotNone(page.items[0]["source_locator"])
        second_page = self.knowledge.citation_page("k-cited", 1, limit=1, cursor=page.next_cursor)
        self.assertEqual(second_page.items[0]["statement_start"], 5)
        self.assertEqual(second_page.items[0]["statement_end"], len(body))
        self.assertIsNone(second_page.next_cursor)
        self.assertNotIn("body", second_page.items[0])

    def test_bad_citation_range_rejects_the_write(self) -> None:
        self.register_source("small-source", "短原文。")
        with self.assertRaises(InvalidInputError):
            self.submit(
                "k-bad-citation",
                body="合成结论。",
                citations=(EvidenceCitationInput("small-source", 1, 0, 5, 0, 100),),
            )
        self.assertEqual(self.knowledge.search_index().items, ())

    def test_corrupted_source_cannot_support_a_role_without_citations(self) -> None:
        self.register_source("corrupted-source", "原始合成材料。")
        with self.storage.open() as connection:
            record = SourceRepository(connection.raw).get_source_text("corrupted-source", 1)
        target = (self.storage.paths.text_root / record.locator).resolve()
        self.assertTrue(target.is_relative_to(self.directory.resolve()))
        target.write_bytes("已变化的合成材料。".encode())
        with self.assertRaises(SourceChangedError):
            self.submit(
                "k-corrupted",
                evidence_roles=(
                    EvidenceRoleRecordInput("corrupted-source", 1, EvidenceRole.PRIMARY),
                ),
            )
        self.assertEqual(self.knowledge.search_index().items, ())

    def test_restricted_source_cannot_become_an_ordinary_reference_or_upstream(self) -> None:
        self.register_source(
            "restricted-original", "合成受限材料。", sensitivity=Sensitivity.RESTRICTED
        )
        with self.assertRaises(SourceRestrictedError):
            self.submit(
                "k-restricted",
                evidence_roles=(
                    EvidenceRoleRecordInput("restricted-original", 1, EvidenceRole.PRIMARY),
                ),
            )
        with self.assertRaises(SourceRestrictedError):
            self.register_source(
                "derived-from-restricted",
                "合成派生材料。",
                derived_from_source_id="restricted-original",
                derived_from_source_version=1,
            )
        self.assertEqual(self.knowledge.search_index().items, ())

    def test_saved_changes_are_read_from_the_selected_revision(self) -> None:
        self.submit("k-change", body="长期约束保持。")
        self.knowledge.submit(
            context=self.context,
            key=IdempotencyKey("synthetic-user", "knowledge.submit", "saved-change"),
            asset_id="k-change",
            partition=KnowledgePartition.PERSONAL,
            origin=KnowledgeOrigin.INFERENCE,
            metadata=KnowledgeMetadata("合成补充", "合成摘要"),
            body="长期约束保持。近期结果新增。",
            source_display_name="合成新增材料",
            expected_revision=1,
            expected_formal_revision=1,
            changes=(CandidateChange(CandidateChangeKind.ADDED, "", "近期结果新增。", "合成依据"),),
            now=_NOW,
        )
        page = self.knowledge.change_page("k-change", 2)
        self.assertEqual(page.items[0]["kind"], "added")
        self.assertEqual(page.items[0]["replacement"], "近期结果新增。")
        self.assertEqual(page.items[0]["basis"], "合成依据")
        self.assertEqual(page.items[0]["formal_base_revision"], 1)
        self.assertEqual(self.knowledge.read_body("k-change", 1).body, "长期约束保持。")


class CitationInputTest(unittest.TestCase):
    def test_boolean_and_unknown_fields_are_rejected(self) -> None:
        valid = EvidenceCitationInput("source-1", 1, 0, 2, 0, 3).to_json()
        for malformed in ({**valid, "source_start": True}, {**valid, "unknown": "value"}):
            with self.subTest(payload=malformed), self.assertRaises(InvalidInputError):
                parse_citations_payload([malformed])
        self.assertEqual(parse_citations_payload([valid])[0].to_json(), valid)

    def test_exact_unchanged_claim_is_relocated_without_reusing_removed_claim(self) -> None:
        unchanged = EvidenceCitationInput("source-1", 1, 0, 3, 0, 3)
        removed = EvidenceCitationInput("source-2", 1, 4, 7, 0, 3)
        remapped = remap_citations(
            base_body="原约束。旧结果。",
            candidate_body="新增说明。原约束。",
            citations=(unchanged, removed),
        )
        self.assertEqual(remapped, (EvidenceCitationInput("source-1", 1, 5, 8, 0, 3),))

    def test_negation_or_scope_change_cannot_inherit_a_positive_substring(self) -> None:
        for before, after, claim in (
            ("喜欢跑步。", "不喜欢跑步。", "喜欢跑步"),
            ("仅 Windows：可以使用。", "跨平台：可以使用。", "可以使用"),
        ):
            start = before.index(claim)
            citation = EvidenceCitationInput(
                "source-1", 1, start, start + len(claim), 0, len(claim)
            )
            with self.subTest(before=before, after=after):
                self.assertEqual(
                    remap_citations(base_body=before, candidate_body=after, citations=(citation,)),
                    (),
                )

    def test_repeated_claim_requires_explicit_new_location(self) -> None:
        with self.assertRaises(InvalidInputError):
            remap_citations(
                base_body="原约束",
                candidate_body="原约束与原约束",
                citations=(EvidenceCitationInput("source-1", 1, 0, 3, 0, 3),),
            )


if __name__ == "__main__":
    unittest.main()
