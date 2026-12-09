"""写入闭环的集成测试：权限、幂等、版本校验、原子性与重启。

按规范 §5，可靠性用真实临时磁盘数据库验证，并在需要时关闭连接后重开；
覆盖 [验收标准](../docs/ACCEPTANCE_v0.3.md) V29 的可用片段：
「全部提交或全部回滚，不留下半次发布、重复事件或悬空正式引用」。

本文件只证明**本模块责任片段**；V29 的端到端判定仍依赖后续工作包接入的
发布语义，本模块不声明该案例通过。

全部数据为合成内容，不读取私人资料、不联网、不调用模型。
"""

from __future__ import annotations

import sqlite3
import subprocess
import sys
import textwrap
import threading
import unittest
from collections.abc import Callable
from unittest import mock

from experience_core.adapters.sqlite import schema
from experience_core.adapters.sqlite.repository import (
    AssetRepository,
    AuditRepository,
    HistoryCursor,
    HistoryPage,
    SourceRepository,
)
from experience_core.application.storage import StoragePaths, StorageService
from experience_core.application.writes import (
    PUBLISH_ASSET_ACTION,
    REGISTER_SOURCE_ACTION,
    WriteCoordinator,
    WriteOutcome,
)
from experience_core.domain.storage import (
    AssetKind,
    PublishedState,
    Sensitivity,
    StatementType,
    SubjectKind,
    VerificationState,
)
from experience_core.domain.writes import (
    REQUEST_FINGERPRINT_LENGTH,
    Capability,
    IdempotencyKey,
    WriteContext,
    WritePayload,
    WriteStatus,
)
from experience_core.errors import (
    ExperienceCoreError,
    IdempotencyConflictError,
    InvalidInputError,
    PermissionDeniedError,
    RevisionConflictError,
    StorageFailedError,
)
from tests.support.temp_dirs import temp_work_dir

_NOW = "2026-09-15T00:00:00+00:00"
_SUBJECT = "local-user"


def _context(
    *capabilities: Capability, subject: str = _SUBJECT, trace: str = "trace-1"
) -> WriteContext:
    """构造一个受信写上下文；默认持有写与读能力。"""
    if not capabilities:
        capabilities = (Capability.WRITE, Capability.READ)
    return WriteContext(subject_id=subject, capabilities=frozenset(capabilities), trace_id=trace)


def _key(action: str, scope: str, *, subject: str = _SUBJECT) -> IdempotencyKey:
    return IdempotencyKey(subject_id=subject, action=action, scope=scope)


class _WriteCase(unittest.TestCase):
    """在临时目录中提供已初始化的数据库与写入协调器。"""

    def setUp(self) -> None:
        self._work = temp_work_dir()
        self.work_dir = self._work.__enter__()
        self.paths = StoragePaths(data_dir=self.work_dir / "data")
        self.service = StorageService(self.paths)
        self.service.initialize(now=_NOW)
        self.coordinator = WriteCoordinator(self.service)

    def tearDown(self) -> None:
        self._work.__exit__(None, None, None)

    def count(self, table: str) -> int:
        with self.service.open() as connection:
            return int(connection.raw.execute(f"SELECT count(*) FROM {table}").fetchone()[0])

    def _stored_file_count(self) -> int:
        """受控目录中的原文文件数；内容寻址下同内容只应有一个。"""
        text_dir = self.paths.data_dir / "text" / "text"
        return len([path for path in text_dir.rglob("*") if path.is_file()])

    def _staging_leftovers(self) -> int:
        staging = self.paths.data_dir / "text" / "_staging"
        return len(list(staging.glob("*.part"))) if staging.exists() else 0

    def register_source(
        self,
        *,
        scope: str = "src-1",
        source_id: str = "src-1",
        display_name: str = "合成源",
        payload: bytes = b"payload",
        context: WriteContext | None = None,
        action: str = REGISTER_SOURCE_ACTION,
    ) -> WriteOutcome:
        return self.coordinator.register_source(
            context=context or _context(),
            key=_key(action, scope),
            source_id=source_id,
            display_name=display_name,
            payload=payload,
            now=_NOW,
        )


class WritePayloadTest(unittest.TestCase):
    """规范化载荷指纹：同语义同指纹，异语义异指纹。"""

    def _payload(self, *, fields: tuple[tuple[str, str], ...]) -> WritePayload:
        return WritePayload(
            target_kind="source", target_id="s", expected_revision=None, fields=fields
        )

    def test_field_order_does_not_change_fingerprint(self) -> None:
        first = self._payload(fields=(("a", "1"), ("b", "2")))
        second = self._payload(fields=(("b", "2"), ("a", "1")))
        self.assertEqual(first.fingerprint(), second.fingerprint())

    def test_different_values_change_fingerprint(self) -> None:
        first = self._payload(fields=(("a", "1"),))
        second = self._payload(fields=(("a", "2"),))
        self.assertNotEqual(first.fingerprint(), second.fingerprint())

    def test_fingerprint_is_stable_length(self) -> None:
        self.assertEqual(
            len(self._payload(fields=(("a", "1"),)).fingerprint()), REQUEST_FINGERPRINT_LENGTH
        )

    def test_duplicate_field_names_are_rejected(self) -> None:
        # 重复字段会让「规范化」失去确定性，必须拒绝而不是静默取其一。
        with self.assertRaises(InvalidInputError):
            self._payload(fields=(("a", "1"), ("a", "2")))

    def test_expected_revision_participates_in_fingerprint(self) -> None:
        base = WritePayload(target_kind="asset", target_id="a", expected_revision=1, fields=())
        other = WritePayload(target_kind="asset", target_id="a", expected_revision=2, fields=())
        self.assertNotEqual(base.fingerprint(), other.fingerprint())

    def test_empty_target_is_rejected(self) -> None:
        for kind, target in (("", "x"), ("x", ""), ("  ", "x")):
            with self.subTest(kind=kind, target=target):
                with self.assertRaises(InvalidInputError):
                    WritePayload(target_kind=kind, target_id=target, expected_revision=None)

    def test_invalid_expected_revision_is_rejected(self) -> None:
        with self.assertRaises(InvalidInputError):
            WritePayload(target_kind="a", target_id="b", expected_revision=0)


class WriteContextTest(unittest.TestCase):
    def test_missing_capability_raises_permission_error(self) -> None:
        read_only = _context(Capability.READ)
        with self.assertRaises(PermissionDeniedError):
            read_only.require(Capability.WRITE)

    def test_has_reports_capability_without_granting(self) -> None:
        read_only = _context(Capability.READ)
        self.assertTrue(read_only.has(Capability.READ))
        self.assertFalse(read_only.has(Capability.REVIEW))

    def test_blank_subject_or_trace_is_rejected(self) -> None:
        with self.assertRaises(InvalidInputError):
            WriteContext(subject_id=" ", capabilities=frozenset(), trace_id="t")
        with self.assertRaises(InvalidInputError):
            WriteContext(subject_id="u", capabilities=frozenset(), trace_id=" ")


class IdempotencyKeyTest(unittest.TestCase):
    def test_key_requires_all_parts(self) -> None:
        for parts in (("", "a", "s"), ("u", "", "s"), ("u", "a", "")):
            with self.subTest(parts=parts):
                with self.assertRaises(InvalidInputError):
                    IdempotencyKey(*parts)

    def test_key_rejects_surrounding_whitespace(self) -> None:
        # 前后空白会让「同一个键」看起来不同，从而绕过幂等。
        with self.assertRaises(InvalidInputError):
            IdempotencyKey("u", " action", "scope")


class PermissionEnforcementTest(_WriteCase):
    def test_write_without_capability_is_denied(self) -> None:
        with self.assertRaises(PermissionDeniedError):
            self.register_source(context=_context(Capability.READ))

    def test_denied_write_leaves_no_trace(self) -> None:
        with self.assertRaises(PermissionDeniedError):
            self.register_source(context=_context(Capability.READ))
        self.assertEqual(self.count("source"), 0)
        self.assertEqual(self.count("audit_event"), 0)
        self.assertEqual(self.count("idempotency_record"), 0)

    def test_asset_write_without_capability_is_denied(self) -> None:
        with self.assertRaises(PermissionDeniedError):
            self.coordinator.publish_asset_revision(
                context=_context(Capability.READ),
                key=_key(PUBLISH_ASSET_ACTION, "a1"),
                asset_id="a1",
                kind=AssetKind.KNOWLEDGE,
                statement="s",
                source_id="src-1",
                source_version=1,
                expected_revision=None,
            )

    def test_publishing_requires_review_capability(self) -> None:
        # 回归：写入权限曾足以直接发布（published）。发布是审核动作，
        # 写入权限不等于发布权限（契约 §2：Worker 不自动继承审核能力）。
        self.register_source()
        write_only = _context(Capability.WRITE)
        with self.assertRaises(PermissionDeniedError):
            self.coordinator.publish_asset_revision(
                context=write_only,
                key=_key(PUBLISH_ASSET_ACTION, "publish-attempt"),
                asset_id="a1",
                kind=AssetKind.KNOWLEDGE,
                statement="s",
                source_id="src-1",
                source_version=1,
                expected_revision=None,
                published_state=PublishedState.PUBLISHED,
                now=_NOW,
            )
        self.assertEqual(self.count("asset"), 0)

    def test_pending_review_does_not_require_review_capability(self) -> None:
        # 对照：写入待审提案只需要写权限，不被发布门槛挡住。
        self.register_source()
        outcome = self.coordinator.publish_asset_revision(
            context=_context(Capability.WRITE),
            key=_key(PUBLISH_ASSET_ACTION, "pending"),
            asset_id="a1",
            kind=AssetKind.KNOWLEDGE,
            statement="s",
            source_id="src-1",
            source_version=1,
            expected_revision=None,
            published_state=PublishedState.PENDING_REVIEW,
            now=_NOW,
        )
        self.assertEqual(outcome.status, WriteStatus.APPLIED)

    def test_publishing_succeeds_with_review_capability(self) -> None:
        self.register_source()
        outcome = self.coordinator.publish_asset_revision(
            context=_context(Capability.WRITE, Capability.REVIEW),
            key=_key(PUBLISH_ASSET_ACTION, "publish-ok"),
            asset_id="a1",
            kind=AssetKind.KNOWLEDGE,
            statement="s",
            source_id="src-1",
            source_version=1,
            expected_revision=None,
            published_state=PublishedState.PUBLISHED,
            now=_NOW,
        )
        self.assertEqual(outcome.status, WriteStatus.APPLIED)

    def test_publish_denied_leaves_no_revision(self) -> None:
        self.register_source()
        idempotency_before = self.count("idempotency_record")
        with self.assertRaises(PermissionDeniedError):
            self.coordinator.publish_asset_revision(
                context=_context(Capability.WRITE),
                key=_key(PUBLISH_ASSET_ACTION, "denied"),
                asset_id="a1",
                kind=AssetKind.KNOWLEDGE,
                statement="s",
                source_id="src-1",
                source_version=1,
                expected_revision=None,
                published_state=PublishedState.PUBLISHED,
                now=_NOW,
            )
        self.assertEqual(self.count("asset_revision"), 0)
        # 被拒的发布不留下幂等记录（既有记录来自前面成功的源登记）。
        self.assertEqual(self.count("idempotency_record"), idempotency_before)

    def test_mismatched_key_subject_is_rejected(self) -> None:
        # 否则 A 能用 B 的键占用结果，使 B 的合法重试被误判为异载荷冲突。
        with self.assertRaises(InvalidInputError):
            self.coordinator.register_source(
                context=_context(),
                key=_key(REGISTER_SOURCE_ACTION, "s", subject="someone-else"),
                source_id="src-1",
                display_name="合成源",
                payload=b"x",
                now=_NOW,
            )

    def test_permission_checked_before_idempotency_reuse(self) -> None:
        # 撤权后重放同一请求必须被拒，不能因为幂等命中而返回成功。
        first = self.register_source()
        self.assertEqual(first.status, WriteStatus.APPLIED)
        with self.assertRaises(PermissionDeniedError):
            self.register_source(context=_context(Capability.READ))


class IdempotentRetryTest(_WriteCase):
    def test_same_key_same_payload_reuses_result(self) -> None:
        first = self.register_source()
        second = self.register_source()
        self.assertEqual(first.status, WriteStatus.APPLIED)
        self.assertEqual(second.status, WriteStatus.REUSED)
        self.assertEqual(first.reference, second.reference)
        self.assertEqual(first.revision, second.revision)

    def test_retry_does_not_write_a_second_version(self) -> None:
        self.register_source()
        self.register_source()
        self.assertEqual(self.count("source"), 1)

    def test_retry_does_not_emit_a_second_event(self) -> None:
        self.register_source()
        self.register_source()
        self.assertEqual(self.count("audit_event"), 1)

    def test_reused_outcome_has_no_new_event_id(self) -> None:
        self.register_source()
        second = self.register_source()
        self.assertIsNone(second.event_id)

    def test_applied_outcome_carries_event_id(self) -> None:
        self.assertIsNotNone(self.register_source().event_id)

    def test_same_key_different_payload_conflicts(self) -> None:
        self.register_source(display_name="原名")
        with self.assertRaises(IdempotencyConflictError):
            self.register_source(display_name="改名")

    def test_same_key_different_body_conflicts(self) -> None:
        # 回归：正文原先不参与幂等指纹，同键换正文会被当成重试而复用旧结果，
        # 新正文被静默丢弃（磁盘上留下永不引用的孤儿文件）。
        first = self.register_source(payload=b"BODY-ONE")
        with self.assertRaises(IdempotencyConflictError):
            self.register_source(payload=b"TOTALLY-DIFFERENT")
        # 既有正文未被替换，也没有写入第二个源版本。
        self.assertEqual(self.count("source"), 1)
        self.assertEqual(self.service.read_source_text("src-1", 1), b"BODY-ONE")
        self.assertEqual(first.reference, "src-1:r1")

    def test_rejected_body_is_not_written_to_disk(self) -> None:
        # 回归：预检前会先把原文落盘，导致「同键换正文」被拒绝后仍在磁盘上
        # 留下一个永不引用的孤儿文件。
        self.register_source(payload=b"ACCEPTED")
        with self.assertRaises(IdempotencyConflictError):
            self.register_source(payload=b"REJECTED-BODY")
        self.assertEqual(self._stored_file_count(), 1)
        self.assertEqual(self._staging_leftovers(), 0)

    def test_reuse_does_not_write_a_new_file(self) -> None:
        self.register_source(payload=b"IDENTICAL")
        before = self._stored_file_count()
        outcome = self.register_source(payload=b"IDENTICAL")
        self.assertEqual(outcome.status, WriteStatus.REUSED)
        self.assertEqual(self._stored_file_count(), before)

    def test_publish_scope_none_differs_from_empty_string(self) -> None:
        # 回归：``scope or ""`` 让 None 与 "" 折叠成同一指纹，两种不同请求被判同载荷。
        self.register_source()
        key = _key(PUBLISH_ASSET_ACTION, "scope-collapse")
        self.coordinator.publish_asset_revision(
            context=_context(),
            key=key,
            asset_id="a1",
            kind=AssetKind.KNOWLEDGE,
            statement="s",
            source_id="src-1",
            source_version=1,
            expected_revision=None,
            scope=None,
            now=_NOW,
        )
        with self.assertRaises(IdempotencyConflictError):
            self.coordinator.publish_asset_revision(
                context=_context(),
                key=key,
                asset_id="a1",
                kind=AssetKind.KNOWLEDGE,
                statement="s",
                source_id="src-1",
                source_version=1,
                expected_revision=None,
                scope="",
                now=_NOW,
            )

    def test_same_key_same_body_still_reuses(self) -> None:
        first = self.register_source(payload=b"IDENTICAL")
        second = self.register_source(payload=b"IDENTICAL")
        self.assertEqual(second.status, WriteStatus.REUSED)
        self.assertEqual(first.reference, second.reference)

    def test_different_body_with_different_key_creates_new_version(self) -> None:
        # 正文变化是正常的新版本路径：换一个键即可追加，不必报冲突。
        self.register_source(scope="v1", payload=b"ONE")
        second = self.register_source(scope="v2", payload=b"TWO")
        self.assertEqual(second.revision, 2)
        self.assertEqual(self.service.read_source_text("src-1", 2), b"TWO")

    def test_none_and_empty_optional_values_are_distinct_payloads(self) -> None:
        # 回归：``origin_uri or ""`` 让 None 与 "" 折叠成同一指纹，两种不同请求
        # 会被误判成同载荷。
        key = _key(REGISTER_SOURCE_ACTION, "optional")
        self.coordinator.register_source(
            context=_context(),
            key=key,
            source_id="src-1",
            display_name="d",
            payload=b"x",
            origin_uri=None,
            now=_NOW,
        )
        with self.assertRaises(IdempotencyConflictError):
            self.coordinator.register_source(
                context=_context(),
                key=key,
                source_id="src-1",
                display_name="d",
                payload=b"x",
                origin_uri="",
                now=_NOW,
            )

    def test_optional_none_differs_from_any_literal_value(self) -> None:
        # 回归：哨兵值原先用字符串字面量（"\\x00absent"）表示「未提供」，
        # 因此调用方**真实传入该字面量**时会算出一模一样的指纹而被错误复用。
        # 现在 None 编码为 JSON null，与任何字符串都不碰撞。
        for index, literal in enumerate(("\x00absent", "absent", "", " ", "\x00", "null")):
            with self.subTest(literal=literal):
                key = _key(REGISTER_SOURCE_ACTION, f"sentinel-{index}")
                first = self.coordinator.register_source(
                    context=_context(),
                    key=key,
                    source_id=f"src-s{index}",
                    display_name="d",
                    payload=b"x",
                    origin_uri=None,
                    now=_NOW,
                )
                self.assertEqual(first.status, WriteStatus.APPLIED)
                with self.assertRaises(IdempotencyConflictError):
                    self.coordinator.register_source(
                        context=_context(),
                        key=key,
                        source_id=f"src-s{index}",
                        display_name="d",
                        payload=b"x",
                        origin_uri=literal,
                        now=_NOW,
                    )

    def test_none_field_value_encodes_as_json_null(self) -> None:
        # 指纹的规范化形式必须用结构化 null 区分「未提供」，而不是哨兵字符串。
        absent = WritePayload(
            target_kind="k", target_id="t", expected_revision=None, fields=(("f", None),)
        )
        empty = WritePayload(
            target_kind="k", target_id="t", expected_revision=None, fields=(("f", ""),)
        )
        literal = WritePayload(
            target_kind="k", target_id="t", expected_revision=None, fields=(("f", "\x00absent"),)
        )
        self.assertNotEqual(absent.fingerprint(), empty.fingerprint())
        self.assertNotEqual(absent.fingerprint(), literal.fingerprint())
        self.assertIn("null", absent.canonical_form())
        self.assertEqual(absent.fingerprint(), absent.fingerprint())

    def test_conflict_does_not_overwrite_existing_result(self) -> None:
        first = self.register_source(display_name="原名")
        with self.assertRaises(IdempotencyConflictError):
            self.register_source(display_name="改名")
        with self.service.open() as connection:
            record = SourceRepository(connection.raw).get_source("src-1", 1)
        self.assertEqual(record.display_name, "原名")
        self.assertEqual(self.count("idempotency_record"), 1)
        self.assertEqual(first.reference, "src-1:r1")

    def test_different_scope_is_a_different_key(self) -> None:
        first = self.register_source(scope="scope-a")
        second = self.register_source(scope="scope-b", display_name="原名")
        self.assertEqual(first.status, WriteStatus.APPLIED)
        self.assertEqual(second.status, WriteStatus.APPLIED)
        self.assertEqual(self.count("source"), 2)

    def test_action_must_match_the_use_case(self) -> None:
        # 幂等键的操作由用例决定，不接受调用方自报：否则不同操作能用同一 scope
        # 各写一次，而审计里只出现用例的固定动作。
        with self.assertRaises(InvalidInputError):
            self.register_source(action="source.register.batch")
        self.assertEqual(self.count("source"), 0)
        self.assertEqual(self.count("idempotency_record"), 0)

    def test_trace_id_does_not_change_business_semantics(self) -> None:
        # 追踪 ID 只用于日志关联，不得影响幂等判定。
        first = self.register_source(context=_context(trace="trace-a"))
        second = self.register_source(context=_context(trace="trace-b"))
        self.assertEqual(first.status, WriteStatus.APPLIED)
        self.assertEqual(second.status, WriteStatus.REUSED)

    def test_failed_write_does_not_consume_the_key(self) -> None:
        # 一次性重试：第一次因输入非法失败后，改正输入再用同一键应当成功。
        with self.assertRaises(InvalidInputError):
            self.register_source(display_name="   ")
        outcome = self.register_source()
        self.assertEqual(outcome.status, WriteStatus.APPLIED)


class RevisionConflictTest(_WriteCase):
    def _publish(
        self,
        *,
        scope: str,
        expected: int | None,
        statement: str = "陈述",
        published_state: PublishedState = PublishedState.PUBLISHED,
    ) -> WriteOutcome:
        """写入一个修订；默认已发布，因为 current 语义只适用于正式版本。"""
        return self.coordinator.publish_asset_revision(
            context=_context(Capability.WRITE, Capability.REVIEW),
            key=_key(PUBLISH_ASSET_ACTION, scope),
            asset_id="asset-1",
            kind=AssetKind.KNOWLEDGE,
            statement=statement,
            source_id="src-1",
            source_version=1,
            expected_revision=expected,
            published_state=published_state,
            now=_NOW,
        )

    def setUp(self) -> None:
        super().setUp()
        self.register_source()

    def test_first_revision_requires_absent_asset(self) -> None:
        outcome = self._publish(scope="k1", expected=None)
        self.assertEqual(outcome.revision, 1)
        self.assertEqual(outcome.reference, "asset-1:r1")

    def test_creating_existing_asset_conflicts(self) -> None:
        self._publish(scope="k1", expected=None)
        with self.assertRaises(RevisionConflictError):
            self._publish(scope="k2", expected=None)

    def test_stale_expected_revision_conflicts(self) -> None:
        self._publish(scope="k1", expected=None)
        self._publish(scope="k2", expected=1, statement="第二版")
        with self.assertRaises(RevisionConflictError):
            self._publish(scope="k3", expected=1, statement="基于旧版")

    def test_missing_asset_with_expected_revision_conflicts(self) -> None:
        with self.assertRaises(RevisionConflictError):
            self._publish(scope="k9", expected=5)

    def test_conflict_preserves_existing_revisions_and_current_flag(self) -> None:
        self._publish(scope="k1", expected=None, statement="第一版")
        self._publish(scope="k2", expected=1, statement="第二版")
        with self.assertRaises(RevisionConflictError):
            self._publish(scope="k3", expected=1, statement="基于旧版")
        with self.service.open() as connection:
            rows = connection.raw.execute(
                "SELECT revision, statement, is_current FROM asset_revision "
                "WHERE asset_id='asset-1' ORDER BY revision"
            ).fetchall()
        self.assertEqual(
            [(row["revision"], row["statement"], row["is_current"]) for row in rows],
            [(1, "第一版", 0), (2, "第二版", 1)],
        )

    def test_conflict_emits_no_event_and_consumes_no_key(self) -> None:
        self._publish(scope="k1", expected=None)
        self._publish(scope="k2", expected=1, statement="第二版")
        before = self.count("audit_event")
        # 现在最新修订是 2，用 expected=1 提交必然冲突。
        with self.assertRaises(RevisionConflictError):
            self._publish(scope="k3", expected=1)
        self.assertEqual(self.count("audit_event"), before)
        # 冲突的键未被占用：修正为正确基础修订后可成功。
        outcome = self._publish(scope="k3b", expected=2, statement="改正后")
        self.assertEqual(outcome.status, WriteStatus.APPLIED)

    def test_revision_number_advances_by_one(self) -> None:
        self._publish(scope="k1", expected=None)
        second = self._publish(scope="k2", expected=1)
        third = self._publish(scope="k3", expected=2)
        self.assertEqual((second.revision, third.revision), (2, 3))

    def test_previous_revision_no_longer_current(self) -> None:
        self._publish(scope="k1", expected=None)
        self._publish(scope="k2", expected=1)
        with self.service.open() as connection:
            current = connection.raw.execute(
                "SELECT count(*) FROM asset_revision WHERE asset_id='asset-1' AND is_current=1"
            ).fetchone()[0]
        self.assertEqual(current, 1)

    def test_database_rejects_two_current_revisions(self) -> None:
        # 部分唯一索引把该不变量放在数据库层，不只靠应用顺序。
        self._publish(scope="k1", expected=None)
        with self.service.open() as connection:
            with self.assertRaises(sqlite3.IntegrityError):
                connection.raw.execute(
                    "INSERT INTO asset_revision (asset_id, revision, statement, published_state, "
                    "verification_state, source_id, source_version, is_current, created_at) "
                    "VALUES ('asset-1', 99, '另一条', 'published', 'unverified', 'src-1', 1, 1, ?)",
                    (_NOW,),
                )

    def test_pending_revision_does_not_demote_published_current(self) -> None:
        # 回归：待审修订原先也主张 is_current，因此仅有写权限的调用方提交一个
        # 待审提案，就会把已发布的当前版本静默降级，正式内容在检索中消失。
        self.register_source()
        self._publish(scope="pub", expected=None, statement="正式版")
        pending = self._publish(
            scope="pend",
            expected=1,
            statement="待审提案",
            published_state=PublishedState.PENDING_REVIEW,
        )
        self.assertEqual(pending.revision, 2)
        with self.service.open() as connection:
            rows = [
                (row["revision"], row["published_state"], row["is_current"])
                for row in connection.raw.execute(
                    "SELECT revision, published_state, is_current FROM asset_revision "
                    "WHERE asset_id='asset-1' ORDER BY revision"
                )
            ]
        # 正式版本仍是 current；待审提案不是。
        self.assertEqual(rows, [(1, "published", 1), (2, "pending_review", 0)])

    def test_pending_only_asset_has_no_current_revision(self) -> None:
        # 只有待审提案时不应存在「当前正式版本」，读取当前版本应明确失败而非
        # 返回一个提案当正式内容。
        self.register_source()
        self._publish(
            scope="pend-only", expected=None, published_state=PublishedState.PENDING_REVIEW
        )
        with self.service.open() as connection:
            current = connection.raw.execute(
                "SELECT count(*) FROM asset_revision WHERE asset_id='asset-1' AND is_current=1"
            ).fetchone()[0]
            with self.assertRaises(InvalidInputError):
                AssetRepository(connection.raw).get_current_revision("asset-1")
        self.assertEqual(current, 0)

    def test_publishing_pending_after_pending_keeps_no_current(self) -> None:
        # 连续两个待审提案都不得主张 current。
        self.register_source()
        self._publish(scope="p1", expected=None, published_state=PublishedState.PENDING_REVIEW)
        self._publish(scope="p2", expected=1, published_state=PublishedState.PENDING_REVIEW)
        with self.service.open() as connection:
            current = connection.raw.execute(
                "SELECT count(*) FROM asset_revision WHERE asset_id='asset-1' AND is_current=1"
            ).fetchone()[0]
        self.assertEqual(current, 0)

    def test_published_revision_becomes_current_again(self) -> None:
        # 待审提案之后审定为正式版本：它成为 current，且仍是唯一一个。
        self.register_source()
        self._publish(scope="pub1", expected=None, statement="第一版")
        self._publish(scope="pend", expected=1, published_state=PublishedState.PENDING_REVIEW)
        third = self._publish(scope="pub2", expected=2, statement="第二版")
        self.assertEqual(third.revision, 3)
        with self.service.open() as connection:
            rows = [
                (row["revision"], row["is_current"])
                for row in connection.raw.execute(
                    "SELECT revision, is_current FROM asset_revision "
                    "WHERE asset_id='asset-1' ORDER BY revision"
                )
            ]
        self.assertEqual(rows, [(1, 0), (2, 0), (3, 1)])

    def test_statement_type_and_states_are_persisted(self) -> None:
        self.coordinator.publish_asset_revision(
            context=_context(),
            key=_key(PUBLISH_ASSET_ACTION, "k1"),
            asset_id="asset-1",
            kind=AssetKind.KNOWLEDGE,
            statement="这是一个推断",
            source_id="src-1",
            source_version=1,
            expected_revision=None,
            published_state=PublishedState.PENDING_REVIEW,
            verification_state=VerificationState.UNVERIFIED,
            statement_type=StatementType.IDEA,
            now=_NOW,
        )
        with self.service.open() as connection:
            row = connection.raw.execute(
                "SELECT statement_type, published_state, verification_state "
                "FROM asset_revision WHERE asset_id='asset-1'"
            ).fetchone()
        self.assertEqual(row["statement_type"], "idea")
        self.assertEqual(row["published_state"], "pending_review")
        self.assertEqual(row["verification_state"], "unverified")

    def test_blank_statement_is_rejected(self) -> None:
        with self.assertRaises(InvalidInputError):
            self._publish(scope="k1", expected=None, statement="   ")


class AtomicWriteTest(_WriteCase):
    """审计写入失败必须整体回滚，不留下半次写入。"""

    def test_audit_failure_rolls_back_source_write(self) -> None:
        with mock.patch.object(
            AuditRepository, "add_event", side_effect=StorageFailedError("simulated audit outage")
        ):
            with self.assertRaises(StorageFailedError):
                self.register_source()
        self.assertEqual(self.count("source"), 0)
        self.assertEqual(self.count("source_text"), 0)
        self.assertEqual(self.count("audit_event"), 0)
        self.assertEqual(self.count("idempotency_record"), 0)

    def test_audit_failure_does_not_leave_partial_asset_revision(self) -> None:
        self.register_source()
        with mock.patch.object(
            AuditRepository, "add_event", side_effect=StorageFailedError("simulated audit outage")
        ):
            with self.assertRaises(StorageFailedError):
                self.coordinator.publish_asset_revision(
                    context=_context(),
                    key=_key(PUBLISH_ASSET_ACTION, "k1"),
                    asset_id="asset-1",
                    kind=AssetKind.KNOWLEDGE,
                    statement="陈述",
                    source_id="src-1",
                    source_version=1,
                    expected_revision=None,
                    now=_NOW,
                )
        self.assertEqual(self.count("asset"), 0)
        self.assertEqual(self.count("asset_revision"), 0)

    def test_idempotency_failure_rolls_back_the_change(self) -> None:
        # 幂等记录与业务写入同事务：记录写不进去也不能留下业务变更。
        with mock.patch.object(
            AuditRepository,
            "add_idempotency_record",
            side_effect=StorageFailedError("simulated idempotency outage"),
        ):
            with self.assertRaises(StorageFailedError):
                self.register_source()
        self.assertEqual(self.count("source"), 0)
        self.assertEqual(self.count("audit_event"), 0)

    def test_failure_does_not_consume_key_so_retry_succeeds(self) -> None:
        with mock.patch.object(
            AuditRepository, "add_event", side_effect=StorageFailedError("boom")
        ):
            with self.assertRaises(StorageFailedError):
                self.register_source()
        outcome = self.register_source()
        self.assertEqual(outcome.status, WriteStatus.APPLIED)
        self.assertEqual(self.count("source"), 1)

    def test_mid_transaction_failure_leaves_no_half_write(self) -> None:
        # 在写入源之后、事件之前制造失败：整个事务必须回滚。

        def _explode(self: SourceRepository, record: object) -> None:
            raise StorageFailedError("simulated failure after source insert")

        with mock.patch.object(SourceRepository, "add_source_text", _explode):
            with self.assertRaises(StorageFailedError):
                self.register_source()
        self.assertEqual(self.count("source"), 0)
        self.assertEqual(self.count("audit_event"), 0)
        self.assertEqual(self.count("idempotency_record"), 0)
        # 原文定位也未登记，因此没有悬空引用。
        self.assertEqual(self.count("source_text"), 0)


class HistoryTest(_WriteCase):
    """可读取历史：有界、稳定排序、键集分页。"""

    def _history(self, *, limit: int, after: HistoryCursor | None = None) -> HistoryPage:
        with self.service.open() as connection:
            return AuditRepository(connection.raw).read_history_page(
                subject_kind=SubjectKind.SOURCE,
                subject_id="src-1",
                limit=limit,
                after=after,
            )

    def test_history_is_readable_after_write(self) -> None:
        self.register_source()
        page = self._history(limit=10)
        self.assertEqual([event.action for event in page.events], [REGISTER_SOURCE_ACTION])
        self.assertIsNone(page.next_cursor)

    def test_history_is_empty_for_unknown_subject(self) -> None:
        page = self._history(limit=10)
        self.assertEqual(page.events, ())
        self.assertIsNone(page.next_cursor)

    def test_history_records_each_applied_version(self) -> None:
        for index in range(3):
            self.register_source(scope=f"s{index}", payload=f"payload-{index}".encode())
        page = self._history(limit=10)
        self.assertEqual([event.subject_version for event in page.events], [1, 2, 3])

    def test_history_paging_walks_all_events_without_gaps(self) -> None:
        for index in range(5):
            self.register_source(scope=f"s{index}", payload=f"p{index}".encode())
        seen: list[int] = []
        cursor = None
        for _ in range(10):  # 上限防止死循环
            page = self._history(limit=2, after=cursor)
            seen.extend(int(event.subject_version or 0) for event in page.events)
            if page.next_cursor is None:
                break
            cursor = page.next_cursor
        self.assertEqual(seen, [1, 2, 3, 4, 5])

    def test_exactly_full_last_page_has_no_cursor(self) -> None:
        # 回归：恰好读满最后一页时曾仍返回继续标记，调用方要多跑一次空页。
        for index in range(3):
            self.register_source(scope=f"e{index}", payload=f"e{index}".encode())
        page = self._history(limit=3)
        self.assertEqual(len(page.events), 3)
        self.assertIsNone(page.next_cursor)

    def test_full_page_with_more_events_has_cursor(self) -> None:
        for index in range(4):
            self.register_source(scope=f"m{index}", payload=f"m{index}".encode())
        page = self._history(limit=3)
        self.assertEqual(len(page.events), 3)
        self.assertIsNotNone(page.next_cursor)
        self.assertEqual(len(self._history(limit=3, after=page.next_cursor).events), 1)

    def test_history_order_is_write_order_with_identical_timestamps(self) -> None:
        # 回归：原先按随机 UUID 次序打破时间戳并列，历史顺序随机。
        for index in range(5):
            self.register_source(scope=f"t{index}", payload=f"t{index}".encode())
        page = self._history(limit=10)
        self.assertEqual([event.subject_version for event in page.events], [1, 2, 3, 4, 5])

    def test_history_sequence_is_strictly_increasing(self) -> None:
        for index in range(3):
            self.register_source(scope=f"q{index}", payload=f"q{index}".encode())
        page = self._history(limit=10)
        sequences = [event.sequence for event in page.events]
        self.assertEqual(sequences, sorted(sequences))
        self.assertEqual(len(set(sequences)), len(sequences))
        self.assertTrue(all(sequence > 0 for sequence in sequences))

    def test_history_limit_must_be_positive(self) -> None:
        with self.assertRaises(InvalidInputError):
            self._history(limit=0)

    def test_history_does_not_include_original_text(self) -> None:
        self.register_source(payload="机密正文不应出现在历史里".encode())
        page = self._history(limit=10)
        serialized = " ".join(f"{event.action} {event.detail or ''}" for event in page.events)
        self.assertNotIn("机密正文", serialized)

    def test_retry_does_not_add_history(self) -> None:
        self.register_source()
        self.register_source()
        self.assertEqual(len(self._history(limit=10).events), 1)


class RestartAndDurabilityTest(_WriteCase):
    """关闭连接后重开：状态、历史与幂等保持一致。"""

    def test_state_survives_reopen(self) -> None:
        self.register_source()
        reopened = WriteCoordinator(StorageService(self.paths))
        with reopened.service.open() as connection:
            self.assertEqual(SourceRepository(connection.raw).count_sources(), 1)
            self.assertEqual(AuditRepository(connection.raw).count_events(), 1)
            self.assertEqual(AuditRepository(connection.raw).count_idempotency_records(), 1)

    def test_retry_after_restart_still_reuses(self) -> None:
        # 幂等状态必须持久：重启后重放同一请求仍应复用而不是再写一版。
        self.register_source()
        reopened = WriteCoordinator(StorageService(self.paths))
        outcome = reopened.register_source(
            context=_context(),
            key=_key(REGISTER_SOURCE_ACTION, "src-1"),
            source_id="src-1",
            display_name="合成源",
            payload=b"payload",
            now=_NOW,
        )
        self.assertEqual(outcome.status, WriteStatus.REUSED)
        self.assertEqual(self.count("source"), 1)

    def test_restart_preserves_asset_revision_and_conflict_behaviour(self) -> None:
        self.register_source()
        self.coordinator.publish_asset_revision(
            context=_context(),
            key=_key(PUBLISH_ASSET_ACTION, "k1"),
            asset_id="asset-1",
            kind=AssetKind.KNOWLEDGE,
            statement="陈述",
            source_id="src-1",
            source_version=1,
            expected_revision=None,
            now=_NOW,
        )
        reopened = WriteCoordinator(StorageService(self.paths))
        with self.assertRaises(RevisionConflictError):
            reopened.publish_asset_revision(
                context=_context(),
                key=_key(PUBLISH_ASSET_ACTION, "k2"),
                asset_id="asset-1",
                kind=AssetKind.KNOWLEDGE,
                statement="基于旧版",
                source_id="src-1",
                source_version=1,
                expected_revision=None,
                now=_NOW,
            )

    def test_foreign_keys_still_clean_after_writes(self) -> None:
        self.register_source()
        with self.service.open() as connection:
            self.assertEqual(connection.raw.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_schema_consistency_holds_after_writes(self) -> None:
        self.register_source()
        self.service.verify_consistency()


class ProcessKillTest(_WriteCase):
    """事务中断：进程在提交前被终止，不得留下半次写入。

    用子进程真实执行到「已写入业务行与事件、尚未提交」后直接以 ``os._exit``
    终止（不执行 COMMIT，也不走 Python 的清理路径），随后重开数据库核对。
    这比在测试进程内抛异常更接近「中途断电／被杀」的场景。
    """

    def test_kill_before_commit_leaves_no_half_write(self) -> None:
        self.register_source()
        script = textwrap.dedent(
            f"""
            import os
            import sqlite3

            connection = sqlite3.connect(r"{self.paths.database_path}", isolation_level=None)
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "INSERT INTO source (source_id, source_version, content_fingerprint, "
                "display_name, sensitivity, imported_at, occurred_at_known, schema_version) "
                "VALUES ('src-killed', 1, ?, 'killed', 'normal', '{_NOW}', 0, 1)",
                ("0" * 64,),
            )
            connection.execute(
                "INSERT INTO audit_event (event_id, occurred_at, action, subject_kind, "
                "subject_id, sequence) VALUES ('killed-1', '{_NOW}', 'x', 'source', "
                "'src-killed', 999)"
            )
            os._exit(9)
            """
        )
        completed = subprocess.run(
            [sys.executable, "-c", script], capture_output=True, text=True, check=False
        )
        self.assertEqual(completed.returncode, 9, completed.stderr)

        # 重开：未提交的事务必须整体消失，既有数据不受影响。
        reopened = StorageService(self.paths)
        with reopened.open() as connection:
            sources = [
                str(row["source_id"])
                for row in connection.raw.execute("SELECT source_id FROM source ORDER BY source_id")
            ]
            events = [
                str(row["event_id"])
                for row in connection.raw.execute(
                    "SELECT event_id FROM audit_event ORDER BY sequence"
                )
            ]
            self.assertEqual(connection.raw.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertEqual(sources, ["src-1"])
        self.assertEqual(len(events), 1)
        self.assertNotIn("killed-1", events)
        reopened.verify_consistency()

    def test_idempotent_retry_works_after_process_kill(self) -> None:
        # 中断后重放同一请求：既没有半次写入，也应正常写入一次。
        first = self.register_source()
        script = textwrap.dedent(
            f"""
            import os
            import sqlite3

            connection = sqlite3.connect(r"{self.paths.database_path}", isolation_level=None)
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "INSERT INTO source (source_id, source_version, content_fingerprint, "
                "display_name, sensitivity, imported_at, occurred_at_known, schema_version) "
                "VALUES ('src-half', 2, ?, 'half', 'normal', '{_NOW}', 0, 1)",
                ("0" * 64,),
            )
            os._exit(7)
            """
        )
        completed = subprocess.run(
            [sys.executable, "-c", script], capture_output=True, text=True, check=False
        )
        self.assertEqual(completed.returncode, 7, completed.stderr)

        self.assertEqual(self.count("source"), 1)
        retried = self.register_source()
        self.assertEqual(retried.status, WriteStatus.REUSED)
        self.assertEqual(retried.reference, first.reference)

    def test_interrupted_coordinator_write_recovers_with_same_key(self) -> None:
        """真实中断路径：经 WriteCoordinator 写到一半被杀，再用同一幂等键恢复。

        与上面两个用例的区别关键：这里让**子进程真正执行 WriteCoordinator
        的写命令**（走权限、幂等、事务与审计的完整路径），在提交前用信号终止，
        然后由父进程用**同一个幂等键**重新提交同一请求。要求：

        - 被中断的那次没有留下任何可见结果（无源、无事件、无幂等记录）；
        - 用同一键重试能正常写入一次，而不是被判成「异载荷冲突」；
        - 重试结果与一次性成功写入等价。
        """
        script = textwrap.dedent(
            f"""
            import os
            import pathlib
            import sys

            from experience_core.adapters.sqlite.repository import AuditRepository
            from experience_core.application.storage import StoragePaths, StorageService
            from experience_core.application.writes import WriteCoordinator
            from experience_core.domain.writes import (
                Capability, IdempotencyKey, WriteContext,
            )

            paths = StoragePaths(data_dir=pathlib.Path(r"{self.paths.data_dir}"))
            context = WriteContext(
                subject_id="local-user",
                capabilities=frozenset({{Capability.WRITE}}),
                trace_id="interrupted",
            )
            key = IdempotencyKey(
                subject_id="local-user",
                action="{REGISTER_SOURCE_ACTION}",
                scope="interrupted-scope",
            )
            coordinator = WriteCoordinator(StorageService(paths))

            real_add = AuditRepository.add_event

            def kill_before_commit(self_repo, record):
                # 业务行已写入、事件尚未落库、事务尚未提交：此刻硬终止进程。
                # 用 os._exit 而非异常或 os.kill：它跳过 finally/上下文管理器，
                # 连接既不会 COMMIT 也不会 ROLLBACK，最接近断电/被杀。
                # （os.kill 在 Windows 上并非总能终止自身进程。）
                sys.stdout.write("REACHED_MUTATION")
                sys.stdout.flush()
                os._exit(9)

            AuditRepository.add_event = kill_before_commit
            coordinator.register_source(
                context=context,
                key=key,
                source_id="src-interrupted",
                display_name="被中断的源",
                payload=b"interrupted-payload",
                now="{_NOW}",
            )
            """
        )
        completed = subprocess.run(
            [sys.executable, "-c", script], capture_output=True, text=True, check=False
        )
        # 确认中断确实发生在写入路径内部（而不是导入失败之类的早期错误）。
        self.assertEqual(completed.returncode, 9, completed.stdout + completed.stderr)
        self.assertIn("REACHED_MUTATION", completed.stdout)

        # 中断后：数据库里不应留下这次请求的任何痕迹。
        self.assertEqual(self.count("source"), 0)
        self.assertEqual(self.count("audit_event"), 0)
        self.assertEqual(self.count("idempotency_record"), 0)

        # 用**同一个幂等键**重试同一请求：必须作为首次写入成功，而不是冲突。
        retried = self.coordinator.register_source(
            context=_context(),
            key=_key(REGISTER_SOURCE_ACTION, "interrupted-scope"),
            source_id="src-interrupted",
            display_name="被中断的源",
            payload=b"interrupted-payload",
            now=_NOW,
        )
        self.assertEqual(retried.status, WriteStatus.APPLIED)
        self.assertEqual(retried.reference, "src-interrupted:r1")
        self.assertEqual(self.count("source"), 1)
        self.assertEqual(self.count("audit_event"), 1)
        self.assertEqual(self.count("idempotency_record"), 1)
        self.assertEqual(
            self.service.read_source_text("src-interrupted", 1), b"interrupted-payload"
        )

        # 再次重试才应命中复用（证明幂等记录确实是在重试时写入的）。
        again = self.coordinator.register_source(
            context=_context(),
            key=_key(REGISTER_SOURCE_ACTION, "interrupted-scope"),
            source_id="src-interrupted",
            display_name="被中断的源",
            payload=b"interrupted-payload",
            now=_NOW,
        )
        self.assertEqual(again.status, WriteStatus.REUSED)
        self.assertEqual(self.count("source"), 1)

    def test_interrupted_coordinator_publish_recovers_with_same_key(self) -> None:
        """同类中断场景覆盖资产修订：中断后同一键重试应写入一次修订。"""
        self.register_source()
        idempotency_before = self.count("idempotency_record")
        script = textwrap.dedent(
            f"""
            import os
            import pathlib
            import sys

            from experience_core.adapters.sqlite.repository import AuditRepository
            from experience_core.application.storage import StoragePaths, StorageService
            from experience_core.application.writes import (
                PUBLISH_ASSET_ACTION, WriteCoordinator,
            )
            from experience_core.domain.storage import AssetKind, PublishedState
            from experience_core.domain.writes import (
                Capability, IdempotencyKey, WriteContext,
            )

            paths = StoragePaths(data_dir=pathlib.Path(r"{self.paths.data_dir}"))
            context = WriteContext(
                subject_id="local-user",
                capabilities=frozenset({{Capability.WRITE, Capability.REVIEW}}),
                trace_id="interrupted-publish",
            )
            key = IdempotencyKey(
                subject_id="local-user",
                action=PUBLISH_ASSET_ACTION,
                scope="interrupted-publish",
            )
            coordinator = WriteCoordinator(StorageService(paths))
            real_add = AuditRepository.add_event

            def kill_before_commit(self_repo, record):
                sys.stdout.write("REACHED_MUTATION")
                sys.stdout.flush()
                os._exit(9)

            AuditRepository.add_event = kill_before_commit
            coordinator.publish_asset_revision(
                context=context,
                key=key,
                asset_id="asset-1",
                kind=AssetKind.KNOWLEDGE,
                statement="被中断的修订",
                source_id="src-1",
                source_version=1,
                expected_revision=None,
                published_state=PublishedState.PUBLISHED,
                now="{_NOW}",
            )
            """
        )
        completed = subprocess.run(
            [sys.executable, "-c", script], capture_output=True, text=True, check=False
        )
        self.assertEqual(completed.returncode, 9, completed.stdout + completed.stderr)
        self.assertIn("REACHED_MUTATION", completed.stdout)
        self.assertEqual(self.count("asset"), 0)
        self.assertEqual(self.count("asset_revision"), 0)
        # 幂等记录数应与 setUp 里源登记后一致：被中断的发布没有留下记录。
        self.assertEqual(self.count("idempotency_record"), idempotency_before)

        retried = self.coordinator.publish_asset_revision(
            context=_context(Capability.WRITE, Capability.REVIEW),
            key=_key(PUBLISH_ASSET_ACTION, "interrupted-publish"),
            asset_id="asset-1",
            kind=AssetKind.KNOWLEDGE,
            statement="被中断的修订",
            source_id="src-1",
            source_version=1,
            expected_revision=None,
            published_state=PublishedState.PUBLISHED,
            now=_NOW,
        )
        self.assertEqual(retried.status, WriteStatus.APPLIED)
        self.assertEqual(retried.revision, 1)
        with self.service.open() as connection:
            current = connection.raw.execute(
                "SELECT count(*) FROM asset_revision WHERE asset_id='asset-1' AND is_current=1"
            ).fetchone()[0]
        self.assertEqual(current, 1)
        self.assertEqual(self.count("asset_revision"), 1)


class SensitiveAndUnknownValueTest(_WriteCase):
    """受限标记与未知取值按语义保留。"""

    def test_sensitivity_is_persisted(self) -> None:
        self.coordinator.register_source(
            context=_context(),
            key=_key(REGISTER_SOURCE_ACTION, "restricted-1"),
            source_id="src-r",
            display_name="受限合成源",
            payload=b"x",
            sensitivity=Sensitivity.RESTRICTED,
            now=_NOW,
        )
        with self.service.open() as connection:
            record = SourceRepository(connection.raw).get_source("src-r", 1)
        self.assertEqual(record.sensitivity, Sensitivity.RESTRICTED)

    def test_unknown_occurred_at_stays_unknown(self) -> None:
        self.register_source()
        with self.service.open() as connection:
            record = SourceRepository(connection.raw).get_source("src-1", 1)
        self.assertIsNone(record.occurred_at)
        self.assertFalse(record.occurred_at_known)

    def test_known_occurred_at_is_preserved(self) -> None:
        self.coordinator.register_source(
            context=_context(),
            key=_key(REGISTER_SOURCE_ACTION, "dated"),
            source_id="src-d",
            display_name="有时间的源",
            payload=b"x",
            occurred_at="2026-01-01T00:00:00+00:00",
            now=_NOW,
        )
        with self.service.open() as connection:
            record = SourceRepository(connection.raw).get_source("src-d", 1)
        self.assertTrue(record.occurred_at_known)
        self.assertEqual(record.occurred_at, "2026-01-01T00:00:00+00:00")

    def test_blank_occurred_at_is_treated_as_unknown(self) -> None:
        # 回归：空串曾把 occurred_at_known 记为「已知」。
        self.coordinator.register_source(
            context=_context(),
            key=_key(REGISTER_SOURCE_ACTION, "blank-time"),
            source_id="src-b",
            display_name="空时间",
            payload=b"x",
            occurred_at="   ",
            now=_NOW,
        )
        with self.service.open() as connection:
            record = SourceRepository(connection.raw).get_source("src-b", 1)
        self.assertIsNone(record.occurred_at)
        self.assertFalse(record.occurred_at_known)

    def test_naive_occurred_at_is_rejected(self) -> None:
        # 无时区的时间无法判断真实时刻，拒绝而不是硬猜。
        with self.assertRaises(InvalidInputError):
            self.coordinator.register_source(
                context=_context(),
                key=_key(REGISTER_SOURCE_ACTION, "naive"),
                source_id="src-n",
                display_name="无时区",
                payload=b"x",
                occurred_at="2026-01-01T00:00:00",
                now=_NOW,
            )
        self.assertEqual(self.count("source"), 0)

    def test_unparseable_occurred_at_is_rejected(self) -> None:
        with self.assertRaises(InvalidInputError):
            self.coordinator.register_source(
                context=_context(),
                key=_key(REGISTER_SOURCE_ACTION, "bad-time"),
                source_id="src-x",
                display_name="坏时间",
                payload=b"x",
                occurred_at="not-a-timestamp",
                now=_NOW,
            )
        self.assertEqual(self.count("source"), 0)

    def test_invalid_input_leaves_no_orphan_text_file(self) -> None:
        # 输入校验在落盘之前：非法输入不应在磁盘上留下任何残留。
        before = (
            list(self.service.text_store().root.rglob("*"))
            if self.service.text_store().root.exists()
            else []
        )
        with self.assertRaises(InvalidInputError):
            self.coordinator.register_source(
                context=_context(),
                key=_key(REGISTER_SOURCE_ACTION, "bad-input"),
                source_id="src-1",
                display_name="  ",
                payload=b"should-not-be-written",
                now=_NOW,
            )
        after = (
            list(self.service.text_store().root.rglob("*"))
            if self.service.text_store().root.exists()
            else []
        )
        self.assertEqual(len(after), len(before))


class ErrorContractTest(_WriteCase):
    """错误分类稳定，调用方可据此分支。"""

    def test_permission_denied_is_distinct_from_invalid_input(self) -> None:
        with self.assertRaises(PermissionDeniedError) as raised:
            self.register_source(context=_context(Capability.READ))
        self.assertNotIsInstance(raised.exception, InvalidInputError)

    def test_conflicts_are_distinguishable(self) -> None:
        self.register_source()
        with self.assertRaises(IdempotencyConflictError):
            self.register_source(display_name="改名")
        with self.assertRaises(RevisionConflictError):
            self.coordinator.publish_asset_revision(
                context=_context(),
                key=_key(PUBLISH_ASSET_ACTION, "missing"),
                asset_id="nope",
                kind=AssetKind.KNOWLEDGE,
                statement="s",
                source_id="src-1",
                source_version=1,
                expected_revision=3,
                now=_NOW,
            )

    def test_all_specific_errors_are_experience_core_errors(self) -> None:
        for error_type in (
            PermissionDeniedError,
            RevisionConflictError,
            IdempotencyConflictError,
            StorageFailedError,
            InvalidInputError,
        ):
            with self.subTest(error=error_type.__name__):
                self.assertIsInstance(error_type("x"), ExperienceCoreError)


class LockContentionTest(_WriteCase):
    """写锁竞争必须表现为项目自己的存储错误，而不是原始 sqlite3 异常。"""

    def test_lock_contention_raises_storage_error(self) -> None:
        # 回归：``BEGIN IMMEDIATE`` 拿不到写锁时抛原始 sqlite3.OperationalError，
        # 会绕过退出码契约（契约 §6：存储故障须为稳定错误码）。
        self.register_source()
        holder = sqlite3.connect(str(self.paths.database_path), isolation_level=None, timeout=0.1)
        try:
            holder.execute("PRAGMA foreign_keys=ON")
            holder.execute("BEGIN IMMEDIATE")
            with self.assertRaises(StorageFailedError) as raised:
                WriteCoordinator(
                    StorageService(StoragePaths(data_dir=self.paths.data_dir))
                ).register_source(
                    context=_context(),
                    key=_key(REGISTER_SOURCE_ACTION, "contended"),
                    source_id="src-contended",
                    display_name="竞争",
                    payload=b"x",
                    now=_NOW,
                )
            # 必须是项目错误，且不是原始 sqlite3 异常。
            self.assertNotIsInstance(raised.exception, sqlite3.Error)
        finally:
            holder.execute("ROLLBACK")
            holder.close()

    def test_failed_contended_write_leaves_no_trace(self) -> None:
        self.register_source()
        holder = sqlite3.connect(str(self.paths.database_path), isolation_level=None, timeout=0.1)
        try:
            holder.execute("BEGIN IMMEDIATE")
            with self.assertRaises(StorageFailedError):
                self.coordinator.register_source(
                    context=_context(),
                    key=_key(REGISTER_SOURCE_ACTION, "contended-2"),
                    source_id="src-contended-2",
                    display_name="竞争",
                    payload=b"x",
                    now=_NOW,
                )
        finally:
            holder.execute("ROLLBACK")
            holder.close()
        with self.service.open() as connection:
            self.assertEqual(SourceRepository(connection.raw).count_sources(), 1)
        # 竞争失败不消耗幂等键。
        outcome = self.register_source(scope="contended-2", source_id="src-contended-2")
        self.assertEqual(outcome.status, WriteStatus.APPLIED)


class ConcurrentWriteTest(_WriteCase):
    """真实多线程并发：写锁串行化必须可观测，而不是只在文档里声称。

    用 ``threading.Barrier`` 让多个线程尽量同时进入写入，再由 SQLite 的
    ``BEGIN IMMEDIATE`` 串行化。BUSY 超时设为较长，使竞争表现为等待而不是
    随机失败，断言因此是确定性的。
    """

    def _run_concurrently(self, count: int, target: Callable[[int], object]) -> list[object]:
        barrier = threading.Barrier(count)
        results: list[object] = [None] * count
        errors: list[BaseException] = []

        def _worker(index: int) -> None:
            barrier.wait()
            try:
                results[index] = target(index)
            except BaseException as exc:  # 记录后在主线程重放，避免线程内丢失
                errors.append(exc)

        threads = [threading.Thread(target=_worker, args=(index,)) for index in range(count)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
            self.assertFalse(thread.is_alive(), "并发线程未在超时内结束")
        if errors:
            raise errors[0]
        return results

    def test_concurrent_same_key_same_payload_writes_once(self) -> None:
        # 同键同载荷并发：应当只写入一次，其余请求复用同一结果。
        key = _key(REGISTER_SOURCE_ACTION, "concurrent-same")

        def _attempt(_index: int) -> WriteOutcome:
            return WriteCoordinator(StorageService(self.paths)).register_source(
                context=_context(),
                key=key,
                source_id="src-1",
                display_name="并发",
                payload=b"same-body",
                now=_NOW,
            )

        results = self._run_concurrently(4, _attempt)
        outcomes = [result for result in results if isinstance(result, WriteOutcome)]
        statuses = [outcome.status for outcome in outcomes]
        self.assertEqual(len(statuses), 4)
        self.assertEqual(statuses.count(WriteStatus.APPLIED), 1)
        self.assertEqual(statuses.count(WriteStatus.REUSED), 3)
        self.assertEqual(len({outcome.reference for outcome in outcomes}), 1)
        self.assertEqual(self.count("source"), 1)
        self.assertEqual(self.count("audit_event"), 1)

    def test_concurrent_same_key_different_payload_yields_one_conflict(self) -> None:
        # 同键异载荷并发：恰好一个成功，其余报幂等冲突（不能两个都写）。
        key = _key(REGISTER_SOURCE_ACTION, "concurrent-diff")

        def _attempt(index: int) -> WriteOutcome:
            return WriteCoordinator(StorageService(self.paths)).register_source(
                context=_context(),
                key=key,
                source_id="src-1",
                display_name="并发",
                payload=f"body-{index}".encode(),
                now=_NOW,
            )

        outcomes: list[WriteOutcome] = []
        conflicts = 0
        barrier = threading.Barrier(4)

        def _worker(index: int) -> None:
            nonlocal conflicts
            barrier.wait()
            try:
                outcomes.append(_attempt(index))
            except IdempotencyConflictError:
                conflicts += 1

        threads = [threading.Thread(target=_worker, args=(index,)) for index in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
            self.assertFalse(thread.is_alive(), "并发线程未在超时内结束")

        self.assertEqual(len(outcomes), 1)
        self.assertEqual(conflicts, 3)
        self.assertEqual(self.count("source"), 1)
        self.assertEqual(self.count("idempotency_record"), 1)

    def test_concurrent_stale_revision_admits_exactly_one_winner(self) -> None:
        # 双版本竞争：两个写者基于同一基础修订提交，只能有一个成功。
        self.register_source()
        barrier = threading.Barrier(2)
        applied: list[WriteOutcome] = []
        conflicts: list[BaseException] = []

        def _worker(scope: str) -> None:
            barrier.wait()
            try:
                applied.append(
                    WriteCoordinator(StorageService(self.paths)).publish_asset_revision(
                        context=_context(Capability.WRITE, Capability.REVIEW),
                        key=_key(PUBLISH_ASSET_ACTION, scope),
                        asset_id="asset-1",
                        kind=AssetKind.KNOWLEDGE,
                        statement=f"来自 {scope}",
                        source_id="src-1",
                        source_version=1,
                        expected_revision=None,
                        published_state=PublishedState.PUBLISHED,
                        now=_NOW,
                    )
                )
            except RevisionConflictError as exc:
                conflicts.append(exc)

        threads = [threading.Thread(target=_worker, args=(scope,)) for scope in ("w1", "w2")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
            self.assertFalse(thread.is_alive(), "并发线程未在超时内结束")

        self.assertEqual(len(applied), 1)
        self.assertEqual(len(conflicts), 1)
        with self.service.open() as connection:
            current = connection.raw.execute(
                "SELECT count(*) FROM asset_revision WHERE asset_id='asset-1' AND is_current=1"
            ).fetchone()[0]
            total = connection.raw.execute(
                "SELECT count(*) FROM asset_revision WHERE asset_id='asset-1'"
            ).fetchone()[0]
        self.assertEqual(current, 1)
        self.assertEqual(total, 1)


class StoreConsistencyAfterFailureTest(_WriteCase):
    """失败注入后数据库仍保持一致：无悬空引用、无半迁移。"""

    def test_no_dangling_text_reference_after_audit_failure(self) -> None:
        with mock.patch.object(
            AuditRepository, "add_event", side_effect=StorageFailedError("boom")
        ):
            with self.assertRaises(StorageFailedError):
                self.register_source()
        self.assertEqual(self.service.unreadable_text_locators(), ())

    def test_schema_version_unchanged_after_failures(self) -> None:
        with mock.patch.object(
            AuditRepository, "add_event", side_effect=StorageFailedError("boom")
        ):
            with self.assertRaises(StorageFailedError):
                self.register_source()
        with self.service.open() as connection:
            self.assertEqual(
                schema.read_schema_version(connection.raw), schema.LATEST_SCHEMA_VERSION
            )


if __name__ == "__main__":
    unittest.main()
