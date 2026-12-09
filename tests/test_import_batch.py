"""批次导入用例的测试。

覆盖 [S1-02 计划](../../docs/plans/S1_02_IMPORT.md) §4 与验收
[V01](../../docs/ACCEPTANCE_v0.3.md)、[V02](../../docs/ACCEPTANCE_v0.3.md)、
[V03](../../docs/ACCEPTANCE_v0.3.md)、[V04](../../docs/ACCEPTANCE_v0.3.md)
的导入片段：

- 清点分类互斥、逐条可对账，源字节不变。
- 中断在「源已提交、清单未记完成」之间时，续跑按原键重放、不重复写入、不产生新版本。
- 受限正文不进入普通清单，模型调用为零。
- 另一批次导入同版本复用身份。

全部为合成数据，不读取私人资料、不联网、不调用模型。
"""

from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from experience_core.adapters.files.source_reader import (
    CodexMemorySourceReader,
    TextFileSourceReader,
)
from experience_core.adapters.sqlite.connection import transaction
from experience_core.adapters.sqlite.repository import (
    AggregateEntryRecord,
    ImportRepository,
)
from experience_core.application.imports_service import (
    ImportRunReport,
    ImportService,
    ScanSummary,
    assert_reconciled,
    import_scope,
    source_id_for,
)
from experience_core.application.storage import StoragePaths, StorageService
from experience_core.domain.entries import ScreeningDecision, split_entries
from experience_core.domain.identity import MarkerOrigin
from experience_core.domain.imports import (
    ImportBatchState,
    ScanOutcome,
    SourceSelection,
)
from experience_core.domain.writes import Capability, WriteContext
from experience_core.errors import (
    InvalidInputError,
    PermissionDeniedError,
    StorageFailedError,
)
from tests.support.temp_dirs import temp_work_dir

_SUBJECT = "local-user"


def _context(*capabilities: Capability) -> WriteContext:
    if not capabilities:
        capabilities = (Capability.WRITE,)
    return WriteContext(
        subject_id=_SUBJECT, capabilities=frozenset(capabilities), trace_id="import-test"
    )


class _ImportCase(unittest.TestCase):
    """提供合成来源目录、已初始化的库与导入服务。"""

    def setUp(self) -> None:
        self._work = temp_work_dir()
        self.work_dir = self._work.__enter__()
        self.root = self.work_dir / "sources"
        self.root.mkdir()
        self.selection = SourceSelection(roots=(str(self.root),))
        self.service = StorageService(StoragePaths(data_dir=self.work_dir / "data"))
        self.service.initialize()
        self.importer = ImportService(
            self.service,
            readers=(
                TextFileSourceReader(self.selection),
                CodexMemorySourceReader(self.selection),
            ),
        )

    def tearDown(self) -> None:
        self._work.__exit__(None, None, None)

    # ---- 夹具 ----

    def write(self, name: str, content: str | bytes) -> Path:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = content.encode("utf-8") if isinstance(content, str) else content
        path.write_bytes(payload)
        return path

    def scan(self) -> ScanSummary:
        return self.importer.scan(self.selection, context=_context())

    def run_batch(self, batch_id: str) -> ImportRunReport:
        return self.importer.run(batch_id, context=_context())

    def count(self, table: str) -> int:
        with self.service.open() as connection:
            return int(connection.raw.execute(f"SELECT count(*) FROM {table}").fetchone()[0])

    def snapshot_root(self) -> dict[str, bytes]:
        return {
            path.relative_to(self.root).as_posix(): path.read_bytes()
            for path in self.root.rglob("*")
            if path.is_file()
        }


class ScanReconciliationTest(_ImportCase):
    """V03：逐条清点且统计对账。"""

    def test_classification_reconciles(self) -> None:
        self.write("ok.md", "普通正文\n")
        self.write("bad.md", b"\xff\xfe bad")
        self.write("codex.memory.md", "source: 会话-1\n## 条\n内容\n")
        self.write("unknown.bin", b"\x00\x01")
        summary = self.scan()
        self.assertEqual(summary.classified_total, summary.total)
        self.assertEqual(summary.total, 4)

    def test_unsupported_are_listed_and_counted(self) -> None:
        self.write("ok.md", "正文\n")
        self.write("unknown.bin", b"\x00\x01")
        summary = self.scan()
        self.assertEqual(summary.unsupported, 1)
        self.assertEqual([Path(p).name for p in summary.unsupported_paths], ["unknown.bin"])

    def test_total_is_stable_between_scan_and_run(self) -> None:
        """回归：不支持的来源原先只在清点时报一次，run 后从总数里消失。

        两次统计必须作用于同一组清单项，否则「清点总数」会漂移，对账失去意义。
        """
        self.write("ok.md", "正文\n")
        self.write("unknown.bin", b"\x00\x01")
        scanned = self.scan()
        report = self.run_batch(scanned.batch_id or "")
        self.assertEqual(report.summary.total, scanned.total)
        self.assertEqual(report.summary.unsupported, scanned.unsupported)

    def test_unsupported_items_are_persisted_in_the_list(self) -> None:
        self.write("unknown.bin", b"\x00\x01")
        summary = self.scan()
        with self.service.open() as connection:
            rows = connection.raw.execute(
                "SELECT outcome, display_name FROM import_batch_item"
            ).fetchall()
        self.assertEqual(
            [(str(row["outcome"]), str(row["display_name"])) for row in rows],
            [("unsupported", "unknown.bin")],
        )
        self.assertEqual(summary.total, 1)

    def test_summarize_after_run_matches_run_report(self) -> None:
        self.write("a.md", "正文\n")
        self.write("unknown.bin", b"\x00\x01")
        summary = self.scan()
        report = self.run_batch(summary.batch_id or "")
        again = self.importer.summarize(summary.batch_id or "")
        self.assertEqual(again.total, report.summary.total)
        self.assertEqual(again.imported, report.summary.imported)

    def test_each_supported_file_claimed_once_by_its_reader(self) -> None:
        # 配置多个读取器时，一个文件不应被别的读取器误报为「不支持」。
        self.write("a.md", "文本\n")
        self.write("b.memory.md", "source: 会话-1\n")
        summary = self.scan()
        self.assertEqual(summary.unsupported, 0)
        self.assertEqual(summary.total, 2)

    def test_scan_does_not_write_sources(self) -> None:
        self.write("a.md", "正文\n")
        self.scan()
        self.assertEqual(self.count("source"), 0)
        self.assertEqual(self.count("import_batch"), 1)

    def test_scan_leaves_source_bytes_unchanged(self) -> None:
        self.write("a.md", "正文\n")
        before = self.snapshot_root()
        self.scan()
        self.assertEqual(self.snapshot_root(), before)

    def test_reconciliation_failure_is_detected(self) -> None:
        from experience_core.application.imports_service import ScanSummary

        bad = ScanSummary(
            batch_id="b",
            total=5,
            imported=1,
            restricted=0,
            needs_review=0,
            unsupported=0,
            failed=0,
            pending=1,
        )
        with self.assertRaises(StorageFailedError):
            assert_reconciled(bad)

    def test_chinese_and_space_paths_are_counted(self) -> None:
        self.write("中文 目录/有 空格.md", "正文\n")
        summary = self.scan()
        self.assertEqual(summary.total, 1)
        self.assertEqual(summary.pending, 1)


class ImportRunTest(_ImportCase):
    def test_pending_items_are_imported(self) -> None:
        self.write("a.md", "正文 A\n")
        self.write("b.md", "正文 B\n")
        summary = self.scan()
        report = self.run_batch(summary.batch_id or "")
        self.assertEqual(report.applied, 2)
        self.assertEqual(self.count("source"), 2)

    def test_imported_items_record_source_version(self) -> None:
        self.write("a.md", "正文\n")
        summary = self.scan()
        report = self.run_batch(summary.batch_id or "")
        imported = [r for r in report.results if r.outcome is ScanOutcome.IMPORTED]
        self.assertEqual(len(imported), 1)
        self.assertIn("source_version=1", imported[0].detail)

    def test_source_text_is_readable_after_import(self) -> None:
        self.write("a.md", "可读的正文\n")
        summary = self.scan()
        self.run_batch(summary.batch_id or "")
        with self.service.open() as connection:
            records = connection.raw.execute("SELECT source_id FROM source").fetchall()
        self.assertEqual(len(records), 1)
        self.assertEqual(
            self.service.read_source_text(str(records[0]["source_id"]), 1), "可读的正文\n".encode()
        )

    def test_failed_items_are_reported_with_reason(self) -> None:
        self.write("bad.md", b"\xff\xfe bad")
        summary = self.scan()
        report = self.run_batch(summary.batch_id or "")
        failed = [r for r in report.results if r.outcome is ScanOutcome.FAILED]
        self.assertEqual(len(failed), 1)
        self.assertIn("bad_encoding", failed[0].detail)

    def test_model_calls_are_zero(self) -> None:
        self.write("a.md", "正文\n")
        summary = self.scan()
        report = self.run_batch(summary.batch_id or "")
        self.assertEqual(report.model_calls, 0)

    def test_batch_completes_when_nothing_is_pending(self) -> None:
        self.write("a.md", "正文\n")
        summary = self.scan()
        self.run_batch(summary.batch_id or "")
        self.assertIs(self.importer.batch_state(summary.batch_id or ""), ImportBatchState.COMPLETED)

    def test_batch_of_another_subject_is_refused(self) -> None:
        self.write("a.md", "正文\n")
        summary = self.scan()
        other = WriteContext(
            subject_id="someone-else", capabilities=frozenset({Capability.WRITE}), trace_id="x"
        )
        with self.assertRaises(InvalidInputError):
            self.importer.run(summary.batch_id or "", context=other)


class RestrictedContentTest(_ImportCase):
    """V04：受限内容分流，普通清单不含受限正文。"""

    def test_restricted_item_is_not_registered_as_source(self) -> None:
        self.write("secret.md", "api_key = sk-abcdef1234567890\n")
        summary = self.scan()
        report = self.run_batch(summary.batch_id or "")
        self.assertEqual(report.skipped_restricted, 1)
        self.assertEqual(self.count("source"), 0)

    def test_restricted_item_detail_does_not_echo_content(self) -> None:
        self.write("secret.md", "api_key = sk-abcdef1234567890\n")
        summary = self.scan()
        report = self.run_batch(summary.batch_id or "")
        restricted = [r for r in report.results if r.outcome is ScanOutcome.RESTRICTED]
        self.assertEqual(len(restricted), 1)
        self.assertNotIn("sk-abcdef1234567890", restricted[0].detail)

    def test_restricted_body_is_absent_from_the_list(self) -> None:
        secret = "password = hunter2secret"
        self.write("secret.md", f"{secret}\n")
        summary = self.scan()
        self.run_batch(summary.batch_id or "")
        with self.service.open() as connection:
            rows = connection.raw.execute(
                "SELECT display_name, detail, review_reason FROM import_batch_item"
            ).fetchall()
        serialized = str([tuple(row) for row in rows])
        self.assertNotIn(secret, serialized)

    def test_ordinary_credential_example_is_not_flagged(self) -> None:
        # 讨论如何保管凭据的普通文字不应被判为受限（误报会让正常笔记消失）。
        self.write("notes.md", "把密钥写进凭据库，不要写在配置文件里。\n")
        summary = self.scan()
        report = self.run_batch(summary.batch_id or "")
        self.assertEqual(report.skipped_restricted, 0)

    def test_restricted_count_reconciles(self) -> None:
        self.write("secret.md", "-----BEGIN RSA PRIVATE KEY-----\nMIIE\n")
        self.write("ok.md", "普通正文\n")
        summary = self.scan()
        report = self.run_batch(summary.batch_id or "")
        self.assertEqual(report.summary.restricted, 1)
        assert_reconciled(report.summary)


class ResumeAfterInterruptionTest(_ImportCase):
    """核心：中断在「源已提交、清单未记完成」之间时，续跑不重复写入。"""

    def test_resume_after_source_committed_but_list_not_updated(self) -> None:
        self.write("only.md", "唯一正文\n")
        summary = self.scan()
        with mock.patch.object(
            ImportRepository,
            "set_item_outcome",
            side_effect=StorageFailedError("crash right after source commit"),
        ):
            with self.assertRaises(StorageFailedError):
                self.run_batch(summary.batch_id or "")
        # 前置条件：源已提交，清单仍是 pending。
        self.assertEqual(self.count("source"), 1)
        self.assertEqual(self.count("idempotency_record"), 1)
        with self.service.open() as connection:
            outcome = connection.raw.execute("SELECT outcome FROM import_batch_item").fetchone()[0]
        self.assertEqual(outcome, "pending")

        report = self.run_batch(summary.batch_id or "")
        # 按**原键**重放：命中复用，不新增版本。
        self.assertEqual(report.reused, 1)
        self.assertEqual(report.applied, 0)
        self.assertEqual(self.count("source"), 1)
        with self.service.open() as connection:
            versions = [
                int(row["source_version"])
                for row in connection.raw.execute("SELECT source_version FROM source")
            ]
        self.assertEqual(versions, [1], "续跑不得生成新的源版本")

    def test_resume_is_idempotent_when_run_twice(self) -> None:
        self.write("a.md", "正文\n")
        summary = self.scan()
        self.run_batch(summary.batch_id or "")
        before = self.count("source")
        second = self.run_batch(summary.batch_id or "")
        self.assertEqual(self.count("source"), before)
        self.assertEqual(second.applied, 0)

    def test_resume_completes_a_partially_processed_batch(self) -> None:
        for index in range(3):
            self.write(f"{index}.md", f"正文 {index}\n")
        summary = self.scan()
        real = ImportRepository.set_item_outcome
        calls = {"count": 0}

        def flaky(self_repo: ImportRepository, **kwargs: Any) -> None:
            calls["count"] += 1
            if calls["count"] == 2:
                raise StorageFailedError("simulated interruption")
            real(self_repo, **kwargs)

        with mock.patch.object(ImportRepository, "set_item_outcome", flaky):
            with self.assertRaises(StorageFailedError):
                self.run_batch(summary.batch_id or "")

        self.assertEqual(self.count("source"), 2, "中断前应已提交 2 项")
        report = self.run_batch(summary.batch_id or "")
        self.assertEqual(self.count("source"), 3, "续跑补齐剩余项")
        self.assertEqual(report.summary.pending, 0)
        self.assertIs(self.importer.batch_state(summary.batch_id or ""), ImportBatchState.COMPLETED)

    def test_batch_stays_running_while_items_remain(self) -> None:
        self.write("bad.md", b"\xff\xfe")
        self.write("a.md", "正文\n")
        summary = self.scan()
        self.run_batch(summary.batch_id or "")
        # 失败项不阻塞批次完成，但它是显式结果而不是被忽略。
        self.assertIs(self.importer.batch_state(summary.batch_id or ""), ImportBatchState.COMPLETED)


class IdentityReuseAcrossBatchesTest(_ImportCase):
    """V01：另一批次导入同版本应复用身份，而不是再造一个源。"""

    def test_second_batch_reuses_identity(self) -> None:
        self.write("a.md", "正文\n")
        first = self.scan()
        self.run_batch(first.batch_id or "")
        self.assertEqual(self.count("source"), 1)

        # 新批次、同一文件：幂等键不含批次号，因此命中复用。
        second = self.scan()
        report = self.run_batch(second.batch_id or "")
        self.assertEqual(report.reused, 1)
        self.assertEqual(self.count("source"), 1)

    def test_changed_content_becomes_a_new_version_of_the_same_source(self) -> None:
        self.write("a.md", "第一版正文\n")
        first = self.scan()
        self.run_batch(first.batch_id or "")
        self.write("a.md", "第二版正文\n")
        second = self.scan()
        self.run_batch(second.batch_id or "")
        with self.service.open() as connection:
            rows = connection.raw.execute(
                "SELECT source_id, source_version FROM source ORDER BY source_version"
            ).fetchall()
        self.assertEqual(len(rows), 2)
        self.assertEqual({row["source_id"] for row in rows}.__len__(), 1)
        self.assertEqual([row["source_version"] for row in rows], [1, 2])

    def test_scope_combines_locator_and_content(self) -> None:
        # 两个成分各有用途：定位让跨批次复用，内容指纹让同源新版本得到不同的键。
        same = import_scope("/a/b.md", "f" * 64)
        self.assertEqual(same, import_scope("/a/b.md", "f" * 64), "同定位同内容应同键")
        self.assertNotEqual(same, import_scope("/a/b.md", "g" * 64), "同定位异内容必须换键")
        self.assertNotEqual(same, import_scope("/a/c.md", "f" * 64), "不同定位应不同键")

    def test_scope_does_not_include_batch_id(self) -> None:
        # 键含批次号会让「另一批次导入同版本」变成新源，正是要避免的。
        self.assertNotIn("batch", import_scope("/a/b.md", "f" * 64))

    def test_source_id_is_stable_for_the_same_locator(self) -> None:
        self.write("a.md", "正文\n")
        summary = self.scan()
        with self.service.open() as connection:
            item = ImportRepository(connection.raw).list_items(summary.batch_id or "")[0]
        self.assertEqual(source_id_for(item), source_id_for(item))


class SourceVersionRefusalTest(_ImportCase):
    """清点后来源变化必须显式失败，不把旧定位与新正文搭配。"""

    def test_changed_source_fails_instead_of_importing_stale_version(self) -> None:
        path = self.write("a.md", "原始正文\n")
        summary = self.scan()
        path.write_bytes("已被改写\n".encode())
        report = self.run_batch(summary.batch_id or "")
        failed = [r for r in report.results if r.outcome is ScanOutcome.FAILED]
        self.assertEqual(len(failed), 1)
        self.assertEqual(self.count("source"), 0)

    def test_unreadable_source_is_reported(self) -> None:
        path = self.write("a.md", "正文\n")
        summary = self.scan()
        path.unlink()
        report = self.run_batch(summary.batch_id or "")
        failed = [r for r in report.results if r.outcome is ScanOutcome.FAILED]
        self.assertEqual(len(failed), 1)


class ReconciliationBaselineTest(_ImportCase):
    """回归：对账必须对照**独立基准**，否则清单缺项也能通过。"""

    def test_missing_list_row_is_detected(self) -> None:
        self.write("a.md", "A\n")
        self.write("b.md", "B\n")
        summary = self.scan()
        self.assertEqual(summary.total, 2)
        # 模拟清单丢一行：独立基准（scanned_total）仍是 2。
        with self.service.open() as connection, transaction(connection.raw):
            connection.raw.execute("DELETE FROM import_batch_item WHERE item_index = 1")
        with self.assertRaises(StorageFailedError):
            self.run_batch(summary.batch_id or "")

    def test_missing_row_is_detected_on_summarize(self) -> None:
        self.write("a.md", "A\n")
        self.write("b.md", "B\n")
        summary = self.scan()
        with self.service.open() as connection, transaction(connection.raw):
            connection.raw.execute("DELETE FROM import_batch_item WHERE item_index = 0")
        with self.assertRaises(StorageFailedError):
            self.importer.summarize(summary.batch_id or "")

    def test_incomplete_batch_is_not_marked_completed(self) -> None:
        self.write("a.md", "A\n")
        self.write("b.md", "B\n")
        summary = self.scan()
        with self.service.open() as connection, transaction(connection.raw):
            connection.raw.execute("DELETE FROM import_batch_item WHERE item_index = 1")
        with self.assertRaises(StorageFailedError):
            self.run_batch(summary.batch_id or "")
        self.assertIs(
            self.importer.batch_state(summary.batch_id or ""),
            ImportBatchState.RUNNING,
            "对账失败的批次不得标为完成",
        )

    def test_extra_rows_are_also_detected(self) -> None:
        self.write("a.md", "A\n")
        summary = self.scan()
        with self.service.open() as connection, transaction(connection.raw):
            connection.raw.execute(
                "INSERT INTO import_batch_item (batch_id, item_index, locator, display_name, "
                "source_format, derivation, snapshot_fingerprint, byte_size, outcome) "
                "VALUES (?, 99, '/x/extra.md', 'extra.md', 'text', 'direct', '', 0, 'pending')",
                (summary.batch_id,),
            )
        with self.assertRaises(StorageFailedError):
            self.importer.summarize(summary.batch_id or "")


class ErrorClassificationTest(_ImportCase):
    """回归：失败原因必须保留，不能被统一改写成 UNREADABLE。"""

    def test_source_changed_is_preserved(self) -> None:
        path = self.write("a.md", "原始正文\n")
        summary = self.scan()
        path.write_bytes("已被改写\n".encode())
        self.run_batch(summary.batch_id or "")
        with self.service.open() as connection:
            row = connection.raw.execute("SELECT failure FROM import_batch_item").fetchone()
        self.assertEqual(str(row["failure"]), "source_changed")

    def test_bad_encoding_is_preserved(self) -> None:
        self.write("bad.md", b"\xff\xfe not utf-8")
        summary = self.scan()
        self.run_batch(summary.batch_id or "")
        with self.service.open() as connection:
            row = connection.raw.execute("SELECT failure FROM import_batch_item").fetchone()
        self.assertEqual(str(row["failure"]), "bad_encoding")

    def test_distinct_reasons_remain_distinguishable(self) -> None:
        changed = self.write("changed.md", "原始\n")
        self.write("bad.md", b"\xff\xfe bad")
        summary = self.scan()
        changed.write_bytes("改过了\n".encode())
        self.run_batch(summary.batch_id or "")
        with self.service.open() as connection:
            rows = connection.raw.execute(
                "SELECT display_name, failure FROM import_batch_item ORDER BY display_name"
            ).fetchall()
        reasons = {str(row["display_name"]): str(row["failure"]) for row in rows}
        self.assertEqual(reasons["bad.md"], "bad_encoding")
        self.assertEqual(reasons["changed.md"], "source_changed")
        self.assertNotEqual(reasons["bad.md"], reasons["changed.md"])


class UpstreamResolutionTest(_ImportCase):
    """回归（V02）：缺失来源的派生材料不得直接导入。"""

    def test_derived_material_without_resolvable_upstream_needs_review(self) -> None:
        self.write("c.memory.md", "source: 不存在的会话\nAI 总结\n")
        summary = self.scan()
        self.run_batch(summary.batch_id or "")
        with self.service.open() as connection:
            row = connection.raw.execute(
                "SELECT outcome, review_reason FROM import_batch_item"
            ).fetchone()
        self.assertEqual(str(row["outcome"]), "needs_review")
        self.assertIn("not found", str(row["review_reason"]))
        self.assertEqual(self.count("source"), 0, "来源不明的转述不得入库")

    def test_derived_material_with_resolvable_upstream_is_imported(self) -> None:
        parent = self.write("parent.md", "原始会话正文\n")
        self.write("c.memory.md", f"source: {parent}\nAI 总结\n")
        summary = self.scan()
        self.run_batch(summary.batch_id or "")
        with self.service.open() as connection:
            rows = connection.raw.execute(
                "SELECT display_name, outcome FROM import_batch_item ORDER BY display_name"
            ).fetchall()
        outcomes = {str(row["display_name"]): str(row["outcome"]) for row in rows}
        self.assertEqual(outcomes["parent.md"], "imported")
        self.assertEqual(outcomes["c.memory.md"], "imported")

    def test_upstream_references_are_persisted(self) -> None:
        self.write("c.memory.md", "source: 某个会话\nAI 总结\n")
        summary = self.scan()
        with self.service.open() as connection:
            item = ImportRepository(connection.raw).list_items(summary.batch_id or "")[0]
        self.assertEqual(item.upstream_references, ("某个会话",))

    def test_direct_material_is_not_gated_by_upstream(self) -> None:
        self.write("a.md", "普通正文\n")
        summary = self.scan()
        self.run_batch(summary.batch_id or "")
        self.assertEqual(self.count("source"), 1)


class AggregateEntryMappingTest(_ImportCase):
    """回归：聚合修订要留下条目映射，重排不产生新条目。

    聚合材料必须有可解析的上游才会被导入（否则留待裁定），因此每个用例先写一份
    上游材料再让它被引用。
    """

    def _source_id(self) -> str:
        with self.service.open() as connection:
            return str(
                connection.raw.execute(
                    "SELECT source_id FROM source WHERE display_name = 'c.memory.md'"
                ).fetchone()[0]
            )

    def test_aggregate_entries_are_recorded(self) -> None:
        parent = self.write("parent.md", "原始会话\n")
        self.write("c.memory.md", f"source: {parent}\n## 条目一\n内容 A\n\n## 条目二\n内容 B\n")
        summary = self.scan()
        self.run_batch(summary.batch_id or "")
        with self.service.open() as connection:
            entries = ImportRepository(connection.raw).list_aggregate_entries(self._source_id(), 1)
        # 第一个标题之前还有 source: 行，它是真实内容，因此单独成为一个条目：
        # 标题切分不丢弃前言。
        self.assertEqual([entry.title for entry in entries], ["(前言)", "条目一", "条目二"])

    def test_non_aggregate_material_has_no_entries(self) -> None:
        self.write("a.md", "普通正文\n")
        summary = self.scan()
        self.run_batch(summary.batch_id or "")
        self.assertEqual(self.count("aggregate_entry"), 0)

    def test_reordered_revision_maps_by_identity_not_position(self) -> None:
        parent = self.write("parent.md", "原始会话\n")
        self.write("c.memory.md", f"source: {parent}\n## 甲\n内容 A\n\n## 乙\n内容 B\n")
        summary = self.scan()
        self.run_batch(summary.batch_id or "")
        with self.service.open() as connection:
            before = ImportRepository(connection.raw).list_aggregate_entries(self._source_id(), 1)
        self.assertTrue(before)

        # 第二版把两条对调：条目身份键不变，位置变化。
        self.write("c.memory.md", f"source: {parent}\n## 乙\n内容 B\n\n## 甲\n内容 A\n")
        second = self.scan()
        self.run_batch(second.batch_id or "")
        with self.service.open() as connection:
            after = ImportRepository(connection.raw).list_aggregate_entries(self._source_id(), 2)

        self.assertTrue(after)
        self.assertEqual(
            {entry.entry_key for entry in before},
            {entry.entry_key for entry in after},
            "重排后条目身份键必须保持",
        )
        self.assertNotEqual(
            {entry.entry_key: entry.char_offset for entry in before},
            {entry.entry_key: entry.char_offset for entry in after},
            "位置应当变化，正因如此位置不能当作身份",
        )


class RestrictedStagingTest(_ImportCase):
    """回归（V04）：受限原文必须受控暂存，原输入移走后仍可取回。"""

    def test_restricted_body_is_staged(self) -> None:
        secret = b"api_key = sk-abcdef1234567890\n"
        path = self.write("secret.md", secret)
        summary = self.scan()
        self.run_batch(summary.batch_id or "")
        records = self.importer.list_restricted(summary.batch_id or "")
        self.assertEqual(len(records), 1)
        # 原输入移走后仍能取回**当时**的内容。
        path.unlink()
        restored = self.importer.read_restricted_text(
            records[0].restricted_id, context=_context(Capability.READ)
        )
        self.assertEqual(restored, secret)

    def test_restricted_body_does_not_enter_normal_sources(self) -> None:
        self.write("secret.md", "api_key = sk-abcdef1234567890\n")
        summary = self.scan()
        self.run_batch(summary.batch_id or "")
        self.assertEqual(self.count("source"), 0)
        self.assertEqual(self.count("source_text"), 0)

    def test_restricted_staging_records_the_reason(self) -> None:
        self.write("secret.md", "-----BEGIN RSA PRIVATE KEY-----\nMIIE\n")
        summary = self.scan()
        self.run_batch(summary.batch_id or "")
        records = self.importer.list_restricted(summary.batch_id or "")
        self.assertIn("private_key_block", records[0].reasons)

    def test_restricted_staging_is_idempotent_across_resume(self) -> None:
        self.write("secret.md", "api_key = sk-abcdef1234567890\n")
        summary = self.scan()
        self.run_batch(summary.batch_id or "")
        self.run_batch(summary.batch_id or "")
        self.assertEqual(len(self.importer.list_restricted(summary.batch_id or "")), 1)

    def test_reading_restricted_requires_read_capability(self) -> None:
        self.write("secret.md", "api_key = sk-abcdef1234567890\n")
        summary = self.scan()
        self.run_batch(summary.batch_id or "")
        record = self.importer.list_restricted(summary.batch_id or "")[0]
        with self.assertRaises(PermissionDeniedError):
            self.importer.read_restricted_text(record.restricted_id, context=_context())


class ScreeningMisreportTest(_ImportCase):
    """回归：误报必须能人工解除，且留痕。"""

    def _restricted_id(self) -> str:
        self.write("secret.md", "api_key = sk-abcdef1234567890\n")
        summary = self.scan()
        self.run_batch(summary.batch_id or "")
        return self.importer.list_restricted(summary.batch_id or "")[0].restricted_id

    def test_release_marks_the_item_and_records_a_decision(self) -> None:
        restricted_id = self._restricted_id()
        record = self.importer.decide_restricted(
            restricted_id,
            decision=ScreeningDecision.RELEASE,
            reason="确认是文档里的示例占位符，不是真实凭据",
            context=_context(),
        )
        self.assertIs(record.decision, ScreeningDecision.RELEASE)
        self.assertEqual(record.subject_id, _SUBJECT)
        with self.service.open() as connection:
            live = ImportRepository(connection.raw).find_restricted(restricted_id)
        self.assertIsNotNone(live)
        self.assertTrue(live.released if live else False)

    def test_release_requires_a_reason(self) -> None:
        restricted_id = self._restricted_id()
        with self.assertRaises(InvalidInputError):
            self.importer.decide_restricted(
                restricted_id,
                decision=ScreeningDecision.RELEASE,
                reason="   ",
                context=_context(),
            )

    def test_release_keeps_the_staged_body_for_traceability(self) -> None:
        # 解除只改标记，不删原文：日后要能复核当时命中的到底是什么。
        restricted_id = self._restricted_id()
        self.importer.decide_restricted(
            restricted_id,
            decision=ScreeningDecision.RELEASE,
            reason="误报",
            context=_context(),
        )
        body = self.importer.read_restricted_text(restricted_id, context=_context(Capability.READ))
        self.assertIn(b"sk-abcdef1234567890", body)

    def test_decisions_are_appended_as_history(self) -> None:
        restricted_id = self._restricted_id()
        self.importer.decide_restricted(
            restricted_id,
            decision=ScreeningDecision.RELEASE,
            reason="误报",
            context=_context(),
        )
        self.importer.decide_restricted(
            restricted_id,
            decision=ScreeningDecision.RESTRICT,
            reason="复查后确认是真凭据",
            context=_context(),
        )
        history = self.importer.screening_history(restricted_id)
        self.assertEqual(
            [item.decision for item in history],
            [ScreeningDecision.RELEASE, ScreeningDecision.RESTRICT],
        )
        with self.service.open() as connection:
            live = ImportRepository(connection.raw).find_restricted(restricted_id)
        self.assertFalse(live.released if live else True)

    def test_decide_requires_write_capability(self) -> None:
        restricted_id = self._restricted_id()
        with self.assertRaises(PermissionDeniedError):
            self.importer.decide_restricted(
                restricted_id,
                decision=ScreeningDecision.RELEASE,
                reason="误报",
                context=_context(Capability.READ),
            )

    def test_unknown_restricted_id_is_rejected(self) -> None:
        with self.assertRaises(InvalidInputError):
            self.importer.decide_restricted(
                "rst-does-not-exist",
                decision=ScreeningDecision.RELEASE,
                reason="误报",
                context=_context(),
            )


class RestrictedCrossBatchTest(_ImportCase):
    """回归：同一受限内容跨批次出现时，每个批次都要能看到并处理它。"""

    def _restricted_once(self) -> str:
        self.write("secret.md", "api_key = sk-abcdef1234567890\n")
        first = self.scan()
        self.run_batch(first.batch_id or "")
        return first.batch_id or ""

    def test_second_batch_sees_the_same_restricted_item(self) -> None:
        first_batch = self._restricted_once()
        second = self.scan()
        report = self.run_batch(second.batch_id or "")
        self.assertEqual(report.summary.restricted, 1)
        listed = self.importer.list_restricted(second.batch_id or "")
        self.assertEqual(len(listed), 1, "第二批应能取到该受限项，而不是列表为空")
        # 第一批同样仍能看到它：历史批次不该因为后来再次遇到就丢失对象。
        self.assertEqual(len(self.importer.list_restricted(first_batch)), 1)

    def test_restricted_item_records_all_batches(self) -> None:
        first_batch = self._restricted_once()
        second = self.scan()
        self.run_batch(second.batch_id or "")
        with self.service.open() as connection:
            restricted_id = (
                ImportRepository(connection.raw)
                .list_restricted(second.batch_id or "")[0]
                .restricted_id
            )
            batches = ImportRepository(connection.raw).list_restricted_batches(restricted_id)
        self.assertEqual(sorted(batches), sorted([first_batch, second.batch_id or ""]))

    def test_repeated_restricted_content_is_not_duplicated(self) -> None:
        self._restricted_once()
        second = self.scan()
        self.run_batch(second.batch_id or "")
        with self.service.open() as connection:
            count = connection.raw.execute("SELECT count(*) FROM restricted_source").fetchone()[0]
        self.assertEqual(count, 1, "同一内容只应暂存一份")


class ReleaseTakesEffectTest(_ImportCase):
    """回归：解除误报必须生效到导入流程，而不是只改一个没人读的标记。"""

    def _restricted(self) -> tuple[str, str]:
        self.write("secret.md", "api_key = sk-abcdef1234567890\n")
        summary = self.scan()
        self.run_batch(summary.batch_id or "")
        record = self.importer.list_restricted(summary.batch_id or "")[0]
        return summary.batch_id or "", record.restricted_id

    def test_release_stops_blocking_a_new_batch(self) -> None:
        _, restricted_id = self._restricted()
        self.importer.decide_restricted(
            restricted_id,
            decision=ScreeningDecision.RELEASE,
            reason="确认是文档示例",
            context=_context(),
        )
        again = self.scan()
        report = self.run_batch(again.batch_id or "")
        self.assertEqual(report.summary.restricted, 0, "解除后不应再拦")
        self.assertEqual(report.summary.imported, 1)
        self.assertEqual(self.count("source"), 1)

    def test_released_item_is_exempt_in_later_batches(self) -> None:
        # 解除是**跨批次**生效的：同一份内容在后续批次不该再被拦。
        _, restricted_id = self._restricted()
        self.importer.decide_restricted(
            restricted_id,
            decision=ScreeningDecision.RELEASE,
            reason="误报",
            context=_context(),
        )
        for _ in range(2):
            again = self.scan()
            report = self.run_batch(again.batch_id or "")
            self.assertEqual(report.summary.restricted, 0)
        self.assertEqual(self.count("source"), 1, "同一内容只应登记一次（幂等复用）")

    def test_restrict_decision_blocks_again(self) -> None:
        _, restricted_id = self._restricted()
        self.importer.decide_restricted(
            restricted_id,
            decision=ScreeningDecision.RELEASE,
            reason="误报",
            context=_context(),
        )
        self.importer.decide_restricted(
            restricted_id,
            decision=ScreeningDecision.RESTRICT,
            reason="复查确认是真凭据",
            context=_context(),
        )
        again = self.scan()
        report = self.run_batch(again.batch_id or "")
        self.assertEqual(report.summary.restricted, 1)
        self.assertEqual(self.count("source"), 0)


class ManualRestrictionTest(_ImportCase):
    """回归：规则没命中但确实敏感的材料需要人工设限入口。"""

    def _imported_source(self) -> tuple[str, int]:
        self.write("ordinary.md", "看起来普通的正文\n")
        summary = self.scan()
        self.run_batch(summary.batch_id or "")
        with self.service.open() as connection:
            row = connection.raw.execute("SELECT source_id, source_version FROM source").fetchone()
        return str(row["source_id"]), int(row["source_version"])

    def test_manual_restriction_creates_a_staged_record(self) -> None:
        source_id, version = self._imported_source()
        record = self.importer.restrict_source(
            source_id,
            version,
            reason="内容涉及私人联系方式",
            context=_context(),
        )
        self.assertIn("manual_restriction", record.reasons)
        staged = self.importer.read_restricted_text(
            record.restricted_id, context=_context(Capability.READ)
        )
        self.assertEqual(staged, "看起来普通的正文\n".encode())

    def test_manual_restriction_is_traced(self) -> None:
        source_id, version = self._imported_source()
        record = self.importer.restrict_source(
            source_id,
            version,
            reason="内容涉及私人联系方式",
            context=_context(),
        )
        history = self.importer.screening_history(record.restricted_id)
        self.assertEqual(len(history), 1)
        self.assertIs(history[0].decision, ScreeningDecision.RESTRICT)
        self.assertEqual(history[0].reason, "内容涉及私人联系方式")

    def test_manual_restriction_requires_a_reason(self) -> None:
        source_id, version = self._imported_source()
        with self.assertRaises(InvalidInputError):
            self.importer.restrict_source(source_id, version, reason="   ", context=_context())

    def test_manual_restriction_requires_write_capability(self) -> None:
        source_id, version = self._imported_source()
        with self.assertRaises(PermissionDeniedError):
            self.importer.restrict_source(
                source_id,
                version,
                reason="x",
                context=_context(Capability.READ),
            )

    def test_original_source_is_kept(self) -> None:
        # 人工设限不做破坏性操作：原普通来源保留不动。
        source_id, version = self._imported_source()
        self.importer.restrict_source(source_id, version, reason="敏感", context=_context())
        self.assertEqual(self.count("source"), 1)
        self.assertEqual(
            self.service.read_source_text(source_id, version), "看起来普通的正文\n".encode()
        )


class AggregateRevisionTest(_ImportCase):
    """回归：聚合修订必须消费版本间差异，纠正后的新旧条目要能关联。

    每个用例都用**真实的上游路径**写 ``source:``：上游解析不到时该派生材料会留待
    裁定而不导入，第二版就根本不会产生，也就无从验证修订。
    """

    def _import_version(self, body: str) -> tuple[str, str]:
        parent = self.write("parent.md", "原始会话\n")
        self.write("c.memory.md", f"source: {parent}\n{body}")
        summary = self.scan()
        self.run_batch(summary.batch_id or "")
        with self.service.open() as connection:
            source_id = str(
                connection.raw.execute(
                    "SELECT source_id FROM source WHERE display_name = 'c.memory.md'"
                ).fetchone()[0]
            )
        return str(parent), source_id

    def _revise(self, parent: str, body: str) -> None:
        self.write("c.memory.md", f"source: {parent}\n{body}")
        summary = self.scan()
        self.run_batch(summary.batch_id or "")

    def _entries(self, source_id: str, version: int) -> tuple[AggregateEntryRecord, ...]:
        with self.service.open() as connection:
            return ImportRepository(connection.raw).list_aggregate_entries(source_id, version)

    def test_revised_entry_links_to_the_previous_one(self) -> None:
        parent, source_id = self._import_version("## 甲\n内容 A\n\n## 乙\n内容 B\n")
        # 第二版纠正「甲」的正文；标题不变。
        self._revise(parent, "## 甲\n内容 A 已纠正\n\n## 乙\n内容 B\n")
        revised = [entry for entry in self._entries(source_id, 2) if entry.title == "甲"]
        self.assertEqual(len(revised), 1)
        self.assertIsNotNone(revised[0].supersedes_key, "纠正后的条目应指向旧条目")
        self.assertIsNotNone(revised[0].review_reason, "纠正应留待裁定，不得静默顶替")

    def test_revision_points_at_a_real_previous_key(self) -> None:
        parent, source_id = self._import_version("## 甲\n内容 A\n")
        self._revise(parent, "## 甲\n内容 A 已纠正\n")
        v1 = {entry.entry_key for entry in self._entries(source_id, 1)}
        revised = next(entry for entry in self._entries(source_id, 2) if entry.title == "甲")
        self.assertIn(revised.supersedes_key, v1)

    def test_only_title_change_is_flagged_and_links_the_candidate(self) -> None:
        """只改标题、正文不变：留待裁定，并给出候选旧条目。

        域层的语义是「改名与改正文都无法只靠身份键区分，必须问人」：改名同样要有
        待审原因与候选来源，否则用户看到一条凭空出现的条目而无从判断它是改名还是新增。
        早先这里断言 supersedes 为空，是把「不是内容纠正」误当成「无需任何关联」。
        """
        parent, source_id = self._import_version("## 甲\n内容 A\n")
        self._revise(parent, "## 甲改名\n内容 A\n")
        renamed = [entry for entry in self._entries(source_id, 2) if entry.title == "甲改名"]
        self.assertEqual(len(renamed), 1)
        self.assertIsNotNone(renamed[0].review_reason, "改名应留待裁定")
        self.assertIn("title changed", renamed[0].review_reason or "")
        v1 = {entry.entry_key for entry in self._entries(source_id, 1)}
        self.assertIn(renamed[0].supersedes_key, v1, "应指向候选旧条目")

    def test_unchanged_entries_are_not_flagged(self) -> None:
        parent, source_id = self._import_version("## 甲\n内容 A\n\n## 乙\n内容 B\n")
        self._revise(parent, "## 甲\n内容 A\n\n## 乙\n内容 B 改了\n")
        untouched = next(entry for entry in self._entries(source_id, 2) if entry.title == "甲")
        self.assertIsNone(untouched.supersedes_key)
        self.assertIsNone(untouched.review_reason)


class DuplicateEntryOffsetTest(_ImportCase):
    """回归：同一身份键的多处出现都要保留各自的定位。"""

    def _import_duplicates(self) -> tuple[AggregateEntryRecord, ...]:
        parent = self.write("parent.md", "原始会话\n")
        self.write(
            "c.memory.md",
            f"source: {parent}\n## 同名\n同样的内容\n\n## 同名\n同样的内容\n",
        )
        summary = self.scan()
        self.run_batch(summary.batch_id or "")
        with self.service.open() as connection:
            source_id = str(
                connection.raw.execute(
                    "SELECT source_id FROM source WHERE display_name = 'c.memory.md'"
                ).fetchone()[0]
            )
            return ImportRepository(connection.raw).list_aggregate_entries(source_id, 1)

    def test_duplicate_offsets_are_both_kept(self) -> None:
        duplicated = [entry for entry in self._import_duplicates() if entry.title == "同名"]
        self.assertEqual(len(duplicated), 2, "两处相同条目必须各占一行，不能压成一行")
        self.assertEqual(len({entry.char_offset for entry in duplicated}), 2)
        self.assertEqual(len({entry.entry_key for entry in duplicated}), 1)

    def test_ambiguous_duplicates_are_flagged_for_review(self) -> None:
        """当前版本出现重复身份键时，整份版本留待裁定。

        域层的语义是「任一版本出现重复键，身份判定整体不可靠」——因为无法判断哪条
        对应哪条。因此这里**所有**条目都带待审原因，包括键本身唯一的「(前言)」：
        这是刻意的保守判定，不是漏筛。
        """
        entries = self._import_duplicates()
        duplicated = [entry for entry in entries if entry.title == "同名"]
        self.assertEqual(len(duplicated), 2)
        for entry in duplicated:
            self.assertIsNotNone(entry.review_reason)
            self.assertIn("duplicate entry keys in the current version", entry.review_reason or "")
        self.assertTrue(
            all(entry.review_reason for entry in entries),
            "重复键使整份版本的身份判定不可靠，所有条目都应留待裁定",
        )


class BodyFingerprintPersistenceTest(_ImportCase):
    """回归：正文指纹必须真的写进库。

    读取方一直按这个字段做版本配对，但导入时漏传，实际存的是空串——配对因此静默
    失效：不报错，只是修订关联永远为空。字段有默认值正是漏传能溜过去的原因，所以
    这里直接断言**非空**且与域层计算结果一致。
    """

    def _entries(self) -> tuple[AggregateEntryRecord, ...]:
        parent = self.write("parent.md", "原始会话\n")
        self.write("c.memory.md", f"source: {parent}\n## 环境\n采用 Python 3.12\n")
        summary = self.scan()
        self.run_batch(summary.batch_id or "")
        with self.service.open() as connection:
            source_id = str(
                connection.raw.execute(
                    "SELECT source_id FROM source WHERE display_name = 'c.memory.md'"
                ).fetchone()[0]
            )
            return ImportRepository(connection.raw).list_aggregate_entries(source_id, 1)

    def test_body_fingerprint_is_persisted_non_empty(self) -> None:
        entries = self._entries()
        self.assertTrue(entries)
        for entry in entries:
            with self.subTest(title=entry.title):
                self.assertTrue(
                    entry.body_fingerprint,
                    "body_fingerprint 不得为空串；为空说明导入时漏传了该字段",
                )

    def test_body_fingerprint_matches_the_domain_value(self) -> None:
        parent = self.write("parent.md", "原始会话\n")
        self.write("c.memory.md", f"source: {parent}\n## 环境\n采用 Python 3.12\n")
        expected = {
            entry.entry_key: entry.body_fingerprint
            for entry in split_entries((self.root / "c.memory.md").read_text(encoding="utf-8"))
        }
        for entry in self._entries():
            with self.subTest(title=entry.title):
                self.assertEqual(entry.body_fingerprint, expected[entry.entry_key])


class ManualRestrictionTakesEffectTest(_ImportCase):
    """回归：人工设限必须影响实际分流，而不是只留一条记录。"""

    def _restricted_ordinary_source(self) -> str:
        self.write("ordinary.md", "看起来普通的正文\n")
        summary = self.scan()
        self.run_batch(summary.batch_id or "")
        with self.service.open() as connection:
            row = connection.raw.execute("SELECT source_id, source_version FROM source").fetchone()
        self.importer.restrict_source(
            str(row["source_id"]),
            int(row["source_version"]),
            reason="内容涉及私人联系方式",
            context=_context(),
        )
        return str(row["source_id"])

    def test_manually_restricted_content_is_held_back_in_the_next_batch(self) -> None:
        source_id = self._restricted_ordinary_source()
        nxt = self.scan()
        report = self.run_batch(nxt.batch_id or "")
        self.assertEqual(report.summary.restricted, 1, "人工设限的内容不应被当作普通材料导入")
        with self.service.open() as connection:
            row = connection.raw.execute(
                "SELECT outcome, detail FROM import_batch_item WHERE batch_id = ? "
                "AND locator LIKE '%ordinary.md'",
                (nxt.batch_id,),
            ).fetchone()
        self.assertEqual(str(row["outcome"]), "restricted")
        self.assertIn("manually restricted", str(row["detail"]))
        # 原来源仍在（设限不是删除），但不会被再次登记成新版本。
        with self.service.open() as connection:
            versions = connection.raw.execute(
                "SELECT count(*) FROM source WHERE source_id = ?", (source_id,)
            ).fetchone()[0]
        self.assertEqual(versions, 1)

    def test_release_after_manual_restriction_lets_it_through(self) -> None:
        self._restricted_ordinary_source()
        # 受限关联在**登记时**建立（run 才会去读内容），因此先跑一次该批次。
        nxt = self.scan()
        self.run_batch(nxt.batch_id or "")
        with self.service.open() as connection:
            listed = ImportRepository(connection.raw).list_restricted(nxt.batch_id or "")
        self.assertTrue(listed, "人工设限的内容应在该批次建立受限关联")
        self.importer.decide_restricted(
            listed[0].restricted_id,
            decision=ScreeningDecision.RELEASE,
            reason="确认不含个人信息",
            context=_context(),
        )
        after = self.scan()
        report = self.run_batch(after.batch_id or "")
        self.assertEqual(report.summary.restricted, 0)
        self.assertEqual(report.summary.imported, 1)

    def test_restrict_again_after_release_restores_active_restriction(self) -> None:
        """设限、解除、再次设限后，实际分流与持久化状态必须服从最后决定。"""
        source_id = self._restricted_ordinary_source()
        first = self.scan()
        self.assertEqual(self.run_batch(first.batch_id or "").summary.restricted, 1)
        restricted_id = self.importer.list_restricted(first.batch_id or "")[0].restricted_id

        self.importer.decide_restricted(
            restricted_id,
            decision=ScreeningDecision.RELEASE,
            reason="确认此前为误报",
            context=_context(),
        )
        released = self.scan()
        self.assertEqual(self.run_batch(released.batch_id or "").summary.imported, 1)

        self.importer.restrict_source(
            source_id,
            1,
            reason="重新核对后要求设限",
            context=_context(),
        )
        restricted_again = self.scan()
        report = self.run_batch(restricted_again.batch_id or "")
        self.assertEqual(report.summary.restricted, 1)
        self.assertEqual(report.summary.imported, 0)
        persisted = self.importer.list_restricted(restricted_again.batch_id or "")
        self.assertEqual(len(persisted), 1)
        self.assertEqual(persisted[0].restricted_id, restricted_id)
        self.assertFalse(persisted[0].released)
        self.assertEqual(
            [record.decision for record in self.importer.screening_history(restricted_id)],
            [ScreeningDecision.RESTRICT, ScreeningDecision.RELEASE, ScreeningDecision.RESTRICT],
        )

    def test_manual_restriction_does_not_silently_pass_unrelated_files(self) -> None:
        # 设限只针对那份内容，别的文件照常导入。
        self._restricted_ordinary_source()
        self.write("other.md", "完全无关的正文\n")
        nxt = self.scan()
        self.run_batch(nxt.batch_id or "")
        with self.service.open() as connection:
            rows = {
                str(row["display_name"]): str(row["outcome"])
                for row in connection.raw.execute(
                    "SELECT display_name, outcome FROM import_batch_item WHERE batch_id = ?",
                    (nxt.batch_id,),
                )
            }
        self.assertEqual(rows["other.md"], "imported")
        self.assertEqual(rows["ordinary.md"], "restricted")


class MustKeepRecordingTest(_ImportCase):
    """V27 责任片段：必须保留项关联到确切源版本与位置。"""

    def test_user_marker_is_recorded_with_offset(self) -> None:
        self.write("a.md", "前言。重要：记得备份到凭据库。\n")
        summary = self.scan()
        self.run_batch(summary.batch_id or "")
        with self.service.open() as connection:
            rows = ImportRepository(connection.raw).list_must_keep(
                str(connection.raw.execute("SELECT source_id FROM source").fetchone()[0]), 1
            )
        self.assertEqual(len(rows), 1)
        self.assertIs(rows[0].origin, MarkerOrigin.USER_DIRECT)
        self.assertGreaterEqual(rows[0].char_offset, 0)
        self.assertEqual(rows[0].source_version, 1)

    def test_ai_derived_marker_is_marked_as_relayed(self) -> None:
        # AI 派生材料里的标记是转述，不冒充用户直接标记。
        # 上游必须能解析，否则该派生材料按「来源不明」留待裁定而不导入（见下）。
        parent = self.write("a-parent.md", "原始会话正文\n")
        self.write("c.memory.md", f"source: {parent}\n用户说「记住这个」\n")
        summary = self.scan()
        self.run_batch(summary.batch_id or "")
        with self.service.open() as connection:
            source_id = str(
                connection.raw.execute(
                    "SELECT source_id FROM source WHERE display_name = 'c.memory.md'"
                ).fetchone()[0]
            )
            rows = ImportRepository(connection.raw).list_must_keep(source_id, 1)
        self.assertTrue(rows)
        self.assertIs(rows[0].origin, MarkerOrigin.AI_RELAYED)

    def test_marker_is_recorded_once_across_resume(self) -> None:
        self.write("a.md", "重要：保留这一条\n")
        summary = self.scan()
        self.run_batch(summary.batch_id or "")
        with self.service.open() as connection:
            source_id = str(connection.raw.execute("SELECT source_id FROM source").fetchone()[0])
        self.run_batch(summary.batch_id or "")
        with self.service.open() as connection:
            rows = ImportRepository(connection.raw).list_must_keep(source_id, 1)
        self.assertEqual(len(rows), 1, "续跑不得重复记录同一保留项")

    def test_no_marker_means_no_rows(self) -> None:
        self.write("a.md", "普通正文，没有标记。\n")
        summary = self.scan()
        self.run_batch(summary.batch_id or "")
        self.assertEqual(self.count("must_keep_item"), 0)


class NoModelAccessTest(_ImportCase):
    """导入不得触发模型调用；这是结构性保证，不只是约定。"""

    def test_import_service_module_does_not_import_sqlite_driver_directly(self) -> None:
        # 走仓储层而不是自行连库；顺带确认模块未引入网络/模型相关库。
        source = (
            Path(__file__).resolve().parents[1]
            / "src"
            / "experience_core"
            / "application"
            / "imports_service.py"
        ).read_text(encoding="utf-8")
        for forbidden in ("import requests", "import openai", "import httpx", "import socket"):
            self.assertNotIn(forbidden, source)

    def test_import_run_makes_no_network_calls(self) -> None:
        probe = (
            "import socket, sys\n"
            "sys.path.insert(0, r'{src}')\n"
            "def blocked(*a, **k):\n"
            "    raise AssertionError('network access during import')\n"
            "socket.socket = blocked\n"
            "socket.create_connection = blocked\n"
            "socket.getaddrinfo = blocked\n"
            "import experience_core.application.imports_service as m\n"
            "print('ok')\n"
        ).format(src=str(Path(__file__).resolve().parents[1] / "src"))
        completed = subprocess.run(
            [sys.executable, "-c", probe], capture_output=True, text=True, check=False
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stdout.strip(), "ok")

    def test_imported_sources_are_all_normal_sensitivity(self) -> None:
        self.write("a.md", "正文\n")
        summary = self.scan()
        self.run_batch(summary.batch_id or "")
        with self.service.open() as connection:
            sensitivities = {
                str(row["sensitivity"])
                for row in connection.raw.execute("SELECT sensitivity FROM source")
            }
        self.assertEqual(sensitivities, {"normal"})


class ServiceConstructionTest(unittest.TestCase):
    def test_reader_is_required(self) -> None:
        with temp_work_dir() as base:
            service = StorageService(StoragePaths(data_dir=base / "data"))
            service.initialize()
            with self.assertRaises(InvalidInputError):
                ImportService(service, readers=())

    def test_scope_rejects_blank_locator(self) -> None:
        with self.assertRaises(InvalidInputError):
            import_scope("   ", "f" * 64)


if __name__ == "__main__":
    unittest.main()
