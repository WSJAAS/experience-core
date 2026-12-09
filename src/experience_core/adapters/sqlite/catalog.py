"""目录查询与标签关系；技能正文/版本仍由既有资产库管理。"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass

from experience_core.domain.catalog import SkillMetadata, normalize_tags
from experience_core.domain.storage import PublishedState, VerificationState
from experience_core.errors import InvalidInputError


@dataclass(frozen=True)
class SkillSummary:
    asset_id: str
    revision: int
    title: str
    tags: tuple[str, ...]
    published_state: PublishedState
    current_revision: int | None


@dataclass(frozen=True)
class PendingSkillSummary(SkillSummary):
    created_at: str
    verification_state: VerificationState
    source_id: str
    source_version: int


@dataclass(frozen=True)
class SkillPendingCursor:
    created_at: str
    asset_id: str
    revision: int

    def to_token(self) -> str:
        return json.dumps([self.created_at, self.asset_id, self.revision], ensure_ascii=False)

    @classmethod
    def from_token(cls, token: str) -> SkillPendingCursor:
        try:
            fields: object = json.loads(token)
        except (ValueError, TypeError) as exc:
            raise InvalidInputError("技能待审续查令牌格式非法。") from exc
        if not isinstance(fields, list) or len(fields) != 3:
            raise InvalidInputError("技能待审续查令牌格式非法。")
        created_at, asset_id, revision = fields
        if (
            not isinstance(created_at, str)
            or not created_at.strip()
            or not isinstance(asset_id, str)
            or not asset_id.strip()
            or isinstance(revision, bool)
            or not isinstance(revision, int)
            or revision <= 0
        ):
            raise InvalidInputError("技能待审续查令牌格式非法。")
        return cls(created_at, asset_id, revision)


@dataclass(frozen=True)
class MemoSummary:
    source_id: str
    version: int
    title: str
    tags: tuple[str, ...]
    recorded_at: str


class CatalogRepository:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection

    def _tags(self, names: tuple[str, ...]) -> None:
        self.connection.executemany(
            "INSERT OR IGNORE INTO tag(name) VALUES(?)", ((n,) for n in names)
        )

    def save_skill_metadata(self, asset_id: str, revision: int, metadata: SkillMetadata) -> None:
        self._tags(metadata.tags)
        self.connection.execute(
            "INSERT INTO skill_revision_metadata(asset_id,revision,title) VALUES(?,?,?)",
            (asset_id, revision, metadata.title),
        )
        self.connection.executemany(
            "INSERT INTO skill_tag(asset_id,revision,tag) VALUES(?,?,?)",
            ((asset_id, revision, tag) for tag in metadata.tags),
        )

    def skill_tags(self, asset_id: str, revision: int) -> tuple[str, ...]:
        return tuple(
            str(row[0])
            for row in self.connection.execute(
                "SELECT tag FROM skill_tag WHERE asset_id=? AND revision=? ORDER BY tag",
                (asset_id, revision),
            )
        )

    def list_skills(self, query: str = "", tag: str | None = None) -> tuple[SkillSummary, ...]:
        needle = "%" + query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        selected = normalize_tags((tag,))[0] if tag is not None else None
        rows = self.connection.execute(
            "SELECT a.asset_id,r.revision,r.published_state,COALESCE(m.title,a.asset_id) AS title,"
            "(SELECT revision FROM asset_revision c WHERE c.asset_id=a.asset_id AND c.is_current=1)"
            " AS current_revision FROM asset a JOIN asset_revision r ON r.asset_id=a.asset_id"
            " LEFT JOIN skill_revision_metadata m ON m.asset_id=r.asset_id AND m.revision=r.revision"
            " WHERE a.kind='skill' AND r.revision=(SELECT MAX(revision) FROM asset_revision x"
            " WHERE x.asset_id=a.asset_id) AND"
            " (COALESCE(m.title,a.asset_id) LIKE ? ESCAPE '\\' OR r.statement LIKE ? ESCAPE '\\')"
            " AND (? IS NULL OR EXISTS(SELECT 1 FROM skill_tag t WHERE t.asset_id=r.asset_id"
            " AND t.revision=r.revision AND t.tag=?)) ORDER BY r.created_at DESC,a.asset_id LIMIT 100",
            (needle, needle, selected, selected),
        ).fetchall()
        return tuple(
            SkillSummary(
                str(row["asset_id"]),
                int(row["revision"]),
                str(row["title"]),
                self.skill_tags(str(row["asset_id"]), int(row["revision"])),
                PublishedState(str(row["published_state"])),
                None if row["current_revision"] is None else int(row["current_revision"]),
            )
            for row in rows
        )

    def list_pending_skills(
        self, *, limit: int, cursor: SkillPendingCursor | None = None
    ) -> tuple[tuple[PendingSkillSummary, ...], bool]:
        """列出**全部**尚未裁定的待审技能修订，而不是每个技能只列最新那一条。

        与 ``list_skills`` 的关键区别是**不加** ``revision = MAX(revision)`` 限定：同一个
        技能可以先后积累多个待审草稿（r2、r3），较早的那份若不列出，就既不能被批准也
        不能被驳回，成为不可达的孤儿（与知识侧 ``list_pending`` 同一理由，Codex 复核 R1）。

        裁定记录共用 ``knowledge_review_decision``：那张表的列与语义都不是知识专用的
        （外键指向 ``asset_revision``，唯一索引也建在 ``(asset_id, revision)`` 上），因此
        技能裁定复用它而不另建一张同形表（规范 §1：按功能创建模块，不造第二套机制）。
        查询按 ``a.kind``
        限定为技能，所以两类资产的待审彼此不会混入。
        """
        after_sql = ""
        parameters: list[object] = []
        if cursor is not None:
            after_sql = (
                " AND (r.created_at < ? OR (r.created_at = ? AND a.asset_id > ?)"
                " OR (r.created_at = ? AND a.asset_id = ? AND r.revision > ?))"
            )
            parameters.extend(
                (
                    cursor.created_at,
                    cursor.created_at,
                    cursor.asset_id,
                    cursor.created_at,
                    cursor.asset_id,
                    cursor.revision,
                )
            )
        parameters.append(limit + 1)
        rows = self.connection.execute(
            "SELECT a.asset_id, r.revision, r.published_state,"
            " r.created_at, r.verification_state, r.source_id, r.source_version,"
            " COALESCE(m.title, a.asset_id) AS title,"
            " (SELECT revision FROM asset_revision c"
            "  WHERE c.asset_id = a.asset_id AND c.is_current = 1) AS current_revision"
            " FROM asset a JOIN asset_revision r ON r.asset_id = a.asset_id"
            " LEFT JOIN skill_revision_metadata m"
            " ON m.asset_id = r.asset_id AND m.revision = r.revision"
            " WHERE a.kind = 'skill' AND r.published_state = 'pending_review'"
            " AND NOT EXISTS(SELECT 1 FROM knowledge_review_decision d"
            "  WHERE d.asset_id = r.asset_id AND d.revision = r.revision)"
            + after_sql
            + " ORDER BY r.created_at DESC, a.asset_id ASC, r.revision ASC LIMIT ?",
            parameters,
        ).fetchall()
        return tuple(
            PendingSkillSummary(
                str(row["asset_id"]),
                int(row["revision"]),
                str(row["title"]),
                self.skill_tags(str(row["asset_id"]), int(row["revision"])),
                PublishedState(str(row["published_state"])),
                None if row["current_revision"] is None else int(row["current_revision"]),
                str(row["created_at"]),
                VerificationState(str(row["verification_state"])),
                str(row["source_id"]),
                int(row["source_version"]),
            )
            for row in rows[:limit]
        ), len(rows) > limit

    def tags(self) -> tuple[str, ...]:
        return tuple(
            str(row[0])
            for row in self.connection.execute("SELECT name FROM tag ORDER BY name LIMIT 200")
        )

    def list_memos(self, query: str = "", tag: str | None = None) -> tuple[MemoSummary, ...]:
        needle = "%" + query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        selected = normalize_tags((tag,))[0] if tag else None
        rows = self.connection.execute(
            "SELECT source_id,source_version,display_name,imported_at FROM source s"
            " WHERE sensitivity='normal' AND COALESCE(origin_uri,'') NOT LIKE 'skill:%'"
            " AND source_version=(SELECT MAX(source_version) FROM source x WHERE x.source_id=s.source_id)"
            " AND display_name LIKE ? ESCAPE '\\' AND (? IS NULL OR EXISTS(SELECT 1 FROM memo_tag t"
            " WHERE t.source_id=s.source_id AND t.source_version=s.source_version AND t.tag=?))"
            " ORDER BY imported_at DESC,source_id LIMIT 100",
            (needle, selected, selected),
        ).fetchall()
        return tuple(
            MemoSummary(
                str(r["source_id"]),
                int(r["source_version"]),
                str(r["display_name"]),
                tuple(
                    str(t[0])
                    for t in self.connection.execute(
                        "SELECT tag FROM memo_tag WHERE source_id=? AND source_version=? ORDER BY tag",
                        (r["source_id"], r["source_version"]),
                    )
                ),
                str(r["imported_at"]),
            )
            for r in rows
        )

    def link_input(self, input_id: str, source_id: str, source_version: int) -> None:
        self.connection.execute(
            "INSERT OR IGNORE INTO schedule_input_source(input_id,source_id,source_version)"
            " VALUES(?,?,?)",
            (input_id, source_id, source_version),
        )

    def tag_input(self, input_id: str, names: tuple[str, ...]) -> None:
        row = self.connection.execute(
            "SELECT source_id,source_version FROM schedule_input_source WHERE input_id=?",
            (input_id,),
        ).fetchone()
        if row is None:
            return
        self._tags(names)
        self.connection.executemany(
            "INSERT OR IGNORE INTO memo_tag(source_id,source_version,tag) VALUES(?,?,?)",
            ((str(row["source_id"]), int(row["source_version"]), name) for name in names),
        )
