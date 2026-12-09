"""有限正文候选读取；发布、来源及引用检查由检索用例承担。"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from experience_core.adapters.sqlite.knowledge import KnowledgeRepository, KnowledgeRevisionRecord
from experience_core.adapters.sqlite.rowvalues import require_int, require_str
from experience_core.domain.knowledge import KnowledgePartition
from experience_core.domain.retrieval import TimeRange, exact_match

MAX_CANDIDATE_CHARACTERS = 65536


@dataclass(frozen=True, slots=True)
class RetrievalCandidate:
    record: KnowledgeRevisionRecord
    body: str
    body_truncated: bool


class RetrievalRepository:
    """查询受选定范围限制的正式候选，排序确定、数量和正文深度有上限。"""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection
        self._connection.create_function(
            "ec_retrieval_exact_term", 2, exact_match, deterministic=True
        )

    def generation(self) -> int:
        """已有审计序号作为读取进度，不新增缓存或第二套索引版本。"""
        return int(
            self._connection.execute(
                "SELECT coalesce(max(sequence), 0) FROM audit_event"
            ).fetchone()[0]
        )

    def candidates(
        self,
        *,
        terms: tuple[str, ...],
        partition: KnowledgePartition | None,
        asset_ids: tuple[str, ...],
        limit: int,
        exclude_asset_id: str | None = None,
        exact_asset_id: str | None = None,
        required_terms: tuple[str, ...] = (),
        time_range: TimeRange | None = None,
    ) -> tuple[tuple[RetrievalCandidate, ...], bool]:
        conditions = ["e.state = 'active'", "r.published_state = 'published'", "r.is_current = 1"]
        args: list[object] = []
        if partition is not None:
            conditions.append("e.partition = ?")
            args.append(partition.value)
        if asset_ids:
            conditions.append("e.asset_id IN (" + ",".join("?" for _ in asset_ids) + ")")
            args.extend(asset_ids)
        if exclude_asset_id is not None:
            conditions.append("e.asset_id != ?")
            args.append(exclude_asset_id)
        if required_terms:
            exact = " AND ".join("ec_retrieval_exact_term(?, r.statement)" for _ in required_terms)
            conditions.append("(e.asset_id = ? OR (" + exact + "))")
            args.extend((exact_asset_id, *required_terms))
        if time_range is not None:
            # 字段仅来自三项固定枚举；只按选定字段和已知时间筛选，不以入库代发生。
            field = time_range.field.value
            time_conditions = [f"s.{field} IS NOT NULL"]
            if field == "occurred_at":
                time_conditions.append("s.occurred_at_known = 1")
            if time_range.start is not None:
                time_conditions.append(f"julianday(s.{field}) >= julianday(?)")
                args.append(time_range.start.isoformat())
            if time_range.end is not None:
                time_conditions.append(f"julianday(s.{field}) < julianday(?)")
                args.append(time_range.end.isoformat())
            conditions.append(
                "EXISTS(SELECT 1 FROM asset_revision_source link JOIN source s "
                "ON s.source_id=link.source_id AND s.source_version=link.source_version "
                "WHERE link.asset_id=r.asset_id AND link.revision=r.revision AND "
                + " AND ".join(time_conditions)
                + ")"
            )
        matches: list[str] = []
        for term in terms:
            # instr 将引号、百分号、下划线和星号按数据处理，完全没有 LIKE 通配语义。
            matches.append(
                "(e.asset_id = ? OR instr(lower(m.title), ?) > 0 "
                "OR instr(lower(m.summary), ?) > 0 OR instr(lower(r.statement), ?) > 0 "
                "OR EXISTS(SELECT 1 FROM knowledge_revision_tag tag "
                "WHERE tag.asset_id = r.asset_id AND tag.revision = r.revision "
                "AND instr(lower(tag.tag), ?) > 0))"
            )
            args.extend((term, term, term, term, term))
        if matches:
            conditions.append("(" + " OR ".join(matches) + ")")
        sql = (
            "SELECT e.asset_id, r.revision, substr(r.statement, 1, ?) AS body, "
            "length(r.statement) > ? AS body_truncated "
            "FROM knowledge_entry e JOIN asset_revision r ON r.asset_id=e.asset_id "
            "JOIN knowledge_revision_metadata m ON m.asset_id=r.asset_id AND m.revision=r.revision "
            f"WHERE {' AND '.join(conditions)} "
            "ORDER BY (e.asset_id = ?) DESC, r.created_at DESC, e.asset_id ASC LIMIT ?"
        )
        rows = self._connection.execute(
            sql,
            (MAX_CANDIDATE_CHARACTERS, MAX_CANDIDATE_CHARACTERS, *args, exact_asset_id, limit + 1),
        ).fetchall()
        repository = KnowledgeRepository(self._connection)
        result = tuple(
            RetrievalCandidate(
                repository.get_index_item(
                    require_str(row, "asset_id"), require_int(row, "revision")
                ),
                require_str(row, "body"),
                bool(require_int(row, "body_truncated")),
            )
            for row in rows[:limit]
        )
        return result, len(rows) > limit or any(item.body_truncated for item in result)
