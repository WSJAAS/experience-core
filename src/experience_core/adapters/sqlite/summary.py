"""长期摘要的定义与每次修订的处理快照；不维护第二份正式指针。"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass

from experience_core.adapters.sqlite.repository import SourceLinkRecord
from experience_core.adapters.sqlite.rowvalues import require_bool, require_int, require_str
from experience_core.domain.knowledge import KnowledgeState
from experience_core.domain.summary import (
    EXTRACTOR_VERSION,
    SummaryInputProgress,
    SummaryInputRole,
    SummaryRefreshInput,
    SummaryScopeInput,
    canonical_scope,
    parse_summary_definition_payload,
)
from experience_core.errors import InvalidInputError, StorageFailedError


@dataclass(frozen=True, slots=True)
class SummaryDefinitionRecord:
    summary_id: str
    definition_revision: int
    question_version: int
    scope_version: int
    question: str
    scope: tuple[SummaryScopeInput, ...]
    extractor_version: str
    created_at: str

    def to_json(self) -> dict[str, object]:
        return {
            "summary_id": self.summary_id,
            "definition_revision": self.definition_revision,
            "question_version": self.question_version,
            "scope_version": self.scope_version,
            "question": self.question,
            "scope": [item.to_json() for item in self.scope],
            "extractor_version": self.extractor_version,
            "created_at": self.created_at,
        }


@dataclass(frozen=True, slots=True)
class SummaryRevisionRecord:
    summary_id: str
    revision: int
    definition_revision: int
    completed_at: str
    processed_data_sequence: int
    input_fingerprint: str
    warnings: tuple[str, ...]
    input_progress: tuple[SummaryInputProgress, ...]

    def to_input(self) -> SummaryRefreshInput:
        return SummaryRefreshInput(
            self.definition_revision, self.input_progress, self.input_fingerprint, self.warnings
        )


class SummaryRepository:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    def find_definition(self, summary_id: str) -> SummaryDefinitionRecord | None:
        row = self._connection.execute(
            "SELECT * FROM knowledge_summary_definition WHERE summary_id=? "
            "ORDER BY definition_revision DESC LIMIT 1",
            (summary_id,),
        ).fetchone()
        return None if row is None else _definition(row)

    def get_definition(self, summary_id: str, revision: int) -> SummaryDefinitionRecord:
        row = self._connection.execute(
            "SELECT * FROM knowledge_summary_definition WHERE summary_id=? AND definition_revision=?",
            (summary_id, revision),
        ).fetchone()
        if row is None:
            raise InvalidInputError("摘要定义版本不存在。")
        return _definition(row)

    def save_definition(self, record: SummaryDefinitionRecord) -> None:
        self._connection.execute(
            "INSERT INTO knowledge_summary_definition "
            "(summary_id,definition_revision,question_version,scope_version,question,scope_json,"
            "extractor_version,created_at) VALUES (?,?,?,?,?,?,?,?)",
            (
                record.summary_id,
                record.definition_revision,
                record.question_version,
                record.scope_version,
                record.question,
                canonical_scope(record.scope),
                record.extractor_version,
                record.created_at,
            ),
        )

    def find_revision(self, summary_id: str, revision: int) -> SummaryRevisionRecord | None:
        row = self._connection.execute(
            "SELECT * FROM knowledge_summary_revision WHERE summary_id=? AND revision=?",
            (summary_id, revision),
        ).fetchone()
        if row is None:
            return None
        try:
            warnings = json.loads(require_str(row, "warnings_json"))
        except (ValueError, TypeError) as exc:
            raise StorageFailedError("摘要遗漏提示存储损坏。") from exc
        if not isinstance(warnings, list) or not all(isinstance(item, str) for item in warnings):
            raise StorageFailedError("摘要遗漏提示存储类型错误。")
        inputs = self._connection.execute(
            "SELECT * FROM knowledge_summary_input WHERE summary_id=? AND revision=? ORDER BY input_asset_id",
            (summary_id, revision),
        ).fetchall()
        return SummaryRevisionRecord(
            summary_id,
            revision,
            require_int(row, "definition_revision"),
            require_str(row, "completed_at"),
            require_int(row, "processed_data_sequence"),
            require_str(row, "input_fingerprint"),
            tuple(warnings),
            tuple(
                SummaryInputProgress(
                    require_str(item, "input_asset_id"),
                    require_int(item, "input_revision"),
                    SummaryInputRole(require_str(item, "role")),
                    KnowledgeState(require_str(item, "entry_state")),
                    require_bool(item, "evidence_valid"),
                    require_int(item, "data_sequence"),
                    require_str(item, "source_signature"),
                    require_bool(item, "used_in_body"),
                )
                for item in inputs
            ),
        )

    def save_revision(
        self, *, summary_id: str, revision: int, refresh: SummaryRefreshInput, completed_at: str
    ) -> None:
        self._connection.execute(
            "INSERT INTO knowledge_summary_revision "
            "(summary_id,revision,definition_revision,completed_at,processed_data_sequence,"
            "input_fingerprint,warnings_json) VALUES (?,?,?,?,?,?,?)",
            (
                summary_id,
                revision,
                refresh.definition_revision,
                completed_at,
                max((item.data_sequence for item in refresh.input_progress), default=0),
                refresh.input_fingerprint,
                json.dumps(refresh.warnings, ensure_ascii=False),
            ),
        )
        self._connection.executemany(
            "INSERT INTO knowledge_summary_input "
            "(summary_id,revision,input_asset_id,input_revision,role,entry_state,evidence_valid,"
            "data_sequence,source_signature,used_in_body) VALUES (?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    summary_id,
                    revision,
                    item.asset_id,
                    item.revision,
                    item.role.value,
                    item.entry_state.value,
                    int(item.evidence_valid),
                    item.data_sequence,
                    item.source_signature,
                    int(item.used_in_body),
                )
                for item in refresh.input_progress
            ],
        )

    def find_matching_revision(self, summary_id: str, fingerprint: str) -> int | None:
        row = self._connection.execute(
            "SELECT revision FROM knowledge_summary_revision WHERE summary_id=? AND input_fingerprint=? "
            "ORDER BY revision DESC LIMIT 1",
            (summary_id, fingerprint),
        ).fetchone()
        return None if row is None else require_int(row, "revision")

    def last_data_sequence(
        self, *, asset_id: str, revision: int, sources: tuple[SourceLinkRecord, ...]
    ) -> int:
        # 只覆盖所选正式修订和它的来源；候选、摘要自身及其他项目的事件不推进进度。
        clauses = [
            "(subject_id=? AND (subject_kind='asset' OR "
            "(subject_kind='revision' AND subject_version=?)))"
        ]
        values: list[str | int] = [asset_id, revision]
        for source in sources:
            clauses.append("(subject_kind='source' AND subject_id=? AND subject_version=?)")
            values.extend((source.source_id, source.source_version))
        row = self._connection.execute(
            "SELECT coalesce(max(sequence),0) AS data_sequence FROM audit_event WHERE "
            + " OR ".join(clauses),
            values,
        ).fetchone()
        return require_int(row, "data_sequence")

    def dependencies_current(self, summary_id: str, revision: int) -> bool:
        """元信息读取的快速复核；实际来源定位另由共用来源检查核对。"""
        stored = self.find_revision(summary_id, revision)
        if stored is None:
            return True  # 普通知识不属于摘要。
        definition = self.find_definition(summary_id)
        if definition is None or definition.definition_revision != stored.definition_revision:
            return False
        if definition.extractor_version != EXTRACTOR_VERSION:
            return False
        if {item.asset_id for item in stored.input_progress} != {
            item.asset_id for item in definition.scope
        }:
            return False
        for item in stored.input_progress:
            row = self._connection.execute(
                "SELECT r.revision,e.state FROM asset_revision r JOIN knowledge_entry e ON e.asset_id=r.asset_id "
                "WHERE r.asset_id=? AND r.is_current=1 AND r.published_state='published'",
                (item.asset_id,),
            ).fetchone()
            if (
                row is None
                or require_int(row, "revision") != item.revision
                or require_str(row, "state") != item.entry_state.value
            ):
                return False
            linked = self._connection.execute(
                "WITH RECURSIVE dependencies(source_id,source_version) AS ("
                "SELECT source_id,source_version FROM asset_revision_source WHERE asset_id=? AND revision=? "
                "UNION SELECT s.derived_from_source_id,s.derived_from_source_version FROM source s "
                "JOIN dependencies d ON s.source_id=d.source_id AND s.source_version=d.source_version "
                "WHERE s.derived_from_source_id IS NOT NULL AND s.derived_from_source_version IS NOT NULL "
                # v17：汇编材料的多个已声明上游同样属于该摘要的依赖闭包。
                "UNION SELECT link.parent_source_id,link.parent_source_version "
                "FROM source_upstream link JOIN dependencies d "
                "ON link.source_id=d.source_id AND link.source_version=d.source_version "
                "WHERE NOT is_unresolved_upstream_note(link.note)) "
                "SELECT source_id,source_version FROM dependencies",
                (item.asset_id, item.revision),
            ).fetchall()
            sources = tuple(
                SourceLinkRecord(
                    require_str(link, "source_id"), require_int(link, "source_version")
                )
                for link in linked
            )
            if (
                self.last_data_sequence(
                    asset_id=item.asset_id, revision=item.revision, sources=sources
                )
                != item.data_sequence
            ):
                return False
        return True


def _definition(row: sqlite3.Row) -> SummaryDefinitionRecord:
    try:
        scope = json.loads(require_str(row, "scope_json"))
        parsed = parse_summary_definition_payload(
            {"question": require_str(row, "question"), "scope": scope}
        )
    except (ValueError, InvalidInputError) as exc:
        raise StorageFailedError("摘要定义存储损坏。") from exc
    return SummaryDefinitionRecord(
        require_str(row, "summary_id"),
        require_int(row, "definition_revision"),
        require_int(row, "question_version"),
        require_int(row, "scope_version"),
        parsed.question,
        parsed.scope,
        require_str(row, "extractor_version"),
        require_str(row, "created_at"),
    )
